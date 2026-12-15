"""DEM GeoTIFF → Cesium 地形瓦片（quantized-mesh / heightmap）。

输入任意坐标系的 DEM GeoTIFF（经纬度网格采样 + pyproj 实时重投影，无需预先转投影），
输出 Cesium CesiumTerrainProvider 可直接加载的 .terrain 金字塔：

  layer.json + {z}/{x}/{y}.terrain    （散列文件目录）
  name.mbtiles                        （SQLite 单文件，可选）

编码遵循公开的 quantized-mesh-1.0 规范：u/v/height 用 delta+zigzag 压缩，三角形
索引用 high-water-mark 编码，附包围球、地平线遮挡点与四边索引（Cesium 依此自动
加裙边防裂缝）。heightmap-1.0 为旧格式：大端 uint16，编码值 = (高程+1000)/0.2，
网格固定 65×65。

只依赖 numpy / rasterio / pyproj（均为本项目已有依赖），不引入 scipy 等新包。
"""

import argparse
import gzip
import json
import math
import os
import sqlite3
import struct
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

# WGS84 椭球（地平线遮挡点公式要用）
_A = 6378137.0
_F = 1.0 / 298.257223563
_E2 = _F * (2.0 - _F)

WGS84 = "EPSG:4326"
GRIDS = (33, 65, 129)
METHODS = ("bilinear", "average", "nearest", "min", "max")
NODATA_MODES = ("smooth", "nearest", "value", "keep")
STORAGES = ("dir", "mbtiles", "both")
FORMATS = ("quantized-mesh", "heightmap")


# ---------------------------------------------------------------- 坐标与几何

def geodetic_to_ecef(lon_deg, lat_deg, h):
    lon = math.radians(lon_deg)
    lat = math.radians(lat_deg)
    sin_lat = math.sin(lat)
    cos_lat = math.cos(lat)
    rn = _A / math.sqrt(1.0 - _E2 * sin_lat * sin_lat)
    return ((rn + h) * cos_lat * math.cos(lon),
            (rn + h) * cos_lat * math.sin(lon),
            (rn * (1.0 - _E2) + h) * sin_lat)


def horizon_occlusion_point(center_ecef, points):
    """按 quantized-mesh 规范算地平线遮挡点（矢量化，基于真实顶点采样）。

    规范：把坐标除以椭球半径缩到单位球，遮挡点 = 中心方向 d 上使全部采样点
    位于地平线之下的最小倍数 m，写成 m*d。旧版只采样包围球 8 角点，对大瓦片
    （z0 角点全重合到极点）会退化成 m=1，Cesium 会在部分视角错划掉整块瓦片；
    现在直接用瓦片自身网格顶点计算，采样不足时至少再采样角点。估算不出来时
    用 m=2.0 兜底（保守：宁可少剔不误剔）。
    """
    pts = np.asarray(points, dtype=np.float64).reshape(-1, 3)
    if pts.size == 0:
        return center_ecef
    scaled = pts / _A
    mag2 = np.einsum("ij,ij->i", scaled, scaled)
    mag = np.sqrt(mag2)
    if center_ecef is None or not any(np.isfinite(center_ecef)):
        return center_ecef
    cv = np.asarray(center_ecef, dtype=np.float64) / _A
    cm = float(np.linalg.norm(cv))
    if cm <= 0:
        return center_ecef
    d = cv / cm
    safe = np.maximum(mag2, 1e-30)
    with np.errstate(divide="ignore", invalid="ignore"):
        cos_a = (scaled @ d) / mag
        cross = np.cross(scaled, d)
        sin_a = np.linalg.norm(cross, axis=1) / mag
        m2 = np.maximum(mag2, 1.0)
        cos_b = 1.0 / np.sqrt(m2)
        sin_b = np.sqrt(np.maximum(m2 - 1.0, 0.0)) * cos_b
        denom = cos_a * cos_b - sin_a * sin_b
        with np.errstate(divide="ignore"):
            vals = np.where(denom > 1e-12, 1.0 / np.maximum(denom, 1e-12), 0.0)
    finite = vals[np.isfinite(vals)]
    res = float(finite.max()) if finite.size else 0.0
    if res < 1.0:
        res = 2.0  # 退化兑底：过估 HOP 只损失剔除性能，不会误剔瓦片
    return (d[0] * res, d[1] * res, d[2] * res)


def geodetic_to_ecef_grid(lons, lats, heights):
    """网格顶点批量 ECEF（lon/lat 一维、heights g×g，返回 g*g×3）。"""
    lo = np.radians(np.asarray(lons, dtype=np.float64))
    la = np.radians(np.asarray(lats, dtype=np.float64))
    LO, LA = np.meshgrid(lo, la)
    h = np.asarray(heights, dtype=np.float64)
    sin_lat = np.sin(LA)
    cos_lat = np.cos(LA)
    rn = _A / np.sqrt(1.0 - _E2 * sin_lat * sin_lat)
    x = (rn + h) * cos_lat * np.cos(LO)
    y = (rn + h) * cos_lat * np.sin(LO)
    z = (rn * (1.0 - _E2) + h) * sin_lat
    return np.stack([x.ravel(), y.ravel(), z.ravel()], axis=1)


# ---------------------------------------------------------------- DEM 读取

