"""Closed-loop actions for the MCP server (and for the command line).

    python smart.py get_position
    python smart.py goto X Z
    python smart.py place_block X Y Z
"""
from __future__ import annotations

import math
import sys

from agent_tools import focus_minecraft
from house_builder import Builder, Controller, PlayerState, Vec3

_builder: Builder | None = None


def _get_builder() -> Builder:
    global _builder
    if _builder is None:
        _builder = Builder(Controller(verbose=False), PlayerState())
    return _builder


def _where(s) -> str:
    hit = f"({s.hit[0]},{s.hit[1]},{s.hit[2]}) face {s.hit[3]}" if s.hit else "nothing"
    return (f"block=({math.floor(s.x)},{math.floor(s.y)},{math.floor(s.z)}) "
            f"exact=({s.x:.2f},{s.y:.2f},{s.z:.2f}) yaw={s.yaw:.0f} "
            f"pitch={s.pitch:.0f} crosshair={hit}")


def run(name: str, args: dict) -> str:
    focus_minecraft()  # the game pauses while another window has focus
    b = _get_builder()
    b.last_sample = None  # the player may have moved since the last call
    s = b.fresh()
    if s is None:
        return "FAILED: no live telemetry. Is the world running (not paused)?"
    b.ctrl.has_telemetry = True
    b.state.sync(s)

    if name == "get_position":
        return _where(s)

    if name == "goto":
        x, z = int(args["x"]) + 0.5, int(args["z"]) + 0.5
        left = math.hypot(x - s.x, z - s.z)
        while left > 0.25:
            b.goto_point(x, z, tol=0.2)
            s = b.fresh()
            if s is None:
                return "FAILED: telemetry stopped while walking."
            new_left = math.hypot(x - s.x, z - s.z)
            if new_left > left - 0.3:  # no real progress
                left = new_left
                break
            left = new_left
        ok = "OK" if left <= 0.25 else f"STOPPED {left:.1f} blocks short (blocked?)"
        return f"{ok}: {_where(s)}"

    if name == "place_block":
        blocks = [[args["x"], args["y"], args["z"]]]
    elif name == "place_blocks":
        blocks = args["blocks"][:8]
    else:
        return f"FAILED: unknown action {name}"

    lines = []
    for x, y, z in blocks:
        t = Vec3(int(x), int(y), int(z))
        cur = b.last_sample or b.fresh()
        if cur and abs(cur.x - t.x - 0.5) < 0.8 and abs(cur.z - t.z - 0.5) < 0.8 \
                and t.y in (math.floor(cur.y), math.floor(cur.y) + 1):
            lines.append(f"({x},{y},{z}) FAILED: you are standing there, goto elsewhere first")
        elif b.place_checked(t):
            lines.append(f"({x},{y},{z}) OK")
        else:
            lines.append(f"({x},{y},{z}) FAILED: hidden, too far or nothing to attach to; "
                         "goto another spot and retry")
    return "\n".join(lines)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    cmd, nums = sys.argv[1], [int(v) for v in sys.argv[2:]]
    keys = {"goto": ("x", "z"), "place_block": ("x", "y", "z")}.get(cmd, ())
    print(run(cmd, dict(zip(keys, nums))))
