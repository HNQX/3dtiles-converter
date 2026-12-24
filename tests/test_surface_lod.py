from collections import Counter
import unittest

from shapely.geometry import Polygon, box
from shapely.ops import unary_union

from osm_scene_elements import (
    SURFACE_GRID_M, SURFACE_LOD_MULTIPLIER, _mask_osm_green_water, surface_grid_parts,
)
from shp_scene_elements import _hierarchy


class SurfaceLodTests(unittest.TestCase):
    def test_large_surface_uses_fixed_cells_without_filling_holes(self):
        polygon = Polygon([(-40, -300), (1740, 20), (1440, 1300), (20, 980)],
                          holes=[[(480, 470), (680, 470), (680, 630), (480, 630)]])
        fragments = list(surface_grid_parts(polygon))
        self.assertGreater(len(fragments), 4)
        self.assertLess(unary_union(fragments).symmetric_difference(polygon).area, 1e-7)
        self.assertAlmostEqual(sum(fragment.area for fragment in fragments), polygon.area)
        cell = SURFACE_GRID_M
        for fragment in fragments:
            w, s, e, n = fragment.bounds
            self.assertLessEqual(e - w, cell)
            self.assertLessEqual(n - s, cell)
        for i, a in enumerate(fragments):
            for b in fragments[i + 1:]:
                overlap = a.boundary.intersection(b.boundary)
                for line in getattr(overlap, 'geoms', (overlap,)):
                    if line.geom_type == 'LineString' and not line.is_empty:
                        self.assertTrue(set(line.coords) <= set(a.exterior.coords) | {
                            point for ring in a.interiors for point in ring.coords})
                        self.assertTrue(set(line.coords) <= set(b.exterior.coords) | {
                            point for ring in b.interiors for point in ring.coords})
        small = box(-1, -1, 4, 4)
        self.assertIs(next(surface_grid_parts(small)), small)

    def test_osm_masks_green_area_but_preserves_water_holes(self):
        water = Polygon(box(0, 0, 10, 10).exterior.coords, [box(3, 3, 7, 7).exterior.coords])
        park = box(-1, -1, 11, 11)
        source = [('water', water, 'river'), ('green', park, 'park'),
                  ('green', box(1, 1, 2, 2), 'submerged'), ('road', park, 'road')]
        stats = Counter(green=2)
        result = {name: geom for _, geom, name in _mask_osm_green_water(source, stats)}
        self.assertNotIn('submerged', result)
        self.assertEqual(stats['green'], 1)
        self.assertEqual(result['park'].intersection(water).area, 0.)
        self.assertTrue(result['park'].covers(box(4, 4, 6, 6)))
        self.assertIs(result['road'], park)

    def test_shp_surface_bias_persists_at_deepest_gate(self):
        leaf = {'boundingVolume': {'region': [0, 0, 1, 1, 0, 1]}, 'geometricError': 0}
        entries = [((i, 0), leaf) for i in range(48)]
        default = _hierarchy(entries.copy(), 256)
        areas = _hierarchy(entries.copy(), 256, lod_factor=SURFACE_LOD_MULTIPLIER)
        self.assertGreater(SURFACE_LOD_MULTIPLIER, 1)
        self.assertLess(SURFACE_LOD_MULTIPLIER, 4)
        self.assertEqual(areas['geometricError'], SURFACE_LOD_MULTIPLIER * default['geometricError'])
        self.assertEqual(areas['children'][0]['geometricError'],
                         SURFACE_LOD_MULTIPLIER * default['children'][0]['geometricError'])
        self.assertEqual(areas['children'][0]['children'][0]['geometricError'], 0)
