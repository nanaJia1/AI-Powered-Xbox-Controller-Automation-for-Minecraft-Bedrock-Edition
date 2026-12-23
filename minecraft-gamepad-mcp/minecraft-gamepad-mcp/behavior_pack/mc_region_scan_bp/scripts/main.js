// MC Region Scan Bridge — dump every block in the player's current chunk(s)
// into the ContentLog so an external Python tool can read exact positions.
//
// In-game triggers:
//   Stable API (no Beta APIs needed): /scriptevent mc:scan [options]
//   Beta APIs only (chatSend):        #scan [options]
// Options:
//   (none)                 -> current chunk, y = feet-8 .. feet+8
//   full                   -> current chunk, entire dimension height
//   2                      -> 2-chunk radius around current chunk (5x5 chunks)
//   2 full                 -> radius + full height
//   y 10 80                -> current chunk, explicit y window [10, 80]
//   full states            -> also log per-block states (bigger output, no RLE)
//   full all               -> include air blocks too
//
// Output lines (console.warn, captured by ContentLog):
//   MC_BLK_BEGIN {"id":"...","chunk":[cx,cz],"y0":..,"y1":..,"cols":..}
//   MC_BLK {"id":"...","x":..,"z":..,"c":[[y0,y1,"type"],...]}   (RLE segments)
//   MC_BLK {"id":"...","x":..,"z":..,"c":[[y,"type",{states}],...]} (states mode)
//   MC_BLK_END   {"id":"...","placed":..,"columns":..}
//
// Consecutive identical block types in a column are run-length compressed into
// [yStart, yEndExclusive, typeId] segments to keep the log small.

import { world, system } from "@minecraft/server";

const MARK = "MC_BLK";
const BATCH_COLUMNS = 16; // one chunk-row per tick keeps the game smooth
const SCRIPT_REV = "r3";

// Emit the load marker FIRST so we can always tell whether the module ran.
console.warn(MARK + " " + JSON.stringify({ k: "R", rev: SCRIPT_REV }));

let seq = 0;

function chunkOf(loc) {
  return [Math.floor(loc.x) >> 4, Math.floor(loc.z) >> 4];
}

function dimHeight(dim) {
  // Prefer the live dimension bounds; fall back to overworld defaults.
  try {
    if (Array.isArray(dim.heightRange)) {
      return [dim.heightRange[0], dim.heightRange[1] - 1];
    }
  } catch (e) { /* ignore */ }
  return [-64, 319];
}

function emit(obj) {
  console.warn(MARK + " " + JSON.stringify(obj));
}

function scanColumn(dim, x, z, y0, y1, includeAir, withStates) {
  const out = [];
  let curT = null, curY0 = 0, curY1 = 0;
  const flush = () => {
    if (curT !== null) out.push([curY0, curY1, curT]);
    curT = null;
  };
  for (let y = y0; y <= y1; y++) {
    let typeId = "minecraft:missing_no_chunk";
    let block = null;
    try {
      block = dim.getBlock({ x, y, z });
      if (block) typeId = block.typeId;
      else typeId = "minecraft:air";
    } catch (e) {
      typeId = "minecraft:missing_no_chunk";
    }
    if (!includeAir && typeId === "minecraft:air") { flush(); continue; }

    if (withStates) {
      flush();
      let st = null;
      try {
        if (block && block.permutation) {
          if (typeof block.permutation.getAllStates === "function") {
            st = block.permutation.getAllStates() || null;
          } else if (typeof block.permutation.getAllBlockStates === "function") {
            st = block.permutation.getAllBlockStates({ maximize: true }) || null;
          }
        }
      } catch (e) { st = null; }
      out.push([y, typeId, st]);
      continue;
    }

    if (typeId === curT) { curY1 = y + 1; continue; }
    flush();
    curT = typeId; curY0 = y; curY1 = y + 1;
  }
  flush();
  // RLE mode segments: [yStart, yEndExclusive, typeId]
  // States mode segments: [y, typeId, statesOrNull]
  return out;
}

