"""带自动纠偏的 SHP -> 3D Tiles 生成脚本（配合 fanvanzh/3dtiles 的 _3dtile.exe）。

工具本身把经纬度映射到一个写死常数的切平面上：
    x = rad(lon - lon0) / 1.56785e-7 * cos(rad(lat0))      # tileset.cpp longti_to_meter
    y = rad(lat - lat0) / 1.57891e-7                        # tileset.cpp lati_to_meter
    z = 顶点Z，根节点原点高度按 0 处理
两个常数既不是 WGS84 的子午圈曲率半径也不是卯酉圈半径，且整个图层共用一个平面，
所以产物会随离中心越远越偏（太原实测：市中心 24 m，bbox 角 550 m），楼底还会整体浮空。

本脚本在转换前把 SHP 顶点预畸变，使工具算出来的平面坐标正好等于该点真实 ENU：
    lon' = lon0 + deg(E * 1.56785e-7 / cos(rad(lat0)))
    lat' = lat0 + deg(N * 1.57891e-7)
    z'   = U + C            # C 把最小 z 抬到非负（工具假定最低高度 0）
再把根 transform 的平移改成 ECEF(lon0, lat0, -C)，与 C 精确抵消。
平面原点必须等于工具自己算的 bbox 中心，所以这里对原点做定点迭代直到自洽。

不传 --dem 时地面高取 0，即楼底贴椭球面（无 terrain provider 的场景就是贴地）；
传 --dem 时按顶点采样 DEM，楼底贴合地形起伏。
"""

import argparse
import json
import math
import os
import re
import subprocess
import sys

import numpy as np
import shapefile

A = 6378137.0
E2 = 6.6943799901413165e-3
K_LAT = 1.57891e-7   # 工具常数：rad -> m 的倒数（子午向）
K_LON = 1.56785e-7   # 工具常数：rad -> m 的倒数（东西向，再乘 cos(中心纬度)）
D2R = math.pi / 180.0
R2D = 180.0 / math.pi

# 转换器默认位置：优先脚本旁边的 bin/ 与脚本目录（便携包布局），最后回退旧安装位置
_BAT_CANDIDATES = [
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin", "convert-shp.bat"),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "convert-shp.bat"),
    r"C:\Users\WORK\Documents\tools\3dtiles-release\convert-shp.bat",
]


def _default_bat():
    for p in _BAT_CANDIDATES:
        if os.path.exists(p):
            return p
    return _BAT_CANDIDATES[0]


def ecef(lon, lat, h):
    """大地坐标 -> ECEF（numpy 广播）"""
    lam = np.radians(lon)
    phi = np.radians(lat)
    sp, cp = np.sin(phi), np.cos(phi)
    n = A / np.sqrt(1.0 - E2 * sp * sp)
    return np.stack(
        [(n + h) * cp * np.cos(lam), (n + h) * cp * np.sin(lam), (n * (1.0 - E2) + h) * sp],
        axis=-1,
    )


def enu_basis(lon0, lat0):
    """切平面原点的地东/地北/天顶单位向量"""
    lam, phi = lon0 * D2R, lat0 * D2R
    sl, cl, sp, cp = math.sin(lam), math.cos(lam), math.sin(phi), math.cos(phi)
    east = np.array([-sl, cl, 0.0])
    north = np.array([-sp * cl, -sp * sl, cp])
    up = np.array([cp * cl, cp * sl, sp])
    return east, north, up


def ecef_to_geodetic(x, y, z):
    """ECEF -> 大地经纬度与椭球高（Bowring 闭式解，迭代一次即够）"""
    lam = math.atan2(y, x)
    p = math.hypot(x, y)
    phi = math.atan2(z, p * (1.0 - E2))
    for _ in range(3):
        sp = math.sin(phi)
        n = A / math.sqrt(1.0 - E2 * sp * sp)
        h = p / math.cos(phi) - n
        phi = math.atan2(z, p * (1.0 - E2 * n / (n + h)))
    sp = math.sin(phi)
    n = A / math.sqrt(1.0 - E2 * sp * sp)
    return lam * R2D, phi * R2D, p / math.cos(phi) - n


