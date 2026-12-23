"""Helper tool for Antigravity agent to control Minecraft and capture screen."""

import argparse
import ctypes
from ctypes import wintypes
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import uuid
from PIL import ImageGrab

from telemetry import (
    find_content_logs,
    install_behavior_pack,
    poll_telemetry,
    read_telemetry,
    wrap_deg,
)

QUEUE_DIR = pathlib.Path(__file__).resolve().parent / "bridge-queue"
COMMANDS = QUEUE_DIR / "commands"
RESPONSES = QUEUE_DIR / "responses"

# ---------------------------------------------------------------------------
# Emergency stop (ESC): a background watcher flags ABORT_EVENT when the user
# presses Escape; every gamepad command / closed-loop step checks it, so the
# bot halts within one pulse instead of finishing the whole build.
# ---------------------------------------------------------------------------
ABORT_EVENT = threading.Event()
_ESC_WATCHER_STARTED = False
_ESC_SUPPRESS_UNTIL = 0.0


def suppress_escape_watch(seconds: float = 0.4) -> None:
    """Ignore physical-looking Escape for *seconds* (script's own synthetic nudge)."""
    global _ESC_SUPPRESS_UNTIL
    _ESC_SUPPRESS_UNTIL = max(_ESC_SUPPRESS_UNTIL, time.monotonic() + seconds)


def arm_escape_abort() -> None:
    """Start watching for a physical Escape press; sets ABORT_EVENT when seen.

    Call AFTER the script's own Resume-Game Escape has been sent, so that
    synthetic keypress does not trip the abort.
    """
    global _ESC_WATCHER_STARTED
    if _ESC_WATCHER_STARTED:
        return
    _ESC_WATCHER_STARTED = True

    def _watch() -> None:
        user32 = ctypes.windll.user32
        GetAsyncKeyState = user32.GetAsyncKeyState
        GetAsyncKeyState.restype = ctypes.c_short
        while not ABORT_EVENT.is_set():
            if GetAsyncKeyState(0x1B) & 0x8000:
                if time.monotonic() < _ESC_SUPPRESS_UNTIL:
                    time.sleep(0.05)
                    continue
                ABORT_EVENT.set()
                try:
                    send_gamepad("neutral", {}, timeout=2.0)
                except Exception:
                    pass
                print("\n[ABORT] Escape pressed - stopping all controller actions.", flush=True)
                return
            time.sleep(0.05)

    threading.Thread(target=_watch, name="esc-abort-watcher", daemon=True).start()


def check_abort() -> None:
    """Raise KeyboardInterrupt if the user pressed Escape (emergency stop)."""
    if ABORT_EVENT.is_set():
        raise KeyboardInterrupt("Escape pressed: aborting controller run.")


def switch_to_default_desktop():
    """Ensure current thread is attached to the user's interactive desktop."""
    try:
        user32 = ctypes.windll.user32
        DESKTOP_ALL = 0x1FF
        hdesk = user32.OpenDesktopW("default", 0, False, DESKTOP_ALL)
        if hdesk:
            user32.SetThreadDesktop(hdesk)
    except Exception as e:
        print(f"Warning: could not switch to default desktop: {e}", file=sys.stderr)


def get_minecraft_window():
    """Find Minecraft window handle and rect."""
    user32 = ctypes.windll.user32
    found_hwnd = []

    def enum_windows_proc(hwnd, lParam):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            buff = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buff, length + 1)
            title = buff.value
            if title == "Minecraft":
                found_hwnd.append((hwnd, title))
        return True

    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows(EnumWindowsProc(enum_windows_proc), 0)

    if not found_hwnd:
        return None, None

    hwnd, title = found_hwnd[0]
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return hwnd, (rect.left, rect.top, rect.right, rect.bottom)


def _bring_to_foreground(user32, hwnd: int) -> None:
    """Restore (only if minimized) and focus the target window."""
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    else:
        user32.ShowWindow(hwnd, 5)  # SW_SHOW (preserves maximized state)
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)