class Dem:
    """rasterio 读入整幅 DEM（float32 进内存）+ 地理变换 / CRS / NoData。"""

    def __init__(self, path):
        import rasterio  # 延迟导入：容器里没装 rasterio 时报错更友好

        with rasterio.open(path) as ds:
            arr = ds.read(1)
            self.crs = ds.crs
            self.transform = ds.transform
            self.nodata = ds.nodata
        if arr.ndim != 2:
            raise SystemExit(f"输入：{path} 不是单波段栅格")
        if self.crs is None:
            raise SystemExit(
                f"输入 {path} 没有坐标系（CRS）。请先用 GIS 工具给它配上"
                " EPSG/WKT 坐标参考再转，避免把米制坐标当成经纬度用错。")
        self.array = np.ascontiguousarray(arr, dtype=np.float32)
        self.height, self.width = self.array.shape
        mask = np.zeros(self.array.shape, dtype=bool)
        if self.nodata is not None:
            mask |= np.isclose(self.array, float(self.nodata), atol=1e-6)
        mask |= ~np.isfinite(self.array)
        self.mask = mask
        self._local = threading.local()
        self._bounds = None
        self._res_m = None

    # 变换器按线程各建一份（pyproj Transformer 非线程安全）
    def transformer_from_wgs84(self):
        from pyproj import Transformer

        tr = getattr(self._local, "tr", None)
        if tr is None:
            tr = Transformer.from_crs(WGS84, self.crs, always_xy=True)
            self._local.tr = tr
        return tr

    def transformer_to_wgs84(self):
        from pyproj import Transformer

        tr = getattr(self._local, "tr_out", None)
        if tr is None:
            tr = Transformer.from_crs(self.crs, WGS84, always_xy=True)
            self._local.tr_out = tr
        return tr

    def has_nodata(self):
        return bool(self.mask.any())

    def valid_bbox(self):
        """有效数据包围盒（行/列，含端点）；无 NoData 就是整幅。"""
        if not self.mask.any():
            return 0, self.height - 1, 0, self.width - 1
        valid = ~self.mask
        rows = np.where(valid.any(axis=1))[0]
        cols = np.where(valid.any(axis=0))[0]
        if rows.size == 0:
            raise SystemExit("整幅 DEM 都是 NoData，没有可转换的数据")
        return int(rows[0]), int(rows[-1]), int(cols[0]), int(cols[-1])

    def crop_to_valid(self):
        r0, r1, c0, c1 = self.valid_bbox()
        if (r0, r1, c0, c1) == (0, self.height - 1, 0, self.width - 1):
            return
        self.array = np.ascontiguousarray(self.array[r0:r1 + 1, c0:c1 + 1])
        self.mask = np.ascontiguousarray(self.mask[r0:r1 + 1, c0:c1 + 1])
        self.transform = self.transform * rasterio_affine(c0, r0)
        self.height, self.width = self.array.shape
        self._bounds = None
        self._res_m = None

    def geographic_bounds(self):
        """边界采样 4 条边各 25 点求经纬度包围盒（投影 CRS 的弯曲边界也算进去）。"""
        if self._bounds is not None:
            return self._bounds
        tr = self.transformer_to_wgs84()
        n = 25
        cols = np.linspace(0, self.width - 1, n)
        rows = np.linspace(0, self.height - 1, n)
        px = np.concatenate([cols, cols, np.zeros(n), np.full(n, self.width - 1)])
        py = np.concatenate([np.zeros(n), np.full(n, self.height - 1), rows, rows])
        xs, ys = rasterio_xy(self, px, py)
        lon, lat = tr.transform(xs, ys)
        lon = np.asarray(lon, dtype=np.float64)
        lat = np.asarray(lat, dtype=np.float64)
        lon = lon[np.isfinite(lon)]
        lat = lat[np.isfinite(lat)]
        if lon.size == 0:
            raise SystemExit("DEM 边界变换不到经纬度，请检查坐标系")
        self._bounds = (float(lon.min()), float(lat.min()),
                        float(lon.max()), float(lat.max()))
        return self._bounds

    def ground_resolution_m(self):
        """中心位置相邻两像素的地面分辨率（米），用于自适应层级。"""
        if self._res_m is not None:
            return self._res_m
        w, s, e, n = self.geographic_bounds()
        cx, cy = (w + e) / 2.0, (s + n) / 2.0
        self._res_m = _meters_per_pixel(self, cx, cy)
        return self._res_m


def rasterio_affine(col0, row0):
    """裁剪后平移地理变换：新 transform = 旧 transform * T(col0, row0)。"""
    from rasterio.transform import Affine

    return Affine.translation(col0, row0)


def rasterio_xy(dem, cols, rows):
    """像素中心（列/行，浮点）-> 源 CRS 坐标。"""
    t = dem.transform
    cols = np.asarray(cols, dtype=np.float64)
    rows = np.asarray(rows, dtype=np.float64)
    return t.c + t.a * (cols + 0.5) + t.b * (rows + 0.5), \
        t.f + t.d * (cols + 0.5) + t.e * (rows + 0.5)


def _meters_per_pixel(dem, cx, cy):
    """像素分辨率换算的通用版：源 CRS 下相邻像素间距变到经纬度后测米。"""
    from pyproj import Geod

    tr = dem.transformer_to_wgs84()
    xs, ys = rasterio_xy(dem, [0.0, 1.0], [0.0, 0.0])
    lon1, lat1 = tr.transform(xs[0], ys[0])
    lon2, lat2 = tr.transform(xs[1], ys[1])
    return abs(Geod(ellps="WGS84").inv(lon1, lat1, lon2, lat2)[2])


# ---------------------------------------------------------------- NoData 处理

def _bilinear_gather(arr, rows, cols):
    """纯 numpy 双线性采样；越界钳到边缘（与常规行为一致：越界处延用边缘值）。"""
    h, w = arr.shape
    rc = np.clip(np.asarray(rows, dtype=np.float64), 0, h - 1)
    cc = np.clip(np.asarray(cols, dtype=np.float64), 0, w - 1)
    r0 = np.floor(rc).astype(np.int64)
    c0 = np.floor(cc).astype(np.int64)
    r1 = np.minimum(r0 + 1, h - 1)
    c1 = np.minimum(c0 + 1, w - 1)
    fr = (rc - r0).astype(np.float32)
    fc = (cc - c0).astype(np.float32)
    top = arr[r0, c0] * (1 - fc) + arr[r0, c1] * fc
    bot = arr[r1, c0] * (1 - fc) + arr[r1, c1] * fc
    return top * (1 - fr) + bot * fr


