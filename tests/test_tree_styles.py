"""Tree selection and generated mesh regressions."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import numpy as np
import osmium

import osm_city_scene as scene
from osm_scene_elements import _append_tree, build_elements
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
                vertices, triangles, colors = [], [], []
                height = _append_tree(vertices, triangles, 0, 0, colors, seed=123, tree_type=style)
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
                self.assertTrue(any(tree["source"].startswith("generated_tree/") for tree in trees))
                types = {tree["tree_type"] for tree in trees}
                self.assertLessEqual(types, set(pool.split(",")) if pool else set(TREE_STYLES))
                if pool is None:
                    self.assertEqual(types, set(TREE_STYLES))
                if pool == "willow":
                    self.assertEqual(types, {"willow"})
                for tree in trees:
                    self.assertEqual(tree["tree_type_name"], TREE_STYLES[tree["tree_type"]])
                    self.assertGreater(tree["height_m"], 4)

    def test_build_validates_before_creating_output_and_forwards_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "scene"
            with self.assertRaises(ValueError):
                scene.build("unused", output, tree_mode="custom", tree_types="")
            self.assertFalse(output.exists())
            for options in ({"tree_color": "blue"}, {"tree_season": "winter"}):
                with self.assertRaises(ValueError):
                    scene.build("unused", output, **options)
                self.assertFalse(output.exists())
            with mock.patch.object(scene, "_publish", return_value={}) as publish:
                scene.build("unused", output, tree_mode="custom", tree_types="willow,round")
            self.assertEqual(publish.call_args.args[-4:],
                             ("custom", ("round", "willow"), "summer", "season"))


if __name__ == "__main__":
    unittest.main()
