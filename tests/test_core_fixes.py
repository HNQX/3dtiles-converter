"""核心修复回归：多环顶点编号、ge 缩放方向、自检失败退出、引擎解析、DEM 采样。

运行（仓库根目录，隔离虚拟环境）：
    .temp\\venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""

import json
import math
import os
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

import task_spec

try:
    import numpy as np
    import shapefile

    import build_3dtiles as core
    import shp_tiles
except ImportError as exc:  # 全局环境缺 GIS 依赖时整体跳过，不报假失败
    raise unittest.SkipTest(f"缺少 GIS 依赖（请用 .temp/venv 运行）：{exc}")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HAVE_RASTERIO = False
try:
    import rasterio  # noqa: F401
    from affine import Affine  # noqa: F401

    HAVE_RASTERIO = True
except ImportError:
    pass


def make_shp(path, features):
    """features: [(segs, height), ...]，segs 为闭合环列表，写 POLYGONZ。"""
    w = shapefile.Writer(os.path.splitext(path)[0], shapeType=shapefile.POLYGONZ)
    w.field("Height", "N", 18, 8)
    for segs, h in features:
        w.polyz([[tuple(p) + (0.0,) if len(p) == 2 else tuple(p) for p in seg] for seg in segs])
        w.record(h)
    w.close()


def square(x0, y0, size, cw=False):
    pts = [(x0, y0), (x0 + size, y0), (x0 + size, y0 + size), (x0, y0 + size)]
    if cw:
        pts = pts[::-1]
    return pts + [pts[0]]


def write_tileset(out_dir, root_ge=100.0, with_content=True, content_exists=True):
    os.makedirs(out_dir, exist_ok=True)
    root = {
        "boundingVolume": {"box": [0, 0, 0, 10, 0, 0, 0, 10, 0, 0, 0, 10]},
        "geometricError": root_ge,
    }
    if with_content:
        root["children"] = [{
            "content": {"uri": "t.b3dm"},
            "boundingVolume": {"box": [0, 0, 0, 5, 0, 0, 0, 5, 0, 0, 0, 5]},
            "geometricError": 0.0,
        }]
        if content_exists:
            with open(os.path.join(out_dir, "t.b3dm"), "wb") as fh:
                fh.write(b"b3dm-placeholder")
    ts = {"asset": {"version": "1.0"}, "geometricError": root_ge, "root": root}
    p = os.path.join(out_dir, "tileset.json")
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(ts, fh)
    return p


class RingGroupTests(unittest.TestCase):
    """修复 1：闭合环重复端点后的顶点编号推进 + 多部件/嵌套分组。"""

    def _groups(self, segs, start=0, local_off=0):
        # 平面坐标表要覆盖 start 之前的占位段，模拟要素在瓦片顶点表中的真实位置
        xs = [0.0] * start + [p[0] for s in segs for p in s]
        ys = [0.0] * start + [p[1] for s in segs for p in s]
        return shp_tiles._feature_groups(segs, start, local_off, xs, ys)

    def test_closed_ring_ids_advance_across_rings(self):
        segs = [square(0, 0, 10), square(2, 2, 2, cw=True)]
        groups = self._groups(segs)
        self.assertEqual(len(groups), 1)
        outer, hole = groups[0]
        # 旧 bug：两个环都从 0 编号 → [[0,1,2,3],[0,1,2,3]]
        self.assertEqual([p[2] for p in outer], [0, 1, 2, 3])
        self.assertEqual([p[2] for p in hole], [5, 6, 7, 8])
        self.assertGreater(shp_tiles._area(outer), 0)  # 外环逆时针
        self.assertLess(shp_tiles._area(hole), 0)      # 空洞顺时针

    def test_local_offset_applies_to_all_rings(self):
        segs = [square(0, 0, 10), square(2, 2, 2, cw=True)]
        groups = self._groups(segs, start=10, local_off=10)
        outer, hole = groups[0]
        self.assertEqual([p[2] for p in outer], [10, 11, 12, 13])
        self.assertEqual([p[2] for p in hole], [15, 16, 17, 18])

    def test_multipart_polygon_split_into_groups(self):
        segs = [square(0, 0, 10), square(20, 0, 10)]
        groups = self._groups(segs)
        # 旧 bug：最大环当外环、另一个部件被当成洞
        self.assertEqual(len(groups), 2)
        self.assertEqual([len(g) for g in groups], [1, 1])
        self.assertEqual([p[2] for p in groups[0][0]], [0, 1, 2, 3])
        self.assertEqual([p[2] for p in groups[1][0]], [5, 6, 7, 8])

    def test_island_inside_hole_is_own_group(self):
        segs = [square(0, 0, 20), square(5, 5, 10, cw=True), square(8, 8, 4)]
        groups = self._groups(segs)
        self.assertEqual(len(groups), 2)
        self.assertEqual(len(groups[0]), 2)          # 外环 + 洞
        self.assertEqual(len(groups[1]), 1)          # 洞中岛自成一组
        self.assertEqual([p[2] for p in groups[1][0]], [10, 11, 12, 13])

    def test_unclosed_rings_still_work(self):
        outer = square(0, 0, 10)[:-1]
        groups = self._groups([outer])
        self.assertEqual([p[2] for p in groups[0][0]], [0, 1, 2, 3])


class GeScaleTests(unittest.TestCase):
    """修复 2：factor 直接应用，不再取倒数。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = self.tmp.name

    def _root_ge(self):
        with open(os.path.join(self.out, "tileset.json"), encoding="utf-8") as fh:
            return json.load(fh)["geometricError"]

    def test_visible_km_factor_below_one_shrinks(self):
        write_tileset(self.out, root_ge=100.0)
        factor = 1000.0 / (100.0 * core.M_PER_GE)  # ≈0.171 < 1
        self.assertLess(factor, 1.0)
        args = types.SimpleNamespace(visible_km=1.0, ge_scale=0.0)
        core._finish_ge(args, self.out)
        # 旧 bug：应用 1/factor≈5.84 → ge 变成 584；正确应为 ≈17.1
        self.assertAlmostEqual(self._root_ge(), round(100.0 * factor, 3), places=2)
        self.assertLess(self._root_ge(), 100.0)

    def test_visible_km_factor_above_one_enlarges(self):
        write_tileset(self.out, root_ge=100.0)
        args = types.SimpleNamespace(visible_km=100.0, ge_scale=0.0)
        core._finish_ge(args, self.out)
        factor = 100000.0 / (100.0 * core.M_PER_GE)
        self.assertAlmostEqual(self._root_ge(), round(100.0 * factor, 3), places=1)
        self.assertGreater(self._root_ge(), 100.0)

    def test_ge_scale_applied_directly(self):
        write_tileset(self.out, root_ge=100.0)
        args = types.SimpleNamespace(visible_km=0.0, ge_scale=0.5)
        core._finish_ge(args, self.out)
        self.assertAlmostEqual(self._root_ge(), 50.0, places=3)

    def test_ge_scale_one_keeps_values(self):
        write_tileset(self.out, root_ge=100.0)
        args = types.SimpleNamespace(visible_km=0.0, ge_scale=1.0)
        core._finish_ge(args, self.out)
        self.assertAlmostEqual(self._root_ge(), 100.0, places=6)