def focus_minecraft():
    """Bring Minecraft to foreground."""
    switch_to_default_desktop()
    user32 = ctypes.windll.user32
    hwnd, _ = get_minecraft_window()
    if hwnd:
        _bring_to_foreground(user32, hwnd)
        time.sleep(0.1)
        return True
    return False


def focus_and_resume_minecraft(
    wait_seconds: float = 10.0,
    resume_wait: float = 1.0,
    press_resume: bool = True,
    launch_if_missing: bool = True,
) -> tuple[bool, str]:
    """Open or focus the Minecraft window, wait ``resume_wait`` seconds, and press Resume Game.

    Parameters
    ----------
    wait_seconds:
        Max seconds to wait for the Minecraft window if newly launched.
    resume_wait:
        Seconds to wait after focusing the window before pressing Escape (default 1.0 s).
    press_resume:
        When True, sends a single Escape keypress to dismiss the Pause Menu (Resume Game).
    launch_if_missing:
        When True, opens ``minecraft://`` if the Minecraft window is not found.
    """
    switch_to_default_desktop()
    user32 = ctypes.windll.user32

    hwnd, _ = get_minecraft_window()
    already_open = bool(hwnd)

    if not hwnd:
        if not launch_if_missing:
            return False, "Minecraft window not found."
        print("Launching Minecraft…")
        subprocess.Popen(
            ["cmd", "/c", "start", "", "minecraft://"],
            shell=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            hwnd, _ = get_minecraft_window()
            if hwnd:
                break
            time.sleep(0.5)

    if not hwnd:
        return False, f"Minecraft window did not appear within {wait_seconds:.0f}s. Launch it manually."

    prefix = "Minecraft window focused" if already_open else f"Minecraft launched (hwnd={hwnd})"
    _bring_to_foreground(user32, hwnd)

    if resume_wait > 0:
        print(f"{prefix}. Waiting {resume_wait:.1f}s before pressing Resume Game…")
        time.sleep(resume_wait)

    if press_resume:
        # Press Escape ONCE to dismiss the Pause Menu ("Resume Game").
        # (A second Escape would re-open the pause menu.)
        _send_key(user32, 0x1B)  # VK_ESCAPE
        time.sleep(0.25)
        return True, f"{prefix}, waited {resume_wait:.1f}s, pressed Escape (Resume Game)."

    return True, f"{prefix}."


def launch_minecraft(wait_seconds: float = 10.0, resume_wait: float = 1.0) -> str:
    """Launch/focus Minecraft Bedrock, wait, and press Resume Game (Escape)."""
    _, msg = focus_and_resume_minecraft(
        wait_seconds=wait_seconds,
        resume_wait=resume_wait,
        press_resume=True,
        launch_if_missing=True,
    )
    return msg


def _send_key(user32, vk_code: int) -> None:
    """Send a key press + release to the foreground window via SendInput."""
    INPUT_KEYBOARD = 1
    KEYEVENTF_KEYUP = 0x0002

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", ctypes.c_ushort),
            ("wScan", ctypes.c_ushort),
            ("dwFlags", ctypes.c_ulong),
            ("time", ctypes.c_ulong),
            ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
        ]

    class INPUT(ctypes.Structure):
        class _INPUT(ctypes.Union):
            _fields_ = [("ki", KEYBDINPUT)]
        _anonymous_ = ("_input",)
        _fields_ = [("type", ctypes.c_ulong), ("_input", _INPUT)]

    extra = ctypes.c_ulong(0)
    # Key down
    inp_down = INPUT(type=INPUT_KEYBOARD)
    inp_down.ki = KEYBDINPUT(wVk=vk_code, wScan=0, dwFlags=0, time=0,
                             dwExtraInfo=ctypes.pointer(extra))
    # Key up
    inp_up = INPUT(type=INPUT_KEYBOARD)
    inp_up.ki = KEYBDINPUT(wVk=vk_code, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0,
                           dwExtraInfo=ctypes.pointer(extra))

    ctypes.windll.user32.SendInput(1, ctypes.byref(inp_down), ctypes.sizeof(INPUT))
    time.sleep(0.05)
    ctypes.windll.user32.SendInput(1, ctypes.byref(inp_up), ctypes.sizeof(INPUT))


