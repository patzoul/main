#!/usr/bin/env python3
"""camwatch - record home cameras and keep only the clips that matter.

`camwatch run` (normally started by systemd) does two things:

  * record: one ffmpeg per camera saves the video stream, without re-encoding
            it, as one-minute clips in <folder>/incoming
  * sort:   about one frame per second of each finished clip is compared with
            the one before it. If something moved, a small neural network looks
            for the things you care about, and only counts them if they are
            where the movement was, so a parked car does not make every clip
            relevant

Clips with something relevant go to <folder>/events. Clips where something else
moved stay in <folder>/rejected for a few days, so you can check what was missed.
Clips without movement are deleted at once. Nothing leaves the local network.

Python 3.9+, OpenCV and ffmpeg.
"""
from __future__ import annotations

import argparse
import configparser
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import NamedTuple

import cv2
import numpy as np

DEFAULT_CONFIG = "/etc/camwatch.ini"
MODEL = "/usr/local/share/camwatch/yolox_nano.onnx"
SETTINGS = {
    "folder": "/var/lib/camwatch", "keep": "person, car, truck, dog, cat",
    "confidence": "0.45", "keep_days": "30", "rejected_days": "2",
    "min_free_gb": "3", "audio": "no",
}
CAMERA_SETTINGS = {"url", "keep", "ignore"}

CLIP_SECONDS = 60
STALLED_AFTER = 60       # seconds without new video before ffmpeg is restarted
FINISHED_AFTER = 90      # a camera's newest clip counts as finished after this
PRUNE_EVERY = 5 * 60

WIDTH, HEIGHT = 640, 360  # size at which frames are analysed
CHANGED = 25             # brightness difference (0-255) that is not just noise
MIN_BLOB = 150           # pixels; smaller changes are noise or the clock overlay
LIGHTING = 0.6           # when this share of the picture changes at once, it is
                         # a light or night vision switching, not a movement
MOVED = 0.10             # share of an object's box that has to have changed
MAX_GAP = 3              # seconds; decode everything if keyframes are rarer

# The classes of the COCO data set, in the order the model numbers them.
CLASSES = """person,bicycle,car,motorcycle,airplane,bus,train,truck,boat,traffic
light,fire hydrant,stop sign,parking meter,bench,bird,cat,dog,horse,sheep,cow,
elephant,bear,zebra,giraffe,backpack,umbrella,handbag,tie,suitcase,frisbee,skis,
snowboard,sports ball,kite,baseball bat,baseball glove,skateboard,surfboard,
tennis racket,bottle,wine glass,cup,fork,knife,spoon,bowl,banana,apple,sandwich,
orange,broccoli,carrot,hot dog,pizza,donut,cake,chair,couch,potted plant,bed,
dining table,toilet,tv,laptop,mouse,remote,keyboard,cell phone,microwave,oven,
toaster,sink,refrigerator,book,clock,vase,scissors,teddy bear,hair drier,
toothbrush"""
CLASSES = [" ".join(c.split()) for c in CLASSES.split(",")]


class Problem(Exception):
    """Something the user has to fix; shown without a traceback."""


def log(text):
    sys.stdout.write(text + "\n")   # in one piece, because threads share it
    sys.stdout.flush()


def redact(text):
    """Hide the login in rtsp://user:password@host, which ffmpeg likes to print."""
    return re.sub(r"(\w+://)\S*@", r"\1***@", text)


# --- settings ---------------------------------------------------------------

class Camera(NamedTuple):
    name: str
    url: str
    keep: frozenset
    ignore: tuple        # of (left, top, right, bottom), in percent


class Config(NamedTuple):
    folder: Path
    confidence: float
    keep_days: float
    rejected_days: float
    min_free: float      # bytes
    audio: bool
    cameras: list


def parse_keep(text):
    keep = frozenset(w.strip().lower() for w in text.split(",") if w.strip())
    unknown = keep - set(CLASSES)
    if unknown or not keep:
        raise Problem(f"keep = {text!r}: cannot recognise "
                      f"{', '.join(sorted(unknown)) or 'nothing'}. "
                      f"Choose from: {', '.join(CLASSES)}")
    return keep


def parse_ignore(text):
    areas = []
    for part in filter(str.strip, text.split(";")):
        try:
            area = tuple(float(n) for n in part.split(","))
            left, top, right, bottom = area
        except ValueError:
            area = left = top = right = bottom = None
        if not area or not (0 <= left < right <= 100 and 0 <= top < bottom <= 100):
            raise Problem(f"ignore = {text!r}: write each area as left, top, "
                          "right, bottom in percent, with ; between areas")
        areas.append(area)
    return tuple(areas)