def tool_forward(lon_w, lat_w, z_w, lon0, lat0, c_shift):
    """按工具的实际算法，把预畸变坐标正算回 ECEF，用于自校验"""
    x = np.radians(lon_w - lon0) / K_LON * math.cos(lat0 * D2R)
    y = np.radians(lat_w - lat0) / K_LAT
    east, north, up = enu_basis(lon0, lat0)
    origin = ecef(lon0, lat0, -c_shift)
    return (
        origin[..., 0] + x * east[0] + y * north[0] + z_w * up[0],
        origin[..., 1] + x * east[1] + y * north[1] + z_w * up[1],
        origin[..., 2] + x * east[2] + y * north[2] + z_w * up[2],
    )


def read_shapes(reader, bbox, limit, hi):
    """按 bbox / limit 取要素，返回 (rings列表, 楼高列表)"""
    rings, heights = [], []
    for shape_rec in reader.iterShapeRecords():
        shp, rec = shape_rec.shape, shape_rec.record
        if shp.shapeType not in (5, 15, 25):
            continue
        parts = list(shp.parts) + [len(shp.points)]
        outer = []
        for i in range(len(parts) - 1):
            seg = shp.points[parts[i]:parts[i + 1]]
            if not seg:
                continue
            if bbox and (
                max(p[0] for p in seg) < bbox[0]
                or min(p[0] for p in seg) > bbox[2]
                or max(p[1] for p in seg) < bbox[1]
                or min(p[1] for p in seg) > bbox[3]
            ):
                continue
            outer.append(seg)
        if not outer:
            continue
        h = rec[hi]
        rings.append(outer)
        heights.append(h)
        if limit and len(rings) >= limit:
            break
    return rings, heights


def dem_sampler(path, nodata_fallback=0.0):
    """返回按 (lon,lat) 数组批量采样高程的函数（栅格最近邻）"""
    import rasterio

    src = rasterio.open(path)
    data = src.read(1, masked=True)
    t = src.transform
    nodata = src.nodata
    print(f"DEM: {os.path.basename(path)} size={src.width}x{src.height} "
          f"res={abs(t.a):.6g}x{abs(t.e):.6g} nodata={nodata} crs={src.crs}")

    def sample(lons, lats):
        cols = np.floor((lons - t.c) / t.a).astype(np.int64)
        rows = np.floor((lats - t.f) / t.e).astype(np.int64)
        ok = (cols >= 0) & (cols < src.width) & (rows >= 0) & (rows < src.height)
        out = np.full(lons.shape, np.nan)
        vals = np.asarray(data[rows[ok], cols[ok]], dtype=float)
        if nodata is not None:
            vals[np.isnan(vals)] = nodata_fallback
        out[ok] = vals
        out[~ok] = nodata_fallback
        return np.nan_to_num(out, nan=nodata_fallback)

    return sample


