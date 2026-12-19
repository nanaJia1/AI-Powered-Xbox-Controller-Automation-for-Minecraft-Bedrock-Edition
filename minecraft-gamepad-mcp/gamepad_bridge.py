"""Local bridge that owns a virtual Xbox controller outside the sandbox.

Improvements over the Codex original
-------------------------------------
- **Timed look pulse** – ``look`` now holds the right stick for
  ``duration_ms``, then auto-centres.  This makes camera turns
  predictable instead of relying on the caller to send a separate
  ``neutral()`` at the right moment.
- **look_degrees** – converts a yaw/pitch request in degrees into a
  timed stick pulse using a configurable sensitivity factor.
- **More buttons** – DPad, LS, RS are now supported.
- **Tap action** – press + release with configurable hold time.
- **Input validation** – every value is clamped/validated before being
  sent to ViGEm; bad input produces a clear error instead of a crash.
- **Atomic file writes** – responses are written to a temp file first,
  then renamed, so the MCP server never reads a partial JSON blob.
- **Graceful shutdown** – Ctrl-C centres the sticks before exiting.
- **Configurable queue path** – set MC_GAMEPAD_QUEUE env var, or it
  falls back to a ``bridge-queue`` dir next to this script.
"""

from __future__ import annotations

import ctypes
import json
import os
import pathlib
import signal
import sys
import time
from typing import Any

# ---------------------------------------------------------------------------
# vgamepad import – tries the vendored copy first, then system-installed
# ---------------------------------------------------------------------------

_vendor_dir = str(pathlib.Path(__file__).resolve().parent / "vendor")
if _vendor_dir not in sys.path:
    sys.path.insert(0, _vendor_dir)

try:
    import vgamepad as vg
except ImportError as exc:
    print(
        f"ERROR: could not import vgamepad: {exc}\n"
        "Install it with:  pip install vgamepad>=0.1.0\n"
        "And make sure ViGEmBus is installed: "
        "https://github.com/nefarius/ViGEmBus/releases",
        file=sys.stderr,
        flush=True,
    )
    sys.exit(1)

# ---------------------------------------------------------------------------
# Queue path
# ---------------------------------------------------------------------------

ROOT = pathlib.Path(os.environ.get(
    "MC_GAMEPAD_QUEUE",
    str(pathlib.Path(__file__).resolve().parent / "bridge-queue"),
))
COMMANDS = ROOT / "commands"
RESPONSES = ROOT / "responses"
COMMANDS.mkdir(parents=True, exist_ok=True)
RESPONSES.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# Gamepad setup
# ---------------------------------------------------------------------------

try:
    pad = vg.VX360Gamepad()
except Exception as exc:
    print(
        f"ERROR: could not create virtual gamepad: {exc}\n"
        "Make sure ViGEmBus driver is installed and running.",
        file=sys.stderr,
        flush=True,
    )
    sys.exit(1)

# ---------------------------------------------------------------------------
# Button map (extended)
# ---------------------------------------------------------------------------

BUTTONS: dict[str, str] = {
    "a":         "XUSB_GAMEPAD_A",
    "b":         "XUSB_GAMEPAD_B",
    "x":         "XUSB_GAMEPAD_X",
    "y":         "XUSB_GAMEPAD_Y",
    "lb":        "XUSB_GAMEPAD_LEFT_SHOULDER",
    "rb":        "XUSB_GAMEPAD_RIGHT_SHOULDER",
    "back":      "XUSB_GAMEPAD_BACK",
    "start":     "XUSB_GAMEPAD_START",
    "dpadup":    "XUSB_GAMEPAD_DPAD_UP",
    "dpaddown":  "XUSB_GAMEPAD_DPAD_DOWN",
    "dpadleft":  "XUSB_GAMEPAD_DPAD_LEFT",
    "dpadright": "XUSB_GAMEPAD_DPAD_RIGHT",
    "ls":        "XUSB_GAMEPAD_LEFT_THUMB",
    "rs":        "XUSB_GAMEPAD_RIGHT_THUMB",
}

# ---------------------------------------------------------------------------
# Sensitivity calibration
#
# DEGREES_PER_MS is how many degrees the camera turns per millisecond at
# full-stick deflection.  Adjust this if the camera over- or under-shoots.
#
# Default: calibrated from user's Minecraft Bedrock on Windows (at ~3rd controller
# sensitivity notch): ~74° per 500 ms ≈ 0.15 °/ms (600 ms per 90°).
#
# Set the environment variable MC_SENSITIVITY to override.
# ---------------------------------------------------------------------------