def closed_loop_look_to(
    target_yaw: float,
    target_pitch: float = 0.0,
    tol_deg: float = 1.5,
    max_iters: int = 10,
    sensitivity: float | None = None,
    rates: dict[str, float] | None = None,
    sample=None,
    stop_when=None,
    out: dict | None = None,
) -> tuple[bool, str]:
    """Turn camera using live Behavior Pack telemetry until within ``tol_deg``.

    Bedrock's stick response curve is non-linear: a half-deflection pulse does
    NOT turn at half the full-stick rate.  We therefore keep two measured rates
    (full / half deflection) in ``rates`` (deg per ms per unit deflection) and
    update them online from every pulse's observed rotation, so the loop
    converges instead of oscillating around the target.

    Returns ``(reached, summary_message)``.
    """
    sens = sensitivity or float(os.environ.get("MC_SENSITIVITY", "0.15"))
    if rates is None:
        rates = {}
    rate_full = float(rates.get("full") or sens)
    rate_half = float(rates.get("half") or sens)
    target_yaw = wrap_deg(target_yaw)
    target_pitch = max(-89.5, min(89.5, target_pitch))

    if sample is None:  # caller may pass a sample taken after its last pulse
        sample = poll_telemetry(settle_s=0.0, max_age_s=2.5)
    if sample is None:
        return False, "No live telemetry found; cannot run closed-loop look_to."

    for step in range(max_iters):
        check_abort()
        if out is not None:
            out["sample"] = sample
        if stop_when is not None and stop_when(sample):
            return True, f"Crosshair already on target after {step} steps"
        yaw_err = wrap_deg(target_yaw - sample.yaw)
        pitch_err = target_pitch - sample.pitch
        max_err = max(abs(yaw_err), abs(pitch_err))
        if max_err <= tol_deg:
            rates["full"], rates["half"] = rate_full, rate_half
            return True, (
                f"Reached yaw={sample.yaw:.2f}° pitch={sample.pitch:.2f}° "
                f"(target {target_yaw:.1f}°/{target_pitch:.1f}°, err={max_err:.2f}° in {step} steps)"
            )

        # Large error: full stick (fast). Small error: half stick (fine),
        # each with its own measured rate so pulse length stays proportional.
        defl = 1.0 if max_err > 10.0 else 0.5
        rate = max(0.02, rate_full if defl == 1.0 else rate_half)

        # rate is per unit deflection, so a half-stick pulse must be 2x longer
        yaw_ms = abs(yaw_err) / (rate * defl) if abs(yaw_err) > tol_deg * 0.5 else 0.0
        pitch_ms = abs(pitch_err) / (rate * defl) if abs(pitch_err) > tol_deg * 0.5 else 0.0
        total_ms = max(yaw_ms, pitch_ms)
        if total_ms < 1.0:
            break

        pulse_ms = int(max(30, min(1500, round(total_ms))))
        scale = total_ms / pulse_ms if total_ms < pulse_ms else 1.0
        sx = (yaw_ms / total_ms) * scale * defl * (1.0 if yaw_err >= 0 else -1.0)
        # Bedrock pitch: +90 is down, -90 is up; stick y=-1 looks down, y=+1 looks up
        sy = (pitch_ms / total_ms) * scale * defl * (-1.0 if pitch_err >= 0 else 1.0)

        send_gamepad("look", {"x": round(sx, 3), "y": round(sy, 3), "duration_ms": pulse_ms})
        after = poll_telemetry(settle_s=0.16, max_age_s=2.5)
        if after is None:
            return False, "Lost live telemetry during look_to."
        if pulse_ms >= 80 and after.yaw == sample.yaw and after.pitch == sample.pitch:
            return False, "Telemetry did not update after look pulse (ContentLog buffered); stopping look_to."

        # Online rate adaptation from the rotation this pulse actually produced.
        if abs(sx) > 0.05:
            obs = abs(wrap_deg(after.yaw - sample.yaw)) / (pulse_ms * abs(sx))
            if 0.02 < obs < 1.0:
                if defl == 1.0:
                    rate_full = 0.4 * rate_full + 0.6 * obs
                else:
                    rate_half = 0.4 * rate_half + 0.6 * obs
        if abs(sy) > 0.05:
            obs = abs(after.pitch - sample.pitch) / (pulse_ms * abs(sy))
            if 0.02 < obs < 1.0:
                if defl == 1.0:
                    rate_full = 0.4 * rate_full + 0.6 * obs
                else:
                    rate_half = 0.4 * rate_half + 0.6 * obs
        sample = after
        if out is not None:
            out["sample"] = sample

    rates["full"], rates["half"] = rate_full, rate_half
    yaw_err = wrap_deg(target_yaw - sample.yaw)
    pitch_err = target_pitch - sample.pitch
    max_err = max(abs(yaw_err), abs(pitch_err))
    return max_err <= tol_deg * 1.5, (
        f"After {max_iters} steps: yaw={sample.yaw:.2f}° pitch={sample.pitch:.2f}° "
        f"(err yaw={yaw_err:+.2f}°, pitch={pitch_err:+.2f}°)"
    )