def prep(shp_path, out_base, height_field, dem_path, geoid_offset, bbox, limit, margin):
    reader = shapefile.Reader(shp_path)
    fields = [f[0] for f in reader.fields[1:]]
    if height_field not in fields:
        raise SystemExit(f"字段 {height_field} 不存在，可用字段: {fields}")
    hi = fields.index(height_field)

    rings, heights = read_shapes(reader, bbox, limit, hi)
    if not rings:
        raise SystemExit("没有取到任何面要素")
    flat_lon = np.array([p[0] for r in rings for seg in r for p in seg])
    flat_lat = np.array([p[1] for r in rings for seg in r for p in seg])
    print(f"要素 {len(rings)} 个，顶点 {flat_lon.size} 个")

    ground = np.zeros(flat_lon.size)
    if dem_path:
        raw = dem_sampler(dem_path)(flat_lon, flat_lat)
        ground = raw + geoid_offset
        print(f"DEM 采样：min={raw.min():.1f} max={raw.max():.1f} "
              f"geoid_offset={geoid_offset:+.1f} -> 椭球高 min={ground.min():.1f} max={ground.max():.1f}")

    # 定点迭代：预畸变后的 bbox 中心必须等于工具使用的切平面原点
    lon0 = 0.5 * (float(min(flat_lon)) + float(max(flat_lon)))
    lat0 = 0.5 * (float(min(flat_lat)) + float(max(flat_lat)))
    for it in range(1, 9):
        east, north, up = enu_basis(lon0, lat0)
        d = ecef(flat_lon, flat_lat, ground) - ecef(lon0, lat0, 0.0)
        E = d[..., 0] * east[0] + d[..., 1] * east[1] + d[..., 2] * east[2]
        N = d[..., 0] * north[0] + d[..., 1] * north[1] + d[..., 2] * north[2]
        U = d[..., 0] * up[0] + d[..., 1] * up[1] + d[..., 2] * up[2]
        lon_w = lon0 + np.degrees(E * K_LON / math.cos(lat0 * D2R))
        lat_w = lat0 + np.degrees(N * K_LAT)
        clon = 0.5 * (float(lon_w.min()) + float(lon_w.max()))
        clat = 0.5 * (float(lat_w.min()) + float(lat_w.max()))
        drift = math.hypot((clon - lon0) * math.cos(lat0 * D2R), clat - lat0) * 111320.0
        print(f"原点迭代 {it}: lon0={lon0:.8f} lat0={lat0:.8f} 中心偏差={drift:.3f} m")
        if drift < 0.001:
            break
        lon0, lat0 = clon, clat

    c_shift = max(0.0, math.floor(-U.min()) + margin)
    z_w = U + c_shift

    # 自校验：预畸变坐标按工具算法正算回 ECEF，与真实位置比较
    idx = np.linspace(0, flat_lon.size - 1, min(2000, flat_lon.size)).astype(int)
    bx, by, bz = tool_forward(lon_w[idx], lat_w[idx], z_w[idx], lon0, lat0, c_shift)
    truth = ecef(flat_lon[idx], flat_lat[idx], ground[idx])
    err = np.linalg.norm(np.stack([bx - truth[..., 0], by - truth[..., 1], bz - truth[..., 2]]), axis=0)
    naive_e = np.radians(flat_lon[idx] - lon0) / K_LON * math.cos(lat0 * D2R)
    naive_n = np.radians(flat_lat[idx] - lat0) / K_LAT
    naive_err = np.hypot(naive_e - E[idx], naive_n - N[idx])
    print(f"纠偏后残差 max={err.max():.6f} m（不纠偏的话水平最大 {naive_err.max():.1f} m）")

    out_shp = out_base + ".shp"
    for ext in ("shp", "shx", "dbf"):
        p = out_base + "." + ext
        if os.path.exists(p):
            os.remove(p)
    w = shapefile.Writer(out_base, shapeType=shapefile.POLYGONZ)
    w.field(height_field, "N", 18, 8)
    pos = 0
    for segs, h in zip(rings, heights):
        if h is None:
            raise SystemExit("高度字段读取失败（DBF 字段数与预期不符）")
        out_segs, first_z = [], None
        for seg in segs:
            ring = []
            for k, p in enumerate(seg):
                z = float(z_w[pos + k])
                if first_z is None:
                    first_z = z
                ring.append((float(lon_w[pos + k]), float(lat_w[pos + k]), z))
            out_segs.append(ring)
            pos += len(seg)
        w.polyz(out_segs)
        w.record(first_z + float(h))
    w.close()

    src_prj = os.path.splitext(shp_path)[0] + ".prj"
    if os.path.exists(src_prj):
        with open(src_prj, "rb") as fh, open(out_base + ".prj", "wb") as gh:
            gh.write(fh.read())

    info = {
        "lon0": lon0, "lat0": lat0, "C": c_shift, "transform_height": -c_shift,
        "z_min": float(z_w.min()), "z_max": float(z_w.max()),
        "height_field": height_field, "features": len(rings), "vertices": int(flat_lon.size),
        "dem": dem_path or None, "geoid_offset": geoid_offset,
        "residual_max_m": float(err.max()),
    }
    print(f"输出 {out_shp}  C={c_shift}  z范围=[{z_w.min():.2f}, {z_w.max():.2f}]")
    return out_shp, info


def convert(bat, in_shp, out_dir, extra_args):
    os.makedirs(out_dir, exist_ok=True)
    cmd = [bat, "-f", "shape", "-i", in_shp, "-o", out_dir] + extra_args
    print("运行:", " ".join(cmd))
    r = subprocess.run(cmd, shell=False)
    if r.returncode != 0:
        raise SystemExit(f"转换失败，退出码 {r.returncode}")