function startScan(player, tokens) {
  let radius = 0;
  let full = false;
  let includeAir = false;
  let withStates = false;
  let yFrom = null, yTo = null;

  for (let i = 0; i < tokens.length; i++) {
    const t = tokens[i].toLowerCase();
    if (t === "full") full = true;
    else if (t === "all") includeAir = true;
    else if (t === "states") withStates = true;
    else if (t === "y" && i + 2 < tokens.length) {
      yFrom = parseInt(tokens[++i], 10);
      yTo = parseInt(tokens[++i], 10);
      full = false;
    } else if (/^\d+$/.test(t)) radius = Math.min(3, parseInt(t, 10));
  }

  const dim = player.dimension;
  const loc = player.location;
  const [ccx, ccz] = chunkOf(loc);
  const [dMin, dMax] = dimHeight(dim);

  let y0, y1;
  if (yFrom !== null && Number.isFinite(yTo)) {
    y0 = Math.max(dMin, Math.min(yFrom, yTo));
    y1 = Math.min(dMax, Math.max(yFrom, yTo));
  } else if (full) {
    y0 = dMin; y1 = dMax;
  } else {
    const fy = Math.floor(loc.y);
    y0 = Math.max(dMin, fy - 8);
    y1 = Math.min(dMax, fy + 8);
  }

  const id = "s" + Date.now().toString(36) + "_" + (++seq);
  const columns = [];
  for (let cz = ccz - radius; cz <= ccz + radius; cz++) {
    for (let cx = ccx - radius; cx <= ccx + radius; cx++) {
      for (let dz = 0; dz < 16; dz++) {
        for (let dx = 0; dx < 16; dx++) {
          columns.push([cx * 16 + dx, cz * 16 + dz]);
        }
      }
    }
  }

  const total = columns.length;
  emit({ k: "B", id, chunk: [ccx, ccz], radius, y0, y1, cols: total,
         air: includeAir, states: withStates });
  player.sendMessage(`[Scan ${id}] ${radius ? (2 * radius + 1) + "x" + (2 * radius + 1) + " chunks" : "chunk " + ccx + "," + ccz} y=${y0}..${y1}, ${total} columns. 输出中…`);

  let idx = 0;
  let nonAir = 0;
  const hb = system.runInterval(() => {
    try {
      const stop = Math.min(idx + BATCH_COLUMNS, total);
      for (; idx < stop; idx++) {
        const [x, z] = columns[idx];
        const c = scanColumn(dim, x, z, y0, y1, includeAir, withStates);
        for (const seg of c) {
          if (withStates) {
            if (seg[1] !== "minecraft:air") nonAir++;
          } else {
            nonAir += seg[1] - seg[0];
          }
        }
        if (c.length) emit({ id, x, z, c });
      }
      if (idx >= total) {
        system.clearRun(hb);
        emit({ k: "E", id, nonAir, columns: total });
        player.sendMessage(`[Scan ${id}] 完成：${nonAir} 个方块，${total} 列。回到电脑运行解析命令即可。`);
      }
    } catch (e) {
      system.clearRun(hb);
      emit({ k: "E", id, nonAir, columns: total, err: String(e) });
      player.sendMessage(`[Scan ${id}] 出错: ${e}`);
    }
  }, 1);
}

function isScanCommand(msg) {
  const norm = (msg || "").trim().toLowerCase().replace(/^[#＃]/, "");
  return norm.startsWith("scan");
}

function onChat(sender, msg) {
  // Accept "#scan", "scan", full-width "＃scan" etc.
  const norm = (msg || "").trim().toLowerCase().replace(/^[#＃]/, "");
  if (!norm.startsWith("scan")) return false;
  try {
    startScan(sender, norm.slice(4).trim().split(/\s+/).filter(Boolean));
    return true;
  } catch (e) {
    sender.sendMessage(`[Scan] failed: ${e}`);
    return true;
  }
}

let chatAvailable = false;

try {
  if (system.afterEvents && system.afterEvents.scriptEventReceive) {
    system.afterEvents.scriptEventReceive.subscribe((ev) => {
      try {
        if (!ev || ev.id !== "mc:scan") return;
        const players = world.getAllPlayers();
        const sender =
          ev.sourceEntity && ev.sourceEntity.typeId === "minecraft:player"
            ? ev.sourceEntity
            : players && players[0];
        if (!sender) return;
        const tokens = (ev.message || "").trim().split(/\s+/).filter(Boolean);
        startScan(sender, tokens);
      } catch (e) {
        emit({ k: "E", id: "err", nonAir: 0, columns: 0, err: String(e) });
      }
    });
  }
} catch (e) { /* ignore */ }

try {
  if (world.beforeEvents && world.beforeEvents.chatSend) {
    chatAvailable = true;
    world.beforeEvents.chatSend.subscribe((ev) => {
      if (isScanCommand(ev.message)) {
        ev.cancel = true;
        const sender = ev.sender;
        const message = ev.message;
        // beforeEvents runs in restricted execution mode; defer world/UI calls to next tick.
        system.run(() => onChat(sender, message));
      }
    });
  } else if (world.afterEvents && world.afterEvents.chatSend) {
    chatAvailable = true;
    world.afterEvents.chatSend.subscribe((ev) => {
      onChat(ev.sender, ev.message);
    });
  }
} catch (e) {
  chatAvailable = false;
}

try {
  world.afterEvents.playerSpawn.subscribe((ev) => {
    try {
      if (ev && ev.initialSpawn && ev.player) {
        const hint = chatAvailable
          ? "输入 /scriptevent mc:scan 或聊天 #scan 开始扫描。"
          : "输入 /scriptevent mc:scan 开始扫描（当前未开启 Beta APIs，#scan 不可用）。";
        ev.player.sendMessage(`[Scan] 区块扫描桥已加载(${SCRIPT_REV})，${hint}`);
      }
    } catch (e) { /* ignore */ }
  });
} catch (e) { /* older API, ignore */ }
