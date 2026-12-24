from collections import Counter
import json
import math
from pathlib import Path
import struct
import tempfile
import unittest

import numpy as np
from unittest.mock import patch
from pyproj import CRS, Transformer
import shapefile
from shapely.geometry import Polygon, box
from shapely.ops import unary_union

from build_3dtiles import ecef
from osm_scene_elements import (
    SURFACE_GRID_M, WATER_GRID_OVERLAP_M, WATER_MAX_EDGE_M, _triangles, surface_grid_parts,
    water_grid_parts, water_mesh_parts, water_surface_normals, _append_water_surface,
)
from shp_scene_elements import build_layer


def _tile_positions(path):
    data = path.read_bytes()
    offset = 0
    if data[:4] == b'b3dm':
        ft_len = struct.unpack_from('<I', data, 12)[0]
        center = json.loads(data[28:28 + ft_len])['RTC_CENTER']
        offset = 28 + sum(struct.unpack_from('<4I', data, 12))
    size = struct.unpack_from('<I', data, offset + 12)[0]
    gltf = json.loads(data[offset + 20:offset + 20 + size])
    accessor = gltf['accessors'][gltf['meshes'][0]['primitives'][0]['attributes']['POSITION']]
    view = gltf['bufferViews'][accessor['bufferView']]
    buffer_offset = offset + 28 + size + view.get('byteOffset', 0) + accessor.get('byteOffset', 0)
    pos = np.frombuffer(data, dtype='<f4', count=accessor['count'] * 3, offset=buffer_offset).reshape((-1, 3))
    if not offset:
        x, y, z = gltf['nodes'][0]['translation']
        center = [x, -z, y]
    return pos[:, (0, 2, 1)] * [1., -1., 1.] + center


