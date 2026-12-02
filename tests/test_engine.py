import base64
from datetime import timedelta
import hashlib
import importlib.util
import json
from pathlib import Path
import struct
import tempfile
import unittest
import zlib

spec = importlib.util.spec_from_file_location("engine", Path(__file__).parents[1] / "engine.py")
e = importlib.util.module_from_spec(spec)
spec.loader.exec_module(e)
EPOCH = "2026-12-02T01:00:00Z"


def stroke(**updates):
    action = {"action": "stroke", "path": [[0.5, 0.5]], "width_pixels": 12, "target": 200, "opacity": 1}
    action.update(updates)
    return action


class CanvasTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.init = e.initialize(self.root, EPOCH)

    def tearDown(self):
        self.directory.cleanup()

    def state(self):
        return e.load_state(self.root)

    def at(self, hour=0):
        return e.stamp(e.iso(EPOCH) + timedelta(hours=hour, minutes=1))

    def apply(self, slot, action):
        state, _ = self.state()
        return e.resolve(self.root, slot, state["revision"], self.at(slot), "test invocation", action=action)

    def test_png_is_actual_rgb_canvas(self):
        png = (self.root / "state/current.png").read_bytes()
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        position, chunks = 8, {}
        while position < len(png):
            size = struct.unpack(">I", png[position:position+4])[0]
            name = png[position+4:position+8]
            data = png[position+8:position+8+size]
            checksum = struct.unpack(">I", png[position+8+size:position+12+size])[0]
            self.assertEqual(checksum, zlib.crc32(name + data) & 0xffffffff)
            chunks[name] = data
            position += size + 12
        self.assertEqual(struct.unpack(">IIBBBBB", chunks[b"IHDR"]), (1024, 1024, 8, 2, 0, 0, 0))
        self.assertEqual(zlib.decompress(chunks[b"IDAT"]), bytes((1024*3+1)*1024))

    def test_all_channel_isolation_and_decrease(self):
        original = bytes([83, 127, 211]) * (1024*1024)
        for index, channel in enumerate(e.CHANNELS):
            output, stats = e.render(original, stroke(target=0), channel)
            self.assertGreater(stats["changed_pixels"], 0)
            for other in range(3):
                if other != index:
                    self.assertEqual(output[other::3], original[other::3])
            self.assertLess(sum(output[index::3]), sum(original[index::3]))

    def test_pass_consumes_slot_and_revision_without_changing_pixels(self):
        before, pixels = self.state()
        result = self.apply(0, {"action": "pass"})
        after, new_pixels = self.state()
        self.assertEqual(new_pixels, pixels)
        self.assertEqual(before["pixel_sha256"], after["pixel_sha256"])
        self.assertNotEqual(before["revision"], after["revision"])
        self.assertEqual(after["last_slot"], 0)
        self.assertEqual(result["status"], "pass")
        self.assertTrue((self.root / "snapshots/000000.png").exists())
        with self.assertRaisesRegex(e.RuleError, "already resolved"):
            self.apply(0, {"action": "pass"})

    def test_stale_base_rejected_even_after_pass(self):
        old, _ = self.state()
        self.apply(0, {"action": "pass"})
        with self.assertRaisesRegex(e.RuleError, "stale"):
            e.resolve(self.root, 1, old["revision"], self.at(1), "test", action=stroke())

    def test_clock_boundaries_and_no_daily_reset(self):
        state, _ = self.state()
        self.assertFalse(e.slot_info(state, "2026-12-02T00:59:59Z")["eligible"])
        self.assertEqual(e.slot_info(state, EPOCH)["slot"], 0)
        for hour, expected in ((0, "red"), (7, "red"), (8, "green"), (15, "green"), (16, "blue"), (23, "blue"), (24, "red")):
            self.assertEqual(e.slot_info(state, self.at(hour))["channel"], expected)
        self.apply(0, stroke())
        _, before = self.state()
        self.apply(24, {"action": "pass"})
        _, after = self.state()
        self.assertEqual(before, after)
        gap = json.loads((self.root / "turns/000023.json").read_text())
        self.assertEqual((gap["status"], gap["fault"]), ("fault", "missed_slot"))

    def test_deadline_future_and_fault_are_distinct(self):
        state, _ = self.state()
        with self.assertRaisesRegex(e.RuleError, "future"):
            e.resolve(self.root, 0, state["revision"], "2026-12-02T00:59:59Z", "test", action=stroke())
        with self.assertRaisesRegex(e.RuleError, "deadline"):
            e.resolve(self.root, 0, state["revision"], "2026-12-02T02:00:00Z", "test", action=stroke())
        e.resolve(self.root, 0, state["revision"], "2026-12-02T02:00:00Z", "test", fault="artist_unavailable")
        event = json.loads((self.root / "turns/000000.json").read_text())
        self.assertEqual(event["status"], "fault")
        self.assertIsNone(event["action"])
        self.assertEqual(event["after_pixel_sha256"], event["before_pixel_sha256"])

    def test_footprint_is_brush_not_bounding_box_and_cannot_exceed_cap(self):
        small_diagonal = stroke(path=[[0, 0], [1, 1]], width_pixels=1)
        mask = e.brush_mask(small_diagonal)
        self.assertGreater(len(mask), 1000)
        self.assertLess(len(mask), 5000)
        with self.assertRaisesRegex(e.RuleError, "footprint"):
            e.brush_mask(stroke(path=[[0, 0], [1, 1]], width_pixels=64))

    def test_deterministic_and_invisible_stroke(self):
        _, pixels = self.state()
        action = stroke(path=[[0.1, 0.1], [0.2, 0.15], [0.19, 0.1]], opacity=0.4)
        first, stats = e.render(pixels, action, "red")
        second, stats2 = e.render(pixels, action, "red")
        self.assertEqual((first, stats), (second, stats2))
        output, invisible = e.render(pixels, stroke(target=0), "red")
        self.assertEqual(output, pixels)
        self.assertEqual(invisible["changed_pixels"], 0)
        self.assertGreater(invisible["footprint_pixels"], 0)

    def test_strict_action_rejection(self):
        bad = [None, {}, {"action": "pass", "caption": "no"}, stroke(width_pixels=True), stroke(target=1.5), stroke(opacity=float("nan")), stroke(opacity=0), stroke(path=[[True, 0]]), stroke(path=[[1.1, 0]]), stroke(path=[[0, 0]] * 9)]
        for action in bad:
            with self.subTest(action=action), self.assertRaises(e.RuleError):
                e.validate_action(action)

    def test_materialize_preserves_state(self):
        before = (self.root / "state/canvas.json").read_bytes()
        (self.root / "state/current.png").unlink()
        e.materialize(self.root)
        self.assertEqual(before, (self.root / "state/canvas.json").read_bytes())
        self.assertTrue((self.root / "state/current.png").exists())
        self.assertFalse((self.root / "turns").exists())

    def test_corrupt_state_rejected(self):
        state, _ = self.state()
        state["last_slot"] = 9
        (self.root / "state/canvas.json").write_text(json.dumps(state))
        with self.assertRaisesRegex(e.RuleError, "revision"):
            self.state()

    def test_initialization_does_not_reset_existing_canvas(self):
        self.apply(0, stroke())
        with self.assertRaisesRegex(e.RuleError, "already initialized"):
            e.initialize(self.root, EPOCH)


if __name__ == "__main__":
    unittest.main()
