import json
import struct
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from pyproj import CRS
from shapely.geometry import MultiPolygon, Point, box
import shapefile

from shp_scene_elements import (
    GREEN_PLANTING, PLANT_CLEARANCE, _Part, _draw, _green_parts, _green_plants, build_layer,
)


def _rect(west, south, east, north):
    return [(west, south), (west, north), (east, north), (east, south), (west, south)]


def _leaves(node):
    if "content" in node:
        yield node
    for child in node.get("children", ()):
        yield from _leaves(child)


def _glb_json(path):
    data = path.read_bytes()
    offset = 28 + sum(struct.unpack_from("<4I", data, 12)) if data[:4] == b"b3dm" else 0
    length = struct.unpack_from("<I", data, offset + 12)[0]
    return json.loads(data[offset + 20:offset + 20 + length])


class TestShpGreenLandscape(unittest.TestCase):
    def test_class_policy_and_record_limits(self):
        large = box(0, 0, 600, 400)
        for style, expected in {
            "park": {"tree", "shrub", "flowers", "rock"}, "garden": {"tree", "shrub", "flowers", "rock"},
            "forest": {"tree", "shrub"}, "scrub": {"shrub", "rock"}, "meadow": {"flowers"},
            "pitch": set(), "farmland": set(), "orchard": set(), "wetland": set(),
            "grass": set(), "green": set(), "unknown": set(),
        }.items():
            with self.subTest(style=style):
                part = _Part(7, style, large, .048, {})
                plants = Counter(p.kind for p in _green_plants(part))
                self.assertEqual(set(plants), expected)
                if plants:
                    self.assertEqual(plants, {kind: cap for kind, (_, cap) in GREEN_PLANTING[style].items()})
        tiny = _Part(7, "garden", box(0, 0, 3, 3), .048, {})
        self.assertEqual(tuple(_green_plants(tiny)), ())

    def test_placement_repeatable_and_independent_of_subdivision(self):
        west = box(-175, -90, -3, 60).difference(box(-160, -40, -50, 25))
        geom = MultiPolygon([west, box(4, -55, 140, 90)])
        part = _Part(10, "park", geom, .048, {})
        expected = tuple(_green_plants(part))
        self.assertEqual(set(p.kind for p in expected), set(PLANT_CLEARANCE))
        self.assertEqual(expected, tuple(_green_plants(part)))
        boundary = geom.boundary
        for plant in expected:
            self.assertTrue(geom.contains(plant.point))
            self.assertGreaterEqual(boundary.distance(plant.point), PLANT_CLEARANCE[plant.kind])
        for tile_size in (16, 256):
            fragments = list(_green_parts(part, tile_size))
            actual = []
            for fragment in fragments:
                for plant in fragment.plants:
                    self.assertTrue(fragment.geom.covers(plant.point))
                    actual.append(plant)
            self.assertCountEqual(actual, expected)
        vertices, triangles, colors, textures = [], [], [], []
        _draw("green", part._replace(plants=expected), vertices, triangles, colors, textures)
        self.assertEqual(len(vertices), len(colors))
        self.assertTrue(all(geom.covers(Point(x, y)) for x, y, z in vertices if z > part.height))

    def test_water_area_clips_green_ground_before_planting(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "parks.shp"
            with shapefile.Writer(str(path), shapeType=5) as writer:
                writer.field("CLASS", "C", size=16)
                writer.poly([_rect(0., 0., .002, .001)])
                writer.record("park")
                writer.poly([_rect(.0001, .0012, .0004, .0015)])
                writer.record("park")
            path.with_suffix(".prj").write_text(CRS.from_epsg(4326).to_wkt(), encoding="utf-8")
            mask = box(-.001, -.001, .001, .002)
            seen = []

            def inspect(part, size):
                seen.append(part)
                return _green_parts(part, size)

            with patch("shp_scene_elements._green_parts", side_effect=inspect):
                stats = build_layer(path, "green", root / "out", water_masks=[mask])
            self.assertEqual(stats["green_water_masked"], 2)
            self.assertEqual(stats["green_water_fully_covered"], 1)
            self.assertEqual(stats["features"], 1)
            self.assertEqual(len(seen), 1)
            self.assertGreater(stats["green_water_removed_m2"], 10000)
            self.assertTrue(all(plant.point.x > seen[0].geom.bounds[0] for plant in _green_plants(seen[0])))
            tileset = json.loads((root / "out" / "tileset.json").read_text())
            self.assertGreaterEqual(tileset["root"]["boundingVolume"]["region"][0], .001 * 3.141592653589793 / 180 - 1e-9)

    def test_packed_tiles_keep_landscape_textures_and_source_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "landscape.shp"
            with shapefile.Writer(str(path), shapeType=5) as writer:
                writer.field("CLASS", "C", size=16)
                # Neighboring records in one packing bucket; repeat an identical
                # source shape to force the batch rebase path under a small budget.
                for west, style in ((-.0012, "park"), (-.0012, "park"), (.0001, "farmland")):
                    writer.poly([_rect(west, 0., west + .0011, .001)])
                    writer.record(style)
            path.with_suffix(".prj").write_text(CRS.from_epsg(4326).to_wkt(), encoding="utf-8")
            for fmt, feature_semantic in (("glb", "_FEATURE_ID_0"), ("b3dm", "_BATCHID")):
                results = []
                for name, limit in (("rebased", 14000), ("joined", 200000)):
                    out = root / f"{fmt}_{name}"
                    with patch("shp_scene_elements.MAX_TILE_TRIANGLES", limit):
                        stats = build_layer(path, "green", out, tile_size=512, pack_cells=4, out_format=fmt,
                                            clip_bbox=(-.0011, -.0001, .002, .0011))
                    leaves = list(_leaves(json.loads((out / "tileset.json").read_text())["root"]))
                    material_indices = Counter()
                    for leaf in leaves:
                        doc = _glb_json(out / leaf["content"]["uri"])
                        for primitive in doc["meshes"][0]["primitives"]:
                            attrs = primitive["attributes"]
                            count = doc["accessors"][attrs["POSITION"]]["count"]
                            self.assertEqual(doc["accessors"][attrs[feature_semantic]]["count"], count)
                            idx = doc["accessors"][primitive["indices"]]
                            self.assertLess(idx["max"][0], count)
                            mat = doc["materials"][primitive["material"]]
                            if "baseColorTexture" in mat["pbrMetallicRoughness"]:
                                self.assertIn("TEXCOORD_0", attrs)
                            material_indices[mat.get("name", "untextured")] += idx["count"]
                    self.assertEqual(stats["features"], 3)
                    self.assertEqual(stats["category_counts"], {"park": 2, "farmland": 1})
                    self.assertTrue(all(stats["vegetation_counts"].values()))
                    self.assertGreater(stats["region"][5], 5.)
                    self.assertIn("green_natural_surface", material_indices)
                    self.assertIn("foliage_surface", material_indices)
                    self.assertIn("rock_surface_surface", material_indices)
                    self.assertEqual(sum(leaf["extras"]["featureCount"] for leaf in leaves), 3)
                    results.append((stats, material_indices))
                (rebased, small), (joined, big) = results
                self.assertGreater(rebased["tiles"], joined["tiles"])
                self.assertEqual(rebased["oversized_mesh_parts"], 0)
                self.assertEqual(rebased["vegetation_counts"], joined["vegetation_counts"])
                self.assertEqual(rebased["region"], joined["region"])
                self.assertEqual(small, big)


if __name__ == "__main__":
    unittest.main()
