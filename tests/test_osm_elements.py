"""Real PBF regressions for non-building geometry and the scene entry point."""
from collections import Counter
import json
import math
from pathlib import Path
import struct
import tempfile
import unittest

import numpy as np
import osmium
from pyproj import Transformer
from shapely.geometry import LineString, Point, box, shape

import osm_city_scene as scene
from osm_scene_elements import (COLORS, ROAD_COLORS, _append_facility, _append_profile_solid,
                                 _append_road, _append_subway_station, _road_junction_masks,
                                 _facility_radius, _height, _append_tree, _scatter_green_trees,
                                 _ground_texture, build_elements)


def sample_pbf(path, elements=True, building=False, *, large_water=False):
    nodes = []
    ways = []
    relations = []

    def node(x, y, tags=None):
        ident = len(nodes) + 1
        nodes.append(osmium.osm.mutable.Node(id=ident, location=(120 + x / 10000, 31 + y / 10000), tags=tags or {}))
        return ident

    def way(coords, tags, closed=False):
        refs = [node(x, y) for x, y in coords]
        if closed:
            refs.append(refs[0])
        ident = len(ways) + 1
        ways.append(osmium.osm.mutable.Way(id=ident, nodes=refs, tags=tags))
        return ident

    if elements:
        way([(0, 0), (10, 0)], {"highway": "residential"})
        way([(0, 1), (10, 1)], {"highway": "primary", "bridge": "yes", "layer": "2"})
        way([(0, 2), (10, 2)], {"highway": "primary", "layer": "-1"})
        way([(0, 3), (10, 3)], {"railway": "rail", "tunnel": "yes"})
        way([(0, 5), (3, 5), (3, 8), (0, 8)], {"leisure": "park"}, True)
        water_edge = 20 if large_water else 10
        outer = way([(5, 5), (water_edge, 5), (water_edge, water_edge), (5, water_edge)],
                    {"natural": "water"}, True)
        inner = way([(6, 6), (7, 6), (7, 7), (6, 7)], {}, True)
        relations.append(osmium.osm.mutable.Relation(id=1, tags={"type": "multipolygon", "natural": "water"},
                                                    members=[("w", outer, "outer"), ("w", inner, "inner")]))
        node(2, 10, {"natural": "tree"})
        node(3, 10, {"highway": "street_lamp"})
        node(4, 12, {"highway": "bus_stop"})
        node(5, 14, {"amenity": "bus_station"})
        node(6, 16, {"amenity": "shelter"})
    if building:
        way([(15, 0), (18, 0), (18, 3), (15, 3)], {"building": "yes", "height": "12"}, True)
    if not nodes:
        node(0, 0)
    with osmium.SimpleWriter(str(path)) as writer:
        for item in nodes:
            writer.add_node(item)
        for item in ways:
            writer.add_way(item)
        for item in relations:
            writer.add_relation(item)


def read_mesh(path):
    data = path.read_bytes()
    center = None
    if data[:4] == b"b3dm":
        header = struct.unpack_from("<7I", data)
        center = np.asarray(json.loads(data[28:28 + header[3]])["RTC_CENTER"])
        data = data[28 + sum(header[3:7]):]
    json_size = struct.unpack_from("<I", data, 12)[0]
    document = json.loads(data[20:20 + json_size])
    blob = data[28 + json_size:]
    if center is None:
        translation = np.asarray(document["nodes"][0]["translation"])
        center = translation[[0, 2, 1]] * [1, -1, 1]

    def accessor(index):
        item = document["accessors"][index]
        view = document["bufferViews"][item["bufferView"]]
        width = {"SCALAR": 1, "VEC2": 2, "VEC3": 3}[item["type"]]
        dtype = {5126: "<f4", 5125: "<u4", 5123: "<u2"}[item["componentType"]]
        offset = view.get("byteOffset", 0) + item.get("byteOffset", 0)
        return np.frombuffer(blob, dtype=dtype, count=item["count"] * width, offset=offset).reshape(-1, width)

    primitive = document["meshes"][0]["primitives"][0]
    attributes = primitive["attributes"]
    positions = accessor(attributes["POSITION"]).astype(float)
    normals = accessor(attributes["NORMAL"]).astype(float)
    positions = positions[:, [0, 2, 1]] * [1, -1, 1] + center
    normals = normals[:, [0, 2, 1]] * [1, -1, 1]
    return document, positions, normals, accessor(primitive["indices"]).reshape(-1, 3), accessor(attributes["COLOR_0"])


def read_road_surfaces(output, project, highway):
    surfaces = []
    expected_color = ((np.asarray(ROAD_COLORS[highway]) + .055) / 1.055) ** 2.4
    geodetic = Transformer.from_crs(4978, 4979, always_xy=True)
    for tile in output.glob("road_*.b3dm"):
        _, positions, _, triangles, colors = read_mesh(tile)
        face_normals = np.cross(positions[triangles[:, 1]] - positions[triangles[:, 0]],
                                positions[triangles[:, 2]] - positions[triangles[:, 0]])
        centers = positions[triangles].mean(axis=1)
        upward = np.sum(face_normals * centers, axis=1) > (
            0.5 * np.linalg.norm(face_normals, axis=1) * np.linalg.norm(centers, axis=1))
        road = np.all(np.isclose(colors, expected_color, atol=1e-7), axis=1)
        indices = np.unique(triangles[upward & road[triangles].all(axis=1)])
        longitude, latitude, altitude = geodetic.transform(*positions[indices].T)
        x, y = project.transform(longitude, latitude)
        surfaces.extend(zip(x, y, altitude))
    return np.asarray(surfaces)


