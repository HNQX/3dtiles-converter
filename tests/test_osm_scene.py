"""Regression coverage for OSM fusion and its generated Cesium preview."""
from collections import Counter
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from pyproj import CRS, Transformer
from shapely.geometry import Polygon, box
from shapely.ops import transform, unary_union

import osm_city_scene as scene
from osm_preview import write_preview
from scene_run import CACHE_NAME, LOG_NAME
import scene_run


def osm(geometry, tags=None, source_id="way/1", part=False):
    return {"geometry": geometry, "tags": tags or {"building": "yes"},
            "osm_id": source_id, "is_building": True, "is_part": part}


class OsmSceneTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.project = Transformer.from_crs(4326, CRS.from_proj4(
            "+proj=aeqd +lat_0=31.3 +lon_0=120.6 +datum=WGS84 +units=m"), always_xy=True)
        self.footprint = box(120.6, 31.3, 120.601, 31.301)
        self.stats = Counter(height_field="Height")

    def fuse(self, buildings, surveyed=(), ground_roads=()):
        return scene.fuse_buildings(buildings, surveyed, self.project, self.stats,
                                    ground_road_footprints=ground_roads)

    def test_primary_ground_road_clearance_cuts_small_shp_collision_only(self):
        import osmium
        from osm_scene_elements import load_primary_ground_road_footprints

        pbf = self.root / "road_clearance.osm.pbf"
        nodes = [
            osmium.osm.mutable.Node(id=1, location=(120.599, 31.3005)),
            osmium.osm.mutable.Node(id=2, location=(120.601, 31.3005)),
            osmium.osm.mutable.Node(id=3, location=(120.599, 31.3007)),
            osmium.osm.mutable.Node(id=4, location=(120.601, 31.3007)),
            osmium.osm.mutable.Node(id=5, location=(120.599, 31.3009)),
            osmium.osm.mutable.Node(id=6, location=(120.601, 31.3009)),
        ]
        ways = [
            osmium.osm.mutable.Way(id=10, nodes=[1, 2], tags={"highway": "primary"}),
            osmium.osm.mutable.Way(id=11, nodes=[3, 4], tags={"highway": "primary", "bridge": "yes"}),
            osmium.osm.mutable.Way(id=12, nodes=[5, 6], tags={"highway": "primary", "layer": "-1"}),
        ]
        with osmium.SimpleWriter(str(pbf)) as writer:
            for node in nodes:
                writer.add_node(node)
            for way in ways:
                writer.add_way(way)
        roads = load_primary_ground_road_footprints(
            pbf, box(120.598, 31.299, 120.602, 31.301), self.project, Counter())
        self.assertEqual([road["source"] for road in roads], ["way/10"])
        road = roads[0]["geometry"]
        small = box(120.59995, 31.3002, 120.60005, 31.3008)
        result = self.fuse([], [{"geometry": small, "height": 12, "source_id": "shp/small"}], roads)
        result_metric = transform(self.project.transform, result[0]["geometry"])
        self.assertLess(result_metric.intersection(road).area, 1e-8)
        self.assertGreater(result_metric.area, 0)
        self.assertEqual(result[0]["properties"]["height_m"], 12)

        large = box(120.5995, 31.30045, 120.6005, 31.30055)
        untouched = self.fuse([], [{"geometry": large, "height": 12, "source_id": "shp/large"}], roads)
        self.assertTrue(untouched[0]["geometry"].equals_exact(large, 1e-9))
        self.assertEqual(self.stats["ground_road_clearance_buildings"], 1)

    def test_underground_station_is_omitted_with_or_without_surveyed_footprint(self):
        station = osm(self.footprint, {"building": "yes", "railway": "station",
                                      "station": "subway", "layer": "-1"})
        for surveyed in ([], [{"geometry": self.footprint, "height": 12,
                               "source_id": "shp/0"}]):
            with self.subTest(surveyed=bool(surveyed)):
                self.assertEqual(self.fuse([station], surveyed), [])

    def test_surface_station_and_subway_entrance_remain_buildings(self):
        for tags in ({"building": "train_station", "railway": "station"},
                     {"building": "yes", "railway": "station", "station": "subway",
                      "location": "overground"},
                     {"building": "yes", "railway": "subway_entrance", "layer": "-1"}):
            with self.subTest(tags=tags):
                self.assertEqual(len(self.fuse([osm(self.footprint, tags)])), 1)

    def test_underground_part_does_not_cut_surface_building(self):
        underground = osm(self.footprint, {"building:part": "yes", "location": "underground"},
                          source_id="way/2", part=True)
        result = self.fuse([osm(self.footprint), underground])
        self.assertEqual(len(result), 1)
        self.assertTrue(result[0]["geometry"].equals_exact(self.footprint, 1e-8))

    def test_height_units_invalid_values_and_estimation(self):
        for value, expected in (("20 m", 20), ("10 ft", 3.048), ("12,5", 12.5), ("8'", 2.4384)):
            with self.subTest(value=value):
                self.assertAlmostEqual(scene.parse_height(value), expected)
        for value in (None, "", "nan", "inf", "-1", 0, "12;15", "12 bananas"):
            with self.subTest(value=value):
                self.assertIsNone(scene.parse_height(value))
        result = self.fuse([osm(self.footprint, {"building": "school", "building:levels": "3"})])
        props = result[0]["properties"]
        self.assertAlmostEqual(props["height_m"], 10.8)
        self.assertEqual(props["height_source"], "osm:building:levels")
        self.assertEqual(props["function"], "school")

    def test_shp_height_and_footprint_are_authoritative(self):
        result = self.fuse([osm(self.footprint, {"building": "office", "height": "90"})], [
            {"geometry": self.footprint, "height": 18.2, "source_id": "shp/0"}])
        self.assertEqual(len(result), 1)
        props = result[0]["properties"]
        self.assertEqual(props["height_m"], 18.2)
        self.assertEqual(props["height_source"], "shp:Height")
        self.assertEqual(props["function"], "office")
        self.assertEqual(props["matched_osm_ids"], ["way/1"])
        self.assertTrue(result[0]["geometry"].equals_exact(self.footprint, 1e-9))

    def test_one_osm_body_split_across_two_shp_features_is_not_duplicated(self):
        left = box(120.6, 31.3, 120.6005, 31.301)
        right = box(120.6005, 31.3, 120.601, 31.301)
        result = self.fuse([osm(self.footprint)], [
            {"geometry": left, "height": 12, "source_id": "shp/0"},
            {"geometry": right, "height": 15, "source_id": "shp/1"}])
        self.assertEqual(len(result), 2)
        self.assertTrue(all(f["properties"]["source"] == "shp" for f in result))
        self.assertEqual(self.stats["osm_matching_multiple_shp"], 1)

    def test_partial_overlap_keeps_only_uncovered_osm_geometry(self):
        surveyed = box(120.6, 31.3, 120.6005, 31.301)
        result = self.fuse([osm(self.footprint)], [
            {"geometry": surveyed, "height": 21, "source_id": "shp/0"}])
        self.assertEqual(len(result), 2)
        metric = [transform(self.project.transform, f["geometry"]) for f in result]
        self.assertLess(metric[0].intersection(metric[1]).area, 0.01)
        self.assertAlmostEqual(unary_union(metric).area,
                               transform(self.project.transform, self.footprint).area, delta=0.05)

    def test_holes_survive_fusion_and_ring_export(self):
        hole = box(120.6003, 31.3003, 120.6007, 31.3007)
        courtyard = Polygon(self.footprint.exterior.coords, [hole.exterior.coords])
        result = self.fuse([osm(courtyard)])
        geometry = result[0]["geometry"]
        self.assertEqual(len(geometry.interiors), 1)
        self.assertEqual(len(scene._rings(geometry)), 2)
        self.assertFalse(geometry.contains(hole.representative_point()))

    def test_function_classification_is_independent_of_height(self):
        for tags, expected in (({"amenity": "hospital"}, "hospital"),
                               ({"building": "school"}, "school"),
                               ({"office": "company"}, "office"),
                               ({"building": "apartments"}, "residential"),
                               ({"building": "yes"}, "unknown")):
            with self.subTest(tags=tags):
                self.assertEqual(scene.classify_function(tags), expected)
        result = self.fuse([osm(self.footprint, {"building": "school", "height": "85"})])
        self.assertEqual(result[0]["properties"]["function"], "school")
        self.assertEqual(result[0]["properties"]["morphology"], "highrise")

    def test_invalid_bbox_is_logged_without_publishing_and_missing_crs_is_rejected(self):
        for bbox in ((2, 1, 1, 2), (0, 0, 1), (0, 0, float("nan"), 2), (-181, 0, 1, 2)):
            with self.subTest(bbox=bbox), self.assertRaises(ValueError):
                scene.build("missing.pbf", self.root / "out", bbox=bbox)
        output = self.root / "out"
        self.assertEqual([path.name for path in output.iterdir()], [LOG_NAME])
        log = [json.loads(line) for line in (output / LOG_NAME).read_text(encoding="utf-8").splitlines()]
        self.assertEqual([record["status"] for record in log if record["event"] == "finish"], ["failed"] * 4)
        self.assertEqual(list((self.root / CACHE_NAME).glob("*.run-*")), [])
        with self.assertRaisesRegex(ValueError, "prj"):
            scene.load_shp(self.root / "missing.shp", "Height", self.footprint, self.stats)

    def test_all_three_building_styles_generate_tiles(self):
        for style in ("white", "futuristic", "dark"):
            with self.subTest(style=style), mock.patch.object(
                    scene, "load_osm", return_value=[osm(self.footprint)]):
                output = self.root / ("style-" + style)
                result = scene.build("unused.pbf", output, building_style=style,
                                     workers=1, include_elements=False)
                self.assertEqual(result["lod"], {"mode": "detail_only", "uri": "tileset.json"})
                manifest = json.loads((output / "scene_layers.json").read_bytes())
                self.assertEqual(manifest["lod"], result["lod"])
                self.assertFalse((output / "tileset.water-lod.json").exists())
                self.assertTrue((output / "buildings.tileset.json").is_file())

    def test_build_retries_after_mesh_failure(self):
        out = self.root / "retry"
        with mock.patch.object(scene, "load_osm", return_value=[osm(self.footprint)]), \
             mock.patch.object(scene, "build_features", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                scene.build("unused.pbf", out)
        self.assertFalse((out / "scene_report.json").exists())
        with mock.patch.object(scene, "load_osm", return_value=[osm(self.footprint)]):
            scene.build("unused.pbf", out, workers=1, include_elements=False)
            scene.build("unused.pbf", out, workers=1, include_elements=False)
        metadata = json.loads((out / "building_metadata.geojson").read_text(encoding="utf-8"))
        self.assertEqual(len(metadata["features"]), 1)
        self.assertTrue((out / "index.html").is_file())
        self.assertIn('`detail_only`', (out / 'readme.md').read_text(encoding='utf-8'))
        self.assertTrue((out / "scene_report.json").is_file())

    def make_existing_scene(self, directory, payload="previous"):
        directory.mkdir()
        (directory / "osm_scene_manifest.json").write_text(
            json.dumps({"generator": "osm_city_scene", "version": 1}), encoding="utf-8")
        (directory / "payload.txt").write_text(payload, encoding="utf-8")

    def fake_build(self, unused_source, output, *args):
        output = Path(output)
        output.mkdir()
        (output / "payload.txt").write_text("new", encoding="utf-8")
        (output / "tileset.json").write_text("{}", encoding="utf-8")
        (output / "scene_layers.json").write_text(json.dumps({
            "layers": [], "lod": {"mode": "detail_only", "uri": "tileset.json"},
        }), encoding="utf-8")
        return {"features": 1}

    def test_publication_rename_failure_rolls_back_existing_scene(self):
        output = self.root / "published"
        self.make_existing_scene(output)
        original_rename = Path.rename

        def fail_staging_rename(path, target):
            if ".staging-" in path.name:
                raise OSError("publish interrupted")
            return original_rename(path, target)

        with mock.patch.object(scene, "_build", side_effect=self.fake_build), \
             mock.patch("osm_preview.write_preview"), \
             mock.patch.object(Path, "rename", autospec=True, side_effect=fail_staging_rename):
            with self.assertRaisesRegex(OSError, "publish interrupted"):
                scene.build("unused.pbf", output)
        self.assertEqual((output / "payload.txt").read_text(), "previous")
        self.assertTrue(scene._is_scene_directory(output))
        self.assertEqual(list((self.root / CACHE_NAME).glob("*.run-*")), [])
        self.assertEqual(list((self.root / CACHE_NAME).glob("*.previous-*")), [])

    def test_preview_failure_preserves_existing_scene(self):
        output = self.root / "published"
        self.make_existing_scene(output)
        with mock.patch.object(scene, "_build", side_effect=self.fake_build), \
             mock.patch("osm_preview.write_preview", side_effect=ValueError("bad Cesium path")):
            with self.assertRaisesRegex(ValueError, "bad Cesium path"):
                scene.build("unused.pbf", output)
        self.assertEqual((output / "payload.txt").read_text(), "previous")
        self.assertEqual(list((self.root / CACHE_NAME).glob("*.run-*")), [])

    def test_backup_cleanup_failure_keeps_successful_publication(self):
        output = self.root / "published"
        self.make_existing_scene(output)
        original_rmtree = scene_run.shutil.rmtree

        def fail_backup_cleanup(path, *args, **kwargs):
            if ".previous-" in Path(path).name:
                raise PermissionError("backup in use")
            return original_rmtree(path, *args, **kwargs)

        with mock.patch.object(scene, "_build", side_effect=self.fake_build), \
             mock.patch("osm_preview.write_preview"), \
             mock.patch.object(scene_run.shutil, "rmtree", side_effect=fail_backup_cleanup):
            result = scene.build("unused.pbf", output)
        self.assertEqual(result["features"], 1)
        self.assertEqual((output / "payload.txt").read_text(), "new")
        backups = list((self.root / CACHE_NAME).glob("*.previous-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0] / "payload.txt").read_text(), "previous")

    def test_previous_scene_is_recovered_before_failed_retry(self):
        output = self.root / "published"
        previous = self.root / "published.previous-recovery"
        self.make_existing_scene(previous)
        with mock.patch.object(scene, "_build", side_effect=RuntimeError("retry interrupted")):
            with self.assertRaisesRegex(RuntimeError, "retry interrupted"):
                scene.build("unused.pbf", output)
        self.assertEqual((output / "payload.txt").read_text(), "previous")
        self.assertFalse(previous.exists())
        self.assertEqual(list((self.root / CACHE_NAME).glob("*.run-*")), [])

    def test_osm_glass_alpha_changes_facade_and_preserves_opaque_roof_details(self):
        from tests.test_building_textures import read_content
        for fmt in ("b3dm", "glb"):
            output = self.root / fmt
            with self.subTest(fmt=fmt), \
                 mock.patch.object(scene, "load_osm", return_value=[osm(self.footprint)]):
                scene.build("unused.pbf", output, out_format=fmt, workers=1, include_elements=False)
                tileset = json.loads((output / "buildings.tileset.json").read_text())
                for child in tileset["root"]["children"]:
                    gltf, binary, table = read_content(output / child["content"]["uri"])
                    primitives = gltf["meshes"][0]["primitives"]
                    wall, roof = primitives[:2]
                    facade_material = gltf["materials"][wall["material"]]
                    self.assertEqual(facade_material["alphaMode"], "BLEND")
                    self.assertAlmostEqual(facade_material["pbrMetallicRoughness"]["baseColorFactor"][3], 0.82)
                    for primitive in (roof, *primitives[3:]):
                        material = gltf["materials"][primitive["material"]]
                        self.assertEqual(material.get("alphaMode", "OPAQUE"), "OPAQUE")
                        self.assertEqual(material["pbrMetallicRoughness"].get("baseColorFactor", [1, 1, 1, 1])[3], 1)
                    self.assertGreater(len(primitives), 3)

    def test_osm_constrained_triangulation_fallback_preserves_courtyard(self):
        import shp_tiles
        from tests.test_building_textures import accessor, read_content
        import numpy as np
        courtyard = Polygon(self.footprint.exterior.coords,
                            [box(120.6003, 31.3003, 120.6007, 31.3007).exterior.coords])
        for fmt, geos_failure in (("b3dm", False), ("glb", False), ("b3dm", True)):
            output = self.root / ("fallback_" + fmt + str(geos_failure))
            from shapely import constrained_delaunay_triangles
            from shapely.errors import GEOSException
            triangulation = mock.Mock(side_effect=GEOSException("shell join")) if geos_failure else constrained_delaunay_triangles
            with self.subTest(fmt=fmt, geos_failure=geos_failure), \
                 mock.patch.object(shp_tiles, "_ear_clip", return_value=[]), \
                 mock.patch("shapely.constrained_delaunay_triangles", triangulation):
                result = shp_tiles.build_features([scene._rings(courtyard)], [15], str(output),
                    building_style="futuristic", out_format=fmt, workers=1, glass_alpha=0.82)
                self.assertEqual(result["degraded"], 0)
                tileset = json.loads((output / "tileset.json").read_text())
                for child in tileset["root"]["children"]:
                    gltf, binary, table = read_content(output / child["content"]["uri"])
                    roof = gltf["meshes"][0]["primitives"][1]
                    positions = accessor(gltf, binary, roof["attributes"]["POSITION"])
                    triangles = accessor(gltf, binary, roof["indices"]).reshape(-1, 3)
                    corners = positions[triangles]
                    area = np.linalg.norm(np.cross(corners[:, 1] - corners[:, 0],
                                                   corners[:, 2] - corners[:, 0]), axis=1).sum() / 2
                    expected = transform(self.project.transform, courtyard).area
                    self.assertAlmostEqual(area, expected, delta=expected * 0.01)

    def test_preview_uses_supported_lod_entry_without_loading_detail_siblings(self):
        for field, value in (("water_lod", {"entry": "tileset.water-lod.json"}),
                             ("lod", {"uri": "lod/tileset.json"})):
            with self.subTest(field=field):
                output = self.root / field
                entry = output / (value.get("entry") or value["uri"])
                entry.parent.mkdir(parents=True)
                entry.write_text("{}", encoding="utf-8")
                (output / "scene_report.json").write_text(json.dumps({field: value}), encoding="utf-8")
                page = write_preview(output).read_text(encoding="utf-8")
                self.assertIn('loadTileset(' + json.dumps(entry.relative_to(output).as_posix()), page)
                self.assertIn('if (layers.length && !true)', page)
                self.assertNotIn('__HAS_SCENE_LOD__', page)
                self.assertNotIn('__SCENE_ENTRY_JSON__', page)

    def test_detail_only_preview_keeps_category_controls(self):
        output = self.root / "detail-only"
        output.mkdir()
        (output / "tileset.json").write_text("{}", encoding="utf-8")
        (output / "scene_report.json").write_text(json.dumps(
            {"lod": {"mode": "detail_only", "uri": "tileset.json"}}), encoding="utf-8")
        page = write_preview(output).read_text(encoding="utf-8")
        self.assertIn('loadTileset("tileset.json"', page)
        self.assertIn('if (layers.length && !false)', page)

    def test_preview_local_resources_and_sidecar_merge(self):
        resources = self.root / "Cesium assets"
        resources.mkdir()
        (resources / "Cesium.js").write_text("", encoding="utf-8")
        page = write_preview(self.root / "scene", resources).read_text(encoding="utf-8")
        self.assertIn("../Cesium%20assets/Cesium.js", page)
        self.assertIn("window.sceneViewer = viewer", page)
        self.assertIn("locate.disabled = true", page)
        self.assertIn("await metadataReady;\n        locateButtons.forEach", page)
        self.assertIn("focusFeature(feature)", page)
        self.assertIn("window.sceneTileset = rootTileset;", page)
        self.assertNotIn("window.sceneTileset = tileset;", page)
        self.assertIn("Cesium.BoundingSphere.fromBoundingSpheres(spheres)", page)
        self.assertIn("viewer.camera.viewBoundingSphere(bounds,", page)
        self.assertIn("viewer.camera.lookAtTransform(Cesium.Matrix4.IDENTITY)", page)
        self.assertIn("Object.assign({}, properties || {}, matches[0].properties)", page)
        self.assertIn("EllipsoidTerrainProvider", page)
        self.assertIn("baseLayer: false", page)
        self.assertIn("CustomShaderTranslucencyMode.OPAQUE", page)
        self.assertIn("Assets/Textures/waterNormalsSmall.jpg", page)
        self.assertIn("fsInput.attributes.water", page)
        with self.assertRaises(ValueError):
            write_preview(self.root / "invalid", self.root / "missing")
        self.assertFalse((self.root / "invalid").exists())


if __name__ == "__main__":
    unittest.main()
