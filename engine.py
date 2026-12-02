#!/usr/bin/env python3
"""8 / 8 / 8: deterministic, dependency-free canvas controller.

The controller never chooses a stroke. A fresh artist supplies exactly one action.
Git publication must use an expected-head compare-and-swap; this local engine
also checks its state revision and serializes local writes with an exclusive lock.
"""
from __future__ import annotations
import argparse
import base64
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import struct
import sys
import tempfile
import zlib

WIDTH = HEIGHT = 1024
MAX_FOOTPRINT = WIDTH * HEIGHT // 16
RENDERER = "integer-grid-4x4-v1"
SCHEMA = "8.8.8/state/v1"
CHARTER = "8.8.8/charter/v1"
CHANNELS = ("red", "green", "blue")
GRID = 256
SAMPLES = (32, 96, 160, 224)


class RuleError(ValueError):
    """A proposal or invocation violates the mechanical contract."""


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def iso(value):
    if not isinstance(value, str):
        raise RuleError("time must be an ISO 8601 string")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RuleError("invalid ISO 8601 time") from exc
    if result.tzinfo is None:
        raise RuleError("time requires an explicit timezone")
    return result.astimezone(timezone.utc)


def stamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def state_revision(state):
    return hashlib.sha256(canonical({k: v for k, v in state.items() if k != "revision"})).hexdigest()


def make_state(pixels, epoch, last_slot=-1, last_event=None):
    state = {
        "schema": SCHEMA, "renderer": RENDERER, "charter": CHARTER,
        "epoch": stamp(iso(epoch)), "width": WIDTH, "height": HEIGHT,
        "pixel_format": "RGB8", "last_slot": last_slot, "last_event": last_event,
        "pixel_sha256": hashlib.sha256(pixels).hexdigest(),
        "pixels_zlib_base64": base64.b64encode(zlib.compress(pixels, 9)).decode("ascii"),
    }
    state["revision"] = state_revision(state)
    return state


def load_state(root):
    try:
        state = json.loads((Path(root) / "state/canvas.json").read_text())
    except (OSError, ValueError) as exc:
        raise RuleError("cannot read canonical state/canvas.json") from exc
    if state.get("schema") != SCHEMA or state.get("renderer") != RENDERER:
        raise RuleError("unsupported state schema or renderer")
    if state.get("width") != WIDTH or state.get("height") != HEIGHT or state.get("pixel_format") != "RGB8":
        raise RuleError("canvas must be 1024 x 1024 RGB8")
    if type(state.get("last_slot")) is not int or state["last_slot"] < -1:
        raise RuleError("invalid last_slot")
    if state.get("revision") != state_revision(state):
        raise RuleError("state revision mismatch")
    iso(state["epoch"])
    try:
        encoded = base64.b64decode(state["pixels_zlib_base64"], validate=True)
        decoder = zlib.decompressobj()
        pixels = decoder.decompress(encoded, WIDTH * HEIGHT * 3 + 1)
        if decoder.unconsumed_tail or decoder.unused_data or not decoder.eof:
            raise RuleError("invalid or oversized compressed pixels")
    except (KeyError, ValueError, zlib.error) as exc:
        raise RuleError("invalid compressed pixels") from exc
    if len(pixels) != WIDTH * HEIGHT * 3 or hashlib.sha256(pixels).hexdigest() != state.get("pixel_sha256"):
        raise RuleError("pixel data does not match canonical hash/size")
    return state, pixels


