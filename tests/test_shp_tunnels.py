"""Underground SHP roads: proven portals, no invented surface shortcuts."""
from collections import Counter
import unittest
from shapely.geometry import LineString
from shp_scene_elements import _Part, _vertical, _tunnel_road_profiles, _draw
from osm_scene_elements import _profile_value


def road(a, b, tunnel=False, height=.025):
    line = LineString([a, b])
    return _Part(0, 'primary', line.buffer(3), height,
                 {'tunnel': 'yes' if tunnel else 'no', 'layer': -1 if tunnel else 0}, line)


class TunnelTests(unittest.TestCase):
    def test_depth_is_negative_and_explicitly_schematic(self):
        tags = {'tunnel': 'yes', 'layer': -2}
        self.assertEqual(_vertical('road', 'primary', tags, Counter()), -8)
        self.assertTrue(tags['schematic_depth'])
        self.assertEqual(tags['location'], 'underground')

    def test_long_tunnel_matches_ground_endpoint_in_both_orientations(self):
        for reverse in (False, True):
            tunnel = road((0, 0), (250, 0), True, -6)
            if reverse:
                tunnel = road((250, 0), (0, 0), True, -6)
            parts = [road((-50, 0), (0, 0)), tunnel]
            stats = Counter()
            _tunnel_road_profiles(parts, stats)
            p = parts[1]
            self.assertEqual(stats['road_tunnel_portals'], 1)
            self.assertAlmostEqual(_profile_value(p.line, (0, 0), p.profile['ends']), .145)
            self.assertAlmostEqual(_profile_value(p.line, (250, 0), p.profile['ends']), -5.88)
            self.assertFalse(p.tags['tunnel_connection_unresolved'])

    def test_short_tunnel_stays_buried_with_marked_unresolved_portal(self):
        parts = [road((-50, 0), (0, 0), height=4.5), road((0, 0), (60, 0), True, -6)]
        stats = Counter()
        _tunnel_road_profiles(parts, stats)
        p = parts[1]
        self.assertEqual(stats['road_tunnel_portals'], 1)
        self.assertTrue(p.tags['tunnel_connection_unresolved'])
        self.assertTrue(all(z < 0 for _, z in p.profile['ends']['samples']))
        vertices, triangles, colors, textures = [], [], [], []
        _draw('road', p, vertices, triangles, colors, textures)
        self.assertTrue(triangles)
        self.assertLess(max(v[2] for v in vertices), 0)

    def test_crossing_offset_or_ambiguous_endpoint_does_not_create_portal(self):
        for neighbors in ([road((0, 0), (0, 60))],
                          [road((-.06, 0), (-60, 0))],
                          [road((0, 0), (-60, 0)), road((0, 0), (-60, 10))]):
            parts = [*neighbors, road((0, 0), (250, 0), True, -6)]
            _tunnel_road_profiles(parts, Counter())
            self.assertEqual(parts[-1].tags['tunnel_portals'], ())


if __name__ == '__main__':
    unittest.main()
