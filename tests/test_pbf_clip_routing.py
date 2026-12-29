import tempfile
import unittest
from pathlib import Path
from unittest import mock

import task_spec


class PbfClipRoutingTests(unittest.TestCase):
    def test_command_preserves_paths_and_ignores_conversion_fields(self):
        with tempfile.TemporaryDirectory(prefix="pbf routing ") as root:
            source = Path(root, "input.osm.pbf")
            polygon = Path(root, "region.geojson")
            source.touch()
            polygon.touch()
            output = str(Path(root, "result.pbf"))
            values = task_spec.spec(mode="pbf_clip", clip_pbf_in=str(source),
                                    clip_geojson=str(polygon), clip_pbf_out=output,
                                    no_convert=True, engine="tool", out="tiles")
            args, error = task_spec.build_command(values)
            self.assertIsNone(error)
            self.assertEqual(args, [task_spec.PYTHON, "-u", task_spec.PBF_CLIP_SCRIPT,
                                    "--input", str(source), "--clip", str(polygon),
                                    "--out", output])

    def test_required_inputs_and_output(self):
        args, error = task_spec.build_command(task_spec.spec(mode="pbf_clip"))
        self.assertIsNone(args)
        self.assertEqual(len(error.splitlines()), 3)

    def test_output_cannot_replace_source(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root, "input.pbf")
            polygon = Path(root, "region.geojson")
            source.touch()
            polygon.touch()
            args, error = task_spec.build_command(task_spec.spec(
                mode="pbf_clip", clip_pbf_in=str(source), clip_geojson=str(polygon),
                clip_pbf_out=str(source)))
            self.assertIsNone(args)
            self.assertTrue(error)

    def test_desktop_last_tab_and_values(self):
        import tkinter as tk
        import build_3dtiles_gui
        root = tk.Tk()
        root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as config_directory:
                app = build_3dtiles_gui.App(root, config_path=Path(config_directory) / "config.json")
            app.notebook.select(app.notebook.index("end") - 1)
            root.update()
            self.assertEqual(app.var_mode.get(), "pbf_clip")
            self.assertEqual(app.notebook.tab("current", "text"), "OSMIUM 工具")
            for key in ("clip_pbf_in", "clip_geojson", "clip_pbf_out"):
                app.vars[key].set(key + ".path")
                self.assertEqual(app._values()[key], key + ".path")
                self.assertTrue(app.widgets[key])
        finally:
            for callback in root.tk.splitlist(root.tk.call("after", "info")):
                root.after_cancel(callback)
            root.destroy()

    def test_desktop_operation_fields_restore_after_switching(self):
        import tkinter as tk
        import build_3dtiles_gui
        from osmium_tools import OPERATIONS, form_for
        root = tk.Tk()
        root.withdraw()
        callback_errors = mock.Mock()
        root.report_callback_exception = callback_errors
        try:
            with tempfile.TemporaryDirectory() as config_directory:
                app = build_3dtiles_gui.App(root, config_path=Path(config_directory) / "config.json")
            for operation in list(OPERATIONS) * 2:
                app.vars["osmium_operation"].set(operation)
                root.update_idletasks()
                callback_errors.assert_not_called()
                form = form_for(operation)
                expected = {0: True, 1: form["polygon"], 2: bool(form["parameter"]),
                            3: bool(form["output"]), 5: bool(form["secondary"])}
                for row, visible in expected.items():
                    for widget in app._osmium_rows[row]:
                        self.assertEqual(widget.winfo_manager() == "grid", visible,
                                         (operation, row))
                self.assertEqual(app._osmium_presets.winfo_manager() == "grid",
                                 operation == "标签筛选")
            app.vars["osmium_operation"].set("裁剪")
            app.vars["clip_pbf_out"].set("clip.pbf")
            app.vars["osmium_operation"].set("GeoJSON 导出")
            self.assertEqual(app.vars["clip_pbf_out"].get(), "")
            app.vars["clip_pbf_out"].set("export.geojson")
            app.vars["osmium_operation"].set("裁剪")
            self.assertEqual(app.vars["clip_pbf_out"].get(), "clip.pbf")
            app.vars["osmium_operation"].set("标签筛选")
            app.vars["osmium_parameter"].set("w/highway")
            app.vars["osmium_operation"].set("对象提取")
            self.assertEqual(app.vars["osmium_parameter"].get(), "")
            app.vars["osmium_parameter"].set("w10")
            app.vars["osmium_operation"].set("标签筛选")
            self.assertEqual(app.vars["osmium_parameter"].get(), "w/highway")
        finally:
            for callback in root.tk.splitlist(root.tk.call("after", "info")):
                root.after_cancel(callback)
            root.destroy()

    def test_secondary_input_required_and_ordered(self):
        import json
        with tempfile.TemporaryDirectory() as directory:
            old = Path(directory, "old.osm")
            new = Path(directory, "new.osm")
            old.touch()
            new.touch()
            values = task_spec.spec(mode="pbf_clip", osmium_operation="差异比较",
                                    clip_pbf_in=str(old), osmium_secondary=str(new),
                                    clip_pbf_out="stale.pbf")
            args, error = task_spec.build_command(values)
            self.assertIsNone(error)
            self.assertEqual(json.loads(args[args.index("--inputs") + 1]), [str(old), str(new)])
            self.assertEqual(args[args.index("--out") + 1], "")
            values["clip_pbf_in"] = str(old) + "|" + str(new)
            values["osmium_secondary"] = ""
            args, error = task_spec.build_command(values)
            self.assertIsNone(args)
            self.assertTrue(error)

    def test_web_last_mode_and_fields(self):
        import re
        import web_gui
        modes = re.findall(r'name="mode" value="([^"]+)"', web_gui.PAGE)
        self.assertEqual(modes[-1], "pbf_clip")
        for key in ("clip_pbf_in", "clip_geojson", "clip_pbf_out"):
            self.assertIn(f'id="{key}"', web_gui.PAGE)
        self.assertIn('if(m==="pbf_clip"){syncOsmiumForm();return;}', web_gui.PAGE)

    def test_web_start_tracks_pbf_output(self):
        import web_gui
        values = task_spec.spec(mode="pbf_clip", clip_pbf_out="result.pbf")
        with mock.patch.object(web_gui, "build_command", return_value=(["python", "clip.py", "--out", "result.pbf"], None)), \
                mock.patch.object(web_gui.process_tree, "popen"), \
                mock.patch.object(web_gui.threading, "Thread"):
            with web_gui.LOCK:
                original = dict(web_gui.STATE)
                web_gui.STATE["running"] = False
            try:
                result, error = web_gui.start(values)
                self.assertTrue(result)
                self.assertIsNone(error)
                self.assertEqual(web_gui.STATE["mode"], "pbf_clip")
                self.assertEqual(web_gui.STATE["out"], "result.pbf")
                self.assertEqual(web_gui.state(0)["tiles"], 0)
            finally:
                with web_gui.LOCK:
                    web_gui.STATE.update(original)
                web_gui.PROC[0] = None


if __name__ == "__main__":
    unittest.main()
