"""Spawn-based tile generation must preserve serialized geometry and metadata."""
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import shapefile

import process_tree
import shp_tiles


ROOT = Path(__file__).resolve().parents[1]


def write_buildings(path, columns=4, rows=2, vertices=8):
    with shapefile.Writer(str(path)) as writer:
        writer.field("Height", "N", decimal=3)
        for y in range(rows):
            for x in range(columns):
                lon, lat = 112 + x * .004, 38 + y * .004
                angles = np.linspace(0, 2 * np.pi, vertices, endpoint=False)
                outer = [(lon + .0006 * np.cos(a), lat + .0006 * np.sin(a)) for a in angles]
                hole = [(lon + .0002 * np.cos(a), lat + .0002 * np.sin(a)) for a in angles[::-1]]
                writer.poly([outer + outer[:1], hole + hole[:1]])
                writer.record(12 + x + y)


class ParallelTilesTests(unittest.TestCase):
    def test_spawn_matches_serial_for_both_formats_and_materials(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source.shp"
            write_buildings(source)
            for fmt, style in (("glb", "white"), ("b3dm", "textured"),
                               ("glb", "futuristic"), ("b3dm", "neon")):
                with self.subTest(fmt=fmt, style=style):
                    outputs, stats = [], []
                    for workers in (1, 2):
                        out = root / f"{fmt}-{style}-{workers}"
                        with patch.object(shp_tiles, "dem_sampler", return_value=lambda lon, lat: 100 + (lon - 112) * 100), contextlib.redirect_stdout(io.StringIO()):
                            stats.append(shp_tiles.build(str(source), str(out), tile_size=600,
                                                         out_format=fmt, building_style=style,
                                                         dem_path="sampled-in-parent", geoid_offset=8,
                                                         workers=workers))
                        outputs.append({str(path.relative_to(out)): path.read_bytes()
                                        for path in out.rglob("*") if path.is_file()})
                    self.assertEqual(stats[0], stats[1])
                    self.assertEqual(outputs[0], outputs[1])
                    self.assertGreater(stats[0]["tiles"], 1)

    def test_real_cli_spawn(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, out = root / "source.shp", root / "tiles"
            write_buildings(source)
            result = subprocess.run([sys.executable, str(ROOT / "build_3dtiles.py"),
                                     "--shp", str(source), "--out", str(out),
                                     "--engine", "native", "--workers", "2", "--tile-size", "200"],
                                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                                    errors="replace", timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            manifest = json.loads((out / "tileset.json").read_text(encoding="utf-8"))
            self.assertGreater(len(manifest["root"]["children"]), 1)
            self.assertTrue(all((out / child["content"]["uri"]).is_file()
                                for child in manifest["root"]["children"]))

    def test_worker_failure_leaves_manifest_unwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source, out = root / "source.shp", root / "tiles"
            write_buildings(source)
            out.mkdir()
            # A directory at one tile's filename produces a real child-process write failure.
            with contextlib.redirect_stdout(io.StringIO()):
                shp_tiles.build(str(source), str(root / "reference"), workers=1, tile_size=200)
            reference = json.loads((root / "reference" / "tileset.json").read_text())
            (out / reference["root"]["children"][0]["content"]["uri"]).mkdir(parents=True)
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(OSError):
                shp_tiles.build(str(source), str(out), workers=2, tile_size=200)
            self.assertFalse((out / "tileset.json").exists())

    def test_cancellation_stops_spawn_pool_workers(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            script = root / "pool.py"
            script.write_text(
                "from concurrent.futures import ProcessPoolExecutor\n"
                "import multiprocessing, sys, time\n"
                "from pathlib import Path\n"
                "def heartbeat(path):\n"
                "    for _ in range(100):\n"
                "        with open(path, 'a') as stream:\n"
                "            stream.write('beat\\n')\n"
                "        time.sleep(0.1)\n"
                "if __name__ == '__main__':\n"
                "    with ProcessPoolExecutor(max_workers=2, mp_context=multiprocessing.get_context('spawn')) as pool:\n"
                "        futures = [pool.submit(heartbeat, str(Path(sys.argv[1]) / ('beat' + str(i)))) for i in range(2)]\n"
                "        for future in futures:\n"
                "            future.result()\n", encoding="utf-8")
            beats = [root / "beat0", root / "beat1"]
            with (root / "pool.log").open("w") as log:
                proc = process_tree.popen([sys.executable, str(script), str(root)],
                                          stdout=log, stderr=log)
                try:
                    deadline = time.monotonic() + 15
                    while time.monotonic() < deadline:
                        if all(path.exists() and path.stat().st_size > 0 for path in beats):
                            break
                        time.sleep(0.1)
                    self.assertTrue(all(path.exists() and path.stat().st_size > 0 for path in beats))
                    before = [path.stat().st_size for path in beats]
                    time.sleep(0.3)
                    self.assertTrue(all(path.stat().st_size > size for path, size in zip(beats, before)))
                    proc.kill()
                    proc.wait(timeout=15)
                    time.sleep(0.3)
                    after = [path.stat().st_size for path in beats]
                    time.sleep(0.5)
                    self.assertEqual([path.stat().st_size for path in beats], after)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=15)
                    proc.release()

    def test_worker_selection(self):
        with patch.object(shp_tiles.os, "cpu_count", return_value=12):
            self.assertEqual(shp_tiles._resolve_workers(0, 7, 100000), 1)
            self.assertEqual(shp_tiles._resolve_workers(0, 80, 19999), 1)
            self.assertEqual(shp_tiles._resolve_workers(0, 8, 20000), 4)
            self.assertEqual(shp_tiles._resolve_workers(1, 80, 100000), 1)
            self.assertEqual(shp_tiles._resolve_workers(8, 2, 100000), 2)
        for value in (-1, 1.5, True):
            with self.assertRaises(ValueError):
                shp_tiles._resolve_workers(value, 8, 20000)


if __name__ == "__main__":
    unittest.main()