class WaterMeshSeamTests(unittest.TestCase):
    def test_padding_covers_internal_seams_without_changing_shoreline_or_islands(self):
        cell, pad = SURFACE_GRID_M, WATER_GRID_OVERLAP_M
        water = Polygon([(-70, -300), (1740, 20), (1440, 1300), (20, 980)],
                        holes=[[(480, 470), (680, 470), (680, 630), (480, 630)]])
        parts = list(water_grid_parts(water))
        self.assertGreater(len(parts), 4)
        self.assertLess(unary_union(parts).symmetric_difference(water).area, 1e-7)
        self.assertTrue(all(p.difference(water).area < 1e-8 for p in parts))
        self.assertTrue(all(max(p.bounds[2] - p.bounds[0], p.bounds[3] - p.bounds[1])
                            <= cell + 2 * pad for p in parts))
        for y in (200, 420, 650, 750):
            # A seam must have coverage on both sides, not only touch at the cut.
            band = box(cell - pad * .9, y, cell + pad * .9, y + 1.)
            self.assertEqual(sum(p.covers(band) for p in parts), 2)
        tiny = box(23, 32, 37, 75)
        self.assertIs(next(water_grid_parts(tiny)), tiny)
        self.assertEqual(list(water_grid_parts(Polygon())), [])

    def test_overlap_dominates_independent_tile_rounding_and_ellipsoid_chords(self):
        inv = Transformer.from_crs('+proj=aeqd +lat_0=29.56 +lon_0=106.55 +datum=WGS84 +units=m',
                                   4326, always_xy=True)
        cell = SURFACE_GRID_M
        water = box(0., 0., cell * 2, cell)
        strict = list(surface_grid_parts(water))
        joined = list(water_grid_parts(water))
        center = ecef(*inv.transform(cell, cell / 2), 0.)
        direction = ecef(*inv.transform(cell + 1., cell / 2), 0.) - center
        direction /= np.linalg.norm(direction)
        for parts, minimum_overlap in ((strict, 0.), (joined, WATER_GRID_OVERLAP_M)):
            edges = []
            for p in sorted(parts, key=lambda g: g.centroid.x):
                xy = np.asarray(list(_triangles(p))).reshape((-1, 2))
                lon, lat = inv.transform(*xy.T)
                xyz = ecef(lon, lat, .064)
                rtc = ecef(*inv.transform(p.centroid.x, p.centroid.y), 0.)
                decoded = rtc + (xyz - rtc).astype(np.float32).astype(np.float64)
                self.assertLess(np.max(np.linalg.norm(xyz - decoded, axis=1)), .001)
                east = (decoded - center) @ direction
                edges.append((min(east), max(east)))
                normals = water_surface_normals(lon, lat)
                np.testing.assert_allclose(np.linalg.norm(normals, axis=1), 1., atol=1e-7)
                self.assertTrue(np.all(np.einsum('ij,ij->i', normals, xyz) > 6e6))
            overlap = edges[0][1] - edges[1][0]
            if minimum_overlap:
                self.assertGreater(overlap, minimum_overlap)
            else:
                self.assertAlmostEqual(overlap, 0., delta=.002)

    def test_continuous_water_preserves_holes_and_has_no_internal_t_junctions(self):
        water = Polygon([(0, 0), (1200, 100), (1100, 700), (80, 800)],
                        holes=[[(480, 470), (680, 470), (680, 630), (480, 630)]])
        self.assertEqual(list(water_mesh_parts(water)), [water])
        vertices, faces, colors, ranges = [], [], [], []
        _append_water_surface(vertices, faces, water, .064, colors, 'water_deep', ranges)
        shapes = [Polygon([vertices[i][:2] for i in face]) for face in faces]
        self.assertAlmostEqual(sum(shape.area for shape in shapes), water.area, places=5)
        self.assertLess(unary_union(shapes).symmetric_difference(water).area, 1e-7)
        edges = Counter(tuple(sorted((vertices[a][:2], vertices[b][:2])))
                        for face in faces for a, b in zip(face, (*face[1:], face[0])))
        self.assertLessEqual(max(math.dist(a, b) for a, b in edges), WATER_MAX_EDGE_M)
        self.assertTrue(all(count in (1, 2) for count in edges.values()))
        self.assertAlmostEqual(sum(math.dist(a, b) for (a, b), count in edges.items() if count == 1),
                               water.length, places=7)
        self.assertEqual(ranges, [(0, len(vertices), 'water_deep')])

    def test_shp_export_keeps_fallback_join_in_both_encodings(self):
        w, s, e, n = 106.54, 29.56, 106.550, 29.561
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / 'river.shp'
            with shapefile.Writer(str(path), shapeType=5) as writer:
                writer.field('fclass', 'C')
                writer.poly([[(w, s), (w, n), (e, n), (e, s), (w, s)]])
                writer.record('riverbank')
            path.with_suffix('.prj').write_text(CRS.from_epsg(4326).to_wkt())
            to_geo = Transformer.from_crs(4978, 4979, always_xy=True)
            to_metric = Transformer.from_crs(
                4326, f'+proj=aeqd +lat_0={(s + n) / 2} +lon_0={(w + e) / 2} +datum=WGS84 +units=m',
                always_xy=True,
            )
            pad = WATER_GRID_OVERLAP_M
            for fmt in ('b3dm', 'glb'):
                with self.subTest(fmt=fmt):
                    out = root / fmt
                    with patch('osm_scene_elements.WATER_CONTINUOUS_TRIANGLES', 1):
                        report = build_layer(path, 'water_area', out, out_format=fmt,
                                             tile_size=256, pack_cells=1)
                    self.assertEqual(report['features'], 1)
                    left, right = [], []
                    for tile in out.glob(f'*.{fmt}'):
                        lon, lat, height = to_geo.transform(*_tile_positions(tile).T)
                        np.testing.assert_allclose(height, .064, atol=.001)
                        x, y = to_metric.transform(lon, lat)
                        if min(x) < -pad and abs(max(x) - pad) < .01:
                            left.append((max(x), min(y), max(y)))
                        if max(x) > pad and abs(min(x) + pad) < .01:
                            right.append((min(x), min(y), max(y)))
                    # Match the two sides of x=0 by their common northing coverage,
                    # not by vertex counts or the average latitude of a tile.
                    for northing in (-25., 25.):
                        with self.subTest(northing=northing):
                            west_edge = [x for x, lo, hi in left if lo < northing < hi]
                            east_edge = [x for x, lo, hi in right if lo < northing < hi]
                            self.assertEqual(len(west_edge), 1)
                            self.assertEqual(len(east_edge), 1)
                            self.assertAlmostEqual(west_edge[0] - east_edge[0], 2 * pad, delta=.01)


if __name__ == '__main__':
    unittest.main()
