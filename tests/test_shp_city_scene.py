import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import shapefile
from pyproj import CRS

import shp_city_scene
from scene_run import CACHE_NAME, LOG_NAME


class ShpCitySceneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        # Tile URIs resolve to physical paths, even when TEMP is a junction.
        self.root = Path(self.temp.name).resolve()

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

    def test_lod_overview_is_clipped_water_polygons_only(self):
        road = self.shape('roads', shapefile.POLYLINE, [(106.57, 29.57), (106.77, 29.57)])
        other_road = self.shape('outside', shapefile.POLYLINE, [(107.4, 29.57), (107.5, 29.57)])
        water = self.shape('lake', shapefile.POLYGON, [(106.57, 29.572), (106.57, 29.577),
                           (106.78, 29.577), (106.78, 29.572), (106.57, 29.572)])
        river = self.root / 'river.shp'
        with shapefile.Writer(str(river), shapeType=shapefile.POLYLINE) as writer:
            writer.field('fclass', 'C')
            writer.line([[(106.57, 29.565), (106.59, 29.565)]])
            writer.record('river')
        river.with_suffix('.prj').write_text(CRS.from_epsg(4326).to_wkt(), encoding='utf-8')
        out = self.root / 'clip-lod'
        bbox = (106.56, 29.56, 106.60, 29.58)
        layers = [('road', road), ('road', other_road), ('water_area', water), ('water_line', river)]
        lod = shp_city_scene.build(layers, out, bbox=bbox, workers=1)['lod']
        self.assertEqual(lod['overview_sources'], {'water_area': 1})
        self.assertEqual(set(lod['detail_sources']), {'01-road', '03-water_area', '04-water_line'})
        self.assertGreater(lod['overview_tiles'], 0)
        from tests.test_osm_water_lod import assert_above_ellipsoid
        for model in (out / 'lod').glob('overview_*.b3dm'):
            assert_above_ellipsoid(self, model)
        from shp_scene_lod import _overview_inputs

        metric = CRS.from_proj4('+proj=aeqd +lat_0=29.57 +lon_0=106.58 +datum=WGS84 +units=m')
        pieces, counts = _overview_inputs(layers, metric, bbox)
        unclipped, _ = _overview_inputs(layers, metric, None)
        self.assertEqual(counts, {'water_area': 1})
        water_only, _ = _overview_inputs([('water_area', water)], metric, bbox)
        self.assertEqual(pieces, water_only)
        self.assertLess(max(piece.bounds[2] for group in pieces.values() for piece in group), 2000)
        self.assertGreater(max(piece.bounds[2] for group in unclipped.values() for piece in group), 18000)

    def test_small_building_and_road_outside_building_bounds(self):
        small = [(106.57, 29.56), (106.57, 29.561), (106.571, 29.561), (106.571, 29.56), (106.57, 29.56)]
        building = self.shape('建筑', shapefile.POLYGON, small)
        road = self.shape('道路', shapefile.POLYLINE, [(107.12, 29.65), (107.121, 29.6502)])
        output = self.root / 'scene'
        cesium = self.root / 'local Cesium'
        cesium.mkdir()
        (cesium / 'Cesium.js').touch()
        report = shp_city_scene.build([('building', building), ('road', road)], output,
                                      workers=1, cesium_dir=cesium)
        self.assertEqual(report['building_features'], 1)
        self.assertEqual(report['element_features'], 1)
        self.assertIsNone(report['clip_bbox'])
        scene = json.loads((output / 'tileset.json').read_text(encoding='utf-8'))
        children = scene['root']['children']
        self.assertEqual(len(children), 2)
        self.assertLess(children[0]['boundingVolume']['region'][2], children[1]['boundingVolume']['region'][0])
        for child in children:
            self.assertTrue((output / child['content']['uri']).is_file())
        html = (output / 'index.html').read_text(encoding='utf-8')
        self.assertIn('`lod/detail/`', (output / 'readme.md').read_text(encoding='utf-8'))
        self.assertIn('SHP 城市场景预览', html)
        self.assertIn('../local%20Cesium/Cesium.js', html)
        self.assertNotIn('../../local%20Cesium/Cesium.js', html)
        lod_html = (output / 'lod' / 'index.html').read_text(encoding='utf-8')
        self.assertIn('../../local%20Cesium/Cesium.js', lod_html)
        self.assertNotIn('朝天门', lod_html)
        events = [json.loads(line) for line in (output / LOG_NAME).read_text(encoding='utf-8').splitlines()]
        durations = {(event['role'], event['stage']): event['duration_seconds']
                     for event in events if event['event'] == 'phase_timing'}
        for layer in report['layers']:
            for stage in ('parse', 'mesh'):
                self.assertEqual(durations[layer['role'], stage], layer[stage + '_seconds'])

    def test_category_urls_only_reference_matching_independent_layers(self):
        from check_tileset import walk

        surface = self.shape('lake', shapefile.POLYGON,
                             [(106.57, 29.56), (106.57, 29.561), (106.571, 29.561),
                              (106.571, 29.56), (106.57, 29.56)])
        segments = [self.shape(name, shapefile.POLYLINE, [(x, 29.57), (x + .001, 29.571)])
                    for name, x in [('main-road', 106.57), ('extra-road', 106.59), ('river', 106.61)]]
        for fmt in ('b3dm', 'glb'):
            with self.subTest(format=fmt):
                out = self.root / fmt
                shp_city_scene.build([('road', segments[0]), ('water_area', surface),
                                      ('road', segments[1]), ('water_line', segments[2])],
                                     out, workers=1, out_format=fmt)
                manifest = json.loads((out / 'scene_layers.json').read_text(encoding='utf-8'))
                categories = {item['id']: item for item in manifest['categories']}
                self.assertEqual(set(categories), {'road', 'water', 'water_area', 'water_line'})
                self.assertEqual(categories['road']['layer_ids'], ['01-road', '03-road'])
                self.assertEqual(categories['water']['layer_ids'], ['02-water_area', '04-water_line'])
                main = json.loads((out / 'tileset.json').read_text(encoding='utf-8'))
                self.assertEqual(len(main['root']['children']), 4)
                sources = {layer['id']: (out / layer['uri']).resolve() for layer in manifest['layers']}
                for entry in categories.values():
                    path = out / entry['uri']
                    data = json.loads(path.read_text(encoding='utf-8'))
                    self.assertEqual(data['asset'], main['asset'])
                    referenced = [(path.parent / node['content']['uri']).resolve()
                                  for node in data['root']['children']]
                    self.assertEqual(referenced, [sources[layer_id] for layer_id in entry['layer_ids']])
                    self.assertEqual([file for file in path.parent.iterdir() if file.is_file()], [path])
                    problems = []
                    stats = dict(nodes=0, contents=0, missing=0, tilesets=0, versions=set(), ext=set())
                    walk(str(path), problems, stats)
                    self.assertEqual(problems, [])
                    self.assertGreater(stats['contents'], 0)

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
        lod = result['lod']
        self.assertEqual(lod['overview_tiles'], 0)
        self.assertEqual(lod['overview_sources'], {})
        self.assertEqual(lod['detail_sources'], {'01-building': 1})
        entry = self.root / 'clipped' / lod['uri']
        nodes = json.loads(entry.read_bytes())['root']['children']
        self.assertTrue(nodes)
        self.assertTrue(all('content' not in node and node['children'] for node in nodes))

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

    def test_subtypes_only_include_rendered_data_and_share_tiles(self):
        def make(name, shape_type, rows, attr):
            path = self.root / (name + '.shp')
            with shapefile.Writer(str(path), shapeType=shape_type) as writer:
                writer.field(attr, 'C')
                for i, code in enumerate(rows):
                    x = 106.57 + .0001 * i
                    if shape_type == shapefile.POINT:
                        writer.point(x, 29.56)
                    else:
                        writer.line([[(x, 29.56), (x, 29.561)]])
                    writer.record(code)
            path.with_suffix('.prj').write_text(CRS.from_epsg(4326).to_wkt(), encoding='utf-8')
            return path

        def manifest(directory):
            return json.loads((directory / 'scene_layers.json').read_text(encoding='utf-8'))

        def tiles(index):
            def walk(node):
                uri = node.get('content', {}).get('uri')
                if uri:
                    path = (index.parent / uri).resolve()
                    if path.suffix == '.json':
                        yield from tiles(path)
                    else:
                        self.assertTrue(path.is_file())
                        yield path
                for child in node.get('children', []):
                    yield from walk(child)
            return list(walk(json.loads(index.read_text(encoding='utf-8'))['root']))

        buses = make('encoded', shapefile.POINT, ['150700'], 'typecode')
        mixed = make('mixed', shapefile.POINT,
                     ['bus_stop', 'subway_entrance', 'ferry_terminal', 'mystery'], 'fclass')
        roads = make('roads', shapefile.POLYLINE, ['primary', 'footway', 'cycleway'], 'fclass')
        out = self.root / 'only_bus'
        shp_city_scene.build([('poi', buses)], out, workers=1)
        poi = manifest(out)['categories'][0]
        self.assertEqual([v['id'] for v in poi['subtypes']], ['bus_stop'])
        self.assertEqual({p.name for p in (out / 'tilesets' / 'poi').iterdir() if p.is_dir()}, {'bus_stop'})

        out = self.root / 'bus_and_metro'
        shp_city_scene.build([('poi', buses), ('poi', mixed)], out, workers=1,
                             bbox=(106.5699, 29.559, 106.57015, 29.561))
        poi = manifest(out)['categories'][0]
        self.assertEqual([v['id'] for v in poi['subtypes']], ['bus_stop', 'subway_entrance'])
        self.assertEqual({p.name for p in (out / 'tilesets' / 'poi').iterdir() if p.is_dir()},
                         {'bus_stop', 'subway_entrance'})

        for fmt in ('b3dm', 'glb'):
            with self.subTest(format=fmt):
                out = self.root / fmt
                shp_city_scene.build([('poi', buses), ('poi', mixed), ('road', roads)], out,
                                     workers=1, out_format=fmt)
                data = manifest(out)
                self.assertEqual(len(data['layers']), 3)
                entries = {entry['id']: entry for entry in data['categories']}
                self.assertEqual({s['id']: s['count'] for s in entries['poi']['subtypes']},
                                 {'bus_stop': 2, 'subway_entrance': 1, 'ferry_terminal': 1, 'other': 1})
                self.assertEqual({s['id'] for s in entries['road']['subtypes']},
                                 {'arterial', 'pedestrian', 'cycleway'})
                self.assertEqual(entries['poi']['subtypes'][0]['layer_ids'], ['01-poi', '02-poi'])
                all_tiles = tiles(out / 'tileset.json')
                self.assertCountEqual(all_tiles, list((out / 'layers').rglob('*.' + fmt)))
                lod = data['lod']
                self.assertEqual(lod['overview_tiles'], 0)
                self.assertEqual(lod['overview_sources'], {})
                self.assertEqual(sum(lod['detail_sources'].values()), len(all_tiles))
                lod_root = out / lod['uri']
                main = json.loads((out / 'tileset.json').read_bytes())
                self.assertEqual(json.loads(lod_root.read_bytes())['asset'], main['asset'])
                lod_tiles = tiles(lod_root)
                self.assertCountEqual([p for p in lod_tiles if p.is_relative_to(out / 'layers')], all_tiles)
                coarse = [p for p in lod_tiles if not p.is_relative_to(out / 'layers')]
                self.assertEqual(coarse, [])
                for entry in entries.values():
                    parent = tiles(out / entry['uri'])
                    detail = [p for subtype in entry['subtypes'] for p in tiles(out / subtype['uri'])]
                    self.assertCountEqual(parent, detail)
                    self.assertEqual(len(detail), len(set(detail)))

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
        self.assertEqual([path.name for path in clean.iterdir()], [LOG_NAME])
        self.assertEqual(list((self.root / CACHE_NAME).glob("*.run-*")), [])

    def test_bbox_and_duplicate_validation(self):
        self.assertEqual(shp_city_scene.parse_bbox('106, 29, 107, 30'), (106, 29, 107, 30))
        with self.assertRaises(ValueError):
            shp_city_scene.parse_bbox('106, 29, nan, 30')
        road = self.shape('道路', shapefile.POLYLINE, [(106.56, 29.55), (106.58, 29.55)])
        with self.assertRaisesRegex(ValueError, '重复'):
            shp_city_scene.build([('road', road), ('rail', road)], self.root / 'scene')


if __name__ == '__main__':
    unittest.main()
