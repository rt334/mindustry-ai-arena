// 独立验证 replay/index.html 的核心逻辑：解析 → RLE 解码 → 增量重建 → items 更新。
// 支持：
//   node drive/verify-player.js --selftest       离线合成录像自测（不依赖 server-run）
//   node drive/verify-player.js --file <path>    校验指定 .jsonl 录像
//   node drive/verify-player.js                  校验 REC_DIR 下最新录像

const fs = require('fs');
const path = require('path');

const REC_DIR = 'C:\\dsh\\ai-arena\\server-run\\config\\ai-arena-recordings';

// ── 与 replay/index.html 相同的纯函数逻辑 ────────────────────────────────
function decodeRLE(arr, w, h) {
  const out = new Array(w * h).fill(null);
  let p = 0;
  for (let i = 0; i + 1 < arr.length; i += 2) {
    const name = arr[i], run = arr[i + 1];
    for (let k = 0; k < run && p < out.length; k++) out[p++] = name;
  }
  return out;
}

function applySnapTo(m, f) {
  for (const b of (f.builds || [])) m.set(b.x * 100000 + b.y, b);
  for (const [rx, ry] of (f.removed || [])) m.delete(rx * 100000 + ry);
}

function buildSyntheticLines() {
  const w = 10, h = 8, cells = w * h;
  const meta = {
    t: 'meta', version: 2, apiVersion: '1.5', map: 'synthetic', w, h, tick: 0,
    teams: [{ id: 1, name: 'sharded', cores: 1 }],
    mapData: {
      w, h,
      floors: ['stone', 50, 'sand-floor', 30],
      ores: [null, 20, 'ore-coal', 6, null, 24, 'ore-copper', 4, null, 26],
      walls: ['stone-wall', 10, null, 70],
    },
  };
  const lines = [JSON.stringify(meta)];
  // 220 帧：测试首帧全量、跨 checkpoint(100/200) 的增量库存更新、以及拆除后重建
  for (let i = 0; i < 220; i++) {
    const tick = i * 60;
    const builds = [];
    const removed = [];
    if (i === 0) {
      builds.push({ x: 5, y: 4, team: 1, block: 'core-shard', health: 1100, rot: 0, items: { copper: 500 } });
      builds.push({ x: 3, y: 3, team: 1, block: 'mechanical-drill', health: 160, rot: 0 });
      builds.push({ x: 4, y: 3, team: 1, block: 'conveyor', health: 45, rot: 0 });
    } else if (i === 50) {
      // 库存变化增量覆盖同一格
      builds.push({ x: 4, y: 3, team: 1, block: 'conveyor', health: 45, rot: 0, items: { coal: 3 } });
    } else if (i === 110) {
      // 拆除 (3,3) 并新增 (6,4)
      removed.push([3, 3]);
      builds.push({ x: 6, y: 4, team: 1, block: 'silicon-smelter', health: 220, rot: 0, items: { coal: 4, sand: 6 } });
    } else if (i === 180) {
      // 同格重建 (3,3)
      builds.push({ x: 3, y: 3, team: 1, block: 'combustion-generator', health: 140, rot: 0, items: { coal: 2 } });
    }
    lines.push(JSON.stringify({ t: 'snap', tick, full: i === 0, units: [], builds, removed }));
  }
  lines.push(JSON.stringify({ t: 'ev', seq: 1, tick: 60, type: 'blockPlace', team: 1, detail: { block: 'conveyor', x: 4, y: 3 } }));
  return lines;
}

