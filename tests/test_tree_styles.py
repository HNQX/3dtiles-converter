"""Tree selection and generated mesh regressions."""
import json
from pathlib import Path
import struct
import tempfile
import zlib
import unittest
from unittest import mock

import numpy as np
import osmium

import osm_city_scene as scene
from osm_scene_elements import _append_tree, _ground_texture, build_elements
from tests.test_osm_elements import read_mesh
from tree_styles import (TREE_COLOR_MODES, TREE_PALETTES, TREE_SEASONS, TREE_STYLES,
                         resolve_tree_color, resolve_tree_season, resolve_tree_types)


class TreeStyleTests(unittest.TestCase):
    def test_selection_validation(self):
        self.assertEqual(resolve_tree_types(), tuple(TREE_STYLES))
        self.assertEqual(resolve_tree_types("custom", "willow,round,willow"), ("round", "willow"))
        self.assertEqual(resolve_tree_season("summer"), "summer")
        self.assertEqual(resolve_tree_color("yellow"), "yellow")
        self.assertTrue(TREE_PALETTES["pine"]["autumn"])
        with self.assertRaises(ValueError):
            resolve_tree_season("winter")
        with self.assertRaises(ValueError):
            resolve_tree_color("blue")
        for mode, pool in (("invalid", None), ("custom", ""), ("custom", "missing")):
            with self.subTest(mode=mode, pool=pool), self.assertRaises(ValueError):
                resolve_tree_types(mode, pool)

    def test_all_meshes_have_distinct_valid_deterministic_geometry(self):
        silhouettes = set()
        for style in TREE_STYLES:
            meshes = []
            for _ in range(2):
                vertices, triangles, colors, texture_ranges = [], [], [], []
                height = _append_tree(vertices, triangles, 0, 0, colors, seed=123,
                                      tree_type=style, texture_ranges=texture_ranges)
                self.assertTrue(texture_ranges)
                self.assertEqual(texture_ranges[0][0], 18)
                self.assertEqual(texture_ranges[-1][1], len(vertices))
                expected_texture = "foliage_willow" if style == "willow" else "foliage"
                self.assertTrue(all(kind == expected_texture for _, _, kind in texture_ranges))
                points = np.asarray(vertices)
                indices = np.asarray(triangles)
                self.assertTrue(np.isfinite(points).all())
                self.assertEqual(len(vertices), len(colors))
                self.assertTrue((indices >= 0).all() and (indices < len(vertices)).all())
                areas = np.linalg.norm(np.cross(points[indices[:, 1]] - points[indices[:, 0]],
                                                points[indices[:, 2]] - points[indices[:, 0]]), axis=1)
                self.assertTrue((areas > 1e-8).all())
                self.assertLessEqual(np.linalg.norm(points[:, :2], axis=1).max(), 2.0)
                self.assertEqual(height, points[:, 2].max())
                meshes.append((vertices, triangles, colors))
            self.assertEqual(meshes[0], meshes[1])
            silhouettes.add((len(vertices), round(height, 3), round(np.ptp(points[:, 0]), 3)))
        self.assertEqual(len(silhouettes), len(TREE_STYLES))

    def test_willow_hanging_foliage_is_slender(self):
        vertices, triangles, colors, ranges = [], [], [], []
        _append_tree(vertices, triangles, 0, 0, colors, seed=123,
                     tree_type="willow", texture_ranges=ranges)
        self.assertEqual(len(ranges), 17)
        self.assertLessEqual(len(triangles), 750)
        for start, end, _ in ranges[1:]:
            points = np.asarray(vertices[start:end])
            self.assertLess(max(np.ptp(points[:, :2], axis=0)), .24)
            self.assertGreater(np.ptp(points[:, 2]), 1.5)
            self.assertTrue(np.any(points[:, 2] > vertices[ranges[0][0]][2]))

    def test_foliage_png_is_deterministic_grayscale_with_leaf_contrast(self):
        image = _ground_texture("foliage")
        _ground_texture.cache_clear()
        self.assertEqual(image, _ground_texture("foliage"))
        self.assertEqual(image[:8], b"\x89PNG\r\n\x1a\n")
        width, height, depth, color_type = struct.unpack_from(">IIBB", image, 16)
        self.assertEqual((width, height, depth, color_type), (128, 128, 8, 6))
        offset, compressed = 8, bytearray()
        while offset < len(image):
            length = struct.unpack_from(">I", image, offset)[0]
            kind = image[offset + 4:offset + 8]
            payload = image[offset + 8:offset + 8 + length]
            checksum = struct.unpack_from(">I", image, offset + 8 + length)[0]
            self.assertEqual(checksum, zlib.crc32(kind + payload) & 0xffffffff)
            if kind == b"IDAT":
                compressed.extend(payload)
            offset += length + 12
        rows = np.frombuffer(zlib.decompress(compressed), dtype=np.uint8).reshape(height, 1 + width * 4)
        self.assertTrue((rows[:, 0] == 0).all())
        pixels = rows[:, 1:].reshape(height, width, 4)
        self.assertTrue((pixels[:, :, 0] == pixels[:, :, 1]).all())
        self.assertTrue((pixels[:, :, 0] == pixels[:, :, 2]).all())
        self.assertTrue((pixels[:, :, 3] == 255).all())
        self.assertGreater(float(pixels[:, :, 0].std()), 25)
        self.assertGreater(int(np.ptp(pixels[:, :, 0])), 120)

    def test_tree_exports_embed_foliage_uv_and_keep_trunk_plain(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pbf = root / "tree.osm.pbf"
            with osmium.SimpleWriter(str(pbf)) as writer:
                writer.add_node(osmium.osm.mutable.Node(id=1, location=(120, 31),
                                                       tags={"natural": "tree"}))
            for out_format, style, texture in (("b3dm", "willow", "foliage_willow"),
                                               ("glb", "round", "foliage")):
                with self.subTest(out_format=out_format, style=style):
                    output = root / out_format
                    build_elements(pbf, output, out_format=out_format,
                                   tree_mode="custom", tree_types=style,
                                   tree_season="autumn", tree_color="yellow")
                    path = next(output.glob("tree_*." + out_format))
                    data = path.read_bytes()
                    if out_format == "b3dm":
                        header = struct.unpack_from("<7I", data)
                        data = data[28 + sum(header[3:7]):]
                    json_size = struct.unpack_from("<I", data, 12)[0]
                    document = json.loads(data[20:20 + json_size])
                    blob = data[28 + json_size:]

                    def accessor(index):
                        item = document["accessors"][index]
                        view = document["bufferViews"][item["bufferView"]]
                        width = {"SCALAR": 1, "VEC2": 2, "VEC3": 3}[item["type"]]
                        dtype = {5126: "<f4", 5125: "<u4", 5123: "<u2"}[item["componentType"]]
                        offset = view.get("byteOffset", 0) + item.get("byteOffset", 0)
                        return np.frombuffer(blob, dtype=dtype, count=item["count"] * width,
                                             offset=offset).reshape(-1, width)

                    primitives = document["meshes"][0]["primitives"]
                    self.assertEqual(len(primitives), 2)
                    for primitive in primitives:
                        material = document["materials"][primitive["material"]]
                        faces = accessor(primitive["indices"]).reshape(-1, 3)
                        positions = accessor(primitive["attributes"]["POSITION"])
                        self.assertTrue(np.isfinite(positions).all())
                        self.assertLess(int(faces.max()), len(positions))
                        areas = np.linalg.norm(np.cross(positions[faces[:, 1]] - positions[faces[:, 0]],
                                                        positions[faces[:, 2]] - positions[faces[:, 0]]), axis=1)
                        self.assertTrue((areas > 1e-8).all())
                        if material.get("name") == texture + "_surface":
                            self.assertTrue((faces >= 18).all())
                            uv = accessor(primitive["attributes"]["TEXCOORD_0"])
                            self.assertTrue(np.isfinite(uv).all())
                            self.assertLess(float(np.abs(uv).max()), 20)
                            edges = uv[faces[:, 1:]] - uv[faces[:, :1]]
                            uv_areas = np.abs(edges[:, 0, 0] * edges[:, 1, 1]
                                              - edges[:, 0, 1] * edges[:, 1, 0])
                            self.assertTrue((uv_areas > 1e-7).all())
                            texture_id = material["pbrMetallicRoughness"]["baseColorTexture"]["index"]
                            image_id = document["textures"][texture_id]["source"]
                            view = document["bufferViews"][document["images"][image_id]["bufferView"]]
                            start = view.get("byteOffset", 0)
                            self.assertEqual(blob[start:start + view["byteLength"]], _ground_texture(texture))
                        else:
                            self.assertTrue((faces < 18).all())
                            self.assertNotIn("TEXCOORD_0", primitive["attributes"])
                            self.assertNotIn("baseColorTexture", material["pbrMetallicRoughness"])

    def test_color_modes_change_crowns_without_changing_geometry(self):
        geometries = []
        crown_colors = {}
        for mode in TREE_COLOR_MODES:
            vertices, triangles, colors = [], [], []
            _append_tree(vertices, triangles, 0, 0, colors, seed=123,
                         tree_type="round", season="summer", color_mode=mode)
            geometries.append((vertices, triangles))
            crown_colors[mode] = tuple(colors[18:])
        self.assertTrue(all(geometry == geometries[0] for geometry in geometries[1:]))
        self.assertEqual(crown_colors["season"], crown_colors["green"])
        self.assertEqual(len(set(crown_colors.values())), 3)
        pine_colors = []
        for mode in TREE_COLOR_MODES:
            vertices, triangles, colors = [], [], []
            _append_tree(vertices, triangles, 0, 0, colors, seed=7,
                         tree_type="pine", season="autumn", color_mode=mode)
            pine_colors.append(set(colors[18:]))
        self.assertEqual(pine_colors[1], pine_colors[2])
        self.assertEqual(pine_colors[1], pine_colors[3])

    def test_random_season_is_deterministic_and_mixed_per_type(self):
        for tree_type in TREE_STYLES:
            observed = set()
            for seed in range(48):
                colors = []
                _append_tree([], [], 0, 0, colors, seed=seed,
                             tree_type=tree_type, season="random")
                crown_color = colors[18]
                matching = [season for season in ("spring", "summer", "autumn")
                            if crown_color in TREE_PALETTES[tree_type][season]]
                self.assertEqual(len(matching), 1)
                observed.add(matching[0])
            self.assertEqual(observed, {"spring", "summer", "autumn"})

    def test_selected_types_apply_to_osm_and_scattered_trees(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pbf = root / "sample.osm.pbf"
            with osmium.SimpleWriter(str(pbf)) as writer:
                for ident, location in enumerate(((120, 31), (120.003, 31),
                                                   (120.003, 31.003), (120, 31.003)), 1):
                    writer.add_node(osmium.osm.mutable.Node(id=ident, location=location))
                writer.add_node(osmium.osm.mutable.Node(id=5, location=(120.0015, 31.0015),
                                                       tags={"natural": "tree"}))
                writer.add_way(osmium.osm.mutable.Way(id=1, nodes=[1, 2, 3, 4, 1],
                                                     tags={"leisure": "park"}))
            for pool in ("willow", "round,ginkgo", None):
                output = root / (pool or "all")
                if pool == "willow":
                    result = scene.build(pbf, output, tree_mode="custom", tree_types=pool,
                                         tree_season="autumn", tree_color="yellow")
                    elements = output / "elements"
                    self.assertEqual(result["elements"]["tree_types"], ["willow"])
                    self.assertEqual(result["elements"]["tree_color"], "yellow")
                    expected = np.asarray(TREE_PALETTES["willow"]["autumn"][0])
                    expected = ((expected + 0.055) / 1.055) ** 2.4
                    meshes = list(elements.rglob("tree*.b3dm"))
                    self.assertTrue(meshes)
                    for mesh in meshes:
                        colors = read_mesh(mesh)[-1]
                        self.assertTrue(np.any(np.all(np.isclose(colors, expected), axis=1)))
                else:
                    result = build_elements(pbf, output, tree_mode="custom" if pool else "all", tree_types=pool)
                    elements = output
                metadata = json.loads((elements / "element_metadata.geojson").read_text(encoding="utf-8"))
                trees = [feature["properties"] for feature in metadata["features"]
                         if feature["properties"]["category"] == "tree"]
                self.assertTrue(any(tree["source"].startswith("node/") for tree in trees))
                self.assertTrue(any(tree["source"].startswith("generated_understory/") for tree in trees))
                real_trees = [tree for tree in trees if tree["source"].startswith("node/")]
                generated_trees = [tree for tree in trees if tree["source"].startswith("generated_understory/")]
                self.assertEqual(len(real_trees), 1)
                self.assertTrue(generated_trees)
                generated_types = {tree["plant_type"] for tree in generated_trees}
                self.assertTrue(generated_types)
                self.assertLessEqual(generated_types, {"shrub", "flowers"})
                selectable_trees = [tree for tree in trees if tree.get("tree_type") in TREE_STYLES]
                types = {tree["tree_type"] for tree in selectable_trees}
                self.assertLessEqual(types, set(pool.split(",")) if pool else set(TREE_STYLES))
                if pool is None:
                    self.assertEqual(types, set(TREE_STYLES))
                if pool == "willow":
                    self.assertEqual(types, {"willow"})
                for tree in real_trees:
                    self.assertEqual(tree["tree_type_name"], TREE_STYLES[tree["tree_type"]])
                    self.assertGreater(tree["height_m"], 4)
                generated_types = {tree["plant_type"] for tree in generated_trees}
                self.assertTrue(generated_types)
                self.assertLessEqual(generated_types, {"shrub", "flowers"})

    def test_build_logs_option_validation_failures_and_forwards_selection(self):
        from scene_run import LOG_NAME

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "scene"
            with self.assertRaises(ValueError):
                scene.build("unused", output, tree_mode="custom", tree_types="")
            self.assertEqual(list(output.iterdir()), [output / LOG_NAME])
            for options in ({"tree_color": "blue"}, {"tree_season": "winter"},
                            {"plant_style": "unknown"}, {"plant_types": ""},
                            {"plant_types": "missing"}, {"grass_style": "unknown"}):
                with self.assertRaises(ValueError):
                    scene.build("unused", output, **options)
                self.assertEqual(list(output.iterdir()), [output / LOG_NAME])

            def fake_build(_, staging, *args):
                staging.mkdir()
                (staging / "tileset.json").write_text("{}", encoding="utf-8")
                (staging / "scene_layers.json").write_text(
                    '{"layers":[],"lod":{"mode":"detail_only","uri":"tileset.json"}}', encoding="utf-8")
                return {}

            with mock.patch.object(scene, "_build", side_effect=fake_build) as build:
                scene.build("unused", output, tree_mode="custom", tree_types="willow,round")
            self.assertEqual(build.call_args.args[-7:],
                             ("custom", ("round", "willow"), "summer", "season",
                              "mesh", ("tree", "shrub", "flowers"), "natural"))


if __name__ == "__main__":
    unittest.main()
