"""GUI 回归：桌面三页签布局/联动/启动失败恢复/任务快照，Web 页签/启动复用/端到端。"""

import contextlib
import io
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

import task_spec

try:
    import shapefile
except ImportError as exc:
    raise unittest.SkipTest(f"缺少 GIS 依赖（请用 .temp/venv 运行）：{exc}")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def make_shp(path):
    w = shapefile.Writer(os.path.splitext(path)[0], shapeType=shapefile.POLYGONZ)
    w.field("Height", "N", 18, 8)
    pts = [(112.5, 37.8), (112.501, 37.8), (112.501, 37.801), (112.5, 37.801)]
    w.polyz([[(x, y, 0.0) for x, y in pts + [pts[0]]]])
    w.record(10.0)
    w.close()


class DesktopGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import tkinter as tk

            cls.root = tk.Tk()
            cls.root.withdraw()
        except Exception as exc:
            raise unittest.SkipTest(f"tkinter 不可用：{exc}")
        import build_3dtiles_gui as gui

        cls.gui = gui
        cls.app = gui.App(cls.root)
        cls.tmp = tempfile.TemporaryDirectory()
        cls.shp = os.path.join(cls.tmp.name, "bldg.shp")
        make_shp(cls.shp)
        # gcj 分派测试只验证命令行拼装，build_command 仅检查文件存在
        cls.dummy_tif = os.path.join(cls.tmp.name, "dummy.tif")
        with open(cls.dummy_tif, "wb") as f:
            f.write(b"stub")
        cls.dummy_dem = os.path.join(cls.tmp.name, "dummy_dem.tif")
        with open(cls.dummy_dem, "wb") as f:
            f.write(b"stub")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()
        cls.root.destroy()

    def setUp(self):
        self.app.notebook.select(0)
        self.app.var_mode.set("shp")
        self.app.vars["engine"].set(self.gui.ENGINES[0][0])
        self.app.vars["out_format"].set(self.gui.FORMATS[0][0])
        self.app._apply_mode()
        self.app.root.update()

    def test_visible_km_and_tool_args_no_overlap(self):
        # 旧 bug：两者都在 row=7,column=1，控件重叠。列表化后同一字段在多个页签
        # 各有一个实例，只有同父容器（同一页签）的实例才可能真正重叠。
        pairs = 0
        for a in self.app.widgets["visible_km"]:
            for b in self.app.widgets["tool_args"]:
                if a.master is not b.master:
                    continue
                pairs += 1
                ga, gb = a.grid_info(), b.grid_info()
                self.assertNotEqual((ga["row"], ga["column"]), (gb["row"], gb["column"]))
        self.assertGreaterEqual(pairs, 2)  # SHP 与 OSGB 页签各有一对

    def test_osgb_mode_resets_native_engine(self):
        self.app.vars["engine"].set(self.gui.ENGINES[2][0])  # native
        self.app.var_mode.set("osgb")
        self.app._apply_mode()
        # 旧 bug：隐藏引擎残留 native，OSGB 启动直接报错
        self.assertEqual(self.app.vars["engine"].get(), self.gui.ENGINES[0][0])

    def test_mode_switch_syncs_tool_args_default(self):
        self.app.var_mode.set("osgb")
        self.app._apply_mode()
        self.assertEqual(self.app.vars["tool_args"].get(), task_spec.TOOL_ARGS["osgb"])
        self.app.var_mode.set("shp")
        self.app._apply_mode()
        self.assertEqual(self.app.vars["tool_args"].get(), task_spec.TOOL_ARGS["shp"])

    def test_native_locks_tool_only_params(self):
        self.app.vars["engine"].set(self.gui.ENGINES[2][0])
        self.app._sync_engine_state()
        for key in ("tool_args", "margin"):
            for w in self.app.widgets[key]:
                self.assertEqual(str(w.cget("state")), "disabled", key)
        self.assertEqual(str(self.app.chk_draco.cget("state")), "disabled")
        self.assertEqual(str(self.app.chk_convert.cget("state")), "disabled")
        for w in self.app.widgets["tile_size"]:
            self.assertEqual(str(w.cget("state")), "normal")
        self.app.vars["engine"].set(self.gui.ENGINES[0][0])
        self.app._sync_engine_state()
        for w in self.app.widgets["tool_args"]:
            self.assertEqual(str(w.cget("state")), "normal")

    def test_native_unchecks_no_convert(self):
        self.app.var_no_convert.set(True)
        self.app.vars["engine"].set(self.gui.ENGINES[2][0])
        self.app._sync_engine_state()
        self.assertFalse(self.app.var_no_convert.get())

    def test_glb_with_auto_keeps_auto(self):
        self.app.vars["engine"].set(self.gui.ENGINES[0][0])  # auto
        self.app.vars["out_format"].set(self.gui.FORMATS[1][0])  # glb
        self.app._sync_format()
        # auto+glb 现在合法（解析为 native），不应被强行改回
        self.assertEqual(self.app.vars["out_format"].get(), self.gui.FORMATS[1][0])

    def test_glb_with_tool_switches_native(self):
        self.app.vars["engine"].set(self.gui.ENGINES[1][0])  # tool
        self.app.vars["out_format"].set(self.gui.FORMATS[1][0])
        self.app._on_format()
        self.assertEqual(self.app.vars["engine"].get(), self.gui.ENGINES[2][0])

    def test_start_failure_recovers_state(self):
        self.app.vars["shp"].set(self.shp)
        self.app.vars["out"].set(os.path.join(self.tmp.name, "out"))
        self.app.vars["engine"].set(self.gui.ENGINES[2][0])  # native，无需转换器
        with mock.patch.object(self.gui.process_tree, "popen",
                               side_effect=OSError("模拟启动失败")), \
                mock.patch.object(self.gui.messagebox, "showerror"):
            self.app._start()
        # 旧 bug：先置运行态再 Popen，异常后开始按钮永远 disabled
        self.assertTrue(self.app.done)
        self.assertEqual(str(self.app.start_btn.cget("state")), "normal")
        self.assertEqual(str(self.app.cancel_btn.cget("state")), "disabled")

    def test_start_hides_child_console_window(self):
        # 旧 bug：pythonw 拉起 GUI 时子进程被新分配控制台窗口，关窗/Ctrl+C
        # 会以 0xC000013A（3221225786）中断整棵进程树。必须传 CREATE_NO_WINDOW。
        self.app.vars["shp"].set(self.shp)
        self.app.vars["out"].set(os.path.join(self.tmp.name, "out"))
        self.app.vars["engine"].set(self.gui.ENGINES[2][0])
        captured = {}

        def boom(*a, **kw):
            captured.update(kw)
            raise OSError("仅捕获参数")

        with mock.patch.object(self.gui.process_tree, "popen", side_effect=boom), \
                mock.patch.object(self.gui.messagebox, "showerror"):
            self.app._start()
        self.assertEqual(captured.get("creationflags"), self.gui.CREATE_NO_WINDOW)
        if os.name == "nt":
            self.assertEqual(self.gui.CREATE_NO_WINDOW, 0x08000000)

    def test_calc_geoid_btn_follows_dem(self):
        """没选 DEM 时「自动计算」禁用，选了才可用（OSGB 页不依赖 DEM，始终可用）。"""
        self.app.vars["dem"].set("")
        self.app.root.update()
        self.assertEqual(str(self.app._btns["geoid_shp"][0]["state"]), "disabled")
        self.assertEqual(str(self.app._btns["geoid_terr"][0]["state"]), "disabled")
        self.assertEqual(str(self.app._btns["geoid_osgb"][0]["state"]), "normal")
        self.app.vars["dem"].set(self.dummy_dem)
        self.app.root.update()
        self.assertEqual(str(self.app._btns["geoid_shp"][0]["state"]), "normal")
        self.app.vars["terrain_dem"].set(self.dummy_dem)
        self.app.root.update()
        self.assertEqual(str(self.app._btns["geoid_terr"][0]["state"]), "normal")
        self.app.vars["dem"].set("")
        self.app.root.update()
        self.assertEqual(str(self.app._btns["geoid_shp"][0]["state"]), "disabled")
        # 清理：不影响其他测试
        self.app.vars["terrain_dem"].set("")
        self.app.root.update()

    def test_geoid_and_web_children_hidden(self):
        run_kw = {}

        def fake_run(*a, **kw):
            run_kw.update(kw)
            return mock.Mock(stdout=b"OFFSET=8.9\n", stderr=b"")

        with mock.patch.object(self.gui.subprocess, "run", side_effect=fake_run):
            self.app._geoid_worker("geoid_shp", "--shp", self.shp, "shp")
        self.assertEqual(run_kw.get("creationflags"), self.gui.CREATE_NO_WINDOW)
        popen_kw = {}

        def fake_popen(*a, **kw):
            popen_kw.update(kw)
            return mock.Mock()

        with mock.patch.object(self.app, "_web_up", side_effect=[False, True]), \
                mock.patch.object(self.gui.os.path, "exists", return_value=True), \
                mock.patch.object(self.gui.subprocess, "Popen", side_effect=fake_popen):
            self.app._open_web()
        self.assertEqual(popen_kw.get("creationflags"), self.gui.CREATE_NO_WINDOW)

    def test_terrain_tab_defaults_and_format_lock(self):
        self.app.notebook.select(3)
        self.root.update()
        self.assertEqual(self.app.var_mode.get(), "terrain")
        # 默认全选推荐项：quantized-mesh / 65 / bilinear / dir / smooth / 裁剪 / 测试页，gzip 关
        self.assertEqual(self.gui.TERRAIN_FORMAT_NAME.get(self.app.vars["terr_format"].get()),
                         "quantized-mesh")
        self.assertEqual(self.gui.TERRAIN_GRID_NAME.get(self.app.vars["terr_grid"].get()), "65")
        self.assertEqual(self.gui.TERRAIN_METHOD_NAME.get(self.app.vars["terr_method"].get()), "bilinear")
        self.assertEqual(self.gui.TERRAIN_STORAGE_NAME.get(self.app.vars["terr_storage"].get()), "dir")
        self.assertEqual(self.gui.TERRAIN_NODATA_NAME.get(self.app.vars["terr_nodata"].get()), "smooth")
        self.assertTrue(self.app.var_terr_crop.get())
        self.assertTrue(self.app.var_terr_testpage.get())
        self.assertTrue(self.app.var_terr_fillbase.get())
        self.assertFalse(self.app.var_terr_gzip.get())
        # 命令拼装走 dem_terrain.py
        self.app.vars["terrain_dem"].set(self.dummy_dem)
        self.app.vars["out"].set(os.path.join(self.tmp.name, "terr_out"))
        args, err = task_spec.build_command(self.app._values())
        self.assertIsNone(err)
        self.assertIn("dem_terrain.py", args[2])
        # 根级填充：勾选（默认）不传参走 CLI 默认 3；不勾显式 --fill-base 0
        self.assertNotIn("--fill-base", args)
        self.app.var_terr_fillbase.set(False)
        args_fb, err_fb = task_spec.build_command(self.app._values())
        self.assertIsNone(err_fb)
        self.assertEqual(args_fb[args_fb.index("--fill-base") + 1], "0")
        self.app.var_terr_fillbase.set(True)
        # heightmap 锁死 65 网格
        self.app.vars["terr_format"].set(self.gui.TERRAIN_FORMATS[1][0])
        self.app.vars["terr_grid"].set(self.gui.TERRAIN_GRIDS[2][0])
        self.app._on_terr_format()
        self.assertEqual(self.gui.TERRAIN_GRID_NAME.get(self.app.vars["terr_grid"].get()), "65")
        for w in self.app.widgets["terr_grid"]:
            self.assertEqual(str(w.cget("state")), "disabled")
        # 切回 quantized-mesh 后网格恢复可选
        self.app.vars["terr_format"].set(self.gui.TERRAIN_FORMATS[0][0])
        self.app._on_terr_format()
        for w in self.app.widgets["terr_grid"]:
            self.assertEqual(str(w.cget("state")), "readonly")

    def test_terrain_combos_short_labels_and_dynamic_hints(self):
        # 窄框里只放短标签，避免选中值被截断成「qua」「bilir」这类残缺
        for label, _v in self.gui.TERRAIN_FORMATS:
            self.assertLessEqual(len(label), 24, label)
        for pairs in (self.gui.TERRAIN_GRIDS, self.gui.TERRAIN_METHODS,
                      self.gui.TERRAIN_STORAGES, self.gui.TERRAIN_NODATA):
            for label, _v in pairs:
                self.assertLessEqual(len(label), 14, label)
        # 右侧提示随选择切换为该选项的详细说明
        self.app.notebook.select(3)
        self.app.vars["terr_method"].set(self.gui.TERRAIN_METHODS[3][0])  # min
        self.app._sync_terr_hints()
        hints = self.app._hints["terr_method"]
        self.assertTrue(hints)
        for hl in hints:
            self.assertEqual(hl.cget("text"), self.gui.TERRAIN_DETAILS["terr_method"]["min"])
        self.app.vars["terr_nodata"].set(self.gui.TERRAIN_NODATA[2][0])  # value
        self.app._sync_terr_hints()
        for hl in self.app._hints["terr_nodata"]:
            self.assertEqual(hl.cget("text"), self.gui.TERRAIN_DETAILS["terr_nodata"]["value"])
        # 复原默认值，别影响后续用例（同一 app 实例跨用例共享变量）
        self.app.vars["terr_method"].set(self.gui.TERRAIN_METHODS[0][0])
        self.app.vars["terr_nodata"].set(self.gui.TERRAIN_NODATA[0][0])
        self.app._sync_terr_hints()

    def test_form_locked_while_running(self):
        self.app._set_form_locked(True)
        self.assertEqual(str(self.app.widgets["shp"][0].cget("state")), "disabled")
        self.assertEqual(str(self.app.chk_draco.cget("state")), "disabled")
        # 运行中连页签切换也锁住，防止改出与运行任务不一致的显示
        self.assertIn("disabled", self.app.notebook.state())
        self.app._set_form_locked(False)
        self.assertEqual(str(self.app.widgets["shp"][0].cget("state")), "normal")
        self.assertEqual(str(self.app.widgets["engine"][0].cget("state")), "readonly")
        self.assertNotIn("disabled", self.app.notebook.state())

    def test_finished_uses_task_snapshot(self):
        self.app._clear_log()
        snap_out = os.path.join(self.tmp.name, "snapshot_out")
        self.app._task = {"out": snap_out, "no_convert": False, "mode": "shp"}
        self.app.vars["out"].set(os.path.join(self.tmp.name, "changed_out"))
        self.app.done = False
        self.app._finished(0)
        text = self.app.log_text.get("1.0", "end")
        # 旧 bug：收尾读当前变量，运行中改过的值会污染完成提示
        self.assertIn(snap_out, text)
        self.assertNotIn("changed_out", text)

    # ---------- 三页签与 GCJ 影像纠偏 ----------

    def test_tab_order_and_mode_sync(self):
        nb = self.app.notebook
        self.assertEqual([nb.tab(i, "text") for i in range(nb.index("end"))],
                         ["1 建筑轮廓 SHP", "2 倾斜摄影 OSGB", "3 GCJ-02 影像纠偏",
                          "4 DEM 转 Cesium 地形"])
        for idx, mode in ((3, "terrain"), (2, "gcj"), (1, "osgb"), (0, "shp")):
            nb.select(idx)
            self.app.root.update()
            self.assertEqual(self.app.var_mode.get(), mode)

    def test_shared_fields_bound_to_same_var(self):
        # 共享字段在 SHP/OSGB 两页各建一个控件，必须绑同一变量，切页签不丢值；
        # 输出目录在第四页签（地形）也有一份，共 3 个实例
        for key in ("out", "geoid", "bat", "tool_args", "visible_km"):
            ws = self.app.widgets[key]
            self.assertEqual(len(ws), 3 if key == "out" else 2, key)
            for w in ws:
                self.assertEqual(w.cget("textvariable"), str(self.app.vars[key]), key)
        shared = os.path.join(self.tmp.name, "shared_out")
        self.app.vars["out"].set(shared)
        for w in self.app.widgets["out"]:
            self.assertEqual(w.get(), shared)

    def test_gcj_auto_output_suffix(self):
        self.app.var_mode.set("gcj")
        src = os.path.join(self.tmp.name, "img.tif")
        self.app.vars["tif_in"].set(src)  # trace 自动补输出名
        self.assertEqual(self.app.vars["tif_out"].get(),
                         os.path.join(self.tmp.name, "img_wgs84.tif"))
        self.app.var_epsg.set("3857")
        self.app._gcj_auto_out()
        self.assertEqual(self.app.vars["tif_out"].get(),
                         os.path.join(self.tmp.name, "img_3857.tif"))
        custom = os.path.join(self.tmp.name, "custom.tif")
        self.app.vars["tif_out"].set(custom)
        self.app.var_epsg.set("4326")
        self.app._gcj_auto_out()
        # 用户改过的自定义输出不被自动名覆盖
        self.assertEqual(self.app.vars["tif_out"].get(), custom)

    def test_gcj_start_dispatches_gcj_script(self):
        self.app.var_mode.set("gcj")
        self.app.vars["tif_in"].set(self.dummy_tif)
        dst = os.path.join(self.tmp.name, "gui_out.tif")
        self.app.vars["tif_out"].set(dst)
        self.app.var_epsg.set("3857")
        captured = {}

        def boom(args, **_kw):
            captured["args"] = args
            raise OSError("模拟启动失败")

        with mock.patch.object(self.gui.process_tree, "popen", side_effect=boom), \
                mock.patch.object(self.gui.messagebox, "showerror"):
            self.app._start()
        args = captured["args"]
        self.assertEqual(args[2], self.gui.GCJ_SCRIPT)
        self.assertEqual(args[args.index("--epsg") + 1], "3857")
        self.assertIn(self.dummy_tif, args)
        self.assertIn(dst, args)
        self.assertTrue(self.app.done)  # 启动失败同样回滚运行态

    def test_gcj_finished_reports_tif_out(self):
        self.app._clear_log()
        tif_out = os.path.join(self.tmp.name, "snap_wgs84.tif")
        self.app._task = {"mode": "gcj", "tif_out": tif_out, "out": ""}
        self.app.done = False
        self.app._finished(0)
        text = self.app.log_text.get("1.0", "end")
        self.assertIn(tif_out, text)
        self.assertNotIn("tileset.json", text)


class WebGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import web_gui

        cls.web = web_gui
        cls.tmp = tempfile.TemporaryDirectory()
        cls.shp = os.path.join(cls.tmp.name, "bldg.shp")
        make_shp(cls.shp)
        cls.dummy_tif = os.path.join(cls.tmp.name, "dummy.tif")
        with open(cls.dummy_tif, "wb") as f:
            f.write(b"stub")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.web.STATE.update(running=False, code=None, cancelled=False, phase="idle",
                              started=0.0, out="", tiles=0)
        self.web.LOG.clear()
        self.web.LOG_SEQ[0] = 0
        self.web.PROC[0] = None

    def _fields(self, **over):
        v = task_spec.spec(shp=self.shp, out=os.path.join(self.tmp.name, "out"),
                           engine="native")
        v.update(over)
        return v

    def test_page_has_terrain_tab_and_fields(self):
        page = self.web.PAGE
        # 第四个模式页签与全部参数控件
        self.assertIn('value="terrain"', page)
        self.assertIn('id="terrain_dem"', page)
        for fid in ("terr_format", "terr_grid", "terr_method", "terr_storage",
                    "terr_maxzoom", "terr_nodata", "terr_fill_value",
                    "terr_threads", "terr_cesium_dir", "terr_name"):
            self.assertIn(f'id="{fid}"', page)
        for chk in ("terr_crop", "terr_gzip", "terr_testpage", "terr_fillbase"):
            self.assertIn(f'id="{chk}"', page)
        # 输出目录在 terrain 模式也要可见（tiles-only 之外加了 terrain-out）
        self.assertIn("field tiles-only terrain-out", page)
        # 每项默认推荐值直接写在 HTML 里
        self.assertIn('<option value="quantized-mesh"', page)
        self.assertIn('id="terr_maxzoom" value="auto"', page)
        self.assertIn('id="terr_crop" checked', page)
        # heightmap 锁 65 的联动函数存在
        self.assertIn("function syncTerrFormat", page)

    def test_start_terrain_dispatches_dem_script(self):
        v = self._fields(mode="terrain", terrain_dem=self.shp,
                         out=os.path.join(self.tmp.name, "terr"))
        captured = {}

        def boom(args, *a, **kw):
            captured["args"] = args
            raise OSError("仅捕获参数")

        with mock.patch.object(self.web.process_tree, "popen", side_effect=boom):
            self.web.start(v)
        self.assertIn("dem_terrain.py", captured["args"][2])
        self.assertEqual(captured["args"].count("--format"), 1)

    def test_start_failure_rolls_back(self):
        with mock.patch.object(self.web.process_tree, "popen",
                               side_effect=OSError("模拟启动失败")):
            ok, err = self.web.start(self._fields())
        # 旧 bug：先置 running=True 再 Popen，异常后界面永远卡在「运行中」
        self.assertIsNone(ok)
        self.assertIn("启动子进程失败", err)
        self.assertFalse(self.web.STATE["running"])

    def test_start_hides_child_console_window(self):
        captured = {}

        def boom(*a, **kw):
            captured.update(kw)
            raise OSError("仅捕获参数")

        with mock.patch.object(self.web.process_tree, "popen", side_effect=boom):
            ok, err = self.web.start(self._fields())
        self.assertIsNone(ok)
        self.assertEqual(captured.get("creationflags"), self.web.CREATE_NO_WINDOW)
        if os.name == "nt":
            self.assertEqual(self.web.CREATE_NO_WINDOW, 0x08000000)

    def test_cancel_without_task(self):
        err = self.web.cancel()
        self.assertIn("没有正在运行", err)

    def test_start_native_end_to_end(self):
        ok, err = self.web.start(self._fields())
        self.assertTrue(ok, err)
        self.assertTrue(self.web.STATE["running"])
        deadline = time.time() + 120
        while time.time() < deadline and self.web.STATE["running"]:
            time.sleep(0.2)
        self.assertFalse(self.web.STATE["running"], "任务超时未结束")
        self.assertEqual(self.web.STATE["code"], 0)
        self.assertEqual(self.web.STATE["phase"], "done")
        self.assertTrue(os.path.isfile(os.path.join(self.web.STATE["out"], "tileset.json")))

    def test_page_container_hint_uses_data_mount(self):
        # docker-compose 挂载点是 /data，旧提示写成 /in 会误导容器用户
        self.assertIn("/data/buildings.shp", self.web.PAGE)
        self.assertNotIn("/in/buildings.shp", self.web.PAGE)

    def test_page_has_form_lock_and_mode_sync(self):
        self.assertIn("function setLocked", self.web.PAGE)
        self.assertIn("function syncEngine", self.web.PAGE)
        self.assertIn("autoOut", self.web.PAGE)

    # ---------- 第三页签：GCJ-02 影像纠偏 ----------

    def test_page_has_gcj_tab_and_fields(self):
        page = self.web.PAGE
        self.assertIn('value="gcj"', page)
        self.assertIn("mode-tabs", page)
        for fid in ("tif_in", "tif_out", "epsg", "grid"):
            self.assertIn(f'id="{fid}"', page)
        self.assertIn("gcjAutoOut", page)
        self.assertIn(".gcj-only", page)
        self.assertIn(".tiles-only", page)
        # visible_km 对 SHP 与 OSGB 都生效（与桌面一致），不能只挂 shp-only
        self.assertIn('class="field tiles-only"><label>可见距离', page)

    def test_info_fields_include_gcj(self):
        fields = self.web.info()["fields"]
        for key in ("tif_in", "tif_out", "epsg", "grid"):
            self.assertIn(key, fields)

    def test_start_gcj_dispatches_script(self):
        captured = {}

        def boom(args, **_kw):
            captured["args"] = args
            raise OSError("模拟启动失败")

        v = task_spec.spec(mode="gcj", tif_in=self.dummy_tif,
                           tif_out=os.path.join(self.tmp.name, "web_out.tif"),
                           epsg="3857", grid="8")
        with mock.patch.object(self.web.process_tree, "popen", side_effect=boom):
            ok, err = self.web.start(v)
        self.assertIsNone(ok)
        self.assertIn("启动子进程失败", err)
        self.assertEqual(captured["args"][2], task_spec.GCJ_SCRIPT)
        self.assertFalse(self.web.STATE["running"])

    def test_gcj_end_to_end(self):
        try:
            import numpy as np
            import rasterio
            from rasterio.transform import from_origin
        except ImportError as exc:
            self.skipTest(f"缺少 GIS 依赖（请用 .temp/venv 运行）：{exc}")
        src = os.path.join(self.tmp.name, "gcj_web.tif")
        out = os.path.join(self.tmp.name, "gcj_web_wgs84.tif")
        with rasterio.open(src, "w", driver="GTiff", width=16, height=16, count=1,
                           dtype="float64", crs="EPSG:4326",
                           transform=from_origin(113.8, 22.7, 0.001, 0.001),
                           nodata=-9999.0) as dst:
            dst.write(np.full((1, 16, 16), 1.0))
        v = task_spec.spec(mode="gcj", tif_in=src, tif_out=out, epsg="4326", grid="4")
        ok, err = self.web.start(v)
        self.assertTrue(ok, err)
        deadline = time.time() + 120
        while time.time() < deadline and self.web.STATE["running"]:
            time.sleep(0.2)
        log = "\n".join(e["text"] for e in self.web.LOG)
        self.assertFalse(self.web.STATE["running"], "gcj 任务超时未结束\n" + log)
        self.assertEqual(self.web.STATE["code"], 0, log)
        self.assertEqual(self.web.STATE["phase"], "done")
        # gcj 模式的 out 快照是输出 TIF 文件本身，不是 3D Tiles 目录
        self.assertEqual(self.web.STATE["out"], out)
        self.assertTrue(os.path.isfile(out))
        self.assertIn("完成", log)