function verifyLines(lines, label) {
  console.log(`校验源: ${label}  (${lines.length} 行)\n`);

  let meta = null;
  const frames = [], events = [];
  for (const l of lines) {
    let j; try { j = JSON.parse(l); } catch { continue; }
    if (j.t === 'meta') meta = j;
    else if (j.t === 'snap') frames.push(j);
    else if (j.t === 'ev') events.push(j);
  }
  console.log(`meta=${meta ? 1 : 0}  frames=${frames.length}  events=${events.length}`);
  if (!meta || !frames.length) return 1;

  // ── 1. 地图 RLE 解码 ────────────────────────────────────────────────
  const md = meta.mapData || {};
  const w = md.w, h = md.h, cells = w * h;
  const floor = decodeRLE(md.floors || [], w, h);
  const ore   = decodeRLE(md.ores   || [], w, h);
  const wall  = decodeRLE(md.walls  || [], w, h);

  const count = a => a.filter(x => x != null).length;
  console.log(`\n== 地图 RLE 解码（${w}x${h} = ${cells} 格）==`);
  console.log(`  floors 段 ${(md.floors||[]).length/2}  解出非空 ${count(floor)} 格`);
  console.log(`  ores   段 ${(md.ores||[]).length/2}  解出矿格 ${count(ore)} 格`);
  console.log(`  walls  段 ${(md.walls||[]).length/2}  解出墙格 ${count(wall)} 格`);
  const okMap = count(floor) === cells;
  console.log(`  地板覆盖全部 ${cells} 格: ${okMap ? 'OK' : '!! 只解出 ' + count(floor)}`);

  // ── 2. 增量重建 vs 独立事件序列算法（兼容同格拆后再建）────────────────
  const A = new Map();
  for (const f of frames) applySnapTo(A, f);

  const lastAction = new Map();
  for (let i = 0; i < frames.length; i++) {
    const f = frames[i];
    for (const b of (f.builds || [])) lastAction.set(b.x * 100000 + b.y, { alive: true, b });
    for (const [rx, ry] of (f.removed || [])) lastAction.set(rx * 100000 + ry, { alive: false, b: null });
  }
  const B = [...lastAction.entries()].filter(([, v]) => v.alive);

  console.log(`\n== 增量重建 ==`);
  console.log(`  算法A（Map 覆盖+删除）最终 ${A.size} 个建筑`);
  console.log(`  算法B（末次状态）    最终 ${B.length} 个建筑`);
  const okBuild = A.size === B.length && B.every(([k, v]) => JSON.stringify(A.get(k)) === JSON.stringify(v.b));
  console.log(`  两套算法一致（含 items/rot）: ${okBuild ? 'OK' : '!! 不一致'}`);

  // ── 3. checkpoint 重建正确性 ────────────────────────────────────────
  const CKPT = 100;
  const cps = [];
  const cur = new Map();
  frames.forEach((f, i) => {
    if (i % CKPT === 0) cps.push({ frame: i, snapshot: new Map(cur) });
    applySnapTo(cur, f);
  });
  console.log(`\n== checkpoint（每 ${CKPT} 帧）==`);
  console.log(`  存了 ${cps.length} 份`);

  let mismatch = 0, checked = 0;
  for (const target of [0, 1, 50, 99, 100, 101, 110, 180, 200, frames.length - 1]) {
    if (target < 0 || target >= frames.length) continue;
    const straight = new Map();
    for (let k = 0; k <= target; k++) applySnapTo(straight, frames[k]);
    let cp = cps[0];
    for (const c of cps) { if (c.frame <= target) cp = c; else break; }
    const via = new Map(cp.snapshot);
    for (let k = cp.frame; k <= target; k++) applySnapTo(via, frames[k]);
    checked++;
    const same = straight.size === via.size &&
      [...straight.entries()].every(([k2, v2]) => JSON.stringify(via.get(k2)) === JSON.stringify(v2));
    if (!same) { mismatch++; console.log(`  帧 ${target}: !! 不一致（${straight.size} vs ${via.size}）`); }
  }
  console.log(`  抽查 ${checked} 个位置，不一致 ${mismatch} 个  ${mismatch ? '!!' : 'OK'}`);

  // ── 4. rot 与 items 覆盖 ────────────────────────────────────────────
  let withRot = 0, withItems = 0, total = 0;
  for (const f of frames) {
    for (const b of (f.builds || [])) {
      total++;
      if (b.rot != null) withRot++;
      if (b.items && Object.keys(b.items).length > 0) withItems++;
    }
  }
  console.log(`\n== 字段覆盖 ==`);
  console.log(`  rot:   ${withRot}/${total}  ${total && withRot === total ? 'OK' : '(缺失)'}`);
  console.log(`  items: ${withItems}/${total} 条带库存记录`);

  const allOk = okMap && okBuild && mismatch === 0;
  console.log(`\n⇒ ${allOk ? '播放器核心逻辑自洽' : '有问题，见上'}`);
  return allOk ? 0 : 1;
}

function main() {
  const args = process.argv.slice(2);
  if (args.includes('--selftest')) {
    return verifyLines(buildSyntheticLines(), '--selftest (synthetic 220 frames)');
  }
  const fi = args.indexOf('--file');
  let p = null;
  if (fi >= 0 && args[fi + 1]) {
    p = args[fi + 1];
  } else {
    if (!fs.existsSync(REC_DIR)) {
      console.log('未找到录像目录，可用 --selftest 跑离线自测或 --file <path> 指定录像');
      return 1;
    }
    const files = fs.readdirSync(REC_DIR).filter(f => f.endsWith('.jsonl'));
    if (!files.length) { console.log('没有录像'); return 1; }
    const newest = files
      .map(f => ({ f, t: fs.statSync(path.join(REC_DIR, f)).mtimeMs }))
      .sort((a, b) => b.t - a.t)[0].f;
    p = path.join(REC_DIR, newest);
  }
  const lines = fs.readFileSync(p, 'utf8').split('\n').filter(l => l.trim());
  return verifyLines(lines, `${path.basename(p)} (${fs.statSync(p).size.toLocaleString()} B)`);
}

process.exit(main());