def capture_screen(save_path: str, crop_minecraft: bool = False) -> str:
    """Capture screen and save to save_path."""
    switch_to_default_desktop()
    
    bbox = None
    if crop_minecraft:
        hwnd, rect = get_minecraft_window()
        if rect and rect[2] > rect[0] and rect[3] > rect[1]:
            bbox = rect

    img = ImageGrab.grab(bbox=bbox)
    pathlib.Path(save_path).parent.mkdir(parents=True, exist_ok=True)
    img.save(save_path)
    return f"Screenshot saved ({img.size[0]}x{img.size[1]}) to {save_path}"


def send_gamepad(name: str, args: dict | None = None, timeout: float = 15.0) -> dict:
    """Send command to gamepad bridge queue and return response."""
    if name != "neutral":
        check_abort()
    COMMANDS.mkdir(parents=True, exist_ok=True)
    RESPONSES.mkdir(parents=True, exist_ok=True)

    if args and "duration_ms" in args:
        timeout = max(timeout, float(args["duration_ms"]) / 1000.0 + 5.0)

    request_id = uuid.uuid4().hex
    command_path = COMMANDS / f"{request_id}.json"
    response_path = RESPONSES / f"{request_id}.json"
    temp_path = COMMANDS / f"{request_id}.tmp"

    payload = json.dumps(
        {"id": request_id, "name": name, "arguments": args or {}},
        separators=(",", ":"),
    )
    temp_path.write_text(payload, encoding="utf-8")
    temp_path.replace(command_path)

    deadline = time.monotonic() + timeout
    raw: str | None = None
    while time.monotonic() < deadline:
        if response_path.exists():
            try:
                raw = response_path.read_text(encoding="utf-8")
                response_path.unlink(missing_ok=True)
                break
            except PermissionError:
                # Bridge / AV on Windows may briefly lock the newly renamed file; retry.
                time.sleep(0.015)
                continue
            except FileNotFoundError:
                time.sleep(0.015)
                continue
        time.sleep(0.015)

    if raw is None:
        raise RuntimeError("Gamepad bridge timed out. Is gamepad_bridge.py running?")

    try:
        response = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Corrupt bridge response: {exc}") from exc

    if not response.get("ok"):
        raise RuntimeError(response.get("error", "The gamepad bridge failed"))

    return response


# ---------------------------------------------------------------------------
# Robust telemetry readiness (fixes false "NOT LIVE / BUFFERED" at startup)
# ---------------------------------------------------------------------------

def _mc_tel_snapshot() -> tuple | None:
    """Return (log_path, size, mc_tel_line_count) for the newest ContentLog, or None.

    ContentLog is written with buffering, so file mtime can lag the game by
    seconds and the last line may be truncated mid-JSON.  Liveness is therefore
    measured by whether new MC_TEL records keep APPEARING, not by timestamps.
    """
    logs = find_content_logs()
    if not logs:
        return None
    path = logs[0]
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            read_len = min(size, 65536)
            fh.seek(size - read_len)
            chunk = fh.read().decode("utf-8", errors="ignore")
    except OSError:
        return None
    return path, size, chunk.count("MC_TEL")


