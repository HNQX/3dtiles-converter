"""GCJ-02 影像纠偏回归：算法性质、GCP 构造、rasterio 转换精度、CLI、task_spec 拼装。

运行（仓库根目录，隔离虚拟环境）：
    .temp\\venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""

import math
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import task_spec

try:
    import numpy as np
    import rasterio
    from rasterio.transform import from_origin
except ImportError as exc:  # 全局环境缺 GIS 依赖时整体跳过，不报假失败
    raise unittest.SkipTest(f"缺少 GIS 依赖（请用 .temp/venv 运行）：{exc}")

import gcj_raster as g  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PI = math.pi
A = 6378245.0
EE = 0.00669342162296594323


def wgs2gcj(lon, lat):
    """标准正算（测试用，与 gcj2wgs 互逆）。"""
    if g._out_of_china(lon, lat):
        return lon, lat
    dlat = g._transform_lat(lon - 105.0, lat - 35.0)
    dlng = g._transform_lng(lon - 105.0, lat - 35.0)
    radlat = lat / 180.0 * PI
    magic = math.sin(radlat)
    magic = 1 - EE * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((A * (1 - EE)) / (magic * sqrtmagic) * PI)
    dlng = (dlng * 180.0) / (A / sqrtmagic * math.cos(radlat) * PI)
    return lon + dlng, lat + dlat


# 深圳一带的小窗口，合成数据用
LON0, LAT1 = 113.80, 22.70
DLON, DLAT = 0.10, 0.08
W = H = 128


def make_gcj_tif(path, mercator=False, bands=1):
    """GCJ 空间规则网格；像素值 = 10000*(真实WGS经纬度之和) + 波段号。

    值场在真实坐标下是线性的，双线性重采样零误差，输出值与期望之差直接反映
    warp 几何误差。
    """
    if mercator:
        gx0, gy1 = g.lonlat_to_mercator(LON0, LAT1)
        gx1, gy0 = g.lonlat_to_mercator(LON0 + DLON, LAT1 - DLAT)
        mx, my = (gx1 - gx0) / W, (gy1 - gy0) / H
        tr = from_origin(gx0, gy1, mx, my)
        crs = "EPSG:3857"
    else:
        tr = from_origin(LON0, LAT1, DLON / W, DLAT / H)
        crs = "EPSG:4326"
    data = np.empty((bands, H, W), dtype="float64")
    for i in range(H):
        for j in range(W):
            gx = tr.c + (j + 0.5) * tr.a + (i + 0.5) * tr.b
            gy = tr.f + (j + 0.5) * tr.d + (i + 0.5) * tr.e
            if mercator:
                glon, glat = g.mercator_to_lonlat(gx, gy)
            else:
                glon, glat = gx, gy
            wlon, wlat = g.gcj2wgs(glon, glat)
            for b in range(bands):
                data[b, i, j] = 10000.0 * (wlon + wlat) + b
    with rasterio.open(path, "w", driver="GTiff", width=W, height=H, count=bands,
                       dtype="float64", crs=crs, transform=tr, nodata=-9999.0) as dst:
        dst.write(data)
    return tr


def value_error_deg(out_path):
    """输出像素值 vs 像素中心真实坐标的线性期望，最大误差换算成度。"""
    with rasterio.open(out_path) as ds:
        tr = ds.transform
        arr = ds.read(1)
        h, w = arr.shape
        cols, rows = np.meshgrid(np.arange(w) + 0.5, np.arange(h) + 0.5)
        lon = tr.c + cols * tr.a + rows * tr.b
        lat = tr.f + cols * tr.d + rows * tr.e
        if ds.crs.to_epsg() == 3857:
            lon = lon / g.MERC * 180.0
            lat = lat / g.MERC * 180.0
            lat = 180.0 / np.pi * (2.0 * np.arctan(np.exp(lat * np.pi / 180.0)) - np.pi / 2.0)
        expect = 10000.0 * (lon + lat)
        valid = arr != ds.nodata
        valid[:2, :] = valid[-2:, :] = False
        valid[:, :2] = valid[:, -2:] = False
        return float(np.abs(arr[valid] - expect[valid]).max()) / 10000.0


class AlgorithmTests(unittest.TestCase):
    def test_out_of_china_passthrough(self):
        for lon, lat in ((0.0, 0.0), (139.6917, 35.6895), (-73.98, 40.75),
                         (135.05, 22.0), (113.0, 3.86)):
            self.assertEqual(g.gcj2wgs(lon, lat), (lon, lat))

    def test_roundtrip_within_approx_tolerance(self):
        # gcj2wgs 是一次迭代近似（与原工具一致），往返误差应在米级以内
        worst = 0.0
        for lon in (113.8, 116.4, 121.5, 104.0, 87.6):
            for lat in (22.6, 39.9, 31.2, 30.6, 43.8):
                glon, glat = wgs2gcj(lon, lat)
                rlon, rlat = g.gcj2wgs(glon, glat)
                worst = max(worst, abs(rlon - lon), abs(rlat - lat))
        self.assertLess(worst, 1e-4)  # ≈11 m 上限，实测 ~2.7 m

    def test_offset_nonzero_inside_china(self):
        lon, lat = 116.404, 39.915
        wlon, wlat = g.gcj2wgs(lon, lat)
        self.assertNotEqual((wlon, wlat), (lon, lat))
        self.assertLess(abs(wlon - lon), 0.02)
        self.assertLess(abs(wlat - lat), 0.02)

    def test_mercator_roundtrip(self):
        for lon, lat in ((113.8, 22.6), (116.4, 39.9), (87.6, 43.8)):
            x, y = g.lonlat_to_mercator(lon, lat)
            rlon, rlat = g.mercator_to_lonlat(x, y)
            self.assertAlmostEqual(rlon, lon, places=9)
            self.assertAlmostEqual(rlat, lat, places=9)


class BuildGcpsTests(unittest.TestCase):
    def test_grid_count_and_corners_4326(self):
        tr = from_origin(LON0, LAT1, DLON / W, DLAT / H)
        gcps, is_merc = g.build_gcps(tr, W, H, 4326, 12)
        self.assertFalse(is_merc)
        self.assertEqual(len(gcps), 144)
        first = gcps[0]  # (x=0, y=0) 左上角
        elon, elat = g.gcj2wgs(LON0, LAT1)
        self.assertAlmostEqual(first.x, elon, places=9)
        self.assertAlmostEqual(first.y, elat, places=9)
        self.assertEqual((first.col, first.row), (0.0, 0.0))

    def test_target_3857(self):
        tr = from_origin(LON0, LAT1, DLON / W, DLAT / H)
        gcps, _ = g.build_gcps(tr, W, H, 3857, 4)
        elon, elat = g.gcj2wgs(LON0, LAT1)
        ex, ey = g.lonlat_to_mercator(elon, elat)
        self.assertAlmostEqual(gcps[0].x, ex, places=3)
        self.assertAlmostEqual(gcps[0].y, ey, places=3)

    def test_mercator_source_detected(self):
        gx0, gy1 = g.lonlat_to_mercator(LON0, LAT1)
        tr = from_origin(gx0, gy1, 100.0, 100.0)
        gcps, is_merc = g.build_gcps(tr, W, H, 4326, 4)
        self.assertTrue(is_merc)
        glon, glat = g.mercator_to_lonlat(gx0, gy1)
        elon, elat = g.gcj2wgs(glon, glat)
        self.assertAlmostEqual(gcps[0].x, elon, places=9)
        self.assertAlmostEqual(gcps[0].y, elat, places=9)


class ConvertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.src = os.path.join(self.tmp.name, "gcj.tif")

    def test_lonlat_to_4326(self):
        make_gcj_tif(self.src, bands=2)
        out = os.path.join(self.tmp.name, "sub", "out.tif")  # 顺带验证自动建目录
        g.convert_tif(self.src, out, 4326, log=lambda s: None)
        with rasterio.open(out) as ds:
            self.assertEqual(ds.crs.to_epsg(), 4326)
            self.assertEqual(ds.count, 2)
            self.assertEqual(ds.compression.name.lower(), "lzw")
            self.assertTrue(ds.profile["tiled"])
            self.assertEqual(ds.nodata, -9999.0)
            b1, b2 = ds.read(1), ds.read(2)
            valid = b1 != -9999.0
            self.assertLess(float(np.abs((b2 - b1)[valid] - 1.0).max()), 1e-6)
        # GDAL TPS 在规则网格上的残差为米级（与原工具一致）：上限 1e-4 度≈11 m
        self.assertLess(value_error_deg(out), 1e-4)

    def test_lonlat_to_3857(self):
        make_gcj_tif(self.src)
        out = os.path.join(self.tmp.name, "out3857.tif")
        g.convert_tif(self.src, out, 3857, log=lambda s: None)
        with rasterio.open(out) as ds:
            self.assertEqual(ds.crs.to_epsg(), 3857)
        self.assertLess(value_error_deg(out), 1e-4)

    def test_mercator_source_to_4326(self):
        make_gcj_tif(self.src, mercator=True)
        out = os.path.join(self.tmp.name, "out_merc.tif")
        g.convert_tif(self.src, out, 4326, log=lambda s: None)
        with rasterio.open(out) as ds:
            self.assertEqual(ds.crs.to_epsg(), 4326)
        self.assertLess(value_error_deg(out), 1e-4)

    def test_same_in_out_rejected(self):
        make_gcj_tif(self.src)
        with self.assertRaises(ValueError):
            g.convert_tif(self.src, self.src, log=lambda s: None)

    def test_bad_epsg_rejected(self):
        make_gcj_tif(self.src)
        with self.assertRaises(ValueError):
            g.convert_tif(self.src, os.path.join(self.tmp.name, "o.tif"),
                          target_epsg=3858, log=lambda s: None)

    def test_bad_grid_rejected(self):
        make_gcj_tif(self.src)
        with self.assertRaises(ValueError):
            g.convert_tif(self.src, os.path.join(self.tmp.name, "o.tif"),
                          grid_size=1, log=lambda s: None)

    def test_multiband_original_warp_defaults(self):
        """多波段一次转换，保持原工具默认近似容差与双线程。"""
        make_gcj_tif(self.src, bands=4)
        out = os.path.join(self.tmp.name, "out_speed.tif")
        with mock.patch.object(g, "reproject", wraps=g.reproject) as warp:
            g.convert_tif(self.src, out, 4326, log=lambda s: None)
        self.assertEqual(warp.call_count, 1)
        kwargs = warp.call_args.kwargs
        self.assertNotIn("tolerance", kwargs)
        self.assertEqual(kwargs["num_threads"], 2)
        with rasterio.open(out) as ds:
            self.assertEqual(ds.count, 4)
        self.assertLess(value_error_deg(out), 1e-4)

    def test_no_georef_rejected(self):
        p = os.path.join(self.tmp.name, "plain.tif")
        with rasterio.open(p, "w", driver="GTiff", width=8, height=8, count=1,
                           dtype="uint8") as dst:
            dst.write(np.zeros((1, 8, 8), dtype="uint8"))
        with self.assertRaises(ValueError):
            g.convert_tif(p, os.path.join(self.tmp.name, "o.tif"), log=lambda s: None)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _run(self, *args):
        return subprocess.run(
            [sys.executable, os.path.join(ROOT, "gcj_raster.py"), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=dict(os.environ, PYTHONIOENCODING="utf-8"), cwd=ROOT, timeout=120)

    def test_cli_success(self):
        src = os.path.join(self.tmp.name, "gcj.tif")
        make_gcj_tif(src)
        out = os.path.join(self.tmp.name, "out.tif")
        p = self._run("--input", src, "--output", out, "--epsg", "4326")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("完成", p.stdout)
        self.assertTrue(os.path.isfile(out))

    def test_cli_missing_input(self):
        p = self._run("--input", os.path.join(self.tmp.name, "nope.tif"),
                      "--output", os.path.join(self.tmp.name, "o.tif"))
        self.assertEqual(p.returncode, 1)
        self.assertIn("错误", p.stdout)


class TaskSpecGcjTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.src = os.path.join(self.tmp.name, "gcj.tif")
        make_gcj_tif(self.src)
        self.out = os.path.join(self.tmp.name, "out.tif")

    def _v(self, **over):
        v = task_spec.spec(mode="gcj", tif_in=self.src, tif_out=self.out)
        v.update(over)
        return v

    def test_fields_defaults(self):
        for key, val in (("tif_in", ""), ("tif_out", ""), ("epsg", "4326"), ("grid", "12")):
            self.assertEqual(task_spec.FIELDS[key], val)

    def test_build_command(self):
        args, err = task_spec.build_command(self._v(epsg="3857", grid="16"))
        self.assertIsNone(err)
        self.assertEqual(args[2], task_spec.GCJ_SCRIPT)
        self.assertIn("--epsg", args)
        self.assertEqual(args[args.index("--epsg") + 1], "3857")
        self.assertEqual(args[args.index("--grid") + 1], "16")
        self.assertIn(self.src, args)
        self.assertIn(self.out, args)

    def test_out_dir_not_required(self):
        # gcj 模式不需要 3D Tiles 的输出目录字段
        args, err = task_spec.build_command(self._v(out=""))
        self.assertIsNone(err)
        self.assertIsNotNone(args)

    def test_missing_input(self):
        args, err = task_spec.build_command(self._v(tif_in=""))
        self.assertIsNone(args)
        self.assertIn("输入 TIF", err)

    def test_missing_output(self):
        args, err = task_spec.build_command(self._v(tif_out=""))
        self.assertIsNone(args)
        self.assertIn("输出 TIF", err)

    def test_bad_epsg(self):
        args, err = task_spec.build_command(self._v(epsg="3858"))
        self.assertIsNone(args)
        self.assertIn("EPSG", err)

    def test_bad_grid(self):
        args, err = task_spec.build_command(self._v(grid="abc"))
        self.assertIsNone(args)
        self.assertIn("控制点网格", err)

    def test_same_in_out(self):
        args, err = task_spec.build_command(self._v(tif_out=self.src))
        self.assertIsNone(args)
        self.assertIn("同一个文件", err)


if __name__ == "__main__":
    unittest.main()