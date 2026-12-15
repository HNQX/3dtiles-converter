"""DEM → Cesium 地形（第四页签）回归：编码回环、heightmap 规范、填充、CLI 端到端、命令拼装。

运行（仓库根目录，隔离虚拟环境）：
    .temp\\venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""

import json
import math
import os
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest

import numpy as np
import task_spec

try:
    import rasterio
    from affine import Affine

    import dem_terrain as dt
except ImportError as exc:
    raise unittest.SkipTest(f"缺少 GIS 依赖（请用 .temp/venv 运行）：{exc}")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def zigzag_delta_decode(zz):
    zz = np.asarray(zz, dtype=np.int64)
    delta = (zz >> 1) ^ -(zz & 1)
    return np.cumsum(delta)


def hwm_decode(codes):
    out = np.empty(len(codes), dtype=np.int64)
    highest = 0
    for i, c in enumerate(codes):
        c = int(c)
        if c == 0:
            out[i] = highest
            highest += 1
        else:
            out[i] = highest - c
    return out


def decode_qm(buf):
    off = 0
    cx, cy, cz, minh, maxh = struct.unpack_from("<3d2f", buf, off); off += 32
    bx, by, bz, br = struct.unpack_from("<4d", buf, off); off += 32
    hx, hy, hz = struct.unpack_from("<3d", buf, off); off += 24
    (nv,) = struct.unpack_from("<I", buf, off); off += 4
    u = np.frombuffer(buf, "<u2", nv, off); off += nv * 2
    v = np.frombuffer(buf, "<u2", nv, off); off += nv * 2
    h = np.frombuffer(buf, "<u2", nv, off); off += nv * 2
    (nt,) = struct.unpack_from("<I", buf, off); off += 4
    idx = np.frombuffer(buf, "<u2", nt * 3, off); off += nt * 6
    edges = []
    for _ in range(4):
        (ne,) = struct.unpack_from("<I", buf, off); off += 4
        edges.append(np.frombuffer(buf, "<u2", ne, off)); off += ne * 2
    assert off == len(buf)
    return dict(center=(cx, cy, cz), minh=minh, maxh=maxh, bsphere=(bx, by, bz, br),
                horizon=(hx, hy, hz), nv=nv, nt=nt, u=zigzag_delta_decode(u),
                v=zigzag_delta_decode(v), h=zigzag_delta_decode(h),
                idx=hwm_decode(idx), edges=edges)


def write_dem(path, w=250, h=250, hole=True):
    """合成 0.5°×0.5° DEM（EPSG:4326，31.3°N），可选 NoData 洞。"""
    lon0, lat1 = 120.1, 31.4
    sx = sy = 0.5 / w
    lons = lon0 + (np.arange(w) + 0.5) * sx
    lats = lat1 - (np.arange(h) + 0.5) * sy
    LO, LA = np.meshgrid(lons, lats)
    arr = (50.0 + 200.0 * np.exp(-(((LO - 120.2) / 0.03) ** 2 + ((LA - 31.3) / 0.02) ** 2))
           + 20.0 * (LO - lon0)).astype(np.float32)
    if hole:
        arr[100:130, 60:90] = -9999.0
    transform = Affine(sx, 0, lon0, 0, -sy, lat1)
    with rasterio.open(path, "w", driver="GTiff", width=w, height=h, count=1,
                       dtype="float32", crs="EPSG:4326", transform=transform,
                       nodata=-9999.0) as ds:
        ds.write(arr, 1)
    return arr


class EncoderTests(unittest.TestCase):
    def test_qmesh_roundtrip(self):
        enc = dt.QuantizedMeshEncoder(65)
        rect = (120.1, 31.2, 120.2, 31.3)
        g = enc.grid
        rng = np.random.default_rng(7)
        hs = rng.uniform(0, 500, (g, g)).astype(np.float32)
        buf = enc.tile_bytes(rect, hs)
        d = decode_qm(buf)
        self.assertEqual(d["nv"], g * g)
        self.assertEqual(d["nt"], (g - 1) ** 2 * 2)
        self.assertEqual(d["u"].min(), 0)
        self.assertEqual(d["u"].max(), 32767)
        self.assertEqual(d["v"].min(), 0)
        self.assertEqual(d["v"].max(), 32767)
        # 高程反量化后与输入误差不超过一个量化步
        minh, maxh = d["minh"], d["maxh"]
        hq = d["h"]
        self.assertLessEqual(hq.max(), 32767)
        back = minh + hq / 32767.0 * (maxh - minh)
        self.assertLess(np.abs(back.reshape(-1)[np.argsort(enc._order)]
                               - hs.reshape(-1)).max(), 0.1)
        # 索引落在顶点范围内，且顶点按首次出现顺序引入（HWM 可无损解回）
        self.assertGreaterEqual(d["idx"].min(), 0)
        self.assertLess(d["idx"].max(), d["nv"])
        firsts = []
        seen = set()
        for v in d["idx"]:
            if v not in seen:
                seen.add(v)
                firsts.append(v)
        self.assertEqual(firsts, sorted(firsts))
        # 四边索引贴合边界
        self.assertTrue((d["u"][d["edges"][0]] == 0).all())   # west
        self.assertTrue((d["v"][d["edges"][1]] == 0).all())    # south
        self.assertTrue((d["u"][d["edges"][2]] == 32767).all())  # east
        self.assertTrue((d["v"][d["edges"][3]] == 32767).all())  # north
        # 包围球与地平线点都是有效数（规范：不能是 NaN）
        self.assertFalse(any(math.isnan(c) for c in d["horizon"]))
        self.assertGreater(d["bsphere"][3], 0)

    def test_heightmap_spec_bytes(self):
        enc = dt.HeightmapEncoder(65)
        hs = np.full((65, 65), 17.0)
        buf = enc.tile_bytes(hs, 0b1111)
        self.assertEqual(len(buf), 65 * 65 * 2 + 1)
        vals = np.frombuffer(buf[:65 * 65 * 2], dtype=">u2")
        # Cesium 解码：h = 大端值*0.2 - 1000
        self.assertTrue(np.allclose(vals.astype(np.float64) * 0.2 - 1000.0, 17.0, atol=0.2))
        self.assertEqual(buf[-1], 0b1111)
        with self.assertRaises(SystemExit):
            dt.HeightmapEncoder(129)

    def test_tiling_scheme(self):
        self.assertEqual(dt.TilingScheme.tile_rect(0, 1, 0), (0.0, -90.0, 180.0, 90.0))
        self.assertEqual(dt.TilingScheme.tile_rect(1, 3, 1), (90.0, 0.0, 180.0, 90.0))
        b = (120.1, 31.2, 120.2, 31.3)
        self.assertEqual(dt.TilingScheme.tile_ranges(b, 5), (53, 53, 21, 21))
        # 自适应层级随分辨率变细而升高
        z1 = dt.TilingScheme.adaptive_max_zoom(90.0, 31.0, 65)
        z2 = dt.TilingScheme.adaptive_max_zoom(30.0, 31.0, 65)
        self.assertGreater(z2, z1)

    def test_layer_json_fields(self):
        layer = dt.build_layer_json((1, 2, 3, 4),
                                     [[{"startX": 0, "startY": 0, "endX": 1, "endY": 0}]],
                                     "quantized-mesh-1.0")
        self.assertEqual(layer["format"], "quantized-mesh-1.0")
        self.assertEqual(layer["schema"], "tms")
        self.assertEqual(layer["projection"], "EPSG:4326")
        self.assertEqual(layer["available"][0][0]["endX"], 1)


class FillTests(unittest.TestCase):
    def _dem_with_hole(self):
        class Fake:
            def has_nodata(self):
                return bool(self.mask.any())

        d = Fake()
        arr = np.ones((50, 50), dtype=np.float32)
        arr[:, :] = 10.0
        mask = np.zeros(arr.shape, dtype=bool)
        mask[20:30, 20:30] = True
        d.array = arr
        d.mask = mask
        return d, arr, mask

    def test_smooth_fill_finite_and_bounded(self):
        d, arr, mask = self._dem_with_hole()
        dt.fill_nodata(d, "smooth")
        self.assertFalse(np.isnan(d.array).any())
        self.assertGreaterEqual(float(d.array[mask].min()), 9.0)
        self.assertLessEqual(float(d.array[mask].max()), 11.0)
        self.assertFalse(d.mask.any())

    def test_nearest_and_value_fill(self):
        d, _, mask = self._dem_with_hole()
        dt.fill_nodata(d, "nearest")
        self.assertFalse(np.isnan(d.array).any())
        d2, _, _ = self._dem_with_hole()
        dt.fill_nodata(d2, "value", value=-3.5)
        self.assertTrue(np.allclose(d2.array[20:30, 20:30], -3.5))


class CliEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.dem = os.path.join(cls.tmp.name, "dem.tif")
        cls.arr = write_dem(cls.dem, hole=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _run(self, out, *extra):
        cmd = [sys.executable, "-u", os.path.join(ROOT, "dem_terrain.py"),
               "--input", self.dem, "--output", out, "--threads", "2",
               "--max-zoom", "10", "--no-testpage", *extra]
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        r = subprocess.run(cmd, capture_output=True, cwd=ROOT, env=env, timeout=180)
        return r

    def test_qmesh_cli_end_to_end(self):
        out = os.path.join(self.tmp.name, "out_qm")
        r = self._run(out)
        self.assertEqual(r.returncode, 0, r.stdout[-2000:] + r.stderr[-2000:])
        layer = json.load(open(os.path.join(out, "layer.json"), encoding="utf-8"))
        self.assertEqual(layer["format"], "quantized-mesh-1.0")
        # z0--z3 全域填充：任何半球都有根瓦片，Cesium 全球视图不再有空白半球
        for z in range(4):
            rr = layer["available"][z][0]
            self.assertEqual((rr["startX"], rr["endX"], rr["startY"], rr["endY"]),
                             (0, (2 << z) - 1, 0, (1 << z) - 1), f"z{z}")
        total = 0
        for z, ranges in enumerate(layer["available"]):
            rr = ranges[0]
            for x in range(rr["startX"], rr["endX"] + 1):
                for y in range(rr["startY"], rr["endY"] + 1):
                    p = os.path.join(out, str(z), str(x), f"{y}.terrain")
                    self.assertTrue(os.path.isfile(p), p)
                    total += 1
        self.assertGreater(total, 10)
        # 解一个最深层瓦片：NoData 已被平滑填充，不应再有 -9999
        z = len(layer["available"]) - 1
        rr = layer["available"][-1][0]
        buf = open(os.path.join(out, str(z), str(rr["startX"]),
                                f"{rr['startY']}.terrain"), "rb").read()
        d = decode_qm(buf)
        self.assertGreaterEqual(d["minh"], -900.0)
        self.assertLess(d["maxh"], 400.0)
        # HOP 基于顶点采样：z0 级瓦片（角点全部重合到极点）也必须有有效约束（模 > 1）
        z0 = open(os.path.join(out, "0", "1", "0.terrain"), "rb").read()
        d0 = decode_qm(z0)
        hop_norm = math.sqrt(sum(c * c for c in d0["horizon"]))
        self.assertGreater(hop_norm, 1.01)
        self.assertFalse(any(math.isnan(c) for c in d0["horizon"]))
        self.assertIn("根级全域填充".encode("utf-8"), r.stdout)
        self.assertIn(b"\xe8\x87\xaa\xe6\xa3\x80", r.stdout)  # 「自检」输出行
        # meta.json 齐全
        meta = json.load(open(os.path.join(out, "meta.json"), encoding="utf-8"))
        self.assertEqual(meta["format"], "quantized-mesh")

    def test_fill_base_zero_reproduces_old_scope(self):
        """--fill-base 0：低层级只切数据范围（旧版行为，Cesium 全球视图会有空洞）。"""
        out = os.path.join(self.tmp.name, "out_nofill")
        r = self._run(out, "--fill-base", "0")
        self.assertEqual(r.returncode, 0)
        layer = json.load(open(os.path.join(out, "layer.json"), encoding="utf-8"))
        rr = layer["available"][0][0]
        self.assertEqual(rr["startX"], 1)
        self.assertEqual(rr["endX"], 1)

    def test_heightmap_cli_forces_grid65(self):
        out = os.path.join(self.tmp.name, "out_hm")
        r = self._run(out, "--format", "heightmap", "--grid", "129")
        self.assertEqual(r.returncode, 0)
        layer = json.load(open(os.path.join(out, "layer.json"), encoding="utf-8"))
        self.assertEqual(layer["format"], "heightmap-1.0")
        rr = layer["available"][-1][0]
        buf = open(os.path.join(out, str(len(layer["available"]) - 1),
                                str(rr["startX"]), f"{rr['startY']}.terrain"), "rb").read()
        self.assertEqual(len(buf), 65 * 65 * 2 + 1)

    def test_height_offset_shifts_tiles(self):
        """--height-offset：同名瓦片逐顶点比基准产物高一个常量（1985 基准 -> 椭球高）。"""
        out0 = os.path.join(self.tmp.name, "off_base")
        out8 = os.path.join(self.tmp.name, "off_893")
        r0 = self._run(out0)
        r8 = self._run(out8, "--height-offset", "8.93")
        self.assertEqual(r0.returncode, 0)
        self.assertEqual(r8.returncode, 0)
        self.assertIn("高程基准偏移 +8.93".encode("utf-8"), r8.stdout)
        meta = json.load(open(os.path.join(out8, "meta.json"), encoding="utf-8"))
        self.assertAlmostEqual(meta["height_offset"], 8.93, places=3)
        self.assertAlmostEqual(
            json.load(open(os.path.join(out0, "meta.json"), encoding="utf-8"))["height_offset"],
            0.0, places=3)
        layer = json.load(open(os.path.join(out0, "layer.json"), encoding="utf-8"))
        z = len(layer["available"]) - 1
        rr = layer["available"][-1][0]
        rel = os.path.join(str(z), str(rr["startX"]), f"{rr['startY']}.terrain")
        d0 = decode_qm(open(os.path.join(out0, rel), "rb").read())
        d8 = decode_qm(open(os.path.join(out8, rel), "rb").read())
        # 量化网格不变，仅 min/max 平移：逐顶点高程差恒为偏移量
        self.assertEqual(d8["nv"], d0["nv"])
        self.assertAlmostEqual(d8["minh"], d0["minh"] + 8.93, places=2)
        self.assertAlmostEqual(d8["maxh"], d0["maxh"] + 8.93, places=2)
        hs0 = d0["minh"] + d0["h"] / 65535.0 * (d0["maxh"] - d0["minh"])
        hs8 = d8["minh"] + d8["h"] / 65535.0 * (d8["maxh"] - d8["minh"])
        self.assertTrue(np.allclose(hs8, hs0 + 8.93, atol=0.02),
                        f"max diff={np.max(np.abs(hs8 - hs0 - 8.93))}")

    def test_mbtiles_cli(self):
        out = os.path.join(self.tmp.name, "out_mb")
        r = self._run(out, "--storage", "both")
        self.assertEqual(r.returncode, 0)
        db = os.path.join(out, "terrain.mbtiles")
        self.assertTrue(os.path.isfile(db))
        conn = sqlite3.connect(db)
        meta = dict(conn.execute("SELECT name, value FROM metadata"))
        self.assertEqual(meta["format"], "quantized-mesh")
        cnt = conn.execute("SELECT COUNT(*) FROM tiles").fetchone()[0]
        self.assertGreater(cnt, 10)
        self.assertIn("layer.json", meta)
        conn.close()
        self.assertTrue(os.path.isdir(os.path.join(out, "10")))  # both：目录也写了


class CommandBuildTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.dem = os.path.join(cls.tmp.name, "dem.tif")
        write_dem(cls.dem, hole=False)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _v(self, **over):
        v = task_spec.spec(mode="terrain", terrain_dem=self.dem,
                           out=os.path.join(self.tmp.name, "o"), **over)
        return v

    def test_full_command(self):
        args, err = task_spec.build_command(self._v())
        self.assertIsNone(err)
        self.assertIn("dem_terrain.py", args[2])
        joined = " ".join(args)
        for flag in ("--input", "--output", "--format", "quantized-mesh",
                     "--grid", "65", "--method", "bilinear", "--storage", "dir",
                     "--max-zoom", "auto", "--nodata", "smooth"):
            self.assertIn(flag, joined)
        # 默认推荐项：裁剪、测试页开，gzip 关，根级填充默认 3 不传参
        self.assertNotIn("--no-crop", args)
        self.assertNotIn("--no-testpage", args)
        self.assertNotIn("--gzip", args)
        self.assertNotIn("--fill-base", args)
        # 关掉根级填充时显式传 --fill-base 0；越界给出中文错误
        args2a, err2a = task_spec.build_command(self._v(terr_fill_base="0"))
        self.assertIsNone(err2a)
        self.assertIn("--fill-base", args2a)
        self.assertEqual(args2a[args2a.index("--fill-base") + 1], "0")
        _, err7 = task_spec.build_command(self._v(terr_fill_base="12"))
        self.assertIn("根级", err7)

    def test_flags_and_validation(self):
        v = self._v(terr_gzip=True, terr_crop=False, terr_testpage=False,
                    terr_cesium_dir="D:/cesium")
        args, err = task_spec.build_command(v)
        self.assertIsNone(err)
        for flag in ("--gzip", "--no-crop", "--no-testpage", "--cesium-dir"):
            self.assertIn(flag, args)
        # heightmap 强制 65；非法层级/网格/算法给出中文错误
        v2 = self._v(terr_format="heightmap", terr_grid="129")
        args2, err2 = task_spec.build_command(v2)
        self.assertIsNone(err2)
        self.assertIn("--grid", args2)
        self.assertEqual(args2[args2.index("--grid") + 1], "65")
        self.assertEqual(v2["terr_grid"], "65")
        _, err3 = task_spec.build_command(self._v(terr_maxzoom="30"))
        self.assertIn("最大层级", err3)
        _, err4 = task_spec.build_command(self._v(terr_grid="64"))
        self.assertIn("瓦片网格", err4)
        _, err5 = task_spec.build_command(task_spec.spec(mode="terrain"))
        self.assertIn("输入 DEM", err5)
        v6 = self._v()
        v6["terrain_dem"] = os.path.join(self.tmp.name, "nope.tif")
        _, err6 = task_spec.build_command(v6)
        self.assertIn("找不到输入 DEM", err6)

    def test_geoid_offset_passthrough(self):
        # 界面「高程基准偏移」-> --height-offset；非数字给出中文错误
        args, err = task_spec.build_command(self._v(terr_geoid="8.93"))
        self.assertIsNone(err)
        self.assertIn("--height-offset", args)
        self.assertEqual(args[args.index("--height-offset") + 1], "8.93")
        self.assertIn("--height-offset", " ".join(args))
        _, err8 = task_spec.build_command(self._v(terr_geoid="abc"))
        self.assertIn("高程基准偏移", err8)
        # 留空不传（默认 0，旧产物行为不变）
        args0, err0 = task_spec.build_command(self._v())
        self.assertIsNone(err0)
        self.assertNotIn("--height-offset", args0)

    def test_count_terrain(self):
        self.assertEqual(task_spec.count_terrain(None), 0)
        self.assertEqual(task_spec.count_terrain(os.path.join(self.tmp.name, "missing")), 0)


class WriteTestpageTests(unittest.TestCase):
    def test_absolute_cesium_dir_becomes_relative(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            out = os.path.join(tmp.name, "out")
            os.makedirs(out, exist_ok=True)
            os.makedirs(os.path.join(out, "Cesium"), exist_ok=True)
            dt.write_testpage(out, os.path.join(out, "Cesium"), "t", (1, 2, 3, 4))
            html = open(os.path.join(out, "terrain.html"), encoding="utf-8").read()
            self.assertNotIn(":\\\\", html)   # 不得出现盘符绝对路径（浏览器会当 file:// 拦截）
            self.assertIn("'./Cesium/'", html)  # 输出目录内的路径转成 ./Cesium/
            dt.write_testpage(out, "", "t", (1, 2, 3, 4))
            html2 = open(os.path.join(out, "terrain.html"), encoding="utf-8").read()
            self.assertIn("'./Cesium/'", html2)
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()