DEGREES_PER_MS: float = float(os.environ.get("MC_SENSITIVITY", "0.15"))

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def clamp(value: Any, lo: float = -1.0, hi: float = 1.0) -> float:
    """Clamp *value* to [lo, hi], converting to float first."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(lo, min(hi, v))


def axis(value: Any) -> int:
    """Convert a -1..1 float to a -32768..32767 integer."""
    return int(clamp(value) * 32767)


def _set_neutral() -> None:
    """Centre both sticks and release triggers."""
    pad.left_joystick(x_value=0, y_value=0)
    pad.right_joystick(x_value=0, y_value=0)
    pad.left_trigger(value=0)
    pad.right_trigger(value=0)
    pad.update()


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

def handle(name: str, args: dict[str, Any]) -> str:
    name = name.strip().lower()

    if name == "move":
        x = axis(args.get("x", 0))
        y = axis(args.get("y", 0))
        duration_ms = args.get("duration_ms")
        pad.left_joystick(x_value=x, y_value=y)
        pad.update()
        if duration_ms is not None:
            ms = max(20, min(10000, int(duration_ms)))
            time.sleep(ms / 1000.0)
            pad.left_joystick(x_value=0, y_value=0)
            pad.update()
            return f"move x={x} y={y} for {ms}ms then centred"
        return f"move x={x} y={y}"

    elif name == "look":
        # Timed pulse: hold the right stick for duration_ms, then centre it.
        x = axis(args.get("x", 0))
        y = axis(args.get("y", 0))
        duration_ms = int(args.get("duration_ms", 200))
        duration_ms = max(20, min(2000, duration_ms))

        pad.right_joystick(x_value=x, y_value=y)
        pad.update()
        time.sleep(duration_ms / 1000.0)
        pad.right_joystick(x_value=0, y_value=0)
        pad.update()
        return f"look x={x} y={y} for {duration_ms}ms then centred"

    elif name == "look_degrees":
        yaw = float(args.get("yaw", 0))
        pitch = float(args.get("pitch", 0))

        # Convert degrees to a full-stick pulse duration in ms.
        # We always use full deflection (±32767) for consistency,
        # and vary only the duration.
        yaw_ms = abs(yaw) / DEGREES_PER_MS if yaw != 0 else 0
        pitch_ms = abs(pitch) / DEGREES_PER_MS if pitch != 0 else 0
        total_ms = max(yaw_ms, pitch_ms)
        if total_ms < 1:
            return "look_degrees: no rotation requested"

        # Scale stick values so both axes finish at the same time
        x_frac = (yaw_ms / total_ms) if total_ms else 0
        y_frac = (pitch_ms / total_ms) if total_ms else 0
        x_val = int(32767 * x_frac * (1 if yaw >= 0 else -1))
        y_val = int(32767 * y_frac * (1 if pitch >= 0 else -1))

        duration = max(50, min(3000, int(total_ms)))
        pad.right_joystick(x_value=x_val, y_value=y_val)
        pad.update()
        time.sleep(duration / 1000.0)
        pad.right_joystick(x_value=0, y_value=0)
        pad.update()
        return (
            f"look_degrees yaw={yaw}° pitch={pitch}° → "
            f"stick ({x_val},{y_val}) for {duration}ms"
        )

    elif name == "trigger":
        left_val = int(clamp(args.get("left", 0), 0, 1) * 255)
        right_val = int(clamp(args.get("right", 0), 0, 1) * 255)
        pad.left_trigger(value=left_val)
        pad.right_trigger(value=right_val)
        pad.update()
        return f"trigger left={left_val} right={right_val}"

    elif name == "button":
        raw_btn = str(args.get("button", "")).strip().lower()
        button_name = BUTTONS.get(raw_btn)
        if not button_name:
            supported = ", ".join(sorted(BUTTONS.keys()))
            raise ValueError(
                f"Unknown button '{raw_btn}'. Supported: {supported}"
            )
        button = getattr(vg.XUSB_BUTTON, button_name)
        action = str(args.get("action", "tap")).strip().lower()

        if action == "press":
            pad.press_button(button=button)
            pad.update()
            return f"button {raw_btn} pressed"
        elif action == "release":
            pad.release_button(button=button)
            pad.update()
            return f"button {raw_btn} released"
        elif action == "tap":
            tap_ms = int(args.get("tap_ms", 80))
            tap_ms = max(30, min(1000, tap_ms))
            pad.press_button(button=button)
            pad.update()
            time.sleep(tap_ms / 1000.0)
            pad.release_button(button=button)
            pad.update()
            return f"button {raw_btn} tapped ({tap_ms}ms)"
        else:
            raise ValueError(
                f"Unknown action '{action}'. Use press, release, or tap."
            )

    elif name == "neutral":
        _set_neutral()
        return "neutral – all inputs centred"

    elif name == "level_camera":
        # Force look straight down (-90°) for 1.2s to guarantee hitting the physical
        # floor anchor from any starting pitch (even looking straight up).
        pad.right_joystick(x_value=0, y_value=-32767)
        pad.update()
        time.sleep(1.2)
        pad.right_joystick(x_value=0, y_value=0)
        pad.update()
        time.sleep(0.08)
        # Pulse stick up by 90° using caller-provided up_ms or DEGREES_PER_MS calibration.
        up_ms = int(args.get("up_ms") or (90.0 / DEGREES_PER_MS))
        up_ms = max(100, min(2000, up_ms))
        pad.right_joystick(x_value=0, y_value=32767)
        pad.update()
        time.sleep(up_ms / 1000.0)
        pad.right_joystick(x_value=0, y_value=0)
        pad.update()
        return f"level_camera: anchored to floor (-90°) and pulsed +90° ({up_ms}ms) to level"

    elif name == "pillar_up":
        count = max(1, min(30, int(args.get("count", 1))))
        # Look straight down
        pad.right_joystick(x_value=0, y_value=-32767)
        pad.update()
        time.sleep(0.5)
        pad.right_joystick(x_value=0, y_value=0)
        pad.update()
        time.sleep(0.05)

        for i in range(count):
            # Jump (tap A)
            pad.press_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
            pad.update()
            time.sleep(0.12)
            pad.release_button(button=vg.XUSB_BUTTON.XUSB_GAMEPAD_A)
            pad.update()
            # Place block (tap LT) at jump peak
            pad.left_trigger(value=255)
            pad.update()
            time.sleep(0.12)
            pad.left_trigger(value=0)
            pad.update()
            time.sleep(0.28)
        return f"pillar_up: stacked {count} blocks underneath player"

    else:
        raise ValueError(f"Unknown command '{name}'")


# ---------------------------------------------------------------------------
# Graceful shutdown
# ---------------------------------------------------------------------------

_running = True


def _shutdown(signum: int, frame: Any) -> None:
    global _running
    _running = False


signal.signal(signal.SIGINT, _shutdown)
signal.signal(signal.SIGTERM, _shutdown)

# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------


def main() -> None:
    # Request 1 ms Windows timer resolution so stick pulse durations are accurate.
    timer_set = False
    if os.name == "nt":
        try:
            ctypes.windll.winmm.timeBeginPeriod(1)
            timer_set = True
        except Exception:
            pass

    print(
        f"Minecraft gamepad bridge ready  (queue: {ROOT})\n"
        f"  sensitivity: {DEGREES_PER_MS} °/ms  "
        f"(set MC_SENSITIVITY env var to adjust)",
        flush=True,
    )

    try:
        while _running:
            for command_path in sorted(COMMANDS.glob("*.json")):
                request: dict[str, Any] = {}
                rid = command_path.stem
                try:
                    raw = command_path.read_text(encoding="utf-8")
                    command_path.unlink(missing_ok=True)
                except PermissionError:
                    # Writer / AV on Windows may briefly lock the newly renamed file; retry next tick.
                    continue
                except FileNotFoundError:
                    continue
                except Exception as exc:
                    response = {"ok": False, "error": str(exc)}
                else:
                    try:
                        request = json.loads(raw)
                        rid = request.get("id") or rid
                        message = handle(request["name"], request.get("arguments", {}))
                        response = {"ok": True, "message": message}
                    except Exception as exc:
                        response = {"ok": False, "error": str(exc)}

                # Atomic write for the response
                response_path = RESPONSES / f"{rid}.json"
                tmp_path = RESPONSES / f"{rid}.tmp"
                tmp_path.write_text(
                    json.dumps(response, separators=(",", ":")),
                    encoding="utf-8",
                )
                tmp_path.replace(response_path)
            time.sleep(0.01)

        # On shutdown, centre everything so the character doesn't walk off a cliff
        print("\nShutting down – centring gamepad…", flush=True)
        _set_neutral()
    finally:
        if timer_set:
            try:
                ctypes.windll.winmm.timeEndPeriod(1)
            except Exception:
                pass


if __name__ == "__main__":
    main()