class SelfCheckTests(unittest.TestCase):
    """修复 3：缺 tileset.json / 内容缺失时自检必须失败，report 非零退出。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_empty_dir_fails(self):
        self.assertFalse(core._self_check(self.tmp.name))
        with self.assertRaises(SystemExit):
            core.report(self.tmp.name)

    def test_missing_content_fails(self):
        write_tileset(self.tmp.name, content_exists=False)
        self.assertFalse(core._self_check(self.tmp.name))
        with self.assertRaises(SystemExit):
            core.report(self.tmp.name)

    def test_valid_output_passes(self):
        write_tileset(self.tmp.name)
        self.assertTrue(core._self_check(self.tmp.name))
        core.report(self.tmp.name)  # 不应抛异常


class CommandTests(unittest.TestCase):
    """修复 4/5：auto+glb 解析、native 拒绝只预处理、OSGB/native 可见距离生效。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.shp = os.path.join(cls.tmp.name, "bldg.shp")
        make_shp(cls.shp, [([square(112.5, 37.8, 0.001)], 10.0)])
        cls.osgb = os.path.join(cls.tmp.name, "osgb")
        os.makedirs(os.path.join(cls.osgb, "Data"))
        cls.bat = os.path.join(cls.tmp.name, "convert-shp.bat")
        with open(cls.bat, "w") as fh:
            fh.write("@echo off\n")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _spec(self, **over):
        base = dict(shp=self.shp, out=os.path.join(self.tmp.name, "out"))
        base.update(over)
        return task_spec.spec(**base)

    def test_auto_glb_resolves_to_native_even_with_tool(self):
        with mock.patch.object(task_spec, "tool_ready", return_value=True):
            self.assertEqual(task_spec.resolve_engine("auto", "glb"), "native")
            v = self._spec(engine="auto", out_format="glb")
            args, err = task_spec.build_command(v)
        self.assertIsNone(err)
        self.assertEqual(v["engine"], "native")  # 解析结果回写，界面快照一致
        self.assertEqual(args[args.index("--engine") + 1], "native")
        self.assertEqual(args[args.index("--out-format") + 1], "glb")
        # native 下附加参数被清空，不再静默失效
        self.assertFalse(any(a.startswith("--tool-args") for a in args))
        self.assertIn("--tile-size", args)

    def test_textured_styles_auto_select_native_with_tool_ready(self):
        for style in ("textured", "civic", "fresh", "neon", "ice", "futuristic"):
            with self.subTest(style=style), \
                    mock.patch.object(task_spec, "tool_ready", return_value=True):
                v = self._spec(engine="auto", building_style=style)
                args, err = task_spec.build_command(v)
                self.assertIsNone(err)
                self.assertEqual(v["engine"], "native")
                self.assertEqual(args[args.index("--building-style") + 1], style)
                self.assertEqual(args[args.index("--engine") + 1], "native")

    def test_textured_styles_reject_explicit_tool(self):
        for style in ("textured", "civic", "fresh", "neon", "ice", "futuristic"):
            with self.subTest(style=style), \
                    mock.patch.object(task_spec, "tool_ready", return_value=True):
                v = self._spec(engine="tool", building_style=style, bat=self.bat)
                args, err = task_spec.build_command(v)
                self.assertIsNone(args)
                self.assertIn("Python", err)

    def test_auto_b3dm_uses_tool_when_ready(self):
        with mock.patch.object(task_spec, "tool_ready", return_value=True), \
                mock.patch.object(task_spec, "default_bat", return_value=self.bat):
            v = self._spec(engine="auto")
            args, err = task_spec.build_command(v)
        self.assertIsNone(err)
        self.assertEqual(v["engine"], "tool")
        self.assertEqual(args[args.index("--engine") + 1], "tool")

    def test_native_no_convert_rejected(self):
        v = self._spec(engine="native", no_convert=True)
        args, err = task_spec.build_command(v)
        self.assertIsNone(args)
        self.assertIn("预处理", err)

    def test_tool_no_convert_allowed(self):
        with mock.patch.object(task_spec, "tool_ready", return_value=True), \
                mock.patch.object(task_spec, "default_bat", return_value=self.bat):
            v = self._spec(engine="tool", no_convert=True)
            args, err = task_spec.build_command(v)
        self.assertIsNone(err)
        self.assertIn("--no-convert", args)

    def test_native_visible_km_passed(self):
        v = self._spec(engine="native", visible_km="10")
        args, err = task_spec.build_command(v)
        self.assertIsNone(err)
        self.assertEqual(args[args.index("--visible-km") + 1], "10.0")

    def test_native_workers_passed_and_validated(self):
        args, err = task_spec.build_command(self._spec(engine="native", workers="3"))
        self.assertIsNone(err)
        self.assertEqual(args[args.index("--workers") + 1], "3")

        args, err = task_spec.build_command(self._spec(engine="native", workers="-1"))
        self.assertIsNone(args)
        self.assertIn("非负整数", err)

    def test_osgb_visible_km_passed(self):
        with mock.patch.object(task_spec, "tool_ready", return_value=True), \
                mock.patch.object(task_spec, "default_bat", return_value=self.bat):
            v = task_spec.spec(mode="osgb", osgb=self.osgb,
                               out=os.path.join(self.tmp.name, "out"),
                               engine="auto", visible_km="10")
            args, err = task_spec.build_command(v)
        self.assertIsNone(err)
        # 旧 bug：OSGB 命令行根本不传 --visible-km，界面填了也白填
        self.assertEqual(args[args.index("--visible-km") + 1], "10.0")

    def test_osgb_native_rejected(self):
        v = task_spec.spec(mode="osgb", osgb=self.osgb,
                           out=os.path.join(self.tmp.name, "out"), engine="native")
        args, err = task_spec.build_command(v)
        self.assertIsNone(args)
        self.assertIn("OSGB", err)


