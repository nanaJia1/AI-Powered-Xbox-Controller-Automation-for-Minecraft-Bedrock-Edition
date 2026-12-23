"""region_scan.py — know every block's exact position & name in the current chunk.

Pipeline (same ContentLog trick as mc_telemetry_bp):
  1. python region_scan.py install        -> installs mc_region_scan_bp + attaches
     it to the latest world + enables content_log_file:1
  2. In Minecraft chat type:  #scan       (or #scan full / #scan 2 / #scan y 10 80)
  3. python region_scan.py                -> parses the newest scan from ContentLog,
     prints a summary and writes:
        chunk_blocks.json   [{x,y,z,type}, ...]  (only non-air by default)
        chunk_summary.txt   per-block-type counts + coordinates

This gives 100% exact coordinates (real game data, no controller estimation).
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import sys
import time
from collections import Counter
from typing import Any

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from telemetry import BP_VERSION, _find_com_mojang_dirs, find_content_logs  # noqa: E402

BP_UUID = "c9a6e4b1-8d2f-47a3-b5e8-1f6d9a2c4001"
BP_DIR_NAME = "mc_region_scan_bp"
MARKER = "MC_BLK "
SCRIPT_REV = "r3"          # must match SCRIPT_REV in scripts/main.js
ROOT = pathlib.Path(__file__).resolve().parent


# ---------------------------------------------------------------------------
# Install
# ---------------------------------------------------------------------------

def install(attach: bool = True, enable_log: bool = True) -> list[str]:
    messages: list[str] = []
    src = ROOT / "behavior_pack" / BP_DIR_NAME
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
    messages.append(f"Installed -> {dest}")

    if enable_log and user_dir:
        opts = user_dir / "minecraftpe" / "options.txt"
        if opts.exists():
            text = opts.read_text(encoding="utf-8", errors="ignore")
            import re
            new_text, n = re.subn(r"^content_log_file:\d+", "content_log_file:1",
                                  text, flags=re.MULTILINE)
            if n == 0:
                new_text = text.rstrip("\n") + "\ncontent_log_file:1\n"
            if new_text != text:
                opts.write_text(new_text, encoding="utf-8")
                messages.append("Enabled content_log_file:1 (restart Minecraft if running)")
            else:
                messages.append("content_log_file:1 already enabled")

    if attach and user_dir:
        worlds_dir = user_dir / "minecraftWorlds"
        if worlds_dir.exists():
            worlds = [w for w in worlds_dir.iterdir()
                      if w.is_dir() and (w / "levelname.txt").exists()]
            worlds.sort(key=lambda w: w.stat().st_mtime, reverse=True)
            if worlds:
                latest = worlds[0]
                name = (latest / "levelname.txt").read_text(encoding="utf-8",
                                                             errors="ignore").strip()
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
                    messages.append(f"Attached BP to world '{name}'")
                else:
                    messages.append(f"BP already attached to world '{name}'")
                # Belt & braces: some Bedrock builds do not re-scan
                # development_behavior_packs for packs added while the game
                # was running.  A copy INSIDE the world folder is always
                # loaded with the world.
                wb = latest / "behavior_packs" / BP_DIR_NAME
                wb.parent.mkdir(exist_ok=True)
                if wb.exists():
                    shutil.rmtree(wb)
                shutil.copytree(src, wb)
                messages.append(f"Copied BP into world folder -> {wb}")
    return messages


# ---------------------------------------------------------------------------
# Parse
# ---------------------------------------------------------------------------

def _iter_mc_blk_lines(max_bytes: int = 24 * 1024 * 1024):
    """Yield parsed JSON payloads from the newest ContentLog(s), oldest first."""
    logs = find_content_logs()
    if not logs:
        return
    # Scan up to the 2 newest logs in chronological order
    for log_path in sorted(logs[:2], key=lambda p: p.stat().st_mtime):
        try:
            size = log_path.stat().st_size
            with log_path.open("rb") as fh:
                if size > max_bytes:
                    fh.seek(size - max_bytes)
                    fh.readline()  # drop partial line
                data = fh.read().decode("utf-8", errors="ignore")
        except OSError:
            continue
        for line in data.splitlines():
            idx = line.find(MARKER)
            if idx == -1:
                continue
            try:
                yield json.loads(line[idx + len(MARKER):].strip())
            except json.JSONDecodeError:
                continue


def load_scans() -> dict[str, dict]:
    """Rebuild all scans found in the logs: id -> {meta, columns, done}."""
    scans: dict[str, dict] = {}
    for obj in _iter_mc_blk_lines():
        if obj.get("k") == "B":
            scans[obj["id"]] = {"meta": obj, "columns": {}, "done": False}
        elif obj.get("k") == "E":
            s = scans.get(obj["id"])
            if s:
                s["done"] = True
                s["end"] = obj
        elif "id" in obj and obj.get("k") is None:
            s = scans.get(obj["id"])
            if s:
                s["columns"][(obj["x"], obj["z"])] = obj["c"]
    return scans


def newest_scan(scans: dict[str, dict]) -> tuple[str, dict] | None:
    if not scans:
        return None
    # scan ids embed Date.now() in base36, so lexicographic sort ≈ chronological
    sid = max(scans.keys())
    return sid, scans[sid]


def expand_blocks(scan: dict) -> list[dict]:
    """Turn stored segments back into [{x,y,z,type}, ...]."""
    meta = scan["meta"]
    states_mode = bool(meta.get("states"))
    out: list[dict] = []
    for (x, z), segs in scan["columns"].items():
        for seg in segs:
            if states_mode:
                y, t = seg[0], seg[1]
                rec = {"x": x, "y": y, "z": z, "type": t}
                if len(seg) > 2 and seg[2]:
                    rec["states"] = seg[2]
                out.append(rec)
            else:
                y0, y1, t = seg[0], seg[1], seg[2]
                for y in range(y0, y1):
                    out.append({"x": x, "y": y, "z": z, "type": t})
    return out


# ---------------------------------------------------------------------------
# AI-friendly compact digest (chunk_digest.txt)
# ---------------------------------------------------------------------------

TERRAIN_TYPES = frozenset({
    "minecraft:bedrock",
    "minecraft:dirt",
    "minecraft:grass_block",
    "minecraft:coarse_dirt",
    "minecraft:podzol",
    "minecraft:mycelium",
    "minecraft:mud",
    "minecraft:stone",
    "minecraft:deepslate",
    "minecraft:cobblestone",
    "minecraft:cobbled_deepslate",
    "minecraft:granite",
    "minecraft:diorite",
    "minecraft:andesite",
    "minecraft:tuff",
    "minecraft:calcite",
    "minecraft:sand",
    "minecraft:red_sand",
    "minecraft:sandstone",
    "minecraft:gravel",
    "minecraft:clay",
    "minecraft:terracotta",
    "minecraft:netherrack",
    "minecraft:end_stone",
    "minecraft:basalt",
    "minecraft:blackstone",
    "minecraft:snow_block",
    "minecraft:ice",
    "minecraft:packed_ice",
})

PREFERRED_SYMBOLS = {
    "minecraft:torch": "t",
    "minecraft:soul_torch": "t",
    "minecraft:lantern": "L",
    "minecraft:chest": "C",
    "minecraft:ender_chest": "E",
    "minecraft:barrel": "B",
    "minecraft:crafting_table": "T",
    "minecraft:furnace": "F",
    "minecraft:blast_furnace": "F",
    "minecraft:smoker": "F",
    "minecraft:water": "~",
    "minecraft:flowing_water": "~",
    "minecraft:lava": "!",
    "minecraft:flowing_lava": "!",
}


def _short_name(type_id: str) -> str:
    return type_id.split(":", 1)[1] if ":" in type_id else type_id


def _assign_symbols(types_in_order: list[str]) -> dict[str, str]:
    symbols: dict[str, str] = {}
    used: set[str] = {"."}
    # Most common non-preferred block gets '#' for clear wall silhouettes
    for i, t in enumerate(types_in_order):
        if t in PREFERRED_SYMBOLS and PREFERRED_SYMBOLS[t] not in used:
            ch = PREFERRED_SYMBOLS[t]
        elif i == 0 and "#" not in used:
            ch = "#"
        else:
            short = _short_name(t)
            cands = []
            if "door" in short:
                cands.append("D")
            if "glass" in short:
                cands.append("g")
            if "slab" in short:
                cands.append("_")
            if "stair" in short:
                cands.append("s")
            if "fence" in short:
                cands.append("|")
            if "log" in short:
                cands.append("O")
            if "plank" in short:
                cands.append("#")
            if "bed" in short:
                cands.append("b")
            cands.extend([c.upper() for c in short if c.isalnum()] + [c.lower() for c in short if c.isalnum()])
            cands.extend(list("#@*+=%&?0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"))
            ch = next(c for c in cands if c not in used)
        symbols[t] = ch
        used.add(ch)
    return symbols


def _slice_lines(layer: dict[tuple[int, int], str], x0: int, x1: int, z0: int, z1: int, symbols: dict[str, str]) -> tuple[str, ...]:
    rows = []
    for z in range(z0, z1 + 1):
        rows.append(f"z={z:4d} " + "".join(symbols.get(layer.get((x, z), ""), ".") for x in range(x0, x1 + 1)))
    return tuple(rows)


def build_ai_digest(scan_id: str, scan: dict, blocks: list[dict]) -> str:
    """Build a compact, token-efficient spatial digest for AI consumption.

    Folds dense natural terrain layers, clusters remaining blocks in 3D,
    prints cropped per-Y ASCII slices (deduplicating identical adjacent layers),
    and groups isolated single blocks by (type, y).
    """
    from collections import deque

    meta = scan["meta"]
    cols = max(1, len(scan["columns"]))
    by_y: dict[int, list[dict]] = {}
    for b in blocks:
        by_y.setdefault(b["y"], []).append(b)

    lines = [
        f"# Scan {scan_id}  chunk={meta['chunk']}  radius={meta.get('radius', 0)}  "
        f"y={meta['y0']}..{meta['y1']}  cols={len(scan['columns'])}/{meta['cols']}  "
        f"non_air={len(blocks)}",
    ]

    if not blocks:
        lines.append("(no non-air blocks)")
        return "\n".join(lines) + "\n"

    # 1. Detect dense terrain layers (contiguous from bottom or >=85% terrain-dominated)
    folded_ys: set[int] = set()
    layer_summaries: list[tuple[int, str, Counter]] = []
    for y in sorted(by_y):
        cnt = Counter(b["type"] for b in by_y[y])
        top_t, top_n = cnt.most_common(1)[0]
        terrain_n = sum(n for t, n in cnt.items() if t in TERRAIN_TYPES)
        if terrain_n >= 0.85 * cols and top_t in TERRAIN_TYPES:
            folded_ys.add(y)
            summary = ", ".join(f"{_short_name(t)}:{n}" for t, n in cnt.most_common())
            layer_summaries.append((y, summary, cnt))

    lines.append("")
    lines.append("## Terrain layers (folded)")
    surface_anomalies: list[dict] = []
    if layer_summaries:
        # Collapse consecutive identical folded layers
        i = 0
        while i < len(layer_summaries):
            y_start, sig, _ = layer_summaries[i]
            y_end = y_start
            j = i + 1
            while j < len(layer_summaries) and layer_summaries[j][0] == y_end + 1 and layer_summaries[j][1] == sig:
                y_end = layer_summaries[j][0]
                j += 1
            yr = f"Y={y_start}" if y_start == y_end else f"Y={y_start}..{y_end}"
            lines.append(f"  {yr}: {sig}")
            i = j
        for y in sorted(folded_ys):
            for b in by_y[y]:
                if b["type"] not in TERRAIN_TYPES:
                    surface_anomalies.append(b)
    else:
        lines.append("  (none)")

    if surface_anomalies:
        items = ", ".join(
            f"({b['x']},{b['y']},{b['z']}){_short_name(b['type'])}"
            for b in sorted(surface_anomalies, key=lambda b: (b["y"], b["z"], b["x"]))
        )
        lines.append(f"  embedded non-terrain ({len(surface_anomalies)}): {items}")

    # 2. Gather non-folded (structure / object) blocks
    struct_map: dict[tuple[int, int, int], str] = {
        (b["x"], b["y"], b["z"]): b["type"]
        for b in blocks
        if b["y"] not in folded_ys
    }

    lines.append("")
    if not struct_map:
        lines.append("## Structures (above folded terrain)")
        lines.append("  (none)")
        return "\n".join(lines) + "\n"

    total_counts = Counter(struct_map.values())
    types_ordered = [t for t, _ in total_counts.most_common()]
    symbols = _assign_symbols(types_ordered)
    legend = "  ".join(f"{symbols[t]}={_short_name(t)}({total_counts[t]})" for t in types_ordered)
    lines.append(f"## Structures ({len(struct_map)} blocks)  Legend: {legend}  .=empty")

    # 3D 26-neighbor connected components
    seen: set[tuple[int, int, int]] = set()
    comps: list[list[tuple[int, int, int, str]]] = []
    for pos in struct_map:
        if pos in seen:
            continue
        q = deque([pos])
        seen.add(pos)
        comp: list[tuple[int, int, int, str]] = []
        while q:
            x, y, z = q.popleft()
            comp.append((x, y, z, struct_map[(x, y, z)]))
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for dz in (-1, 0, 1):
                        if dx == 0 and dy == 0 and dz == 0:
                            continue
                        np = (x + dx, y + dy, z + dz)
                        if np in struct_map and np not in seen:
                            seen.add(np)
                            q.append(np)
        comps.append(comp)

    major = [c for c in comps if len(c) >= 4]
    small = [c for c in comps if 2 <= len(c) <= 3]
    singles = [c[0] for c in comps if len(c) == 1]

    major.sort(key=len, reverse=True)
    small.sort(key=lambda c: (-len(c), min(p[1] for p in c), min(p[2] for p in c), min(p[0] for p in c)))

    for idx, comp in enumerate(major, 1):
        xs = [p[0] for p in comp]
        ys = [p[1] for p in comp]
        zs = [p[2] for p in comp]
        x0, x1 = min(xs), max(xs)
        y0, y1 = min(ys), max(ys)
        z0, z1 = min(zs), max(zs)
        w, h, d = x1 - x0 + 1, y1 - y0 + 1, z1 - z0 + 1
        cnt = Counter(p[3] for p in comp)
        cstr = ", ".join(f"{_short_name(t)}:{n}" for t, n in cnt.most_common())
        lines.append("")
        lines.append(
            f"### C{idx} (n={len(comp)}, {w}x{d}x{h}) "
            f"X[{x0}..{x1}] Y[{y0}..{y1}] Z[{z0}..{z1}]  {cstr}"
        )
        # Compact X header (last digit of |x|)
        x_hdr = "       " + "".join(str(abs(x) % 10) for x in range(x0, x1 + 1))
        # Deduplicate consecutive identical Y slices
        slices: list[tuple[int, tuple[str, ...]]] = []
        for y in range(y0, y1 + 1):
            layer = {(x, z): t for x, yy, z, t in comp if yy == y}
            slices.append((y, _slice_lines(layer, x0, x1, z0, z1, symbols)))
        i = 0
        while i < len(slices):
            ys_start, rows = slices[i]
            ys_end = ys_start
            j = i + 1
            while j < len(slices) and slices[j][1] == rows:
                ys_end = slices[j][0]
                j += 1
            ylbl = f"Y={ys_start}" if ys_start == ys_end else f"Y={ys_start}..{ys_end}"
            lines.append(f"  {ylbl}:")
            lines.append(x_hdr)
            lines.extend(rows)
            i = j

    if small:
        lines.append("")
        lines.append(f"### Small clusters (2-3 blocks, count={len(small)})")
        for comp in small:
            pts = sorted((x, y, z, _short_name(t)) for x, y, z, t in comp)
            lines.append("  " + "; ".join(f"({x},{y},{z}){t}" for x, y, z, t in pts))

    if singles:
        lines.append("")
        lines.append(f"### Isolated single blocks (count={len(singles)})")
        grouped: dict[tuple[str, int], list[tuple[int, int]]] = {}
        for x, y, z, t in singles:
            grouped.setdefault((t, y), []).append((x, z))
        for (t, y), coords in sorted(grouped.items(), key=lambda kv: (-len(kv[1]), kv[0][1], kv[0][0])):
            coords.sort(key=lambda p: (p[1], p[0]))
            cstr = " ".join(f"({x},{z})" for x, z in coords)
            lines.append(f"  {_short_name(t)} Y={y} ({len(coords)}): {cstr}")

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_install(args: argparse.Namespace) -> None:
    for line in install(attach=not args.no_attach, enable_log=not args.no_log):
        print(line)
    print("\n进游戏后在世界设置里确认已启用「MC Region Scan Bridge」，"
          "然后在聊天框输入 /scriptevent mc:scan 即可扫描（如开启 Beta APIs 也支持 #scan）。")


def cmd_show(args: argparse.Namespace) -> None:
    scans = load_scans()
    if not scans:
        print("日志里没有找到任何 MC_BLK 扫描数据。\n"
              "请先运行:  python region_scan.py install\n"
              "再进游戏聊天框输入:  #scan")
        return
    for sid, s in sorted(scans.items()):
        m = s["meta"]
        tag = "完成" if s["done"] else "中断/进行中"
        print(f"[{sid}] chunk={m['chunk']} radius={m.get('radius', 0)} "
              f"y={m['y0']}..{m['y1']} 列={m['cols']} 已收集={len(s['columns'])} ({tag})")

    pick = getattr(args, "id", None) or (newest_scan(scans)[0] if scans else None)
    if pick not in scans:
        print(f"\n未找到扫描 {pick}")
        return
    scan = scans[pick]
    blocks = expand_blocks(scan)
    counts = Counter(b["type"] for b in blocks)
    xs = [b["x"] for b in blocks]
    ys = [b["y"] for b in blocks]
    zs = [b["z"] for b in blocks]

    print(f"\n=== 扫描 {pick} ===")
    print(f"方块总数(非空气): {len(blocks)}")
    if xs:
        print(f"范围: X[{min(xs)}..{max(xs)}] Y[{min(ys)}..{max(ys)}] Z[{min(zs)}..{max(zs)}]")
    print("\n按类型统计:")
    for t, n in counts.most_common(40):
        print(f"  {n:7d}  {t}")
    if len(counts) > 40:
        print(f"  …共 {len(counts)} 种方块类型")

    if not getattr(args, "no_save", False):
        out_json = ROOT / "chunk_blocks.json"
        out_json.write_text(json.dumps(
            {"id": pick, "meta": scan["meta"], "count": len(blocks),
             "blocks": blocks},
            separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
        out_txt = ROOT / "chunk_summary.txt"
        lines = [f"scan {pick}  chunk={scan['meta']['chunk']}  y={scan['meta']['y0']}..{scan['meta']['y1']}",
                 f"total non-air blocks: {len(blocks)}", ""]
        for t, n in counts.most_common():
            lines.append(f"{n:8d}  {t}")
        lines.append("")
        lines.append("coordinate list (x y z type):")
        lines += [f"{b['x']} {b['y']} {b['z']} {b['type']}" for b in blocks]
        out_txt.write_text("\n".join(lines), encoding="utf-8")
        out_digest = ROOT / "chunk_digest.txt"
        digest_text = build_ai_digest(pick, scan, blocks)
        out_digest.write_text(digest_text, encoding="utf-8")
        digest_lines = digest_text.count("\n")
        print(f"\n已保存: {out_json}")
        print(f"已保存: {out_txt}")
        print(f"已保存: {out_digest}  (AI 摘要: {digest_lines} 行 / {len(digest_text)} 字符)")


def cmd_ready(args: argparse.Namespace) -> None:
    """Poll the ContentLog until the scan script's load marker appears."""
    import re as _re
    print(f"等待游戏加载扫描脚本（标记 rev={SCRIPT_REV}，最长 {args.timeout:.0f}s）…")
    print("提示: 需要 Minecraft 已打开并进入世界；若刚运行 install，请完全退出游戏再重进一次。")
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        found = False
        for log_path in find_content_logs()[:2]:
            try:
                size = log_path.stat().st_size
                with log_path.open("rb") as fh:
                    fh.seek(max(0, size - 2 * 1024 * 1024))
                    data = fh.read().decode("utf-8", errors="ignore")
            except OSError:
                continue
            for line in data.splitlines():
                idx = line.find(MARKER)
                if idx == -1:
                    continue
                try:
                    obj = json.loads(line[idx + len(MARKER):].strip())
                except json.JSONDecodeError:
                    continue
                if obj.get("k") == "R" and obj.get("rev") == SCRIPT_REV:
                    found = True
                    break
            if found:
                break
        if found:
            print("\nOK! 扫描脚本已在游戏中加载。")
            print("现在进游戏聊天框输入:  /scriptevent mc:scan   （发送后等几秒；开启 Beta APIs 时也可用 #scan）")
            print("然后回到这里运行:      python region_scan.py")
            return
        time.sleep(1.0)
    print("\n超时：日志里仍没有扫描脚本的加载标记。")
    print("说明游戏没有加载 mc_region_scan_bp。请检查：")
    print("  1. 完全退出 Minecraft（任务管理器确认 Minecraft.Windows 结束）后重开")
    print("  2. 进入 My World 时看聊天栏有没有 [Scan] 区块扫描桥已加载 的提示")
    print("  3. 世界设置 → 行为包 里确认 MC Region Scan Bridge 已启用")