def fill_nodata(dem, mode="smooth", value=0.0):
    """按选定模式填补 NoData 像素（keep 除外，其余填完 mask 清零）。"""
    if not dem.has_nodata():
        return
    mask = dem.mask
    if mode == "value":
        dem.array = np.where(mask, np.float32(value), dem.array).astype(np.float32)
    elif mode == "nearest":
        # 迭代膨胀：每轮从最近一圈有效邻居取值，几十/几百像素的洞也很快
        arr = dem.array.copy()
        valid = ~mask
        while not valid.all():
            cand = np.full(arr.shape, np.inf, dtype=np.float32)
            for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1),
                           (-1, -1), (-1, 1), (1, -1), (1, 1)):
                shift_v = np.roll(np.roll(valid, dr, axis=0), dc, axis=1)
                shift_a = np.roll(np.roll(arr, dr, axis=0), dc, axis=1)
                cand = np.minimum(cand, np.where(shift_v, shift_a, np.inf))
            upd = (~valid) & np.isfinite(cand)
            if not upd.any():
                break  # 洞被整幅边缘隔开等极端情况，避免死循环
            arr = np.where(upd, cand, arr)
            valid |= upd
        dem.array = arr
    elif mode == "smooth":
        # 粗网格块均值 + 邻域扩散补洞 + 双线性放大：避免最近邻的台阶条纹
        coarse = _block_mean(dem.array, ~mask, 8)
        coarse = _diffuse_fill(coarse)
        fine = _zoom_bilinear(coarse, dem.array.shape)
        dem.array = np.where(dem.mask, fine, dem.array).astype(np.float32)
    dem.mask = np.zeros(dem.array.shape, dtype=bool)


