import json
import struct
import tempfile
import unittest
from pathlib import Path

import numpy as np
import shapefile
from pyproj import CRS
from shapely.geometry import LineString

from osm_scene_elements import water_texture_kind, water_texture_spec
from shp_scene_elements import build_layer


CASES = [
    ({'natural': 'water', 'water': 'pond'}, '', 'ripple'),
    ({'waterway': 'stream'}, '', 'stream'),
    ({'waterway': 'canal'}, '', 'neutral'),
    ({'natural': 'water'}, '', 'neutral'),
    ({'landuse': 'reservoir'}, '', 'deep'),
    ({}, 'riverbank', 'deep'),
    ({}, 'lake', 'clear'),
    ({}, 'deep_water', 'deep'),
    ({'water_style': 'clear', 'water': 'lake'}, '', 'clear'),
    ({}, '浅水区', 'clear'),
]


class WaterPresetTests(unittest.TestCase):
    def test_water_classification(self):
        for tags, style, kind in CASES:
            with self.subTest(tags=tags, style=style):
                self.assertEqual(water_texture_kind(tags, style), 'water_' + kind)

    def test_shp_export_in_both_formats(self):
        for fmt in ('b3dm', 'glb'):
            with self.subTest(fmt=fmt), tempfile.TemporaryDirectory() as tmp:
                _check_export(Path(tmp), fmt)

    def test_flow_direction_preserves_line_order(self):
        line = LineString([(3, 4), (0, 0)])
        assert water_texture_spec('water_stream', line) == ('water_stream', -.6, -.8)
        assert water_texture_spec('water_ripple', line) == 'water_ripple'


def _check_export(tmp_path, fmt):
    p = tmp_path / 'water.shp'
    with shapefile.Writer(str(p), shapeType=5) as writer:
        writer.field('fclass', 'C')
        writer.field('water_styl', 'C')
        entries = [('riverbank', 'clear'), ('pond', ''), ('stream', ''), ('riverbank', ''),
                   ('water', ''), ('wetland', '')]
        for i, (tag, style) in enumerate(entries):
            x, y, d = 106.55 + i * .00011, 29.56, .00008
            writer.poly([[(x, y), (x, y + d), (x + d, y + d), (x + d, y), (x, y)]])
            writer.record(tag, style)
    p.with_suffix('.prj').write_text(CRS.from_epsg(4326).to_wkt())
    build_layer(p, 'water_area', tmp_path / 'out', out_format=fmt)
    seen = set()
    wetland = False
    for tile in (tmp_path / 'out').glob(f'*.{fmt}'):
        b = tile.read_bytes()
        offset = 28 + sum(struct.unpack_from('<4I', b, 12)) if fmt == 'b3dm' else 0
        length = struct.unpack_from('<I', b, offset + 12)[0]
        gltf = json.loads(b[offset + 20:offset + 20 + length])
        binary = offset + 28 + length

        def accessor(index, dtype, components):
            acc = gltf['accessors'][index]
            view = gltf['bufferViews'][acc['bufferView']]
            return np.frombuffer(b, dtype=dtype, count=acc['count'] * components,
                                 offset=binary + view['byteOffset'] + acc.get('byteOffset', 0))

        for primitive in gltf['meshes'][0]['primitives']:
            attrs = primitive['attributes']
            material = gltf['materials'][primitive['material']]
            if '_WATER' not in attrs:
                wetland = True
                assert not material.get('name', '').startswith('water_')
                continue
            assert material.get('alphaMode', 'OPAQUE') == 'OPAQUE'
            assert material['extras']['surface_material'] == 'cesium_water_normal_v1'
            assert 'baseColorTexture' not in material['pbrMetallicRoughness']
            assert 'TEXCOORD_0' in attrs
            data = accessor(attrs['_WATER'], '<f4', 3).reshape(-1, 3)
            indices = accessor(primitive['indices'], '<u4', 1)
            assert len(set(data[indices, 0])) == 1
            seen.add(int(data[indices[0], 0]))
    assert wetland
    assert seen == {1, 2, 3, 4, 5}
