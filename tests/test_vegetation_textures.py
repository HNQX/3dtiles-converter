"""Transparent vegetation and exported crossed-card regression coverage."""
import json
from pathlib import Path
import struct
import tempfile
import unittest
import zlib

import numpy as np
import osmium

import osm_city_scene as scene
from osm_scene_elements import _append_plant_sprite, _ground_texture
from vegetation_textures import grass_texture, plant_texture, tinted_plant_texture
from tree_preview import plant_preview_texture


def png_pixels(data):
    width, height = struct.unpack_from(">II", data, 16)
    offset, compressed = 8, bytearray()
    while offset < len(data):
        size = struct.unpack_from(">I", data, offset)[0]
        if data[offset + 4:offset + 8] == b"IDAT":
            compressed.extend(data[offset + 8:offset + 8 + size])
        offset += size + 12
    rows = np.frombuffer(zlib.decompress(compressed), dtype=np.uint8).reshape(height, width * 4 + 1)
    return rows[:, 1:].reshape(height, width, 4)


def gltf_data(path):
    data = path.read_bytes()
    if data[:4] == b"b3dm":
        data = data[28 + sum(struct.unpack_from("<7I", data)[3:]):]
    size = struct.unpack_from("<I", data, 12)[0]
    document = json.loads(data[20:20 + size])
    return document, data[28 + size:]


def accessor(document, blob, index):
    item = document["accessors"][index]
    view = document["bufferViews"][item["bufferView"]]
    width = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4}[item["type"]]
    dtype = {5126: "<f4", 5125: "<u4", 5123: "<u2"}[item["componentType"]]
    return np.frombuffer(blob, dtype=dtype, offset=view.get("byteOffset", 0) + item.get("byteOffset", 0),
                         count=item["count"] * width).reshape(-1, width)


