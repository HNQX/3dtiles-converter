import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pyproj import Transformer

from shp_scene_lod import _node, _region_box, _tileset, _union_bounds, _write_index, build_scene_lod


def _write_test_scene(root, out_format, version, region):
    volume = {"region": region}
    children = []
    for role in ("01-building", "02-road"):
        folder = root / "layers" / role
        folder.mkdir(parents=True)
        uri = f"original.{out_format}"
        (folder / uri).write_bytes(b"must remain untouched")
        leaf = _node(volume, 0, uri=uri)
        (folder / "tileset.json").write_text(json.dumps(_tileset(_node(volume, 100, [leaf]), version)))
        children.append(_node(volume, 100, uri=f"layers/{role}/tileset.json"))
    (root / "tileset.json").write_text(json.dumps(_tileset(_node(volume, 100, children), version)))


class SceneLodTests(unittest.TestCase):
    def test_region_bounds_use_radians(self):
        from math import radians
        geo = Transformer.from_crs(4979, 4978, always_xy=True)
        expected = geo.transform(106.57, 29.56, 20)
        box = _region_box([radians(106.56), radians(29.55), radians(106.58), radians(29.57), 0, 30], geo)["box"]
        for index, half_axis in enumerate((3, 7, 11)):
            self.assertLess(abs(box[index] - expected[index]), box[half_axis])

    def test_union_contains_rotated_input_box(self):
        volume = {"box": [1, 2, 3, 2, 3, 0, -3, 2, 0, 0, 0, 4]}
        self.assertEqual(_union_bounds([_node(volume, 0)]), {"box": [1, 2, 3, 5, 0, 0, 0, 5, 0, 0, 0, 4]})

    def test_replacement_index_points_at_original_detail(self):
        with TemporaryDirectory() as work:
            scene = Path(work)
            stage, final = scene / "stage", scene / "lod"
            stage.mkdir()
            target = scene / "layers" / "01-building" / "tile" / "detail.b3dm"
            volume = {"box": [1, 2, 3, 1, 0, 0, 0, 1, 0, 0, 0, 1]}
            leaf = _node(volume, 0, uri="detail.b3dm")
            coarse = {"content": {"uri": "overview.b3dm"}, "boundingVolume": volume}
            count = _write_index(stage, final, {(0, 0): {(0, 0): [(leaf, volume, target)]}}, {(0, 0): coarse}, [1, 2, 3, 4, 0, 100])
            self.assertEqual(count, 1)
            stage.rename(final)
            root = json.loads((final / "tileset.json").read_bytes())["root"]
            tiled = root["children"][0]
            self.assertEqual(tiled["refine"], "REPLACE")
            self.assertEqual(tiled["content"]["uri"], "overview.b3dm")
            local = tiled["children"][0]
            self.assertGreaterEqual(tiled["geometricError"], local["geometricError"])
            local_file = final / local["content"]["uri"]
            detail = json.loads(local_file.read_bytes())["root"]["children"][0]
            self.assertEqual((local_file.parent / detail["content"]["uri"]).resolve(), target.resolve())
            self.assertEqual(leaf["content"]["uri"], "detail.b3dm")


    def test_dry_cells_cannot_bypass_water_replacement(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            volume = {"box": [1, 2, 3, 1, 0, 0, 0, 1, 0, 0, 0, 1]}
            dry = {"box": [150000, 2, 3, 1, 0, 0, 0, 1, 0, 0, 0, 1]}
            coarse = {"content": {"uri": "overview.b3dm"}, "boundingVolume": volume}
            groups = {(5, 0): {(25, 0): [(_node(dry, 0, uri="detail.b3dm"), dry, root / "road.b3dm")]}}
            count = _write_index(root, root, groups, {(0, 0): coarse}, [1, 2, 3, 4, 0, 100])
            self.assertEqual(count, 1)
            nodes = json.loads((root / "tileset.json").read_bytes())["root"]["children"]
            self.assertEqual(len(nodes), 1)
            self.assertEqual(nodes[0]["content"]["uri"], "overview.b3dm")
            self.assertEqual(nodes[0]["content"]["boundingVolume"], volume)
            self.assertNotEqual(nodes[0]["boundingVolume"], volume)
            self.assertEqual(nodes[0]["children"][0]["content"]["uri"], "detail/5_0/25_0.json")

    def test_buildings_only_use_original_detail_in_both_formats(self):
        from math import radians

        bbox = (106.56, 29.56, 106.562, 29.562)
        for version, out_format in [("1.0", "b3dm"), ("1.1", "glb")]:
            with self.subTest(out_format=out_format), TemporaryDirectory() as work:
                scene = Path(work) / "scene"
                region = [*(radians(v) for v in bbox), 0, 100]
                _write_test_scene(scene, out_format, version, region)
                # Building footprints must not be opened to generate proxies.
                report = build_scene_lod(scene, [("building", Path(work) / "unused.shp")], bbox=bbox)
                lod = scene / "lod"
                self.assertEqual(report["building_proxy_tiles"], 0)
                self.assertEqual(report["building_proxy_instances"], 0)
                self.assertFalse((lod / "buildings").exists())
                self.assertEqual(report["overview_tiles"], 0)
                self.assertEqual(report["mode"], "detail_only")
                index = json.loads((lod / "tileset.json").read_bytes())
                for cell in index["root"]["children"]:
                    self.assertNotIn("content", cell)
                    for region in cell["children"]:
                        block_path = lod / region["content"]["uri"]
                        block = json.loads(block_path.read_bytes())
                        self.assertEqual(block["asset"]["version"], version)
                        leaves = block["root"]["children"]
                        self.assertEqual(len(leaves), 2)
                        for leaf, role in zip(leaves, ("01-building", "02-road")):
                            self.assertNotIn("children", leaf)
                            target = (block_path.parent / leaf["content"]["uri"]).resolve()
                            self.assertEqual(target, (scene / "layers" / role / f"original.{out_format}").resolve())
                            self.assertEqual(target.read_bytes(), b"must remain untouched")

    def test_missing_footprint_layers_preserve_detail_only_index(self):
        with TemporaryDirectory() as work:
            scene = Path(work)
            _write_test_scene(scene, "b3dm", "1.0", [1.8, .5, 1.8001, .5001, 0, 100])
            report = build_scene_lod(scene, [])
            self.assertEqual(report["building_proxy_tiles"], 0)
            self.assertFalse((scene / "lod" / "buildings").exists())
            self.assertEqual(report["detail_sources"], {"01-building": 1, "02-road": 1})


if __name__ == "__main__":
    unittest.main()
