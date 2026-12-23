"""Live telemetry reader and Behavior Pack helper for Minecraft Bedrock.

Reads ``MC_TEL {...}`` lines written by ``mc_telemetry_bp`` into Minecraft's
``ContentLog`` file, providing real-time player coordinates, head position,
camera yaw/pitch, and aimed block/face for closed-loop camera & movement control.
"""

from __future__ import annotations

import json
import math
import os
import pathlib
import re
import shutil
import time
from dataclasses import dataclass
from typing import Any

BP_UUID = "a1f4c820-3b7d-4e9a-9c12-6d5e7f8a1001"
BP_VERSION = [1, 0, 0]
BP_DIR_NAME = "mc_telemetry_bp"
MARKER = "MC_TEL "

FACE_OFFSET = {
    "Up":    (0.5, 1.0, 0.5),
    "Down":  (0.5, 0.0, 0.5),
    "North": (0.5, 0.5, 0.0),   # -Z face
    "South": (0.5, 0.5, 1.0),   # +Z face
    "West":  (0.0, 0.5, 0.5),   # -X face
    "East":  (1.0, 0.5, 0.5),   # +X face
}

FACE_NORMAL = {
    "Up":    (0,  1,  0),
    "Down":  (0, -1,  0),
    "North": (0,  0, -1),
    "South": (0,  0,  1),
    "West":  (-1, 0,  0),
    "East":  (1,  0,  0),
}


@dataclass(frozen=True)
class TelemetrySample:
    x: float
    y: float
    z: float
    hx: float
    hy: float
    hz: float
    yaw: float
    pitch: float
    hit: tuple[int, int, int, str, str] | None
    age_s: float
    source_file: str
    t_ms: float = 0.0  # BP 写这条记录的时间；0 = 旧版行为包


# ---------------------------------------------------------------------------
# Angle & 3D aiming geometry (Minecraft Bedrock conventions)
# ---------------------------------------------------------------------------

def wrap_deg(angle: float) -> float:
    """Wrap any angle in degrees to (-180, 180]."""
    wrapped = (angle + 180.0) % 360.0 - 180.0
    return 180.0 if wrapped == -180.0 else wrapped


def yaw_from_delta(dx: float, dz: float) -> float:
    """Compute Bedrock yaw (-180..180) from a world XZ displacement vector.

    Bedrock yaw convention:
      0° = South (+Z), 90° = West (-X), ±180° = North (-Z), -90° = East (+X).
    """
    return wrap_deg(math.degrees(math.atan2(-dx, dz)))


def face_center(bx: int, by: int, bz: int, face: str) -> tuple[float, float, float]:
    """Return the exact world-space center of a block face."""
    ox, oy, oz = FACE_OFFSET[face]
    return (bx + ox, by + oy, bz + oz)


def aim_angles(
    hx: float,
    hy: float,
    hz: float,
    tx: float,
    ty: float,
    tz: float,
) -> tuple[float, float]:
    """Compute Bedrock (yaw, pitch) from head location (hx,hy,hz) to target point."""
    dx = tx - hx
    dy = ty - hy
    dz = tz - hz
    horiz = math.hypot(dx, dz)
    yaw = yaw_from_delta(dx, dz) if horiz > 1e-6 else 0.0
    pitch = -math.degrees(math.atan2(dy, horiz))
    return yaw, max(-89.5, min(89.5, pitch))


# ---------------------------------------------------------------------------
# ContentLog discovery & tail reader
# ---------------------------------------------------------------------------

def _bedrock_roots() -> list[pathlib.Path]:
    roots: list[pathlib.Path] = []
    appdata = os.environ.get("APPDATA")
    localappdata = os.environ.get("LOCALAPPDATA")
    if appdata:
        gdk = pathlib.Path(appdata) / "Minecraft Bedrock"
        if gdk.exists():
            roots.append(gdk)
    if localappdata:
        uwp = (
            pathlib.Path(localappdata)
            / "Packages"
            / "Microsoft.MinecraftUWP_8wekyb3d8bbwe"
            / "LocalState"
        )
        if uwp.exists():
            roots.append(uwp)
    return roots