class VegetationTextureTests(unittest.TestCase):
    def test_sprites_have_detailed_transparent_deterministic_silhouettes(self):
        textures = []
        for kind in ("tree", "shrub", "flowers"):
            data = plant_texture(kind)
            self.assertEqual(data, plant_texture(kind))
            rgba = png_pixels(data)
            self.assertEqual(rgba.shape, (256, 256, 4))
            self.assertGreater(np.count_nonzero(rgba[:, :, 3] == 0), 10000)
            self.assertGreater(np.count_nonzero(rgba[:, :, 3] >= 128), 3000)
            self.assertTrue(np.all(rgba[0, :, 3] == 0))
            if kind != "flowers":
                self.assertTrue(np.array_equal(rgba[:, :, 0], rgba[:, :, 1]))
                self.assertTrue(np.array_equal(rgba[:, :, 1], rgba[:, :, 2]))
            else:
                self.assertGreater(np.count_nonzero(rgba[:, :, 0] != rgba[:, :, 1]), 100)
            textures.append(data)
        self.assertEqual(len(set(textures)), 3)
        with self.assertRaises(ValueError):
            plant_texture("missing")

    def test_preview_uses_exported_tints_and_alpha_cutoff(self):
        for kind in ("tree", "shrub", "flowers"):
            expected = []
            for season in ("spring", "summer", "autumn"):
                colors = []
                _append_plant_sprite([], [], 0, 0, colors, [], [], seed=0,
                                     plant_type=kind, season=season)
                data = plant_preview_texture(kind, season)
                self.assertEqual(data, tinted_plant_texture(kind, tuple(colors[0])))
                rgba = png_pixels(data)
                original = png_pixels(plant_texture(kind))
                self.assertTrue(np.array_equal(rgba[:, :, 3] == 255, original[:, :, 3] >= .45 * 255))
                self.assertEqual(set(np.unique(rgba[:, :, 3])), {0, 255})
                if kind == "flowers":
                    self.assertTrue(np.array_equal(rgba[:, :, :3], original[:, :, :3]))
                else:
                    self.assertTrue(np.all(rgba[:, :, :3] <= original[:, :, :3]))
                expected.append(data)
            self.assertEqual(len(set(expected)), 1 if kind == "flowers" else 3)

    def test_natural_grass_seamless_mottled_and_deterministic(self):
        self.assertEqual(grass_texture(), grass_texture())
        self.assertEqual(_ground_texture("green_natural"), grass_texture())
        self.assertNotEqual(_ground_texture("green"), grass_texture())
        self.assertEqual(png_pixels(_ground_texture("green")).shape, (64, 64, 4))
        rgba = png_pixels(grass_texture())
        self.assertTrue(np.array_equal(rgba[0], rgba[-1]))
        self.assertTrue(np.array_equal(rgba[:, 0], rgba[:, -1]))
        self.assertTrue(np.all(rgba[:, :, 3] == 255))
        self.assertGreater(np.std(rgba[:, :, 1]), 8)
        self.assertGreater(np.mean(rgba[:, :, 1]), np.mean(rgba[:, :, 0]))

    def test_cards_exact_uvs_season_tints_and_sizes(self):
        heights = []
        for kind in ("tree", "shrub", "flowers"):
            seasonal_colors = []
            for season in ("spring", "summer", "autumn"):
                vertices, triangles, colors, ranges, overrides = [], [], [], [], []
                height = _append_plant_sprite(vertices, triangles, 10, 20, colors, ranges, overrides,
                                              seed=42, plant_type=kind, season=season)
                self.assertEqual(len(vertices), 12)
                self.assertEqual(len(triangles), 6)
                self.assertEqual(len(colors), 12)
                self.assertEqual(len(overrides), 3)
                self.assertEqual({entry[2] for entry in ranges}, {"plant_" + kind})
                for start, uv in overrides:
                    self.assertEqual(set(uv), {(0., 0.), (0., 1.), (1., 0.), (1., 1.)})
                    # PNG rows begin at the top, so the lowest vertices use v=1.
                    self.assertEqual([value[1] for value in uv], [1., 1., 0., 0.])
                    self.assertLess(vertices[start][2], vertices[start + 2][2])
                seasonal_colors.append(colors[0])
            self.assertEqual(len(set(seasonal_colors)), 1 if kind == "flowers" else 3)
            heights.append(height)
        self.assertGreater(heights[0], heights[1])
        self.assertGreater(heights[1], heights[2])

    def test_combined_style_exports_distinct_mesh_and_billboard_instances(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pbf = root / "trees.osm.pbf"
            with osmium.SimpleWriter(str(pbf)) as writer:
                writer.add_node(osmium.osm.mutable.Node(id=1, location=(120, 31)))
                writer.add_node(osmium.osm.mutable.Node(id=2, location=(120.002, 31.002)))
                writer.add_node(osmium.osm.mutable.Node(id=3, location=(120.0005, 31.0005),
                                                       tags={"natural": "tree"}))
                writer.add_node(osmium.osm.mutable.Node(id=4, location=(120.0015, 31.0015),
                                                       tags={"natural": "tree"}))
                writer.add_node(osmium.osm.mutable.Node(id=5, location=(120, 31.002)))
                writer.add_node(osmium.osm.mutable.Node(id=6, location=(120.002, 31.002)))
                writer.add_way(osmium.osm.mutable.Way(id=1, nodes=[1, 2, 6, 5, 1],
                                                     tags={"leisure": "park"}))
            for fmt in ("glb", "b3dm"):
                with self.subTest(fmt=fmt):
                    output = root / fmt
                    report = scene.build(pbf, output, out_format=fmt, plant_style="both",
                                         plant_types=("shrub", "flowers"), tree_mode="custom",
                                         tree_types=("round",))["elements"]
                    elements = output / "elements"
                    metadata = json.loads((elements / report["metadata"]).read_text(encoding="utf-8"))
                    tagged = [item["properties"] for item in metadata["features"]
                              if item["properties"]["source"].startswith("node/")
                              and not item["properties"].get("plant_cluster")]
                    generated = [item["properties"] for item in metadata["features"]
                                 if item["properties"].get("plant_cluster")]
                    self.assertEqual(len(tagged), 2)
                    self.assertTrue(generated)
                    all_tree_instances = tagged + generated
                    self.assertTrue(all("plant_styles" in props for props in all_tree_instances))
                    self.assertEqual({tuple(props["plant_styles"]) for props in all_tree_instances},
                                     {("mesh",), ("billboard",)})
                    self.assertTrue(all(len(props["plant_styles"]) == 1 for props in all_tree_instances))
                    self.assertTrue(all(props["plant_styles"] == ["billboard"] for props in generated))
                    self.assertTrue(all(props["selected_plant_styles"] == ["mesh", "billboard"]
                                        for props in all_tree_instances))
                    tree_models = [item["properties"] for item in metadata["features"]
                                   if item["properties"]["source"].startswith(("node/", "generated_tree/"))]
                    mesh_tree_count = sum(
                        props.get("tree_type") == "round" and props.get("plant_styles") == ["mesh"]
                        for props in tree_models
                    )
                    self.assertEqual(report["tree_type_counts"], {"round": mesh_tree_count})
                    self.assertEqual(report["plant_type_counts"]["tree"],
                                     sum(props.get("plant_type") == "tree" for props in tree_models))
                    self.assertTrue(all(props["cluster_size"] >= 3 for props in generated))
                    self.assertGreater(report["generated_understory_instances"],
                                       report["generated_understory_clusters"])
                    # Verify both visual representations exist in exported tree tiles without overlap per instance.
                    observed = {"mesh": 0, "billboard": 0}
                    for path in elements.glob("tree*." + fmt):
                        document, _blob = gltf_data(path)
                        materials = {material.get("name") for material in document.get("materials", [])}
                        if "foliage_surface" in materials:
                            observed["mesh"] += 1
                        if "plant_tree_surface" in materials:
                            observed["billboard"] += 1
                    self.assertGreater(observed["mesh"], 0)
                    self.assertGreater(observed["billboard"], 0)

    def test_exports_materials_uvs_selection_and_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pbf = root / "plants.osm.pbf"
            with osmium.SimpleWriter(str(pbf)) as writer:
                for ident, location in enumerate(((120, 31), (120.003, 31),
                                                   (120.003, 31.003), (120, 31.003)), 1):
                    writer.add_node(osmium.osm.mutable.Node(id=ident, location=location))
                writer.add_node(osmium.osm.mutable.Node(id=5, location=(120.0015, 31.0015),
                                                       tags={"natural": "tree"}))
                writer.add_way(osmium.osm.mutable.Way(id=1, nodes=[1, 2, 3, 4, 1],
                                                     tags={"leisure": "park"}))
            for output_format in ("glb", "b3dm"):
                output = root / output_format
                report = scene.build(pbf, output, out_format=output_format, plant_style="billboard",
                                     plant_types=("shrub", "flowers"), tree_season="autumn")
                result = report["elements"]
                self.assertEqual(result["plant_style"], "billboard")
                self.assertEqual(result["plant_types"], ["shrub", "flowers"])
                self.assertEqual(result["grass_style"], "natural")
                self.assertEqual(result["tree_season"], "autumn")
                elements = output / "elements"
                metadata = json.loads((elements / "element_metadata.geojson").read_text(encoding="utf-8"))
                plants = [item["properties"] for item in metadata["features"]
                          if item["properties"]["category"] == "tree"]
                self.assertEqual({item["plant_type"] for item in plants
                                  if item["source"].startswith("node/")}, {"tree"})
                self.assertEqual({item["plant_type"] for item in plants
                                  if item["source"].startswith("generated_understory/")}, {"shrub", "flowers"})
                observed = set()
                for path in elements.glob("tree*." + output_format):
                    document, blob = gltf_data(path)
                    for primitive in document["meshes"][0]["primitives"]:
                        material = document["materials"][primitive["material"]]
                        observed.add(material["name"])
                        self.assertEqual(material["alphaMode"], "MASK")
                        self.assertEqual(material["alphaCutoff"], .45)
                        self.assertTrue(material["doubleSided"])
                        texture_index = material["pbrMetallicRoughness"]["baseColorTexture"]["index"]
                        texture = document["textures"][texture_index]
                        sampler = document["samplers"][texture["sampler"]]
                        self.assertEqual((sampler["wrapS"], sampler["wrapT"]), (33071, 33071))
                        view = document["bufferViews"][document["images"][texture["source"]]["bufferView"]]
                        offset = view.get("byteOffset", 0)
                        rgba = png_pixels(blob[offset:offset + view["byteLength"]])
                        self.assertTrue(np.any(rgba[:, :, 3] == 0))
                        self.assertTrue(np.any(rgba[:, :, 3] == 255))
                        uv = accessor(document, blob, primitive["attributes"]["TEXCOORD_0"])
                        self.assertEqual(set(map(tuple, uv)), {(0., 0.), (0., 1.), (1., 0.), (1., 1.)})
                        indices = accessor(document, blob, primitive["indices"]).ravel()
                        colors = accessor(document, blob, primitive["attributes"]["COLOR_0"])[indices]
                        if material["name"] == "plant_flowers_surface":
                            self.assertTrue(np.allclose(colors, 1))
                        else:
                            self.assertTrue(np.all(colors < 1))
                self.assertEqual(observed, {"plant_tree_surface", "plant_shrub_surface", "plant_flowers_surface"})
                natural_images = []
                for path in elements.glob("green*." + output_format):
                    document, blob = gltf_data(path)
                    self.assertIn("green_natural_surface", {item["name"] for item in document["materials"]})
                    for image in document["images"]:
                        view = document["bufferViews"][image["bufferView"]]
                        offset = view.get("byteOffset", 0)
                        natural_images.append(blob[offset:offset + view["byteLength"]])
                self.assertTrue(natural_images)
                self.assertTrue(all(image == grass_texture() for image in natural_images))
                simple_output = root / (output_format + "_simple")
                simple_report = scene.build(pbf, simple_output, out_format=output_format,
                                            plant_style="billboard", plant_types=("flowers",),
                                            grass_style="simple")
                simple_result = simple_report["elements"]
                self.assertEqual(simple_result["plant_style"], "billboard")
                self.assertEqual(simple_result["plant_types"], ["flowers"])
                self.assertEqual(simple_result["grass_style"], "simple")
                simple_elements = simple_output / "elements"
                simple_metadata = json.loads((simple_elements / "element_metadata.geojson").read_text(encoding="utf-8"))
                generated = [item["properties"] for item in simple_metadata["features"]
                             if item["properties"]["source"].startswith("generated_understory/")]
                self.assertTrue(generated)
                self.assertEqual({item["plant_type"] for item in generated}, {"flowers"})
                simple_plant_materials = []
                for path in simple_elements.glob("tree*." + output_format):
                    document, _ = gltf_data(path)
                    for primitive in document["meshes"][0]["primitives"]:
                        material = document["materials"][primitive["material"]]
                        self.assertEqual(material["alphaMode"], "MASK")
                        simple_plant_materials.append(material["name"])
                self.assertEqual(set(simple_plant_materials), {"plant_tree_surface", "plant_flowers_surface"})
                simple_meshes = list(simple_elements.glob("green*." + output_format))
                self.assertTrue(simple_meshes)
                for path in simple_meshes:
                    document, blob = gltf_data(path)
                    material_names = {item["name"] for item in document["materials"]}
                    self.assertIn("green_surface", material_names)
                    self.assertNotIn("green_natural_surface", material_names)
                    for image in document["images"]:
                        view = document["bufferViews"][image["bufferView"]]
                        offset = view.get("byteOffset", 0)
                        data = blob[offset:offset + view["byteLength"]]
                        self.assertEqual(data, _ground_texture("green"))
                        self.assertNotIn(data, natural_images)


if __name__ == "__main__":
    unittest.main()
