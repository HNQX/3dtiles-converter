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
        cls.tmp = tempfile.TemporaryDirectory()
        cls.app = gui.App(cls.root, config_path=os.path.join(cls.tmp.name, "config.json"))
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
        from tree_styles import PLANT_STYLES, GRASS_STYLES
        self.app.vars["osm_plant_style"].set(PLANT_STYLES["mesh"])
        self.app.vars["osm_grass_style"].set(GRASS_STYLES["natural"])
        for var in self.app._osm_plant_vars.values():
            var.set(True)
        self.app._sync_plant_controls()
        self.app.root.update()

    def test_plant_and_grass_controls_and_serialization(self):
        from tree_styles import GRASS_STYLES, PLANT_STYLES

        self.assertEqual(set(self.app._osm_plant_checks), {"tree", "shrub", "flowers"})
        self.assertEqual(self.app.vars["osm_plant_style"].get(), PLANT_STYLES["mesh"])
        self.assertEqual(self.app.vars["osm_grass_style"].get(), GRASS_STYLES["natural"])
        self.app.vars["osm_plant_style"].set(PLANT_STYLES["billboard"])
        self.app._osm_plant_vars["tree"].set(False)
        self.app._osm_plant_vars["shrub"].set(True)
        self.app._sync_plant_controls()
        self.assertFalse(self.app._osm_plant_checks["tree"].instate(["disabled"]))
        self.app.notebook.select(1)
        self.app.root.update()
        values = self.app._values()
        self.assertEqual(values["osm_plant_style"], "billboard")
        self.assertEqual(values["osm_plant_types"], "shrub,flowers")
        self.assertEqual(values["osm_grass_style"], "natural")

    def test_tree_controls_remain_clickable_in_billboard_and_all_modes(self):
        from tree_styles import PLANT_STYLES, TREE_MODES

        self.app.vars["osm_tree_mode"].set(TREE_MODES["all"])
        self.app.vars["osm_plant_style"].set(PLANT_STYLES["billboard"])
        self.app._sync_plant_controls()
        check = self.app._osm_tree_checks["pine"]
        self.assertFalse(check.instate(["disabled"]))
        self.app._osm_tree_vars["pine"].set(True)
        check.invoke()
        self.assertEqual(self.app.vars["osm_tree_mode"].get(), TREE_MODES["custom"])
        self.assertFalse(self.app._osm_tree_vars["pine"].get())
        self.assertTrue(all(not item.instate(["disabled"])
                            for item in self.app._osm_tree_checks.values()))

    def test_plant_and_grass_preview_dispatch(self):
        with mock.patch("tree_preview.show_plant_preview") as plant, \
             mock.patch("tree_preview.show_grass_preview") as grass:
            self.app._preview_plant("tree")
            self.app._preview_grass()
        plant.assert_called_once()
        self.assertEqual(plant.call_args.args[1], "tree")
        grass.assert_called_once_with(self.root, "natural")
    def test_tree_preview_buttons_follow_mode_and_lock(self):
        from tree_styles import TREE_MODES, TREE_STYLES

        self.app.vars["osm_tree_mode"].set(TREE_MODES["all"])
        self.assertEqual(set(self.app._osm_tree_previews), set(TREE_STYLES))
        for tree_type, button in self.app._osm_tree_previews.items():
            self.assertFalse(button.instate(["disabled"]))
            self.assertFalse(self.app._osm_tree_checks[tree_type].instate(["disabled"]))
            self.assertEqual(button.master, self.app._osm_tree_checks[tree_type].master)
        try:
            self.app._set_form_locked(True)
            self.assertTrue(all(button.instate(["disabled"])
                                for button in self.app._osm_tree_previews.values()))
        finally:
            self.app._set_form_locked(False)
        self.assertTrue(all(not button.instate(["disabled"])
                            for button in self.app._osm_tree_previews.values()))

    def test_tree_preview_passes_selected_season_and_color(self):
        from tree_styles import TREE_COLOR_MODES, TREE_SEASONS

        self.app.vars["osm_tree_season"].set(TREE_SEASONS["autumn"])
        self.app.vars["osm_tree_color"].set(TREE_COLOR_MODES["yellow"])
        try:
            with mock.patch("tree_preview.show_tree_preview") as preview:
                self.app._osm_tree_previews["pine"].invoke()
            preview.assert_called_once_with(self.root, "pine", "autumn", "yellow")
        finally:
            self.app.vars["osm_tree_season"].set(TREE_SEASONS["summer"])
            self.app.vars["osm_tree_color"].set(TREE_COLOR_MODES["season"])

    def test_tree_preview_mesh_projection_and_dialog(self):
        import numpy as np
        import tree_preview
        from osm_scene_elements import _append_tree

        vertices, triangles, colors = tree_preview.build_preview_mesh("ginkgo", "autumn", "season")
        expected_vertices, expected_triangles, expected_colors = [], [], []
        _append_tree(expected_vertices, expected_triangles, 0, 0, expected_colors,
                     seed=0, tree_type="ginkgo", season="autumn", color_mode="season")
        np.testing.assert_array_equal(vertices, expected_vertices)
        np.testing.assert_array_equal(triangles, expected_triangles)
        np.testing.assert_array_equal(colors, expected_colors)
        polygons = tree_preview.project_preview_mesh(vertices, triangles, colors, 420, 400)
        self.assertEqual(len(polygons), len(triangles))
        for points, color in polygons:
            self.assertTrue(np.isfinite(points).all())
            self.assertTrue(all(0 <= x <= 420 for x in points[::2]))
            self.assertTrue(all(0 <= y <= 400 for y in points[1::2]))
            self.assertRegex(color, r"^#[0-9a-f]{6}$")
        green = tree_preview.build_preview_mesh("pine", "autumn", "green")
        yellow = tree_preview.build_preview_mesh("pine", "autumn", "yellow")
        np.testing.assert_array_equal(green[2], yellow[2])
        self.root.deiconify()
        dialog = tree_preview.show_tree_preview(self.root, "ginkgo", "autumn", "season")
        try:
            dialog.geometry("360x420")
            dialog.update()
            frame = dialog.winfo_children()[0]
            for widget in frame.winfo_children():
                self.assertTrue(widget.winfo_ismapped())
                self.assertGreater(widget.winfo_width(), 1)
                self.assertLessEqual(widget.winfo_x() + widget.winfo_width(), frame.winfo_width())
                self.assertLessEqual(widget.winfo_y() + widget.winfo_height(), frame.winfo_height())
            canvas = next(widget for widget in frame.winfo_children()
                          if isinstance(widget, self.gui.tk.Canvas))
            self.assertEqual(len(canvas.find_withtag("mesh")), len(triangles))
        finally:
            dialog.destroy()
            self.root.withdraw()

    def test_visible_km_and_tool_args_no_overlap(self):
        # 每个字段放在独立行容器内，SHP 可视距离在常用输出组中，
        # 转换器参数在默认折叠的高级组中。
        visible = self.app.widgets["visible_km"]
        tool_args = self.app.widgets["tool_args"]
        self.assertEqual(len(visible), 2)
        self.assertEqual(len(tool_args), 2)
        self.assertTrue(all(w.winfo_manager() == "pack" for w in visible))
        self.assertTrue(all(w.winfo_manager() == "pack" for w in tool_args))
        for widget in visible + tool_args:
            self.assertGreater(widget.winfo_width(), 1)

    def test_osm_page_fields_and_dispatch(self):
        self.app.notebook.select(1)
        self.root.update()
        self.assertEqual(self.app.var_mode.get(), "osm_city_scene")
        for key in ("osm_pbf", "osm_shp", "osm_height_field", "osm_clip",
                    "osm_bbox", "osm_building_style", "osm_tile_size", "osm_workers"):
            self.assertIn(key, self.app.widgets)
        self.assertEqual(self.app.vars["osm_bbox"].get(), "120.62,31.29,120.63,31.30")
        self.app.vars["osm_pbf"].set(self.dummy_tif)
        self.app.vars["osm_shp"].set(self.shp)
        self.app.vars["out"].set(os.path.join(self.tmp.name, "city"))
        args, err = task_spec.build_command(self.app._values())
        self.assertIsNone(err)
        self.assertEqual(args[2], task_spec.OSM_CITY_SCRIPT)
        self.assertEqual(args[args.index("--height-field") + 1], "Height")
        self.assertEqual(args[args.index("--building-style") + 1], "futuristic")
        for label, style in self.gui.BUILDING_STYLES:
            with self.subTest(osm_style=style):
                self.app.vars["osm_building_style"].set(label)
                style_args, style_error = task_spec.build_command(self.app._values())
                self.assertIsNone(style_error)
                self.assertEqual(style_args[style_args.index("--building-style") + 1], style)
        self.assertNotIn("--engine", args)
        self.assertNotIn("--tool-args", " ".join(args))
        self.app._refresh_fields(self.shp)
        self.assertIn("Height", self.app.widgets["osm_height_field"][0].cget("values"))
        captured = {}

        def fail_start(command, **kwargs):
            captured["args"] = command
            raise OSError("模拟启动失败")

        with mock.patch.object(self.gui.os.path, "exists", return_value=True), \
                mock.patch.object(self.gui.process_tree, "popen", side_effect=fail_start), \
                mock.patch.object(self.gui.messagebox, "showerror"):
            self.app._start()
        self.assertEqual(captured["args"][2], task_spec.OSM_CITY_SCRIPT)
        self.assertTrue(self.app.done)
        self.app.vars["osm_pbf"].set("")
        self.app.vars["osm_shp"].set("")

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

    def test_style_change_selects_native_engine(self):
        labels = {value: label for label, value in self.gui.BUILDING_STYLES}
        for style in ("futuristic", "dark"):
            with self.subTest(style=style):
                self.app.vars["building_style"].set(labels[style])
                self.app._on_building_style()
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
        self.app.notebook.select(next(tab for tab, mode in self.app._tab_modes.items() if mode == "terrain"))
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
        self.app.notebook.select(next(tab for tab, mode in self.app._tab_modes.items() if mode == "terrain"))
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
                         ["建筑 SHP", "OSM 城市场景", "SHP 城市场景", "倾斜摄影 OSGB", "影像纠偏",
                          "DEM 地形", "OSMIUM 工具"])
        for idx, mode in ((6, "pbf_clip"), (5, "terrain"), (4, "gcj"), (3, "osgb"),
                          (2, "shp_city_scene"), (1, "osm_city_scene"), (0, "shp")):
            nb.select(idx)
            self.app.root.update()
            self.assertEqual(self.app.var_mode.get(), mode)

    def test_shared_fields_bound_to_same_var(self):
        # 共享字段在 SHP/OSGB 两页各建一个控件，必须绑同一变量，切页签不丢值；
        # 输出目录在第四页签（地形）也有一份，共 3 个实例
        for key in ("out", "geoid", "bat", "tool_args", "visible_km"):
            ws = self.app.widgets[key]
            self.assertEqual(len(ws), 4 if key == "out" else 2, key)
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

    def test_osm_tree_mode_preserves_custom_choices_and_locks(self):
        self.app.var_mode.set("osm_city_scene")
        from tree_styles import TREE_COLOR_MODES, TREE_MODES, TREE_SEASONS
        self.app.vars["osm_tree_color"].set(TREE_COLOR_MODES["yellow"])
        self.app.vars["osm_tree_season"].set(TREE_SEASONS["autumn"])
        self.assertEqual(self.app._values()["osm_tree_color"], "yellow")
        self.assertEqual(self.app._values()["osm_tree_season"], "autumn")
        self.assertEqual(str(self.app._osm_tree_season.cget("state")), "disabled")
        self.app.vars["osm_tree_color"].set(TREE_COLOR_MODES["season"])
        self.assertEqual(str(self.app._osm_tree_season.cget("state")), "readonly")
        self.app.vars["osm_tree_mode"].set(TREE_MODES["custom"])
        self.app._osm_tree_vars["pine"].set(True)
        self.assertEqual(self.app._values()["osm_tree_types"].split(",")[-1], "pine")
        self.app._set_form_locked(True)
        self.assertEqual(str(self.app._osm_tree_checks["pine"].cget("state")), "disabled")
        self.app._set_form_locked(False)
        self.assertEqual(str(self.app._osm_tree_checks["pine"].cget("state")), "normal")
        self.app.vars["osm_tree_mode"].set(TREE_MODES["all"])
        self.app._osm_tree_vars["pine"].set(False)
        self.assertEqual(str(self.app._osm_tree_checks["pine"].cget("state")), "normal")
        self.app._osm_tree_checks["pine"].invoke()
        self.assertEqual(self.app.vars["osm_tree_mode"].get(), TREE_MODES["custom"])
        self.assertTrue(self.app._osm_tree_vars["pine"].get())
