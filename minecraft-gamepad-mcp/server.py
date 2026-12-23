"""Stdio MCP server that drives a virtual Xbox 360 controller for Minecraft.

Improvements over the Codex original
-------------------------------------
- Robust JSON-RPC parsing (handles extra whitespace and BOM)
- Look command uses timed pulse instead of a single set-and-forget:
  the camera turns for ``duration_ms`` then auto-centres, giving
  predictable, repeatable camera rotation.
- ``look_degrees`` helper: converts an intuitive degree value to the
  right stick pulse so the AI doesn't need to guess stick values.
- Server-side input validation with clear error messages.
- Graceful shutdown on Ctrl-C (sends a final neutral to the bridge).
- ``combo`` tool for multi-step macros (jump-attack, sprint-jump, etc.)
"""

from __future__ import annotations

import contextlib
import json
import pathlib
import sys
import time
import uuid
from typing import Any

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def reply(request_id: Any, result: Any = None, error: Any = None) -> None:
    """Send a JSON-RPC 2.0 response to stdout."""
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
    if error is not None:
        message["error"] = error
    else:
        message["result"] = result
    sys.stdout.write(json.dumps(message, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _queue_root() -> pathlib.Path:
    """Return the bridge-queue directory next to this script."""
    return pathlib.Path(__file__).resolve().parent / "bridge-queue"


def call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Write a command to the bridge queue and wait for a response."""
    root = _queue_root()
    commands = root / "commands"
    responses = root / "responses"
    commands.mkdir(parents=True, exist_ok=True)
    responses.mkdir(parents=True, exist_ok=True)

    request_id = uuid.uuid4().hex
    command_path = commands / f"{request_id}.json"
    response_path = responses / f"{request_id}.json"
    # Write to a temp file and atomically rename to avoid partial reads.
    temporary_path = commands / f"{request_id}.tmp"
    payload = json.dumps(
        {"id": request_id, "name": name, "arguments": args},
        separators=(",", ":"),
    )
    temporary_path.write_text(payload, encoding="utf-8")
    temporary_path.replace(command_path)

    timeout = 15.0
    if "duration_ms" in args:
        timeout = max(timeout, float(args["duration_ms"]) / 1000.0 + 5.0)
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
        time.sleep(0.015)                    # 15 ms poll (was 20 ms)
    if raw is None:
        raise RuntimeError(
            "Gamepad bridge not running.  "
            "Double-click start-gamepad-bridge.cmd first, then retry."
        )

    try:
        response = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Corrupt bridge response: {exc}") from exc

    if not response.get("ok"):
        raise RuntimeError(response.get("error", "The gamepad bridge failed"))
    return {"content": [{"type": "text", "text": response["message"]}]}


# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------

TOOLS = [
    {
        "name": "move",
        "description": (
            "Set the left stick for Minecraft movement.  "
            "x and y are floats from -1 (left/back) to 1 (right/forward).  "
            "If duration_ms is provided, holds for that duration then auto-centres; "
            "otherwise call neutral() when done."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "number", "minimum": -1, "maximum": 1},
                "y": {"type": "number", "minimum": -1, "maximum": 1},
                "duration_ms": {"type": "integer", "minimum": 20, "maximum": 10000},
            },
        },
    },
    {
        "name": "look",
        "description": (
            "Turn the camera by pulsing the right stick.  "
            "x (horizontal, positive = right) and y (vertical, positive = up) "
            "are floats from -1 to 1.  duration_ms (default 200) controls how "
            "long the stick is held before auto-centring.  Longer duration = "
            "larger turn.  For small adjustments use ~0.3 and 100 ms; for a "
            "90° turn try 1.0 and 450 ms."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "x": {"type": "number", "minimum": -1, "maximum": 1},
                "y": {"type": "number", "minimum": -1, "maximum": 1},
                "duration_ms": {
                    "type": "integer",
                    "minimum": 50,
                    "maximum": 2000,
                    "default": 200,
                },
            },
        },
    },
    {
        "name": "look_degrees",
        "description": (
            "Turn the camera by approximately the given number of degrees.  "
            "yaw is horizontal (positive = right), pitch is vertical "
            "(positive = up).  The bridge converts this to a timed stick "
            "pulse internally.  Accuracy depends on in-game sensitivity "
            "settings; calibrate with small values first."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "yaw": {"type": "number"},
                "pitch": {"type": "number"},
            },
        },
    },
    {
        "name": "trigger",
        "description": "Set Xbox trigger values; left and right are 0 to 1.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "left": {"type": "number", "minimum": 0, "maximum": 1},
                "right": {"type": "number", "minimum": 0, "maximum": 1},
            },
        },
    },
    {
        "name": "button",
        "description": (
            "Press or release a button.  Supported buttons: "
            "A, B, X, Y, LB, RB, Back, Start, DPadUp, DPadDown, "
            "DPadLeft, DPadRight, LS (left stick click), RS (right stick "
            "click).  action is 'press', 'release', or 'tap' (press then "
            "release after tap_ms, default 80).  'tap' is recommended for "
            "single actions like jumping."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["button"],
            "properties": {
                "button": {"type": "string"},
                "action": {
                    "type": "string",
                    "enum": ["press", "release", "tap"],
                    "default": "tap",
                },
                "tap_ms": {
                    "type": "integer",
                    "minimum": 30,
                    "maximum": 1000,
                    "default": 80,
                },
            },
        },
    },
    {
        "name": "combo",
        "description": (
            "Execute a sequence of gamepad actions with timing.  Each step "
            "is an object with 'tool' (name of another tool), 'args' (its "
            "arguments), and optional 'delay_ms' (pause after the step, "
            "default 0).  Example: sprint-jump = "
            '[{"tool":"button","args":{"button":"LS","action":"tap"},'
            '"delay_ms":50},{"tool":"move","args":{"y":1},"delay_ms":200},'
            '{"tool":"button","args":{"button":"A","action":"tap"},'
            '"delay_ms":300},{"tool":"neutral","args":{}}]'
        ),
        "inputSchema": {
            "type": "object",
            "required": ["steps"],
            "properties": {
                "steps": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["tool", "args"],
                        "properties": {
                            "tool": {"type": "string"},
                            "args": {"type": "object"},
                            "delay_ms": {
                                "type": "integer",
                                "minimum": 0,
                                "default": 0,
                            },
                        },
                    },
                },
            },
        },
    },
    {
        "name": "neutral",
        "description": "Return both sticks and triggers to neutral (centre).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "level_camera",
        "description": (
            "Physically resets camera pitch to 0° (horizontal level). "
            "Eliminates accumulated pitch drift by anchoring to the -90° floor limit first."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "up_ms": {
                    "type": "integer",
                    "minimum": 100,
                    "maximum": 2000,
                    "description": "Optional upward pulse duration in ms (defaults to 90 / MC_SENSITIVITY).",
                },
            },
        },
    },
    {
        "name": "pillar_up",
        "description": (
            "Jump and place blocks underneath feet to build a straight vertical pillar. "
            "count is the number of blocks to stack."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "count": {"type": "integer", "minimum": 1, "maximum": 30, "default": 1},
            },
        },
    },
]


# ---------------------------------------------------------------------------
# Auto-aim / auto-walk tools (closed loop, see smart.py)
# ---------------------------------------------------------------------------

def _xyz(*names: str) -> dict[str, Any]:
    return {
        "type": "object",
        "required": list(names),
        "properties": {n: {"type": "integer"} for n in names},
    }


SMART_TOOLS = {"get_position", "goto", "place_block", "place_blocks"}

TOOLS += [
    {
        "name": "get_position",
        "description": "Current block position, facing, pitch and the block under the crosshair.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "goto",
        "description": (
            "Walk to the center of block column (x, z) in world coordinates, using "
            "live position feedback. Straight line only (hops 1-block steps, no "
            "path finding). Use this instead of move."
        ),
        "inputSchema": _xyz("x", "z"),
    },
    {
        "name": "place_block",
        "description": (
            "Place the held block at world coordinates (x, y, z). Aims automatically "
            "and only pulls the trigger when the crosshair is on a correct face. The "
            "position must be within about 4 blocks and touch an existing block. "
            "Use this instead of look + trigger."
        ),
        "inputSchema": _xyz("x", "y", "z"),
    },
    {
        "name": "place_blocks",
        "description": (
            "Place up to 8 blocks in order from where you stand. Each item is [x, y, z]. "
            "Place far or hidden ones (corners) before the ones that would cover them."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["blocks"],
            "properties": {
                "blocks": {
                    "type": "array",
                    "maxItems": 8,
                    "items": {"type": "array", "items": {"type": "integer"},
                              "minItems": 3, "maxItems": 3},
                },
            },
        },
    },
]


def call_smart(name: str, args: dict[str, Any]) -> dict[str, Any]:
    # stdout carries JSON-RPC, so send all progress prints to stderr
    with contextlib.redirect_stdout(sys.stderr):
        import smart
        text = smart.run(name, args)
    return {"content": [{"type": "text", "text": text}]}


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def _handle_combo(steps: list[dict[str, Any]]) -> dict[str, Any]:
    """Execute a multi-step combo by dispatching each step in order."""
    results: list[str] = []
    for i, step in enumerate(steps):
        tool_name = step.get("tool", "")
        tool_args = step.get("args", {})
        delay_ms = step.get("delay_ms", 0)
        if tool_name == "combo":
            raise RuntimeError("Nested combos are not allowed")
        try:
            r = call_tool(tool_name, tool_args)
            results.append(f"step {i}: {r['content'][0]['text']}")
        except Exception as exc:
            results.append(f"step {i} FAILED: {exc}")
        if delay_ms > 0:
            time.sleep(delay_ms / 1000.0)
    return {"content": [{"type": "text", "text": "; ".join(results)}]}


def main() -> None:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            # Skip malformed lines rather than crashing the server
            continue

        method = request.get("method")
        request_id = request.get("id")

        try:
            if method == "initialize":
                reply(request_id, {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": "mc-gamepad",
                        "version": "0.2.0",
                    },
                })
            elif method in (
                "notifications/initialized",
                "notifications/cancelled",
            ):
                # Notifications have no id; don't reply.
                continue
            elif method == "tools/list":
                reply(request_id, {"tools": TOOLS})
            elif method == "tools/call":
                params = request.get("params", {})
                tool_name = params.get("name", "")
                tool_args = params.get("arguments", {})
                if tool_name == "combo":
                    reply(request_id, _handle_combo(tool_args.get("steps", [])))
                elif tool_name in SMART_TOOLS:
                    reply(request_id, call_smart(tool_name, tool_args))
                else:
                    reply(request_id, call_tool(tool_name, tool_args))
            else:
                reply(
                    request_id,
                    error={
                        "code": -32601,
                        "message": f"Method not found: {method}",
                    },
                )
        except Exception as exc:
            reply(
                request_id,
                error={"code": -32000, "message": str(exc)},
            )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        # Graceful shutdown: send neutral to avoid stuck inputs
        try:
            call_tool("neutral", {})
        except Exception:
            pass
