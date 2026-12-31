"""Run with: python3 -m unittest (from this folder). Needs OpenCV and ffmpeg,
but no camera, network or detection model."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

import camwatch as cw

KEEP = frozenset(["person", "car"])
CAMERA = cw.Camera("front", "rtsp://u:p@host/stream0", KEEP, ())
PARKED = (0.9, "car", (400, 200, 600, 340))


def scene(x=None, light=60):
    frame = np.full((cw.HEIGHT, cw.WIDTH, 3), light, np.uint8)
    if x is not None:
        frame[100:200, x:x + 50] = 220
    return frame


def detector(*found):
    return mock.Mock(side_effect=lambda frame, keep, confidence: list(found))


class Folder(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def clip(self, name, age=0, now=1_000_000):
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        os.utime(path, (now - age, now - age))
        return path


class Looking(unittest.TestCase):
    def look(self, frames, detect, camera=CAMERA):
        with mock.patch.object(cw, "read_frames", lambda *_: iter(frames)):
            return cw.examine("x.mp4", camera, 0.5, detect)

    def test_moving_person_is_relevant(self):
        verdict = self.look([scene(100), scene(200)],
                            detector((0.8, "person", (200, 100, 250, 200))))
        self.assertEqual((verdict.kind, verdict.label), ("relevant", "person"))
        self.assertIsNotNone(verdict.picture)

    def test_parked_car_is_not_relevant_when_something_else_moves(self):
        self.assertEqual(self.look([scene(100), scene(200)], detector(PARKED)).kind, "other")

    def test_still_scene_never_runs_the_network(self):
        detect = detector(PARKED)
        noisy = scene()
        noisy[::7, ::7] += 5
        self.assertEqual(self.look([scene(), noisy, scene()], detect).kind, "still")
        detect.assert_not_called()

    def test_light_switching_is_not_movement(self):
        self.assertEqual(self.look([scene(), scene(light=160)], detector(PARKED)).kind, "still")

    def test_clock_overlay_is_not_movement(self):
        ticking = scene()
        ticking[340:350, 600:610] = 255
        self.assertEqual(self.look([scene(), ticking], detector(PARKED)).kind, "still")

    def test_ignored_area(self):
        camera = CAMERA._replace(ignore=((0, 0, 100, 60),))
        self.assertEqual(self.look([scene(100), scene(200)], detector(), camera).kind, "still")

    def test_empty_file(self):
        self.assertEqual(self.look([], detector()).kind, "unreadable")


class RealClips(Folder):
    def make(self, keyframe_every):
        path = self.folder / "clip.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "color=gray:s=640x360:r=10:d=12", "-f", "lavfi", "-i",
                        "color=white:s=60x120:r=10:d=12", "-filter_complex",
                        "overlay=x='40*t':y=100", "-c:v", "mpeg4", "-g",
                        str(keyframe_every), "-sc_threshold", "1000000000",
                        str(path)], check=True)
        return path

    def test_frequent_keyframes(self):
        verdict = cw.examine(self.make(10), CAMERA, 0.5, detector())
        self.assertEqual(verdict.kind, "other")
        self.assertGreater(verdict.frames, 8)

    def test_rare_keyframes_decode_everything(self):
        for every in (300, 60):
            with self.subTest(every):
                verdict = cw.examine(self.make(every), CAMERA, 0.5, detector())
                self.assertEqual(verdict.kind, "other")
                self.assertGreater(verdict.frames, 8)
                (self.folder / "clip.mp4").unlink()


class Filing(Folder):
    NAME = "incoming/front/2026-01-02_03-04-05.mp4"

    def test_where_clips_go(self):
        for kind, label, target in (
                ("relevant", "person", "events/2026-01-02/03-04-05_front_person.mp4"),
                ("other", "", "rejected/2026-01-02/03-04-05_front_other.mp4"),
                ("still", "", None)):
            path = self.clip(self.NAME)
            moved = cw.file_away(path, CAMERA, cw.Verdict(kind, label), self.folder)
            self.assertEqual(moved, target and self.folder / target)
            self.assertFalse(path.exists())
            self.assertTrue(target is None or moved.exists())

    def test_never_overwrites(self):
        event = cw.Verdict("relevant", "person", picture=scene())
        moved = {cw.file_away(self.clip(self.NAME), CAMERA, event, self.folder)
                 for _ in range(3)}
        self.assertEqual(len(moved), 3)
        for path in moved:
            self.assertTrue(path.exists() and path.with_suffix(".jpg").exists())

    def test_clip_being_written_is_left_alone(self):
        old, new = self.clip("a.mp4", 60), self.clip("b.mp4", 1)
        self.assertEqual(cw.finished(self.folder, 1_000_000), [old])
        self.assertEqual(cw.finished(self.folder, 1_000_200), [old, new])


class Pruning(Folder):
    def setUp(self):
        super().setUp()
        self.config = cw.Config(self.folder, 0.5, 30, 2, 100, False, [CAMERA])
        day = 86400
        self.files = {
            "event": self.clip("events/d1/a.mp4", 29 * day),
            "old event": self.clip("events/d0/a.mp4", 31 * day),
            "rejected": self.clip("rejected/d1/a.mp4", day),
            "old rejected": self.clip("rejected/d0/a.mp4", 3 * day),
            "waiting": self.clip("incoming/front/a.mp4", 300),
            "recording": self.clip("incoming/front/b.mp4", 1),
        }

    def left(self, free):
        with mock.patch.object(cw, "log"):
            cw.prune(self.config, 1_000_000, lambda _: free)
        return {name for name, path in self.files.items() if path.exists()}

    def test_expired_clips(self):
        self.assertEqual(self.left(1000), {"event", "rejected", "waiting", "recording"})
        self.assertFalse((self.folder / "events/d0").exists())

    def test_full_disk_never_costs_events(self):
        self.assertEqual(self.left(0), {"event", "recording"})


class Settings(Folder):
    def load(self, text):
        path = self.folder / "c.ini"
        path.write_text(text)
        return cw.load_config(path)

    def test_good(self):
        config = self.load("[camwatch]\nkeep = person\n"
                           "[camera a]\nurl = rtsp://u:50%off@h/stream0\n"
                           "[camera b]\nurl = rtsp://h/1\nkeep = Dog, cat\n"
                           "ignore = 0,0,100,33; 0,90,20,100\n")
        a, b = config.cameras
        self.assertEqual((a.url, a.keep), ("rtsp://u:50%off@h/stream0", {"person"}))
        self.assertEqual((b.keep, len(b.ignore)), ({"dog", "cat"}, 2))

    def test_mistakes_are_explained(self):
        camera = "[camera a]\nurl = rtsp://h/1\n"
        for text in ("", "[camera a]\n", "[camera a b]\nurl = rtsp://h/1\n",
                     camera + "keep = persn\n", camera + "ignore = 1,2,3\n",
                     camera + "ignore = 50,0,10,10\n", camera + "typo = 1\n",
                     "[camwatch]\nkeep_days = x\n" + camera,
                     "[camwatch]\nkeep_days = nan\n" + camera,
                     "[camwatch]\naudio = maybe\n" + camera, "nonsense"):
            with self.subTest(text), self.assertRaises(cw.Problem):
                self.load(text)

    def test_example_only_lacks_cameras(self):
        example = Path(cw.__file__).with_name("camwatch.example.ini").read_text()
        with self.assertRaisesRegex(cw.Problem, "No cameras yet"):
            self.load(example)
        self.assertEqual(len(self.load(example.replace("# [", "[").replace(
            "# url", "url").replace("# keep =", "keep =").replace(
            "# ignore =", "ignore =")).cameras), 2)

    def test_password_stays_out_of_the_log(self):
        for url in ("rtsp://user:p@ss@10.0.0.2:554/stream0", "rtsp://user:pw@h/1"):
            self.assertNotRegex(cw.redact(f"{url}: Connection refused"), "user|pw|ss@")


if __name__ == "__main__":
    unittest.main()