class OsmCityCommandTests(unittest.TestCase):
    def test_optional_inputs_and_range_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            pbf = os.path.join(directory, "test.osm.pbf")
            with open(pbf, "wb") as stream:
                stream.write(b"stub")
            values = task_spec.spec(mode="osm_city_scene", osm_pbf=pbf,
                                    out=os.path.join(directory, "out"), osm_bbox="")
            command, error = task_spec.build_command(values)
            self.assertIsNone(error)
            self.assertNotIn("--shp", command)
            self.assertNotIn("--clip", command)
            self.assertFalse(any(arg.startswith("--bbox") for arg in command))
            self.assertIn("--tree-mode", command)
            self.assertEqual(command[command.index("--tree-mode") + 1], "all")
            self.assertEqual(command[command.index("--tree-color") + 1], "season")
            custom = dict(values, osm_tree_mode="custom", osm_tree_types="pine,oval",
                          osm_tree_season="autumn", osm_tree_color="yellow")
            command, error = task_spec.build_command(custom)
            self.assertIsNone(error)
            self.assertEqual(command[command.index("--tree-mode") + 1], "custom")
            self.assertEqual(command[command.index("--tree-types") + 1], "pine,oval")
            self.assertEqual(command[command.index("--tree-season") + 1], "autumn")
            self.assertEqual(command[command.index("--tree-color") + 1], "yellow")
            bad_color, error = task_spec.build_command(dict(values, osm_tree_color="blue"))
            self.assertIsNone(bad_color)
            self.assertIn("树木颜色", error)
            for invalid_types in ("", "pine,unknown"):
                command, error = task_spec.build_command(dict(
                    values, osm_tree_mode="custom", osm_tree_types=invalid_types))
                self.assertIsNone(command)
                self.assertIn("树木类型", error)
            for key, invalid in (("osm_bbox", "120,31,119,32"),
                                 ("osm_bbox", "nan,31,121,32"),
                                 ("osm_tile_size", "nan"),
                                 ("osm_workers", "-1"),
                                 ("osm_clip", os.path.join(directory, "missing.geojson"))):
                with self.subTest(key=key, invalid=invalid):
                    command, error = task_spec.build_command(dict(values, **{key: invalid}))
                    self.assertIsNone(command)
                    self.assertTrue(error)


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
        for style in ("white", "futuristic", "dark"):
            self.assertIn(f'value="{style}"', page)
        self.assertIn('["futuristic","dark"]', page)
        # 第四个模式页签与全部参数控件
        self.assertIn('value="terrain"', page)
        self.assertIn('id="terrain_dem"', page)
        for fid in ("terr_format", "terr_grid", "terr_method", "terr_storage",
                    "terr_maxzoom", "terr_nodata", "terr_fill_value",
                    "terr_threads", "terr_cesium_dir", "terr_name"):
            self.assertIn(f'id="{fid}"', page)
        for chk in ("terr_crop", "terr_gzip", "terr_testpage", "terr_fillbase"):
            self.assertIn(f'id="{chk}"', page)
        # 输出目录统一由一条规则控制，避免模式切换时被重复隐藏。
        self.assertIn('class="field terrain-out"', page)
        self.assertNotIn("field tiles-only terrain-out", page)
        self.assertIn('document.querySelectorAll(".terrain-out").forEach(e=>e.classList.toggle("hidden",m==="gcj"||m==="pbf_clip"));', page)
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