@unittest.skipUnless(HAVE_RASTERIO, "需要 rasterio/pyproj")
class ToolInterruptTests(unittest.TestCase):
    """0xC000013A（Ctrl+C/关控制台窗）要给可操作提示，而不是裸退出码。

    _run_tool 现在用 Popen 流式转发工具输出（GUI/pythonw 宿主里 _3dtile.exe
    会直接写 CON 设备，继承的管道收不到），这里一并验证转发行为。
    """

    @staticmethod
    def _fake_popen(rc, out=b""):
        import io

        proc = mock.Mock()
        proc.stdout = io.BytesIO(out)     # 逐行 bytes，与真实管道一致
        proc.wait.return_value = rc
        return proc

    def test_ctrl_c_exit_code_gets_actionable_hint(self):
        import contextlib
        import io

        buf = io.StringIO()
        with mock.patch.object(core.subprocess, "Popen",
                               return_value=self._fake_popen(3221225786, b"INFO: line1\r\n")), \
                contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as cm:
                core._run_tool("x.bat", "b3dm", "in.shp", "out", [])
        self.assertIn("3221225786", str(cm.exception))
        self.assertIn("Ctrl+C", buf.getvalue())
        self.assertIn("重新运行", buf.getvalue())
        self.assertIn("INFO: line1", buf.getvalue())     # 工具输出被转发进日志

    def test_other_failure_keeps_plain_message(self):
        import contextlib
        import io

        buf = io.StringIO()
        with mock.patch.object(core.subprocess, "Popen",
                               return_value=self._fake_popen(3)), \
                contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit):
                core._run_tool("x.bat", "b3dm", "in.shp", "out", [])
        self.assertNotIn("Ctrl+C", buf.getvalue())


