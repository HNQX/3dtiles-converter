import json
import math
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from pyproj import CRS, Transformer
import shapefile

from shapely.geometry import box
from shapely.ops import unary_union

from shp_scene_elements import _Part, _partition_water_areas, build_layer


def _rect(west, south, east, north, *, hole=False):
    ring = [(west, south), (west, north), (east, north), (east, south), (west, south)]
    return list(reversed(ring)) if hole else ring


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


class TestShpSceneElements(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _source(self, stem, shape_type, fields, rows, crs=4326, encoding="utf-8", cpg=None):
        path = self.root / f"{stem}.shp"
        with shapefile.Writer(str(path), shapeType=shape_type, encoding=encoding) as writer:
            for name in fields:
                writer.field(name, "C", size=30)
            for geom, attrs in rows:
                if shape_type == 3:
                    writer.line(geom)
                elif shape_type == 5:
                    writer.poly(geom)
                elif shape_type == 1:
                    writer.point(*geom)
                elif shape_type == 8:
                    writer.multipoint(geom)
                writer.record(*attrs)
        path.with_suffix(".prj").write_text(CRS.from_epsg(crs).to_wkt(), encoding="utf-8")
        if cpg:
            path.with_suffix(".cpg").write_text(cpg, encoding="ascii")
        return path

    def _tiles(self, output):
        return json.loads((output / "tileset.json").read_text(encoding="utf-8"))

    def test_water_overlap_keeps_open_water_and_nonoverlapping_wetland(self):
        from collections import Counter

        open_water = _Part(4, 'riverbank', box(0, 0, 12, 12), .064, {})
        inner_wetland = _Part(0, 'wetland', box(1, 1, 2, 2), .060, {})
        partial_wetland = _Part(1, 'wetland', box(10, 0, 15, 10), .060, {})
        second_water = _Part(9, 'water', box(8, 5, 13, 8), .064, {})
        source = [inner_wetland, partial_wetland, second_water, open_water]
        stats = Counter()
        parts = list(_partition_water_areas(source, stats))
        self.assertEqual([p.source for p in parts], [4, 9, 1])
        self.assertEqual(parts[-1].geom.area, 27)
        coverage = unary_union([p.geom for p in parts])
        self.assertEqual(sum(p.geom.area for p in parts), coverage.area)
        self.assertTrue(coverage.equals(unary_union([p.geom for p in source])))
        self.assertEqual(stats['water_overlap_fully_covered'], 1)

    def test_tunnel_portal_has_one_owner_across_spatial_fragments(self):
        from collections import Counter
        from shapely.geometry import LineString
        from shp_scene_elements import _append_tunnel_portals
        calls = Counter()
        def count(part, *args):
            for end, _ in part.tags.get('tunnel_portals', ()):
                calls[(part.source, end)] += 1
            return _append_tunnel_portals(part, *args)
        path = self._source('tunnel-seam', 3, ('fclass', 'tunnel', 'layer'), [
            ([[(106.559, 29.55), (106.56, 29.55)]], ('primary', 'F', '0')),
            ([[(106.56, 29.55), (106.566, 29.55)]], ('primary', 'T', '-1')),
        ])
        with patch('shp_scene_elements._append_tunnel_portals', side_effect=count):
            result = build_layer(path, 'road', self.root / 'tunnel-seam-output', tile_size=32, workers=1)
        self.assertGreater(result['geometry_cells'], 1)
        self.assertEqual(result['road_tunnel_portals'], 1)
        self.assertEqual(sum(calls.values()), 1)

    def test_road_full_extent_layers_and_style(self):
        path = self._source("roads", 3, ("fclass", "bridge", "tunnel", "layer", "oneway"), [
            ([[(106.56, 29.55), (106.561, 29.5502)]], ("primary", "F", "F", "0", "B")),
            ([[(107.20, 29.56), (107.201, 29.5602)]], ("primary_link", "T", "F", "1", "F")),
            ([[(108.20, 29.57), (108.201, 29.5702)]], ("footway", "F", "T", "-1", "B")),
        ])
        out = self.root / "road"
        result = build_layer(path, "road", out)
        self.assertEqual(result["features"], 3)
        self.assertEqual(result["source_records"], 3)
        self.assertEqual(result["bridge_segments"], 1)
        self.assertEqual(result["road_tunnel_depth_estimates"], 1)
        self.assertEqual(result["road_tunnel_features"], 1)
        self.assertLess(result["region"][4], -5)
        metadata = json.loads((out / result['metadata']).read_text(encoding='utf-8'))
        self.assertFalse(metadata['surveyed_elevations'])
        self.assertEqual(metadata['tunnels'][0]['tunnel'], 'yes')
        self.assertEqual(result["category_counts"], {"primary": 1, "primary_link": 1, "footway": 1})
        self.assertGreater(math.degrees(result["region"][2]), 107.2)
        self.assertGreater(result["region"][5], 4.5)
        tileset = self._tiles(out)
        self.assertEqual(tileset["asset"]["version"], "1.0")
        for leaf in _leaves(tileset["root"]):
            tile_path = out / leaf["content"]["uri"]
            self.assertEqual(tile_path.read_bytes()[:4], b"b3dm")
            self.assertIn("COLOR_0", _glb_json(tile_path)["meshes"][0]["primitives"][0]["attributes"])
        clip = build_layer(path, "road", self.root / "clipped", clip_bbox=(106.5, 29.5, 106.7, 29.6))
        self.assertEqual(clip["features"], 1)

    def test_road_bridge_approach_matches_shared_endpoint_not_crossings(self):
        end = (106.56, 29.55)
        source = self._source("approaches", 3, ("fclass", "bridge", "layer"), [
            ([[(106.558, 29.55), end]], ("primary", "T", "1")),
            ([[end, (106.562, 29.55)]], ("primary", "F", "0")),
            ([[(106.559, 29.549), (106.559, 29.551)]], ("primary", "F", "0")),
            ([[(106.558, 29.55), (106.558, 29.552)]], ("primary", "F", "0")),
        ])
        from shp_scene_elements import _road_approaches

        captured = []
        def capture(parts, stats):
            _road_approaches(parts, stats)
            captured.extend(parts)

        with patch("shp_scene_elements._road_approaches", side_effect=capture):
            result = build_layer(source, "road", self.root / "approach_tiles", pack_cells=4)
        self.assertEqual(result["road_approach_features"], 1)
        self.assertEqual(result["features"], 4)
        bridge, approach, crossing, perpendicular = captured
        self.assertIsNone(bridge.profile)
        self.assertIsNone(crossing.profile)
        self.assertIsNone(perpendicular.profile)
        from osm_scene_elements import _profile_value

        profile = approach.profile["ends"]
        self.assertAlmostEqual(_profile_value(approach.line, approach.line.coords[0], profile), bridge.height + .28)
        self.assertAlmostEqual(_profile_value(approach.line, approach.line.coords[-1], profile), approach.height + .12)
        self.assertEqual(result.get("mesh_failures", 0), 0)

    def test_water_mask_preserves_polygon_holes_and_only_draws_gaps(self):
        area = self._source("water", 5, ("fclass",), [
            ([_rect(106.55, 29.55, 106.555, 29.555),
              _rect(106.551, 29.551, 106.552, 29.552, hole=True)], ("reservoir",)),
            ([_rect(106.56, 29.55, 106.565, 29.555)], ("wetland",)),
        ])
        lines = self._source("waterline", 3, ("fclass",), [
            ([[(106.553, 29.554), (106.554, 29.554)]], ("stream",)),  # fully covered
            ([[(106.5512, 29.5515), (106.5518, 29.5515)]], ("stream",)),  # in hole
            ([[(106.5540, 29.553), (106.5570, 29.553)]], ("river",)),  # partial cover
        ])
        out = self.root / "water_line"
        result = build_layer(lines, "water_line", out, out_format="glb", water_masks=(area,), water_width=3.)
        self.assertEqual(result["features"], 2)
        self.assertEqual(result["water_lines_fully_covered"], 1)
        self.assertEqual(result["water_lines_masked"], 2)
        self.assertEqual(result["category_counts"], {"stream": 1, "river": 1})
        self.assertEqual(self._tiles(out)["asset"]["version"], "1.1")
        area_result = build_layer(area, "water_area", self.root / "water_area")
        self.assertEqual(area_result["category_counts"], {"reservoir": 1, "wetland": 1})

    def test_rail_subway_monorail_and_projected_crs(self):
        project = Transformer.from_crs(4326, 32648, always_xy=True).transform
        rows = [([[(106.56, 29.55), (106.561, 29.55)]], ("monorail", "T", "F")),
                ([[(106.56, 29.552), (106.561, 29.552)]], ("subway", "F", "T")),
                ([[(106.56, 29.554), (106.561, 29.554)]], ("rail", "F", "T"))]
        rows = [([[project(*xy) for xy in lines[0]]], attrs) for lines, attrs in rows]
        source = self._source("rail", 3, ("fclass", "bridge", "tunnel"), rows, 32648)
        result = build_layer(source, "rail", self.root / "built")
        self.assertEqual(result["category_counts"], {"monorail": 1, "subway": 1})
        self.assertEqual(result["underground_subway_surface_projections"], 1)
        self.assertEqual(result["source_crs"], "EPSG:32648")
        self.assertAlmostEqual(math.degrees(result["region"][0]), 106.56, places=4)
        self.assertGreater(result["region"][5], 4.75)

    def test_poi_cpg_autostyle_and_point_batches(self):
        source = self._source("公共设施", 8, ("category", "typecode"), [
            ([(106.56, 29.55), (106.5601, 29.55)], ("公交车站", "")),
            ([(106.5602, 29.55)], ("出入口", "150501")),
        ], encoding="cp936", cpg="936")
        out = self.root / "poi"
        result = build_layer(source, "poi", out, out_format="glb", tile_size=1024)
        self.assertEqual(result["category_counts"], {"bus_stop": 1, "subway_entrance": 1})
        self.assertEqual(result["features"], 2)  # source records, not model count
        leaf = max(_leaves(self._tiles(out)["root"]), key=lambda leaf: leaf["extras"]["featureCount"])
        primitive = _glb_json(out / leaf["content"]["uri"])["meshes"][0]["primitives"][0]
        self.assertIn("_FEATURE_ID_0", primitive["attributes"])
        self.assertIn("EXT_mesh_features", primitive["extensions"])

    def test_transit_models_have_distinct_top_facing_markers(self):
        from shapely.geometry import Point
        from shp_scene_elements import _Part, _draw

        markers = {}
        for style, expected_width, model_top in (("bus_stop", 4.2, 3.35), ("subway_entrance", 5.0, 3.30)):
            with self.subTest(style=style):
                x, y = 37., -42.
                vertices, triangles, colors, textures = [], [], [], []
                _draw("poi", _Part(0, style, Point(x, y), 0, {}), vertices, triangles, colors, textures)
                self.assertEqual(len(vertices), len(colors))
                self.assertLess(min(v[2] for v in vertices), .2)  # grounded model retained
                marker = [v for v in vertices if v[2] > model_top + .24]
                self.assertAlmostEqual(min(v[0] for v in marker), x - expected_width / 2)
                self.assertAlmostEqual(max(v[0] for v in marker), x + expected_width / 2)
                self.assertAlmostEqual(max(v[1] for v in marker) - min(v[1] for v in marker), expected_width)
                flat_top = [[vertices[i] for i in triangle] for triangle in triangles
                            if all(vertices[i][2] > model_top + .634 for i in triangle)]
                self.assertGreaterEqual(len(flat_top), 8)
                # The glyph is front-facing when viewed from above.
                for a, b, c in flat_top:
                    self.assertGreater((b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]), 0.)
                markers[style] = set(color for v, color in zip(vertices, colors) if v[2] > model_top + .5)
        self.assertNotEqual(markers["bus_stop"], markers["subway_entrance"])

    def test_green_style_and_invalid_inputs(self):
        source = self._source("parks", 5, ("fclass",), [
            ([_rect(106.55 + i * .001, 29.55, 106.5509 + i * .001, 29.551)], (style,))
            for i, style in enumerate(("park", "grass", "farmland", "industrial"))
        ])
        result = build_layer(source, "green", self.root / "green")
        self.assertEqual(result["category_counts"], {"park": 1, "grass": 1, "farmland": 1})
        self.assertEqual(result["non_green_records_omitted"], 1)
        with self.assertRaisesRegex(ValueError, "role road requires"):
            build_layer(source, "road", self.root / "wrong")
        source.with_suffix(".prj").unlink()
        with self.assertRaisesRegex(ValueError, "missing .prj"):
            build_layer(source, "green", self.root / "wrong")

    def test_neighbor_packing_preserves_water_material_geometry_and_bounds(self):
        source = self._source("ponds", 5, ("fclass",), [
            ([_rect(106.56 + dx, 29.55, 106.5601 + dx, 29.5501)], ("reservoir",))
            for dx in (-.004, -.001, .001, .004)
        ])
        for fmt in ("b3dm", "glb"):
            results = []
            for pack in (1, 4):
                out = self.root / f"{fmt}_{pack}"
                stats = build_layer(source, "water_area", out, out_format=fmt, pack_cells=pack)
                vertices = indices = feature_count = 0
                for leaf in _leaves(self._tiles(out)["root"]):
                    doc = _glb_json(out / leaf["content"]["uri"])
                    prim, = doc["meshes"][0]["primitives"]
                    self.assertNotIn("images", doc)
                    self.assertEqual(doc['materials'][prim['material']]['name'], 'water_deep_surface')
                    self.assertIn("TEXCOORD_0", prim["attributes"])
                    self.assertIn('_WATER', prim['attributes'])
                    feature_semantic = "_BATCHID" if fmt == "b3dm" else "_FEATURE_ID_0"
                    self.assertIn(feature_semantic, prim["attributes"])
                    count = doc["accessors"][prim["attributes"]["POSITION"]]["count"]
                    self.assertEqual(doc["accessors"][prim["attributes"][feature_semantic]]["count"], count)
                    accessor = doc["accessors"][prim["indices"]]
                    self.assertLess(accessor["max"][0], count)
                    vertices += count
                    indices += accessor["count"]
                    feature_count += leaf["extras"]["featureCount"]
                results.append((stats, vertices, indices, feature_count))
            (plain, *plain_counts), (packed, *packed_counts) = results
            self.assertEqual(plain["tiles"], 4)
            self.assertEqual(packed["tiles"], 2)
            self.assertEqual(packed["geometry_cells"], 4)
            self.assertEqual(packed["packing_cell_m"], 1024)
            self.assertEqual(plain_counts, packed_counts)
            self.assertEqual(plain["region"], packed["region"])
            self.assertEqual(plain["category_counts"], packed["category_counts"])

    def test_dense_packing_splits_without_losing_triangle_or_texture_offsets(self):
        rows = [([_rect(106.56 + d, 29.55, 106.5601 + d, 29.5501)], ("reservoir",))
                for d in (0, .0002, .0004)]
        # Keep the three rendered polygons on one side of the projection origin.
        rows.append(([_rect(106.55, 29.54, 106.5501, 29.5401)], ("reservoir",)))
        source = self._source("dense", 5, ("fclass",), rows)
        out = self.root / "dense_packed"
        with patch("shp_scene_elements.MAX_TILE_TRIANGLES", 3):
            result = build_layer(source, "water_area", out, out_format="glb",
                                 clip_bbox=(106.559, 29.549, 106.562, 29.552))
        self.assertEqual(result["packing_cells"], 1)
        self.assertEqual(result["tiles"], 3)
        self.assertEqual(result["features"], 3)
        self.assertEqual(result["oversized_mesh_parts"], 0)
        for leaf in _leaves(self._tiles(out)["root"]):
            doc = _glb_json(out / leaf["content"]["uri"])
            prim, = doc["meshes"][0]["primitives"]
            index = doc["accessors"][prim["indices"]]
            self.assertEqual(index["count"], 6)
            self.assertEqual(index["min"], [0])
            positions = doc["accessors"][prim["attributes"]["POSITION"]]
            self.assertEqual(index["max"], [positions["count"] - 1])
            self.assertIn("TEXCOORD_0", prim["attributes"])
            self.assertEqual(leaf["extras"]["featureCount"], 1)
        with self.assertRaisesRegex(ValueError, "pack_cells"):
            build_layer(source, "water_area", self.root / "invalid", pack_cells=0)

    def test_sparse_layer_has_bounded_spatial_hierarchy(self):
        source = self._source("points", 1, ("category",), [
            ((106.55 + i * .001, 29.55), ("plain",)) for i in range(54)
        ])
        out = self.root / "points_out"
        result = build_layer(source, "poi", out, tile_size=32, pack_cells=1)
        root = self._tiles(out)["root"]
        self.assertLess(len(root["children"]), 24)
        self.assertEqual(len(list(_leaves(root))), 54)
        self.assertEqual(result["tiles"], 54)
        self.assertEqual(result["features"], 54)


if __name__ == "__main__":
    unittest.main()