def find_content_logs() -> list[pathlib.Path]:
    """Return ContentLog files sorted newest-modified first."""
    override = os.environ.get("MC_CONTENT_LOG")
    if override:
        p = pathlib.Path(override)
        return [p] if p.exists() else []

    candidates: list[pathlib.Path] = []
    for root in _bedrock_roots():
        for pattern in (
            "logs/ContentLog*.txt",
            "Users/*/games/com.mojang/logs/ContentLog*.txt",
            "Users/Shared/games/com.mojang/logs/ContentLog*.txt",
            "games/com.mojang/logs/ContentLog*.txt",
        ):
            candidates.extend(root.glob(pattern))

    candidates = [p for p in candidates if p.is_file()]
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates


def read_telemetry(max_age_s: float = 5.0) -> TelemetrySample | None:
    """Read the newest valid ``MC_TEL`` sample from Minecraft's ContentLog.

    Returns ``None`` if no log file exists, no telemetry line is present, or
    the log file has not been updated within ``max_age_s`` seconds.
    """
    logs = find_content_logs()
    if not logs:
        return None

    log_path = logs[0]
    try:
        stat = log_path.stat()
    except OSError:
        return None

    age_s = time.time() - stat.st_mtime
    if max_age_s > 0 and age_s > max_age_s:
        return None

    try:
        with log_path.open("rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            read_len = min(size, 32768)
            fh.seek(size - read_len)
            chunk = fh.read().decode("utf-8", errors="ignore")
    except OSError:
        return None

    for line in reversed(chunk.splitlines()):
        idx = line.find(MARKER)
        if idx == -1:
            continue
        raw_json = line[idx + len(MARKER):].strip()
        try:
            data: dict[str, Any] = json.loads(raw_json)
        except json.JSONDecodeError:
            continue

        raw_hit = data.get("hit")
        hit: tuple[int, int, int, str, str] | None = None
        if isinstance(raw_hit, list) and len(raw_hit) >= 5:
            hit = (
                int(raw_hit[0]),
                int(raw_hit[1]),
                int(raw_hit[2]),
                str(raw_hit[3]),
                str(raw_hit[4]),
            )

        return TelemetrySample(
            x=float(data["x"]),
            y=float(data["y"]),
            z=float(data["z"]),
            hx=float(data["hx"]),
            hy=float(data["hy"]),
            hz=float(data["hz"]),
            yaw=wrap_deg(float(data["yaw"])),
            pitch=float(data["pitch"]),
            hit=hit,
            age_s=round(age_s, 3),
            source_file=str(log_path),
            t_ms=float(data.get("t", 0)),
        )
    return None


def poll_telemetry(settle_s: float = 0.16, max_age_s: float = 5.0) -> TelemetrySample | None:
    """Return a sample written AFTER this call (i.e. after the last stick pulse).

    ContentLog is buffered, sometimes by many seconds, so wait for a record
    whose ``t`` is newer than this call (``MC_FRESH_TIMEOUT``, default 20s).
    File mtime (``max_age_s``) is only used for old Behavior Packs without ``t``.
    """
    start_ms = time.time() * 1000.0
    if settle_s > 0:
        time.sleep(settle_s)
    timeout = float(os.environ.get("MC_FRESH_TIMEOUT", "20"))
    deadline = time.monotonic() + timeout
    while True:
        sample = read_telemetry(max_age_s=1e12)
        if sample is None:
            print("  [telemetry] 日志里没有 MC_TEL 记录")
            return None
        if sample.t_ms == 0:
            print("  [telemetry] 记录里没有时间戳：新行为包没装上")
            return read_telemetry(max_age_s=max_age_s)
        # +100ms = one 2-tick script interval after the pulse ended
        if sample.t_ms >= start_ms + 100.0:
            return sample
        if time.monotonic() >= deadline:
            lag = time.time() - sample.t_ms / 1000.0
            print(f"  [telemetry] 等了 {timeout:.0f}s，最新记录仍是 {lag:.1f}s 前的")
            return None
        time.sleep(0.05)


# ---------------------------------------------------------------------------
# Behavior Pack installer & config helper
# ---------------------------------------------------------------------------

def _find_com_mojang_dirs() -> tuple[pathlib.Path | None, pathlib.Path | None]:
    """Return (user_com_mojang, shared_com_mojang) if found."""
    user_dir: pathlib.Path | None = None
    shared_dir: pathlib.Path | None = None

    for root in _bedrock_roots():
        if (root / "Users").exists():
            shared_cand = root / "Users" / "Shared" / "games" / "com.mojang"
            if shared_cand.exists():
                shared_dir = shared_cand
            for u in (root / "Users").iterdir():
                if u.is_dir() and u.name != "Shared":
                    cand = u / "games" / "com.mojang"
                    if cand.exists():
                        user_dir = cand
                        break
        elif (root / "games" / "com.mojang").exists():
            user_dir = root / "games" / "com.mojang"
            shared_dir = user_dir

    return user_dir, shared_dir


def install_behavior_pack(
    attach_latest_world: bool = False,
    enable_content_log: bool = False,
) -> list[str]:
    """Install ``mc_telemetry_bp`` to Minecraft's development_behavior_packs.

    Optionally enables ``content_log_file:1`` in ``options.txt`` and attaches
    the pack to the most recently modified world's ``world_behavior_packs.json``.
    """
    messages: list[str] = []
    src = pathlib.Path(__file__).resolve().parent / "behavior_pack" / BP_DIR_NAME
    if not src.exists():
        raise FileNotFoundError(f"Behavior pack source missing: {src}")

    user_dir, shared_dir = _find_com_mojang_dirs()
    dev_parent = shared_dir or user_dir
    if not dev_parent:
        raise RuntimeError("Could not locate Minecraft com.mojang directory.")

    dest = dev_parent / "development_behavior_packs" / BP_DIR_NAME
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(src, dest)
    messages.append(f"Installed Behavior Pack -> {dest}")

    if enable_content_log and user_dir:
        opts = user_dir / "minecraftpe" / "options.txt"
        if opts.exists():
            text = opts.read_text(encoding="utf-8", errors="ignore")
            new_text, n = re.subn(
                r"^content_log_file:\d+",
                "content_log_file:1",
                text,
                flags=re.MULTILINE,
            )
            if n == 0:
                new_text = text.rstrip("\n") + "\ncontent_log_file:1\n"
            if new_text != text:
                opts.write_text(new_text, encoding="utf-8")
                messages.append(f"Enabled content_log_file:1 in {opts} (restart Minecraft if already running)")
            else:
                messages.append(f"content_log_file:1 already enabled in {opts}")

    if attach_latest_world and user_dir:
        worlds_dir = user_dir / "minecraftWorlds"
        if worlds_dir.exists():
            worlds = [w for w in worlds_dir.iterdir() if w.is_dir() and (w / "levelname.txt").exists()]
            worlds.sort(key=lambda w: w.stat().st_mtime, reverse=True)
            if worlds:
                latest = worlds[0]
                world_name = (latest / "levelname.txt").read_text(encoding="utf-8", errors="ignore").strip()
                wbp = latest / "world_behavior_packs.json"
                entries: list[dict[str, Any]] = []
                if wbp.exists():
                    try:
                        entries = json.loads(wbp.read_text(encoding="utf-8"))
                    except json.JSONDecodeError:
                        entries = []
                if not any(e.get("pack_id") == BP_UUID for e in entries):
                    entries.append({"pack_id": BP_UUID, "version": BP_VERSION})
                    wbp.write_text(json.dumps(entries, indent=2), encoding="utf-8")
                    messages.append(f"Attached BP to latest world '{world_name}' ({latest.name})")
                else:
                    messages.append(f"BP already attached to latest world '{world_name}' ({latest.name})")

    return messages