def load_config(path):
    # No interpolation: passwords may contain a %.
    ini = configparser.ConfigParser(interpolation=None)
    try:
        with open(path, encoding="utf-8") as f:
            ini.read_file(f)
    except (OSError, UnicodeDecodeError, configparser.Error) as e:
        raise Problem(f"Cannot read the settings: {e}")
    given = dict(ini["camwatch"]) if ini.has_section("camwatch") else {}
    unknown = set(given) - set(SETTINGS)
    if unknown:
        raise Problem(f"Unknown setting in {path}: {', '.join(sorted(unknown))}")
    get = {**SETTINGS, **given}

    cameras = []
    for section in ini.sections():
        if section == "camwatch":
            continue
        match = re.fullmatch(r"camera ([A-Za-z0-9-]+)", section)
        if not match:
            raise Problem(f"[{section}]: write [camera name], with only letters, "
                          "digits and - in the name")
        options = ini[section]
        unknown = set(options) - CAMERA_SETTINGS
        if unknown:
            raise Problem(f"Unknown setting in [{section}]: {', '.join(sorted(unknown))}")
        if not re.match(r"rtsps?://.", options.get("url", "")):
            raise Problem(f"[{section}] needs a url that starts with rtsp://")
        cameras.append(Camera(match[1], options["url"],
                              parse_keep(options.get("keep", get["keep"])),
                              parse_ignore(options.get("ignore", ""))))
    if not cameras:
        raise Problem(f"No cameras yet. Add them to {path}")

    numbers = {}
    for key in ("confidence", "keep_days", "rejected_days", "min_free_gb"):
        try:
            numbers[key] = float(get[key])
        except ValueError:
            numbers[key] = -1
        if not 0 <= numbers[key] < 1e6:
            raise Problem(f"{key} = {get[key]!r} is not a usable number")
    if get["audio"].lower() not in ini.BOOLEAN_STATES:
        raise Problem("audio has to be yes or no")
    return Config(Path(get["folder"]), numbers["confidence"], numbers["keep_days"],
                  numbers["rejected_days"], numbers["min_free_gb"] * 1e9,
                  ini.BOOLEAN_STATES[get["audio"].lower()], cameras)


# --- looking at a clip ------------------------------------------------------

class Detector:
    """YOLOX-Nano, run by OpenCV."""

    SIZE = 416

    def __init__(self, path=MODEL):
        if not Path(path).is_file():
            raise Problem(f"The detection model is missing ({path}). Run install.sh")
        self.net = cv2.dnn.readNetFromONNX(str(path))
        cells, strides = [], []
        for stride in (8, 16, 32):
            n = self.SIZE // stride
            y, x = np.mgrid[:n, :n]
            cells.append(np.stack([x, y], -1).reshape(-1, 2))
            strides.append(np.full((n * n, 1), stride))
        self.cells, self.strides = np.concatenate(cells), np.concatenate(strides)

    def __call__(self, frame, keep, confidence):
        """[(score, label, (left, top, right, bottom))], best first."""
        h, w = frame.shape[:2]
        scale = min(self.SIZE / h, self.SIZE / w)
        small = cv2.resize(frame, (round(w * scale), round(h * scale)))
        padded = np.full((self.SIZE, self.SIZE, 3), 114, np.uint8)
        padded[:small.shape[0], :small.shape[1]] = small
        self.net.setInput(padded.transpose(2, 0, 1)[None].astype(np.float32))
        out = self.net.forward()[0]

        scores = out[:, 4:5] * out[:, 5:]
        wanted = [i for i, name in enumerate(CLASSES) if name in keep]
        best = scores[:, wanted].argmax(1)
        score = scores[:, wanted].max(1)
        centre = (out[:, :2] + self.cells) * self.strides / scale
        half = np.exp(out[:, 2:4]) * self.strides / scale / 2
        found = []
        for i in np.flatnonzero(score >= confidence):
            left, top = np.maximum(centre[i] - half[i], 0)
            right, bottom = np.minimum(centre[i] + half[i], (w, h))
            found.append((float(score[i]), CLASSES[wanted[best[i]]],
                          (int(left), int(top), int(right), int(bottom))))
        return sorted(found, reverse=True)


