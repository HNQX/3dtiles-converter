import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import shapefile
from pyproj import CRS, Transformer
from shapely.geometry import Point

import shp_scene_elements as elements
from scene_run import CANCEL_FILE_ENV, SceneCancelled, cli_cancellation


class ShpElementWorkersTests(unittest.TestCase):
    def test_workers_keep_tile_bytes_names_subtypes_and_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'facilities.shp'
            with shapefile.Writer(str(source), shapeType=shapefile.POINT) as writer:
                writer.field('fclass', 'C')
                for j in range(4):
                    for i, style in enumerate(('hospital', 'hospital', 'hospital', 'school', 'tree')):
                        writer.point(106.57 + .02 * j + .0001 * i, 29.57)
                        writer.record(style)
            source.with_suffix('.prj').write_text(CRS.from_epsg(4326).to_wkt(), encoding='utf-8')
            for fmt in ('glb', 'b3dm'):
                with self.subTest(format=fmt), patch.object(elements, 'MAX_TILE_VERTICES', 150):
                    outputs = []
                    for workers in (1, 2):
                        out = root / f'{fmt}-{workers}'
                        result = elements.build_layer(source, 'poi', out, workers=workers,
                                                      out_format=fmt, split_subtypes=True)
                        result.pop('parse_seconds')
                        result.pop('mesh_seconds')
                        outputs.append((result, {path.name: path.read_bytes() for path in out.iterdir()}))
                    result, files = outputs[0]
                    self.assertEqual(result['features'], 20)
                    self.assertGreater(result['tiles'], result['packing_cells'])
                    self.assertTrue(any(name.startswith('subtype-') for name in files))
                    self.assertEqual(outputs[0], outputs[1])

    def test_cancellation_removes_worker_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            part = elements._Part(1, 'hospital', Point(0, 0), 0., {})
            tasks = (((None, i, 0), ([part],)) for i in range(6))
            inverse = Transformer.from_crs(3857, 4326, always_xy=True)
            token = output / 'cancel'
            with patch.dict(os.environ, {CANCEL_FILE_ENV: str(token)}), cli_cancellation():
                with self.assertRaises(SceneCancelled), closing(
                        elements._mesh_results(tasks, 2, 'poi', output, 'glb', inverse, 'natural')) as results:
                    _, result, workspace = next(results)
                    self.assertTrue((workspace / result[0][0]['content']['uri']).is_file())
                    token.touch()
                    next(results)
            token.unlink()
            self.assertEqual(list(output.iterdir()), [])

    def test_invalid_worker_counts_rejected_before_input(self):
        for value in (-1, True, 1.5):
            with self.subTest(workers=value), self.assertRaisesRegex(ValueError, 'workers'):
                elements.build_layer('missing.shp', 'poi', 'unused', workers=value)


if __name__ == '__main__':
    unittest.main()
