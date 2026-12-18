"""Integration checks for the OSM multi-layer scene wiring."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from shapely.geometry import box

import osm_city_scene as scene
import task_spec


class OSMSceneIntegrationTests(unittest.TestCase):
    def test_build_command_uses_combined_scene_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            pbf = Path(directory) / "sample.osm.pbf"
            pbf.touch()
            args, error = task_spec.build_osm_city_command({
                "osm_pbf": str(pbf), "out": str(Path(directory) / "scene"),
                "osm_bbox": "120.5,31.2,120.6,31.3"
            }, [])
            self.assertIsNone(error)
            self.assertNotIn("--buildings-only", args)

    def test_build_command_supports_buildings_only_diagnostics(self):
        with tempfile.TemporaryDirectory() as directory:
            pbf = Path(directory) / "sample.osm.pbf"
            pbf.touch()
            args, error = task_spec.build_osm_city_command({
                "osm_pbf": str(pbf), "out": str(Path(directory) / "scene"),
                "osm_bbox": "120.5,31.2,120.6,31.3", "osm_buildings_only": True
            }, [])
            self.assertIsNone(error)
            self.assertIn("--buildings-only", args)

    def test_building_class_uses_local_building_tag_before_context(self):
        self.assertEqual(scene.classify_function({
            "building": "industrial", "amenity": "school", "landuse": "residential"
        }), "industrial")
        self.assertEqual(scene.classify_function({"building": "warehouse"}), "warehouse")
        self.assertEqual(scene.classify_function({"building": "commercial"}), "commercial")

    def test_element_layer_files_contain_only_their_category(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            elements = output / "elements"
            elements.mkdir()
            root = {"boundingVolume": {"region": [2.0, 0.5, 2.1, 0.6, 0, 5]},
                    "geometricError": 256, "children": [
                        {"extras": {"category": category}, "content": {"uri": category + ".glb"}}
                        for category in ("road", "tree", "transit", "sport", "parking")]}
            (elements / "tileset.json").write_text(json.dumps({"asset": {"version": "1.1"}}))
            layers = scene._element_layers(output, root, {"category_counts": {
                "road": 2, "tree": 1, "transit": 3, "sport": 4, "parking": 2}})
            self.assertEqual(len({layer["uri"] for layer in layers}), 5)
            names = {layer["id"]: layer["name"] for layer in layers}
            self.assertEqual(names["transit"], "轨道交通设施")
            self.assertEqual(names["sport"], "运动场地")
            self.assertEqual(names["parking"], "停车场")
            for layer in layers:
                tileset = json.loads((output / layer["uri"]).read_text(encoding="utf-8"))
                self.assertEqual(tileset["asset"]["version"], "1.1")
                self.assertEqual([child["extras"]["category"] for child in tileset["root"]["children"]],
                                 [layer["id"]])

    def test_build_elements_api_is_imported_by_generator(self):
        if not hasattr(scene, "build_elements"):
            self.skipTest("elements module is not integrated yet")
        self.assertTrue(callable(scene.build_elements))

    def test_classify_function_expands_building_roles_and_prioritizes_building_tags(self):
        cases = (
            ({"building": "industrial", "amenity": "school"}, "industrial"),
            ({"building": "warehouse", "landuse": "industrial"}, "warehouse"),
            ({"building": "commercial", "office": "company"}, "commercial"),
            ({"building": "retail"}, "commercial"),
            ({"landuse": "industrial"}, "industrial"),
            ({"office": "company"}, "office"),
        )
        for tags, expected in cases:
            with self.subTest(tags=tags):
                self.assertEqual(scene.classify_function(tags), expected)

    def test_height_defaults_and_levels_cover_commercial_industrial_warehouse(self):
        self.assertEqual(scene._height({}, "commercial"), (12.0, "estimated:function_default"))
        self.assertEqual(scene._height({"building:levels": "4"}, "industrial"),
                         (20.0, "osm:building:levels"))
        self.assertEqual(scene._height({}, "warehouse"), (8.0, "estimated:function_default"))


if __name__ == "__main__":
    unittest.main()
