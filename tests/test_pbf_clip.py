"""Exercise the bundled extractor through the application entry point."""
import json
from pathlib import Path
import tempfile
import threading
import unittest

import osmium
from pbf_clip import ClipCancelled, clip_pbf, main


class ClipTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "input.osm.pbf"
        self.output = self.root / "output.pbf"
        self.polygon = self.root / "clip.geojson"
        self.polygon.write_text(json.dumps({"type": "Polygon", "coordinates": [
            [[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]}), encoding="utf-8")
        with osmium.SimpleWriter(str(self.source)) as writer:
            for ident, location in enumerate([(.5, .5), (2, .5), (5, 5)], 1):
                writer.add_node(osmium.osm.mutable.Node(id=ident, location=location))
            writer.add_way(osmium.osm.mutable.Way(id=1, nodes=[1, 2]))

    def test_complete_way(self):
        clip_pbf(self.source, self.polygon, self.output)
        nodes, ways = set(), {}
        class Inspect(osmium.SimpleHandler):
            def node(self, node):
                nodes.add(node.id)
            def way(self, way):
                ways[way.id] = [node.ref for node in way.nodes]
        Inspect().apply_file(str(self.output))
        self.assertEqual(nodes, {1, 2})
        self.assertEqual(ways, {1: [1, 2]})

    def test_cancel_preserves_output(self):
        self.output.write_bytes(b"previous")
        event = threading.Event()
        event.set()
        with self.assertRaises(ClipCancelled):
            clip_pbf(self.source, self.polygon, self.output, cancel_event=event)
        self.assertEqual(self.output.read_bytes(), b"previous")
        self.assertEqual(list(self.root.glob(".*partial*")), [])

    def test_same_input_rejected(self):
        with self.assertRaises(ValueError):
            clip_pbf(self.source, self.polygon, self.source)

    def test_invalid_boundary_preserves_output(self):
        self.output.write_bytes(b"previous")
        self.polygon.write_text('{"type":"Point","coordinates":[0,0]}')
        with self.assertRaises(ValueError):
            clip_pbf(self.source, self.polygon, self.output)
        self.assertEqual(self.output.read_bytes(), b"previous")

    def test_cli(self):
        self.assertEqual(main(["--input", str(self.source), "--clip",
                               str(self.polygon), "--out", str(self.output)]), 0)


if __name__ == "__main__":
    unittest.main()