def read_frames(path, keyframes_only):
    """Yield one frame per second. Keyframes alone are far less work to decode."""
    command = ["ffmpeg", "-nostdin", "-v", "error",
               *(["-skip_frame", "nokey"] if keyframes_only else []),
               "-i", str(path), "-an", "-vf",
               f"fps=1,scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,"
               f"pad={WIDTH}:{HEIGHT}",
               "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
    size = WIDTH * HEIGHT * 3
    with subprocess.Popen(command, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        try:
            while len(data := process.stdout.read(size)) == size:
                yield np.frombuffer(data, np.uint8).reshape(HEIGHT, WIDTH, 3)
        finally:
            process.kill()


def find_motion(before, now, ignore=()):
    """A mask of what changed between two frames, or None if nothing did."""
    before, now = (cv2.GaussianBlur(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY), (5, 5), 0)
                   for f in (before, now))
    mask = (cv2.absdiff(before, now) > CHANGED).astype(np.uint8)
    if mask.mean() > LIGHTING:
        return None
    for left, top, right, bottom in ignore:
        mask[round(top * HEIGHT / 100):round(bottom * HEIGHT / 100),
             round(left * WIDTH / 100):round(right * WIDTH / 100)] = 0
    count, _, stats, _ = cv2.connectedComponentsWithStats(mask)
    if count < 2 or stats[1:, cv2.CC_STAT_AREA].max() < MIN_BLOB:
        return None
    return mask


class Verdict(NamedTuple):
    kind: str            # relevant, other, still or unreadable
    label: str = ""
    score: float = 0
    picture: object = None
    frames: int = 0      # different frames looked at
    detections: int = 0  # times the neural network ran


def look(path, camera, confidence, detector, keyframes_only):
    before, seconds, frames, runs, moved = None, 0, 0, 0, False
    for frame in read_frames(path, keyframes_only):
        seconds += 1
        if before is not None and np.array_equal(before, frame):
            continue     # repeated to fill the second, no new keyframe yet
        frames += 1
        mask = None if before is None else find_motion(before, frame, camera.ignore)
        before = frame
        if mask is None:
            continue
        moved = True
        runs += 1
        for score, label, (left, top, right, bottom) in detector(
                frame, camera.keep, confidence):
            inside = mask[top:bottom, left:right]
            if inside.size and inside.mean() >= MOVED:
                picture = frame.copy()
                cv2.rectangle(picture, (left, top), (right, bottom), (0, 255, 0), 2)
                return Verdict("relevant", label, score, picture, frames, runs), seconds
    kind = "other" if moved else "still" if frames > 1 else "unreadable"
    return Verdict(kind, frames=frames, detections=runs), seconds


def examine(path, camera, confidence, detector):
    verdict, seconds = look(path, camera, confidence, detector, True)
    if verdict.kind != "relevant" and (
            verdict.frames < 2 or seconds > verdict.frames * MAX_GAP):
        verdict, _ = look(path, camera, confidence, detector, False)
    return verdict


# --- sorting clips ----------------------------------------------------------

def clips(folder):
    """Clips in a folder, oldest first."""
    found = []
    for path in folder.rglob("*.mp4"):
        try:
            found.append((path.stat().st_mtime, path))
        except FileNotFoundError:
            pass
    return sorted(found)


def finished(folder, now):
    """The clips of one camera that ffmpeg is no longer writing."""
    found = clips(folder)
    return [path for i, (mtime, path) in enumerate(found)
            if i < len(found) - 1 or now - mtime > FINISHED_AFTER]


def file_away(path, camera, verdict, folder):
    """Move a clip to where it belongs. Returns the new path, or None if deleted."""
    if verdict.kind == "still":
        path.unlink()
        return None
    day, clock = path.stem.split("_")
    parent = folder / ("events" if verdict.kind == "relevant" else "rejected") / day
    parent.mkdir(parents=True, exist_ok=True)
    base = "_".join([clock, camera.name, (verdict.label or verdict.kind).replace(" ", "-")])
    target, n = parent / f"{base}.mp4", 1
    while target.exists():   # the hour that repeats when summer time ends
        n += 1
        target = parent / f"{base}_{n}.mp4"
    if verdict.picture is not None:
        cv2.imwrite(str(target.with_suffix(".jpg")), verdict.picture)
    path.rename(target)
    return target


def discard(path):
    path.unlink(missing_ok=True)
    path.with_suffix(".jpg").unlink(missing_ok=True)


def prune(config, now, free=lambda folder: shutil.disk_usage(folder).free):
    """Delete what has expired, and make room when the disk is nearly full."""
    for name, days in (("events", config.keep_days), ("rejected", config.rejected_days)):
        for mtime, path in clips(config.folder / name):
            if now - mtime > days * 86400:
                discard(path)
        for day in (config.folder / name).glob("*"):
            if day.is_dir() and not any(day.iterdir()):
                day.rmdir()
    if free(config.folder) >= config.min_free:
        return
    # Rejected clips first, then the backlog. Events are never deleted early.
    dropped = 0
    backlog = [(p.stat().st_mtime, p) for c in config.cameras
               for p in finished(config.folder / "incoming" / c.name, now)]
    for _, path in clips(config.folder / "rejected") + sorted(backlog):
        if free(config.folder) >= config.min_free:
            break
        discard(path)
        dropped += 1
    log(f"Disk nearly full: deleted {dropped} clips that are not events.")
    if free(config.folder) < config.min_free:
        log("Still nearly full. Lower keep_days, or use a bigger drive.")


def sort_clips(config, detector, stop):
    os.nice(10)          # on Linux this is per thread: recording goes first
    pruned = warned = 0.0
    while not stop.is_set():
        if time.time() - pruned > PRUNE_EVERY:
            prune(config, time.time())
            pruned = time.time()
        waiting = [(path.stat().st_mtime, path, camera) for camera in config.cameras
                   for path in finished(config.folder / "incoming" / camera.name,
                                        time.time())]
        if len(waiting) > 10 * len(config.cameras) and time.time() - warned > 3600:
            log(f"Falling behind: {len(waiting)} clips are waiting to be sorted.")
            warned = time.time()
        if not waiting:
            stop.wait(5)
            continue
        _, path, camera = min(waiting)
        began = time.time()
        verdict = examine(path, camera, config.confidence, detector)
        if stop.is_set():
            return       # ffmpeg may have been stopped too; look again next time
        target = file_away(path, camera, verdict, config.folder)
        if verdict.kind == "relevant":
            log(f"{camera.name}: {verdict.label} ({verdict.score:.0%}), kept "
                f"{target.relative_to(config.folder)} [{time.time() - began:.0f}s]")
        elif verdict.kind == "unreadable":
            log(f"{camera.name}: could not read {target.name}, moved to rejected")


# --- recording --------------------------------------------------------------

def record_command(camera, folder, audio):
    return ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-rtsp_transport", "tcp", "-use_wallclock_as_timestamps", "1",
            "-i", camera.url, "-map", "0:v:0", "-c:v", "copy",
            *(["-map", "0:a:0?", "-c:a", "aac"] if audio else []),
            "-f", "segment", "-segment_time", str(CLIP_SECONDS),
            "-segment_atclocktime", "1", "-reset_timestamps", "1", "-strftime", "1",
            # Fragments, so that a power cut costs seconds and not the clip.
            "-segment_format", "mp4", "-segment_format_options",
            "movflags=+frag_keyframe+empty_moov+default_base_moof",
            str(folder / "%Y-%m-%d_%H-%M-%S.mp4")]


