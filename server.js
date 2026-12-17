'use strict';

const http = require('node:http');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { execFile, spawn } = require('node:child_process');

const HOST = '0.0.0.0';
const PORT = Number(process.env.PORT || 3000);
const PYTHON_BIN = process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
const ROOT_DIR = __dirname;
const REPLAY_DIR = path.resolve(ROOT_DIR, 'replay');
const SAMPLES_DIR = path.resolve(REPLAY_DIR, 'samples');
const RECORDINGS_DIR = path.resolve(ROOT_DIR, 'server-run', 'config', 'ai-arena-recordings');
const WORK_DIR = path.resolve(ROOT_DIR, '_work');
const ARENA_DIR = path.resolve(WORK_DIR, 'arena');
const CONTENDERS_DIR = path.resolve(ROOT_DIR, 'bots', 'contenders');
const MAPS_FILE = path.resolve(ROOT_DIR, 'arena-maps.json');

const MIME = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.jsonl': 'application/x-ndjson; charset=utf-8',
  '.svg': 'image/svg+xml',
  '.png': 'image/png',
  '.ico': 'image/x-icon',
  '.txt': 'text/plain; charset=utf-8',
};

const SCOPES = {
  samples: SAMPLES_DIR,
  recordings: RECORDINGS_DIR,
  traces: WORK_DIR,
};

function sendJson(res, status, payload) {
  res.writeHead(status, {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-cache',
  });
  res.end(JSON.stringify(payload));
}

