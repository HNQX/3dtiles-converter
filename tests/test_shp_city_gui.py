"""Shapefile-only city task command routing and desktop selection."""
from pathlib import Path
import tempfile
import tkinter as tk
from tkinter import font, ttk
import unittest
from unittest import mock

import build_3dtiles_gui as gui
from task_spec import SHP_CITY_SCRIPT, build_command, spec


class ShpCityTaskTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)

    def test_repeatable_layers_and_optional_bbox(self):
        files = [self.base / "建筑.shp", self.base / "river with spaces.shp"]
        for path in files:
            path.touch()
        values = spec(mode="shp_city_scene", out=str(self.base / "out"),
                      shp_city_layers=[("building", str(files[0])), ("water_line", str(files[1]))],
                      shp_city_building_style="civic", shp_city_out_format="glb",
                      shp_city_height_field="楼高", shp_city_workers="1")
        args, error = build_command(values)
        self.assertIsNone(error)
        self.assertEqual(args[2], SHP_CITY_SCRIPT)
        self.assertEqual([args[i + 1:i + 3] for i, arg in enumerate(args) if arg == "--layer"],
                         [["building", str(files[0])], ["water_line", str(files[1])]])
        self.assertEqual(args[args.index("--height-field") + 1], "楼高")
        self.assertEqual(args[args.index("--building-style") + 1], "civic")
        self.assertEqual(args[args.index("--out-format") + 1], "glb")
        self.assertFalse(any(arg.startswith("--bbox") for arg in args))
        self.assertNotIn("--dem", args)
        self.assertEqual(args[args.index("--building-compression") + 1], "meshopt")
        values["shp_city_compression"] = "none"
        values["shp_city_bbox"] = "-75,40,-74,41"
        args, error = build_command(values)
        self.assertIsNone(error)
        self.assertIn("--bbox=-75.0,40.0,-74.0,41.0", args)
        self.assertEqual(args[args.index("--building-compression") + 1], "none")
        values["shp_city_bbox"] = "110,90,111,92"
        self.assertIn("bbox", build_command(values)[1])

    def test_disallows_duplicate_source_and_output_ancestor(self):
        source = self.base / "roads.shp"
        source.touch()
        args, error = build_command(spec(mode="shp_city_scene", out=str(self.base),
                                         shp_city_layers=[("road", str(source)), ("rail", str(source))]))
        self.assertIsNone(args)
        self.assertIn("重复", error)
        self.assertIn("输出目录不能包含输入 SHP", error)

    def test_web_city_cancel_signals_child(self):
        import web_gui

        proc = mock.Mock()
        proc.poll.return_value = None
        with mock.patch.dict(web_gui.STATE, running=True, cancelled=False), \
                mock.patch.object(web_gui, "PROC", [proc]):
            self.assertIsNone(web_gui.cancel())
            self.assertTrue(web_gui.STATE["cancelled"])
        proc.request_cancel.assert_called_once_with()
        proc.kill.assert_not_called()

    def test_filename_role_hints(self):
        for name, expected in {"路网合集.shp": "road", "轨道交通合集.shp": "rail",
                               "水系-AI解译.shp": "water_area", "水系线.shp": "water_line",
                               "water_lines_osm.shp": "water_line", "公园面.shp": "green",
                               "地铁站出入口.shp": "poi", "公交车站.shp": "poi",
                               "building_shenzhen.shp": "building", "anything.shp": "",
                               "道路_轨道.shp": ""}.items():
            with self.subTest(name=name):
                self.assertEqual(gui.guess_shp_city_role(name), expected)


class ShpCityDesktopTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name)
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self._destroy_root)
        self.root.tk.call("tk", "scaling", 2.5)  # Simulate a high-DPI remote display.
        self.app = gui.App(self.root, config_path=self.base / "config.json")
        self.app.notebook.select(next(tab for tab, mode in self.app._tab_modes.items() if mode == "shp_city_scene"))
        self.root.update()

    def _destroy_root(self):
        for callback in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(callback)
        self.root.destroy()

    def test_cancel_requests_cleanup_instead_of_killing_scene(self):
        self.app.proc = mock.Mock()
        self.app.proc.poll.return_value = None
        self.assertTrue(self.app._cancel())
        self.app.proc.request_cancel.assert_called_once_with()
        self.app.proc.kill.assert_not_called()
        self.assertTrue(self.app.cancelled)

    def test_close_waits_for_scene_cleanup(self):
        self.app.proc = mock.Mock()
        self.app.proc.poll.return_value = None
        with mock.patch.object(gui.messagebox, "askokcancel", return_value=True), \
                mock.patch.object(self.app, "_close_window") as close:
            self.app._on_close()
            self.app.proc.request_cancel.assert_called_once_with()
            close.assert_not_called()
            self.app._finished(130)
            close.assert_called_once_with()

    def test_layer_rows_fit_high_dpi_font(self):
        tree = self.app._city_layer_tree
        style = ttk.Style(self.root)
        name = tree.cget("style")
        table_font = font.nametofont(style.lookup(name, "font"), root=self.root)
        self.assertGreater(int(style.lookup(name, "rowheight")), table_font.metrics("linespace"))
        self.root.deiconify()
        first = tree.insert("", "end", values=("否", "建筑", "建筑.shp"))
        tree.insert("", "end", values=("是", "水系线", "水系线.shp"))
        self.root.update()
        self.assertGreater(tree.bbox(first)[3], table_font.metrics("linespace"))

    def test_layer_list_expands_and_wheel_only_moves_the_page(self):
        self.root.deiconify()
        tree = self.app._city_layer_tree
        for i in range(16):
            self.app._insert_city_layer(str(self.base / f"road{i}.shp"), "road", True)
        self.app._sync_city_controls()
        self.root.update()
        last = tree.get_children()[-1]
        self.assertEqual(int(tree.cget("height")), 16)
        self.assertEqual(tree.yview(), (0.0, 1.0))
        self.assertTrue(tree.bbox(last))
        self.assertTrue(all(isinstance(child, ttk.Treeview) for child in tree.master.winfo_children()))
        page = self.app.notebook.nametowidget(self.app.notebook.select())
        canvas = self.app._form_views[page]
        tabs_y = self.app.notebook.winfo_rooty()
        before = canvas.canvasy(0)
        tree.event_generate("<MouseWheel>", delta=-120)
        self.root.update()
        self.assertEqual(canvas.canvasy(0) - before, 48)
        self.assertEqual(tree.yview(), (0.0, 1.0))
        self.assertEqual(self.app.notebook.winfo_rooty(), tabs_y)

        combo = self.app.widgets["shp_city_out_format"][0]
        value = combo.get()
        before = canvas.canvasy(0)
        combo.event_generate("<MouseWheel>", delta=-120)
        self.root.update()
        self.assertEqual(canvas.canvasy(0) - before, 48)
        self.assertEqual(combo.get(), value)

        self.app.notebook.select(0)
        self.root.update()
        other = self.app.notebook.nametowidget(self.app.notebook.select())
        self.assertEqual(self.app._form_views[other].canvasy(0), 0)
        self.app.notebook.select(page)
        self.root.update()
        self.assertEqual(canvas.canvasy(0), 96)

        tree.selection_set(last)
        self.root.update()
        self.assertEqual(self.app._city_selection_path.get(), str(self.base / "road15.shp"))
        self.app._remove_city_selection()
        self.root.update()
        self.assertEqual(int(tree.cget("height")), 15)
        self.assertEqual(tree.yview(), (0.0, 1.0))

    def test_log_does_not_jump_when_reviewing_history(self):
        self.root.deiconify()
        self.root.update()
        log = self.app.log_text
        self.app._append_log("\n".join(f"log {i}" for i in range(250)) + "\n")
        self.root.update()
        self.assertAlmostEqual(log.yview()[1], 1.0)
        log.yview_moveto(0.25)
        before = log.index("@0,10")
        self.app._append_log("new line\n")
        self.root.update()
        self.assertEqual(log.index("@0,10"), before)
        self.assertLess(log.yview()[1], 1.0)
        log.see("end")
        self.app._append_log("another line\n")
        self.root.update()
        self.assertAlmostEqual(log.yview()[1], 1.0)

    def test_folder_only_lists_candidates_role_and_enable_are_explicit(self):
        inputs = self.base / "shp_to_use"
        inputs.mkdir()
        for name in ("roads.shp", "roads_ai.shp", "parks.shp", "unknown.shp", "readme.txt"):
            (inputs / name).touch()
        with mock.patch.object(gui.filedialog, "askdirectory", return_value=str(inputs)):
            self.app._pick_city_folder()
        self.assertEqual(len(self.app._city_layers), 4)
        self.assertEqual(self.app._values()["shp_city_layers"], [])
        tree = self.app._city_layer_tree
        unknown = next(iid for iid, row in self.app._city_layers.items() if not row["role"])
        tree.selection_set(unknown)
        self.root.update()
        self.assertTrue(self.app._btns["city_enable"][0].instate(["disabled"]))
        self.app._city_role_var.set("兴趣点")
        self.app._set_city_role()
        self.app._enable_city_selection(True)
        self.app.vars["shp_city_out"].set(str(self.base / "scene"))
        self.app._save_config()
        values = self.app._values()
        self.assertEqual(values["out"], str(self.base / "scene"))
        self.assertEqual(values["shp_city_layers"], [("poi", str(inputs / "unknown.shp"))])
        self.assertIsNone(build_command(values)[1])
        self.app._remove_city_selection()
        self.assertEqual(len(self.app._city_layers), 3)
        self.app._load_config()
        self.root.update()
        self.assertEqual(len(self.app._city_layers), 4)
        self.assertEqual(self.app._values(), values)

    def test_file_add_enables_unique_roles_only(self):
        paths = tuple(str(self.base / name) for name in ("road.shp", "roads_ai.shp", "rail.shp"))
        with mock.patch.object(gui.filedialog, "askopenfilenames", return_value=paths):
            self.app._pick_city_files()
            self.app._pick_city_files()
        self.assertEqual(len(self.app._city_layers), 3)
        self.assertEqual(self.app._values()["shp_city_layers"], [("rail", paths[-1])])


if __name__ == "__main__":
    unittest.main()
