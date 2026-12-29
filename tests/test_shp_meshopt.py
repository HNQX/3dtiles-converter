import json
from pathlib import Path
import struct
import tempfile
import unittest

import numpy as np

from shp_meshopt import EXT, decode_view
from shp_tiles import write_b3dm, write_glb


def read_tile(path):
    data = path.read_bytes()
    offset = 28 + sum(struct.unpack_from('<4I', data, 12)) if data.startswith(b'b3dm') else 0
    if offset:
        assert len(data) == struct.unpack_from('<I', data, 8)[0]
    length, = struct.unpack_from('<I', data, offset+12)
    body = offset+20+length
    n, = struct.unpack_from('<I', data, body)
    return data[12:offset] if offset else b'', json.loads(data[offset+20:body]), data[body+8:body+8+n]


def view(doc, blob, index):
    v = doc['bufferViews'][index]
    if EXT in v.get('extensions', {}):
        return decode_view(blob, v['extensions'][EXT])
    offset = v.get('byteOffset', 0)
    return blob[offset:offset+v['byteLength']]


def accessor(doc, blob, i):
    a = doc['accessors'][i]
    dtype = {5126: '<f4', 5125: '<u4', 5123: '<u2'}[a['componentType']]
    width = {'SCALAR': 1, 'VEC2': 2, 'VEC3': 3}[a['type']]
    return np.frombuffer(view(doc, blob, a['bufferView']), dtype=dtype,
                         offset=a.get('byteOffset', 0), count=a['count']*width).reshape(-1, width)


class ShpMeshoptTests(unittest.TestCase):
    def test_lossless_geometry_materials_feature_ids_and_metadata(self):
        from shp_tiles import _building_textures

        tiles = 250
        base = np.tile([[0, 0, 0], [3, 0, 0], [0, 0, 8], [0, 4, 8], [0, 0, 8], [3, 0, 8]], (tiles, 1)).astype('f4')
        base[:, 0] += np.tile(np.repeat(np.arange(5), 6), tiles//5) * 6
        normals = np.tile([[0, -1, 0]]*3 + [[0, 0, 1]]*3, (tiles, 1)).astype('f4')
        ids = (np.arange(len(base)) // 150).astype('f4')
        faces = np.arange(len(base), dtype=np.uint32).reshape(-1, 3)
        uvs = np.tile([[0, 0], [1, 0], [0, 1]], (tiles*2, 1)).astype('f4')
        colors = np.tile([0.25, 0.5, 1.0], (len(base), 1)).astype('f4')
        heights = list(range(8, 18))
        textures = _building_textures('futuristic')
        extras = dict(texcoords=uvs, colors=colors, wall_index_count=int(faces.size//2), textures=textures,
                      outline_indices=np.array([2, 1, 5, 0]), futuristic_style=True,
                      detail_indices=faces[-2:].reshape(-1))
        with tempfile.TemporaryDirectory() as directory:
            for ext, writer in [('b3dm', write_b3dm), ('glb', write_glb)]:
                with self.subTest(format=ext):
                    old_path = Path(directory) / f'plain.{ext}'
                    new_path = Path(directory) / f'compressed.{ext}'
                    for mode, path in [('none', old_path), ('meshopt', new_path)]:
                        size = writer(path, base, normals, ids, faces, [1, 2, 3], heights,
                                      compression=mode, **extras)
                        self.assertEqual(size, path.stat().st_size)
                    self.assertLess(new_path.stat().st_size, old_path.stat().st_size * 0.5)
                    old_meta, old, old_bytes = read_tile(old_path)
                    meta, new, new_bytes = read_tile(new_path)
                    self.assertEqual(meta, old_meta)
                    self.assertIn(EXT, new['extensionsRequired'])
                    self.assertEqual(old.get('extensions'), new.get('extensions'))
                    self.assertEqual(old['materials'], new['materials'])
                    self.assertEqual(old['nodes'], new['nodes'])
                    self.assertEqual(len(old['images']), len(new['images']))
                    if ext == 'glb':
                        self.assertEqual(view(old, old_bytes, 4), view(new, new_bytes, 4))
                    for a, b in zip(old['images'], new['images']):
                        self.assertEqual(view(old, old_bytes, a['bufferView']), view(new, new_bytes, b['bufferView']))
                    p0, p1 = (d['meshes'][0]['primitives'] for d in (old, new))
                    self.assertEqual(len(p0), len(p1))
                    for a, b in zip(p0, p1):
                        self.assertEqual({k:v for k,v in a.items() if k not in {'attributes','indices'}},
                                         {k:v for k,v in b.items() if k not in {'attributes','indices'}})
                        self.assertEqual(a['attributes'].keys(), b['attributes'].keys())
                        idx0 = accessor(old, old_bytes, a['indices']).ravel()
                        idx1 = accessor(new, new_bytes, b['indices']).ravel()
                        for semantic, attr in a['attributes'].items():
                            x = accessor(old, old_bytes, attr)[idx0]
                            y = accessor(new, new_bytes, b['attributes'][semantic])[idx1]
                            self.assertEqual(x.tobytes(), y.tobytes(), semantic)

    def test_small_models_stay_uncompressed(self):
        p = np.eye(3)
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / 'tiny.glb'
            write_glb(out, p, p, np.zeros(3), np.array([[0, 1, 2]]), [0, 0, 0], [5], compression='meshopt')
            self.assertNotIn(EXT, read_tile(out)[1].get('extensionsRequired', []))