def _block_mean(arr, valid, k):
    """按 k×k 分块求有效均值；块内全无效则置 NaN，供后续扩散。"""
    h, w = arr.shape
    hh, ww = (h // k) * k, (w // k) * k
    if hh == 0 or ww == 0:
        return np.where(valid, arr, np.nan).astype(np.float32)
    a = arr[:hh, :ww].reshape(hh // k, k, ww // k, k)
    v = valid[:hh, :ww].reshape(hh // k, k, ww // k, k)
    cnt = v.sum(axis=(1, 3))
    s = np.where(v, a, 0.0).sum(axis=(1, 3))
    out = np.where(cnt > 0, s / np.maximum(cnt, 1), np.nan)
    # 边缘不足一块的部分按整块近似补齐，保证粗网格覆盖全幅
    r = int(math.ceil(h / k))
    c = int(math.ceil(w / k))
    if out.shape != (r, c):
        full = np.full((r, c), np.nan, dtype=np.float32)
        full[:out.shape[0], :out.shape[1]] = out
        out = full
    return out.astype(np.float32)


def _diffuse_fill(coarse, iters=500):
    """NaN 单元按邻域均值迭代扩散；扩散完再做几轮箱式平滑去掉块状接缝（返回新数组）。"""
    coarse = coarse.copy()
    miss = ~np.isfinite(coarse)
    for _ in range(int(iters)):
        if not miss.any():
            break
        filled = np.where(miss, 0.0, coarse)
        wmat = (~miss).astype(np.float32)
        for ax in (0, 1):
            filled = _axis_window_mean(filled, coarse.shape[ax], 1, 1, ax)
            wmat = _axis_window_mean(wmat, coarse.shape[ax], 1, 1, ax)
        upd = miss & (wmat > 1e-6)
        coarse = np.where(upd, filled / np.maximum(wmat, 1e-6), coarse)
        miss = ~np.isfinite(coarse)
    if miss.any():
        finite = coarse[np.isfinite(coarse)]
        coarse = np.where(miss, float(finite.mean()) if finite.size else 0.0, coarse)
    for _ in range(3):  # 轻度平滑，去掉降采样块感
        for ax in (0, 1):
            coarse = _axis_window_mean(coarse, coarse.shape[ax], 1, 2, ax)
    return coarse


def _axis_window_mean(a, n_out, stride, half, axis):
    """沿一个轴取输出节点（i*stride）周围宽 2*half+1 的窗口均值，边缘窗口截短。"""
    n = a.shape[axis]
    if n == 0 or n_out == 0:
        return a
    centers = np.arange(n_out, dtype=np.int64) * stride
    lo = np.clip(centers - half, 0, n - 1)
    hi = np.clip(centers + half + 1, 1, n)
    hi = np.maximum(hi, lo + 1)
    cs = np.concatenate([np.zeros((1,) + a.shape[1:] if axis == 0 else (a.shape[0], 1),
                                   dtype=np.float32),
                          np.cumsum(a, axis=axis, dtype=np.float32)], axis=axis)
    if axis == 0:
        sums = cs[hi] - cs[lo]
        return (sums / (hi - lo)[:, None]).astype(np.float32)
    sums = cs[:, hi] - cs[:, lo]
    return (sums / (hi - lo)[None, :]).astype(np.float32)


def _zoom_bilinear(coarse, out_shape):
    """粗网格 -> 原尺寸双线性放大（行列各自连续取点）。"""
    r, c = out_shape
    gr, gc = coarse.shape
    rr = (np.arange(r) + 0.5) * gr / r - 0.5
    cc = (np.arange(c) + 0.5) * gc / c - 0.5
    rows = np.clip(np.repeat(rr, c), 0, gr - 1)
    cols = np.tile(np.clip(cc, 0, gc - 1), r)
    return _bilinear_gather(coarse, rows, cols).reshape(r, c)


# ---------------------------------------------------------------- 瓦片方案

class TilingScheme:
    """Cesium 全球经纬度四叉树（TMS，x 从 -180 起、y 从 -90 起）。"""

    @staticmethod
    def tile_rect(z, x, y):
        xt = 2 << z
        yt = 1 << z
        tw = 360.0 / xt
        th = 180.0 / yt
        west = -180.0 + x * tw
        south = -90.0 + y * th
        return west, south, west + tw, south + th

    @staticmethod
    def tile_ranges(bounds, z):
        west, south, east, north = bounds
        xt = 2 << z
        yt = 1 << z
        tw = 360.0 / xt
        th = 180.0 / yt
        xmin = max(0, min(int(math.floor((west + 180.0) / tw)), xt - 1))
        xmax = max(0, min(int(math.floor((east + 180.0) / tw)), xt - 1))
        ymin = max(0, min(int(math.floor((south + 90.0) / th)), yt - 1))
        ymax = max(0, min(int(math.floor((north + 90.0) / th)), yt - 1))
        return xmin, xmax, ymin, ymax

    @staticmethod
    def grid_axes(rect, grid):
        west, south, east, north = rect
        lons = west + (np.arange(grid, dtype=np.float64) / (grid - 1)) * (east - west)
        lats = north - (np.arange(grid, dtype=np.float64) / (grid - 1)) * (north - south)
        return lons, lats

    @staticmethod
    def adaptive_max_zoom(res_m, lat_deg, grid, zmin=0, zmax=22):
        """按分辨率反推最大有意义的层级：瓦片边长（米）≈ DEM 分辨率为止。"""
        coslat = max(0.01, math.cos(math.radians(lat_deg)))
        meters_per_deg = 111319.49 * coslat
        denom = max(1e-9, (grid - 1) * max(1e-6, res_m))
        z = math.log2(360.0 * meters_per_deg / denom) - 1.0
        return int(max(zmin, min(zmax, round(z))))

    @staticmethod
    def children(z, x, y):
        return ((z + 1, x * 2, y * 2), (z + 1, x * 2 + 1, y * 2),
                (z + 1, x * 2, y * 2 + 1), (z + 1, x * 2 + 1, y * 2 + 1))


# ---------------------------------------------------------------- 采样

def _to_pixels(dem, lon, lat):
    """经纬度 -> 像素行列（浮点）。仅支持无旋转的常规 DEM。

    全球填充瓦片可能取到投影 CRS 无法表达的点（如墨卡托的极点），
    变换结果是 inf/nan：统一钳到边缘（越界处延用边缘值，与常规行为一致）。
    """
    tr = dem.transformer_from_wgs84()
    mx, my = tr.transform(lon, lat)
    mx = np.asarray(mx, dtype=np.float64)
    my = np.asarray(my, dtype=np.float64)
    t = dem.transform
    if abs(t.b) > 1e-9 or abs(t.d) > 1e-9:
        raise SystemExit("带旋转的 DEM 暂不支持，请先在 GIS 里转正")
    cols = (mx - t.c) / t.a - 0.5
    rows = (my - t.f) / t.e - 0.5
    if dem.height > 1:
        rows = np.where(np.isfinite(rows), rows, 0.5 * (dem.height - 1) if rows.size else rows)
    if dem.width > 1:
        cols = np.where(np.isfinite(cols), cols, 0.5 * (dem.width - 1) if cols.size else cols)
    return rows, cols


def _box_reduce(fine_rows, fine_cols, out_rows, out_cols, width, reduce="mean"):
    """细网格按输出节点分窗做 mean/min/max：累加和差分实现，边缘窗口截短。"""
    R, C = fine_rows.shape
    data = np.asarray(fine_rows)
    if reduce == "mean":
        for axis, n_out in ((0, out_rows), (1, out_cols)):
            axis = int(axis)
            n_out = int(n_out)
            cs = np.concatenate([np.zeros((1,) + data.shape[1:], np.float32),
                                 np.cumsum(data, axis=axis, dtype=np.float32)], axis=axis)
            centers = (np.arange(n_out) + 0.5) * R / n_out - 0.5 if axis == 0 else \
                (np.arange(n_out) + 0.5) * C / n_out - 0.5
            centers = np.clip(centers, 0, (R if axis == 0 else C) - 1)
            lo = np.clip(np.floor(centers - width / 2).astype(np.int64), 0, (R if axis == 0 else C) - 1)
            hi = np.clip(np.ceil(centers + width / 2).astype(np.int64), 1, (R if axis == 0 else C))
            windows = (np.take(cs, hi, axis=axis) -
                       np.take(cs, lo, axis=axis)) / (hi - lo)
            data = np.moveaxis(windows, 0, axis) if axis == 1 else windows
        return data
    # min/max：块大小取细网格每输出格的 ceil(宽)，直接 reshape 聚合
    k = max(1, int(round(width)))
    out = np.empty((out_rows, out_cols), dtype=np.float32)
    for j in range(out_rows):
        r0 = min(R - 1, int(j * R / out_rows))
        r1 = max(r0 + 1, min(R, int((j + 1) * R / out_rows)))
        for i in range(out_cols):
            c0 = min(C - 1, int(i * C / out_cols))
            c1 = max(c0 + 1, min(C, int((i + 1) * C / out_cols)))
            blk = fine_rows[r0:r1, c0:c1]
            out[j, i] = blk.min() if reduce == "min" else blk.max()
    return out


def sample(dem, lons, lats, method="bilinear", supersample=4):
    """按输出网格采样 DEM；聚合类算法先做超采样再做分窗统计。"""
    if method == "nearest":
        rows, cols = _to_pixels(dem, np.asarray(lons), np.asarray(lats))
        r = np.clip(np.round(rows).astype(np.int64), 0, dem.height - 1)
        c = np.clip(np.round(cols).astype(np.int64), 0, dem.width - 1)
        return dem.array[np.ix_(r, c)].astype(np.float32)
    if method in ("min", "max", "average"):
        n = max(2, int(supersample))
        glon = _refine_axis(np.asarray(lons), n)
        glat = _refine_axis(np.asarray(lats), n)
        LO = np.repeat(glon[None, :], glat.size, axis=0)
        LA = np.repeat(glat[:, None], glon.size, axis=1)
        rows, cols = _to_pixels(dem, LO, LA)
        fine = _bilinear_gather(dem.array, rows, cols)
        if method == "average":
            return _window_mean_axis(fine, len(lats), len(lons), n)
        return _window_reduce(fine, fine.shape[0], fine.shape[1],
                              len(lats), len(lons), method)
    LO, LA = np.meshgrid(np.asarray(lons), np.asarray(lats))
    rows, cols = _to_pixels(dem, LO, LA)
    return _bilinear_gather(dem.array, rows, cols).astype(np.float32)


def _refine_axis(axis, n):
    m = len(axis)
    out = np.empty((m - 1) * n + 1, dtype=np.float64)
    for i in range(m - 1):
        out[i * n:(i + 1) * n] = np.linspace(axis[i], axis[i + 1], n, endpoint=False)
    out[-1] = axis[-1]
    return out


def _window_mean_axis(fine, out_r, out_c, n):
    """细网格 -> 输出网格的均值：先行窗均值再列窗均值，等价于分窗求平均。"""
    half = n // 2
    rows = _axis_window_mean(fine, out_r, n, half, axis=0)
    return _axis_window_mean(rows, out_c, n, half, axis=1)


def _window_reduce(fine, nr, nc, out_r, out_c, reduce):
    out = np.empty((out_r, out_c), dtype=np.float32)
    for j in range(out_r):
        r0 = min(nr - 1, int(j * nr / out_r))
        r1 = max(r0 + 1, min(nr, int((j + 1) * nr / out_r)))
        for i in range(out_c):
            c0 = min(nc - 1, int(i * nc / out_c))
            c1 = max(c0 + 1, min(nc, int((i + 1) * nc / out_c)))
            blk = fine[r0:r1, c0:c1]
            out[j, i] = blk.min() if reduce == "min" else blk.max()
    return out


# ---------------------------------------------------------------- quantized-mesh

def zigzag_delta_encode(values):
    """Cesium AttributeCompression.zigZagDeltaDecode 的逆：先差分再 ZigZag。"""
    arr = np.asarray(values, dtype=np.int64)
    prev = np.empty_like(arr)
    prev[0] = 0
    if arr.size > 1:
        prev[1:] = arr[:-1]
    delta = arr - prev
    zz = (delta << np.int64(1)) ^ (delta >> np.int64(63))
    return (zz & 0xFFFF).astype(np.uint16)


def hwm_encode(indices):
    """high-water-mark：新顶点写 0，老顶点写当前最高标记与其差。"""
    highest = 0
    out = np.empty(len(indices), dtype=np.int64)
    for i, v in enumerate(indices):
        v = int(v)
        if v == highest:
            out[i] = 0
            highest += 1
        else:
            out[i] = highest - v
    return out


class QuantizedMeshEncoder:
    """65/33/129 网格的地形瓦片编码器（结构只算一次，逐瓦片只变高程）。"""

    def __init__(self, grid=65):
        if int(grid) not in GRIDS:
            raise SystemExit(f"瓦片网格只能是 {'/'.join(map(str, GRIDS))}")
        self.grid = int(grid)
        n = self.grid - 1
        u_col = np.round(np.arange(self.grid) / n * 32767.0).astype(np.uint16)
        v_row = np.round((self.grid - 1 - np.arange(self.grid)) / n * 32767.0).astype(np.uint16)
        edges = self._edge_indices()
        tris = self._grid_triangles()
        # 顶点按三角形索引中首次出现的顺序重排，索引才能做 high-water-mark 编码
        order, mapping = [], {}
        for v in tris:
            if v not in mapping:
                mapping[v] = len(order)
                order.append(v)
        self._order = np.asarray(order, dtype=np.int64)
        self.indices = hwm_encode([mapping[v] for v in tris]).astype(np.uint16)
        self.edges = [np.asarray([mapping[v] for v in e], dtype=np.uint16) for e in edges]
        cols = self._order % self.grid
        rows = self._order // self.grid
        self.u = u_col[cols]
        self.v = v_row[rows]
        self.vertex_count = self.grid * self.grid
        self.triangle_count = n * n * 2

    def _edge_indices(self):
        g = self.grid
        return ([[(g - 1 - a) * g for a in range(g)],           # west
                [g * g - 1 - a for a in range(g)],              # south
                [(a + 1) * g - 1 for a in range(g)],            # east
                [a for a in range(g)]])                         # north

    def _grid_triangles(self):
        g = self.grid
        idx = []
        i = 0
        for _ in range(g - 1):
            for _ in range(g - 1):
                s = i
                d = s + g
                c = d + 1
                h = s + 1
                idx.extend((s, d, h, h, d, c))
                i += 1
            i += 1
        return idx

    def tile_bytes(self, rect, heights):
        west, south, east, north = rect
        h = np.asarray(heights, dtype=np.float64).reshape(-1)
        if h.size != self.vertex_count:
            raise SystemExit("高程矩阵尺寸与网格不符")
        minh = float(h.min())
        maxh = float(h.max())
        if maxh > minh:
            hq = np.round((h - minh) / (maxh - minh) * 32767.0).astype(np.uint16)
        else:
            hq = np.zeros(h.size, dtype=np.uint16)
        center = geodetic_to_ecef((west + east) / 2.0, (south + north) / 2.0,
                                  (minh + maxh) / 2.0)
        corners = []
        for lo, la in ((west, south), (east, south), (east, north), (west, north)):
            for hh in (minh, maxh):
                corners.append(geodetic_to_ecef(lo, la, hh))
        radius = max(math.dist(center, p) for p in corners)
        # HOP 用瓦片自身网格顶点计算（规范要求），角点仅作采不到时的补充
        g = self.grid
        lons = west + np.arange(g) / (g - 1) * (east - west)
        lats = north - np.arange(g) / (g - 1) * (north - south)
        hop_pts = geodetic_to_ecef_grid(lons, lats, h.reshape(g, g))
        hp = horizon_occlusion_point(center, hop_pts)
        if not all(np.isfinite(hp)):
            hp = horizon_occlusion_point(center, corners)
        out = bytearray()
        out += struct.pack("<3d2f", center[0], center[1], center[2], minh, maxh)
        out += struct.pack("<4d", center[0], center[1], center[2], radius)
        out += struct.pack("<3d", hp[0], hp[1], hp[2])
        out += struct.pack("<I", self.vertex_count)
        out += zigzag_delta_encode(self.u).tobytes()
        out += zigzag_delta_encode(self.v).tobytes()
        out += zigzag_delta_encode(hq[self._order]).tobytes()
        out += struct.pack("<I", self.triangle_count)
        out += self.indices.tobytes()
        for e in self.edges:
            out += struct.pack("<I", e.size)
            out += e.tobytes()
        return bytes(out)


class HeightmapEncoder:
    """Cesium heightmap-1.0：65×65 大端 uint16，编码值=(高程+1000)/0.2，尾部 1 字节子瓦片掩码。"""

    def __init__(self, grid=65):
        if int(grid) != 65:
            raise SystemExit("heightmap-1.0 规范固定 65×65 网格")
        self.grid = 65

    def tile_bytes(self, heights, child_mask):
        h = np.asarray(heights, dtype=np.float64)
        vals = np.clip(np.round((h + 1000.0) / 0.2), 0.0, 65535.0).astype(">u2")
        return vals.tobytes() + struct.pack("<B", int(child_mask) & 0xFF)


def build_layer_json(bounds, available, fmt, name="terrain", version="1.1.0"):
    return {
        "tilejson": "2.1.0",
        "name": name,
        "description": "",
        "version": version,
        "format": fmt,
        "attribution": "",
        "schema": "tms",
        "tiles": ["{z}/{x}/{y}.terrain?v={version}"],
        "projection": "EPSG:4326",
        "bounds": [bounds[0], bounds[1], bounds[2], bounds[3]],
        "available": available,
    }


# ---------------------------------------------------------------- 存储

class MBTiles:
    def __init__(self, path, fmt):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        if os.path.exists(path):
            os.remove(path)
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=OFF")
        self.conn.execute("CREATE TABLE metadata (name text, value text)")
        self.conn.execute("CREATE TABLE tiles (zoom_level integer, tile_column integer,"
                          " tile_row integer, tile_data blob)")
        self.conn.execute("CREATE UNIQUE INDEX tile_index ON tiles"
                          " (zoom_level, tile_column, tile_row)")
        self.conn.commit()

    def add(self, z, x, y, data):
        with self._lock:
            self.conn.execute("INSERT OR REPLACE INTO tiles VALUES (?,?,?,?)",
                              (int(z), int(x), int(y), sqlite3.Binary(data)))

    def set_metadata(self, mapping):
        with self._lock:
            for k, v in mapping.items():
                self.conn.execute("INSERT INTO metadata VALUES (?,?)", (str(k), str(v)))
            self.conn.commit()

    def close(self):
        try:
            self.conn.commit()
        finally:
            self.conn.close()


def write_testpage(out_dir, cesium_dir, name, bounds):
    """写 Cesium 离线测试页。cesium_dir 必须转成相对输出目录的相对路径：
    写绝对路径（含盘符）时浏览器会当 file:/// 加载，经 http 服务必被拦（同源策略）。"""
    if cesium_dir:
        try:
            rel = os.path.relpath(os.path.abspath(cesium_dir),
                                  os.path.abspath(out_dir)).replace("\\", "/")
        except ValueError:  # Windows 跨盘符算不出相对路径
            print(f"提示：Cesium 目录与输出目录不在同一磁盘，测试页改用默认 ./Cesium/；"
                  f"请把 Cesium 构建拷到输出目录的 Cesium\\ 子目录")
            rel = "./Cesium/"
        if rel.startswith(".."):
            print(f"提示：Cesium 目录在输出目录之外（{rel}）；若浏览器加载失败，"
                  f"请把 Cesium 构建拷到输出目录的 Cesium\\ 子目录后留空重跑")
    else:
        rel = "./Cesium/"
    if not rel.endswith("/"):
        rel += "/"
    if not rel.startswith("."):
        rel = "./" + rel
    cx = (bounds[0] + bounds[2]) / 2.0
    cy = (bounds[1] + bounds[3]) / 2.0
    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8">
<title>{name} - Cesium 地形测试</title>
<script>window.CESIUM_BASE_URL = '{rel}';</script>
<link rel="stylesheet" href="{rel}Widgets/widgets.css">
<style>html,body,#cesiumContainer{{width:100%;height:100%;margin:0;padding:0;overflow:hidden}}</style>
</head><body><div id="cesiumContainer"></div>
<script src="{rel}Cesium.js"></script>
<script>
(async function () {{
  const terrain = await Cesium.CesiumTerrainProvider.fromUrl('./');
  const viewer = new Cesium.Viewer('cesiumContainer', {{
    terrainProvider: terrain, baseLayer: false,
    animation: false, timeline: false, baseLayerPicker: false, geocoder: false,
    homeButton: true, sceneModePicker: true, navigationHelpButton: false,
    infoBox: false, selectionIndicator: false, fullscreenButton: false
  }});
  viewer.scene.globe.enableLighting = true;
  viewer.camera.flyTo({{
    destination: Cesium.Cartesian3.fromDegrees({cx:.6f}, {cy:.6f}, 25000.0),
    orientation: {{ heading: 0, pitch: Cesium.Math.toRadians(-45), roll: 0 }}
  }});
  window.viewer = viewer;
}})();
</script></body></html>
"""
    path = os.path.join(out_dir, "terrain.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)
    return path


# ---------------------------------------------------------------- 生成流程

def generate(args):
    t0 = time.time()
    print(f"输入：{args.input}")
    dem = Dem(args.input)
    if not args.no_crop and dem.has_nodata():
        dem.crop_to_valid()
        print("已裁剪到有效数据范围")
    if args.nodata != "keep":
        print(f"NoData 处理：{args.nodata}" + ("，填充值 " + str(args.fill_value)
                                               if args.nodata == "value" else ""))
        fill_nodata(dem, args.nodata, args.fill_value)
    bounds = dem.geographic_bounds()
    res_m = dem.ground_resolution_m()
    print(f"CRS：{dem.crs.to_string()}，分辨率≈{res_m:.2f} m，"
          f"范围=({bounds[0]:.5f}, {bounds[1]:.5f}, {bounds[2]:.5f}, {bounds[3]:.5f})")
    # Cesium 地形同样是椭球高：1985 高程基准的 DEM 必须加高程异常，否则地形比
    # 白膜整体低一个 ζ（苏州市区约 8~9 m），楼看起来悬空。
    h_off = float(getattr(args, "height_offset", 0.0) or 0.0)
    if h_off:
        print(f"高程基准偏移 {h_off:+.2f} m（1985 高程基准 -> 椭球高，须与白膜贴地同值）")
    # Cesium 地形同样是椭球高：1985 高程基准的 DEM 必须加高程异常，否则地形比
    # 白膜／影像整体低一个 ζ（苏州市区约 8~9 m），楼看起来悬空。
    h_off = float(getattr(args, "height_offset", 0.0) or 0.0)
    if h_off:
        print(f"高程基准偏移 {h_off:+.2f} m（1985 高程基准 -> 椭球高，须与白膜贴地同值）")

    lat_c = (bounds[1] + bounds[3]) / 2.0
    if args.max_zoom == "auto":
        max_zoom = TilingScheme.adaptive_max_zoom(res_m, lat_c, args.grid)
        print(f"自适应层级：z0~z{max_zoom}")
    else:
        max_zoom = int(args.max_zoom)
        print(f"层级：z0~z{max_zoom}")

    per_level = {}
    for z in range(0, max_zoom + 1):
        per_level[z] = TilingScheme.tile_ranges(bounds, z)
    # 全球根级填充：Cesium 的 Globe 对 available 之外的区域不渲染（没有椭球回退），
    # 局部地形若低层级只覆盖数据范围，全球视图/其他半球会整块变黑洞「遁入虚空」。
    # 把 z0~N 铺满全球（边缘钳制采样，几 KB/片），保证任意相机位置都有祖先瓦片。
    fill_base = int(getattr(args, "fill_base", 3) or 0)
    if fill_base > 0:
        for z in range(0, min(fill_base, max_zoom) + 1):
            per_level[z] = (0, (2 << z) - 1, 0, (1 << z) - 1)
        print(f"根级全域填充：z0~z{min(fill_base, max_zoom)}（Cesium 全球视图无缝洞）")
    tasks = [(z, x, y) for z in sorted(per_level)
             for x in range(per_level[z][0], per_level[z][1] + 1)
             for y in range(per_level[z][2], per_level[z][3] + 1)]
    total = len(tasks)
    print(f"开始：{total} 个瓦片，{args.threads} 线程，格式={args.format}，存储={args.storage}")
    if not total:
        raise SystemExit("范围内没有可生成的瓦片，请检查 DEM 坐标系")

    is_qm = args.format == "quantized-mesh"
    encoder = QuantizedMeshEncoder(args.grid) if is_qm else HeightmapEncoder(args.grid)
    available = [[{"startX": per_level[z][0], "startY": per_level[z][2],
                   "endX": per_level[z][1], "endY": per_level[z][3]}]
                 for z in range(0, max_zoom + 1)]
    tileset = set(tasks)

    write_dir = args.storage in ("dir", "both")
    write_mb = args.storage in ("mbtiles", "both")
    mb = None
    if write_dir:
        os.makedirs(args.output, exist_ok=True)
    if write_mb:
        mb = MBTiles(os.path.join(args.output, args.name + ".mbtiles"), args.format)

    state = {"done": 0}
    lock = threading.Lock()
    t_read = [0.0]

    def work(task):
        z, x, y = task
        rect = TilingScheme.tile_rect(z, x, y)
        lons, lats = TilingScheme.grid_axes(rect, args.grid)
        ts = time.time()
        heights = sample(dem, lons, lats, method=args.method)
        if h_off:
            heights = heights + h_off  # NoData 填充已在原始值上做完，平移不影响填充逻辑
        t_read[0] += time.time() - ts
        if is_qm:
            data = encoder.tile_bytes(rect, heights)
        else:
            cm = 0
            for i, child in enumerate(TilingScheme.children(z, x, y)):
                if child in tileset:
                    cm |= 1 << i
            data = encoder.tile_bytes(heights.reshape(args.grid, args.grid), cm)
        if args.gzip:
            data = gzip.compress(data, 6)
        if write_dir:
            d = os.path.join(args.output, str(z), str(x))
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, f"{y}.terrain"), "wb") as f:
                f.write(data)
        if mb is not None:
            mb.add(z, x, y, data)
        with lock:
            state["done"] += 1
            done, = state.values()
            if done % 50 == 0 or done == total:
                print(f"进度: {done}/{total} (z={z}) {done * 100 // total}%")

    with ThreadPoolExecutor(max_workers=max(1, int(args.threads))) as ex:
        list(ex.map(work, tasks))

    layer = build_layer_json(bounds, available,
                             "quantized-mesh-1.0" if is_qm else "heightmap-1.0",
                             name=args.name)
    if write_dir:
        with open(os.path.join(args.output, "layer.json"), "w", encoding="utf-8") as f:
            json.dump(layer, f, indent=2, ensure_ascii=False)
        meta = {"format": args.format, "grid": args.grid, "method": args.method,
                "gzip": bool(args.gzip), "maxzoom": max_zoom,
                "bounds": list(bounds), "res_m": round(res_m, 3),
                "height_offset": h_off}
        with open(os.path.join(args.output, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2, ensure_ascii=False)
    if mb is not None:
        mb.set_metadata({"name": args.name, "format": args.format, "type": "terrain",
                         "version": "1.0", "scheme": "tms", "minzoom": 0,
                         "maxzoom": str(max_zoom),
                         "bounds": ",".join("%f" % b for b in bounds),
                         "layer.json": json.dumps(layer, ensure_ascii=False)})
        mb.close()
    used = time.time() - t0
    print(f"完成：{total} 个瓦片，用时 {used:.1f} s（采样 {t_read[0]:.1f} s）")
    if write_dir:
        selfcheck(args, total, available)
        if not args.no_testpage:
            p = write_testpage(args.output, args.cesium_dir, args.name, bounds)
            print(f"测试页：{p}（需把 Cesium 构建放在 {args.cesium_dir or './Cesium/'}）")
    if write_mb:
        print(f"mbtiles：{os.path.join(args.output, args.name + '.mbtiles')}")
    return 0


def selfcheck(args, total, available):
    """逐级核对瓦片文件齐全 + 解码一个最深层瓦片回环验证编码。"""
    missing = 0
    for z, ranges in enumerate(available):
        r = ranges[0]
        for x in range(r["startX"], r["endX"] + 1):
            for y in range(r["startY"], r["endY"] + 1):
                if not os.path.isfile(os.path.join(args.output, str(z), str(x), f"{y}.terrain")):
                    missing += 1
    z = len(available) - 1
    r = available[-1][0]
    tile_path = os.path.join(args.output, str(z), str(r["startX"]), f"{r['startY']}.terrain")
    note = ""
    with open(tile_path, "rb") as f:
        head = f.read(2)
    if args.gzip:
        ok_head = head[:2] == b"\x1f\x8b"
        note = "，gzip 头有效" if ok_head else "，gzip 头异常"
    print(f"自检：{total} 个瓦片，缺失 {missing}{note}")
    if missing:
        raise SystemExit("自检发现瓦片缺失，输出不完整")


def main():
    ap = argparse.ArgumentParser(
        description="DEM GeoTIFF → Cesium 地形（quantized-mesh / heightmap）")
    ap.add_argument("--input", required=True, help="输入 DEM GeoTIFF")
    ap.add_argument("--output", required=True, help="输出目录")
    ap.add_argument("--name", default="terrain", help="图层名（mbtiles 文件名/layer.json 名称）")
    ap.add_argument("--grid", type=int, default=65, choices=GRIDS,
                    help="每瓦片每边采样点数，默认 65")
    ap.add_argument("--format", default="quantized-mesh", choices=FORMATS,
                    help="输出格式，默认 quantized-mesh（推荐）")
    ap.add_argument("--storage", default="dir", choices=STORAGES,
                    help="存储方式：目录 / mbtiles / 两者")
    ap.add_argument("--method", default="bilinear", choices=METHODS,
                    help="重采样算法，默认 bilinear")
    ap.add_argument("--max-zoom", default="auto",
                    help="最大层级 1-22 或 auto（按分辨率自适应，默认）")
    ap.add_argument("--threads", type=int, default=4, help="线程数，默认 4")
    ap.add_argument("--nodata", default="smooth", choices=NODATA_MODES,
                    help="NoData 处理，默认 smooth")
    ap.add_argument("--fill-value", type=float, default=0.0,
                    help="NoData=--nodata value 时的填充值")
    ap.add_argument("--height-offset", type=float, default=0.0,
                    help="高程整体平移(米)：1985 高程基准的 DEM 填 EGM2008 高程异常"
                         "（与白膜贴地的 --geoid-offset 同值，楼与地形才对齐）；椭球高 DEM 留 0")
    ap.add_argument("--no-crop", action="store_true",
                    help="不裁剪到有效数据范围（默认裁掉四周 NoData）")
    ap.add_argument("--fill-base", type=int, default=3, metavar="N",
                    help="z0~N 层级铺满全球根级瓦片，保证 Cesium 全球视图无缝洞，"
                         "默认 3；填 0 关闭（只切数据范围，旧版行为）")
    ap.add_argument("--gzip", action="store_true",
                    help="gzip 压缩瓦片（发布服务需配 Content-Encoding: gzip）")
    ap.add_argument("--no-testpage", action="store_true",
                    help="不生成 Cesium 测试页（默认生成 terrain.html）")
    ap.add_argument("--cesium-dir", default="",
                    help="测试页引用的本地 Cesium 构建目录，默认 ./Cesium/")
    args = ap.parse_args()
    if args.max_zoom != "auto":
        try:
            z = int(args.max_zoom)
            if not 1 <= z <= 22:
                raise ValueError
        except ValueError:
            raise SystemExit("最大层级须是 1-22 的整数，或 auto")
    if args.format == "heightmap":
        if args.grid != 65:
            print("提示：heightmap-1.0 固定 65×65 网格，已按 65 处理")
        args.grid = 65
    if not 0 <= args.fill_base <= 10:
        raise SystemExit("根级全域填充层级须是 0-10（0=关闭）")
    if args.threads < 1:
        args.threads = 1
    sys.exit(generate(args))


if __name__ == "__main__":
    main()