class WebLauncherTests(unittest.TestCase):
    """启动脚本与 --open-browser：Windows SO_REUSEADDR 允许重复绑定不报占用，
    复用必须靠主动探测；浏览器必须在 bind+listen 成功之后才打开。"""

    @classmethod
    def setUpClass(cls):
        import web_gui

        cls.web = web_gui

    def test_bat_gbk_crlf_foreground(self):
        path = os.path.join(ROOT, "启动Web服务.bat")
        raw = open(path, "rb").read()
        text = raw.decode("gbk")  # 中文 cmd 要求 GBK；解码失败会抛异常
        self.assertIn(b"\r\n", raw)
        self.assertEqual(raw.count(b"\n") - raw.count(b"\r\n"), 0)  # 不能有裸 LF
        self.assertIn("--open-browser", text)
        self.assertNotIn("start /min", text)  # 旧 bug：错误藏在最小化窗口里
        self.assertIn('"%PY%" -u', text)  # 前台运行，关窗即停服
        self.assertIn("pause", text)  # 失败时窗口留住错误信息

    def test_our_server_up_checks_payload(self):
        import urllib.request

        def fake_urlopen(payload):
            @contextlib.contextmanager
            def _cm(*_a, **_kw):
                yield io.BytesIO(payload.encode("utf-8"))
            return _cm

        good = '{"toolReady": false, "fields": {}}'
        with mock.patch.object(urllib.request, "urlopen", fake_urlopen(good)):
            self.assertTrue(self.web._our_server_up("127.0.0.1", 8765))
        # 别的应用占着端口：结构不对就不能当成本服务复用
        with mock.patch.object(urllib.request, "urlopen", fake_urlopen('{"hello": 1}')):
            self.assertFalse(self.web._our_server_up("127.0.0.1", 8765))
        with mock.patch.object(urllib.request, "urlopen",
                               side_effect=OSError("connection refused")):
            self.assertFalse(self.web._our_server_up("127.0.0.1", 8765))

    def test_main_reuse_path_skips_second_server(self):
        with mock.patch.object(sys, "argv", ["web_gui.py", "--open-browser"]), \
                mock.patch.object(self.web, "_our_server_up", return_value=True), \
                mock.patch.object(self.web, "ThreadingHTTPServer") as srv, \
                mock.patch.object(self.web.webbrowser, "open") as opener, \
                contextlib.redirect_stdout(io.StringIO()):
            code = self.web.main()
        self.assertEqual(code, 0)
        srv.assert_not_called()  # 已有本服务时绝不起第二个实例
        opener.assert_called_once_with("http://127.0.0.1:8765/")

    def test_main_opens_browser_after_bind(self):
        events = []

        def fake_server(*_a, **_kw):
            events.append("bind")
            s = mock.Mock()
            s.serve_forever.side_effect = KeyboardInterrupt
            return s

        class SyncThread:  # 同步执行，断言不依赖线程调度时序
            def __init__(self, target=None, args=(), daemon=None):
                self.target, self.args = target, args

            def start(self):
                self.target(*self.args)

        with mock.patch.object(sys, "argv", ["web_gui.py", "--open-browser"]), \
                mock.patch.object(self.web, "_our_server_up", return_value=False), \
                mock.patch.object(self.web, "ThreadingHTTPServer", side_effect=fake_server), \
                mock.patch.object(self.web.threading, "Thread", SyncThread), \
                mock.patch.object(self.web.webbrowser, "open",
                                  side_effect=lambda _u: events.append("open")), \
                contextlib.redirect_stdout(io.StringIO()):
            code = self.web.main()
        self.assertEqual(code, 0)
        # 旧 bug：bat 固定等 2 秒就开浏览器，冷启动抢跑；必须先 bind 再 open
        self.assertEqual(events, ["bind", "open"])


if __name__ == "__main__":
    unittest.main()