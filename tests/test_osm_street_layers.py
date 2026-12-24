import tempfile, unittest, json
from pathlib import Path
from contextlib import redirect_stdout
from io import StringIO
import osmium
from osm_city_scene import build

class StreetLayersTests(unittest.TestCase):
    def test_street_layers_and_crossing_precedence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pbf = root / 'street.osm.pbf'
            positions = [(0,0),(10,0),(20,0),(30,0),(40,0),(10,-8),(10,8),(5,8),(35,8),(25,5)]
            with osmium.SimpleWriter(str(pbf)) as writer:
                for i, (x,y) in enumerate(positions, 1):
                    tags = {2:{'highway':'crossing','crossing:markings':'zebra'},
                            3:{'highway':'crossing','crossing:markings':'no'},
                            4:{'highway':'crossing','crossing':'marked'},
                            10:{'highway':'traffic_signals'}}.get(i,{})
                    writer.add_node(osmium.osm.mutable.Node(id=i, location=(120+x/100000,31+y/100000),tags=tags))
                for i, nodes, tags in ((1,[1,2,3,4,5],{'highway':'residential'}),
                                       (2,[6,2,7],{'highway':'footway','footway':'crossing','crossing':'marked'}),
                                       (3,[8,9],{'natural':'tree_row'})):
                    writer.add_way(osmium.osm.mutable.Way(id=i,nodes=nodes,tags=tags))
            for fmt in ('glb','b3dm'):
                with self.subTest(fmt=fmt), redirect_stdout(StringIO()):
                    out = root / fmt
                    result = build(pbf, out, out_format=fmt)
                    self.assertEqual(result['elements']['category_counts']['crossing'],2)
                    manifest = json.loads((out/'scene_layers.json').read_text(encoding='utf-8'))
                    for kind in ('tree_row','crossing','traffic_signals'):
                        layer = next(layer for layer in manifest['layers'] if layer['id']==kind)
                        self.assertTrue((out/layer['uri']).exists())
                    metadata = json.loads((out/'elements'/'element_metadata.geojson').read_text(encoding='utf-8'))
                    self.assertEqual({f['properties']['source'] for f in metadata['features']
                                      if f['properties']['category']=='crossing'}, {'way/2','node/4'})