def record(camera, config, stop):
    folder = config.folder / "incoming" / camera.name
    wait = 0
    while not stop.is_set():
        began = time.time()
        process = subprocess.Popen(record_command(camera, folder, config.audio),
                                   stderr=subprocess.PIPE, text=True, errors="replace")
        said = []

        def listen(stream=process.stderr, said=said):
            for line in stream:
                said[:] = said[-4:] + [redact(line.strip())]

        listener = threading.Thread(target=listen, daemon=True)
        listener.start()
        why, announced = "", False
        while process.poll() is None and not stop.wait(2):
            newest = max((mtime for mtime, _ in clips(folder)), default=0)
            if newest > began and not announced:
                log(f"{camera.name}: recording")
                announced = True
            if time.time() - max(began, newest) > STALLED_AFTER:
                why = "no video arrived"
                break
        process.terminate()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        listener.join(2)
        if stop.is_set():
            return
        # Wait longer each time: a camera blocks everyone after wrong logins.
        wait = 15 if time.time() - began > 300 or not wait else min(wait * 2, 240)
        why = why or ("the video stopped" if announced or not said else said[-1])
        log(f"{camera.name}: not recording, {why}. Trying again in {wait}s")
        stop.wait(wait)


# --- commands ---------------------------------------------------------------

