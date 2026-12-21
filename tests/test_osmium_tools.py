"""Exercise every Osmium tool form and its bundled command end to end."""
import json
import os
import sys
from pathlib import Path
import subprocess
import tempfile
import unittest

import osmium_tools


class OsmiumToolsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="osmium-tools ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.executable = osmium_tools.osmium_executable()
        if self.executable is None:
            self.skipTest("Bundled Osmium executable is unavailable")

        base_nodes = """\
<node id="1" version="1" timestamp="2020-01-01T00:00:00Z" lat="0.5" lon="0.5"><tag k="amenity" v="cafe"/><tag k="name" v="one"/></node>
<node id="2" version="1" timestamp="2020-01-01T00:00:00Z" lat="0.5" lon="0.8"/>
<node id="3" version="1" timestamp="2020-01-01T00:00:00Z" lat="0.8" lon="0.8"/>
<way id="10" version="1" timestamp="2020-01-01T00:00:00Z"><nd ref="1"/><nd ref="2"/><tag k="highway" v="road"/></way>
<relation id="20" version="1" timestamp="2020-01-01T00:00:00Z"><member type="way" ref="10" role="outer"/><tag k="type" v="multipolygon"/></relation>"""
        updated_nodes = """\
<node id="1" version="2" timestamp="2021-01-01T00:00:00Z" lat="0.5" lon="0.5"><tag k="amenity" v="restaurant"/><tag k="name" v="one"/></node>
<node id="2" version="1" timestamp="2020-01-01T00:00:00Z" lat="0.5" lon="0.8"/>
<node id="3" version="1" timestamp="2020-01-01T00:00:00Z" lat="0.8" lon="0.8"/>
<way id="10" version="1" timestamp="2020-01-01T00:00:00Z"><nd ref="1"/><nd ref="2"/><tag k="highway" v="road"/></way>
<relation id="20" version="1" timestamp="2020-01-01T00:00:00Z"><member type="way" ref="10" role="outer"/><tag k="type" v="multipolygon"/></relation>"""
        self._write_osm("base.osm", base_nodes)
        self._write_osm("updated.osm", updated_nodes)
        self._write_osm("other.osm", '<node id="100" version="1" timestamp="2020-01-01T00:00:00Z" lat="2" lon="2"/>')
        self._write_osm("history.osm", """\
<node id="1" version="1" timestamp="2020-01-01T00:00:00Z" lat="0" lon="0"/>
<node id="1" version="2" timestamp="2021-01-01T00:00:00Z" lat="0" lon="0"/>
<node id="1" version="3" timestamp="2022-01-01T00:00:00Z" lat="0" lon="0"/>""")
        self._run_osmium("cat", "-f", "pbf", "-o", self.root / "base.pbf", "-O", self.root / "base.osm")
        self._run_osmium("cat", "-f", "pbf", "-o", self.root / "updated.pbf", "-O", self.root / "updated.osm")
        self._run_osmium("cat", "-f", "pbf", "-o", self.root / "other.pbf", "-O", self.root / "other.osm")
        self._run_osmium("cat", "-f", "pbf,history=true", "-o", self.root / "history.pbf", "-O", self.root / "history.osm")
        self._run_osmium("derive-changes", "-o", self.root / "changes.osc", "-O",
                         self.root / "base.pbf", self.root / "updated.pbf")
        self.polygon = self.root / "boundary.geojson"
        self.polygon.write_text(json.dumps({"type": "Polygon", "coordinates": [
            [[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]}), encoding="utf-8")

    def _write_osm(self, name, objects):
        path = self.root / name
        path.write_text(f'<osm version="0.6" generator="test">{objects}</osm>', encoding="utf-8")

    def _run_osmium(self, *arguments):
        result = subprocess.run([str(self.executable), *map(str, arguments)],
                                capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def _operation(self, command):
        return next(label for label, (name, _hint, _suffix) in osmium_tools.OPERATIONS.items()
                    if name == command)

    def _run(self, command, inputs, parameter="", output=""):
        return osmium_tools.run(self._operation(command),
                                [str(self.root / name) for name in inputs],
                                parameter, str(self.root / output) if output else "")

    def _fileinfo(self, path):
        return self._run_osmium("fileinfo", "-e", self.root / path).stdout

    def test_dynamic_forms_cover_all_commands(self):
        self.assertEqual(len(osmium_tools.OPERATIONS), 14)
        for label, (command, _hint, suffix) in osmium_tools.OPERATIONS.items():
            with self.subTest(command=command):
                form = osmium_tools.form_for(label)
                self.assertEqual(form["suffix"], suffix)
                self.assertEqual(form["polygon"], command == "extract")
                self.assertIsInstance(form["input"], str)
                self.assertIsInstance(form["parameter"], str)
                self.assertIsInstance(form["output"], str)

    def test_all_fourteen_operations_execute(self):
        self._run("extract", ["base.pbf"], str(self.polygon), "extract.pbf")
        self._run("tags-filter", ["base.pbf"], "w/highway", "filtered.pbf")
        self._run("merge", ["base.pbf", "other.pbf"], output="merged.pbf")
        self._run("check-refs", ["base.pbf"])
        self._run("fileinfo", ["base.pbf"])
        self._run("cat", ["base.pbf"], output="converted.osm")
        self._run("export", ["base.pbf"], output="export.geojson")
        self.assertTrue((self.root / "export.geojson").is_file())
        self.assertIn('"FeatureCollection"', (self.root / "export.geojson").read_text(encoding="utf-8"))
        self._run("tags-count", ["base.pbf"], "amenity")
        counts = self._run_osmium("tags-count", self.root / "base.pbf", "amenity")
        self.assertIn('"amenity"', counts.stdout)
        self.assertEqual(self._run("getid", ["base.pbf"], "w10", "object.pbf"), None)
        self._run("sort", ["base.pbf"], output="sorted.pbf")
        self.assertEqual(self._run("diff", ["base.pbf", "updated.pbf"]), None)
        self._run("derive-changes", ["base.pbf", "updated.pbf"], output="derived.osc")
        self._run("apply-changes", ["base.pbf", "changes.osc"], output="applied.pbf")
        self._run("time-filter", ["history.pbf"],
                  "2020-06-01T00:00:00Z 2021-06-01T00:00:00Z", "time-span.pbf")

        for path in ("extract.pbf", "filtered.pbf", "merged.pbf", "object.pbf", "sorted.pbf",
                     "applied.pbf", "time-span.pbf"):
            with self.subTest(output=path):
                info = self._fileinfo(path)
                self.assertIn("Format: PBF", info)
        self.assertIn("Format: XML", self._fileinfo("converted.osm"))
        self.assertTrue((self.root / "derived.osc").stat().st_size > 0)

        history_output = self._fileinfo("history.pbf")
        self.assertIn("With history: yes", history_output)
        time_output = self._fileinfo("time-span.pbf")
        self.assertIn("First: 2020-01-01T00:00:00Z", time_output)
        self.assertIn("Last: 2021-01-01T00:00:00Z", time_output)
        shown = self._run_osmium("show", self.root / "time-span.pbf").stdout
        self.assertIn("2020-01-01T00:00:00Z", shown)
        self.assertIn("2021-01-01T00:00:00Z", shown)

    def test_hidden_cli_forwards_engine_reports(self):
        environment = dict(os.environ, PYTHONIOENCODING="utf-8")
        for command, expected in (("fileinfo", "Number of nodes:"),
                                  ("tags-count", '"amenity"'),
                                  ("check-refs", "引用检查通过"),
                                  ("diff", "发现差异")):
            with self.subTest(command=command):
                inputs = [str(self.root / "base.pbf")]
                if command == "diff":
                    inputs.append(str(self.root / "updated.pbf"))
                result = subprocess.run(
                    [sys.executable, "-u", str(Path(osmium_tools.__file__)),
                     "--operation", self._operation(command), "--inputs", json.dumps(inputs)],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=environment,
                    text=True, encoding="utf-8", errors="replace",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertIn(expected, result.stdout)

    def test_check_refs_failure_is_reported_by_osmium(self):
        invalid = self.root / "missing-ref.osm"
        invalid.write_text('<osm version="0.6"><node id="1" lat="0" lon="0"/>'
                           '<way id="1"><nd ref="999"/></way></osm>', encoding="utf-8")
        self._run_osmium("cat", "-f", "pbf", "-o", self.root / "missing-ref.pbf", "-O", invalid)
        with self.assertRaisesRegex(RuntimeError, "缺失.*退出码 1"):
            self._run("check-refs", ["missing-ref.pbf"])
        result = subprocess.run(
            [sys.executable, "-u", str(Path(osmium_tools.__file__)),
             "--operation", self._operation("check-refs"),
             "--inputs", json.dumps([str(self.root / "missing-ref.pbf")])],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=dict(os.environ, PYTHONIOENCODING="utf-8"),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertEqual(result.returncode, 1)
        self.assertIn("999", result.stdout)
        self.assertIn("缺失", result.stdout)

    def test_diff_accepts_difference_exit_code(self):
        self.assertEqual(self._run("diff", ["base.pbf", "updated.pbf"]), None)


if __name__ == "__main__":
    unittest.main()
