"""At-grade SHP pavement ownership and paint suppression regressions."""
from collections import Counter
import unittest

from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import unary_union

import osm_scene_elements as mesh
from shp_scene_elements import _Part, _clean_road_junctions, _draw


def road(source, start, end, *, width=7., style="primary", height=.025, profile=None, **tags):
    axis = LineString([start, end])
    return _Part(source, style, axis.buffer(width / 2, quad_segs=5), height,
                 {"highway": style, "width": width, **tags}, axis, profile)


def draw_road(part):
    vertices, faces, colors = [], [], []
    _draw("road", part, vertices, faces, colors, [])
    assert len(vertices) == len(colors)
    top = part.height + .12
    surfaces, paint = [], []
    for face in faces:
        positions = [vertices[i] for i in face]
        if all(p[2] == top for p in positions):
            surfaces.append(Polygon([p[:2] for p in positions]))
        elif all(p[2] == top + .012 for p in positions):
            paint.append(Polygon([p[:2] for p in positions]))
    return surfaces, unary_union(paint)


class JunctionTests(unittest.TestCase):
    def assertSamePavement(self, original, parts):
        expected = unary_union([p.geom for p in original])
        actual = unary_union([p.geom for p in parts])
        self.assertLess(expected.symmetric_difference(actual).area, 1e-7)
        self.assertAlmostEqual(sum(p.geom.area for p in parts), actual.area, places=6)
        # Verify the rendered triangles, not just the preprocessed polygons.
        decks = [t for part in parts for t in draw_road(part)[0]]
        self.assertLess(actual.symmetric_difference(unary_union(decks)).area, 1e-7)
        self.assertAlmostEqual(sum(t.area for t in decks), actual.area, places=6)

    def test_cross_preserves_pavement_ids_and_clears_actual_marking_triangles(self):
        horizontal = road(7, (-40, 0), (40, 0))
        vertical = road(1, (0, -40), (0, 40), style="secondary", width=6.)
        parts = [vertical, horizontal]
        stats = Counter()
        _clean_road_junctions(parts, stats)
        self.assertSamePavement((horizontal, vertical), parts)
        self.assertEqual([p.source for p in parts], [1, 7])
        self.assertTrue(parts[1].geom.equals(horizontal.geom))
        self.assertEqual(stats["road_junction_marking_features"], 2)
        self.assertEqual(stats["road_junction_partitioned_features"], 1)
        self.assertEqual(stats["road_junction_overlap_pairs"], 1)
        central = box(-2.95, -3.45, 2.95, 3.45)
        for part in parts:
            _, paint = draw_road(part)
            self.assertGreater(paint.area, 0)
            self.assertLess(paint.intersection(central).area, 1e-8)
            self.assertAlmostEqual(part.road_walls.intersection(central).length, 0.)

    def test_t_near_endpoint_clears_the_join_but_retains_opposite_edge(self):
        through = road(1, (-30, 0), (30, 0), width=8.)
        branch = road(2, (0, .025), (0, 20), width=5.)
        parts = [through, branch]
        _clean_road_junctions(parts, Counter())
        self.assertSamePavement((through, branch), parts)
        _, paint = draw_road(parts[0])
        self.assertFalse(paint.intersects(Point(0, 3.78)))
        self.assertFalse(paint.intersects(Point(0, .09)))
        self.assertTrue(paint.intersects(Point(0, -3.78)))

    def test_offset_t_partitions_existing_pavement_without_snapping_axis(self):
        through = road(1, (-30, 0), (30, 0), width=8.)
        branch = road(2, (0, 20), (0, .6), width=5.)  # reversed source order
        parts = [branch, through]
        stats = Counter()
        _clean_road_junctions(parts, stats)
        self.assertSamePavement((through, branch), parts)
        self.assertIs(parts[0].line, branch.line)
        self.assertIs(parts[1].line, through.line)
        self.assertEqual(stats["road_junction_overlap_pairs"], 1)
        self.assertEqual(stats["road_junction_marking_features"], 2)
        _, paint = draw_road(parts[1])
        self.assertFalse(paint.intersects(Point(0, 3.78)))
        self.assertTrue(paint.intersects(Point(0, -3.78)))
        self.assertTrue(paint.intersects(Point(12, 3.78)))

    def test_shallow_motorway_link_end_cleans_paint_and_buried_wall(self):
        main = road(1, (-50, 0), (50, 0), style="motorway", width=8.)
        for offset in (0., 1.5, -.15):
            with self.subTest(offset=offset):
                ramp = road(2, (0, offset), (35, offset + 7), style="motorway_link", width=5.)
                parts = [ramp, main]
                stats = Counter()
                _clean_road_junctions(parts, stats)
                self.assertSamePavement((main, ramp), parts)
                self.assertTrue(parts[1].geom.equals(main.geom))
                self.assertIs(parts[0].line, ramp.line)
                self.assertEqual(stats["road_junction_marking_features"], 2)
                crossing_x = (3.78 - offset) * 5
                _, paint = draw_road(parts[1])
                self.assertFalse(paint.intersects(Point(crossing_x, 3.78)))
                self.assertTrue(paint.intersects(Point(crossing_x, -3.78)))
                self.assertTrue(paint.intersects(Point(-25, 3.78)))
                for part, other in ((parts[0], main), (parts[1], ramp)):
                    self.assertGreater(draw_road(part)[1].area, 0.)
                    self.assertAlmostEqual(part.road_walls.intersection(other.geom.buffer(-1e-5)).length, 0.)

    def test_split_motorway_node_keeps_a_shallow_ramp_distinct(self):
        left = road(1, (-50, 0), (0, 0), style="motorway", width=8.)
        right = road(2, (0, 0), (50, 0), style="motorway", width=8.)
        ramp = road(3, (0, 0), (35, 7), style="motorway_link", width=5.)
        only_branch = [right, ramp]
        _clean_road_junctions(only_branch, Counter())
        self.assertTrue(all(p.marking_mask is None for p in only_branch))
        parts = [left, right, ramp]
        _clean_road_junctions(parts, Counter())
        self.assertSamePavement((left, right, ramp), parts)
        _, paint = draw_road(parts[1])
        self.assertFalse(paint.intersects(Point(18, 3.78)))
        self.assertTrue(paint.intersects(Point(18, -3.78)))
        self.assertTrue(paint.intersects(Point(45, 3.78)))

    def test_split_records_clear_three_arms_but_straight_join_keeps_paint(self):
        left = road(1, (-25, 0), (0, 0))
        right = road(2, (0, 0), (25, 0))
        branch = road(3, (0, 0), (0, 20))
        parts = [left, right]
        _clean_road_junctions(parts, Counter())
        self.assertSamePavement((left, right), parts)
        self.assertTrue(all(p.marking_mask is None for p in parts))
        parts = [left, right, branch]
        _clean_road_junctions(parts, Counter())
        self.assertSamePavement((left, right, branch), parts)
        self.assertTrue(all(p.marking_mask is not None for p in parts))

    def test_parallel_unconnected_and_grade_separated_crossings_stay_unchanged(self):
        main = road(1, (-30, 0), (30, 0))
        for other in (
            road(2, (-30, 1), (30, 1)),  # overlapping buffers, distinct axes
            road(2, (0, 1), (0, 30)),    # ordinary T near miss exceeds the tighter gap
            road(2, (-15, .5), (15, .5)),  # frontage endpoints over the through deck
            road(2, (0, 1), (30, 1), style="primary_link"),  # parallel ramp frontage
            road(2, (0, 1.6), (30, 1.8), style="primary_link"),  # not converging enough
            road(2, (0, .3), (0, 30), style="primary_link", tunnel="yes"),
            road(2, (0, .3), (0, 30), style="primary_link", bridge="yes"),
            road(2, (0, -30), (0, 30), height=4.5, bridge="yes"),
            road(2, (0, -30), (0, 30), layer=1),
            road(2, (0, -30), (0, 30), location="elevated"),
            road(2, (0, -30), (0, 30), profile={"ends": {"samples": ((0, 4.5), (60, .145))}}),
            road(2, (0, -30), (0, 30), style="trunk_link"),
            road(2, (0, -30), (0, 30), style="footway"),
            road(2, (0, -30), (0, 30), junction="roundabout"),
            road(2, (0, -30), (0, 30), style="motorway"),
        ):
            with self.subTest(other=other):
                parts = [main, other]
                stats = Counter()
                _clean_road_junctions(parts, stats)
                self.assertIs(parts[0], main)
                self.assertIs(parts[1], other)
                self.assertEqual(stats["road_junction_overlap_pairs"], 0)

    def test_motorway_without_a_terminating_link_stays_unchanged(self):
        motorway = road(1, (-40, 0), (40, 0), style="motorway", width=8.)
        for other in (
            road(2, (0, 0), (0, 25)),
            road(2, (0, -10), (0, 25), style="motorway_link"),
            road(2, (0, -.8), (25, .8), style="motorway_link"),  # interior crossing
            road(2, (0, 0), (0, 25), style="motorway_link", layer=-1),
            road(2, (0, 0), (0, 25), style="motorway_link", junction="roundabout"),
            road(2, (0, 0), (0, 25), style="motorway_link", profile={"ends": {}}),
        ):
            with self.subTest(other=other):
                parts = [motorway, other]
                _clean_road_junctions(parts, Counter())
                self.assertIs(parts[0], motorway)
                self.assertIs(parts[1], other)

    def test_shared_renderer_defaults_still_emit_full_solid(self):
        vertices, faces, colors = [], [], []
        geom = box(-1, -1, 1, 1)
        mesh._append_solid(vertices, faces, geom, 0., 1., colors, (.1, .2, .3))
        self.assertEqual(len(faces), 10)  # two roof triangles plus eight side triangles
        self.assertEqual(len(vertices), len(colors))


if __name__ == "__main__":
    unittest.main()
