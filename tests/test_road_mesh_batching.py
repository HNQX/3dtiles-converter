from math import hypot
import unittest

import numpy as np
import shapefile
from pyproj import Transformer
from shapely import constrained_delaunay_triangles
from shapely.geometry import LineString, MultiPolygon, Polygon, box
from shapely.ops import substring

import osm_scene_elements as mesh


class RoadMeshBatchingTests(unittest.TestCase):
    def test_lane_dashes_match_scalar_geometry_in_order(self):
        lines = (
            LineString([(0, 0), (3, 0), (3, 0), (6, 0), (15, 0), (17, 0)]),
            LineString([(0, 0), (4, 3), (7, 4), (12, 2), (29, 4), (35, 3)]),
            LineString([(1, 1), (2, 1)]),
        )
        for line in lines:
            with self.subTest(line=line):
                footprint = line.buffer(.2).intersection(box(1, -1, 30, 5))
                legacy = [substring(line, offset, min(line.length, offset + 3.0))
                          .buffer(.075, cap_style='flat').intersection(footprint).wkb
                          for offset in np.arange(3.0, line.length, 12.0)]
                self.assertEqual([dash.wkb for dash in mesh._lane_dashes(line, footprint)], legacy)

    def test_batched_triangles_preserve_concave_polygon_holes_and_face_order(self):
        concave = Polygon([(4, 0), (10, 0), (10, 6), (7, 6), (7, 4), (4, 4)],
                          [[(5, 1), (5, 2), (6, 2), (6, 1)]])
        parts = [box(-2, 0, 1, 2), concave]
        legacy = []
        for part in parts:
            for triangle in constrained_delaunay_triangles(part).geoms:
                a, b, c = list(triangle.exterior.coords)[:3]
                signed = (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])
                legacy.append([a, b, c] if signed > 0 else [a, c, b])
        vertices, faces = [], []
        mesh._append_polygon(vertices, faces, MultiPolygon(parts), .157)
        self.assertEqual(vertices, [(x, y, .157) for triangle in legacy for x, y in triangle])
        self.assertEqual(faces, [(i, i + 1, i + 2) for i in range(0, len(vertices), 3)])

    def test_cached_profile_cuts_match_scalar_curved_centerline(self):
        line = LineString([(0, 0), (8, 1), (12, 6), (38, 10)])
        profile = {'samples': ((0.0, .145), (16.0, 6.0), (line.length, 6.0)), 'linear': True}
        cuts, boxes = mesh._profile_cuts(line, profile, 2.0)
        expected = []
        for distance in np.arange(2.0, 18.0, 2.0):
            p = line.interpolate(distance)
            before, after = line.interpolate(distance - .1), line.interpolate(distance + .1)
            dx, dy = after.x - before.x, after.y - before.y
            nx, ny = -dy / hypot(dx, dy), dx / hypot(dx, dy)
            expected.append(LineString([(p.x - nx * 100000, p.y - ny * 100000),
                                        (p.x + nx * 100000, p.y + ny * 100000)]))
        self.assertEqual([cut.wkb for cut in cuts], [cut.wkb for cut in expected])
        np.testing.assert_array_equal(boxes, [cut.bounds for cut in expected])
        for width in (.075, 3.5):
            footprint = line.buffer(width)
            uncached = mesh._profile_segments(footprint, line, profile)
            reused = mesh._profile_segments(footprint, line, profile, cuts_and_bounds=(cuts, boxes))
            self.assertEqual([part.wkb for part in uncached], [part.wkb for part in reused])

    def test_shp_road_clip_keeps_a_deck_reaching_in_from_outside(self):
        from collections import Counter
        from pathlib import Path

        from shp_scene_elements import _collect_record

        stats = Counter(source_classes=Counter())
        clip = box(0, 0, 50, 50)
        source = Path('roads.shp')
        project = Transformer.from_crs(4326, 4326, always_xy=True)
        for y, expected in [(-3.49, True), (-3.51, False)]:
            with self.subTest(y=y):
                shape = shapefile.Shape(shapeType=shapefile.POLYLINE, points=[(4, y), (9, y)], parts=[0])
                parts = list(_collect_record('road', 0, {'fclass': 'primary', 'width': '7'}, shape,
                                             source, 'auto', project, clip, None, None, stats))
                self.assertEqual(bool(parts), expected)
                if expected:
                    self.assertGreater(parts[0].geom.area, 0)
                    self.assertTrue(clip.covers(parts[0].geom))
