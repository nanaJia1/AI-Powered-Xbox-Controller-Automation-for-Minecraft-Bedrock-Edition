"""house_builder.py – Autonomous Minecraft house construction script.

Supports two modes automatically:
1. **Closed-loop Telemetry Mode** (recommended):
   When ``mc_telemetry_bp`` Behavior Pack is active and ContentLog is enabled,
   reads real-time ``(x, y, z, head, yaw, pitch, hit)`` from Minecraft every
   step to aim directly at target block faces, correct walking drift, and
   auto-calibrate movement/turn speed.
2. **Open-loop Dead-Reckoning Mode** (fallback & ``--dry-run``):
   Maintains a full 3D coordinate model in memory and uses calibrated stick
   pulses + periodic ``level_camera()`` floor anchors.

World coordinate conventions (Minecraft Bedrock):
  • X axis = East (+X) / West (-X)
  • Y axis = Up (+Y) / Down (-Y)
  • Z axis = South (+Z) / North (-Z)
  • Yaw: 0°=South (+Z), 90°=West (-X), ±180°=North (-Z), -90°/270°=East (+X)
  • Pitch: -90°=Up, 0°=Horizontal, +90°=Down

Usage:
  python house_builder.py --calibrate
  python house_builder.py --plan simple5x5 --dry-run
  python house_builder.py --plan simple5x5
"""

from __future__ import annotations

import argparse
import json
import math
import os
import pathlib
import sys
import time
from typing import NamedTuple

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from agent_tools import (
    ABORT_EVENT,
    arm_escape_abort,
    capture_screen,
    check_abort,
    closed_loop_look_to,
    ensure_live_telemetry,
    focus_and_resume_minecraft,
    send_gamepad,
    telemetry_diagnose,
)
from telemetry import (
    FACE_NORMAL,
    TelemetrySample,
    aim_angles,
    face_center,
    poll_telemetry,
    read_telemetry,
    wrap_deg,
    yaw_from_delta,
)

# ---------------------------------------------------------------------------
# World model
# ---------------------------------------------------------------------------

class Vec3(NamedTuple):
    x: int
    y: int
    z: int

    def __add__(self, other: "Vec3") -> "Vec3":
        return Vec3(self.x + other.x, self.y + other.y, self.z + other.z)

    def __sub__(self, other: "Vec3") -> "Vec3":
        return Vec3(self.x - other.x, self.y - other.y, self.z - other.z)


# Cardinal directions: facing angle -> unit step vector (X, Y=0, Z)
FACING_STEP = {
    0:   Vec3( 0, 0,  1),   # South  (+Z)
    90:  Vec3(-1, 0,  0),   # West   (-X)
    180: Vec3( 0, 0, -1),   # North  (-Z)
    270: Vec3( 1, 0,  0),   # East   (+X)
}

# ---------------------------------------------------------------------------
# Calibration constants (override via env vars)
# ---------------------------------------------------------------------------

MS_PER_BLOCK: float = float(os.environ.get("MC_MS_PER_BLOCK", "220"))
MS_PER_90DEG: float = float(os.environ.get("MC_MS_PER_90", "600"))
ACTION_GAP_MS: float = float(os.environ.get("MC_ACTION_GAP", "100"))
RELEVEL_EVERY: int = int(os.environ.get("MC_RELEVEL_EVERY", "8"))

CALIB_FILE = pathlib.Path(__file__).resolve().parent / "calibration.json"