def wait_telemetry_after_pulse(
    timeout_s: float = 2.5,
    poll_s: float = 0.1,
) -> tuple:
    """Wait until a NEW MC_TEL record appears in the ContentLog.

    ContentLog flushes in delayed batches, so file mtime can lag the running
    game by several seconds — timestamp-based freshness checks misfire mid-run
    and falsely report "lost telemetry" while the world is actually ticking.
    The Behavior Pack writes at least one record every 0.5s while ticking, so
    growth of the MC_TEL record count is the only reliable liveness signal.

    Returns ``(newest_sample_or_None, game_alive)``.  ``game_alive`` is False
    when the log stayed frozen for the whole window (world paused / not running).
    """
    snap0 = _mc_tel_snapshot()
    n0 = snap0[2] if snap0 else -1
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        time.sleep(poll_s)
        snap = _mc_tel_snapshot()
        if snap and snap[2] > n0:
            sample = read_telemetry(max_age_s=1e12)
            if sample is not None:
                return sample, True
    return read_telemetry(max_age_s=1e12), False


def ensure_live_telemetry(
    timeout: float = 25.0,
    poll_s: float = 0.5,
    esc_after_s: float = 8.0,
    max_esc: int = 2,
    allow_esc: bool = True,
    focus: bool = True,
) -> tuple:
    """Focus Minecraft and wait until Behavior Pack telemetry is genuinely live.

    Why the old probe always failed
    -------------------------------
    * The old flow pressed Escape on focus.  Modern Bedrock (1.21.70+) already
      auto-resumes when the window regains focus, so that keypress OPENS the
      pause menu instead -> the world stops ticking -> nothing arrives.
    * It then waited only 4 x 0.4s = 1.6s, shorter than the "Resuming…"
      transition and chunk load time, and it also mis-handled the ContentLog's
      write buffering (mtime can lag several seconds, last line can be partial).

    New strategy: focus WITHOUT pressing Escape, then wait until new MC_TEL
    records actually appear in the log (the BP writes a 0.5s heartbeat whenever
    the game ticks, so any growth proves the world is running).  Escape is only
    nudged if the log stays frozen well past normal load time, up to
    ``max_esc`` times.

    Returns ``(sample_or_None, message)``.
    """
    snap = _mc_tel_snapshot()
    if snap is None:
        return None, (
            "No Minecraft ContentLog file found. Enable it once with:\n"
            "  python agent_tools.py install-bp --attach --enable-log\n"
            "then FULLY restart Minecraft (content_log_file only applies after a restart)."
        )

    user32 = ctypes.windll.user32
    if focus:
        ok, msg = focus_and_resume_minecraft(
            wait_seconds=10.0,
            resume_wait=0.3,
            press_resume=False,      # <-- do NOT press Escape first
            launch_if_missing=True,
        )
        if not ok:
            return None, f"{msg}  Open your world and retry."

    start = time.monotonic()
    deadline = start + timeout
    baseline = _mc_tel_snapshot()
    baseline_count = baseline[2] if baseline else 0
    esc_presses = 0
    next_esc_at = start + esc_after_s

    while time.monotonic() < deadline:
        sample = read_telemetry(max_age_s=1.0)
        if sample is None:
            sample = read_telemetry(max_age_s=1e12)
            had_fresh = False
        else:
            had_fresh = True

        now = _mc_tel_snapshot()
        grew = bool(now) and now[2] > baseline_count
        if now and (had_fresh or grew) and sample is not None:
            waited = time.monotonic() - start
            via = "log heartbeat" if grew else "fresh log"
            return sample, (
                f"telemetry live after {waited:.1f}s via {via} "
                f"({now[2] - baseline_count} new MC_TEL records, "
                f"pos=({sample.x:.2f},{sample.y:.2f},{sample.z:.2f}) "
                f"yaw={sample.yaw:.1f} pitch={sample.pitch:.1f})"
            )

        time.sleep(poll_s)
        if allow_esc and esc_presses < max_esc and time.monotonic() >= next_esc_at:
            # No new records well past normal load time -> likely stuck on the
            # pause menu. Nudge Escape once, then keep waiting.
            esc_presses += 1
            focus_minecraft()
            time.sleep(0.15)
            suppress_escape_watch(0.4)
            _send_key(user32, 0x1B)  # VK_ESCAPE = Resume Game
            baseline = _mc_tel_snapshot()
            baseline_count = baseline[2] if baseline else 0
            next_esc_at = time.monotonic() + esc_after_s
            print(
                f"  [telemetry] no new MC_TEL records for {esc_after_s:.0f}s — "
                f"pressed Escape to resume (attempt {esc_presses}/{max_esc}), still waiting…"
            )

    return None, (
        f"Telemetry still not live after {timeout:.0f}s (no new MC_TEL records appeared; "
        f"Escape nudged {esc_presses}x). The world is almost certainly not running.\n"
        + telemetry_diagnose()
    )


