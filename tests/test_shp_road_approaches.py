"""Bridge approaches through segmented SHP roads without inventing topology."""
from collections import Counter
import unittest

from shapely.geometry import LineString

from osm_scene_elements import _profile_value
from shp_scene_elements import _Part, _road_approaches, _elevated_road_joins


def road(start, end, height=.025, style="primary", layer=0):
    line = LineString([start, end])
    return _Part(0, style, line.buffer(3), height, {"layer": layer}, line)


def elevation(part, x, y=0):
    return _profile_value(part.line, (x, y), part.profile["ends"])


class ApproachChainTests(unittest.TestCase):
    def test_elevated_continuation_matches_height_and_cap_collar(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                low = road((0, 0), (170, 0), 4.5, style="trunk", layer=1)
                high = road((-110, 0), (0, 0), 8., style="trunk", layer=2)
                if reverse:
                    low = road((170, 0), (0, 0), 4.5, style="trunk", layer=1)
                parts = [high, low]
                stats = Counter()
                _elevated_road_joins(parts, stats)
                self.assertEqual(stats['road_elevated_join_features'], 1)
                self.assertIsNone(parts[0].profile)
                self.assertAlmostEqual(elevation(parts[1], 0), 8.28)
                self.assertAlmostEqual(elevation(parts[1], 2), 8.28)
                self.assertAlmostEqual(elevation(parts[1], 170), 4.78)
                self.assertGreater(elevation(parts[1], 30), elevation(parts[1], 40))

    def test_elevated_crossings_and_short_or_explicit_joins_are_not_guessed(self):
        for low in (road((0, 0), (0, 170), 4.5, style='trunk', layer=1),
                    road((0, 0), (20, 0), 4.5, style='trunk', layer=1),
                    road((.06, 0), (170, 0), 4.5, style='trunk', layer=1)):
            parts = [road((-110, 0), (0, 0), 8., style='trunk', layer=2), low]
            _elevated_road_joins(parts, Counter())
            self.assertTrue(all(p.profile is None for p in parts))
        low = road((0, 0), (170, 0), 4.5, style='trunk', layer=1)
        parts = [road((-110, 0), (0, 0), 8., style='trunk', layer=2),
                 low._replace(tags={**low.tags, 'min_height': 4.5})]
        _elevated_road_joins(parts, Counter())
        self.assertTrue(all(p.profile is None for p in parts))

    def test_short_records_form_one_grade_in_either_record_orientation(self):
        bridge = road((-100, 0), (0, 0), 4.5, layer=1)
        parts = [road((110, 0), (50, 0)), bridge,
                 road((20, 0), (0, 0)), road((20, 0), (50, 0))]
        stats = Counter()
        _road_approaches(parts, stats)
        self.assertEqual(stats["road_approach_features"], 3)
        self.assertEqual(stats["road_approaches_too_short"], 0)
        self.assertEqual(stats["road_approaches_chained"], 1)
        last, bridge, first, middle = parts
        self.assertIsNone(bridge.profile)
        self.assertAlmostEqual(elevation(first, 0), 4.78)
        self.assertAlmostEqual(elevation(first, 20), elevation(middle, 20))
        self.assertAlmostEqual(elevation(middle, 50), elevation(last, 50))
        self.assertAlmostEqual(elevation(first, 5), 4.78 - 5 / 18)
        self.assertAlmostEqual(elevation(first, 20), 4.78 - 20 / 18)
        self.assertAlmostEqual(elevation(middle, 25), 4.78 - 25 / 18)
        self.assertAlmostEqual(elevation(last, 110), .145)

    def test_chain_does_not_move_the_step_to_an_ambiguous_or_incompatible_node(self):
        for extras in (
            [road((30, 0), (150, 0)), road((30, 0), (150, 10))],
            [road((30, 0), (30, 150))],  # sharp corner
            [road((30, 0), (150, 0), style="footway")],
            [road((30, 0), (150, 0), layer=1)],
            [],  # outside the supplied SHP extent
        ):
            with self.subTest(extras=extras):
                parts = [road((-100, 0), (0, 0), 4.5, layer=1), road((0, 0), (30, 0)), *extras]
                stats = Counter()
                _road_approaches(parts, stats)
                self.assertEqual(stats["road_approaches_too_short"], 1)
                self.assertTrue(all(part.profile is None for part in parts))

    def test_bridge_fork_connects_both_shared_arms_but_not_crossing(self):
        parts = [road((-100, 0), (0, 0), 4.5, layer=1),
                 road((0, 0), (150, 0)), road((120, 60), (0, 0), style="primary_link"),
                 road((20, -50), (20, 50))]
        stats = Counter()
        _road_approaches(parts, stats)
        self.assertEqual(stats["road_approaches_forks"], 1)
        self.assertAlmostEqual(elevation(parts[1], 0), 4.78)
        self.assertAlmostEqual(elevation(parts[2], 0), 4.78)
        self.assertAlmostEqual(elevation(parts[2], 120, 60), .145)
        self.assertIsNone(parts[3].profile)

    def test_bridge_fork_does_not_apply_a_partial_or_unrelated_ramp(self):
        for arm in (road((0, 0), (10, 5), style="primary_link"),
                    road((0, 0), (120, 60), style="secondary_link"),
                    road((0, 0), (120, 60), style="primary_link", layer=-1),
                    road((0, 0), (0, 120), style="primary_link")):
            with self.subTest(arm=arm):
                parts = [road((-100, 0), (0, 0), 4.5, layer=1), road((0, 0), (150, 0)), arm]
                stats = Counter()
                _road_approaches(parts, stats)
                self.assertEqual(stats["road_approaches_forks"], 0)
                self.assertTrue(all(part.profile is None for part in parts))

    def test_adjacent_forks_keep_short_shared_ramp_at_equal_deck_height(self):
        for right_height in (4.5, 5.0):
            with self.subTest(right_height=right_height):
                parts = [road((-100, 0), (0, 0), 4.5, layer=1),
                         road((100, 0), (200, 0), right_height, layer=1),
                         road((0, 0), (100, 0), style="primary_link"),
                         road((0, 0), (130, 80)), road((100, 0), (-50, -80))]
                stats = Counter()
                _road_approaches(parts, stats)
                if right_height == 4.5:
                    self.assertEqual(stats["road_approaches_forks"], 2)
                    self.assertEqual(stats["road_approach_level_connectors"], 1)
                    for x in (0, 50, 100):
                        self.assertAlmostEqual(elevation(parts[2], x), 4.78)
                    self.assertAlmostEqual(elevation(parts[3], 0), 4.78)
                    self.assertAlmostEqual(elevation(parts[4], 100), 4.78)
                else:
                    self.assertEqual(stats["road_approaches_forks"], 0)
                    self.assertTrue(all(part.profile is None for part in parts))

    def test_conflicting_opposite_chains_are_rejected_whole(self):
        parts = [road((-100, 0), (0, 0), 4.5, layer=1),
                 road((0, 0), (30, 0)), road((30, 0), (80, 0)), road((80, 0), (120, 0)),
                 road((120, 0), (200, 0), 4.5, layer=1)]
        stats = Counter()
        _road_approaches(parts, stats)
        self.assertEqual(stats["road_approaches_conflicting"], 2)
        self.assertEqual(stats["road_approaches_chained"], 0)
        self.assertTrue(all(part.profile is None for part in parts))

    def test_nonoverlapping_opposite_approaches_share_a_ground_section(self):
        parts = [road((-100, 0), (0, 0), 4.5, layer=1), road((0, 0), (200, 0)),
                 road((200, 0), (300, 0), 4.5, layer=1)]
        stats = Counter()
        _road_approaches(parts, stats)
        self.assertEqual(stats["road_approach_features"], 1)
        self.assertAlmostEqual(elevation(parts[1], 0), 4.78)
        self.assertAlmostEqual(elevation(parts[1], 100), .145)
        self.assertAlmostEqual(elevation(parts[1], 200), 4.78)


if __name__ == "__main__":
    unittest.main()
