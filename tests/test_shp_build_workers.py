"""Bounded SHP batch scheduling and preservation of original feature order."""
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scene_run import SceneCancelled
import shp_tiles


class ShpBuildWorkerTests(unittest.TestCase):
    def test_batches_bound_tile_count_and_input_vertices(self):
        sizes = (2, 2, 2, 4, 23, 1, 1, 1)
        tasks = ((None, None, None, range(size)) for size in sizes)
        batches = list(shp_tiles._tile_batches(tasks, max_tiles=2, max_vertices=6))
        self.assertEqual([[index for index, _ in batch] for batch in batches],
                         [[0, 1], [2, 3], [4], [5, 6], [7]])
        for batch in batches:
            if len(batch) > 1:
                self.assertLessEqual(sum(len(task[3]) for _, task in batch), 6)

    def test_worker_checks_cancellation_before_each_tile(self):
        batch = [(0, ("first",)), (1, ("second",))]
        with patch.object(shp_tiles, "check_cancelled", side_effect=(None, SceneCancelled())), \
                patch.object(shp_tiles, "_build_tile") as build:
            with self.assertRaises(SceneCancelled):
                shp_tiles._build_tile_batch(batch)
            build.assert_called_once_with("first")

    def test_batched_tiles_match_serial_with_noncontiguous_features(self):
        rings, heights = [], []
        # Interleave two nearby footprints per tile with other tiles, so gathering
        # must preserve per-tile feature order even across noncontiguous spans.
        for y in (0.0, 0.0002):
            for i in range(24):
                x = 112 + i * 0.003
                lat = 38 + y
                rings.append([[(x, lat), (x + 0.0001, lat), (x, lat + 0.0001), (x, lat)]])
                heights.append(10 + len(rings))
        with tempfile.TemporaryDirectory() as temp, contextlib.redirect_stdout(io.StringIO()):
            root = Path(temp)
            serial, parallel = root / "serial", root / "parallel"
            options = {"tile_size": 125, "out_format": "glb", "building_style": "futuristic"}
            a = shp_tiles.build_features(rings, heights, serial, workers=1, **options)
            b = shp_tiles.build_features(rings, heights, parallel, workers=2, **options)
            self.assertGreater(a["tiles"], 12)
            self.assertEqual(a, b)
            outputs = {p.relative_to(serial): p.read_bytes() for p in serial.rglob("*") if p.is_file()}
            self.assertEqual(a["tile_bytes"], sum(len(data) for path, data in outputs.items()
                                                   if path.suffix == ".glb"))
            self.assertEqual(outputs, {p.relative_to(parallel): p.read_bytes()
                                       for p in parallel.rglob("*") if p.is_file()})


if __name__ == "__main__":
    unittest.main()
