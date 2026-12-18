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
from osm_scene_elements import COLORS, ROAD_COLORS, _append_facility, _append_road, _facility_radius, _height, build_elements


def sample_pbf(path, elements=True, building=False):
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
        outer = way([(5, 5), (10, 5), (10, 10), (5, 10)], {"natural": "water"}, True)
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
        width = {"SCALAR": 1, "VEC3": 3}[item["type"]]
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


class OSMElementsTests(unittest.TestCase):
    def test_subway_station_depth_and_surface_entrance(self):
        for tags in ({"railway": "station", "station": "subway"},
                     {"railway": "station", "layer": "-1"},
                     {"building": "underground"}):
            with self.subTest(tags=tags):
                self.assertIsNone(_height(tags, Counter()))
        self.assertIsNotNone(_height({"railway": "subway_entrance", "layer": "-1"},
                                    Counter()))
        self.assertIsNotNone(_height({"railway": "station", "station": "subway",
                                      "location": "overground"}, Counter()))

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

    def test_positive_layer_requires_explicit_elevation(self):
        stats = {}
        self.assertEqual(_height({"landuse": "grass", "layer": "2"}, stats), 0.15)
        self.assertEqual(stats.get("bridge_height_estimates", 0), 0)
        self.assertEqual(_height({"highway": "residential", "layer": "1"}, stats), 0.15)
        self.assertEqual(_height({"highway": "primary", "bridge": "yes", "layer": "2"}, stats), 8.0)
        self.assertEqual(_height({"highway": "footway", "bridge": "boardwalk"}, stats), 0.35)

    def test_real_pbf_geometry_metadata_and_both_formats(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            pbf = base / "input.osm.pbf"
            sample_pbf(pbf)
            for out_format in ("b3dm", "glb"):
                with self.subTest(out_format=out_format):
                    output = base / out_format
                    report = build_elements(pbf, output, box(-180, -90, 180, 90), out_format=out_format)
                    self.assertEqual(report["category_counts"], {"road": 2, "green": 1, "water": 1, "tree": 1, "facility": 4})
                    self.assertEqual(report["below_ground_layer_segments_omitted"], 1)
                    self.assertEqual(report["underground_segments_omitted"], 1)
                    self.assertGreater(report["estimated_bridge_heights"], 0)
                    metadata = json.loads((output / "element_metadata.geojson").read_text())["features"]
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
                    for child in tileset["root"]["children"]:
                        document, positions, normals, triangles, colors = read_mesh(output / child["content"]["uri"])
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
                           self.assertGreater(float(np.ptp(height)), 2)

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
                    occluded = build_elements(pbf, base / f"occluded_{index}", building_footprints=[building])
                    self.assertEqual(occluded["features"], 0)
                    self.assertEqual(occluded["building_occluded_points"], 1)
                    west, _ = inverse.transform(radius * 1.1, 0)
                    clear = build_elements(pbf, base / f"clear_{index}",
                                           building_footprints=[box(west, 30.9999, 120.0001, 31.0001)])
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
                                            building_footprints=[building])
                    self.assertEqual(report["category_counts"], {"transit": 3, "sport": 2, "rail": 1, "parking": 1})
                    self.assertEqual(report["underground_segments_omitted"], 2)
                    self.assertEqual(report["point_sport_models_estimated"], 1)
                    metadata = json.loads((output / "element_metadata.geojson").read_text())["features"]
                    rail = next(item for item in metadata if item["properties"]["category"] == "rail")
                    self.assertEqual(rail["properties"]["railway"], "rail")
                    self.assertEqual(rail["properties"]["bridge"], "yes")
                    self.assertGreater(rail["properties"]["height_m"], 8.5)
                    for item in metadata:
                        self.assertTrue(clip.buffer(1e-8).covers(shape(item["geometry"])))
                        self.assertLess(shape(item["geometry"]).intersection(building).area, 1e-15)
                    for tile in output.glob("rail_*." + out_format):
                        _, positions, _, triangles, colors = read_mesh(tile)
                        self.assertGreater(len(triangles), 100)
                        self.assertGreater(len(np.unique(colors, axis=0)), 3)
                        longitude, latitude, altitude = Transformer.from_crs(4978, 4979, always_xy=True).transform(*positions.T)
                        self.assertGreater(altitude.max(), 8.5)
                        self.assertLess(altitude.min(), 0.3)
                        self.assertTrue(np.all((longitude >= 119.999 - 1e-8) & (longitude <= 120.001 + 1e-8)))
                        self.assertTrue(np.all((latitude >= 30.999 - 1e-8) & (latitude <= 31.001 + 1e-8)))
                        self.assertFalse(any(building.buffer(-1e-8).contains(shape({"type": "Point", "coordinates": [x, y]}))
                                             for x, y in zip(longitude, latitude)))

    def test_no_clip_and_empty_input(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            pbf = base / "input.osm.pbf"
            sample_pbf(pbf)
            report = build_elements(pbf, base / "elements")
            self.assertEqual(report["features"], 9)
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
                    sample_pbf(pbf, elements, building)
                    output = base / name
                    scene.build(pbf, output, tile_size=10000, building_style="white", workers=1)
                    self.assertTrue((output / "tileset.json").is_file())
                    self.assertEqual((output / "elements" / "tileset.json").is_file(), elements)
                    manifest = json.loads((output / "osm_scene_manifest.json").read_text())
                    self.assertTrue(manifest)


if __name__ == "__main__":
    unittest.main()

