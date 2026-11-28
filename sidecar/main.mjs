import { createServer as createLock } from 'node:net';
import { createHash, randomBytes, timingSafeEqual } from 'node:crypto';
import { createServer } from 'node:http';
import {
  closeSync,
  fstatSync,
  readSync,
  copyFileSync,
  existsSync,
  fsyncSync,
  mkdirSync,
  openSync,
  readdirSync,
  readFileSync,
  renameSync,
  unlinkSync,
  writeFileSync,
  truncateSync,
} from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { execFile } from 'node:child_process';
import { createInterface } from 'node:readline';
import { mkdtempSync, rmSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const env = process.env;
const expand = (p, base = process.cwd()) => resolve(base, String(p).replace(/^~(?=[/\\]|$)/, () => homedir()));
const demo = process.argv.includes('--demo');
const portIndex = process.argv.indexOf('--port');
let demoPort = 0;
if (portIndex >= 0) {
  const raw = process.argv[portIndex + 1] || '';
  if (!demo || !/^\d{1,5}$/.test(raw) || Number(raw) > 65535) throw Error('Use --demo --port 0..65535.');
  demoPort = Number(raw);
}
const demoDir = demo ? mkdtempSync(join(tmpdir(), 'tri-bridge-demo-')) : null;
let demoCleaned = false;
function cleanDemo() {
  if (!demoDir || demoCleaned) return;
  rmSync(demoDir, {recursive:true, force:true, maxRetries:3});
  demoCleaned = true;
}
if (demo) process.once('exit', cleanDemo);
function option(name) {
  const index = process.argv.indexOf(name);
  if (index < 0) return undefined;
  const value = process.argv[index+1];
  if (!value || value.startsWith('--')) throw Error(name + ' needs a configuration file path');
  return value;
}
const selectedConfig = option('--config') || env.TRI_BRIDGE_CONFIG || option('--host-config');
const configFile = expand(selectedConfig || '~/.tri-agent-bridge/tri-bridge.json');
const config = !demo && (existsSync(configFile) || selectedConfig)
  ? JSON.parse(readFileSync(configFile,'utf8').replace(/^\uFEFF/, '')) : {};
const members = {antigravity: 'Antigravity', codex: 'Codex', dsh: 'DSH'};
for (const key of Object.keys(members)) members[key] = config.members?.[key] || members[key];
const STATE_DIR = demo ? join(demoDir, 'state') : expand(env.TRI_BRIDGE_STATE_DIR || config.state_dir || '~/.tri-agent-bridge/state', dirname(configFile));
const SPOOL_DIR = join(STATE_DIR, 'spool');
const SPOOL_DONE_DIR = join(STATE_DIR, 'spool_done');
const EVENTS_FILE = join(STATE_DIR, 'events.jsonl');
const POLICY_FILE = join(STATE_DIR, 'routing_policy.json');
const RESERVE_FILE = join(STATE_DIR, 'wire_reserve.json');
const SELF_NAME_FILE = join(STATE_DIR, 'self_name.txt');
const LEGACY_DSH_LOG = join(demo ? demoDir : expand(env.TRI_BRIDGE_DSH_DIR || config.dsh_bridge_dir || '~/.tri-agent-bridge/dsh', dirname(configFile)), 'bridge.log.jsonl');


const EVENT_ID_RE = /^evt-[A-Za-z0-9_-]{6,80}$/;
const SHA256_RE = /^[0-9a-fA-F]{64}$/;
const REQUIRED_FIELDS = ['event_id', 'time', 'message_id', 'sender', 'receiver', 'status'];
const VALID_STATUSES = new Set(['accepted', 'landed', 'answered', 'failed', 'muted', 'rejected']);

const seenEventIds = new Set();
const allEvents = [];
let compactRunning = false;

function readJsonSafe(path, fallback) {
  if (!existsSync(path)) return fallback;
  try {
    const parsed = JSON.parse(readFileSync(path, 'utf-8').replace(/^\uFEFF/, ''));
    return parsed && typeof parsed === 'object' ? parsed : fallback;
  } catch {
    return fallback;
  }
}

function getSelfName() {
  if (existsSync(SELF_NAME_FILE)) {
    try {
      const val = readFileSync(SELF_NAME_FILE, 'utf-8').replace(/^\uFEFF/, '').trim();
      if (val) return val;
    } catch { /* ignore */ }
  }
  return 'antigravity';
}

function isValidEvent(obj) {
  if (!obj || typeof obj !== 'object') return false;
  for (const field of REQUIRED_FIELDS) {
    if (typeof obj[field] !== 'string' || !obj[field].trim()) return false;
  }
  if (!EVENT_ID_RE.test(obj.event_id)) return false;
  if (!VALID_STATUSES.has(obj.status)) return false;
  if (obj.body_sha256 !== null && obj.body_sha256 !== undefined && obj.body_sha256 !== '') {
    if (typeof obj.body_sha256 !== 'string' || !SHA256_RE.test(obj.body_sha256)) return false;
  }
  return true;
}

function normalizeAudience(ev) {
  if (Array.isArray(ev.audience)) {
    return [...new Set(ev.audience.map(String))];
  }
  // 协议第 6 节：无 audience 的旧事件推导为 [sender, receiver]，不得默认公开
  return ev.audience === undefined ? [...new Set([ev.sender, ev.receiver])] : [];
}

let ledgerIdentity = '', offset = 0, previousMtime = 0, orderDirty = true;
let boundary = Buffer.alloc(0);
let ordered = [];
const viewCache = new Map();
const traceCache = new Map();
function invalidateViews() {
  orderDirty = true;
  viewCache.clear();
  traceCache.clear();
}
function remember(record) {
  if (!isValidEvent(record) || seenEventIds.has(record.event_id)) return;
  seenEventIds.add(record.event_id);
  allEvents.push(record);
  invalidateViews();
}
function resetLedger() {
  offset = 0;
  boundary = Buffer.alloc(0);
  seenEventIds.clear();
  allEvents.length = 0;
  invalidateViews();
}
function tailAt(fd,end) {
  const tail = Buffer.alloc(Math.min(64,end));
  if (tail.length) readSync(fd,tail,0,tail.length,end-tail.length);
  return tail;
}
function syncLedger(repairTail = false) {
  if (!existsSync(EVENTS_FILE)) { resetLedger(); ledgerIdentity = ''; return; }
  const fd = openSync(EVENTS_FILE, 'r');
  let complete;
  try {
    const stat = fstatSync(fd,{bigint:true});
    const identity = [stat.dev,stat.ino,stat.birthtimeNs].join(':');
    const size = Number(stat.size);
    if (size > offset && offset && !tailAt(fd,offset).equals(boundary)) resetLedger();
    if (identity !== ledgerIdentity || size < offset || (size === offset && stat.mtimeNs !== previousMtime)) resetLedger();
    ledgerIdentity = identity;
    previousMtime = stat.mtimeNs;
    const start = offset;
    let position = offset, partial = Buffer.alloc(0);
    while (position < size) {
      const chunk = Buffer.allocUnsafe(Math.min(65536,size-position));
      const count = readSync(fd,chunk,0,chunk.length,position);
      if (!count) break;
      position += count;
      const bytes = Buffer.concat([partial,chunk.subarray(0,count)]);
      const end = bytes.lastIndexOf(10)+1;
      for (const line of bytes.toString('utf8',0,end).split('\n')) {
        if (line.trim()) { try { remember(JSON.parse(line)); } catch { /* malformed complete line */ } }
      }
      offset += end;
      partial = bytes.subarray(end);
    }
    if (position && position !== start) boundary = tailAt(fd,offset);
    if (repairTail && offset < size) complete = offset;
  } finally { closeSync(fd); }
  if (complete !== undefined) truncateSync(EVENTS_FILE,complete);
}
function orderedEvents() {
  if (orderDirty) {
    ordered = [...allEvents].sort((a,b) => Date.parse(a.time)-Date.parse(b.time) ||
      a.time.localeCompare(b.time) || a.event_id.localeCompare(b.event_id));
    orderDirty = false;
  }
  return ordered;
}

function moveFileSafe(src, dst) {
  try {
    renameSync(src, dst);
  } catch {
    copyFileSync(src, dst);
    unlinkSync(src);
  }
}

function appendEventDurable(record) {
  mkdirSync(STATE_DIR, { recursive: true });
  const fd = openSync(EVENTS_FILE, 'a');
  try {
    writeFileSync(fd, `${JSON.stringify(record)}\n`, 'utf-8');
    fsyncSync(fd);
  } finally {
    closeSync(fd);
  }
}

const stateHash = createHash('sha256').update(process.platform === 'win32' ? STATE_DIR.toLowerCase() : STATE_DIR).digest('hex');
const lockAddress = process.platform === 'win32'
  ? '\\\\.\\pipe\\tri-bridge-compact-' + stateHash
  : {host:'127.0.0.1', port:20000 + parseInt(stateHash.slice(0,8),16) % 30000};

export async function compactSpool() {
  if (compactRunning) return {busy:true};
  compactRunning = true;
  const lock = createLock(socket => socket.destroy());
  try {
    await new Promise((ok,fail) => lock.once('error',fail).listen(lockAddress,ok));
  } catch (err) {
    compactRunning = false;
    if (err.code !== 'EADDRINUSE') throw err;
    syncLedger();
    return {busy:true};
  }


  let appended = 0;
  let skipped = 0;
  let invalid = 0;
  try {
    syncLedger(true);
    mkdirSync(SPOOL_DIR, { recursive: true });
    mkdirSync(SPOOL_DONE_DIR, { recursive: true });

    const files = readdirSync(SPOOL_DIR).filter((name) => name.endsWith('.json') && !name.startsWith('.'));
    const validItems = [];
    for (const name of files) {
      const fullPath = join(SPOOL_DIR, name);
      try {
        const obj = JSON.parse(readFileSync(fullPath, 'utf-8'));
        if (!isValidEvent(obj) || name !== obj.event_id + '.json') {
          invalid += 1;
          continue;
        }
        validItems.push({ name, fullPath, obj });
      } catch {
        invalid += 1;
      }
    }

    // 协议 4.2：按 (time, event_id) 排序
    validItems.sort((a, b) => {
      const tc = String(a.obj.time).localeCompare(String(b.obj.time));
      return tc !== 0 ? tc : String(a.obj.event_id).localeCompare(String(b.obj.event_id));
    });

    for (const item of validItems) {
      const { name, fullPath, obj } = item;
      const donePath = join(SPOOL_DONE_DIR, name);
      if (seenEventIds.has(obj.event_id)) {
        skipped += 1;
        moveFileSafe(fullPath, donePath);
        continue;
      }
      // 强制安全清洗 muted 事件
      if (obj.status === 'muted') {
        obj.body_preview = null;
        obj.body_path = null;
        obj.body_sha256 = null;
      }
      obj.audience = normalizeAudience(obj);
      appendEventDurable(obj);
      remember(obj);
      moveFileSafe(fullPath, donePath);
      appended += 1;
    }
    if (appended) syncLedger();
    return { appended, skipped, invalid };
  } finally {
    await new Promise(done => lock.close(done));
    compactRunning = false;
  }
}

function triState(val) {
  if (val === true) return true;
  if (val === false) return false;
  return null;
}

function sanitizeEventForView(ev) {
  const isMuted = ev.status === 'muted';
  const rawEv = ev.evidence && typeof ev.evidence === 'object' ? ev.evidence : {};
  return {
    event_id: ev.event_id,
    time: ev.time,
    message_id: ev.message_id,
    attempt: typeof ev.attempt === 'number' ? ev.attempt : 0,
    wire_id: ev.wire_id ?? null,
    trace_id: ev.trace_id ?? null,
    reply_to: ev.reply_to ?? null,
    sender: ev.sender,
    receiver: ev.receiver,
    audience: normalizeAudience(ev),
    visited: Array.isArray(ev.visited) ? ev.visited : [ev.sender],
    hop: typeof ev.hop === 'number' ? ev.hop : 1,
    ttl: typeof ev.ttl === 'number' ? ev.ttl : 0,
    expects_response: ev.expects_response !== false,
    content_kind: ev.content_kind || 'chat',
    status: ev.status,
    body_preview: isMuted ? null : (ev.body_preview ?? null),
    body_path: isMuted ? null : (ev.body_path ?? null),
    body_sha256: isMuted ? null : (ev.body_sha256 ?? null),
    evidence: {
      channel: rawEv.channel ?? null,
      thread_id: rawEv.thread_id ?? null,
      request_id: rawEv.request_id ?? null,
      landed_step: rawEv.landed_step ?? null,
      request_echo_seen: triState(rawEv.request_echo_seen),
      msg_id_echoed: triState(rawEv.msg_id_echoed),
      exit_code: typeof rawEv.exit_code === 'number' ? rawEv.exit_code : null,
      error: rawEv.error ?? null,
      reason: rawEv.reason ?? rawEv.mute_reason ?? null,
    },
  };
}

/**
 * 按 viewer 做渲染前 audience 整条裁剪，再按逻辑 message_id 合并最新状态（不重复渲染气泡）。
 */
export function buildMessagesView({ viewer = '', pair = '', trace = '' } = {}) {
  const byMessageId = new Map();
  const key = JSON.stringify([viewer,pair,trace]);
  if (viewCache.has(key)) return viewCache.get(key);
  const orderedIds = [];

  for (const raw of orderedEvents()) {
    const aud = normalizeAudience(raw);
    // 协议第 6 节：无权成员整条裁剪，不返回存在提示/body_preview/body_path/body_sha256
    if (viewer && !aud.includes(viewer)) {
      continue;
    }
    if (pair && pair !== 'all') {
      const members = pair.split(':');
      if (members.length === 2) {
        const s = String(raw.sender);
        const r = String(raw.receiver);
        const match = (s === members[0] && r === members[1]) || (s === members[1] && r === members[0]);
        if (!match) continue;
      }
    }
    if (trace && String(raw.trace_id || '') !== trace) {
      continue;
    }

    const ev = sanitizeEventForView(raw);
    const mid = ev.message_id;
    if (!byMessageId.has(mid)) {
      orderedIds.push(mid);
      byMessageId.set(mid, {
        ...ev,
        first_time: ev.time,
        last_time: ev.time,
        event_count: 1,
        timeline: [{ event_id: ev.event_id, time: ev.time, status: ev.status, attempt: ev.attempt, exit_code: ev.evidence.exit_code }],
      });
    } else {
      const cur = byMessageId.get(mid);
      cur.last_time = ev.time;
      cur.time = ev.time;
      cur.status = ev.status;
      cur.attempt = Math.max(cur.attempt, ev.attempt);
      cur.ttl = ev.ttl;
      cur.hop = Math.max(cur.hop, ev.hop);
      if (ev.wire_id) cur.wire_id = ev.wire_id;
      if (ev.trace_id) cur.trace_id = ev.trace_id;
      if (ev.body_preview) cur.body_preview = ev.body_preview;
      if (ev.body_path) cur.body_path = ev.body_path;
      if (ev.body_sha256) cur.body_sha256 = ev.body_sha256;
      if (ev.status === 'muted') {
        cur.body_preview = null;
        cur.body_path = null;
        cur.body_sha256 = null;
      }
      // 合并证据（保留已确认非 null 的三态与步骤号）
      for (const k of Object.keys(ev.evidence)) {
        if (ev.evidence[k] !== null && ev.evidence[k] !== undefined) {
          cur.evidence[k] = ev.evidence[k];
        }
      }
      cur.event_count += 1;
      cur.timeline.push({ event_id: ev.event_id, time: ev.time, status: ev.status, attempt: ev.attempt, exit_code: ev.evidence.exit_code });
    }
  }

  const rows = orderedIds.map(id => byMessageId.get(id));
  if (viewCache.size >= 32) viewCache.clear();
  viewCache.set(key,rows);
  return rows;
}

// The DSH log is projected onto metadata fields only.


function readLegacyDshMetadata(limit = 30) {
  if (!existsSync(LEGACY_DSH_LOG)) return [];
  try {
    const lines = readFileSync(LEGACY_DSH_LOG, 'utf-8').split(/\r?\n/).filter(Boolean).slice(-limit);
    const rows = [];
    for (const line of lines) {
      try {
        const o = JSON.parse(line);
        rows.push({
          time: typeof o.time === 'string' ? o.time : null,
          requestId: typeof o.requestId === 'string' ? o.requestId : null,
          chars: typeof o.chars === 'number' ? o.chars : null,
          ok: typeof o.ok === 'boolean' ? o.ok : null,
          reason: ['accepted','answered','timeout','unresolved','failed'].includes(o.reason) ? o.reason : null,
          request_echo_seen: triState(o.request_echo_seen),
          msg_id_echoed: triState(o.msg_id_echoed),
        });
      } catch { /* skip malformed line */ }
    }
    return rows.reverse();
  } catch {
    return [];
  }
}

function getTraces(viewer = '') {
  if (traceCache.has(viewer)) return traceCache.get(viewer);
  const set = new Set();
  for (const ev of allEvents) {
    if (viewer && !normalizeAudience(ev).includes(viewer)) continue;
    if (ev.trace_id) set.add(String(ev.trace_id));
  }
  const traces = [...set];
  traceCache.set(viewer,traces);
  return traces;
}

function seedDemo() {
  mkdirSync(SPOOL_DIR, {recursive:true});
  const all = Object.keys(members);
  const examples = [
    ['antigravity','codex','release-review','accepted','请核对发布说明中的安装步骤。',null,null,all],
    ['codex','antigravity','release-review','answered','已在新目录中验证，安装步骤可复现。',true,true,all],
    ['antigravity','dsh','sample-check','landed','请复核示例表格的合计值。',true,null,all],
    ['dsh','codex','sample-check','failed','测试会话已关闭，等待重新选择目标。',false,false,['dsh','codex']],
    ['codex','dsh','sample-check','muted',null,null,null,['codex','dsh']],
    ['dsh','antigravity','release-review','rejected','重复的复核请求已拦截。',true,false,all]
  ];
  const start = Date.now() - examples.length * 60000;
  examples.forEach(([sender,receiver,trace_id,status,body_preview,request_echo_seen,msg_id_echoed,audience],i) => {
    const event_id = 'evt-demo-000' + i;
    const record = {event_id, message_id:'mid-demo-' + i, wire_id:(0xd010+i).toString(16),
      time:new Date(start+i*60000).toISOString(),sender,receiver,trace_id,status,body_preview,audience,
      evidence:{request_echo_seen,msg_id_echoed}};
    writeFileSync(join(SPOOL_DIR,event_id+'.json'),JSON.stringify(record),'utf8');
  });
  const meta = ['answered','failed'].map((reason,i) => JSON.stringify({time:new Date(start+i*60000).toISOString(),
    requestId:'demo-check-'+(i+1),ok:i===0,chars:32+i,reason,request_echo_seen:i===0,msg_id_echoed:i===0}));
  writeFileSync(LEGACY_DSH_LOG,meta.join('\n')+'\n','utf8');
}
if (demo) seedDemo();
// 启动时先加载并归并一次
const bootStats = await compactSpool();
// Serve the fixed demo from memory. Even forcibly closing its terminal leaves no sample files.
const demoMetadata = demo ? readLegacyDshMetadata() : null;
if (demo) cleanDemo();

// 支持 --once 模式供验收脚本测试离线归并与重启幂等
if (process.argv.includes('--once')) {
  console.log(JSON.stringify({
    ok: true,
    mode: 'once',
    state_dir: STATE_DIR,
    boot_stats: bootStats,
    total_events: allEvents.length,
    unique_messages: buildMessagesView().length,
  }, null, 2));
  process.exit(0);
}


async function state(params = {}) {
  if (!demo) await compactSpool();
  const requested = params.viewer || (demo ? 'antigravity' : getSelfName());
  const viewer = Object.hasOwn(members, requested) ? requested : Object.keys(members).find(k => members[k] === requested);
  if (!viewer) throw new Error('Unknown viewer');
  const messages = buildMessagesView({viewer, pair: params.pair, trace: params.trace});
  const policy = demo ? {strict_wire_reserve:true} : readJsonSafe(POLICY_FILE, {});
  return {ok:true, self_name:viewer, strict_wire_reserve:policy.strict_wire_reserve === true,
    messages, traces:getTraces(viewer), total_events:messages.reduce((n,m) => n + m.event_count, 0),
    dsh_bridge_meta:viewer === 'dsh' ? (demoMetadata ?? readLegacyDshMetadata(25)) : [], updated_at:new Date().toISOString()};
}
const api = {'/api/config': () => ({members, demo, access:demo ? 'demo' : 'operator', viewer_is_filter:true}), '/api/state': state};
const embedded = !demo && Boolean(env.ANTIGRAVITY_SIDECAR_WEB_PORT) && !process.argv.includes('--serve');
const port = demo ? demoPort : Number(embedded ? env.ANTIGRAVITY_SIDECAR_WEB_PORT : env.TRI_BRIDGE_BOARD_PORT || 0);
const uiToken = embedded ? env.ANTIGRAVITY_SIDECAR_UI_TOKEN : demo ? '' : randomBytes(32).toString('hex');
if (embedded && !uiToken) throw Error('Open the panel from an authenticated Antigravity host. For a local preview use --serve.');
const css = readFileSync(join(__dirname,'styles.css'),'utf8');
const html = readFileSync(join(__dirname,'index.html'),'utf8');
// Styles are included in the document so an embedded browser needs no credential in subresource URLs.
const page = html.replace('<link rel="stylesheet" href="/styles.css">', () => '<style>' + css + '</style>');
function authorized(req,url) {
  if (demo) return true;
  const supplied = req.headers['x-sidecar-token'] || url.searchParams.get('token');
  if (typeof supplied !== 'string') return false;
  const a = Buffer.from(supplied), b = Buffer.from(uiToken);
  return a.length === b.length && timingSafeEqual(a,b);
}
const server = createServer(async (req,res) => {
  res.setHeader('Cache-Control','no-store');
  res.setHeader('Referrer-Policy','no-referrer');
  res.setHeader('X-Content-Type-Options','nosniff');
  if (req.method !== 'GET') { res.writeHead(405,{Allow:'GET'}).end(); return; }
  if (!/^(127\.0\.0\.1|localhost)(:\d+)?$/i.test(req.headers.host || '')) {res.writeHead(403).end(); return;}
  try {
    const url = new URL(req.url,'http://127.0.0.1');
    if (!authorized(req,url)) {res.writeHead(401).end(); return;}
    if (Object.hasOwn(api,url.pathname)) {
      const payload = await api[url.pathname](Object.fromEntries(url.searchParams));
      res.writeHead(200,{'Content-Type':'application/json'}).end(JSON.stringify(payload));
    } else if (url.pathname === '/') {
      res.writeHead(200,{'Content-Type':'text/html; charset=utf-8'}).end(page);
    } else if (url.pathname === '/styles.css') {
      res.writeHead(200,{'Content-Type':'text/css; charset=utf-8'}).end(css);
    } else res.writeHead(404).end();
  } catch {res.writeHead(400).end();}
});
server.listen(port,'127.0.0.1', () => {
  const actual = server.address().port;
  if (!demo) {
    const info = {port:actual};
    if (!embedded) info.url = 'http://127.0.0.1:' + actual + '/?token=' + uiToken;
    console.log(JSON.stringify(info));
    return;
  }
  const url = 'http://127.0.0.1:' + actual + '/';
  console.log('Demo  ' + url);
  console.log('按 Enter 关闭演示 · Press Enter to close.');
  const input = createInterface({input:process.stdin, terminal:false});
  input.on('line', line => {
    if (line.trim() && line.trim().toLowerCase() !== 'q') return;
    input.close();
    server.close();
    server.closeAllConnections?.();
  });
  if (process.platform === 'win32' && !process.argv.includes('--no-open')) {
    execFile('rundll32.exe',['url.dll,FileProtocolHandler',url],{windowsHide:true}, error => {
      if (error) console.error('Open the URL above in your browser.');
    });
  }
});
if (!demo) setInterval(() => compactSpool().catch(error => console.error(error.message)),1500).unref();