function readJsonSafe(filePath) {
  try {
    if (!fs.existsSync(filePath)) return null;
    const raw = fs.readFileSync(filePath, 'utf-8').replace(/^\uFEFF/, '');
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

function readRequestJson(req, cb) {
  let body = '';
  req.on('data', chunk => {
    body += chunk;
    if (body.length > 32768) req.destroy();
  });
  req.on('end', () => {
    try {
      cb(null, body ? JSON.parse(body) : {});
    } catch (e) {
      cb(e, null);
    }
  });
}

function resolveStatic(urlPath) {
  let clean = decodeURIComponent((urlPath || '/').split('?')[0]);
  if (clean === '/' || clean === '/replay' || clean === '/replay/') {
    clean = '/index.html';
  } else if (clean.startsWith('/replay/')) {
    clean = clean.slice('/replay'.length);
  }
  const full = path.resolve(REPLAY_DIR, '.' + clean);
  if (!full.startsWith(REPLAY_DIR + path.sep) && full !== REPLAY_DIR) {
    return null;
  }
  return full;
}

function listJsonl(dir, scope, sourceLabel, predicate) {
  try {
    if (!fs.existsSync(dir)) return [];
    const entries = fs.readdirSync(dir, { withFileTypes: true });
    const out = [];
    for (const ent of entries) {
      if (!ent.isFile()) continue;
      if (!/\.(jsonl|txt)$/i.test(ent.name)) continue;
      if (predicate && !predicate(ent.name)) continue;
      const full = path.join(dir, ent.name);
      const st = fs.statSync(full);
      out.push({
        name: ent.name,
        scope,
        source: sourceLabel,
        size: st.size,
        mtime: Math.round(st.mtimeMs),
        url: `/api/file?scope=${encodeURIComponent(scope)}&name=${encodeURIComponent(ent.name)}`,
      });
    }
    out.sort((a, b) => b.mtime - a.mtime);
    return out;
  } catch {
    return [];
  }
}

function listContenders() {
  try {
    if (!fs.existsSync(CONTENDERS_DIR)) return [];
    const out = [];
    for (const ent of fs.readdirSync(CONTENDERS_DIR, { withFileTypes: true })) {
      if (!ent.isFile() || !ent.name.endsWith('.json')) continue;
      const obj = readJsonSafe(path.join(CONTENDERS_DIR, ent.name));
      if (obj && obj.id) out.push(obj);
    }
    out.sort((a, b) => String(a.id).localeCompare(String(b.id)));
    return out;
  } catch {
    return [];
  }
}

// ── RFC 6455 轻量级原生 WebSocket（零外部依赖，同 3000 端口承载 /ws/live）──
const WS_MAGIC = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11';
const wsClients = new Set();

function wsFrame(opcode, payloadBuf) {
  const len = payloadBuf.length;
  let header;
  if (len < 126) {
    header = Buffer.alloc(2);
    header[0] = 0x80 | (opcode & 0x0f);
    header[1] = len;
  } else if (len < 65536) {
    header = Buffer.alloc(4);
    header[0] = 0x80 | (opcode & 0x0f);
    header[1] = 126;
    header.writeUInt16BE(len, 2);
  } else {
    header = Buffer.alloc(10);
    header[0] = 0x80 | (opcode & 0x0f);
    header[1] = 127;
    header.writeBigUInt64BE(BigInt(len), 2);
  }
  return Buffer.concat([header, payloadBuf]);
}

function wsSend(socket, obj) {
  if (!socket || socket.destroyed || !socket.writable) return;
  try {
    const payload = Buffer.from(typeof obj === 'string' ? obj : JSON.stringify(obj), 'utf8');
    socket.write(wsFrame(0x01, payload));
  } catch {
    wsClients.delete(socket);
  }
}

function wsBroadcast(obj) {
  if (!wsClients.size) return;
  const payload = Buffer.from(typeof obj === 'string' ? obj : JSON.stringify(obj), 'utf8');
  const frame = wsFrame(0x01, payload);
  for (const sock of [...wsClients]) {
    if (sock.destroyed || !sock.writable) {
      wsClients.delete(sock);
      continue;
    }
    try {
      sock.write(frame);
    } catch {
      wsClients.delete(sock);
    }
  }
}

// ── 服务端权威实时对战会话（运行真实 Python 策略并逐帧广播给所有观战者）────
const liveSession = {
  status: 'idle', // idle | running | finished
  proc: null,
  config: { alpha: 'tactical_siege', beta: 'fortress_counter', seed: 1, hz: 8 },
  meta: null,
  buildings: new Map(),
  units: [],
  shots: [],
  powerLinks: [],
  notes: {},
  kills: { '1': 0, '2': 0 },
  events: [],
  tick: 0,
  coreHistory: [],
  summary: null,
  error: null,
};

function extractCoreItemsByTeam(buildingsMap) {
  const byTeam = {};
  for (const b of buildingsMap.values()) {
    if (!b || !String(b.block || '').startsWith('core')) continue;
    const tid = String(b.team);
    if (!byTeam[tid]) byTeam[tid] = {};
    if (b.items && typeof b.items === 'object') {
      for (const [k, v] of Object.entries(b.items)) {
        byTeam[tid][k] = (byTeam[tid][k] || 0) + (Number(v) || 0);
      }
    }
  }
  return byTeam;
}

function buildLiveInitPayload() {
  return {
    t: 'live:init',
    status: liveSession.status,
    config: liveSession.config,
    meta: liveSession.meta,
    tick: liveSession.tick,
    buildings: [...liveSession.buildings.values()],
    units: liveSession.units,
    shots: liveSession.shots,
    powerLinks: liveSession.powerLinks,
    notes: liveSession.notes,
    kills: liveSession.kills,
    events: liveSession.events.slice(-80),
    coreHistory: liveSession.coreHistory,
    summary: liveSession.summary,
    viewers: wsClients.size,
  };
}

function stopLiveMatch(reason) {
  if (liveSession.proc) {
    try {
      liveSession.proc.kill('SIGTERM');
    } catch {}
    liveSession.proc = null;
  }
  if (liveSession.status === 'running') {
    liveSession.status = 'idle';
    wsBroadcast({ t: 'live:stopped', reason: reason || 'stopped', viewers: wsClients.size });
  }
}

function startLiveMatch(opts) {
  const validIds = new Set(listContenders().filter(c => c.kind === 'strategy').map(c => c.id));
  const alpha = String(opts.alpha || 'tactical_siege').trim();
  const beta = String(opts.beta || 'fortress_counter').trim();
  const seed = Math.max(1, Math.min(9999, parseInt(opts.seed || '1', 10) || 1));
  const hzRaw = parseFloat(opts.hz);
  const hz = Number.isFinite(hzRaw) ? Math.max(2, Math.min(40, hzRaw)) : 12;
  if (!validIds.has(alpha) || !validIds.has(beta)) {
    return { ok: false, error: 'unknown strategy contender id' };
  }

  stopLiveMatch('restarted');

  liveSession.status = 'running';
  liveSession.config = { alpha, beta, seed, hz };
  liveSession.meta = null;
  liveSession.buildings = new Map();
  liveSession.units = [];
  liveSession.shots = [];
  liveSession.powerLinks = [];
  liveSession.notes = {};
  liveSession.kills = { '1': 0, '2': 0 };
  liveSession.events = [];
  liveSession.tick = 0;
  liveSession.coreHistory = [];
  liveSession.summary = null;
  liveSession.error = null;

  const args = [
    '-u',
    path.join(ROOT_DIR, 'drive', 'sim-match.py'),
    '--alpha', alpha,
    '--beta', beta,
    '--seed', String(seed),
    '--seconds', '0',
    '--stream-hz', String(hz),
  ];

  const child = spawn(PYTHON_BIN, args, { cwd: ROOT_DIR, stdio: ['ignore', 'pipe', 'pipe'] });
  liveSession.proc = child;
  wsBroadcast({ t: 'live:started', config: liveSession.config, viewers: wsClients.size });

  let buf = '';
  let stderrBuf = '';

  child.stdout.on('data', chunk => {
    if (liveSession.proc !== child) return;
    buf += chunk.toString('utf8');
    let nl;
    while ((nl = buf.indexOf('\n')) >= 0) {
      const line = buf.slice(0, nl).trim();
      buf = buf.slice(nl + 1);
      if (!line) continue;
      let msg;
      try {
        msg = JSON.parse(line);
      } catch {
        continue;
      }
      if (msg.t === 'meta') {
        liveSession.meta = msg;
      } else if (msg.t === 'ev') {
        liveSession.events.push(msg);
        if (liveSession.events.length > 200) liveSession.events.shift();
      } else if (msg.t === 'snap') {
        liveSession.tick = msg.tick || 0;
        for (const b of (msg.builds || [])) {
          liveSession.buildings.set(`${b.x},${b.y}`, b);
        }
        for (const [rx, ry] of (msg.removed || [])) {
          liveSession.buildings.delete(`${rx},${ry}`);
        }
        liveSession.units = msg.units || [];
        liveSession.shots = msg.shots || [];
        liveSession.powerLinks = msg.powerLinks || [];
        liveSession.notes = msg.notes || {};
        liveSession.kills = msg.kills || liveSession.kills;
        liveSession.coreHistory.push({
          tick: liveSession.tick,
          byTeam: extractCoreItemsByTeam(liveSession.buildings),
        });
        if (liveSession.coreHistory.length > 480) {
          liveSession.coreHistory.shift();
        }
      } else if (msg.t === 'summary') {
        liveSession.summary = msg.match || null;
        liveSession.status = 'finished';
      }
      wsBroadcast(msg);
    }
  });

  child.stderr.on('data', chunk => {
    stderrBuf += chunk.toString('utf8');
    if (stderrBuf.length > 2000) stderrBuf = stderrBuf.slice(-2000);
  });

  child.on('close', code => {
    if (liveSession.proc !== child) return;
    liveSession.proc = null;
    if (liveSession.status === 'running') {
      liveSession.status = code === 0 ? 'finished' : 'idle';
      if (code !== 0) {
        liveSession.error = stderrBuf.trim() || `process exited ${code}`;
        wsBroadcast({ t: 'live:error', error: liveSession.error });
      }
    }
  });

  return { ok: true, config: liveSession.config };
}

function handleApiRecordings(res) {
  const recordings = [
    ...listJsonl(SAMPLES_DIR, 'samples', '内置示例', n => !n.includes('trace')),
    ...listJsonl(RECORDINGS_DIR, 'recordings', '服务端录像'),
  ];
  const traces = [
    ...listJsonl(SAMPLES_DIR, 'samples', '内置示例', n => n.includes('trace')),
    ...listJsonl(WORK_DIR, 'traces', '本地轨迹', n => n.includes('trace')),
  ];
  sendJson(res, 200, { ok: true, recordings, traces });
}

function handleApiMaps(res) {
  const data = readJsonSafe(MAPS_FILE) || { version: '1.0', maps: [] };
  sendJson(res, 200, { ok: true, ...data });
}

function handleApiContenders(res) {
  sendJson(res, 200, { ok: true, contenders: listContenders() });
}

function handleApiLeaderboard(res) {
  const liveFile = path.join(ARENA_DIR, 'leaderboard.json');
  const sampleFile = path.join(SAMPLES_DIR, 'demo-season.json');
  const live = readJsonSafe(liveFile);
  const data = live || readJsonSafe(sampleFile);
  const mapCfg = readJsonSafe(MAPS_FILE);
  if (!data) {
    sendJson(res, 200, {
      ok: true,
      season: 'empty',
      source: 'none',
      standings: [],
      h2h: {},
      matches: [],
      maps: mapCfg?.maps || [],
      contenders: listContenders(),
    });
    return;
  }
  sendJson(res, 200, {
    ok: true,
    ...data,
    maps: (mapCfg && Array.isArray(mapCfg.maps) && mapCfg.maps.length) ? mapCfg.maps : (data.maps || []),
    contenders: listContenders(),
    origin: live ? 'local-league' : 'demo-season',
  });
}

function handleApiFile(reqUrl, res) {
  const u = new URL(reqUrl, 'http://127.0.0.1');
  const scope = u.searchParams.get('scope') || '';
  const name = u.searchParams.get('name') || '';
  const baseDir = SCOPES[scope];
  if (!baseDir || !name || name !== path.basename(name) || !/\.(jsonl|txt)$/i.test(name)) {
    sendJson(res, 400, { ok: false, error: 'invalid file request' });
    return;
  }
  const full = path.resolve(baseDir, name);
  if (!full.startsWith(baseDir + path.sep)) {
    sendJson(res, 403, { ok: false, error: 'forbidden' });
    return;
  }
  fs.stat(full, (err, stat) => {
    if (err || !stat.isFile()) {
      sendJson(res, 404, { ok: false, error: 'not found' });
      return;
    }
    res.writeHead(200, {
      'Content-Type': 'application/x-ndjson; charset=utf-8',
      'Content-Length': String(stat.size),
      'Cache-Control': 'no-cache',
    });
    fs.createReadStream(full).pipe(res);
  });
}

function handleApiMatchRun(req, res) {
  if (req.method !== 'POST') {
    sendJson(res, 405, { ok: false, error: 'method not allowed' });
    return;
  }
  readRequestJson(req, (parseErr, payload) => {
    if (parseErr) {
      sendJson(res, 400, { ok: false, error: 'invalid json' });
      return;
    }
    const validIds = new Set(listContenders().filter(c => c.kind === 'strategy').map(c => c.id));
    const alpha = String(payload.alpha || 'tactical_siege').trim();
    const beta = String(payload.beta || 'fortress_counter').trim();
    const seed = Math.max(1, Math.min(9999, parseInt(payload.seed || '1', 10) || 1));
    const rawSec = payload.seconds == null ? 0 : parseFloat(payload.seconds);
    const seconds = Number.isFinite(rawSec) && rawSec > 0 ? Math.min(600, rawSec) : 0;
    if (!validIds.has(alpha) || !validIds.has(beta)) {
      sendJson(res, 400, { ok: false, error: 'unknown strategy contender id' });
      return;
    }
    const args = [
      path.join(ROOT_DIR, 'drive', 'sim-match.py'),
      '--alpha', alpha,
      '--beta', beta,
      '--seed', String(seed),
      '--seconds', String(seconds),
    ];
    execFile(PYTHON_BIN, args, { cwd: ROOT_DIR, timeout: 60000, maxBuffer: 4 * 1024 * 1024 }, (err, stdout, stderr) => {
      if (err) {
        sendJson(res, 500, { ok: false, error: (stderr || err.message || 'match failed').slice(0, 400) });
        return;
      }
      try {
        const match = JSON.parse(stdout);
        sendJson(res, 200, { ok: true, match });
      } catch (e) {
        sendJson(res, 500, { ok: false, error: 'invalid match output: ' + e.message });
      }
    });
  });
}

function handleApiLiveStatus(res) {
  sendJson(res, 200, {
    ok: true,
    status: liveSession.status,
    config: liveSession.config,
    tick: liveSession.tick,
    viewers: wsClients.size,
    summary: liveSession.summary,
  });
}

function handleApiLiveStart(req, res) {
  if (req.method !== 'POST') {
    sendJson(res, 405, { ok: false, error: 'method not allowed' });
    return;
  }
  readRequestJson(req, (parseErr, payload) => {
    if (parseErr) {
      sendJson(res, 400, { ok: false, error: 'invalid json' });
      return;
    }
    const r = startLiveMatch(payload || {});
    sendJson(res, r.ok ? 200 : 400, r);
  });
}

function handleApiLiveStop(req, res) {
  if (req.method !== 'POST') {
    sendJson(res, 405, { ok: false, error: 'method not allowed' });
    return;
  }
  stopLiveMatch('user_stopped');
  sendJson(res, 200, { ok: true });
}

const server = http.createServer((req, res) => {
  const urlPath = (req.url || '/').split('?')[0];

  if (urlPath === '/health') {
    sendJson(res, 200, { ok: true });
    return;
  }
  if (urlPath === '/api/recordings') {
    handleApiRecordings(res);
    return;
  }
  if (urlPath === '/api/leaderboard') {
    handleApiLeaderboard(res);
    return;
  }
  if (urlPath === '/api/maps') {
    handleApiMaps(res);
    return;
  }
  if (urlPath === '/api/contenders') {
    handleApiContenders(res);
    return;
  }
  if (urlPath === '/api/match/run') {
    handleApiMatchRun(req, res);
    return;
  }
  if (urlPath === '/api/live/status') {
    handleApiLiveStatus(res);
    return;
  }
  if (urlPath === '/api/live/start') {
    handleApiLiveStart(req, res);
    return;
  }
  if (urlPath === '/api/live/stop') {
    handleApiLiveStop(req, res);
    return;
  }
  if (urlPath === '/api/file') {
    handleApiFile(req.url, res);
    return;
  }

  let filePath;
  try {
    filePath = resolveStatic(req.url);
  } catch {
    res.writeHead(400, { 'Content-Type': 'text/plain; charset=utf-8' });
    res.end('Bad Request');
    return;
  }

  if (!filePath) {
    res.writeHead(403, { 'Content-Type': 'text/plain; charset=utf-8' });
    res.end('Forbidden');
    return;
  }

  fs.stat(filePath, (err, stat) => {
    if (err || !stat.isFile()) {
      res.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' });
      res.end('Not Found');
      return;
    }
    const ext = path.extname(filePath).toLowerCase();
    res.writeHead(200, {
      'Content-Type': MIME[ext] || 'application/octet-stream',
      'Cache-Control': 'no-cache',
    });
    fs.createReadStream(filePath).pipe(res);
  });
});

// 处理 WebSocket 实时观战升级请求（/ws/live）
server.on('upgrade', (req, socket) => {
  const u = new URL(req.url || '/', 'http://127.0.0.1');
  if (u.pathname !== '/ws/live') {
    socket.destroy();
    return;
  }
  const key = req.headers['sec-websocket-key'];
  if (!key) {
    socket.destroy();
    return;
  }
  const accept = crypto.createHash('sha1').update(key + WS_MAGIC).digest('base64');
  socket.write(
    'HTTP/1.1 101 Switching Protocols\r\n' +
    'Upgrade: websocket\r\n' +
    'Connection: Upgrade\r\n' +
    `Sec-WebSocket-Accept: ${accept}\r\n\r\n`
  );
  socket.setNoDelay(true);
  wsClients.add(socket);

  // 客户端控制帧处理（Ping → Pong，Close → 断开）
  socket.on('data', chunk => {
    if (!chunk || chunk.length < 2) return;
    const opcode = chunk[0] & 0x0f;
    if (opcode === 0x08) {
      wsClients.delete(socket);
      try { socket.end(wsFrame(0x08, Buffer.alloc(0))); } catch {}
    } else if (opcode === 0x09) {
      try { socket.write(wsFrame(0x0a, Buffer.alloc(0))); } catch {}
    }
  });

  const cleanup = () => {
    if (wsClients.delete(socket)) {
      wsBroadcast({ t: 'live:viewers', viewers: wsClients.size });
    }
  };
  socket.on('close', cleanup);
  socket.on('error', cleanup);

  // 初始全量状态同步
  wsSend(socket, buildLiveInitPayload());
  wsBroadcast({ t: 'live:viewers', viewers: wsClients.size });

  // 若请求携带 ?autostart=1 且当前无进行中对战，自动开打复杂 AI 对抗
  if (u.searchParams.get('autostart') === '1' && liveSession.status === 'idle') {
    startLiveMatch({ alpha: 'tactical_siege', beta: 'fortress_counter', seed: 1, hz: 8 });
  }
});

// 定期心跳保活，防止代理空闲断连
setInterval(() => {
  if (!wsClients.size) return;
  const ping = wsFrame(0x09, Buffer.alloc(0));
  for (const sock of [...wsClients]) {
    if (sock.destroyed || !sock.writable) {
      wsClients.delete(sock);
      continue;
    }
    try { sock.write(ping); } catch { wsClients.delete(sock); }
  }
}, 20000).unref();

server.listen(PORT, HOST, () => {
  console.log(`AI Arena Hall server listening on http://${HOST}:${PORT}`);
});
