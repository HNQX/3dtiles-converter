import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np
from pyproj import Transformer
from shapely.geometry import Polygon, box, mapping

from tests.test_osm_elements import read_mesh

from osm_scene_elements import _overview_water_triangles
from osm_water_lod import ENTRY, WATER_DETAIL_ERROR, build_water_lod


def assert_above_ellipsoid(test, path):
    _, positions, _, faces, _ = read_mesh(path)
    a, b, c = positions[faces].transpose(1, 0, 2)
    max_edge = max(np.linalg.norm(v, axis=1).max() for v in (a - b, b - c, c - a))
    test.assertLess(max_edge, 241)
    samples = np.concatenate(((a + b + c) / 3, (a + b) / 2, (b + c) / 2, (c + a) / 2))
    heights = Transformer.from_crs(4978, 4979, always_xy=True).transform(*samples.T)[2]
    test.assertGreater(min(heights), .075)


class OsmWaterLodTests(unittest.TestCase):
    def test_subdivision_preserves_hole_area_and_shared_edges(self):
        from collections import Counter
        from itertools import pairwise

        outer = box(0, 0, 1700, 950)
        island = box(310, 160, 510, 340)
        water = Polygon(outer.exterior.coords, [island.exterior.coords])
        triangles = list(_overview_water_triangles(water))
        faces = [Polygon(triangle) for triangle in triangles]
        self.assertAlmostEqual(sum(face.area for face in faces), water.area)
        self.assertTrue(all(water.covers(face) for face in faces))
        segments = Counter(tuple(sorted((a, b))) for tri in triangles for a, b in pairwise((*tri, tri[0])))
        from shapely.geometry import LineString
        self.assertTrue(all(count == (1 if water.boundary.covers(LineString(edge)) else 2)
                            for edge, count in segments.items()))
    def test_backfill_keeps_near_assets_and_excludes_buffered_waterways(self):
        for version, fmt in (("1.0", "b3dm"), ("1.1", "glb")):
            with self.subTest(fmt=fmt), TemporaryDirectory() as tmp:
                scene = Path(tmp)
                elements = scene / "elements"
                elements.mkdir()
                region = {"region": [1.90, .40, 1.93, .43, 0, 10]}
                leaf = {"boundingVolume": region, "geometricError": 0, "refine": "ADD",
                        "content": {"uri": f"water_00000.{fmt}"}}
                root = {"boundingVolume": region, "refine": "ADD", "geometricError": 768}
                water = {**root, "children": [leaf]}
                road = {**root, "extras": {"category": "road"}, "children": [
                    {**leaf, "content": {"uri": f"road_00000.{fmt}"}}]}
                waterway = {**road, "extras": {"category": "waterway"}, "children": [
                    {**leaf, "content": {"uri": f"waterway_00000.{fmt}"}}]}
                building = {**root, "content": {"uri": "buildings.tileset.json"}}
                original = {scene / "tileset.json": {**root, "children": [building,
                    {**root, "content": {"uri": "elements/tileset.json"}}]},
                    elements / "tileset.json": {**root, "children": [
                        {**water, "extras": {"category": "water"}}, road, waterway]},
                    elements / "water.tileset.json": water}
                for path, node in original.items():
                    path.write_text(json.dumps({"asset": {"version": version},
                                                "geometricError": 768, "root": node}))
                lake = Polygon(box(109.1, 23.6, 109.115, 23.615).exterior.coords,
                               [box(109.104, 23.604, 109.112, 23.612).exterior.coords])
                buffered_line = box(109.3, 23.6, 109.39, 23.61)
                (elements / "element_metadata.geojson").write_text(json.dumps({"features": [
                    {"properties": {"category": kind}, "geometry": mapping(geometry)}
                    for kind, geometry in (("water", lake), ("waterway", buffered_line))]}))
                snapshot = {path: path.read_bytes() for path in original}

                result = build_water_lod(scene)
                self.assertEqual(result["polygons"], 1)
                self.assertGreater(result["triangles"], 0)
                entry = json.loads((scene / ENTRY).read_bytes())["root"]
                overview, = entry["children"]
                detail = overview["children"][-1]
                self.assertEqual(entry["refine"], "REPLACE")
                self.assertGreater(entry["geometricError"], 100 * detail["geometricError"])
                self.assertEqual(overview["refine"], "REPLACE")
                self.assertEqual(overview["geometricError"], WATER_DETAIL_ERROR)
                self.assertEqual(overview["children"][:-1], [{**leaf, "refine": "REPLACE",
                    "content": {"uri": f"elements/water_00000.{fmt}"}}])
                # No separate building/road branch may bypass the water LOD1 gate.
                self.assertNotIn("content", detail)
                content_region = overview["content"]["boundingVolume"]["region"]
                gate_region = overview["boundingVolume"]["region"]
                for axis in (0, 1, 4):
                    self.assertLessEqual(gate_region[axis], content_region[axis])
                for axis in (2, 3, 5):
                    self.assertGreaterEqual(gate_region[axis], content_region[axis])
                model = scene / overview["content"]["uri"]
                self.assertEqual(model.read_bytes()[:4], b"b3dm" if fmt == "b3dm" else b"glTF")
                assert_above_ellipsoid(self, model)
                self.assertEqual(detail["children"][0], building)
                remaining = json.loads((scene / detail["children"][1]["content"]["uri"]).read_bytes())
                self.assertEqual(remaining["root"]["children"], [road, waterway])
                self.assertEqual({path: path.read_bytes() for path in original}, snapshot)
                self.assertIsNone(build_water_lod(scene, [mapping(box(109.1, 23.6, 109.1001, 23.6001))]))

    def test_scene_without_water_is_unchanged(self):
        with TemporaryDirectory() as tmp:
            self.assertIsNone(build_water_lod(tmp))
            self.assertFalse((Path(tmp) / ENTRY).exists())