def patch(tileset_json, info):
    with open(tileset_json, "r", encoding="utf-8") as fh:
        ts = json.load(fh)
    t = ts["root"]["transform"]
    got_lon, got_lat, got_h = ecef_to_geodetic(t[12], t[13], t[14])
    d = math.hypot((got_lon - info["lon0"]) * math.cos(math.radians(info["lat0"])), got_lat - info["lat0"]) * 111320.0
    print(f"工具实际原点 lon={got_lon:.8f} lat={got_lat:.8f} h={got_h:.3f}  与假设差 {d:.3f} m")
    if d > 1.0:
        raise SystemExit("原点不自洽，检查预畸变或 bbox 是否被工具改写")

    lon0, lat0, c_shift = info["lon0"], info["lat0"], info["C"]
    h = -c_shift
    old = [t[12], t[13], t[14]]
    # 平移必须与 ecef() 同源：内联重算漏过 z 分量的 +h 项，整组瓦片会被抬高 C·sin²φ
    t[12], t[13], t[14] = ecef(lon0, lat0, h)
    with open(tileset_json, "w", encoding="utf-8") as fh:
        json.dump(ts, fh)
    chk_lon, chk_lat, chk_h = ecef_to_geodetic(t[12], t[13], t[14])
    print(f"根 transform 平移: {old} -> {[round(v, 3) for v in (t[12], t[13], t[14])]}")
    print(f"改写后原点 h={chk_h:.3f} m（目标 {-c_shift:.3f}）")
    if abs(chk_h + c_shift) > 0.01:
        raise SystemExit("改写后原点高度不自洽")


def main():
    ap = argparse.ArgumentParser(description="SHP -> 3D Tiles，带切平面畸变自动纠偏")
    ap.add_argument("--shp", required=True, help="输入建筑轮廓 SHP（WGS84，高度字段为米）")
    ap.add_argument("--out", required=True, help="3D Tiles 输出目录")
    ap.add_argument("--height-field", default="Height", help="楼高字段名，默认 Height")
    ap.add_argument("--dem", default=None, help="DEM GeoTIFF；不传则楼底贴椭球面")
    ap.add_argument("--geoid-offset", type=float, default=0.0,
                    help="DEM 为正常高（如1985国家高程基准）时，加它转椭球高；太原 EGM2008 约 -19.6 m（可用 geoid_offset.py 查）")
    ap.add_argument("--bbox", default=None, help="只处理该范围 minx,miny,maxx,maxy（试跑用）")
    ap.add_argument("--limit", type=int, default=0, help="最多处理多少个要素（试跑用）")
    ap.add_argument("--margin", type=float, default=5.0, help="z 非负的安全余量米数")
    ap.add_argument("--bat",
                    default=_default_bat(),
                    help="convert-shp.bat 或 _3dtile.exe 路径，默认依次找脚本旁的 bin/、脚本目录、旧安装位置")
    ap.add_argument("--tool-args", default="--height Height --enable-lod --enable-simplify",
                    help="传给转换工具的附加参数")
    ap.add_argument("--work", default=None, help="中间 SHP 与 info.json 目录，默认输出目录旁的 _prep")
    ap.add_argument("--name", default=None, help="中间 SHP 的主文件名，默认取输入文件名")
    ap.add_argument("--no-convert", action="store_true", help="只做预处理，不调用转换工具")
    args = ap.parse_args()

    if not os.path.exists(args.shp):
        raise SystemExit(f"找不到 {args.shp}")
    bbox = tuple(float(v) for v in args.bbox.split(",")) if args.bbox else None
    if bbox and len(bbox) != 4:
        raise SystemExit("--bbox 需要 4 个数")

    stem = os.path.splitext(os.path.basename(args.shp))[0]
    work = args.work or os.path.join(os.path.dirname(os.path.abspath(args.out)), stem + "_prep")
    os.makedirs(work, exist_ok=True)
    out_base = os.path.join(work, args.name or stem + "_enu")

    in_shp, info = prep(args.shp, out_base, args.height_field, args.dem,
                       args.geoid_offset, bbox, args.limit, args.margin)
    with open(os.path.join(work, "info.json"), "w", encoding="utf-8") as fh:
        json.dump(info, fh, indent=2)

    if args.no_convert:
        print("--no-convert：跳过转换")
        return

    extra = args.tool_args.split()
    if "--height" in extra:
        extra[extra.index("--height") + 1] = args.height_field
    elif args.height_field != "Height":
        extra += ["--height", args.height_field]
    convert(args.bat, in_shp, args.out, extra)

    ts_json = os.path.join(args.out, "tileset.json")
    if not os.path.exists(ts_json):
        raise SystemExit(f"没找到 {ts_json}")
    patch(ts_json, info)

    b3dm = sum(1 for _, _, fs in os.walk(args.out) for f in fs if f.endswith(".b3dm"))
    print(f"完成：{b3dm} 个 b3dm，输出 {args.out}")
    print("图层 URL 形如 /localtile/test_tile/<相对D:/SGDownload/tiles>/tileset.json")


if __name__ == "__main__":
    sys.exit(main())