def load_calibration() -> dict:
    """Load saved calibration (written by --calibrate or online adaptation)."""
    try:
        data = json.loads(CALIB_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_calibration(ctrl: "Controller") -> None:
    """Persist measured walk speed and stick rates so runs converge over time."""
    if ctrl.dry_run:
        return
    data = {
        "ms_per_block": round(ctrl.ms_per_block, 1),
        "ms_per_90": round(ctrl.ms_per_90, 1),
        "rate_full": round(ctrl.turn_rates.get("full", 90.0 / ctrl.ms_per_90), 5),
        "rate_half": round(ctrl.turn_rates.get("half", 90.0 / ctrl.ms_per_90), 5),
    }
    try:
        CALIB_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError as exc:
        print(f"  [calib] could not save {CALIB_FILE.name}: {exc}")


def gap(ms: float = ACTION_GAP_MS, dry_run: bool = False) -> None:
    if not dry_run and ms > 0:
        # Wake early if the user hits Escape (emergency stop).
        ABORT_EVENT.wait(ms / 1000.0)
        check_abort()


# ---------------------------------------------------------------------------
# Player state tracker
# ---------------------------------------------------------------------------

class PlayerState:
    """Tracks the player's position, facing, and pitch in memory."""

    def __init__(self, start: Vec3 = Vec3(0, 0, 0), facing: int = 0):
        self.pos = start
        self.facing = facing % 360   # 0=S, 90=W, 180=N, 270=E
        self.pitch = 0.0
        self.steps_since_relevel = 0
        self.placed_blocks: set[Vec3] = set()

    def turn_right(self) -> None:
        # Facing 0 (South +Z) -> right turn -> 90 (West -X)
        self.facing = (self.facing + 90) % 360

    def turn_left(self) -> None:
        # Facing 0 (South +Z) -> left turn -> 270 (East +X)
        self.facing = (self.facing + 270) % 360

    def turn_180(self) -> None:
        self.facing = (self.facing + 180) % 360

    def step_forward(self, blocks: int = 1) -> None:
        delta = FACING_STEP[self.facing]
        self.pos = Vec3(
            self.pos.x + delta.x * blocks,
            self.pos.y + delta.y * blocks,
            self.pos.z + delta.z * blocks,
        )
        self.steps_since_relevel += blocks

    def step_up(self, blocks: int = 1) -> None:
        self.pos = Vec3(self.pos.x, self.pos.y + blocks, self.pos.z)

    def sync(self, sample: TelemetrySample) -> None:
        self.pos = Vec3(
            math.floor(sample.x),
            math.floor(sample.y),
            math.floor(sample.z),
        )
        # Snap cardinal approximation for reporting
        snapped = int(round((sample.yaw % 360.0) / 90.0) * 90) % 360
        self.facing = snapped
        self.pitch = sample.pitch

    def report(self) -> str:
        return (
            f"pos=({self.pos.x},{self.pos.y},{self.pos.z}) "
            f"facing={self.facing}° pitch={self.pitch:.1f}°"
        )


# ---------------------------------------------------------------------------
# Low-level controller primitives
# ---------------------------------------------------------------------------

class Controller:
    """Thin wrapper around send_gamepad with logging, dry-run, and telemetry support."""

    def __init__(self, dry_run: bool = False, verbose: bool = True,
                 wait_telemetry: bool = True):
        self.dry_run = dry_run
        self.verbose = verbose
        self.wait_telemetry = wait_telemetry
        self._total_actions = 0
        self.ms_per_block = MS_PER_BLOCK
        self.ms_per_90 = MS_PER_90DEG
        self.turn_rates: dict[str, float] = {}
        saved = load_calibration()
        if "MC_MS_PER_BLOCK" not in os.environ and saved.get("ms_per_block"):
            self.ms_per_block = float(saved["ms_per_block"])
        if "MC_MS_PER_90" not in os.environ and saved.get("ms_per_90"):
            self.ms_per_90 = float(saved["ms_per_90"])
        if saved.get("rate_full"):
            self.turn_rates["full"] = float(saved["rate_full"])
        if saved.get("rate_half"):
            self.turn_rates["half"] = float(saved["rate_half"])
        self.has_telemetry = False
        self._last_tele_check = 0.0
        if not dry_run:
            self.has_telemetry = read_telemetry(max_age_s=5.0) is not None

    def check_telemetry_recovery(self) -> None:
        """If we started in open-loop mode, re-probe telemetry periodically and
        silently upgrade to closed-loop once the Behavior Pack starts flowing
        again (e.g. the game finished loading / user un-paused mid-build)."""
        if self.dry_run or self.has_telemetry:
            return
        now = time.monotonic()
        if now - self._last_tele_check < 2.0:
            return
        self._last_tele_check = now
        if read_telemetry(max_age_s=2.5) is not None:
            self.has_telemetry = True
            print("  [telemetry] BACK LIVE — upgraded to closed-loop mode mid-run.")

    def _send(self, name: str, args: dict) -> str:
        self._total_actions += 1
        self.check_telemetry_recovery()
        if self.dry_run:
            msg = f"[DRY] {name}({args})"
            if self.verbose:
                print(msg)
            return msg
        resp = send_gamepad(name, args)
        msg = resp.get("message", "")
        if self.verbose:
            print(f"  → {name}: {msg}")
        return msg

    def telemetry(self, max_age_s: float = 60.0) -> TelemetrySample | None:
        if self.dry_run or not self.has_telemetry:
            return None
        return read_telemetry(max_age_s=max_age_s)

    def neutral(self) -> None:
        self._send("neutral", {})

    def move_forward(self, duration_ms: float) -> None:
        """Walk forward at full stick for duration_ms using bridge-side timed pulse."""
        self._send("move", {"x": 0.0, "y": 1.0, "duration_ms": int(round(duration_ms))})
        gap(dry_run=self.dry_run)

    def move_backward(self, duration_ms: float) -> None:
        self._send("move", {"x": 0.0, "y": -1.0, "duration_ms": int(round(duration_ms))})
        gap(dry_run=self.dry_run)

    def move_stick(self, sx: float, sy: float, duration_ms: float) -> None:
        """Move with arbitrary left-stick vector (sx, sy) for strafing/micro-centering."""
        self._send(
            "move",
            {"x": round(sx, 3), "y": round(sy, 3), "duration_ms": int(round(duration_ms))},
        )
        gap(dry_run=self.dry_run)

    def turn_right_90(self) -> None:
        self._send("look", {"x": 1.0, "y": 0.0, "duration_ms": int(round(self.ms_per_90))})
        gap(dry_run=self.dry_run)

    def turn_left_90(self) -> None:
        self._send("look", {"x": -1.0, "y": 0.0, "duration_ms": int(round(self.ms_per_90))})
        gap(dry_run=self.dry_run)

    def turn_180(self) -> None:
        self.turn_right_90()
        self.turn_right_90()

    def look_to(self, target_yaw: float, target_pitch: float = 0.0, tol: float = 1.5,
                **extra) -> bool:
        """Turn camera to exact (yaw, pitch) via Behavior Pack telemetry if available."""
        if self.dry_run:
            self._total_actions += 1
            if self.verbose:
                print(f"[DRY] look_to(yaw={target_yaw:.1f}, pitch={target_pitch:.1f})")
            return True

        if self.has_telemetry:
            sens = 90.0 / self.ms_per_90
            ok, msg = closed_loop_look_to(
                target_yaw, target_pitch, tol_deg=tol, sensitivity=sens,
                rates=self.turn_rates, **extra,
            )
            self._total_actions += 1
            if self.verbose:
                print(f"  → look_to: {msg}")
            return ok
        return False

    def level_camera(self) -> None:
        """Re-anchor camera pitch to 0° horizontal."""
        if not self.dry_run and self.has_telemetry:
            cur = self.telemetry()
            if cur is not None:
                self.look_to(cur.yaw, 0.0, tol=1.5)
                return
        self._send("level_camera", {"up_ms": int(round(self.ms_per_90))})
        gap(250, dry_run=self.dry_run)

    def jump(self) -> None:
        self._send("button", {"button": "a", "action": "tap", "tap_ms": 120})
        gap(100, dry_run=self.dry_run)

    def place_block(self, hold_ms: int = 120) -> None:
        """LT = place / use item in Bedrock Edition controller defaults."""
        self._send("trigger", {"left": 1.0, "right": 0.0})
        try:
            if not self.dry_run:
                ABORT_EVENT.wait(hold_ms / 1000.0)
        finally:
            self._send("neutral", {})
        gap(dry_run=self.dry_run)

    def jump_and_place_underfoot(self) -> None:
        """Jump and place one block directly underneath."""
        if self.dry_run:
            self._send("pillar_up", {"count": 1})
            return
        self.look_to(self._current_yaw_or(0.0), 89.0, tol=3.0) if self.has_telemetry else self.look_down()
        self._send("pillar_up", {"count": 1})
        gap(150, dry_run=self.dry_run)

    def _current_yaw_or(self, fallback: float) -> float:
        cur = self.telemetry()
        return cur.yaw if cur is not None else fallback

    def look_down(self) -> None:
        self._send("look", {"x": 0.0, "y": -1.0, "duration_ms": int(round(self.ms_per_90))})
        gap(dry_run=self.dry_run)

    def set_sneak(self, enabled: bool) -> None:
        """Toggle crouch/sneak and verify via head-height (1.62 standing vs ~1.27 sneaking)."""
        if self.dry_run:
            self._send("button", {"button": "rs", "action": "tap"})
            return
        if self.has_telemetry:
            cur = self.telemetry()
            if cur is not None:
                is_sneaking = (cur.hy - cur.y) < 1.45
                if is_sneaking == enabled:
                    return
                self._send("button", {"button": "rs", "action": "tap", "tap_ms": 100})
                after = poll_telemetry(settle_s=0.18)
                if after is not None and ((after.hy - after.y) < 1.45) != enabled:
                    # Fallback toggle once
                    self._send("button", {"button": "rs", "action": "tap", "tap_ms": 100})
                return
        self._send("button", {"button": "rs", "action": "tap", "tap_ms": 100})

    def screenshot(self, path: str = "screen.png") -> str:
        if self.dry_run:
            return "[DRY] screenshot"
        return capture_screen(path, crop_minecraft=True)

    def stats(self) -> str:
        return f"Total actions sent: {self._total_actions}"


# ---------------------------------------------------------------------------
# High-level building primitives
# ---------------------------------------------------------------------------

class Builder:
    """Maintains player state and translates building goals into controller actions."""

    def __init__(self, ctrl: Controller, state: PlayerState):
        self.last_sample = None  # sample taken right after the last placement
        self.ctrl = ctrl
        self.state = state

    def sync_telemetry(self) -> TelemetrySample | None:
        s = self.ctrl.telemetry()
        if s is not None:
            self.state.sync(s)
        return s

    # -- Navigation ----------------------------------------------------------

    def face(self, target_facing: int) -> None:
        """Turn to face cardinal target_facing (0=S, 90=W, 180=N, 270=E)."""
        target_facing = target_facing % 360
        if self.ctrl.has_telemetry and not self.ctrl.dry_run:
            self.ctrl.look_to(wrap_deg(float(target_facing)), 0.0, tol=1.5)
            self.state.facing = target_facing
            return

        diff = (target_facing - self.state.facing) % 360
        if diff == 0:
            return
        elif diff == 90:
            self.ctrl.turn_right_90()
            self.state.turn_right()
        elif diff == 270:
            self.ctrl.turn_left_90()
            self.state.turn_left()
        elif diff == 180:
            self.ctrl.turn_180()
            self.state.turn_180()

    def walk(self, blocks: int) -> None:
        """Walk forward N blocks."""
        if blocks <= 0:
            return
        self.ctrl.move_forward(blocks * self.ctrl.ms_per_block)
        self.state.step_forward(blocks)
        if not self.ctrl.has_telemetry and self.state.steps_since_relevel >= RELEVEL_EVERY:
            print(f"  [relevel] {self.state.report()}")
            self.ctrl.level_camera()
            self.state.steps_since_relevel = 0

    def goto_point(
        self,
        tx: float,
        tz: float,
        tol: float = 0.20,
        keep_facing: bool = False,
    ) -> None:
        """Closed-loop walk to exact world (tx, tz) using Behavior Pack telemetry.

        - For short adjustments (dist < 0.65 or ``keep_facing=True`` within 3 blocks),
          projects the displacement onto the player's current facing and strafes/steps
          with the left stick instead of turning the camera around (eliminates 180°
          spin-arounds after placing each block or on tiny overshoots).
        - Uses reduced stick deflection when close (< 0.65 blocks) so center
          anchoring converges cleanly without overshooting.
        """
        if self.ctrl.dry_run or not self.ctrl.has_telemetry:
            self.goto_xz(math.floor(tx), math.floor(tz))
            return

        for attempt in range(10):
            check_abort()
            cur = poll_telemetry(settle_s=0.12 if attempt > 0 else 0.0, max_age_s=60.0)
            if cur is None:
                break
            self.state.sync(cur)
            dx = tx - cur.x
            dz = tz - cur.z
            dist = math.hypot(dx, dz)
            if dist <= tol:
                return

            use_strafe = (dist < 0.65) or (keep_facing and dist <= 3.0)
            if use_strafe:
                # Project world (dx, dz) onto current yaw's (right, forward) basis.
                yaw_rad = math.radians(cur.yaw)
                fwd_x, fwd_z = -math.sin(yaw_rad), math.cos(yaw_rad)
                right_x, right_z = -math.cos(yaw_rad), -math.sin(yaw_rad)
                local_fwd = dx * fwd_x + dz * fwd_z
                local_right = dx * right_x + dz * right_z
                norm = math.hypot(local_right, local_fwd) or 1.0
                stick_scale = 0.55 if dist < 0.65 else 0.9
                sx = (local_right / norm) * stick_scale
                sy = (local_fwd / norm) * stick_scale
                step_dist = min(dist, 3.0)
                pulse_ms = max(45.0, min(1000.0, (step_dist / stick_scale) * self.ctrl.ms_per_block))
                self.ctrl.move_stick(sx, sy, pulse_ms)
            else:
                # Long walk: turn to face target bearing and walk forward at full stick.
                bearing = yaw_from_delta(dx, dz)
                self.ctrl.look_to(bearing, 0.0, tol=2.0)
                step_dist = min(dist, 8.0)
                pulse_ms = max(40.0, min(1200.0, step_dist * self.ctrl.ms_per_block))
                self.ctrl.move_forward(pulse_ms)

            after = poll_telemetry(settle_s=0.14, max_age_s=60.0)
            if after is not None:
                moved = math.hypot(after.x - cur.x, after.z - cur.z)
                self.state.sync(after)
                if not use_strafe and moved > 0.15:
                    observed = pulse_ms / moved
                    if 60.0 < observed < 1200.0:
                        self.ctrl.ms_per_block = (
                            0.5 * self.ctrl.ms_per_block + 0.5 * observed
                        )
                elif moved <= 0.10 and dist > 0.4:
                    # Might be blocked by a 1-block ledge or mob; hop once
                    self.ctrl.jump()
                    self.ctrl.move_forward(max(120.0, 0.7 * self.ctrl.ms_per_block))

    def goto_xz(self, tx: int, tz: int) -> None:
        """Navigate to block center (tx + 0.5, tz + 0.5)."""
        if self.ctrl.has_telemetry and not self.ctrl.dry_run:
            self.goto_point(tx + 0.5, tz + 0.5, tol=0.28)
            return

        dz = tz - self.state.pos.z
        dx = tx - self.state.pos.x
        if dz > 0:
            self.face(0)
            self.walk(dz)
        elif dz < 0:
            self.face(180)
            self.walk(-dz)
        if dx > 0:
            self.face(270)
            self.walk(dx)
        elif dx < 0:
            self.face(90)
            self.walk(-dx)

    # -- Placing -------------------------------------------------------------

    def aim_and_place(
        self,
        target_block: Vec3,
        anchor: Vec3,
        anchor_face: str,
        retries: int = 2,
    ) -> bool:
        """Aim crosshair precisely at (anchor, anchor_face) and place target_block.

        In Telemetry Mode the trigger is ONLY pulled after the raycast confirms
        the crosshair sits on the intended anchor face; a failed placement is
        reported as failed (never silently counted as placed).
        """
        if self.ctrl.dry_run or not self.ctrl.has_telemetry:
            self.state.placed_blocks.add(target_block)
            self.ctrl.place_block()
            return True

        ax, ay, az = face_center(anchor.x, anchor.y, anchor.z, anchor_face)
        for attempt in range(retries + 2):
            check_abort()
            cur = poll_telemetry(settle_s=0.08 if attempt == 0 else 0.14, max_age_s=60.0)
            if cur is None:
                break

            # Already occupied (placed earlier or pre-existing): nothing to do.
            if cur.hit and (cur.hit[0], cur.hit[1], cur.hit[2]) == (
                target_block.x,
                target_block.y,
                target_block.z,
            ):
                self.state.placed_blocks.add(target_block)
                return True

            # Re-aim from the CURRENT head position every attempt.
            aim_yaw, aim_pitch = aim_angles(cur.hx, cur.hy, cur.hz, ax, ay, az)
            self.ctrl.look_to(aim_yaw, aim_pitch, tol=1.5)

            check = poll_telemetry(settle_s=0.14, max_age_s=60.0)
            if check is None:
                break
            if check.hit and (check.hit[0], check.hit[1], check.hit[2]) == (
                target_block.x,
                target_block.y,
                target_block.z,
            ):
                self.state.placed_blocks.add(target_block)
                return True
            if not check.hit or (check.hit[0], check.hit[1], check.hit[2], check.hit[3]) != (
                anchor.x, anchor.y, anchor.z, anchor_face
            ):
                # Crosshair not on the intended face: do NOT pull the trigger.
                if attempt < retries + 1:
                    continue
                break

            self.ctrl.place_block()
            after = poll_telemetry(settle_s=0.16, max_age_s=60.0)
            if after and after.hit:
                nx, ny, nz = after.hit[0], after.hit[1], after.hit[2]
                if (nx, ny, nz) == (target_block.x, target_block.y, target_block.z):
                    self.state.placed_blocks.add(target_block)
                    return True
            if attempt < retries + 1:
                # Recompute aim if player shifted slightly
                continue
        print(
            f"  [place FAIL] target=({target_block.x},{target_block.y},{target_block.z}) "
            f"anchor=({anchor.x},{anchor.y},{anchor.z},{anchor_face}) – not placed"
        )
        return False

    def place_at_feet(self) -> None:
        self.ctrl.look_down()
        self.ctrl.place_block()
        self.ctrl.level_camera()
        self.state.pitch = 0.0

    def pillar_up(self, height: int) -> None:
        """Stack blocks underfoot while jumping, verifying height when telemetry is active."""
        for _ in range(height):
            before = self.ctrl.telemetry() if not self.ctrl.dry_run else None
            self.ctrl.jump_and_place_underfoot()
            if before is not None:
                after = poll_telemetry(settle_s=0.25, max_age_s=60.0)
                if after and after.y < before.y + 0.7:
                    # Retry once if jump timing missed
                    self.ctrl.jump_and_place_underfoot()
            self.state.step_up()

    # -- Composite building actions -----------------------------------------

    def anchor_start(self) -> None:
        """Re-center before building: level camera, snap to nearest cardinal,
        walk to the center of the current block, and lock the build origin
        from LIVE position + camera instead of a stale floor() guess."""
        if self.ctrl.dry_run:
            return
        if not self.ctrl.has_telemetry:
            print("  [anchor] 没有遥测：跳过站位/镜头归中（开环模式可能跑偏）")
            return
        cur = poll_telemetry(settle_s=0.0, max_age_s=60.0)
        if cur is None:
            raise SystemExit("[anchor] 读不到最新遥测，停止建造。")
        self.state.sync(cur)  # sets facing to the nearest cardinal
        if not self.center_on_block(math.floor(cur.x), math.floor(cur.z)):
            raise SystemExit("[anchor] 起点归中失败，停止建造（避免整栋房子偏移）。")
        print(f"  [anchor] origin locked: {self.state.report()}")

    def center_on_block(
        self, bx: int, bz: int, tol: float = 0.18, tries: int = 3
    ) -> bool:
        """Stand at the center of block (bx, bz), then reset the camera.

        Camera goes to the current cardinal facing with pitch 0.  Both are
        verified against telemetry newer than the last stick pulse.
        """
        if self.ctrl.dry_run or not self.ctrl.has_telemetry:
            return False
        yaw = wrap_deg(float(self.state.facing))
        for _ in range(tries):
            check_abort()
            self.goto_point(bx + 0.5, bz + 0.5, tol=tol, keep_facing=True)
            aimed = self.ctrl.look_to(yaw, 0.0, tol=1.5)
            cur = poll_telemetry(settle_s=0.15, max_age_s=60.0)
            if cur is None:
                continue
            off = math.hypot(bx + 0.5 - cur.x, bz + 0.5 - cur.z)
            if aimed and off <= tol:
                self.state.sync(cur)
                print(f"  [center] OK 偏移={off:.2f} 格 yaw={cur.yaw:.1f} pitch={cur.pitch:.1f}")
                return True
            print(f"  [center] 重试：偏移={off:.2f} 格，镜头到位={aimed}")
        return False

    def build_floor(self, width: int, depth: int) -> None:
        """Place a flat floor patch (for open-loop/platform testing)."""
        self.anchor_start()
        print(f"\n[BUILD] Floor {width}x{depth} at {self.state.report()}")
        origin_x = self.state.pos.x
        origin_z = self.state.pos.z
        for col in range(width):
            self.goto_xz(origin_x + col, origin_z)
            self.face(0)
            for row in range(depth):
                if self.ctrl.has_telemetry and not self.ctrl.dry_run:
                    # Stand 1 block behind target when placing on top of ground
                    tx, tz = origin_x + col, origin_z + row
                    self.goto_point(tx + 0.5, tz - 1.2, tol=0.35)
                    self.aim_and_place(
                        Vec3(tx, self.state.pos.y, tz),
                        Vec3(tx, self.state.pos.y - 1, tz),
                        "Up",
                    )
                else:
                    self.place_at_feet()
                    if row < depth - 1:
                        self.walk(1)
        self.goto_xz(origin_x, origin_z)

    def _stand_for(
        self,
        bx: int,
        bz: int,
        anchor: Vec3,
        anchor_face: str,
        x0: int,
        z0: int,
        width: int,
        depth: int,
        dist: float = 2.0,
    ) -> tuple[float, float]:
        """Choose an unobstructed ground position ~2 blocks away looking at (anchor, anchor_face)."""
        nx, _, nz = FACE_NORMAL[anchor_face]
        if nx != 0 or nz != 0:
            # Side face: stand outside on the side the face points toward
            return (anchor.x + 0.5 + nx * dist, anchor.z + 0.5 + nz * dist)

        # Up face: stand outside the nearest wall edge so we never stand inside the block
        cx = x0 + (width - 1) / 2.0
        cz = z0 + (depth - 1) / 2.0
        if bx == x0:
            sx = x0 - dist
        elif bx == x0 + width - 1:
            sx = x0 + width - 1 + dist
        else:
            sx = bx + 0.5

        if bz == z0:
            sz = z0 - dist
        elif bz == z0 + depth - 1:
            sz = z0 + depth - 1 + dist
        else:
            sz = bz + 0.5

        if sx == bx + 0.5 and sz == bz + 0.5:
            sx = bx + 0.5 + (dist if bx >= cx else -dist)
        return (sx, sz)

    def _perimeter_chain(
        self, x0: int, z0: int, width: int, depth: int, start_side: str
    ) -> list[tuple[int, int, str, int, int]]:
        """Ordered perimeter cells ``(bx, bz, face_from_prev, prev_dx, prev_dz)``.

        Walks continuously around the rectangle starting from a corner so layers
        2+ can chain horizontally from one corner starter block using side faces.
        """
        cells: list[tuple[int, int, int, int]] = []
        # South wall: z = z0 + depth - 1, left-to-right +X
        # North wall: z = z0, right-to-left -X
        # Build canonical clockwise list starting at (x0, z0):
        # 1) North edge (x0 -> x0+width-1, z0)
        for x in range(x0, x0 + width):
            cells.append((x, z0, 1 if x > x0 else 0, 0))
        # 2) East edge (x0+width-1, z0+1 -> z0+depth-1)
        for z in range(z0 + 1, z0 + depth):
            cells.append((x0 + width - 1, z, 0, 1))
        # 3) South edge (x0+width-2 -> x0, z0+depth-1)
        for x in range(x0 + width - 2, x0 - 1, -1):
            cells.append((x, z0 + depth - 1, -1, 0))
        # 4) West edge (x0, z0+depth-2 -> z0+1)
        for z in range(z0 + depth - 2, z0, -1):
            cells.append((x0, z, 0, -1))

        out: list[tuple[int, int, str, int, int]] = []
        delta_to_face = {
            ( 1,  0): "East",
            (-1,  0): "West",
            ( 0,  1): "South",
            ( 0, -1): "North",
        }
        for i, (bx, bz, dx, dz) in enumerate(cells):
            if i == 0:
                out.append((bx, bz, "Up", 0, 0))
            else:
                out.append((bx, bz, delta_to_face[(dx, dz)], bx - dx, bz - dz))
        return out

    # -- 5x5 walls only, built from the center ------------------------------

    def fresh(self) -> TelemetrySample | None:
        return poll_telemetry(settle_s=0.0, max_age_s=60.0)

    def place_checked(self, target: Vec3, rounds: int = 2,
                      on_retry=None) -> bool:
        """Place ``target`` against any neighbour face visible from here.

        If the crosshair is already on a suitable face it pulls the trigger
        at once; otherwise it turns until the raycast is on such a face.
        """
        want = (target.x, target.y, target.z)

        def on_face(s) -> bool:
            if not s.hit or s.hit[3] not in FACE_NORMAL:
                return False
            n = FACE_NORMAL[s.hit[3]]
            return tuple(s.hit[i] + n[i] for i in range(3)) == want

        cur = self.last_sample or self.fresh()
        self.last_sample = None
        for attempt in range(rounds):
            if attempt:
                if on_retry:
                    on_retry()
                cur = self.fresh()
            if cur is None:
                return False
            if cur.hit and tuple(cur.hit[:3]) == want:
                self.last_sample = cur
                return True  # already there

            faces = []
            for name, n in FACE_NORMAL.items():
                anchor = tuple(want[i] - n[i] for i in range(3))
                center = face_center(*anchor, name)
                eye = (cur.hx, cur.hy, cur.hz)
                if sum((eye[i] - center[i]) * n[i] for i in range(3)) > 0.05:
                    faces.append((name != "Up", math.dist(eye, center), center, n))
            faces.sort()

            for _, _, center, n in faces:
                points = [center]
                if attempt:  # second round: also try off-center points
                    for axis in (i for i in range(3) if n[i] == 0):
                        for k in (0.3, -0.3):
                            p = list(center)
                            p[axis] += k
                            points.append(tuple(p))
                for point in points:
                    check_abort()
                    if not on_face(cur):
                        yaw, pitch = aim_angles(cur.hx, cur.hy, cur.hz, *point)
                        out: dict = {}
                        self.ctrl.look_to(yaw, pitch, tol=1.5, sample=cur,
                                          stop_when=on_face, out=out)
                        cur = out.get("sample") or self.fresh()
                        if cur is None:
                            return False
                    if on_face(cur):
                        self.ctrl.place_block(hold_ms=120 + 100 * attempt)
                        cur = self.fresh()
                        if cur is None:
                            return False
                        if cur.hit and tuple(cur.hit[:3]) == want:
                            self.last_sample = cur
                            return True
                        break  # trigger did not take: next round
                else:
                    continue
                break
        return False

    def build_walls(self, size: int = 5, height: int = 2) -> None:
        """Walls only. Stand at the center and never walk; just turn the camera.

        height is limited to 2: that is what can be seen from the ground.
        """
        self.anchor_start()
        cx, y0, cz = self.state.pos.x, self.state.pos.y, self.state.pos.z
        r = size // 2
        front = FACING_STEP[self.state.facing]
        door = (front.x * r, front.z * r)

        ring = [(x, z) for x in range(-r, r + 1) for z in range(-r, r + 1)
                if max(abs(x), abs(z)) == r and (x, z) != door]
        # corners first (neighbours would hide them), then clockwise
        ring.sort(key=lambda c: (abs(c[0]) + abs(c[1]) != 2 * r,
                                 math.atan2(c[1], c[0])))
        layers = min(height, 2)
        total = layers * len(ring)

        print(f"\n[计划] {size}x{size} 围墙，高 {layers}，门在正前方，共 {total} 块")
        print(f"[计划] 你站在中心 ({cx},{y0},{cz})，全程不走动")
        if self.ctrl.dry_run:
            return
        if not self.ctrl.has_telemetry:
            raise SystemExit("没有遥测，无法建墙。")

        def recenter():
            self.center_on_block(cx, cz)

        done, failed = 0, []
        for h in range(layers):
            queue = [Vec3(cx + x, y0 + h, cz + z) for x, z in ring]
            deferred: set = set()
            while queue:
                t = queue.pop(0)
                if self.place_checked(t, on_retry=recenter):
                    done += 1
                    print(f"  [{done}/{total}] 第{h + 1}层 ({t.x},{t.y},{t.z}) OK")
                    continue
                corner = abs(t.x - cx) == r and abs(t.z - cz) == r
                if corner and t not in deferred:
                    # keep the neighbours empty so the corner stays visible
                    near = [q for q in queue
                            if abs(q.x - t.x) + abs(q.z - t.z) == 1]
                    queue = [q for q in queue if q not in near] + [t] + near
                    deferred.add(t)
                    print(f"  角落 ({t.x},{t.y},{t.z}) 没放上，先不放它旁边的，稍后再来")
                else:
                    failed.append(t)
                    print(f"  ({t.x},{t.y},{t.z}) 失败")

        print(f"\n[结果] 成功 {done}/{total}")
        for t in failed:
            print(f"  缺：({t.x},{t.y},{t.z})")

    def build_simple_house(self, width: int = 5, depth: int = 5, height: int = 3) -> None:
        """Build a hollow rectangular house with walls, doorway, and roof.

        Places the house footprint 2 blocks ahead of the player's starting spot
        so the player stays outside on flat ground facing the doorway.
        """
        self.anchor_start()
        s = self.sync_telemetry()
        sx, y0, sz = self.state.pos.x, self.state.pos.y, self.state.pos.z
        facing = self.state.facing

        # Place footprint 2 blocks in front of player start
        if facing == 0:      # Facing South (+Z)
            x0, z0 = sx - width // 2, sz + 2
            door = (sx, z0)
        elif facing == 180:  # Facing North (-Z)
            x0, z0 = sx - width // 2, sz - 2 - depth + 1
            door = (sx, z0 + depth - 1)
        elif facing == 90:   # Facing West (-X)
            x0, z0 = sx - 2 - width + 1, sz - depth // 2
            door = (x0 + width - 1, sz)
        else:                # Facing East (+X, 270)
            x0, z0 = sx + 2, sz - depth // 2
            door = (x0, sz)

        # Always place the temporary step directly West of starter corner (x0, z0)
        # so Phase 2 (upper walls) and Phase 3 (roof) can reach (x0, *, z0) for every facing.
        step_pos = Vec3(x0 - 1, y0, z0)

        print(f"\n{'='*60}")
        print(f"BUILDING HOUSE {width}x{depth}x{height} (telemetry={'ON' if self.ctrl.has_telemetry else 'OFF'})")
        print(f"Footprint X=[{x0}..{x0+width-1}] Z=[{z0}..{z0+depth-1}] FloorY={y0} Door={door}")
        if s is not None:
            print(f"Live start: pos=({s.x:.2f},{s.y:.2f},{s.z:.2f}) yaw={s.yaw:.1f}°")
        print(f"{'='*60}\n")

        chain = self._perimeter_chain(x0, z0, width, depth, "N")

        # ---- Phase 1: Lower walls (layers 0 and 1, always visible via Up face from ground) ----
        for layer in range(min(2, height)):
            by = y0 + layer
            print(f"[WALL LAYER {layer + 1}/{height}] y={by}")
            for bx, bz, _, _, _ in chain:
                if (bx, bz) == door:
                    continue
                target = Vec3(bx, by, bz)
                anchor = Vec3(bx, by - 1, bz)
                stand_x, stand_z = self._stand_for(bx, bz, anchor, "Up", x0, z0, width, depth, dist=2.1)
                self.goto_point(stand_x, stand_z, tol=0.22, keep_facing=True)
                self.aim_and_place(target, anchor, "Up")

        # ---- Phase 2: Upper wall layers (y >= y0 + 2) ----
        # Place starter corner from a 1-block temporary step (so eye_y > y0+2),
        # or chain horizontally around the perimeter via side faces from ground.
        for layer in range(2, height):
            by = y0 + layer
            print(f"[WALL LAYER {layer + 1}/{height}] y={by}")

            # Build temporary step height = layer - 1 at step_pos so eye > by
            need_y = by - 1
            self.goto_point(step_pos.x + 0.5, step_pos.z + 0.5, tol=0.28)
            self.center_on_block(step_pos.x, step_pos.z)  # 垫高前归中
            cur_s = self.sync_telemetry()
            cur_y = math.floor(cur_s.y) if cur_s else self.state.pos.y
            if cur_y < need_y:
                self.pillar_up(need_y - cur_y)

            # Place corner starter (x0, by, z0) from step
            c_target = Vec3(x0, by, z0)
            c_anchor = Vec3(x0, by - 1, z0)
            self.aim_and_place(c_target, c_anchor, "Up")

            # Step off the temporary step onto flat ground outside the corner
            self.goto_point(x0 - 3.0, z0 + 0.5, tol=0.45)

            for idx, (bx, bz, face, px_prev, pz_prev) in enumerate(chain):
                if idx == 0:
                    continue  # Starter corner already placed
                # Note: layer >= 2 goes ABOVE the 2-high doorway, so include door x/z here!
                target = Vec3(bx, by, bz)
                anchor = Vec3(px_prev, by, pz_prev)
                stand_x, stand_z = self._stand_for(
                    bx, bz, anchor, face, x0, z0, width, depth, dist=2.2
                )
                self.goto_point(stand_x, stand_z, tol=0.22, keep_facing=True)
                self.aim_and_place(target, anchor, face)

        # ---- Phase 3: Roof (y = y0 + height) ----
        # Climb onto the roof corner (standing at y = ry + 1 with sneak enabled)
        # so nothing occludes placement and Bedrock sneak prevents edge falls.
        ry = y0 + height
        print(f"\n[ROOF] y={ry}")
        self.goto_point(step_pos.x + 0.5, step_pos.z + 0.5, tol=0.28)
        self.center_on_block(step_pos.x, step_pos.z)  # 垫高前归中
        cur_s = self.sync_telemetry()
        cur_y = math.floor(cur_s.y) if cur_s else self.state.pos.y
        if cur_y < ry:
            self.pillar_up(ry - cur_y)

        # Place starter roof block (x0, ry, z0) on top of corner wall, then step onto it
        self.aim_and_place(Vec3(x0, ry, z0), Vec3(x0, ry - 1, z0), "Up")
        self.goto_point(x0 + 0.5, z0 + 0.5, tol=0.35)
        self.ctrl.set_sneak(True)

        # Row 0 (z = z0): stand on (bx - 1, ry + 1, z0) and place (bx, ry, z0) via East face
        for ix in range(1, width):
            bx = x0 + ix
            self.goto_point(bx - 0.35, z0 + 0.5, tol=0.22, keep_facing=True)
            self.aim_and_place(Vec3(bx, ry, z0), Vec3(bx - 1, ry, z0), "East")

        # Rows 1..depth-1: stand on (bx, ry + 1, bz - 1) and place (bx, ry, bz) via South face
        for iz in range(1, depth):
            bz = z0 + iz
            xs = range(width - 1, -1, -1) if iz % 2 == 1 else range(width)
            for ix in xs:
                bx = x0 + ix
                self.goto_point(bx + 0.5, bz - 0.35, tol=0.22, keep_facing=True)
                self.aim_and_place(Vec3(bx, ry, bz), Vec3(bx, ry, bz - 1), "South")

        self.ctrl.set_sneak(False)
        # Step down safely outside the house
        self.goto_point(x0 - 2.5, z0 + depth + 1.5, tol=0.5)

        print(f"\n{'='*60}")
        print("HOUSE COMPLETE!")
        print(f"{'='*60}\n")
        print(self.ctrl.stats())


# ---------------------------------------------------------------------------
# House plans
# ---------------------------------------------------------------------------

PLANS = {
    "simple5x5": lambda b: b.build_walls(5, 2),
    "simple7x7": lambda b: b.build_simple_house(7, 7, 4),
    "tower3x3":  lambda b: b.build_simple_house(3, 3, 6),
    "platform":  lambda b: b.build_floor(5, 5),
}


# ---------------------------------------------------------------------------
# Calibration routine
# ---------------------------------------------------------------------------

def run_calibration(ctrl: Controller, no_resume: bool = False, resume_wait: float = 1.0) -> None:
    """Calibrate movement & turn speed, using live telemetry if available."""
    print(f"\nCalibration (current MC_MS_PER_BLOCK={ctrl.ms_per_block}, MC_MS_PER_90={ctrl.ms_per_90})")
    check_bridge()

    input("Stand on a flat open area, face South (Minecraft +Z), press Enter...")
    arm_escape_abort()

    # Wait until telemetry is GENUINELY live (game actually ticking),
    # instead of the old 1.6s probe that always lost the race against the
    # "Resuming…" transition and falsely reported NOT LIVE / BUFFERED.
    # Note: focus alone auto-resumes on modern Bedrock; blindly pressing
    # Escape would OPEN the pause menu and freeze the log.
    tel_sample, tel_msg = ensure_live_telemetry(
        timeout=float(os.environ.get("MC_TELEMETRY_TIMEOUT", "25.0")),
        allow_esc=not no_resume,
    )
    print(f"  [telemetry] {tel_msg}")
    ctrl.has_telemetry = tel_sample is not None
    state = PlayerState()
    b = Builder(ctrl, state)

    if ctrl.has_telemetry:
        print("\n[AUTO-CALIBRATION] Live Behavior Pack telemetry detected!")
        ctrl.level_camera()
        s0 = poll_telemetry(settle_s=0.16)
        assert s0 is not None

        # 1. Measure right-stick turn speed at FULL and HALF deflection.
        # Bedrock's stick curve is non-linear, and closed-loop aiming uses
        # reduced-deflection pulses, so both rates must be measured.
        for defl, ms in ((1.0, 500), (0.5, 700)):
            a0 = poll_telemetry(settle_s=0.16)
            if a0 is None:
                break
            ctrl._send("look", {"x": defl, "y": 0.0, "duration_ms": ms})
            a1 = poll_telemetry(settle_s=0.18)
            if a1 is None:
                break
            dyaw = wrap_deg(a1.yaw - a0.yaw)
            if abs(dyaw) > 5.0:
                rate = abs(dyaw) / (ms * defl)
                ctrl.turn_rates["full" if defl == 1.0 else "half"] = rate
                if defl == 1.0:
                    ctrl.ms_per_90 = round(90.0 / rate, 1)
                print(
                    f"  Measured turn @{defl:.1f} stick: {dyaw:+.2f}° in {ms}ms -> "
                    f"{rate:.4f} °/ms per unit deflection"
                )

        # Turn back to South (0°)
        ctrl.look_to(0.0, 0.0, tol=1.5)

        # 2. Measure walk speed over a 1000ms pulse
        w0 = poll_telemetry(settle_s=0.16)
        ctrl.move_forward(1000)
        w1 = poll_telemetry(settle_s=0.22)
        if w0 is not None and w1 is not None:
            dist = math.hypot(w1.x - w0.x, w1.z - w0.z)
            if dist > 0.5:
                ctrl.ms_per_block = round(1000.0 / dist, 1)
                print(
                    f"  Measured walk: {dist:.2f} blocks in 1000ms -> "
                    f"MC_MS_PER_BLOCK={ctrl.ms_per_block:.0f} ms"
                )

        # 3. Verify closed-loop return to exact origin
        print(f"\nReturning to start ({s0.x:.2f}, {s0.z:.2f}) via closed-loop navigation…")
        b.goto_point(s0.x, s0.z, tol=0.25)
        ctrl.look_to(s0.yaw, 0.0, tol=1.5)
        sf = poll_telemetry(settle_s=0.16)
        if sf is not None:
            err = math.hypot(sf.x - s0.x, sf.z - s0.z)
            print(
                f"Done! Final=({sf.x:.2f},{sf.z:.2f}) yaw={sf.yaw:.2f}° "
                f"(error={err:.2f} blocks, Δyaw={wrap_deg(sf.yaw - s0.yaw):+.2f}°)"
            )
        save_calibration(ctrl)
        print(
            f"\nCalibration saved to {CALIB_FILE.name} (auto-loaded next run).\n"
            "Optional env overrides for this world:\n"
            f"  set MC_MS_PER_BLOCK={int(round(ctrl.ms_per_block))}\n"
            f"  set MC_MS_PER_90={int(round(ctrl.ms_per_90))}\n"
            f"  set MC_SENSITIVITY={90.0 / ctrl.ms_per_90:.4f}"
        )
        return

    # Open-loop fallback square walk
    print("Telemetry not detected – running open-loop 5x5 square calibration.")
    ctrl.level_camera()
    for side in ["South", "West", "North", "East"]:
        print(f"  → walking {side}...")
        b.walk(5)
        b.ctrl.turn_right_90()
        b.state.turn_right()

    print(f"\nFinal state: {state.report()}")
    print("Expected: pos=(0,0,0) facing=0° (South)")


def check_bridge() -> None:
    """Verify gamepad_bridge.py is running before switching to Minecraft."""
    try:
        send_gamepad("neutral", {}, timeout=2.0)
    except RuntimeError as exc:
        raise RuntimeError(
            "Gamepad bridge 未响应。请先双击运行 start-gamepad-bridge.cmd，"
            "并保持该窗口开着后再运行本脚本。\n"
            f"Original error: {exc}"
        ) from exc


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Autonomous Minecraft house builder.\n"
                    "Make sure start-gamepad-bridge.cmd is running first.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--plan",
        choices=list(PLANS.keys()),
        default="simple5x5",
        help="Building plan to execute (default: simple5x5)",
    )
    parser.add_argument(
        "--facing",
        type=int,
        default=180,
        help="Starting facing in degrees: 0=South 90=West 180=North 270=East",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print all actions without sending them to the bridge",
    )
    parser.add_argument(
        "--calibrate",
        action="store_true",
        help="Run calibration (auto-calibrates if Behavior Pack telemetry is live)",
    )
    parser.add_argument("--verbose", action="store_true", default=True)
    parser.add_argument(
        "--resume-wait",
        type=float,
        default=1.0,
        help="Seconds to wait after focusing Minecraft before pressing Resume Game (default: 1.0)",
    )
    parser.add_argument(
        "--no-resume",
        action="store_true",
        help="Do not send Escape (Resume Game) after focusing Minecraft",
    )
    parser.add_argument(
        "--no-prompt",
        action="store_true",
        help="Start immediately without waiting for Enter",
    )
    parser.add_argument(
        "--no-wait-tel",
        action="store_true",
        help="Skip the adaptive telemetry-readiness wait (single quick probe only)",
    )
    args = parser.parse_args()

    ctrl = Controller(dry_run=args.dry_run, verbose=args.verbose,
                      wait_telemetry=not args.no_wait_tel)
    state = PlayerState(facing=args.facing)

    if args.calibrate:
        run_calibration(ctrl, no_resume=args.no_resume, resume_wait=args.resume_wait)
        return

    builder = Builder(ctrl, state)
    plan_fn = PLANS[args.plan]

    print(f"\nExecuting plan: {args.plan}")
    print(f"Starting at: {state.report()}")

    if not args.dry_run:
        check_bridge()
        if not args.no_prompt:
            input(
                "Press Enter to begin (script will focus Minecraft and wait "
                "until live telemetry confirms the world is actually ticking)..."
            )
        arm_escape_abort()
        print("Escape 急停监听已启动：运行中随时按 Esc 即可立即停止。")
        print("Opening/focusing Minecraft window and waiting for live telemetry…")
        if ctrl.wait_telemetry:
            # Long, adaptive readiness wait: focus, then poll until the BP log
            # actually updates (game truly ticking). Nudges Escape only if the
            # log stays frozen, so a stuck pause menu still gets resolved.
            tel_sample, tel_msg = ensure_live_telemetry(
                timeout=float(os.environ.get("MC_TELEMETRY_TIMEOUT", "25.0")),
                allow_esc=not args.no_resume,
            )
            print(f"  [telemetry] {tel_msg}")
        else:
            tel_sample = read_telemetry(max_age_s=2.0)
            if tel_sample is None:
                print(telemetry_diagnose())
        ctrl.has_telemetry = tel_sample is not None
        if tel_sample is not None:
            print(f"Behavior Pack telemetry: ACTIVE (age={tel_sample.age_s}s, pos=({tel_sample.x:.2f},{tel_sample.y:.2f},{tel_sample.z:.2f}))")
        else:
            print("Behavior Pack telemetry: NOT LIVE / BUFFERED (using safe open-loop mode)")
            print("  开环模式下仍会持续尝试切回闭环；确认已进世界、按 Esc 关闭暂停菜单后重新运行。")
        ctrl.level_camera()

    try:
        plan_fn(builder)
        save_calibration(ctrl)
    except KeyboardInterrupt:
        print("\n[STOPPED] 已检测到 Esc / 中断信号，程序已安全停止。")
    finally:
        if not args.dry_run:
            try:
                ctrl.neutral()
            except Exception:
                pass


if __name__ == "__main__":
    main()