def cmd_watch(args: argparse.Namespace) -> None:
    print("等待游戏内 #scan 输出（Ctrl+C 退出）… 超时后自动解析已有数据。")
    deadline = time.time() + args.timeout
    last_seen = None
    while time.time() < deadline:
        scans = load_scans()
        ns = newest_scan(scans)
        if ns and ns[1]["done"]:
            print(f"检测到扫描 {ns[0]} 已完成。\n")
            args.id = None
            cmd_show(argparse.Namespace(**{**vars(args), "no_save": False}))
            return
        if ns:
            last_seen = ns[0]
        time.sleep(1.0)
    print(f"超时。最后可见扫描: {last_seen or '无'}")
    if last_seen:
        cmd_show(argparse.Namespace(**{**vars(args), "id": None, "no_save": False}))


def main() -> None:
    parser = argparse.ArgumentParser(description="当前区块全部方块坐标+名称导出工具")
    sub = parser.add_subparsers(dest="cmd")

    p_inst = sub.add_parser("install", help="安装扫描行为包并挂到最近世界")
    p_inst.add_argument("--no-attach", action="store_true")
    p_inst.add_argument("--no-log", action="store_true")

    p_show = sub.add_parser("read", help="解析最新的 #scan 数据（默认动作）")
    p_show.add_argument("--id", help="指定扫描 id，默认取最新")
    p_show.add_argument("--no-save", action="store_true", help="只打印不写文件")

    p_watch = sub.add_parser("watch", help="等待游戏内扫描完成后自动解析")
    p_watch.add_argument("--timeout", type=float, default=120.0)

    p_ready = sub.add_parser("ready", help="检测游戏是否已加载扫描脚本")
    p_ready.add_argument("--timeout", type=float, default=180.0)

    args = parser.parse_args()
    if args.cmd == "install":
        cmd_install(args)
    elif args.cmd == "ready":
        cmd_ready(args)
    elif args.cmd == "watch":
        cmd_watch(args)
    else:
        cmd_show(args)


if __name__ == "__main__":
    main()
