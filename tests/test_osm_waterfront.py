import json
from pathlib import Path
import tempfile
import unittest

import osmium
from shapely.geometry import box, shape

import osm_city_scene
from osm_scene_elements import CITY_LAYERS, SURFACE_LOD_MULTIPLIER, build_elements


class WaterfrontTests(unittest.TestCase):
    def test_waterfront_and_plaza_export(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pbf = root / 'waterfront.osm.pbf'
            ways = []
            next_node_id = 1
            with osmium.SimpleWriter(str(pbf)) as writer:
                def way(coords, tags, closed=False):
                    nonlocal next_node_id
                    refs = []
                    for x, y in coords:
                        refs.append(next_node_id)
                        next_node_id += 1
                        writer.add_node(osmium.osm.mutable.Node(id=refs[-1], location=(120 + x / 10000, 31 + y / 10000)))
                    if closed:
                        refs.append(refs[0])
                    ways.append(osmium.osm.mutable.Way(id=len(ways) + 1, nodes=refs, tags=tags))

                way([(0, 1), (5, 1)], {'man_made': 'pier', 'width': '3'})
                way([(2, 2), (4, 2), (4, 3), (2, 3)], {'man_made': 'pier'}, True)
                way([(1, 4), (7, 4)], {'barrier': 'retaining_wall', 'height': '2'})
                way([(2, 5), (7, 5)], {'barrier': 'fence'})
                way([(2, 6), (4, 6), (4, 7), (2, 7)], {'barrier': 'hedge'}, True)
                way([(2, 8), (4, 8), (4, 9), (2, 9)], {'area:highway': 'pedestrian'}, True)
                way([(2, 10), (4, 10), (4, 11), (2, 11)], {'highway': 'pedestrian', 'area': 'yes'}, True)
                way([(2, 12), (6, 12)], {'highway': 'pedestrian'})
                for item in ways:
                    writer.add_way(item)

            clip = box(120.00005, 31, 120.0006, 31.0013)
            for fmt in ('glb', 'b3dm'):
                scene_output = root / fmt
                output = scene_output / 'elements'
                report = build_elements(pbf, output, clip_geometry=clip, out_format=fmt)
                self.assertEqual(report['category_counts'], {'pier': 2, 'barrier': 3, 'paved': 2, 'road': 1})
                for kind in ('pier', 'barrier', 'paved'):
                    self.assertTrue((output / report['category_tilesets'][kind]).is_file())
                    self.assertTrue(any(output.glob(f'{kind}_*.{fmt}')))
                aggregate = json.loads((output / 'tileset.json').read_text())
                categories = {tile['extras']['category']: tile for tile in aggregate['root']['children']}
                self.assertEqual(categories['paved']['geometricError'],
                                 SURFACE_LOD_MULTIPLIER * categories['road']['geometricError'])
                self.assertEqual(aggregate['geometricError'], categories['paved']['geometricError'])
                layers = osm_city_scene._element_layers(scene_output, aggregate['root'], report)
                self.assertIn('paved', {layer['id'] for layer in layers})
                category_file = json.loads((output / 'paved.tileset.json').read_text())
                self.assertEqual(category_file['root']['geometricError'], categories['paved']['geometricError'])
                self.assertTrue(all(child['geometricError'] == 0 for child in category_file['root']['children']))
                metadata = json.loads((output / report['metadata']).read_text(encoding='utf-8'))
                features = {f['properties']['source']: f for f in metadata['features']}
                self.assertEqual(len(features), 8)
                self.assertAlmostEqual(features['way/3']['properties']['height_m'], 2.15)
                self.assertEqual(features['way/3']['properties']['barrier'], 'retaining_wall')
                self.assertEqual(features['way/2']['properties']['man_made'], 'pier')
                self.assertEqual(len(shape(features['way/5']['geometry']).interiors), 1)
                for feature in features.values():
                    self.assertTrue(clip.buffer(1e-8).covers(shape(feature['geometry'])))

    def test_city_models_and_selector_manifest(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pbf = root / "city.osm.pbf"
            with osmium.SimpleWriter(str(pbf)) as writer:
                ways = []
                node_id = 1
                for index, (kind, (_, rule, _)) in enumerate(CITY_LAYERS.items()):
                    key, value = rule.split("=")
                    x = 120 + index * .001
                    if kind in {"bench", "waste_basket", "bicycle_parking"}:
                        writer.add_node(osmium.osm.mutable.Node(id=node_id, location=(x, 31), tags={key: value}))
                        node_id += 1
                    else:
                        refs = []
                        for dx, dy in ((0, 0), (.0006, 0), (.0006, .0006), (0, .0006)):
                            writer.add_node(osmium.osm.mutable.Node(id=node_id, location=(x + dx, 31 + dy)))
                            refs.append(node_id)
                            node_id += 1
                        ways.append(osmium.osm.mutable.Way(id=index + 1, nodes=refs + refs[:1], tags={key: value}))
                for way in ways:
                    writer.add_way(way)
            for fmt in ("glb", "b3dm"):
                output = root / fmt
                result = osm_city_scene.build(pbf, output, out_format=fmt)
                self.assertEqual(result["elements"]["category_counts"], dict.fromkeys(CITY_LAYERS, 1))
                manifest = json.loads((output / "scene_layers.json").read_text(encoding="utf-8"))
                self.assertEqual(manifest["schema_version"], 1)
                layers = {layer["id"]: layer for layer in manifest["layers"]}
                for kind, (_, rule, _) in CITY_LAYERS.items():
                    self.assertEqual(manifest["selectors"][kind]["osm_tags"], [rule])
                    self.assertTrue(layers[kind]["default_visible"])
                    self.assertTrue((output / layers[kind]["uri"]).exists())
                    self.assertTrue(any((output / "elements").glob(f"{kind}_*.{fmt}")))
                self.assertNotIn("pier", layers)
                self.assertEqual(manifest["selectors"]["pier"]["osm_tags"], ["man_made=pier"])
                data = json.loads((output / "elements" / "element_metadata.geojson").read_text(encoding="utf-8"))
                features = {f["properties"]["category"]: f["properties"] for f in data["features"]}
                self.assertTrue(all(f["model_estimated"] for f in features.values()))
                self.assertGreater(features["playground"]["height_m"], 2)
                self.assertGreater(features["bench"]["height_m"], .8)
