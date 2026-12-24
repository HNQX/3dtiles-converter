import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import shapefile
from pyproj import CRS

import shp_city_scene


class ShpCitySceneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def shape(self, stem, kind, points, crs=4326):
        path = self.root / (stem + '.shp')
        with shapefile.Writer(str(path), shapeType=kind) as writer:
            writer.field('Height' if kind == shapefile.POLYGON else 'fclass', 'N' if kind == shapefile.POLYGON else 'C')
            if kind == shapefile.POLYGON:
                writer.poly([points])
                writer.record(18)
            else:
                writer.line([points])
                writer.record('primary')
        path.with_suffix('.prj').write_text(CRS.from_epsg(crs).to_wkt(), encoding='utf-8')
        return path

    def test_small_building_and_road_outside_building_bounds(self):
        small = [(106.57, 29.56), (106.57, 29.561), (106.571, 29.561), (106.571, 29.56), (106.57, 29.56)]
        building = self.shape('建筑', shapefile.POLYGON, small)
        road = self.shape('道路', shapefile.POLYLINE, [(107.12, 29.65), (107.121, 29.6502)])
        output = self.root / 'scene'
        report = shp_city_scene.build([('building', building), ('road', road)], output, workers=1)
        self.assertEqual(report['building_features'], 1)
        self.assertEqual(report['element_features'], 1)
        self.assertIsNone(report['clip_bbox'])
        scene = json.loads((output / 'tileset.json').read_text(encoding='utf-8'))
        children = scene['root']['children']
        self.assertEqual(len(children), 2)
        self.assertLess(children[0]['boundingVolume']['region'][2], children[1]['boundingVolume']['region'][0])
        for child in children:
            self.assertTrue((output / child['content']['uri']).is_file())
        self.assertIn('SHP 城市场景预览', (output / 'index.html').read_text(encoding='utf-8'))

    def test_wgs84_building_prefilter_keeps_boundary_crossing_polygon(self):
        path = self.root / 'buildings.shp'
        with shapefile.Writer(str(path), shapeType=shapefile.POLYGON) as writer:
            writer.field('Height', 'N')
            for x in (106.569, 106.600):
                writer.poly([[(x, 29.56), (x, 29.561), (x+.002, 29.561),
                              (x+.002, 29.56), (x, 29.56)]])
                writer.record(18)
        path.with_suffix('.prj').write_text(CRS.from_epsg(4326).to_wkt(), encoding='utf-8')
        result = shp_city_scene.build([('building', path)], self.root / 'clipped',
                                      bbox=(106.57, 29.55, 106.58, 29.57), workers=1)
        layer = result['layers'][0]
        self.assertEqual((layer['input_features'], layer['bbox_candidates'], layer['bbox_rejected']), (2, 1, 1))
        self.assertEqual(layer['features'], 1)

    def test_named_poi_categories_are_exported_in_one_layer(self):
        path = self.root / 'public.shp'
        with shapefile.Writer(str(path), shapeType=shapefile.POINT) as writer:
            writer.field('fclass', 'C')
            for offset, style in enumerate(('hospital', 'museum', 'park', 'airport', 'ferry_terminal', 'unknown_kind')):
                writer.point(106.57 + .0001 * offset, 29.56)
                writer.record(style)
        path.with_suffix('.prj').write_text(CRS.from_epsg(4326).to_wkt(), encoding='utf-8')
        result = shp_city_scene.build([('poi', path)], self.root / 'pois', workers=1)
        self.assertEqual(result['layers'][0]['category_counts'],
                         {'hospital': 1, 'museum': 1, 'park': 1, 'airport': 1, 'ferry_terminal': 1, 'marker': 1})

    def test_enabled_water_masks_green_without_a_water_line_layer(self):
        green_ring = [(106.57, 29.56), (106.57, 29.562), (106.572, 29.562),
                      (106.572, 29.56), (106.57, 29.56)]
        water_ring = [(106.569, 29.559), (106.569, 29.563), (106.571, 29.563),
                      (106.571, 29.559), (106.569, 29.559)]
        green = self.shape('parks', shapefile.POLYGON, green_ring)
        water = self.shape('water', shapefile.POLYGON, water_ring)
        output = self.root / 'masked'
        report = shp_city_scene.build([('green', green), ('water_area', water)], output,
                                      grass_style='realistic', workers=1)
        self.assertEqual(report['grass_style'], 'realistic')
        previews = json.loads((output / 'scene_layers.json').read_text(encoding='utf-8'))['layers']
        self.assertEqual(previews[1]['surface_material'], 'cesium_water_normal_v1')
        self.assertIn('Assets/Textures/waterNormalsSmall.jpg', (output / 'index.html').read_text(encoding='utf-8'))
        layers = {layer['role']: layer for layer in report['layers']}
        self.assertEqual(layers['green']['grass_style'], 'realistic')
        self.assertEqual(layers['green']['green_water_masked'], 1)
        self.assertGreater(layers['green']['green_water_removed_m2'], 10000)
        self.assertEqual(layers['water_area']['features'], 1)

    def test_missing_data_and_output_are_not_destroyed(self):
        road = self.shape('道路', shapefile.POLYLINE, [(106.56, 29.55), (106.58, 29.55)])
        output = self.root / 'scene'
        output.mkdir()
        (output / 'keep.txt').write_text('keep', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '空的输出目录'):
            shp_city_scene.build([('road', road)], output)
        self.assertEqual((output / 'keep.txt').read_text(encoding='utf-8'), 'keep')
        self.assertEqual(list(self.root.glob('.scene.staging-*')), [])
        clean = self.root / 'clean'
        with patch('shp_city_scene._generate', side_effect=ValueError('bad layer')):
            with self.assertRaisesRegex(ValueError, 'bad layer'):
                shp_city_scene.build([('road', road)], clean)
        self.assertFalse(clean.exists())
        self.assertEqual(list(self.root.glob('.clean.staging-*')), [])

    def test_bbox_and_duplicate_validation(self):
        self.assertEqual(shp_city_scene.parse_bbox('106, 29, 107, 30'), (106, 29, 107, 30))
        with self.assertRaises(ValueError):
            shp_city_scene.parse_bbox('106, 29, nan, 30')
        road = self.shape('道路', shapefile.POLYLINE, [(106.56, 29.55), (106.58, 29.55)])
        with self.assertRaisesRegex(ValueError, '重复'):
            shp_city_scene.build([('road', road), ('rail', road)], self.root / 'scene')


if __name__ == '__main__':
    unittest.main()
