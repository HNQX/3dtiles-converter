import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scene_readme import write_scene_readme


class SceneReadmeTests(unittest.TestCase):
    def _create(self, root, mode, uri, layers=(), categories=()):
        target = root / uri
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('{}', encoding='utf-8')
        (root / 'scene_layers.json').write_text(json.dumps({
            'layers': layers, 'categories': categories, 'lod': {'mode': mode, 'uri': uri},
        }), encoding='utf-8')

    def test_shp_guide_uses_final_name_and_real_lod_and_categories(self):
        with TemporaryDirectory() as work:
            stage = Path(work) / 'internal-staging'
            self._create(stage, 'water_only', 'lod/tileset.json', layers=[{
                'name': '道路 | <test>', 'uri': 'layers/02-road/tileset.json',
                'metadata': 'layers/02-road/tunnel_metadata.json',
            }], categories=[{
                'id': 'road', 'name': '道路', 'uri': 'tilesets/road/tileset.json',
                'subtypes': [{'id': 'expressway', 'name': '高速'}],
            }])
            for folder in ('layers', 'tilesets', 'lod/detail'):
                (stage / folder).mkdir(parents=True, exist_ok=True)
            path = write_scene_readme(stage, kind='shp', published_dir=Path(work) / 'my-release')
            self.assertEqual(path.name, 'readme.md')
            guide = path.read_text(encoding='utf-8')
            for value in ('my-release', '[`lod/tileset.json`](lod/tileset.json)', 'lod/detail/',
                          'layers/02-road/tunnel_metadata.json', 'tilesets/road/', 'expressway/',
                          '&#124; &lt;test&gt;', 'alias /srv/3dtiles/;', 'nginx -t',
                          '/3dtiles/my-city/lod/tileset.json', '远景 LOD1 只显示水面'):
                self.assertIn(value, guide)
            self.assertNotIn('internal-staging', guide)
            self.assertNotIn('__ENTRY__', guide)

    def test_osm_guide_matches_supported_output_modes(self):
        for mode, entry in [('detail_only', 'tileset.json'), ('water_only', 'tileset.water-lod.json')]:
            with self.subTest(mode=mode), TemporaryDirectory() as work:
                root = Path(work)
                self._create(root, mode, entry)
                (root / 'tile').mkdir()
                guide = write_scene_readme(root, kind='osm').read_text(encoding='utf-8')
                self.assertIn(f'[`{entry}`]({entry})', guide)
                self.assertIn('`tile/`', guide)
                self.assertEqual('`water-overview.*`' in guide, mode == 'water_only')
                self.assertNotIn('`layers/`', guide)

    def test_missing_water_entry_is_reported(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            self._create(root, 'water_only', 'tileset.water-lod.json')
            (root / 'tileset.water-lod.json').unlink()
            with self.assertRaisesRegex(ValueError, 'LOD'):
                write_scene_readme(root, kind='osm')
            self.assertFalse((root / 'readme.md').exists())