def slot_info(state, now):
    now = iso(now) if isinstance(now, str) else now
    epoch = iso(state["epoch"])
    slot = (now - epoch) // timedelta(hours=1)
    start = epoch + timedelta(hours=slot)
    return {
        "slot": slot, "channel": CHANNELS[(slot % 24) // 8] if slot >= 0 else None,
        "cycle": slot // 24 if slot >= 0 else None,
        "slot_in_cycle": slot % 24 if slot >= 0 else None,
        "scheduled_for": stamp(start), "deadline": stamp(start + timedelta(hours=1)),
        "base_hash": state["revision"], "pixel_sha256": state["pixel_sha256"],
        "last_slot": state["last_slot"], "epoch": state["epoch"],
        "eligible": slot >= 0 and slot > state["last_slot"],
    }


def real_number(value, low, high, name, open_low=False):
    if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
        raise RuleError(name + " must be a finite number")
    if value > high or value < low or (open_low and value == low):
        raise RuleError(name + " outside permitted range")
    return value


def validate_action(action):
    if not isinstance(action, dict):
        raise RuleError("action must be an object")
    if action.get("action") == "pass":
        if set(action) != {"action"}:
            raise RuleError("pass accepts no additional fields")
        return action
    if action.get("action") != "stroke":
        raise RuleError("action must be stroke or pass")
    if set(action) != {"action", "path", "width_pixels", "target", "opacity"}:
        raise RuleError("stroke must contain exactly action, path, width_pixels, target, opacity")
    for name, maximum in (("width_pixels", 64), ("target", 255)):
        value = action[name]
        if type(value) is not int or value < (1 if name == "width_pixels" else 0) or value > maximum:
            raise RuleError(name + " must be an integer in range")
    real_number(action["opacity"], 0, 1, "opacity", open_low=True)
    path = action["path"]
    if not isinstance(path, list) or not 1 <= len(path) <= 8:
        raise RuleError("path requires 1 to 8 vertices")
    for point in path:
        if not isinstance(point, list) or len(point) != 2:
            raise RuleError("each path vertex must be [x,y]")
        for value in point:
            real_number(value, 0, 1, "coordinate")
    return action


def fixed_coordinate(value, size):
    # Normalized endpoints address the centers of the edge pixels.
    return int((Decimal(str(value)) * (size - 1) * GRID + GRID // 2).to_integral_value(rounding=ROUND_HALF_UP))


def within(px, py, ax, ay, bx, by, radius2):
    vx, vy = bx - ax, by - ay
    dx, dy = px - ax, py - ay
    length2 = vx * vx + vy * vy
    if length2 == 0:
        return dx * dx + dy * dy <= radius2
    projection = dx * vx + dy * vy
    if projection <= 0:
        return dx * dx + dy * dy <= radius2
    if projection >= length2:
        dx, dy = px - bx, py - by
        return dx * dx + dy * dy <= radius2
    cross = dx * vy - dy * vx
    return cross * cross <= radius2 * length2


def brush_mask(action):
    path = [(fixed_coordinate(p[0], WIDTH), fixed_coordinate(p[1], HEIGHT)) for p in action["path"]]
    segments = list(zip(path, path[1:])) or [(path[0], path[0])]
    radius = action["width_pixels"] * GRID // 2
    radius2 = radius * radius
    # A sample is at most 136 fixed units from its pixel center; use 137.
    outer2 = (radius + 137) ** 2
    mask = {}
    for (ax, ay), (bx, by) in segments:
        left = max(0, (min(ax, bx) - radius) // GRID)
        right = min(WIDTH - 1, (max(ax, bx) + radius) // GRID)
        top = max(0, (min(ay, by) - radius) // GRID)
        bottom = min(HEIGHT - 1, (max(ay, by) + radius) // GRID)
        for y in range(top, bottom + 1):
            for x in range(left, right + 1):
                index = y * WIDTH + x
                old_mask = mask.get(index, 0)
                if old_mask == 65535 or not within(x * GRID + 128, y * GRID + 128, ax, ay, bx, by, outer2):
                    continue
                bits = old_mask
                for sy, oy in enumerate(SAMPLES):
                    for sx, ox in enumerate(SAMPLES):
                        bit = 1 << (sy * 4 + sx)
                        if not bits & bit and within(x * GRID + ox, y * GRID + oy, ax, ay, bx, by, radius2):
                            bits |= bit
                if bits:
                    mask[index] = bits
                    if len(mask) > MAX_FOOTPRINT:
                        raise RuleError("stroke footprint exceeds 65,536 pixels (one sixteenth)")
    return mask


def render(pixels, action, channel):
    validate_action(action)
    if channel not in CHANNELS:
        raise RuleError("invalid channel")
    if action["action"] == "pass":
        return pixels, {"footprint_pixels": 0, "changed_pixels": 0}
    mask = brush_mask(action)
    result = bytearray(pixels)
    c = CHANNELS.index(channel)
    alpha = Fraction(str(action["opacity"]))
    denominator = 16 * alpha.denominator
    changed = 0
    for index, bits in mask.items():
        offset = index * 3 + c
        weight = bits.bit_count() * alpha.numerator
        value = (result[offset] * (denominator - weight) + action["target"] * weight + denominator // 2) // denominator
        if value != result[offset]:
            result[offset] = value
            changed += 1
    return bytes(result), {"footprint_pixels": len(mask), "changed_pixels": changed}


def png_bytes(pixels):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    rows = b"".join(b"\0" + pixels[y * WIDTH * 3:(y + 1) * WIDTH * 3] for y in range(HEIGHT))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b""))


def svg_bytes(png):
    encoded = base64.b64encode(png).decode("ascii")
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="1024" height="1024" viewBox="0 0 1024 1024">'
            f'<title>8 / 8 / 8 — current canvas</title><image width="1024" height="1024" href="data:image/png;base64,{encoded}"/></svg>\n').encode()


def json_bytes(value):
    return (json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".888-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextmanager
def locked(root):
    root.mkdir(parents=True, exist_ok=True)
    lock = root / ".turn.lock"
    try:
        fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise RuleError("local turn lock exists; inspect the interrupted/concurrent invocation") from exc
    try:
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        yield
    finally:
        lock.unlink()


def materialize(root):
    root = Path(root)
    state, pixels = load_state(root)
    png = png_bytes(pixels)
    atomic_write(root / "state/current.png", png)
    atomic_write(root / "state/current.svg", svg_bytes(png))
    return {"files": ["state/current.png", "state/current.svg"], "revision": state["revision"]}


def initialize(root, epoch):
    root = Path(root)
    with locked(root):
        if (root / "state/canvas.json").exists():
            raise RuleError("canvas already initialized; reset requires a new edition")
        state = make_state(bytes(WIDTH * HEIGHT * 3), epoch)
        png = png_bytes(bytes(WIDTH * HEIGHT * 3))
        atomic_write(root / "state/current.png", png)
        atomic_write(root / "state/current.svg", svg_bytes(png))
        atomic_write(root / "state/canvas.json", json_bytes(state))
    return {"files": ["state/current.png", "state/current.svg", "state/canvas.json"], "revision": state["revision"], "epoch": state["epoch"]}


def resolve(root, slot, base_hash, now, provenance, action=None, fault=None):
    root = Path(root)
    now_time = iso(now)
    if type(slot) is not int or slot < 0:
        raise RuleError("slot must be a nonnegative integer")
    if not isinstance(provenance, str) or not 1 <= len(provenance) <= 2000:
        raise RuleError("provenance must be 1 to 2000 characters")
    if fault is not None and (not isinstance(fault, str) or not 1 <= len(fault) <= 2000):
        raise RuleError("fault reason must be 1 to 2000 characters")
    with locked(root):
        state, pixels = load_state(root)
        if state["revision"] != base_hash:
            raise RuleError("stale base revision")
        info = slot_info(state, now_time)
        if slot <= state["last_slot"]:
            raise RuleError("slot already resolved")
        if slot > info["slot"]:
            raise RuleError("slot is in the future")
        if fault is None and slot != info["slot"]:
            raise RuleError("slot deadline has passed; record a fault, never a backdated stroke")
        if slot - state["last_slot"] > 4096:
            raise RuleError("more than 4096 unrecorded slots; operator recovery required")
        channel = CHANNELS[(slot % 24) // 8]
        if fault is None:
            new_pixels, stats = render(pixels, action, channel)
        else:
            new_pixels, stats = pixels, {"footprint_pixels": 0, "changed_pixels": 0}
        output = {}
        for number in range(state["last_slot"] + 1, slot + 1):
            path = f"turns/{number:06d}.json"
            if (root / path).exists():
                raise RuleError("turn file already exists; inspect interrupted write before continuing")
            is_target = number == slot
            status = ("fault" if fault is not None else action["action"]) if is_target else "fault"
            before_hash = state["pixel_sha256"]
            next_pixels = new_pixels if is_target else pixels
            start = iso(state["epoch"]) + timedelta(hours=number)
            event = {
                "schema": "8.8.8/turn/v1", "slot": number,
                "cycle": number // 24, "slot_in_cycle": number % 24,
                "channel": CHANNELS[(number % 24) // 8], "status": status,
                "scheduled_for": stamp(start), "deadline": stamp(start + timedelta(hours=1)),
                "observed_at": stamp(now_time), "base_revision": state["revision"],
                "before_pixel_sha256": before_hash,
                "after_pixel_sha256": hashlib.sha256(next_pixels).hexdigest(),
                "action": action if is_target and fault is None else None,
                "fault": (fault if is_target else "missed_slot") if status == "fault" else None,
                "provenance": provenance if is_target else "controller: observed unrecorded elapsed slot",
                "renderer": RENDERER, "charter": CHARTER,
                **(stats if is_target else {"footprint_pixels": 0, "changed_pixels": 0}),
            }
            state = make_state(next_pixels, state["epoch"], number, {"slot": number, "status": status, "path": path})
            event["result_revision"] = state["revision"]
            output[path] = json_bytes(event)
            if status != "fault":
                output[f"snapshots/{number:06d}.png"] = png_bytes(next_pixels)
                output[f"snapshots/{number:06d}.json"] = json_bytes(state)
            pixels = next_pixels
        png = png_bytes(pixels)
        output["state/current.png"] = png
        output["state/current.svg"] = svg_bytes(png)
        # State is the commit marker: it is atomically replaced after derived files.
        output["state/canvas.json"] = json_bytes(state)
        for path, data in output.items():
            atomic_write(root / path, data)
    return {"files": list(output), "slot": slot, "channel": channel, "status": event["status"],
            "revision": state["revision"], "pixel_sha256": state["pixel_sha256"], **stats}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init")
    init.add_argument("--root", required=True)
    init.add_argument("--epoch", required=True)
    inspect = commands.add_parser("inspect")
    inspect.add_argument("--root", required=True)
    inspect.add_argument("--now", required=True)
    images = commands.add_parser("materialize")
    images.add_argument("--root", required=True)
    for name in ("apply", "fault"):
        sub = commands.add_parser(name)
        sub.add_argument("--root", required=True)
        sub.add_argument("--slot", type=int, required=True)
        sub.add_argument("--base-hash", required=True)
        sub.add_argument("--now", required=True)
        sub.add_argument("--provenance", required=True)
        sub.add_argument("--action" if name == "apply" else "--reason", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            result = initialize(args.root, args.epoch)
        elif args.command == "inspect":
            state, _ = load_state(args.root)
            result = slot_info(state, args.now)
        elif args.command == "materialize":
            result = materialize(args.root)
        elif args.command == "apply":
            action = json.loads(Path(args.action).read_text())
            result = resolve(args.root, args.slot, args.base_hash, args.now, args.provenance, action=action)
        else:
            result = resolve(args.root, args.slot, args.base_hash, args.now, args.provenance, fault=args.reason)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (RuleError, OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"error": str(exc), "type": type(exc).__name__}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