def telemetry_diagnose() -> str:
    """Explain WHY telemetry is not live, with a concrete fix per case."""
    logs = find_content_logs()
    if not logs:
        return (
            "  [diag] ContentLog file not found.\n"
            "         -> content_log_file:1 not enabled, or Minecraft not fully\n"
            "            restarted after enabling it.\n"
            "         Fix: python agent_tools.py install-bp --attach --enable-log"
            "   (then restart Minecraft)"
        )
    log = logs[0]
    try:
        age = time.time() - log.stat().st_mtime
    except OSError:
        age = -1.0
    sample = read_telemetry(max_age_s=1e12)
    if sample is None:
        return (
            f"  [diag] ContentLog found ({log}) but has NO MC_TEL lines.\n"
            "         -> mc_telemetry_bp is not attached to THIS world, or its script\n"
            "            failed to load.\n"
            "         Fix: python agent_tools.py install-bp --attach, re-enter the world,\n"
            "              and check world settings -> Behaviour Packs -> MC Telemetry Bridge."
        )
    lines = [
        f"  [diag] MC_TEL lines exist (log last written {age:.1f}s ago, "
        f"last pos=({sample.x:.2f},{sample.y:.2f},{sample.z:.2f}))."
    ]
    if read_telemetry(max_age_s=1.0) is None:
        lines.append(
            "  [diag] Log is NOT updating right now -> the game is paused\n"
            "         (pause menu open / world still loading / not focused).\n"
            "         The builder now waits for the game to tick before starting;\n"
            "         if you see this repeatedly, enter the world and close the pause menu first."
        )
    else:
        lines.append("  [diag] Telemetry IS live right now.")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="Minecraft Controller & Vision CLI")
    subparsers = parser.add_subparsers(dest="cmd", required=True)

    # screen
    p_screen = subparsers.add_parser("screen")
    p_screen.add_argument("--out", default="screen.png")
    p_screen.add_argument("--crop", action="store_true", help="Crop to Minecraft window")

    # focus
    p_focus = subparsers.add_parser("focus", help="Focus Minecraft window")
    p_focus.add_argument("--resume", action="store_true",
                         help="Wait 1s and press Resume Game (Escape) after focusing")
    p_focus.add_argument("--wait", type=float, default=1.0,
                         help="Seconds to wait before pressing Resume Game (default 1.0)")

    # resume
    p_resume = subparsers.add_parser("resume", help="Focus Minecraft, wait, and press Resume Game")
    p_resume.add_argument("--wait", type=float, default=1.0,
                          help="Seconds to wait after focusing before pressing Escape (default 1.0)")

    # launch
    p_launch = subparsers.add_parser("launch", help="Open Minecraft and press Resume Game")
    p_launch.add_argument("--wait", type=float, default=10.0,
                          help="Seconds to wait for Minecraft window (default 10)")
    p_launch.add_argument("--resume-wait", type=float, default=1.0,
                          help="Extra seconds after window appears before pressing Escape (default 1.0)")

    # gamepad
    p_pad = subparsers.add_parser("pad")
    p_pad.add_argument("name", help="Command name (move, look, look_degrees, button, trigger, neutral, combo)")
    p_pad.add_argument("args_json", nargs="?", default="{}", help="Arguments as JSON string")

    # move helper
    p_move = subparsers.add_parser("move")
    p_move.add_argument("x", type=float)
    p_move.add_argument("y", type=float)
    p_move.add_argument("--duration", type=float, default=0.5, help="Seconds to move before neutral")

    # look helper
    p_look = subparsers.add_parser("look")
    p_look.add_argument("yaw", type=float, help="Degrees left/right (+ right, - left)")
    p_look.add_argument("pitch", type=float, default=0.0, help="Degrees up/down (+ up, - down)")

    # button helper
    p_btn = subparsers.add_parser("button")
    p_btn.add_argument("button", help="a, b, x, y, lb, rb, ls, rs, start, back, dpadup, etc.")
    p_btn.add_argument("--action", default="tap", choices=["tap", "press", "release"])
    p_btn.add_argument("--ms", type=int, default=80)

    # trigger helper
    p_trig = subparsers.add_parser("trigger")
    p_trig.add_argument("--left", type=float, default=0.0)
    p_trig.add_argument("--right", type=float, default=0.0)
    p_trig.add_argument("--hold", type=float, default=0.2, help="Seconds to hold trigger")

    # level helper
    subparsers.add_parser("level")

    # pillar helper
    p_pillar = subparsers.add_parser("pillar")
    p_pillar.add_argument("count", type=int, default=1, nargs="?")

    # sneak helper
    p_sneak = subparsers.add_parser("sneak")
    p_sneak.add_argument("--action", default="tap", choices=["tap", "press", "release"])

    # aimcheck helper
    p_aim = subparsers.add_parser("aimcheck")
    p_aim.add_argument("--img", default="screen.png")

    # telemetry helper
    subparsers.add_parser("telemetry", help="Read live player coords, yaw/pitch, and aimed block from Behavior Pack log")

    # lookto helper (closed-loop)
    p_lookto = subparsers.add_parser("lookto", help="Closed-loop camera turn to target yaw/pitch using telemetry")
    p_lookto.add_argument("yaw", type=float, help="Target Bedrock yaw (-180..180: 0=S, 90=W, 180=N, -90=E)")
    p_lookto.add_argument("pitch", type=float, nargs="?", default=0.0, help="Target pitch (-90=up, 0=level, 90=down)")
    p_lookto.add_argument("--tol", type=float, default=1.5, help="Angle tolerance in degrees (default 1.5)")

    # install-bp helper
    p_bp = subparsers.add_parser("install-bp", help="Install mc_telemetry_bp Behavior Pack")
    p_bp.add_argument("--attach", action="store_true", help="Attach BP to the most recently modified world")
    p_bp.add_argument("--enable-log", action="store_true", help="Set content_log_file:1 in Minecraft options.txt")

    # waittel helper — block until telemetry is truly live (standalone readiness gate)
    p_wait = subparsers.add_parser(
        "waittel",
        help="Focus Minecraft and block until Behavior Pack telemetry is genuinely live",
    )
    p_wait.add_argument("--timeout", type=float, default=18.0, help="Max seconds to wait (default 18)")
    p_wait.add_argument("--no-esc", action="store_true", help="Never press Escape, only wait")

    # diag helper — explain why telemetry is not working
    subparsers.add_parser("diag", help="Diagnose why Behavior Pack telemetry is not live")

    args = parser.parse_args()

    if args.cmd == "screen":
        msg = capture_screen(args.out, crop_minecraft=args.crop)
        print(msg)

    elif args.cmd == "focus":
        if args.resume:
            _, msg = focus_and_resume_minecraft(
                resume_wait=args.wait,
                press_resume=True,
                launch_if_missing=False,
            )
            print(msg)
        else:
            ok = focus_minecraft()
            print("Focused Minecraft" if ok else "Minecraft window not found")

    elif args.cmd == "resume":
        _, msg = focus_and_resume_minecraft(
            resume_wait=args.wait,
            press_resume=True,
            launch_if_missing=True,
        )
        print(msg)

    elif args.cmd == "launch":
        msg = launch_minecraft(wait_seconds=args.wait, resume_wait=args.resume_wait)
        print(msg)

    elif args.cmd == "pad":
        parsed_args = json.loads(args.args_json)
        resp = send_gamepad(args.name, parsed_args)
        print("OK:", resp.get("message"))

    elif args.cmd == "move":
        # Start movement
        send_gamepad("move", {"x": args.x, "y": args.y})
        if args.duration > 0:
            time.sleep(args.duration)
            send_gamepad("neutral", {})
        print(f"Moved x={args.x} y={args.y} for {args.duration}s")

    elif args.cmd == "look":
        resp = send_gamepad("look_degrees", {"yaw": args.yaw, "pitch": args.pitch})
        print("OK:", resp.get("message"))

    elif args.cmd == "button":
        resp = send_gamepad("button", {"button": args.button, "action": args.action, "tap_ms": args.ms})
        print("OK:", resp.get("message"))

    elif args.cmd == "trigger":
        send_gamepad("trigger", {"left": args.left, "right": args.right})
        if args.hold > 0:
            time.sleep(args.hold)
            send_gamepad("neutral", {})
        print(f"Trigger L={args.left} R={args.right} for {args.hold}s")

    elif args.cmd == "level":
        resp = send_gamepad("level_camera", {})
        print("OK:", resp.get("message"))

    elif args.cmd == "pillar":
        resp = send_gamepad("pillar_up", {"count": args.count})
        print("OK:", resp.get("message"))

    elif args.cmd == "sneak":
        resp = send_gamepad("button", {"button": "rs", "action": args.action, "tap_ms": 100})
        print("OK: sneak/crouch", resp.get("message"))

    elif args.cmd == "aimcheck":
        from PIL import Image
        img_path = pathlib.Path(args.img)
        if not img_path.exists():
            print(f"File not found: {args.img}")
            return
        im = Image.open(img_path).convert("RGB")
        w, h = im.size
        cx, cy = w // 2, h // 2
        dark_pixels = 0
        samples = 0
        for dy in range(-45, 46, 2):
            for dx in range(-45, 46, 2):
                if abs(dx) < 6 and abs(dy) < 6:
                    continue  # center crosshair itself
                r, g, b = im.getpixel((cx + dx, cy + dy))
                samples += 1
                if r < 35 and g < 35 and b < 35:
                    dark_pixels += 1
        has_outline = dark_pixels >= 4
        print(f"Aimcheck: target_detected={has_outline} (outline_pixels={dark_pixels}/{samples}, center=({cx},{cy}))")

    elif args.cmd == "telemetry":
        sample = read_telemetry(max_age_s=2.5)
        if sample is None:
            print("No live MC_TEL telemetry found. Make sure mc_telemetry_bp is active in your world and Content Log File is enabled.")
        else:
            print(
                f"pos=({sample.x}, {sample.y}, {sample.z}) "
                f"head=({sample.hx}, {sample.hy}, {sample.hz}) "
                f"yaw={sample.yaw}° pitch={sample.pitch}° "
                f"hit={sample.hit} age={sample.age_s}s\nlog={sample.source_file}"
            )

    elif args.cmd == "lookto":
        ok, msg = closed_loop_look_to(args.yaw, args.pitch, tol_deg=args.tol)
        print(("OK: " if ok else "WARN: ") + msg)

    elif args.cmd == "install-bp":
        for line in install_behavior_pack(
            attach_latest_world=args.attach,
            enable_content_log=args.enable_log,
        ):
            print(line)

    elif args.cmd == "waittel":
        sample, msg = ensure_live_telemetry(
            timeout=args.timeout, allow_esc=not args.no_esc
        )
        print(msg)
        sys.exit(0 if sample is not None else 1)

    elif args.cmd == "diag":
        print(telemetry_diagnose())


if __name__ == "__main__":
    main()