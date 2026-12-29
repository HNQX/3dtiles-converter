"""OSM terminal continuity is based on shared node IDs, not proximity."""
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np
import osmium
from pyproj import Transformer
from shapely.geometry import box

from osm_scene_elements import build_elements
from tests.test_osm_elements import read_mesh, read_road_surfaces


class OSMRoadContinuityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.pbf = self.root / "ways.osm.pbf"
        self.project = Transformer.from_crs(
            4326, "+proj=aeqd +lat_0=31 +lon_0=120 +datum=WGS84 +units=m", always_xy=True)
        self.inverse = Transformer.from_crs(self.project.target_crs, 4326, always_xy=True)

    def write(self, points, ways, *, anchors=()):
        with osmium.SimpleWriter(str(self.pbf)) as writer:
            for node_id, point in enumerate([*points, *anchors], 1):
                writer.add_node(osmium.osm.mutable.Node(id=node_id, location=self.inverse.transform(*point)))
            for way_id, (nodes, tags) in enumerate(ways, 1):
                writer.add_way(osmium.osm.mutable.Way(id=way_id, nodes=nodes, tags=tags))

    def build(self, folder="output", *, clip=None, out_format="glb"):
        output = self.root / folder
        report = build_elements(self.pbf, output, clip_geometry=clip, out_format=out_format)
        metadata = json.loads((output / "element_metadata.geojson").read_text(encoding="utf-8"))
        return output, report, {f["properties"]["source_id"]: f["properties"] for f in metadata["features"]}

    def test_tunnels_preserve_burial_and_only_proven_portals(self):
        road = {"highway": "primary"}
        tunnel = {**road, "tunnel": "yes", "layer": "-1"}
        self.write([
            (-50, 0), (0, 0), (250, 0), (300, 0),       # two true long portals
            (-50, 30), (0, 30), (0, 30), (75, 30),     # coincident but distinct node IDs
            (-50, 60), (0, 60), (65, 60),             # insufficient length to rise
            (-50, 90), (0, 90), (65, 90), (50, 100),   # terminal meets another way's interior
            (0, 120), (65, 120),                      # layer-only remains omitted
        ], [([1, 2], road), ([2, 3], tunnel), ([3, 4], road),
            ([5, 6], road), ([7, 8], tunnel),
            ([9, 10], road), ([10, 11], tunnel),
            ([12, 13, 15], road), ([13, 14], tunnel),
            ([16, 17], {**road, "layer": "-1"})])
        for out_format in ("b3dm", "glb"):
            with self.subTest(out_format=out_format):
                output, report, meta = self.build(out_format, out_format=out_format)
                self.assertEqual(report["road_tunnel_features"], 4)
                self.assertEqual(report["road_tunnel_portals"], 3)
                self.assertEqual(report["road_tunnel_portals_too_short"], 1)
                self.assertEqual(report["below_ground_layer_segments_omitted"], 1)
                self.assertTrue(meta["2"]["schematic_depth"])
                self.assertEqual(meta["2"]["estimated_base_height_m"], -6)
                self.assertEqual(meta["2"]["location"], "underground")
                self.assertEqual([p["end"] for p in meta["2"]["portals"]], [0, 1])
                for portal in meta["2"]["portals"]:
                    self.assertAlmostEqual(portal["deck_height_m"], .145)
                self.assertFalse(meta["2"]["connection_unresolved"])
                self.assertEqual(meta["5"]["portals"], [])
                self.assertTrue(meta["7"]["connection_unresolved"])
                self.assertAlmostEqual(meta["7"]["portals"][0]["deck_height_m"], -5.88)
                self.assertEqual(meta["9"]["portals"], [])
                self.assertNotIn("10", meta)

                ecef_to_geodetic = Transformer.from_crs(4978, 4979, always_xy=True)
                positions = np.concatenate([read_mesh(p)[1] for p in output.glob(f"road_*.{out_format}")])
                lon, lat, elevations = ecef_to_geodetic.transform(*positions.T)
                x, y = self.project.transform(lon, lat)
                # A constant central strip need not contain any interior vertices.
                self.assertLess(elevations[(np.abs(y) < 4) & (x > 103) & (x < 147)].max(), -5.35)
                self.assertLess(elevations[(np.abs(y - 60) < 4) & (x > 5)].max(), -5.8)
                self.assertGreater(elevations[(np.abs(y) < 4) & (np.abs(x) < 1)].max(), 5.)

    def test_a_clip_end_is_not_a_new_tunnel_portal(self):
        road = {"highway": "primary"}
        self.write([(-120, 0), (0, 0), (250, 0)], [
            ([1, 2], road), ([2, 3], {**road, "tunnel": "yes"}),
        ], anchors=[(-120, -100), (250, 100)])
        west, south = self.inverse.transform(20, -50)
        east, north = self.inverse.transform(245, 50)
        _, report, meta = self.build(clip=box(west, south, east, north))
        self.assertEqual(report["road_tunnel_portals"], 0)
        self.assertEqual(meta["2"]["portals"], [])
        self.assertLess(report["height_max_m"], 0)

    def test_elevated_grade_is_local_and_rejects_ambiguous_or_short_connections(self):
        low = {"highway": "primary", "bridge": "yes", "layer": "1"}
        high = {**low, "layer": "2"}
        self.write([
            (-160, 0), (0, 0), (100, 0),              # linearly grade this lower arm
            (-160, 30), (0, 30), (0, 30), (100, 30),  # distinct source IDs
            (-160, 60), (0, 60), (100, 60), (0, 100), # third ground arm: no grade
            (-30, 120), (0, 120), (100, 120),         # insufficient length
            (-160, 150), (0, 150), (100, 150),        # explicit deck level
        ], [([1, 2], low), ([2, 3], high),
            ([4, 5], low), ([6, 7], high),
            ([8, 9], low), ([9, 10], high), ([9, 11], {"highway": "primary"}),
            ([12, 13], low), ([13, 14], high),
            ([15, 16], {**low, "min_height": "5"}), ([16, 17], high)])
        output, report, meta = self.build(out_format="b3dm")
        self.assertEqual(report["road_elevated_join_features"], 1)
        self.assertEqual(report["road_elevated_joins_rejected"], 1)
        for way_id in ("3", "5", "8"):
            self.assertAlmostEqual(meta[way_id]["height_m"], 4.78)
        self.assertAlmostEqual(meta["10"]["height_m"], 5.28)
        road_positions = read_road_surfaces(output, self.project, "primary")
        on_axis = road_positions[np.abs(road_positions[:, 1]) < 3.6]
        for x, expected_height in ((-160, 4.78), (-35, 6.53), (0, 8.28)):
            nearby = on_axis[np.abs(on_axis[:, 0] - x) < .7, 2]
            self.assertGreater(len(nearby), 0)
            self.assertTrue(np.allclose(nearby, expected_height, atol=.06))


if __name__ == "__main__":
    unittest.main()