class OSMElementsTests(unittest.TestCase):
    def test_ground_textures_are_valid_png_and_tree_geometry_is_deterministic(self):
        import zlib

        for kind in ("green", "water"):
            image = _ground_texture(kind)
            self.assertEqual(image[:8], bytes((137, 80, 78, 71, 13, 10, 26, 10)))
            offset = 8
            chunks = []
            while offset < len(image):
                length = struct.unpack_from(">I", image, offset)[0]
                chunk_type = image[offset + 4:offset + 8]
                payload = image[offset + 8:offset + 8 + length]
                checksum = struct.unpack_from(">I", image, offset + 8 + length)[0]
                self.assertEqual(checksum, zlib.crc32(chunk_type + payload) & 0xffffffff)
                chunks.append((chunk_type, payload))
                offset += length + 12
            self.assertEqual(chunks[-1][0], b"IEND")
            self.assertEqual(struct.unpack_from(">II", chunks[0][1]), (64, 64))

        generated_meshes = []
        for _ in range(2):
            vertices, triangles, colors = [], [], []
            _append_tree(vertices, triangles, 4.0, 7.0, colors, seed=1234)
            self.assertEqual(len(vertices), len(colors))
            self.assertTrue(np.isfinite(vertices).all())
            self.assertTrue(all(0 <= index < len(vertices)
                                for triangle in triangles for index in triangle))
            generated_meshes.append((vertices, triangles, colors))
        self.assertEqual(generated_meshes[0], generated_meshes[1])

    def test_green_tree_scatter_stays_inside_and_avoids_obstacles(self):
        green = box(0, 0, 100, 100)
        road = box(45, 0, 55, 100)
        features = [("green", green, 0.04, "way/park", None,
                     {"leisure": "park"}, None, None),
                    ("road", road, 0.025, "way/road", None,
                     {"highway": "primary"}, None, None),
                    ("water", box(0, 0, 10, 10), 0.06, "way/water", None,
                     {"natural": "water"}, None, None),
                    ("tree", Point(25, 25), 5.1, "node/tree", None,
                     {"natural": "tree"}, None, None)]
        generated = _scatter_green_trees(list(features), [box(65, 65, 75, 75)], Counter())
        trees = [feature for feature in generated if feature[0] == "tree"
                 and feature[3].startswith("generated_tree/")]
        self.assertTrue(trees)
        planting_area = green.buffer(-2.2)
        obstacles = [road, box(0, 0, 10, 10), box(65, 65, 75, 75), Point(25, 25).buffer(3)]
        tree_points = [feature[1] for feature in trees]
        for point in tree_points:
            self.assertTrue(planting_area.covers(point))
            footprint = point.buffer(2.0)
            self.assertTrue(all(not footprint.intersects(obstacle) for obstacle in obstacles))
        for index, point in enumerate(tree_points):
            self.assertTrue(all(point.distance(other) >= 3.0
                                for other in tree_points[index + 1:]))

    def test_junction_masks_clear_crossing_markings_and_keep_continuations(self):
        horizontal = LineString([(-40, 0), (0, 0), (40, 0)])
        vertical = LineString([(0, -40), (0, 0), (0, 40)])
        tags = {"highway": "secondary", "lanes": "2", "width": "8"}

        def feature(line, source, height=0.025, extra_tags=None):
            return ("road", line.buffer(4), height, source, None,
                    {**tags, **(extra_tags or {})}, line, None)

        features = [feature(horizontal, "way/1"), feature(vertical, "way/2")]
        records = {"way/1": ([1, 2, 3], [0, 40, 80], False),
                   "way/2": ([4, 2, 5], [0, 40, 80], False)}
        masks = _road_junction_masks(features, records)
        self.assertEqual(set(masks), {0, 1})
        vertices, triangles, colors = [], [], []
        _append_road(vertices, triangles, horizontal, horizontal.buffer(4),
                     0.025, tags, colors, marking_mask=masks[0])
        marked = np.asarray(vertices)[np.all(np.isclose(colors, (0.91, 0.90, 0.78)), axis=1)]
        self.assertGreater(len(marked), 0)
        self.assertTrue(all(not masks[0].buffer(-0.001).contains(Point(x, y))
                            for x, y, _ in marked))
        self.assertEqual(len(vertices), len(colors))
        self.assertTrue(np.isfinite(vertices).all())

        # An elevated crossing and a pair of continuing ways keep their markings.
        features[1] = feature(vertical, "way/2", 5.0, {"layer": "1", "bridge": "yes"})
        self.assertEqual(_road_junction_masks(features, records), {})
        left = LineString([(-40, 0), (0, 0)])
        right = LineString([(0, 0), (40, 0)])
        continuation = [feature(left, "way/1"), feature(right, "way/2")]
        records = {"way/1": ([1, 2], [0, 40], False),
                   "way/2": ([2, 3], [0, 40], False)}
        self.assertEqual(_road_junction_masks(continuation, records), {})

    def test_bridge_profile_segments_smoothly_across_deck(self):
        from osm_scene_elements import _profile_segments, _profile_value

        centerline = LineString([(0, 0), (100, 0)])
        profile = (True, True, 35.0, 0.15, 8.0)
        polygon = box(-8, -4, 108, 4)
        vertices, triangles, colors = [], [], []
        _append_profile_solid(vertices, triangles, polygon, centerline, profile, colors, (0.3, 0.3, 0.3))

        self.assertGreater(len(triangles), 20)
        self.assertEqual(len(vertices), len(colors))
        ramp_samples = [_profile_value(centerline, (x, 0), profile) for x in (0, 5, 15, 25, 35, 50, 65, 75, 85, 95, 100)]
        self.assertAlmostEqual(ramp_samples[0], 0.15)
        self.assertAlmostEqual(ramp_samples[4], 8.0)
        self.assertGreater(ramp_samples[2], ramp_samples[1])
        self.assertGreater(ramp_samples[3], ramp_samples[2])
        self.assertAlmostEqual(ramp_samples[5], 8.0)
        self.assertGreater(ramp_samples[8], ramp_samples[9])
        self.assertAlmostEqual(ramp_samples[-1], 0.15)
        segments = _profile_segments(polygon, centerline, profile)
        self.assertGreater(len(segments), 10)

    def test_profile_subdivision_preserves_curves_holes_and_disconnected_parts(self):
        from shapely.geometry import MultiPolygon, Polygon
        from shapely.ops import unary_union
        from osm_scene_elements import _profile_segments

        centerline = LineString([(0, 0), (40, 0), (40, 45), (10, 45)])
        curved = centerline.buffer(4)
        with_hole = box(-8, -6, 108, 6).difference(box(20, -2, 30, 2))
        disconnected = MultiPolygon([box(-8, -4, 25, 4), box(55, -4, 108, 4)])
        for footprint, line in ((curved, centerline),
                                (with_hole, LineString([(0, 0), (100, 0)])),
                                (disconnected, LineString([(0, 0), (100, 0)]))):
            with self.subTest(geometry=footprint.geom_type, holes=footprint.area):
                profile = (True, True, 35.0, 0.15, 8.0)
                parts = _profile_segments(footprint, line, profile)
                self.assertTrue(all(isinstance(part, Polygon) and part.is_valid for part in parts))
                self.assertAlmostEqual(sum(part.area for part in parts), footprint.area, places=6)
                self.assertLess(unary_union(parts).symmetric_difference(footprint).area, 1e-7)
                vertices, triangles, colors = [], [], []
                _append_profile_solid(vertices, triangles, footprint, line, profile,
                                      colors, (0.3, 0.3, 0.3))
                self.assertEqual(len(vertices), len(colors))
                self.assertTrue(np.isfinite(vertices).all())
                surface_area = 0.0
                for triangle in triangles:
                    projected = Polygon([(vertices[index][0], vertices[index][1]) for index in triangle])
                    self.assertLess(projected.difference(footprint).area, 1e-7)
                    surface_area += projected.area
                self.assertAlmostEqual(surface_area, footprint.area, places=6)

    def test_bridge_profile_branch_targets_preserve_endpoint_in_any_order(self):
        from osm_scene_elements import _profile_value

        centerline = LineString([(0, 0), (50, 0)])
        high_bridge = ((0.0, 50.0), (0.0, math.inf), 10.0, 250.0,
                       ((5.0, 50.0), (2.0, 20.0)))
        low_bridge = ((0.0, 50.0), (math.inf, 0.0), 5.0, 125.0,
                      ((10.0, 50.0),))
        for ramps in ([high_bridge, low_bridge], [low_bridge, high_bridge]):
            profile = {"ground": 0.145, "ramps": ramps}
            self.assertAlmostEqual(_profile_value(centerline, (0, 0), profile), 10.0)
            self.assertAlmostEqual(_profile_value(centerline, (50, 0), profile), 5.0)

    def test_subway_station_depth_and_surface_entrance(self):
        for tags in ({"railway": "station", "station": "subway"},
                     {"railway": "station", "layer": "-1"}):
            with self.subTest(tags=tags):
                self.assertEqual(_height(tags, Counter()), -0.45)
        self.assertIsNone(_height({"building": "underground"}, Counter()))
        self.assertIsNotNone(_height({"railway": "subway_entrance", "layer": "-1"},
                                    Counter()))
        subway_stats = Counter()
        self.assertEqual(_height({"railway": "subway", "tunnel": "yes", "layer": "-2"},
                                 subway_stats), 0.15)
        self.assertEqual(subway_stats["underground_subway_surface_projections"], 1)
        self.assertIsNotNone(_height({"railway": "station", "station": "subway",
                                      "location": "overground"}, Counter()))

    def test_subway_route_relations_identify_station_interchanges(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            pbf = base / "subway_stations.osm.pbf"
            nodes = [
                osmium.osm.mutable.Node(id=1, location=(120, 31),
                    tags={"railway": "station", "station": "subway", "name": "Interchange"}),
                osmium.osm.mutable.Node(id=2, location=(120.001, 31),
                    tags={"railway": "station", "subway": "yes", "name": "Single route"}),
                osmium.osm.mutable.Node(id=3, location=(120, 31.001),
                    tags={"railway": "station", "name": "Railway station"}),
                osmium.osm.mutable.Node(id=4, location=(119.9998, 31)),
                osmium.osm.mutable.Node(id=5, location=(120.0002, 31)),
                osmium.osm.mutable.Node(id=6, location=(120.0014, 31.0008)),
                osmium.osm.mutable.Node(id=7, location=(120.0016, 31.0008)),
                osmium.osm.mutable.Node(id=8, location=(120.0016, 31.001)),
                osmium.osm.mutable.Node(id=9, location=(120.0014, 31.001)),
            ]
            ways = [
                osmium.osm.mutable.Way(id=1, nodes=[4, 5],
                    tags={"railway": "subway", "tunnel": "yes"}),
                osmium.osm.mutable.Way(id=2, nodes=[6, 7, 8, 9, 6],
                    tags={"railway": "station", "station": "subway", "area": "yes"}),
            ]
            relations = [
                osmium.osm.mutable.Relation(id=1,
                    tags={"type": "route", "route": "subway", "ref": "1"},
                    members=[("n", 1, "stop"), ("n", 2, "stop")]),
                osmium.osm.mutable.Relation(id=2,
                    tags={"type": "route", "route": "subway", "ref": "2"},
                    members=[("w", 1, "")]),
                osmium.osm.mutable.Relation(id=3,
                    tags={"type": "route", "route": "train", "ref": "Regional"},
                    members=[("n", 2, "stop"), ("n", 3, "stop")]),
            ]
            with osmium.SimpleWriter(str(pbf)) as writer:
                for item in nodes:
                    writer.add_node(item)
                for item in ways:
                    writer.add_way(item)
                for item in relations:
                    writer.add_relation(item)
            output = base / "output"
            build_elements(pbf, output, out_format="glb")
            metadata = json.loads((output / "element_metadata.geojson").read_text(encoding="utf-8"))
            properties = {item["properties"]["source"]: item["properties"]
                          for item in metadata["features"]}
            for source, center, interchange in (("node/1", (120, 31), True),
                                                ("node/2", (120.001, 31), False)):
                with self.subTest(source=source):
                    self.assertIs(properties[source]["subway_station"], True)
                    self.assertIs(properties[source]["interchange"], interchange)
                    np.testing.assert_allclose(properties[source]["station_center"], center,
                                               rtol=0, atol=1e-8)
            self.assertNotIn("subway_station", properties["node/3"])
            self.assertNotIn("interchange", properties["node/3"])
            materials = [material for tile in output.glob("transit_*.glb")
                         for material in read_mesh(tile)[0]["materials"]]
            transparent = [material for material in materials
                           if material.get("alphaMode", "OPAQUE") == "BLEND"]
            alphas = {material.get("pbrMetallicRoughness", {}).get(
                "baseColorFactor", [1, 1, 1, 1])[3] for material in transparent}
            self.assertIn(0.38, alphas)
            self.assertIn(0.9, alphas)

    def test_subway_station_area_inherits_linked_node_classification(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            pbf = base / "leqiao_station.osm.pbf"
            nodes = [
                osmium.osm.mutable.Node(id=1, location=(120.6181, 31.3085),
                    tags={"railway": "station", "station": "subway", "subway": "yes",
                          "name": "乐桥", "wikidata": "Q4391757"}),
                osmium.osm.mutable.Node(id=2, location=(120.6179, 31.3084)),
                osmium.osm.mutable.Node(id=3, location=(120.6183, 31.3084)),
                osmium.osm.mutable.Node(id=4, location=(120.6183, 31.3086)),
                osmium.osm.mutable.Node(id=5, location=(120.6179, 31.3086)),
                osmium.osm.mutable.Node(id=6, location=(120.6190, 31.3085),
                    tags={"railway": "station", "name": "Generic station"}),
                osmium.osm.mutable.Node(id=7, location=(120.6191, 31.3084)),
                osmium.osm.mutable.Node(id=8, location=(120.6193, 31.3084)),
                osmium.osm.mutable.Node(id=9, location=(120.6193, 31.3086)),
                osmium.osm.mutable.Node(id=10, location=(120.6191, 31.3086)),
            ]
            ways = [
                osmium.osm.mutable.Way(id=541644147, nodes=[2, 3, 4, 5, 2],
                    tags={"area": "yes", "name": "乐桥", "railway": "station",
                          "public_transport": "station", "wikidata": "Q4391757"}),
                osmium.osm.mutable.Way(id=541644148, nodes=[7, 8, 9, 10, 7],
                    tags={"area": "yes", "name": "Generic station", "railway": "station",
                          "public_transport": "station"}),
            ]
            for offset, surface_tags in enumerate((
                    {"location": "surface"}, {"location": "overground"},
                    {"location": "elevated"}, {"layer": "0"}, {"layer": "1"}), start=2):
                ways.append(osmium.osm.mutable.Way(
                    id=541644147 + offset, nodes=[2, 3, 4, 5, 2],
                    tags={**dict(ways[0].tags), **surface_tags}))
            ways.append(osmium.osm.mutable.Way(
                id=541644154, nodes=[7, 8, 9, 10, 7], tags=dict(ways[0].tags)))
            with osmium.SimpleWriter(str(pbf)) as writer:
                for item in nodes:
                    writer.add_node(item)
                for item in ways:
                    writer.add_way(item)
            output = base / "output"
            build_elements(pbf, output, out_format="glb")
            metadata = json.loads((output / "element_metadata.geojson").read_text(encoding="utf-8"))
            properties = {item["properties"]["source"]: item["properties"]
                          for item in metadata["features"]}
            self.assertTrue(properties["way/541644147"]["subway_station"])
            self.assertAlmostEqual(properties["way/541644147"]["height_m"], 0.195)
            self.assertAlmostEqual(properties["way/541644147"]["station_surface_projection_height_m"], 0.18)
            self.assertNotIn("subway_station", properties["way/541644148"])
            for source_id in range(541644149, 541644155):
                self.assertNotIn("subway_station", properties[f"way/{source_id}"])

    def test_road_markings_with_split_offset_lines(self):
        centerline = LineString([(0, 0), (80, 0)])
        footprint = box(0, -6, 80, 6).difference(box(30, 1, 45, 4))
        self.assertEqual(centerline.offset_curve(3).intersection(footprint).geom_type,
                         "MultiLineString")
        for width in (12, 60):
            with self.subTest(width=width):
                vertices, triangles, colors = [], [], []
                top = _append_road(vertices, triangles, centerline, footprint, 0.15,
                                   {"highway": "motorway", "lanes": "4", "width": str(width)},
                                   colors)
                self.assertGreater(len(triangles), 0)
                self.assertEqual(len(vertices), len(colors))
                self.assertTrue(np.isfinite(vertices).all())
                markings = [point for point in vertices if point[2] > top]
                self.assertGreater(len(markings), 0)
                self.assertTrue(all(footprint.covers(Point(point[:2]))
                                    for point in markings))
                if width == 12:
                    for start, end in ((3, 6), (48, 51)):
                        self.assertTrue(any(start <= x <= end and 2.8 < y < 3.2
                                            for x, y, z in markings))

    def test_road_marking_width_matches_lane_derived_footprint(self):
        centerline = LineString([(0, 0), (80, 0)])
        vertices, triangles, colors = [], [], []
        top = _append_road(vertices, triangles, centerline, box(0, -6.4, 80, 6.4),
                           0.15, {"highway": "primary", "lanes": "4"}, colors)
        marking_y = [y for x, y, z in vertices if z > top]
        self.assertAlmostEqual(max(marking_y), 6.25)
        self.assertAlmostEqual(min(marking_y), -6.25)
        self.assertTrue(any(3.1 < y < 3.3 for y in marking_y))

    def test_oneway_lane_dividers_have_gaps(self):
        from shapely.geometry import Polygon
        from shapely.ops import unary_union

        centerline = LineString([(0, 0), (80, 0)])
        for tags, dashed in (
            ({"highway": "primary", "oneway": "yes"}, True),
            ({"highway": "primary", "oneway": "-1"}, True),
            ({"highway": "motorway"}, True),
            ({"highway": "primary", "junction": "roundabout"}, True),
            ({"highway": "primary_link", "oneway": "no"}, False),
        ):
            with self.subTest(tags=tags):
                vertices, triangles, colors = [], [], []
                top = _append_road(vertices, triangles, centerline, box(0, -3.2, 80, 3.2),
                                   0.15, dict(tags, lanes="2"), colors)
                markings = unary_union([
                    Polygon([vertices[index][:2] for index in triangle])
                    for triangle in triangles
                    if all(vertices[index][2] > top for index in triangle)
                ])
                sample_y = 0 if dashed else 0.09
                self.assertTrue(markings.covers(Point(4, sample_y)))
                self.assertEqual(markings.covers(Point(10, sample_y)), not dashed)

    def test_positive_layer_requires_explicit_elevation(self):
        stats = {}
        self.assertEqual(_height({"landuse": "grass", "layer": "2"}, stats), 0.15)
        self.assertEqual(stats.get("bridge_height_estimates", 0), 0)
        self.assertEqual(_height({"highway": "residential", "layer": "1"}, stats), 4.5)
        self.assertEqual(_height({"highway": "primary", "bridge": "yes", "layer": "2"}, stats), 8.0)
        self.assertEqual(_height({"highway": "footway", "bridge": "boardwalk"}, stats), 0.35)
        for highway in ("footway", "path", "pedestrian", "cycleway", "track", "steps"):
            with self.subTest(highway=highway):
                self.assertEqual(_height({"highway": highway, "layer": "1"}, Counter()), .15)
                self.assertEqual(_height({"highway": highway, "layer": "2", "bridge": "yes"}, Counter()), 8.0)


    def test_layered_park_paths_export_at_ground_and_explicit_bridge_stays_raised(self):
        from pyproj import CRS
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            pbf = base / "paths.osm.pbf"
            with osmium.SimpleWriter(str(pbf)) as writer:
                for ident, (x, y) in enumerate(((0, 0), (100, 0), (0, 30), (100, 30)), 1):
                    writer.add_node(osmium.osm.mutable.Node(id=ident, location=(120 + x / 100000, 31 + y / 100000)))
                writer.add_way(osmium.osm.mutable.Way(id=1, nodes=[1, 2],
                               tags={"highway": "footway", "layer": "1"}))
                writer.add_way(osmium.osm.mutable.Way(id=2, nodes=[3, 4],
                               tags={"highway": "footway", "layer": "1", "bridge": "yes"}))
            output = base / "tiles"
            build_elements(pbf, output)
            metadata = json.loads((output / "element_metadata.geojson").read_text(encoding="utf-8"))
            roads = {item["properties"]["source"]: item["properties"] for item in metadata["features"]}
            self.assertLess(roads["way/1"]["height_m"], .3)
            self.assertGreater(roads["way/2"]["height_m"], 4.5)
            project = Transformer.from_crs(4326, CRS.from_epsg(3857), always_xy=True)
            surfaces = read_road_surfaces(output, project, "footway")
            self.assertTrue(np.any(surfaces[:, 2] < .3))
            self.assertTrue(np.any(surfaces[:, 2] > 4.5))

    def test_bridge_ramps_do_not_lift_park_paths_or_side_branches(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            pbf = base / "bridge_paths.osm.pbf"
            project = Transformer.from_crs(4326,
                "+proj=aeqd +lat_0=31 +lon_0=120 +datum=WGS84 +units=m", always_xy=True)
            inverse = Transformer.from_crs(project.target_crs, 4326, always_xy=True)
            points = [(0, 0), (0, 40), (0, 80), (-40, 95), (40, 65), (0, 120), (0, 160),
                      (200, 0), (200, 70), (200, 84), (200, 129), (240, 84), (240, 70)]
            ways = [([1, 2], {"highway": "primary", "bridge": "yes"}),
                    ([2, 3, 6], {"highway": "primary"}),
                    ([4, 3, 5], {"highway": "path"}),
                    ([6, 7], {"highway": "footway", "footway": "sidewalk"}),
                    ([8, 9], {"highway": "footway", "bridge": "yes"}),
                    ([9, 10, 11], {"highway": "footway"}),
                    ([10, 12], {"highway": "path"}),
                    ([8, 13], {"highway": "cycleway"})]
            with osmium.SimpleWriter(str(pbf)) as writer:
                for ident, point in enumerate(points, 1):
                    writer.add_node(osmium.osm.mutable.Node(id=ident, location=inverse.transform(*point)))
                for ident, (nodes, tags) in enumerate(ways, 1):
                    writer.add_way(osmium.osm.mutable.Way(id=ident, nodes=nodes, tags=tags))
            for out_format in ("b3dm", "glb"):
                with self.subTest(out_format=out_format):
                    output = base / out_format
                    build_elements(pbf, output, out_format=out_format)
                    metadata = json.loads((output / "element_metadata.geojson").read_text(encoding="utf-8"))
                    heights = {f["properties"]["source"]: f["properties"]["height_m"] for f in metadata["features"]}
                    for ident in (3, 4, 7, 8):
                        self.assertAlmostEqual(heights[f"way/{ident}"], .145)
                    self.assertAlmostEqual(heights["way/1"], heights["way/2"])
                    self.assertGreater(heights["way/5"], 4.5)
                    self.assertAlmostEqual(heights["way/5"], heights["way/6"])
                    geodetic = Transformer.from_crs(4978, 4979, always_xy=True)
                    supports = 0
                    approach_heights = []
                    for tile in output.glob(f"road_*.{out_format}"):
                        _, positions, _, _, colors = read_mesh(tile)
                        lon, lat, z = geodetic.transform(*positions.T)
                        x, y = project.transform(lon, lat)
                        support_color = ((np.array([.57, .58, .56]) + .055) / 1.055) ** 2.4
                        supports += np.count_nonzero((x > 190) & (y > 1) & (y < 69)
                                                    & (z > 4) & (z < 4.5)
                                                    & np.all(np.isclose(colors, support_color, atol=1e-7), axis=1))
                        approach_heights.extend(z[(x > 199) & (x < 201) & (y > 84) & (y < 130)])
                    self.assertGreater(supports, 0)
                    self.assertAlmostEqual(max(approach_heights), .145, delta=.01)

    def test_real_pbf_geometry_metadata_and_both_formats(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            pbf = base / "input.osm.pbf"
            sample_pbf(pbf)
            for out_format in ("b3dm", "glb"):
                with self.subTest(out_format=out_format):
                    output = base / out_format
                    report = build_elements(pbf, output, box(-180, -90, 180, 90), out_format=out_format)
                    counts = report["category_counts"]
                    metadata = json.loads((output / "element_metadata.geojson").read_text())["features"]
                    tree_features = [item["properties"] for item in metadata
                                     if item["properties"]["category"] == "tree"]
                    real_trees = [item for item in tree_features if item["source"].startswith("node/")]
                    generated = [item for item in tree_features
                                 if item["source"].startswith("generated_understory/")]
                    self.assertEqual(counts["road"], 2)
                    self.assertEqual(counts["green"], 1)
                    self.assertEqual(counts["water"], 1)
                    self.assertEqual(counts["facility"], 4)
                    self.assertEqual(counts["tree"], 1 + len(generated))
                    self.assertEqual(len(real_trees), 1)
                    self.assertTrue(generated)
                    self.assertTrue(all(2 <= item["cluster_size"] <= 5 for item in generated))
                    self.assertTrue({item["plant_type"] for item in generated} <= {"shrub", "flowers"})
                    self.assertIn("shrub", {item["plant_type"] for item in generated})
                    self.assertEqual(report["generated_understory_clusters"], len(generated))
                    self.assertGreater(report["generated_understory_instances"],
                                       report["generated_understory_clusters"])
                    self.assertEqual(report["below_ground_layer_segments_omitted"], 1)
                    self.assertEqual(report["underground_segments_omitted"], 1)
                    self.assertGreater(report["estimated_bridge_heights"], 0)
                    water = next(item for item in metadata if item["properties"]["category"] == "water")
                    self.assertEqual(water["properties"]["source"], "relation/1")
                    water_geometry = shape(water["geometry"])
                    self.assertEqual(sum(len(part.interiors) for part in getattr(water_geometry, "geoms", [water_geometry])), 1)
                    facilities = [item for item in metadata if item["properties"]["category"] == "facility"]
                    self.assertEqual({item["properties"]["facility_type"] for item in facilities},
                                    {"street_lamp", "bus_stop", "bus_station", "shelter"})
                    expected_heights = {"street_lamp": 6.0, "bus_stop": 3.35,
                                       "bus_station": 4.22, "shelter": 3.08}
                    facility_meshes = {}
                    for facility_type in sorted(expected_heights):
                        vertices = []
                        triangles = []
                        returned_height = _append_facility(vertices, triangles, 0.0, 0.0, facility_type)
                        positions = np.asarray(vertices, dtype=float)
                        self.assertTrue(np.isfinite(positions).all())
                        self.assertAlmostEqual(returned_height, expected_heights[facility_type])
                        self.assertAlmostEqual(float(np.max(positions[:, 2])), returned_height)
                        self.assertAlmostEqual(float(np.min(positions[:, 2])), 0.15)
                        self.assertLessEqual(float(np.max(np.hypot(positions[:, 0], positions[:, 1]))),
                                            _facility_radius(facility_type) + 1e-9)
                        facility_meshes[facility_type] = (tuple(vertices), tuple(triangles))
                    self.assertEqual(len(set(facility_meshes.values())), 4)
                    self.assertEqual({item["properties"]["facility_type"] for item in facilities},
                                    set(expected_heights))
                    for item in facilities:
                        facility_type = item["properties"]["facility_type"]
                        self.assertAlmostEqual(item["properties"]["height_m"], expected_heights[facility_type])
                    for item in metadata:
                        geometry = shape(item["geometry"])
                        self.assertTrue(box(119.99, 30.99, 120.01, 31.01).covers(geometry))
                        if item["properties"]["category"] in {"tree", "facility"}:
                           self.assertEqual(geometry.geom_type, "Polygon")
                           self.assertGreaterEqual(len(geometry.exterior.coords), 5)
                    tileset = json.loads((output / "tileset.json").read_text())
                    root_region = tileset["root"]["boundingVolume"]["region"]
                    category_roots = tileset["root"]["children"]
                    leaves = [tile for category_root in category_roots for tile in category_root["children"]]
                    self.assertEqual(len(leaves), report["tiles"])
                    for category_root in category_roots:
                        self.assertTrue(all(tile["extras"]["category"] == category_root["extras"]["category"]
                                            for tile in category_root["children"]))
                    for child in leaves:
                        document, positions, normals, triangles, colors = read_mesh(output / child["content"]["uri"])
                        category = child["extras"]["category"]
                        if category == "green":
                            self.assertIn("images", document)
                            self.assertIn("textures", document)
                            textured = [primitive for primitive in document["meshes"][0]["primitives"]
                                        if "TEXCOORD_0" in primitive["attributes"]]
                            self.assertTrue(textured)
                            uv_index = textured[0]["attributes"]["TEXCOORD_0"]
                            uv = read_mesh(output / child["content"]["uri"])[0]["accessors"][uv_index]
                            self.assertEqual(uv["type"], "VEC2")
                            self.assertEqual(uv["count"], len(positions))
                            image = document["images"][0]
                            image_view = document["bufferViews"][image["bufferView"]]
                            self.assertEqual(image["mimeType"], "image/png")
                            self.assertGreaterEqual(image_view["byteLength"], 64)
                        elif category in {'water', 'waterway'}:
                            self.assertNotIn('images', document)
                            for primitive in document['meshes'][0]['primitives']:
                                attrs = primitive['attributes']
                                uv = document['accessors'][attrs['TEXCOORD_0']]
                                water = document['accessors'][attrs['_WATER']]
                                self.assertEqual((uv['type'], uv['count']), ('VEC2', len(positions)))
                                self.assertEqual((water['type'], water['count']), ('VEC3', len(positions)))
                                material = document['materials'][primitive['material']]
                                self.assertTrue(material['name'].startswith('water_'))
                                self.assertEqual(material.get('alphaMode', 'OPAQUE'), 'OPAQUE')
                        elif category == "tree":
                            self.assertIn("images", document)
                            self.assertIn("textures", document)
                            self.assertTrue(any("TEXCOORD_0" in primitive["attributes"]
                                                for primitive in document["meshes"][0]["primitives"]))
                        else:
                            self.assertNotIn("images", document)
                            self.assertNotIn("textures", document)
                        self.assertTrue(np.isfinite(positions).all())
                        self.assertTrue(np.isfinite(normals).all())
                        np.testing.assert_allclose(np.linalg.norm(normals, axis=1), 1, atol=1e-5)
                        self.assertTrue(((colors >= 0) & (colors <= 1)).all())
                        lon, lat, height = Transformer.from_crs(4978, 4979, always_xy=True).transform(*positions.T)
                        for region in (root_region, child["boundingVolume"]["region"]):
                           for values, lower, upper, tolerance in ((np.radians(lon), region[0], region[2], 1e-8),
                                                                   (np.radians(lat), region[1], region[3], 1e-8),
                                                                   (height, region[4], region[5], .005)):
                               self.assertGreaterEqual(float(np.min(values)), lower - tolerance)
                               self.assertLessEqual(float(np.max(values)), upper + tolerance)
                        edges_a = positions[triangles[:, 1]] - positions[triangles[:, 0]]
                        edges_b = positions[triangles[:, 2]] - positions[triangles[:, 0]]
                        face_normals = np.cross(edges_a, edges_b)
                        averaged = normals[triangles].mean(axis=1)
                        self.assertTrue((np.sum(face_normals * averaged, axis=1) > 0).all())
                        category = child["extras"]["category"]
                        if category == "facility":
                           self.assertGreaterEqual(len(np.unique(colors, axis=0)), 2)
                        if category == "road":
                           road_properties = [item["properties"] for item in metadata
                                              if item["properties"]["category"] == "road"]
                           self.assertTrue(road_properties)
                           expected_colors = [
                               ((np.asarray(ROAD_COLORS.get(properties.get("highway"), COLORS["road"])) + .055)
                                / 1.055) ** 2.4
                               for properties in road_properties
                           ]
                           self.assertTrue(expected_colors)
                           self.assertTrue(any(
                               np.any(np.all(np.isclose(colors, expected, atol=1e-7), axis=1))
                               for expected in expected_colors
                           ))
                        if category in {"tree", "facility"}:
                           self.assertGreater(float(np.ptp(height)), 1.8)

    def test_facility_silhouettes_colors_and_full_footprints(self):
        expected_heights = {"street_lamp": 6.0, "bus_stop": 3.35,
                            "bus_station": 4.22, "shelter": 3.08}
        for facility_type, height in expected_heights.items():
            with self.subTest(facility_type=facility_type):
                vertices, triangles, colors = [], [], []
                returned_height = _append_facility(vertices, triangles, 17, -23, facility_type, colors)
                positions = np.asarray(vertices)
                self.assertAlmostEqual(returned_height, height)
                self.assertAlmostEqual(positions[:, 2].max(), height)
                self.assertEqual(len(vertices), len(colors))
                self.assertGreaterEqual(len(set(colors)), 2)
                self.assertGreater(len(triangles), 100)
                footprint = shape({"type": "Point", "coordinates": [17, -23]}).buffer(
                    _facility_radius(facility_type))
                for px, py, _ in vertices:
                    self.assertTrue(footprint.buffer(1e-9).covers(
                        shape({"type": "Point", "coordinates": [px, py]})))
                if facility_type == "street_lamp":
                    self.assertGreater(np.ptp(positions[:, 0]), 1.0)
                if facility_type == "bus_stop":
                    self.assertGreater(np.ptp(positions[:, 0]), 1.0)
                if facility_type == "bus_station":
                    self.assertGreater(positions[:, 2].max(), 4.0)
                if facility_type == "shelter":
                    self.assertIn((0.92, 0.12, 0.07), colors)
                    self.assertIn((0.30, 0.72, 0.80), colors)

    def test_facility_footprint_avoids_boundary_and_buildings(self):
        tags = [{"highway": "street_lamp"}, {"highway": "bus_stop"},
                {"amenity": "bus_station"}, {"amenity": "shelter"}]
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            for index, (facility_type, facility_tags) in enumerate(zip(
                    ("street_lamp", "bus_stop", "bus_station", "shelter"), tags)):
                with self.subTest(facility_type=facility_type):
                    pbf = base / f"facility_{index}.osm.pbf"
                    with osmium.SimpleWriter(str(pbf)) as writer:
                        writer.add_node(osmium.osm.mutable.Node(id=1, location=(119.999, 30.999)))
                        writer.add_node(osmium.osm.mutable.Node(id=2, location=(120.001, 31.001)))
                        writer.add_node(osmium.osm.mutable.Node(id=3, location=(120, 31), tags=facility_tags))
                    project = Transformer.from_crs(4326,
                        "+proj=aeqd +lat_0=31 +lon_0=120 +datum=WGS84 +units=m", always_xy=True)
                    inverse = Transformer.from_crs(project.target_crs, 4326, always_xy=True)
                    radius = _facility_radius(facility_type)
                    west, _ = inverse.transform(-radius * 0.9, 0)
                    clipped = build_elements(pbf, base / f"clipped_{index}",
                                             box(west, 30.999, 120.001, 31.001))
                    self.assertEqual(clipped["features"], 0)
                    self.assertEqual(clipped["boundary_points_omitted"], 1)
                    west, _ = inverse.transform(radius * 0.9, 0)
                    building = box(west, 30.9999, 120.0001, 31.0001)
                    occluded = build_elements(pbf, base / f"occluded_{index}", building_footprints=[box(119.9992, 30.9992, 119.9993, 30.9993), building])
                    self.assertEqual(occluded["features"], 0)
                    self.assertEqual(occluded["building_occluded_points"], 1)
                    west, _ = inverse.transform(radius * 1.1, 0)
                    clear = build_elements(pbf, base / f"clear_{index}",
                                           building_footprints=[box(west, 30.9999, 120.0001, 31.0001),
                                                                box(119.9992, 30.9992, 119.9993, 30.9993)])
                    self.assertEqual(clear["category_counts"], {"facility": 1})

    def test_rail_and_extended_categories_clipping_and_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            pbf = base / "extended.osm.pbf"
            nodes, ways = [], []

            def node(x, y, tags=None):
                ident = len(nodes) + 1
                nodes.append(osmium.osm.mutable.Node(id=ident,
                    location=(120 + x / 100000, 31 + y / 100000), tags=tags or {}))
                return ident

            def way(coords, tags, closed=False):
                refs = [node(x, y) for x, y in coords]
                if closed:
                    refs.append(refs[0])
                ways.append(osmium.osm.mutable.Way(id=len(ways) + 1, nodes=refs, tags=tags))

            node(-200, -200)
            node(200, 200)
            node(0, 20, {"railway": "subway_entrance", "name": "Test entrance"})
            node(20, 20, {"railway": "station"})
            node(40, 20, {"leisure": "pitch", "sport": "basketball"})
            node(50, 20, {"amenity": "parking", "parking": "underground"})
            way([(-150, 0), (150, 0)], {"railway": "rail", "bridge": "yes", "layer": "2", "gauge": "1435"})
            way([(-100, -20), (100, -20)], {"railway": "subway", "tunnel": "yes"})
            way([(-30, 40), (30, 40)], {"railway": "platform"})
            way([(-30, 60), (30, 60), (30, 90), (-30, 90)], {"leisure": "pitch", "sport": "tennis"}, True)
            way([(-30, -90), (30, -90), (30, -60), (-30, -60)], {"amenity": "parking"}, True)
            with osmium.SimpleWriter(str(pbf)) as writer:
                for item in nodes:
                    writer.add_node(item)
                for item in ways:
                    writer.add_way(item)
            clip = box(119.999, 30.999, 120.001, 31.001)
            building = box(119.9999, 30.99998, 120.0001, 31.00002)
            for out_format in ("b3dm", "glb"):
                with self.subTest(out_format=out_format):
                    output = base / out_format
                    report = build_elements(pbf, output, clip, out_format=out_format,
                                            building_footprints=[box(119.9992, 30.9992, 119.9993, 30.9993), building])
                    self.assertEqual(report["category_counts"], {"transit": 3, "sport": 2, "rail": 2, "parking": 1})
                    self.assertEqual(report["underground_segments_omitted"], 1)
                    self.assertEqual(report["point_sport_models_estimated"], 1)
                    metadata = json.loads((output / "element_metadata.geojson").read_text())["features"]
                    rail = next(item for item in metadata if item["properties"]["category"] == "rail"
                                and item["properties"].get("bridge") == "yes")
                    self.assertEqual(rail["properties"]["railway"], "rail")
                    self.assertEqual(rail["properties"]["bridge"], "yes")
                    self.assertGreater(rail["properties"]["height_m"], 8.5)
                    subway = next(item for item in metadata
                                  if item["properties"]["category"] == "rail"
                                  and item["properties"].get("railway") == "subway")
                    self.assertLess(subway["properties"]["height_m"], 1.0)
                    for item in metadata:
                        self.assertTrue(clip.buffer(1e-8).covers(shape(item["geometry"])))
                        self.assertLess(shape(item["geometry"]).intersection(building).area, 1e-15)
                    elevated_vertices = 0
                    subway_vertices = 0
                    for tile in output.glob("rail_*." + out_format):
                        document, positions, _, triangles, colors = read_mesh(tile)
                        longitude, latitude, altitude = Transformer.from_crs(4978, 4979, always_xy=True).transform(*positions.T)
                        elevated_vertices += int(np.count_nonzero((altitude > 8.5) &
                            (np.abs(latitude - 31) < 0.00005)))
                        subway_vertices += int(np.count_nonzero((altitude < 1.0) &
                            (np.abs(latitude - 30.9998) < 0.00005)))
                        if altitude.max() > 8.5:
                            self.assertGreater(len(triangles), 100)
                            self.assertGreater(len(np.unique(colors, axis=0)), 3)
                            self.assertLess(altitude.min(), 0.3)
                            sleeper_color = ((np.array((0.29, 0.21, 0.15)) + 0.055) / 1.055) ** 2.4
                            self.assertTrue(np.any(np.all(np.isclose(colors[:, :3], sleeper_color, atol=1e-7), axis=1)))
                        else:
                            self.assertGreater(len(triangles), 0)
                            self.assertLess(altitude.max(), 1.0)
                            self.assertEqual(len(np.unique(colors, axis=0)), 2)
                            expected_colors = [((np.array(color) + 0.055) / 1.055) ** 2.4
                                               for color in ((85 / 255, 85 / 255, 1.0),
                                                             (0.48, 0.72, 1.0))]
                            for expected_color in expected_colors:
                                self.assertTrue(np.any(np.all(np.isclose(
                                    colors[:, :3], expected_color, atol=1e-7), axis=1)))
                            if out_format == "glb":
                                alphas = sorted(material.get("pbrMetallicRoughness", {}).get(
                                    "baseColorFactor", [1, 1, 1, 1])[3]
                                                for material in document["materials"])
                                self.assertIn(0.16, alphas)
                                self.assertIn("BLEND", {material.get("alphaMode", "OPAQUE")
                                                         for material in document["materials"]})
                        self.assertTrue(np.all((longitude >= 119.999 - 1e-8) & (longitude <= 120.001 + 1e-8)))
                        self.assertTrue(np.all((latitude >= 30.999 - 1e-8) & (latitude <= 31.001 + 1e-8)))
                        self.assertFalse(any(building.buffer(-1e-8).contains(shape({"type": "Point", "coordinates": [x, y]}))
                                             for x, y in zip(longitude, latitude)))
                    self.assertGreater(elevated_vertices, 20)
                    self.assertGreater(subway_vertices, 20)

    def test_bridge_approaches_propagate_across_short_road_segments(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            pbf = base / "bridge_approaches.osm.pbf"
            nodes = []
            ways = []
            project = Transformer.from_crs(4326,
                "+proj=aeqd +lat_0=31 +lon_0=120 +datum=WGS84 +units=m", always_xy=True)
            inverse = Transformer.from_crs(project.target_crs, 4326, always_xy=True)
            node_ids = {}

            def node(x, y):
                key = (x, y)
                if key not in node_ids:
                    lon, lat = inverse.transform(x, y)
                    ident = len(nodes) + 1
                    nodes.append(osmium.osm.mutable.Node(id=ident, location=(lon, lat)))
                    node_ids[key] = ident
                return node_ids[key]

            def way(points, tags):
                ways.append(osmium.osm.mutable.Way(
                    id=len(ways) + 1, nodes=[node(*point) for point in points], tags=tags))

            bridge = {"highway": "primary", "bridge": "yes", "layer": "2"}
            ground = {"highway": "residential"}
            way([(-20, 0), (0, 0)], bridge)
            way([(0, 0), (20, 0)], bridge)
            for side in (-1, 1):
                for distance in range(20, 260, 15):
                    way([(side * distance, 0), (side * (distance + 15), 0)], ground)
            with osmium.SimpleWriter(str(pbf)) as writer:
                for item in nodes:
                    writer.add_node(item)
                for item in ways:
                    writer.add_way(item)

            output = base / "elements"
            report = build_elements(pbf, output, box(119.99, 30.99, 120.01, 31.01))
            self.assertEqual(report["category_counts"]["road"], 34)
            metadata = json.loads((output / "element_metadata.geojson").read_text())["features"]
            bridge_metadata = [item for item in metadata
                               if item["properties"].get("bridge") == "yes"]
            self.assertEqual(len(bridge_metadata), 2)
            bridge_heights = [item["properties"]["height_m"] for item in bridge_metadata]
            self.assertAlmostEqual(bridge_heights[0], bridge_heights[1], delta=0.01)

            deck = read_road_surfaces(output, project, "primary")
            approaches = read_road_surfaces(output, project, "residential")
            self.assertGreater(len(deck), 0)
            self.assertGreater(len(approaches), 100)
            self.assertLess(float(np.ptp(deck[:, 2])), 0.005)
            deck_height = float(np.mean(deck[:, 2]))
            self.assertGreater(deck_height, 8.0)
            for side in (-1, 1):
                previous_height = deck_height
                for distance in range(20, 261, 15):
                    nearby = approaches[np.abs(approaches[:, 0] - side * distance) < 0.02, 2]
                    self.assertGreater(len(nearby), 0)
                    self.assertLess(float(np.ptp(nearby)), 0.005)
                    height = float(np.mean(nearby))
                    self.assertLessEqual(height, previous_height + 0.005)
                    if distance == 20:
                        self.assertAlmostEqual(height, deck_height, delta=0.005)
                    previous_height = height
                self.assertLess(previous_height, 0.2)

    def test_two_bridges_with_different_heights_joined_by_short_road(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            pbf = base / "unequal_bridges.osm.pbf"
            nodes = []
            ways = []
            project = Transformer.from_crs(4326,
                "+proj=aeqd +lat_0=31 +lon_0=120 +datum=WGS84 +units=m", always_xy=True)
            inverse = Transformer.from_crs(project.target_crs, 4326, always_xy=True)
            node_ids = {}

            def node(x):
                if x not in node_ids:
                    lon, lat = inverse.transform(x, 0)
                    ident = len(nodes) + 1
                    nodes.append(osmium.osm.mutable.Node(id=ident, location=(lon, lat)))
                    node_ids[x] = ident
                return node_ids[x]

            def way(points, tags):
                ways.append(osmium.osm.mutable.Way(
                    id=len(ways) + 1, nodes=[node(point) for point in points], tags=tags))

            way([-30, -10], {"highway": "primary", "bridge": "yes", "layer": "1"})
            way([10, 30], {"highway": "primary", "bridge": "yes", "layer": "2"})
            way([-10, 0], {"highway": "residential"})
            way([0, 10], {"highway": "residential"})
            with osmium.SimpleWriter(str(pbf)) as writer:
                for item in nodes:
                    writer.add_node(item)
                for item in ways:
                    writer.add_way(item)

            output = base / "elements"
            report = build_elements(pbf, output, box(119.99, 30.99, 120.01, 31.01))
            self.assertEqual(report["category_counts"]["road"], 4)
            metadata = json.loads((output / "element_metadata.geojson").read_text())["features"]
            bridges = sorted((item for item in metadata if item["properties"].get("bridge") == "yes"),
                             key=lambda item: item["properties"]["layer"])
            self.assertEqual(len(bridges), 2)
            self.assertLess(bridges[0]["properties"]["height_m"],
                            bridges[1]["properties"]["height_m"])
            deck = read_road_surfaces(output, project, "primary")
            approaches = read_road_surfaces(output, project, "residential")
            endpoint_heights = []
            for endpoint in (-10, 10):
                bridge_end = deck[np.abs(deck[:, 0] - endpoint) < 0.02, 2]
                approach_end = approaches[np.abs(approaches[:, 0] - endpoint) < 0.02, 2]
                self.assertGreater(len(bridge_end), 0)
                self.assertGreater(len(approach_end), 0)
                self.assertLess(float(np.ptp(approach_end)), 0.005)
                self.assertAlmostEqual(float(np.mean(approach_end)),
                                       float(np.mean(bridge_end)), delta=0.005)
                endpoint_heights.append(float(np.mean(bridge_end)))
            shared_end = approaches[np.abs(approaches[:, 0]) < 0.02, 2]
            self.assertGreaterEqual(len(shared_end), 4)
            self.assertLess(float(np.ptp(shared_end)), 0.005)
            self.assertGreater(float(np.mean(shared_end)), endpoint_heights[0])
            self.assertLess(float(np.mean(shared_end)), endpoint_heights[1])

    def test_no_clip_and_empty_input(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            pbf = base / "input.osm.pbf"
            sample_pbf(pbf)
            report = build_elements(pbf, base / "elements")
            metadata = json.loads((base / "elements" / "element_metadata.geojson").read_text())["features"]
            self.assertEqual(report["features"], len(metadata))
            self.assertEqual(report["category_counts"]["road"], 2)
            self.assertEqual(report["category_counts"]["green"], 1)
            self.assertEqual(report["category_counts"]["water"], 1)
            self.assertEqual(report["category_counts"]["facility"], 4)
            self.assertEqual(report["category_counts"]["tree"],
                             1 + report["plant_type_counts"].get("shrub", 0)
                             + report["plant_type_counts"].get("flowers", 0))
            self.assertIn("lon_0=120", report["crs"])
            empty = base / "empty.osm.pbf"
            sample_pbf(empty, elements=False)
            report = build_elements(empty, base / "empty")
            self.assertEqual(report["tiles"], 0)
            self.assertFalse((base / "empty" / "tileset.json").exists())

    def test_scene_build_combined_elements_only_and_buildings_only(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            for name, elements, building in (("combined", True, True), ("elements", True, False), ("buildings", False, True)):
                with self.subTest(name=name):
                    pbf = base / (name + ".osm.pbf")
                    sample_pbf(pbf, elements, building, large_water=True)
                    output = base / name
                    report = scene.build(pbf, output, tile_size=10000, building_style="white", workers=1)
                    from scene_run import LOG_NAME
                    entries = [json.loads(line) for line in
                               (output / LOG_NAME).read_text(encoding="utf-8").splitlines()]
                    durations = {entry["stage"] + "_seconds": entry["duration_seconds"]
                                 for entry in entries if entry["event"] == "phase_timing"}
                    self.assertTrue(durations)
                    for name, duration in durations.items():
                        self.assertEqual(duration, report["elements"][name])
                    self.assertTrue((output / "tileset.json").is_file())
                    self.assertEqual((output / "elements" / "tileset.json").is_file(), elements)
                    self.assertEqual(report["lod"]["mode"], "water_only" if elements else "detail_only")
                    self.assertTrue((output / report["lod"]["uri"]).is_file())
                    self.assertEqual((output / "tileset.water-lod.json").is_file(), elements)
                    manifest = json.loads((output / "osm_scene_manifest.json").read_text())
                    self.assertTrue(manifest)


    def test_subway_symbols_preserve_rail_sleepers_and_entrance_colors(self):
        from osm_scene_elements import _append_rail

        line = LineString([(0, 0), (10, 0), (20, 5)])
        footprint = line.buffer(2, cap_style="flat")
        meshes = {}
        for railway in ("subway", "rail"):
            vertices, triangles, colors = [], [], []
            top = _append_rail(vertices, triangles, line, footprint, 0.16,
                               {"railway": railway}, colors)
            self.assertEqual(len(vertices), len(colors))
            self.assertGreater(len(triangles), 0)
            self.assertAlmostEqual(np.asarray(vertices)[:, 2].max(), top)
            meshes[railway] = (vertices, triangles, colors)
        subway_vertices, subway_triangles, subway_colors = meshes["subway"]
        self.assertEqual(set(subway_colors), {(85 / 255, 85 / 255, 1.0), (0.48, 0.72, 1.0)})
        road_vertices, road_triangles, road_colors = [], [], []
        _append_road(road_vertices, road_triangles, line, footprint, 0.025,
                     {"highway": "residential"}, road_colors)
        road_top = max(vertex[2] for vertex in road_vertices)
        self.assertGreater(min(vertex[2] for vertex in subway_vertices), 0)
        self.assertLess(max(vertex[2] for vertex in subway_vertices), road_top)
        from osm_scene_elements import _append_subway_station
        station_vertices, station_triangles, station_colors = [], [], []
        point_station = Point(0, 0)
        _append_subway_station(station_vertices, station_triangles, point_station,
                               station_colors)
        self.assertEqual(station_vertices, [])
        self.assertEqual(station_triangles, [])
        self.assertEqual(station_colors, [])

        footprint = box(-20, -8, 20, 8)
        road = box(-2, -10, 2, 10)
        station_vertices, station_triangles, station_colors = [], [], []
        _append_subway_station(station_vertices, station_triangles, footprint,
                               station_colors, [road])
        self.assertAlmostEqual(max(vertex[2] for vertex in station_vertices), 0.195)
        self.assertGreater(max(vertex[2] for vertex in station_vertices), 0)
        self.assertEqual(len(station_vertices), len(station_colors))
        self.assertGreater(len(station_triangles), 0)
        station_top = [vertex for vertex in station_vertices if abs(vertex[2] - 0.18) < 1e-9]
        self.assertGreater(len(station_top), 0)
        self.assertIn((0.52, 0.86, 1.0), station_colors)
        from shapely.ops import unary_union
        clipped_station = footprint.difference(road)
        self.assertEqual(clipped_station.intersection(road).area, 0)
        self.assertEqual(footprint.area, 640)

        blocked_station = []
        blocked_triangles = []
        blocked_colors = []
        _append_subway_station(blocked_station, blocked_triangles, footprint,
                               blocked_colors, [road], [box(-12, -8, -8, 8)])
        self.assertAlmostEqual(max(vertex[0] for vertex in blocked_station
                                   if abs(vertex[2] - 0.18) < 1e-9), 20.0)
        self.assertEqual(len(blocked_station), len(blocked_colors))
        self.assertLess(len(subway_triangles), len(meshes["rail"][1]))
        self.assertIn((0.29, 0.21, 0.15), meshes["rail"][2])
        self.assertIn((0.73, 0.77, 0.80), meshes["rail"][2])

        for facility_type in ("subway_entrance", "station", "platform", "parking"):
            vertices, triangles, colors = [], [], []
            _append_facility(vertices, triangles, 0, 0, facility_type, colors)
            if facility_type == "subway_entrance":
                self.assertIn((0.95, 0.48, 0.08), colors)
                self.assertNotIn((0.02, 0.35, 0.92), colors)
                self.assertNotIn((0.30, 0.72, 0.80), colors)
            else:
                self.assertIn((0.02, 0.35, 0.92), colors)


if __name__ == "__main__":
    unittest.main()

