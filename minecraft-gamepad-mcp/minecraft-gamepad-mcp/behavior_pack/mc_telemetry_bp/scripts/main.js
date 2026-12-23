import { world, system } from "@minecraft/server";

const r3 = (n) => Math.round(n * 1000) / 1000;
const r2 = (n) => Math.round(n * 100) / 100;

let lastLine = "";
let tickCounter = 0;

system.runInterval(() => {
  tickCounter += 2;
  const players = world.getAllPlayers();
  if (!players || players.length === 0) return;

  const p = players[0];
  let loc, head, rot;
  try {
    loc = p.location;
    head = p.getHeadLocation();
    rot = p.getRotation();
  } catch {
    return;
  }

  let hit = null;
  try {
    const ray = p.getBlockFromViewDirection({ maxDistance: 6 });
    if (ray && ray.block) {
      const b = ray.block;
      hit = [b.location.x, b.location.y, b.location.z, String(ray.face), b.typeId];
    }
  } catch {
    hit = null;
  }

  const payload = {
    x: r3(loc.x),
    y: r3(loc.y),
    z: r3(loc.z),
    hx: r3(head.x),
    hy: r3(head.y),
    hz: r3(head.z),
    yaw: r2(rot.y),
    pitch: r2(rot.x),
    hit,
  };

  const body = JSON.stringify(payload);
  // Emit whenever state changes, or every 10 ticks (0.5s) as heartbeat
  if (body !== lastLine || tickCounter % 10 === 0) {
    lastLine = body;
    console.warn(`MC_TEL ${body}`);
  }
}, 2);
