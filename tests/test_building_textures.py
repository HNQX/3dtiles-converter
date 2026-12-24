"""Regression coverage for embedded procedural building materials."""
import json
import struct
import tempfile
import unittest
from unittest import mock
import zlib
from pathlib import Path

import numpy as np
import shapefile

import shp_tiles


def read_content(path):
    data = Path(path).read_bytes()
    table = None
    if data[:4] == b"b3dm":
        _, _, ft, fb, bt, bb = struct.unpack_from("<6I", data, 4)
        table = json.loads(data[28 + ft + fb:28 + ft + fb + bt])
        data = data[28 + ft + fb + bt + bb:]
    size = struct.unpack_from("<I", data, 12)[0]
    gltf = json.loads(data[20:20 + size])
    binary_size = struct.unpack_from("<I", data, 20 + size)[0]
    return gltf, data[28 + size:28 + size + binary_size], table


def accessor(gltf, binary, index):
    item = gltf["accessors"][index]
    view = gltf["bufferViews"][item["bufferView"]]
    dtype = {5126: "<f4", 5125: "<u4"}[item["componentType"]]
    width = {"VEC3": 3, "VEC2": 2, "SCALAR": 1}[item["type"]]
    return np.frombuffer(binary, dtype=dtype, count=item["count"] * width,
                         offset=view.get("byteOffset", 0) + item.get("byteOffset", 0)).reshape(-1, width)


def square(x, y, size=0.0002):
    return [(x, y), (x + size, y), (x + size, y + size), (x, y + size), (x, y)]


class BuildingTextureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "buildings.shp"
        self.rings = [square(112, 38), square(112.001, 38)]
        writer = shapefile.Writer(str(self.source))
        writer.field("Height", "N", decimal=3)
        for ring, height in zip(self.rings, (12.8, 20.0)):
            writer.poly([ring])
            writer.record(height)
        writer.close()

    def build(self, fmt, name, **kwargs):
        out = self.root / name
        shp_tiles.build(str(self.source), str(out), out_format=fmt, tile_size=1000, **kwargs)
        tileset = json.loads((out / "tileset.json").read_text())
        return [read_content(out / child["content"]["uri"]) for child in tileset["root"]["children"]]

    def test_both_formats_embed_materials_and_keep_feature_heights(self):
        for fmt in ("glb", "b3dm"):
            for style in ("textured", "civic", "fresh"):
                with self.subTest(fmt=fmt, style=style):
                    observed_heights = []
                    for gltf, binary, table in self.build(fmt, fmt + "_" + style, building_style=style):
                        self.assertEqual(len(gltf["materials"]), 2)
                        self.assertEqual(len(gltf["images"]), 2)
                        self.assertEqual(gltf["samplers"][0]["wrapS"], 10497)
                        for image in gltf["images"]:
                            view = gltf["bufferViews"][image["bufferView"]]
                            png = binary[view["byteOffset"]:view["byteOffset"] + view["byteLength"]]
                            self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
                            self.assertEqual(struct.unpack_from(">2I", png, 16), (64, 64))
                            offset, compressed = 8, b""
                            while offset < len(png):
                                length = struct.unpack_from(">I", png, offset)[0]
                                if png[offset + 4:offset + 8] == b"IDAT":
                                    compressed += png[offset + 8:offset + 8 + length]
                                offset += length + 12
                            self.assertEqual(len(zlib.decompress(compressed)), 64 * (64 * 3 + 1))
                        primitives = gltf["meshes"][0]["primitives"]
                        self.assertEqual(len(primitives), 2)
                        attrs = primitives[0]["attributes"]
                        positions = accessor(gltf, binary, attrs["POSITION"])
                        normals = accessor(gltf, binary, attrs["NORMAL"])
                        uv = accessor(gltf, binary, attrs["TEXCOORD_0"])
                        colors = accessor(gltf, binary, attrs["COLOR_0"])
                        ids = accessor(gltf, binary, attrs["_FEATURE_ID_0" if fmt == "glb" else "_BATCHID"]).ravel()
                        self.assertEqual(len(positions), len(uv))
                        self.assertTrue(np.isfinite(uv).all())
                        self.assertTrue(((colors >= 0) & (colors <= 1)).all())
                        np.testing.assert_allclose(np.linalg.norm(normals, axis=1), 1, atol=1e-6)
                        for primitive in primitives:
                            triangles = accessor(gltf, binary, primitive["indices"]).reshape(-1, 3)
                            self.assertTrue((ids[triangles] == ids[triangles[:, :1]]).all())
                            for triangle in triangles:
                                normal = np.cross(positions[triangle[1]] - positions[triangle[0]],
                                                  positions[triangle[2]] - positions[triangle[0]])
                                normal /= np.linalg.norm(normal)
                                np.testing.assert_allclose(normals[triangle], np.tile(normal, (3, 1)), atol=1e-5)
                            if primitive["material"] == 0:
                                for triangle in triangles:
                                    values = uv[triangle, 1]
                                    self.assertAlmostEqual(float(values.min()), 0)
                                    self.assertIn(round(float(values.max()), 3), (4.0, 6.25))
                            else:
                                self.assertGreater(float(np.ptp(uv[triangles, 0])), 1.0)
                        if fmt == "b3dm":
                            observed_heights.extend(table["height"])
                        else:
                            metadata = gltf["extensions"]["EXT_structural_metadata"]["propertyTables"][0]
                            view = gltf["bufferViews"][metadata["properties"]["height"]["values"]]
                            observed_heights.extend(np.frombuffer(binary, dtype="<f4", count=metadata["count"],
                                                                  offset=view["byteOffset"]))
                            self.assertTrue(all("EXT_mesh_features" in p["extensions"] for p in primitives))

                    np.testing.assert_allclose(sorted(observed_heights), [12.8, 20.0])

    def test_cesium_axis_conversion_preserves_ecef_geometry(self):
        # Simulate the standard glTF Y-up -> tile Z-up conversion in Cesium.
        def tile_coordinates(values):
            return values[:, [0, 2, 1]] * np.array([1, -1, 1])

        expected = np.concatenate([
            shp_tiles.ecef(np.array(ring)[:, 0], np.array(ring)[:, 1], altitude)
            for ring, height in zip(self.rings, (12.8, 20.0))
            for altitude in (0.0, height)
        ])
        for fmt in ("glb", "b3dm"):
            for style in ("white", "textured", "civic", "fresh", "neon"):
                with self.subTest(fmt=fmt, style=style):
                    name = "axes_" + fmt + "_" + style
                    self.build(fmt, name, building_style=style)
                    out = self.root / name
                    tileset = json.loads((out / "tileset.json").read_text())
                    seen = []
                    for child in tileset["root"]["children"]:
                        path = out / child["content"]["uri"]
                        gltf, binary, _ = read_content(path)
                        attrs = gltf["meshes"][0]["primitives"][0]["attributes"]
                        positions = accessor(gltf, binary, attrs["POSITION"])
                        if fmt == "b3dm":
                            data = path.read_bytes()
                            feature_length = struct.unpack_from("<I", data, 12)[0]
                            center = np.array(json.loads(data[28:28 + feature_length])["RTC_CENTER"])
                            world = tile_coordinates(positions) + center
                        else:
                            center = np.array(gltf["nodes"][0]["translation"])
                            world = tile_coordinates(positions.astype(np.float64) + center)
                        distances = np.linalg.norm(world[:, None, :] - expected[None, :, :], axis=2)
                        self.assertLess(float(distances.min(axis=1).max()), 0.0001)
                        seen.extend(world)
                        box = np.array(child["boundingVolume"]["box"])
                        self.assertTrue((np.abs(world - box[:3]) <= np.abs(box[3:].reshape(3, 3)).sum(axis=0) + 0.0001).all())
                        if style != "white":
                            normals = tile_coordinates(accessor(gltf, binary, attrs["NORMAL"]))
                            roof = gltf["meshes"][0]["primitives"][1]
                            ids = accessor(gltf, binary, roof["indices"]).ravel()
                            up = world[ids] / np.linalg.norm(world[ids], axis=1)[:, None]
                            self.assertTrue((np.sum(normals[ids] * up, axis=1) > 0.99).all())
                    distances = np.linalg.norm(expected[:, None, :] - np.array(seen)[None, :, :], axis=2)
                    self.assertLess(float(distances.min(axis=1).max()), 0.0001)

    def test_wall_triangle_pairs_share_uvs_and_metre_scale(self):
        for fmt in ("glb", "b3dm"):
            for gltf, binary, _ in self.build(fmt, "wall_uv_" + fmt, building_style="textured"):
                wall = gltf["meshes"][0]["primitives"][0]
                positions = accessor(gltf, binary, wall["attributes"]["POSITION"])
                uv = accessor(gltf, binary, wall["attributes"]["TEXCOORD_0"])
                triangles = accessor(gltf, binary, wall["indices"]).reshape(-1, 3)
                for first, second in zip(triangles[::2], triangles[1::2]):
                    for left, right in ((first[0], second[0]), (first[2], second[1])):
                        np.testing.assert_array_equal(positions[left], positions[right])
                        np.testing.assert_array_equal(uv[left], uv[right])
                    width = np.linalg.norm(positions[first[1]] - positions[first[0]])
                    self.assertAlmostEqual(float(uv[first[1], 0] - uv[first[0], 0]), float(width / 3), places=4)
                    np.testing.assert_allclose(uv[first[1], 0], uv[first[2], 0], atol=1e-6)
                    np.testing.assert_allclose(uv[second[0], 0], uv[second[2], 0], atol=1e-6)

    def test_white_is_default(self):
        for fmt in ("glb", "b3dm"):
            for gltf, _, _ in self.build(fmt, "white_" + fmt):
                self.assertNotIn("images", gltf)
                self.assertNotIn("TEXCOORD_0", gltf["meshes"][0]["primitives"][0]["attributes"])
                self.assertEqual(len(gltf["materials"]), 1)

    def test_white_buildings_keep_hard_wall_and_roof_edges(self):
        for fmt in ("glb", "b3dm"):
            with self.subTest(fmt=fmt):
                feature_count = 0
                for gltf, binary, _ in self.build(fmt, "hard_edges_" + fmt, workers=1):
                    primitive, = gltf["meshes"][0]["primitives"]
                    attrs = primitive["attributes"]
                    positions = accessor(gltf, binary, attrs["POSITION"])
                    normals = accessor(gltf, binary, attrs["NORMAL"])
                    ids = accessor(gltf, binary, attrs["_FEATURE_ID_0" if fmt == "glb" else "_BATCHID"]).ravel()
                    triangles = accessor(gltf, binary, primitive["indices"]).reshape(-1, 3)
                    np.testing.assert_allclose(np.linalg.norm(normals, axis=1), 1, atol=1e-6)
                    self.assertTrue((ids[triangles] == ids[triangles[:, :1]]).all())

                    for feature in np.unique(ids):
                        feature_count += 1
                        walls_and_roof = triangles[ids[triangles[:, 0]] == feature]
                        self.assertEqual(len(walls_and_roof), 10)
                        walls, roof = walls_and_roof[:8].reshape(4, 2, 3), walls_and_roof[8:]
                        wall_vertices, roof_vertices = np.unique(walls), np.unique(roof)
                        self.assertEqual(len(wall_vertices), 16)
                        self.assertEqual(len(roof_vertices), 4)
                        self.assertFalse(np.intersect1d(wall_vertices, roof_vertices).size)

                        for i, wall in enumerate(walls):
                            vertices = np.unique(wall)
                            self.assertEqual(len(vertices), 4)
                            np.testing.assert_array_equal(normals[vertices], np.broadcast_to(normals[vertices[0]], (4, 3)))
                            nxt = walls[(i + 1) % 4]
                            np.testing.assert_array_equal(positions[wall[0, 2]], positions[nxt[1, 2]])
                            self.assertLess(abs(np.dot(normals[wall[0, 2]], normals[nxt[1, 2]])), 1e-4)
                        for vertex in roof_vertices:
                            top = wall_vertices[np.all(positions[wall_vertices] == positions[vertex], axis=1)]
                            self.assertEqual(len(top), 2)
                            np.testing.assert_allclose(normals[top] @ normals[vertex], 0, atol=1e-4)

                        points = positions[walls_and_roof]
                        outward = np.cross(points[:, 1] - points[:, 0], points[:, 2] - points[:, 0])
                        outward /= np.linalg.norm(outward, axis=1, keepdims=True)
                        self.assertTrue(((normals[walls_and_roof] * outward[:, None, :]).sum(axis=2) > 0.9999).all())
                self.assertEqual(feature_count, 2)

    def test_variation_is_stable_across_filtered_builds(self):
        def feature_colors(contents):
            result = []
            for gltf, binary, _ in contents:
                attrs = gltf["meshes"][0]["primitives"][0]["attributes"]
                ids = accessor(gltf, binary, attrs["_FEATURE_ID_0"]).ravel()
                colors = accessor(gltf, binary, attrs["COLOR_0"])
                result.extend(np.unique(colors[ids == 0], axis=0))
            return np.unique(result, axis=0)
        for style in ("textured", "civic", "fresh", "neon"):
            with self.subTest(style=style):
                full = self.build("glb", "full_" + style, building_style=style)
                filtered = self.build(
                    "glb", "filtered_" + style, building_style=style,
                    bbox=(111.9999, 37.9999, 112.0003, 38.0003))
                for color in feature_colors(filtered):
                    self.assertTrue(any(np.array_equal(color, other)
                                        for other in feature_colors(full)))
        ring = self.rings[0][:-1]
        self.assertEqual(shp_tiles._building_seed([ring]), shp_tiles._building_seed([ring[2:] + ring[:2]]))
        self.assertEqual(shp_tiles._building_seed([ring]), shp_tiles._building_seed([ring[::-1]]))
        self.assertNotEqual(shp_tiles._building_seed([ring]), shp_tiles._building_seed([self.rings[1]]))

    def test_invalid_style_fails_before_reading(self):
        with self.assertRaisesRegex(ValueError, "building_style"):
            shp_tiles.build("missing.shp", str(self.root), building_style="unknown")

    def test_neon_emissive_texture_is_embedded_in_both_formats(self):
        for fmt in ("glb", "b3dm"):
            with self.subTest(fmt=fmt):
                for gltf, binary, _ in self.build(fmt, "neon_" + fmt, building_style="neon"):
                    self.assertEqual(len(gltf["images"]), 3)
                    wall_material = gltf["materials"][0]
                    self.assertEqual(wall_material["emissiveTexture"], {"index": 2})
                    self.assertEqual(wall_material["emissiveFactor"], [1.0, 1.0, 1.0])
                    image = gltf["images"][2]
                    view = gltf["bufferViews"][image["bufferView"]]
                    png = binary[view["byteOffset"]:view["byteOffset"] + view["byteLength"]]
                    self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
                    self.assertEqual(struct.unpack_from(">2I", png, 16), (64, 64))

    def test_ice_transparency_and_true_contours_with_holes_and_multipart(self):
        concave = [(112, 38), (112.0006, 38), (112.0006, 38.0002),
                   (112.0004, 38.0002), (112.0004, 38.0006),
                   (112, 38.0006), (112, 38)]
        hole = square(112.0001, 38.0001, 0.0001)
        detached = square(112.001, 38, 0.0002)
        self.source = self.root / "ice_contours.shp"
        writer = shapefile.Writer(str(self.source))
        writer.field("Height", "N", decimal=3)
        writer.poly([concave, hole, detached])
        writer.record(12.8)
        writer.close()
        for fmt in ("glb", "b3dm"):
            with self.subTest(fmt=fmt):
                for gltf, binary, table in self.build(fmt, "ice_" + fmt, building_style="ice"):
                    wall, roof, line = gltf["meshes"][0]["primitives"]
                    self.assertEqual(line["mode"], 1)
                    self.assertEqual(gltf["materials"][wall["material"]]["alphaMode"], "BLEND")
                    self.assertEqual(gltf["materials"][roof["material"]]["alphaMode"], "OPAQUE")
                    self.assertNotIn("emissiveTexture", gltf["materials"][roof["material"]])
                    self.assertEqual(len(gltf["images"]), 3)
                    attrs = line["attributes"]
                    feature_attribute = "_FEATURE_ID_0" if fmt == "glb" else "_BATCHID"
                    self.assertEqual(set(attrs), {"POSITION", feature_attribute})
                    positions = accessor(gltf, binary, attrs["POSITION"])
                    lines = accessor(gltf, binary, line["indices"]).reshape(-1, 2)
                    self.assertEqual(len(lines), 28)  # 14 roof edges and 14 vertical corners.
                    self.assertLess(int(lines.max()), len(positions))
                    self.assertTrue((accessor(gltf, binary, attrs[feature_attribute]) == 0).all())
                    def edge_key(a, b):
                        return tuple(sorted((tuple(positions[a]), tuple(positions[b]))))
                    actual = {edge_key(a, b) for a, b in lines}
                    self.assertEqual(len(actual), 28)
                    wall_triangles = accessor(gltf, binary, wall["indices"]).reshape(-1, 3)
                    expected = set()
                    for second in wall_triangles[1::2]:
                        expected.add(edge_key(second[1], second[2]))
                        expected.add(edge_key(second[0], second[2]))
                    self.assertEqual(actual, expected)
                    line_material = gltf["materials"][line["material"]]
                    self.assertNotIn("baseColorTexture", line_material["pbrMetallicRoughness"])
                    self.assertEqual(line_material["emissiveFactor"], [0.45, 0.78, 1.0])
                    if fmt == "glb":
                        self.assertEqual(line["extensions"], wall["extensions"])
                        metadata = gltf["extensions"]["EXT_structural_metadata"]
                        self.assertEqual(metadata["propertyTables"][0]["count"], 1)
                    else:
                        self.assertEqual(table["height"], [12.8])

    def test_futuristic_morphology_uses_scale_and_stable_footprint_seed(self):
        compact_low = shp_tiles._futuristic_morphology([square(112, 38, 0.0002)[:-1]], 8.0)
        tall = shp_tiles._futuristic_morphology([square(112, 38, 0.0002)[:-1]], 72.0)
        long_footprint = [(112, 38), (112.002, 38), (112.002, 38.0002),
                          (112, 38.0002)]
        long_form = shp_tiles._futuristic_morphology([long_footprint], 24.0)
        self.assertEqual(compact_low["category"], "low")
        self.assertEqual(compact_low["building_type"], "low")
        self.assertEqual(tall["category"], "large")
        self.assertEqual(tall["building_type"], "residential")
        self.assertEqual(compact_low["floor_step"], 3.2)
        office_form = shp_tiles._futuristic_morphology(
            [square(112, 38, 0.0015)[:-1]], 36.0)
        tower_form = shp_tiles._futuristic_morphology(
            [square(112, 38, 0.0002)[:-1]], 120.0)
        self.assertEqual(office_form["building_type"], "office")
        self.assertEqual(tower_form["building_type"], "highrise")
        self.assertGreater(office_form["podium_floors"], compact_low["podium_floors"])
        self.assertGreater(tower_form["roof_height"], office_form["roof_height"])
        self.assertLessEqual(long_form["roof_scale"],
                             0.86 * 0.82 + 1e-9)
        rotated = shp_tiles._futuristic_morphology(
            [long_footprint[2:] + long_footprint[:2]], 24.0)
        self.assertEqual(long_form, rotated)
        base_scale = 0.66 + shp_tiles._building_seed([long_footprint])[2] / 255 * 0.20
        self.assertAlmostEqual(long_form["roof_scale"], base_scale * 0.82)

    def test_futuristic_functions_preserve_form_and_have_distinct_profiles(self):
        rings = [square(112, 38, 0.0002)[:-1]]
        defaults = shp_tiles._futuristic_morphology(rings, 24.0)
        functions = ("residential", "office", "school", "hospital", "commercial",
                     "industrial", "warehouse", "unknown")
        profiles = [shp_tiles._futuristic_morphology(rings, 24.0, function=value)
                    for value in functions]
        self.assertEqual(defaults, profiles[-1])
        self.assertEqual(defaults, shp_tiles._futuristic_morphology(rings, 24.0, "unrecognized"))
        for profile in profiles:
            self.assertEqual(profile["building_type"], defaults["building_type"])
            self.assertEqual(profile["category"], defaults["category"])
        self.assertEqual(len({(p["bay_width"], p["floor_step"]) for p in profiles}), len(functions))
        self.assertTrue(profiles[1]["vertical_fins"])
        self.assertTrue(profiles[3]["vertical_fins"])
        self.assertFalse(profiles[5]["intermediate_bands"])
        self.assertFalse(profiles[6]["intermediate_bands"])

    def test_futuristic_functions_reach_normal_build_pipeline(self):
        functions = ("residential", "office", "school", "hospital", "commercial",
                     "industrial", "warehouse", "unknown")
        for fmt in ("glb", "b3dm"):
            signatures = []
            body_positions = []
            detail_signatures = []
            for function in functions:
                with self.subTest(fmt=fmt, function=function):
                    out = self.root / (fmt + "_function_" + function)
                    shp_tiles.build_features([self.rings[:1]], [24.0], str(out),
                                             building_style="futuristic", out_format=fmt,
                                             feature_functions=[function], workers=1)
                    tileset = json.loads((out / "tileset.json").read_text())
                    content = out / tileset["root"]["children"][0]["content"]["uri"]
                    gltf, binary, table = read_content(content)
                    if fmt == "glb":
                        schema = gltf["extensions"]["EXT_structural_metadata"]["schema"]
                        height = schema["classes"]["building"]["properties"]["height"]
                        self.assertEqual(height["type"], "SCALAR")
                        self.assertEqual(height["componentType"], "FLOAT32")
                    wall, roof, line, details = gltf["meshes"][0]["primitives"]
                    attrs = wall["attributes"]
                    positions = accessor(gltf, binary, attrs["POSITION"])
                    uv = accessor(gltf, binary, attrs["TEXCOORD_0"])
                    colors = accessor(gltf, binary, attrs["COLOR_0"])
                    wall_indices = accessor(gltf, binary, wall["indices"]).ravel()
                    detail_indices = accessor(gltf, binary, details["indices"]).ravel()
                    body_positions.append(positions[np.unique(wall_indices)].copy())
                    detail_signatures.append(positions[detail_indices].tobytes())
                    if fmt == "glb":
                        translation = gltf["nodes"][0]["translation"]
                    else:
                        data = content.read_bytes()
                        feature_length = struct.unpack_from("<I", data, 12)[0]
                        center = json.loads(data[28:28 + feature_length])["RTC_CENTER"]
                        translation = shp_tiles._gltf_y_up(np.asarray(center))
                    world = ((positions.astype(np.float64) + translation)[:, [0, 2, 1]]
                             * [1, -1, 1])
                    box = np.asarray(tileset["root"]["children"][0]["boundingVolume"]["box"])
                    self.assertTrue((np.abs(world[detail_indices] - box[:3]) <=
                                     np.abs(box[3:].reshape(3, 3)).sum(axis=0) + 0.0002).all())
                    if function in ("school", "hospital"):
                        # These categories have a raised roof marker.
                        up = shp_tiles._gltf_y_up(np.asarray([
                            np.cos(np.radians(38)) * np.cos(np.radians(112)),
                            np.cos(np.radians(38)) * np.sin(np.radians(112)),
                            np.sin(np.radians(38))]))
                        roof_indices = accessor(gltf, binary, roof["indices"]).ravel()
                        clearance = ((positions[detail_indices] @ up).max()
                                     - (positions[roof_indices] @ up).max())
                        self.assertGreater(clearance, 1.0)
                    detail_triangles = positions[detail_indices].reshape(-1, 3, 3)
                    areas = np.linalg.norm(np.cross(detail_triangles[:, 1] - detail_triangles[:, 0],
                                                    detail_triangles[:, 2] - detail_triangles[:, 0]), axis=1)
                    self.assertTrue((areas > 1e-7).all())
                    signatures.append((uv[wall_indices].tobytes(), colors[wall_indices].tobytes()))
                    self.assertTrue(np.isfinite(positions).all())
                    self.assertLess(len(detail_indices) // 3, 500)
                    if table is not None:
                        self.assertEqual(table["height"], [24.0])
            self.assertEqual(len(set(signatures)), len(functions))
            self.assertEqual(len(set(detail_signatures)), len(functions))
            for positions in body_positions[1:]:
                np.testing.assert_array_equal(positions, body_positions[0])

    def test_futuristic_floor_spacing_and_materials(self):
        facade, roof_png, emission = shp_tiles._building_textures("futuristic")
        self.assertNotEqual(facade, shp_tiles._building_textures("ice")[0])
        self.assertEqual(facade[25], 6)  # RGBA facade with moderate translucency.
        compressed = b""
        offset = 8
        while offset < len(facade):
            length = struct.unpack_from(">I", facade, offset)[0]
            if facade[offset + 4:offset + 8] == b"IDAT":
                compressed += facade[offset + 8:offset + 8 + length]
            offset += length + 12
        rows = np.frombuffer(zlib.decompress(compressed), dtype=np.uint8).reshape(64, 257)
        pixels = rows[:, 1:].reshape(64, 64, 4)
        self.assertEqual(pixels[32, 20, 3], 224)
        self.assertEqual(pixels[0, 32, 3], 230)
        self.assertEqual(pixels[1, 32, :3].tolist(), [208, 229, 241])
        self.assertTrue(np.all(pixels[32, 32, :3] > 200))
        self.assertGreaterEqual(int(pixels[63, 32, 0]), int(pixels[2, 32, 0]))

        def decode_png(png):
            compressed = b""
            offset = 8
            while offset < len(png):
                length = struct.unpack_from(">I", png, offset)[0]
                if png[offset + 4:offset + 8] == b"IDAT":
                    compressed += png[offset + 8:offset + 8 + length]
                offset += length + 12
            raw = np.frombuffer(zlib.decompress(compressed), dtype=np.uint8)
            return raw.reshape(64, 1 + 64 * (4 if png[25] == 6 else 3))[:, 1:].reshape(
                64, 64, 4 if png[25] == 6 else 3)

        roof_pixels = decode_png(roof_png)
        emission_pixels = decode_png(emission)
        self.assertTrue(np.any(roof_pixels != roof_pixels[32, 32]))
        self.assertGreater(int(emission_pixels[0, 32].max()), int(emission_pixels[30, 30].max()))
        self.assertLess(int(emission_pixels[0, 32].max()), 240)
        self.assertLess(int(emission_pixels[0, 32].max()), int(emission_pixels[0, 10].max()) + 80)
        for fmt in ("glb", "b3dm"):
            with self.subTest(fmt=fmt):
                for gltf, binary, table in self.build(fmt, "future_" + fmt, building_style="futuristic"):
                    wall, roof, line = gltf["meshes"][0]["primitives"][:3]
                    material = gltf["materials"][wall["material"]]
                    self.assertEqual(material["alphaMode"], "BLEND")
                    self.assertEqual(material["emissiveTexture"], {"index": 2})
                    self.assertEqual(material["emissiveFactor"], [0.12, 0.20, 0.27])
                    self.assertEqual(material["pbrMetallicRoughness"]["baseColorFactor"], [1, 1, 1, 1])
                    self.assertEqual(gltf["materials"][roof["material"]]["alphaMode"], "OPAQUE")
                    self.assertEqual(line["mode"], 1)
                    line_material = gltf["materials"][line["material"]]
                    self.assertEqual(line_material["emissiveFactor"], [0.012, 0.022, 0.030])
                    self.assertEqual(
                        line_material["pbrMetallicRoughness"]["baseColorFactor"],
                        [0.24, 0.32, 0.36, 0.34])
                    self.assertEqual(line_material["alphaMode"], "BLEND")
                    self.assertEqual(len(gltf["images"]), 3)
                    attrs = wall["attributes"]
                    uv = accessor(gltf, binary, attrs["TEXCOORD_0"])
                    feature_key = "_FEATURE_ID_0" if fmt == "glb" else "_BATCHID"
                    ids = accessor(gltf, binary, attrs[feature_key]).reshape(-1)
                    wall_indices = accessor(gltf, binary, wall["indices"]).reshape(-1)
                    if fmt == "glb":
                        metadata = gltf["extensions"]["EXT_structural_metadata"]["propertyTables"][0]
                        view = gltf["bufferViews"][metadata["properties"]["height"]["values"]]
                        heights = np.frombuffer(binary, dtype="<f4", count=metadata["count"],
                                                offset=view["byteOffset"])
                    else:
                        heights = table["height"]
                    for feature, height in enumerate(heights):
                        selected = wall_indices[ids[wall_indices] == feature]
                        self.assertAlmostEqual(float(uv[selected, 1].max()), height / 3.2, places=5)
                    for triangle in wall_indices.reshape(-1, 3):
                        self.assertAlmostEqual(float(uv[triangle, 0].min()), 0.0)
                    if fmt == "glb":
                        self.assertEqual(line["extensions"], wall["extensions"])
                    else:
                        self.assertTrue(all(height in (12.8, 20.0) for height in table["height"]))

    def test_futuristic_solid_details_and_bounds(self):
        for fmt in ("glb", "b3dm"):
            with self.subTest(fmt=fmt):
                name = "solid_details_" + fmt
                self.build(fmt, name, building_style="futuristic")
                out = self.root / name
                tileset = json.loads((out / "tileset.json").read_text())
                for child in tileset["root"]["children"]:
                    path = out / child["content"]["uri"]
                    gltf, binary, table = read_content(path)
                    primitives = gltf["meshes"][0]["primitives"]
                    self.assertGreater(len(primitives), 3)
                    for detail in primitives[3:]:
                        attrs = detail["attributes"]
                        positions = accessor(gltf, binary, attrs["POSITION"])
                        normals = accessor(gltf, binary, attrs["NORMAL"])
                        triangles = accessor(gltf, binary, detail["indices"]).reshape(-1, 3)
                        self.assertGreater(len(triangles), 12)
                        self.assertLess(int(triangles.max()), len(positions))
                        points = positions[triangles].astype(np.float64)
                        cross = np.cross(points[:, 1] - points[:, 0], points[:, 2] - points[:, 0])
                        lengths = np.linalg.norm(cross, axis=1)
                        self.assertTrue((lengths > 1e-7).all())
                        np.testing.assert_allclose(np.linalg.norm(normals[triangles], axis=2), 1, atol=1e-5)
                        np.testing.assert_allclose(
                            np.sum(normals[triangles[:, 0]] * cross / lengths[:, None], axis=1), 1, atol=1e-5)
                        material = gltf["materials"][detail["material"]]
                        self.assertEqual(material.get("alphaMode", "OPAQUE"), "OPAQUE")
                        feature_key = "_FEATURE_ID_0" if fmt == "glb" else "_BATCHID"
                        ids = accessor(gltf, binary, attrs[feature_key]).ravel()
                        self.assertTrue((ids[triangles] == ids[triangles[:, :1]]).all())
                        if fmt == "glb":
                            self.assertEqual(detail["extensions"], primitives[0]["extensions"])
                            coordinates = positions.astype(np.float64) + gltf["nodes"][0]["translation"]
                            world = coordinates[:, [0, 2, 1]] * [1, -1, 1]
                        else:
                            data = path.read_bytes()
                            feature_length = struct.unpack_from("<I", data, 12)[0]
                            center = json.loads(data[28:28 + feature_length])["RTC_CENTER"]
                            world = positions[:, [0, 2, 1]].astype(np.float64) * [1, -1, 1] + center
                        used = world[np.unique(triangles)]
                        box = np.array(child["boundingVolume"]["box"])
                        self.assertTrue((np.abs(used - box[:3]) <=
                                         np.abs(box[3:].reshape(3, 3)).sum(axis=0) + 0.0002).all())
                        roof = primitives[1]
                        roof_indices = accessor(gltf, binary, roof["indices"]).ravel()
                        up = used.mean(axis=0)
                        up /= np.linalg.norm(up)
                        self.assertGreater(float((used @ up).max()), float((world[roof_indices] @ up).max()) + 0.05)

    def test_futuristic_detail_count_is_bounded_for_tall_buildings(self):
        self.source = self.root / "tall_buildings.shp"
        writer = shapefile.Writer(str(self.source))
        writer.field("Height", "N", decimal=3)
        for index, height in enumerate((20.0, 96.0, 320.0)):
            writer.poly([square(112 + index * 0.001, 38)])
            writer.record(height)
        writer.close()
        for fmt in ("glb", "b3dm"):
            for gltf, binary, _ in self.build(fmt, "bounded_" + fmt, building_style="futuristic"):
                detail = gltf["meshes"][0]["primitives"][3]
                indices = accessor(gltf, binary, detail["indices"]).ravel()
                key = "_FEATURE_ID_0" if fmt == "glb" else "_BATCHID"
                ids = accessor(gltf, binary, detail["attributes"][key]).ravel()
                for feature in np.unique(ids[indices]):
                    count = np.count_nonzero(ids[indices] == feature)
                    # Four edges, at most five bands, and one roof box.
                    self.assertLessEqual(count, (4 * 5 + 1) * 36)
                    self.assertGreaterEqual(count, 4 * 3 * 36)

    def test_futuristic_handles_low_heights_holes_and_multipart(self):
        concave = [(112, 38), (112.0006, 38), (112.0006, 38.0002),
                   (112.0004, 38.0002), (112.0004, 38.0006),
                   (112, 38.0006), (112, 38)]
        self.source = self.root / "edge_buildings.shp"
        writer = shapefile.Writer(str(self.source))
        writer.field("Height", "N", decimal=3)
        writer.poly([concave, square(112.0001, 38.0001, 0.0001), square(112.001, 38)])
        writer.record(12.8)
        for index, height in enumerate((0, 0.1, 2.0, 3.3)):
            writer.poly([square(112.002 + index * 0.001, 38)])
            writer.record(height)
        writer.close()
        for fmt in ("glb", "b3dm"):
            for gltf, binary, _ in self.build(fmt, "edge_details_" + fmt, building_style="futuristic"):
                for primitive in gltf["meshes"][0]["primitives"]:
                    positions = accessor(gltf, binary, primitive["attributes"]["POSITION"])
                    indices = accessor(gltf, binary, primitive["indices"]).ravel()
                    self.assertTrue(np.isfinite(positions).all())
                    self.assertLess(int(indices.max()), len(positions))
                    if primitive in gltf["meshes"][0]["primitives"][3:]:
                        points = positions[indices.reshape(-1, 3)].astype(np.float64)
                        self.assertTrue((np.linalg.norm(np.cross(points[:, 1] - points[:, 0],
                                                               points[:, 2] - points[:, 0]), axis=1) > 1e-7).all())

    def test_futuristic_building_types_have_distinct_facade_tints(self):
        self.source = self.root / "building_types.shp"
        writer = shapefile.Writer(str(self.source))
        writer.field("Height", "N", decimal=3)
        footprints = (
            (square(112.000, 38.000, 0.0002), 8.0),
            (square(112.001, 38.000, 0.0002), 24.0),
            (square(112.002, 38.000, 0.0015), 36.0),
            (square(112.004, 38.000, 0.0002), 120.0),
        )
        for ring, height in footprints:
            writer.poly([ring])
            writer.record(height)
        writer.close()
        for fmt in ("glb", "b3dm"):
            with self.subTest(fmt=fmt):
                observed = []
                for gltf, binary, _ in self.build(fmt, "futuristic_types_" + fmt,
                                                 building_style="futuristic"):
                    wall = gltf["meshes"][0]["primitives"][0]
                    attrs = wall["attributes"]
                    colors = accessor(gltf, binary, attrs["COLOR_0"])
                    uv = accessor(gltf, binary, attrs["TEXCOORD_0"])
                    feature_key = "_FEATURE_ID_0" if fmt == "glb" else "_BATCHID"
                    feature_ids = accessor(gltf, binary, attrs[feature_key]).ravel()
                    indices = accessor(gltf, binary, wall["indices"]).ravel()
                    for feature in np.unique(feature_ids[indices]):
                        selected = indices[feature_ids[indices] == feature]
                        observed.append(np.unique(colors[selected], axis=0)[0])
                        floor_count = float(uv[selected, 1].max())
                        self.assertTrue(any(abs(floor_count - expected) < 1e-5
                                            for expected in (8 / 3.2, 24 / 3.2,
                                                             36 / 6.4, 120 / 6.4)))
                self.assertEqual(len(observed), len(footprints))
                self.assertEqual(len({tuple(color) for color in observed}), len(footprints))

    def test_futuristic_classification_uses_geographic_footprints(self):
        for fmt in ("glb", "b3dm"):
            with self.subTest(fmt=fmt):
                with mock.patch.object(shp_tiles, "_futuristic_morphology",
                                       wraps=shp_tiles._futuristic_morphology) as classify:
                    self.build(fmt, "geographic_types_" + fmt, building_style="futuristic")
                # Both facade and structural details classify each building.
                self.assertGreaterEqual(classify.call_count, 2 * len(self.rings))
                for call in classify.call_args_list:
                    rings, height = call.args
                    self.assertIn(rings, [[ring] for ring in self.rings])
                    self.assertIn(height, (12.8, 20.0))

    def test_style_palettes_are_distinct(self):
        self.assertNotEqual(shp_tiles._building_textures("civic"), shp_tiles._building_textures("fresh"))
        self.assertNotEqual(shp_tiles._building_textures("textured"), shp_tiles._building_textures("civic"))
        self.assertEqual(len(shp_tiles._building_textures("neon")), 3)


if __name__ == "__main__":
    unittest.main()
