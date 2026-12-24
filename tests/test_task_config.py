"""Desktop configuration persistence through the GUI's normal restore path."""
import copy
import json
from pathlib import Path
import tempfile
import tkinter as tk
import unittest
from unittest import mock

import build_3dtiles_gui as gui
from tree_styles import PLANT_STYLES, TREE_MODES


class TaskConfigTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.config_path = Path(self.directory.name) / "config.json"
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = gui.App(self.root, config_path=self.config_path)
        self.root.update()

    def tearDown(self):
        for callback in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(callback)
        self.root.destroy()
        self.directory.cleanup()

    def test_full_snapshot_restores_paths_modes_and_selections(self):
        self.app.notebook.select(1)
        self.root.update()
        for key, value in {
            "shp": "D:/项目/建筑.shp", "osm_pbf": "D:/地图/城市.osm.pbf",
            "osm_shp": "D:/项目/覆盖.shp", "out": "D:/输出/城市场景",
            "tif_in": "D:/影像/输入.tif", "tif_out": "D:/自定义/结果.tif",
            "height_field": "custom_height", "osm_height_field": "高程",
            "osgb": "D:/倾斜摄影", "terrain_dem": "D:/地形/dem.tif",
        }.items():
            self.app.vars[key].set(value)
        self.app.vars["osm_tree_mode"].set(TREE_MODES["custom"])
        self.app.vars["osm_plant_style"].set(PLANT_STYLES["billboard"])
        self.app._osm_tree_vars["pine"].set(True)
        self.app._osm_tree_vars["round"].set(False)
        self.app._osm_plant_vars["tree"].set(False)
        self.app._sync_plant_controls()
        self.app.var_draco.set(True)
        self.app.var_terr_gzip.set(True)
        self.app.var_epsg.set("3857")
        expected = self.app._snapshot_config()
        self.app._save_config()
        self.assertEqual(json.loads(self.config_path.read_text(encoding="utf-8")), expected)
        self.app.vars["out"].set("changed")
        self.app._osm_plant_vars["tree"].set(True)
        self.app._load_config()
        self.root.update()
        self.assertEqual(self.app._snapshot_config(), expected)
        self.assertEqual(self.app.var_mode.get(), "osm_city_scene")
        self.assertEqual(self.app._values()["osm_plant_types"], "shrub,flowers")

    def test_loading_project_config_switches_active_save_target(self):
        project_a = self.config_path.parent / "A" / "config.json"
        project_b = self.config_path.parent / "B" / "config.json"
        project_a.parent.mkdir()
        project_b.parent.mkdir()
        self.app.vars["out"].set("project-A-output")
        self.app._write_config(project_a, self.app._snapshot_config())
        self.app.vars["out"].set("project-B-output")
        self.app._write_config(project_b, self.app._snapshot_config())
        project_a_before = project_a.read_bytes()

        self.app._load_config(project_b)
        self.assertEqual(self.app.config_path, str(project_b.resolve()))
        self.assertEqual(self.app.vars["out"].get(), "project-B-output")
        self.app.vars["out"].set("project-B-updated")
        self.app._save_config()

        self.assertEqual(project_a.read_bytes(), project_a_before)
        self.assertEqual(json.loads(project_b.read_text(encoding="utf-8"))["vars"]["out"],
                         "project-B-updated")

    def test_both_styles_save_restore_and_reach_cli(self):
        from task_spec import build_command

        self.app.notebook.select(1)
        self.root.update()
        pbf = self.config_path.with_suffix('.pbf')
        pbf.touch()
        self.app.vars['osm_pbf'].set(str(pbf))
        self.app.vars['out'].set(str(pbf.parent / 'out'))
        checks = self.app._osm_plant_style_checks
        checks['billboard'].invoke()
        self.assertTrue(all(check.instate(['selected']) for check in checks.values()))
        self.assertFalse(self.app._osm_tree_mode.instate(['disabled']))
        self.assertFalse(self.app._osm_plant_checks['tree'].instate(['disabled']))
        self.app._save_config()
        checks['mesh'].invoke()
        self.assertEqual(self.app._values()['osm_plant_style'], 'billboard')
        self.app._load_config()
        self.assertTrue(all(check.instate(['selected']) for check in checks.values()))
        args, error = build_command(self.app._values())
        self.assertFalse(error, error)
        self.assertEqual(args[args.index('--plant-style') + 1], 'both')

    def test_all_task_types_restore_selected_tab(self):
        for tab, mode in self.app._tab_modes.items():
            with self.subTest(mode=mode):
                self.app.notebook.select(tab)
                self.root.update()
                saved = self.app._snapshot_config()
                self.app.notebook.select(0)
                self.root.update()
                self.app._apply_config(saved)
                self.root.update()
                self.assertEqual(self.app.var_mode.get(), mode)
                self.assertEqual(self.app._tab_modes[self.app.notebook.select()], mode)

    def test_invalid_document_preserves_entire_form(self):
        original = self.app._snapshot_config()
        invalid_documents = [[], {"version": 999}, {"mode": "invalid"}]
        for key, value in (("out", []), ("osm_buildings_only", "false"),
                           ("osm_plant_style", "invalid")):
            document = copy.deepcopy(original)
            document["vars"][key] = value
            invalid_documents.append(document)
        for document in invalid_documents:
            with self.subTest(document=document), self.assertRaises((ValueError, TypeError)):
                self.app._apply_config(document)
            self.assertEqual(self.app._snapshot_config(), original)
        self.config_path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.app._load_config()
        self.assertEqual(self.app._snapshot_config(), original)

    def test_partial_config_accepts_unknown_keys(self):
        self.app._apply_config({"version": 1, "mode": "shp",
                                "vars": {"shp": "missing-but-remembered.shp", "future": "value"}})
        self.assertEqual(self.app.vars["shp"].get(), "missing-but-remembered.shp")
        self.assertNotIn("future", self.app.vars)

    def test_failed_atomic_replace_preserves_existing_file(self):
        self.app._save_config()
        previous = self.config_path.read_bytes()
        self.app.vars["out"].set("new-output")
        with mock.patch.object(gui.os, "replace", side_effect=OSError("write failed")):
            with self.assertRaises(OSError):
                self.app._save_config()
        self.assertEqual(self.config_path.read_bytes(), previous)
        self.assertEqual(list(self.config_path.parent.iterdir()), [self.config_path])

    def test_restart_automatically_restores_saved_configuration(self):
        self.app.notebook.select(1)
        self.root.update()
        self.app.vars["osm_pbf"].set("D:/地图/source.pbf")
        self.app.vars["out"].set("D:/输出")
        self.app._save_config()
        second_root = tk.Toplevel(self.root)
        try:
            restored = gui.App(second_root, config_path=self.config_path)
            second_root.update()
            self.assertEqual(restored.vars["osm_pbf"].get(), "D:/地图/source.pbf")
            self.assertEqual(restored.vars["out"].get(), "D:/输出")
            self.assertEqual(restored.var_mode.get(), "osm_city_scene")
        finally:
            second_root.destroy()

    def test_load_is_disabled_during_conversion(self):
        self.app._save_config()
        self.app._set_form_locked(True)
        try:
            with self.assertRaises((ValueError, RuntimeError)):
                self.app._load_config()
        finally:
            self.app._set_form_locked(False)


if __name__ == "__main__":
    unittest.main()