class DemSamplerTests(unittest.TestCase):
    """修复 6：DEM 投影 CRS、旋转仿射、数据源关闭。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "dem.tif")

    def _write(self, data, transform, crs=None, nodata=None):
        import rasterio

        with rasterio.open(self.path, "w", driver="GTiff", width=data.shape[1],
                           height=data.shape[0], count=1, dtype=data.dtype,
                           transform=transform, crs=crs, nodata=nodata) as dst:
            dst.write(data, 1)

    def test_rotated_affine_sampling(self):
        from affine import Affine

        data = np.arange(100, dtype=np.float32).reshape(10, 10)
        t = Affine(0.01, 0.004, 113.0, 0.003, -0.01, 34.0)  # 含旋转/剪切项
        self._write(data, t)
        sample = core.dem_sampler(self.path)
        for r, c in ((0, 0), (5, 7), (9, 9)):
            x, y = t * (c + 0.5, r + 0.5)
            got = sample(np.array([x]), np.array([y]))[0]
            # 旧 bug：只用 a/e 对角项，旋转 DEM 采样错位
            self.assertAlmostEqual(float(got), float(data[r, c]), places=3)

    def test_projected_crs_sampling(self):
        from affine import Affine
        from pyproj import Transformer

        data = np.arange(100, dtype=np.float32).reshape(10, 10)
        t = Affine.translation(500000, 4000000) * Affine.scale(10, -10)
        self._write(data, t, crs="EPSG:32650")
        r, c = 6, 4
        x, y = t * (c + 0.5, r + 0.5)
        lon, lat = Transformer.from_crs("EPSG:32650", "EPSG:4326",
                                        always_xy=True).transform(x, y)
        sample = core.dem_sampler(self.path)
        got = sample(np.array([lon]), np.array([lat]))[0]
        # 旧 bug：把 UTM 米当经纬度直接查像元，全部落范围外
        self.assertAlmostEqual(float(got), float(data[r, c]), places=3)

    def test_wgs84_geographic_passthrough(self):
        from affine import Affine

        data = np.full((4, 4), 7.5, dtype=np.float32)
        t = Affine.translation(112.0, 38.0) * Affine.scale(0.01, -0.01)
        self._write(data, t, crs="EPSG:4326")
        sample = core.dem_sampler(self.path)
        got = sample(np.array([112.02]), np.array([37.98]))[0]
        self.assertAlmostEqual(float(got), 7.5, places=5)

    def test_nodata_fallback(self):
        from affine import Affine

        data = np.full((4, 4), 5.0, dtype=np.float32)
        data[1, 1] = -9999.0
        t = Affine.translation(112.0, 38.0) * Affine.scale(0.01, -0.01)
        self._write(data, t, crs="EPSG:4326", nodata=-9999.0)
        sample = core.dem_sampler(self.path)
        xb, yb = t * (1.5, 1.5)   # nodata 像元
        xg, yg = t * (0.5, 0.5)   # 有效像元
        got = sample(np.array([xb, xg]), np.array([yb, yg]))
        # 补洞中位数来自本次采样的有效点：单个 nodata 点搭配有效点一起采
        self.assertAlmostEqual(float(got[0]), 5.0, places=5)
        self.assertAlmostEqual(float(got[1]), 5.0, places=5)
        sample0 = core.dem_sampler(self.path, nodata_fallback=0.0)
        self.assertAlmostEqual(float(sample0(np.array([xb]), np.array([yb]))[0]), 0.0)

    def test_source_closed_after_read(self):
        from affine import Affine

        data = np.ones((2, 2), dtype=np.float32)
        t = Affine.translation(112.0, 38.0) * Affine.scale(0.01, -0.01)
        self._write(data, t, crs="EPSG:4326")
        core.dem_sampler(self.path)
        # 旧 bug：数据源不关闭，Windows 上文件被句柄锁住删不掉
        os.remove(self.path)
        self.assertFalse(os.path.exists(self.path))


class NativeEndToEndTests(unittest.TestCase):
    """端到端：auto+glb 不再静默出 b3dm；native 拒绝只预处理；可见距离/缩放生效。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.shp = os.path.join(cls.tmp.name, "bldg.shp")
        outer = square(112.500, 37.800, 0.001)
        hole = [(112.5003, 37.8003), (112.5003, 37.8007),
                (112.5007, 37.8007), (112.5007, 37.8003), (112.5003, 37.8003)]
        make_shp(cls.shp, [([outer, hole], 10.0),
                           ([square(112.502, 37.800, 0.001)], 20.0)])

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _run(self, out, *extra):
        cmd = [sys.executable, "-u", os.path.join(ROOT, "build_3dtiles.py"),
               "--shp", self.shp, "--out", out, "--height-field", "Height"] + list(extra)
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", cwd=ROOT, timeout=180,
                              env=dict(os.environ, PYTHONIOENCODING="utf-8"))

    def _root_ge(self, out):
        with open(os.path.join(out, "tileset.json"), encoding="utf-8") as fh:
            return json.load(fh)["root"]["geometricError"]

    def test_auto_glb_writes_glb(self):
        out = os.path.join(self.tmp.name, "auto_glb")
        r = self._run(out, "--engine", "auto", "--out-format", "glb")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(os.path.join(out, "tileset.json"), encoding="utf-8") as fh:
            ts = json.load(fh)
        self.assertEqual(ts["asset"]["version"], "1.1")
        glbs = [f for _, _, fs in os.walk(out) for f in fs if f.endswith(".glb")]
        self.assertTrue(glbs)
        self.assertTrue(core._self_check(out))

    def test_native_no_convert_exits_nonzero(self):
        out = os.path.join(self.tmp.name, "noconv")
        r = self._run(out, "--engine", "native", "--no-convert")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("预处理", r.stdout + r.stderr)

    def test_native_visible_km_and_ge_scale_take_effect(self):
        base = os.path.join(self.tmp.name, "base")
        vis = os.path.join(self.tmp.name, "vis")
        half = os.path.join(self.tmp.name, "half")
        self.assertEqual(self._run(base, "--engine", "native").returncode, 0)
        self.assertEqual(self._run(vis, "--engine", "native",
                                   "--visible-km", "0.05").returncode, 0)
        self.assertEqual(self._run(half, "--engine", "native",
                                   "--ge-scale", "0.5").returncode, 0)
        g0 = self._root_ge(base)
        self.assertLess(self._root_ge(vis), g0)      # 旧 bug：native 不调 _finish_ge
        self.assertAlmostEqual(self._root_ge(half), round(g0 * 0.5, 3), places=2)

    def test_multi_ring_output_self_check_passes(self):
        out = os.path.join(self.tmp.name, "rings")
        r = self._run(out, "--engine", "native")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("完成", r.stdout)
        self.assertTrue(core._self_check(out))


if __name__ == "__main__":
    unittest.main()