def cmd_run(args):
    config = load_config(args.config)
    # Not created here: if the drive is not mounted, stop instead of quietly
    # filling the SD card underneath.
    if not config.folder.is_dir():
        raise Problem(f"{config.folder} does not exist. Is the drive connected?")
    detector = Detector(args.model)
    for camera in config.cameras:
        (config.folder / "incoming" / camera.name).mkdir(parents=True, exist_ok=True)

    stop, failed = threading.Event(), []
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())

    def guard(work, *arguments):
        try:
            work(*arguments, stop)
        except Exception as e:   # end the program, so that systemd restarts it
            failed.append(e)
            log(f"Stopping: {type(e).__name__}: {redact(str(e))}")
            stop.set()

    threads = [threading.Thread(target=guard, args=(record, camera, config))
               for camera in config.cameras]
    threads.append(threading.Thread(target=guard, args=(sort_clips, config, detector)))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return 1 if failed else 0


def cmd_test(args):
    """Try every camera, and measure whether this computer is fast enough."""
    config = load_config(args.config)
    detector = Detector(args.model)
    blank = np.zeros((HEIGHT, WIDTH, 3), np.uint8)
    detector(blank, {"person"}, 1)
    began = time.time()
    for _ in range(3):
        detector(blank, {"person"}, 1)
    each = (time.time() - began) / 3
    print(f"Looking for objects in one frame takes {each:.2f}s")
    working, busiest = 0, 0.0
    with tempfile.TemporaryDirectory() as temp:
        for camera in config.cameras:
            clip = Path(temp, f"{camera.name}.mp4")
            command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                       "-rtsp_transport", "tcp", "-i", camera.url, "-map", "0:v:0",
                       "-c:v", "copy", "-t", "20", str(clip)]
            error = ""
            try:
                done = subprocess.run(command, stderr=subprocess.PIPE, text=True,
                                      errors="replace", timeout=60)
                error = redact(done.stderr.strip().splitlines()[-1]) if done.stderr.strip() else ""
            except subprocess.TimeoutExpired:
                error = "no answer within a minute"
            began = time.time()
            verdict = (examine(clip, camera, config.confidence, detector)
                       if clip.exists() and clip.stat().st_size else Verdict("unreadable"))
            if verdict.kind == "unreadable":
                print(f"{camera.name}: NO VIDEO. {error}")
                continue
            working += 1
            took = time.time() - began
            # Decoding for a whole clip, plus a detection for every second of it.
            busiest += (took - verdict.detections * each) * 3 + CLIP_SECONDS * each
            what = verdict.label or {"other": "movement, nothing relevant",
                                     "still": "no movement"}[verdict.kind]
            print(f"{camera.name}: video OK, {clip.stat().st_size * 8 / 20e6:.1f} Mbit/s. "
                  f"Saw: {what}")
    if working:
        share = busiest / CLIP_SECONDS
        print(f"With constant movement on every camera, sorting would take {share:.0%} "
              "of the time.")
        print("Fast enough." if share < 0.8 else
              "It would fall behind while everything moves, and catch up when it is quiet."
              if share < 4 else "Probably too slow for this many cameras.")
    return 0 if working == len(config.cameras) else 1


def cmd_check(args):
    """Say what would happen to a clip, without touching it."""
    detector = Detector(args.model)
    camera = Camera("check", "", parse_keep(args.keep), ())
    for path in args.clips:
        if not Path(path).is_file():
            raise Problem(f"There is no file {path}")
        began = time.time()
        verdict = examine(path, camera, args.confidence, detector)
        what = {"relevant": f"keep, {verdict.label} ({verdict.score:.0%})",
                "other": "reject, something moved but nothing relevant",
                "still": "delete, no movement", "unreadable": "cannot read it"}
        print(f"{path}: {what[verdict.kind]} [{time.time() - began:.1f}s]")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="camwatch", description="Record home cameras and keep only the clips that matter.")
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--model", default=MODEL)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="record and sort (started by systemd)").set_defaults(go=cmd_run)
    commands.add_parser("test", help="try the cameras and measure the speed").set_defaults(go=cmd_test)
    check = commands.add_parser("check", help="say what would happen to a clip")
    check.add_argument("clips", nargs="+")
    check.add_argument("--keep", default=SETTINGS["keep"])
    check.add_argument("--confidence", type=float, default=float(SETTINGS["confidence"]))
    check.set_defaults(go=cmd_check)
    args = parser.parse_args(argv)
    try:
        return args.go(args)
    except Problem as e:
        print(e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
