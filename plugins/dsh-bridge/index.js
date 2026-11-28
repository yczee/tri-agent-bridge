/** Authenticated loopback adapter for external collaboration messages. */
import { appendFile, mkdir, readFile, rename, unlink, writeFile } from 'node:fs/promises'

import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import { randomBytes, timingSafeEqual } from 'node:crypto'
import { createRouter } from './auto-target.js'

const bridgeHome = process.env.TRI_BRIDGE_DSH_DIR || join(homedir(), '.tri-agent-bridge', 'dsh')
const DEFAULTS = {
  defaultTargetMode: 'auto',
  autoBlankPolicy: 'focus',
  autoMaxIdleHours: 0,
  routePath: '/tri-bridge',
  sessionId: '',
  token: process.env.TRI_BRIDGE_TOKEN || '',
  configFile: '',
  urlFile: join(bridgeHome, 'bridge.url'),
  auditFile: join(bridgeHome, 'bridge.log.jsonl'),
  waitMs: 300_000,

}

const MAX_BODY_BYTES = 1_000_000
const MIN_WAIT_MS = 1_000
const MAX_WAIT_MS = 3_600_000
const POLL_MS = 400
const ADMIT_GRACE_MS = 20_000

/** v2：投递与取答分离。requestId -> 记录，用于 /answer 对账。 */
// build v2.2 — 2026-11-20T15:28 (answer token gate + request-echo gate)
const REQUEST_TTL_MS = 30 * 60_000
const REQUEST_LIMIT = 200
const AWAIT_CAP_MS = 60_000

function pruneRequests(requests, now = Date.now()) {
  for (const [id, entry] of requests) {
    if (now - entry.createdAt > REQUEST_TTL_MS) requests.delete(id)
  }
  while (requests.size > REQUEST_LIMIT) {
    const oldest = requests.keys().next().value
    requests.delete(oldest)
  }
}

function newMsgId() {
  return randomBytes(2).toString('hex')
}

/** 正文里已有 [msg-xxxx] 就沿用，不重复插入。 */
function pickMsgId(text, requested) {
  const found = text.match(/\[msg-([0-9a-f]{4})\]/i)
  if (found) return found[1].toLowerCase()
  if (typeof requested === 'string' && /^[0-9a-f]{4}$/i.test(requested)) return requested.toLowerCase()
  return newMsgId()
}

function injectMsgId(text, msgId, enabled) {
  if (!enabled) return text
  if (/\[msg-[0-9a-f]{4}\]/i.test(text)) return text
  return `[msg-${msgId}] ${text}`
}

async function call(ctx, settings, body, router) {
  const rawText = typeof body?.text === 'string' ? body.text.trim() : ''
  if (rawText === '') throw new Error('body.text must be a non-empty string')
  if (rawText.length > 200_000) throw new Error('body.text is longer than 200000 characters')

  const started = Date.now()
  const automatic = body.sessionId === 'auto' || (!body.sessionId && settings.defaultTargetMode !== 'configured')
  let target, routeSource, details
  if (automatic) {
    const { autoTarget } = await router.decide(settings)
    if (!autoTarget.sessionId) return { ok: false, status: 'unresolved', reason: autoTarget.reason, autoTarget }
    target = autoTarget.sessionId
    routeSource = autoTarget.source
    details = autoTarget
  } else {
    const list = await router.catalog(settings)
    if (body.targetMode === 'pinned' && !list.items.some(item => item.sessionId === body.sessionId)) {
      return { ok:false, status:'unresolved', reason:'dsh_pinned_invalid', autoTarget:{candidates:[],decisionChain:['pin unavailable']} }
    }
    const wanted = body.sessionId || settings.sessionId
    if (typeof wanted !== 'string' || !wanted) {
      return { ok: false, status: 'bad-request', error: 'missing target session ID' }
    }
    details = resolveSession(list.items.filter(item => router.valid(item, list.archived)), wanted)
    if (!details) return {ok:false,status:'unresolved',reason:'Target must be a visible, unarchived main DSH session.'}
    target = details.sessionId
    routeSource = body.sessionId ? 'explicit' : 'configured'
  }
  const sessionId = target
  const agent = ctx.agents.get(sessionId)
  if (typeof agent?.followup !== 'function')
    return {ok:false,status:'unresolved',reason:'Open the target main DSH chat and start its agent, then retry.'}
  const routing = { routeSource, blank: !!details.blank, running: !!details.running, decisionChain: details.decisionChain }
  const waitMs = clampWait(body?.waitMs ?? settings.waitMs)
  const awaitReply = body?.awaitReply === true
  const msgId = pickMsgId(rawText, body?.msgId)
  const text = injectMsgId(rawText, msgId, body?.injectMsgId !== false)

  const before = await ctx.sessionController.state({ sessionId }, stateSignal())
  const cursor = before.cursor
  const requestId = 'tri-' + randomBytes(16).toString('hex')

  const entry = {
    requestId,
    sessionId,
    cursor,
    msgId,
    createdAt: started,
    status: 'pending',
    answer: null,
    echoSeen: null,
    doneAt: null,
  }
  router.requests.set(requestId, entry)
  pruneRequests(router.requests)

  let deliveredBy
  try { deliveredBy = await deliver(agent, requestId, text) }
  catch (error) { router.requests.delete(requestId); throw error }

  if (!awaitReply) {
    await audit(settings, { time: new Date().toISOString(), requestId, sessionId, chars: text.length, ok: true, reason: 'accepted' })
    return {
      ok: true,
      status: 'accepted',
      ...routing,
      requestId,
      msg_id: msgId,
      text,
      sessionId,
      cursor,
      delivery: deliveredBy,
      elapsedMs: Date.now() - started,
    }
  }

  // 显式要求"发送并等待"：上限 60 秒，超时不假装成功，记录仍留在表里供 /answer 继续取
  const cappedWait = Math.min(waitMs, AWAIT_CAP_MS)
  const settled = await waitForSettle(ctx, sessionId, cursor, cappedWait, requestId)
  const got = await collectAnswer(ctx, sessionId, cursor, settled.settled, requestId)
  entry.echoSeen = got.echoSeen ?? null
  if (settled.settled && got.echoSeen) {
    entry.status = got.status
    entry.answer = got.answer
    entry.doneAt = Date.now()
  }

  const finalStatus = !settled.settled ? 'timeout' : (got.echoSeen ? got.status : 'no-request-echo')
  const payload = {
    ok: finalStatus === 'answered',
    status: finalStatus,
    ...routing,
    requestId,
    msg_id: msgId,
    text,
    sessionId,
    answer: got.answer,
    settled: settled.settled,
    requestEcho: settled.echo ?? null,
    request_echo_seen: got.echoSeen ?? null,
    delivery: deliveredBy,
    elapsedMs: Date.now() - started,
    cursorBefore: cursor,
  }
  await audit(settings, {
    time: new Date().toISOString(),
    requestId,
    sessionId,
    chars: text.length,
    ok: payload.ok,
    reason: payload.status,
  })
  return payload
}

/** 在事件里找本次 requestId 的回显（durable user/message 的 source.rpcId）。 */
function findRequestEcho(events, requestId) {
  if (!requestId) return null
  const match = events.find(ev => ev.type === 'user/message' &&
    ev.data?.source?.kind === 'dsh-tri-bridge' && ev.data.source.rpcId === requestId)
  return match?.seq ?? null
}


/**
 * 从 cursor 之后取回答。完成闸门必须同时满足：轮次已静默 + 能看到本次 requestId 的 durable 回显；
 * 只靠游标和 running=false 会把后续轮次的回复错记到旧请求上。
 */
async function collectAnswer(ctx, sessionId, cursor, settled, requestId) {
  const page = await ctx.sessionController.events(
    { address: { kind: 'session', sessionId }, maxMessages: 200 },
    stateSignal(),
  )
  const records = page?.records ?? []
  const events = records
    .filter((record) => record?.type === 'event' && record.event?.seq > cursor)
    .map((record) => record.event)
  const anchor = findRequestEcho(events, requestId)
  const afterAnchor = anchor === null ? events : events.filter((event) => (event.seq ?? 0) > anchor)
  const nextInput = afterAnchor.findIndex(ev => ev.type === 'user/message')
  const turn = nextInput < 0 ? afterAnchor : afterAnchor.slice(0,nextInput)
  const assistants = turn.filter((event) => isAssistantText(event.type))
  const answer = assistantText(assistants.at(-1)?.data)
  const echoSeen = anchor !== null
  if (!settled) return { status: 'pending', answer: null, events, echoSeen, anchor }
  if (!echoSeen) return { status: 'pending', answer: null, events, echoSeen, anchor, note: 'no-request-echo' }
  if (answer === '') return { status: 'no-assistant-text', answer: '', events, echoSeen, anchor }
  return { status: 'answered', answer, events, echoSeen, anchor }
}

function answerPayload(entry, answeredAt) {
  const echoed = entry.answer
    ? entry.answer.includes(`msg-${entry.msgId}`)
    : null
  return {
    ok: true,
    status: entry.status,
    requestId: entry.requestId,
    cursorBefore: entry.cursor,
    sessionId: entry.sessionId,
    msg_id: entry.msgId,
    msg_id_echoed: echoed,
    request_echo_seen: entry.echoSeen ?? null,
    answer: entry.status === 'answered' ? entry.answer : null,
    settled: entry.status === 'answered' || entry.status === 'no-assistant-text',
    doneAt: entry.doneAt,
    elapsedMs: entry.doneAt ? entry.doneAt - entry.createdAt : (answeredAt ?? Date.now()) - entry.createdAt,
  }
}

async function answer(ctx, settings, requestId, requests) {
  pruneRequests(requests)
  const entry = requests.get(requestId)
  if (entry === undefined) {
    return { ok: false, status: 'unknown', requestId, note: '服务重启或记录已过期' }
  }
  if (entry.status === 'answered' || entry.status === 'no-assistant-text') {
    return answerPayload(entry)
  }
  const state = await ctx.sessionController.state({ sessionId: entry.sessionId }, stateSignal())
  const queueIdle = (state.queue?.length ?? 0) === 0
  const settled = !state.running && queueIdle && state.cursor > entry.cursor
  const got = await collectAnswer(ctx, entry.sessionId, entry.cursor, settled, requestId)
  entry.echoSeen = got.echoSeen ?? null
  if (settled && got.echoSeen) {
    entry.status = got.status
    entry.answer = got.answer
    entry.doneAt = Date.now()
  }
  return answerPayload(entry)
}

/** Last URL this process published, so the file is rewritten only when the port changes. */
const publishedUrls = new Map()

export const inject = ['webServer', 'sessionController', 'agents']

export function apply(ctx, config = {}) {
  const options = { ...DEFAULTS, ...(config ?? {}) }
  if (!/^\/(?:[\w-]+\/)*[\w-]+$/.test(options.routePath)) throw Error('Invalid routePath')
  ctx.logger?.info?.(`tri-bridge: serving ${options.routePath} on the profile web server`)

  const requests = new Map()
  const router = {...createRouter(ctx,requests), requests}
  // Structured index injections carry the admitted peer; raw HTML taps do not.
  const focus = { key: randomBytes(32).toString('hex'), injected: false }
  if (typeof ctx.on === 'function') {
    ctx.on('webserver/index-inject', (table, peer) => {
      if (peer?.principal?.kind === 'owner') {
        table.push({kind:'global', name:'__DSH_TRI_FOCUS__', value:{key:focus.key, path:options.routePath}})
        focus.injected = true
      }
    })
  }
  ctx.effect(() => ctx.webServer.register({
    kind: 'prefix',
    path: options.routePath,
    handler: (req, res) => dispatch(ctx, options, req, res, router, focus),
  }))
  // The listener may bind after plugins load. Publish discovery even before the first request.
  ctx.effect(() => {
    void publishUrl(ctx, options)
    const timer = setInterval(() => { void publishUrl(ctx,options) }, 2000)
    timer.unref()
    return () => clearInterval(timer)
  })
}

/**
 * Publish the call URL this Host actually serves.
 *
 * The profile web server binds an OS-assigned port that changes on every launch,
 * so a client with a hard-coded port breaks after a restart. The file is the
 * discovery handshake: the client reads it, and a stale file is corrected by the
 * first request that reaches the bridge.
 */
async function publishUrl(ctx, settings) {
  if (!settings.urlFile) return
  try {
    const origin = new URL(ctx.webServer.getOrigin())
    if (!['127.0.0.1','localhost','[::1]'].includes(origin.hostname) || !origin.port) return
    const url = origin.origin + settings.routePath + '/call' 
    if (url === publishedUrls.get(settings.urlFile)) return
    await mkdir(dirname(settings.urlFile),{recursive:true})
    const temp = settings.urlFile + '.' + randomBytes(12).toString('hex') + '.tmp'
    await writeFile(temp,url+'\n',{flag:'wx', mode:0o600})
    try { await rename(temp,settings.urlFile) } finally { await unlink(temp).catch(() => {}) }
    publishedUrls.set(settings.urlFile,url)
  } catch {
    /* the listener may not be bound yet; the next request retries */
  }
}

async function dispatch(ctx, options, req, res, router, focus) {
  try {
    if (!isLoopback(req.socket?.remoteAddress)) return send(res, 403, { ok: false, error: 'loopback clients only' })

    const url = new URL(req.url ?? '/', 'http://localhost')
    if (req.headers.origin && req.headers.origin !== ctx.webServer.getOrigin())
      return send(res,403,{ok:false,error:'Origin mismatch'})
    const base = options.routePath
    const settings = await loadSettings(options)
    void publishUrl(ctx, settings)

    if (url.pathname !== base+'/ui-focus' && !tokenAccepted(req,settings)) return send(res,401,{ok:false,status:'unauthorized'})
    if (req.method === 'GET' && url.pathname === `${base}/info`) return send(res, 200, await info(ctx, settings, router, url))
    if (req.method === 'GET' && url.pathname === `${base}/answer`) {
      // requestId 查询同样受 token 保护，避免成为免授权的入口。
      if (!tokenAccepted(req, settings)) return send(res, 401, { ok: false, status: 'unauthorized', error: 'missing or wrong bridge token' })
      const requestId = url.searchParams.get('requestId') ?? ''
      if (requestId === '') return send(res, 400, { ok: false, status: 'bad-request', error: 'requestId is required' })
      return send(res, 200, await answer(ctx, settings, requestId, router.requests))
    }
    if (req.method !== 'POST') {
      res.setHeader('allow', 'GET, POST')
      return send(res, 405, { ok: false, error: 'method not allowed' })
    }
    if (url.pathname === base+'/ui-focus') {
      const allowedKey = focus.injected && req.headers['x-tri-bridge-focus-key'] === focus.key
      const allowedToken = settings.token && tokenAccepted(req,settings)
      if (!allowedKey && !allowedToken) return send(res,401,{ok:false,status:'unauthorized'})
      try { return send(res,200,await router.report(await readJson(req,4096),settings)) }
      catch (error) { return send(res,400,{ok:false,error:error.message}) }
    }
    if (!tokenAccepted(req, settings)) return send(res, 401, { ok: false, error: 'missing or wrong bridge token' })
    if (url.pathname !== `${base}/call`) return send(res, 404, { ok: false, error: 'not found' })

    const body = await readJson(req)
    const result = await call(ctx, settings, body, router)
    const status = { unresolved: 409, 'bad-request': 400, 'not-found': 404 }[result.status] ?? 200
    return send(res, status, result)
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error)
    if (!res.headersSent) send(res, 500, { ok: false, error: message })
    else res.destroy()
  }
}

async function info(ctx, settings, router, url) {
  const listed = await ctx.sessionController.list({}, stateSignal())
  const catalog = await router.catalog(settings,listed)
  const checked = url.searchParams.get("checkSessionId")
  const items = catalog.items.filter(item => router.valid(item,catalog.archived)).map((item) => ({
    sessionId: item.sessionId,
    running: item.running,
    updatedAt: item.updatedAt,
    cwd: item.cwd ?? null,
    parentSessionId: item.parentSessionId ?? null,
  }))
  return {
    ok: true,
    version: 2,
    routePath: settings.routePath,
    configuredSessionId: settings.sessionId || null,
    resolvedSessionId: items.find((item) => item.sessionId === settings.sessionId)?.sessionId ?? null,
    pending_requests: router.requests.size,
    capabilities: ['awaitReply','answer','msg_id','auto_target','ui_focus','last_human_user'],
    defaultTargetMode: settings.defaultTargetMode,
    autoBlankPolicy: settings.autoBlankPolicy,
    ...(checked ? {checkedSession: {sessionId: checked, exists: items.some(i => i.sessionId === checked)}} : {}),
    ...(url.searchParams.has('capabilitiesOnly') ? {} : await router.decide(settings,catalog)),
    sessions: items.slice(0, 40),
  }
}

function isAssistantText(type) {
  return type === 'assistant/message' || type === 'assistant/message/end'
}

/** Collect `type: 'text'` blocks from an assistant event payload of any nesting. */
function assistantText(data, depth = 0) {
  if (data === null || data === undefined || depth > 12) return ''
  if (typeof data === 'string') return data
  if (Array.isArray(data)) return data.map((item) => assistantText(item, depth + 1)).filter(Boolean).join('\n\n')
  if (typeof data !== 'object') return ''
  if (data.type === 'text' && typeof data.text === 'string') return data.text
  const parts = []
  if (data.content !== undefined) parts.push(assistantText(data.content, depth + 1))
  if (data.message !== undefined) parts.push(assistantText(data.message, depth + 1))
  if (data.parts !== undefined) parts.push(assistantText(data.parts, depth + 1))
  return parts.filter(Boolean).join('\n\n')
}

async function deliver(agent, requestId, text) {
  // The DSH Agent service accepts plugin-defined message sources on a live agent.
  await agent.followup({content:[{type:'text',text}], source:{kind:'dsh-tri-bridge',rpcId:requestId}})
  return 'external-plugin'
}

async function waitForSettle(ctx, sessionId, cursor, waitMs, requestId) {
  const deadline = Date.now() + waitMs
  let state = await ctx.sessionController.state({ sessionId }, stateSignal())
  let movedAt = 0
  let sawEcho = false
  let idleSince = 0
  while (Date.now() < deadline) {
    state = await ctx.sessionController.state({ sessionId }, stateSignal())
    if (state.cursor > cursor && movedAt === 0) movedAt = Date.now()
    const queueIdle = (state.queue?.length ?? 0) === 0
    if (!state.running && queueIdle && state.cursor > cursor) {
      if (idleSince === 0) idleSince = Date.now()
      if (!sawEcho) {
        const page = await ctx.sessionController.events(
          { address: { kind: 'session', sessionId }, maxMessages: 60 },
          stateSignal(),
        )
        sawEcho = findRequestEcho((page?.records ?? []).map(r => r.event).filter(Boolean),requestId) !== null
      }
      if (sawEcho) return { settled: true, echo: true, state }
      if (Date.now() - idleSince > 10_000) return { settled: true, echo: false, state }
    } else {
      idleSince = 0
    }
    if (movedAt === 0 && Date.now() > deadline - waitMs + ADMIT_GRACE_MS) {
      return { settled: false, echo: sawEcho, reason: 'prompt-not-admitted', state }
    }
    await sleep(POLL_MS)
  }
  return { settled: false, echo: sawEcho, reason: 'timeout', state }
}

function stateSignal() {
  return AbortSignal.timeout(20_000)
}

function resolveSession(items, wanted) {
  return items.find(row => row.sessionId === wanted)
}


function clampWait(value) {
  const number = Number(value)
  if (!Number.isFinite(number)) return DEFAULTS.waitMs
  return Math.min(MAX_WAIT_MS, Math.max(MIN_WAIT_MS, Math.floor(number)))
}

function tokenAccepted(req, settings) {
  if (!settings.token) return false
  const header = req.headers['x-tri-bridge-token']
  const value = Array.isArray(header) ? header[0] : header
  if (typeof value !== 'string' || typeof settings.token !== 'string') return false
  const expected = Buffer.from(settings.token), supplied = Buffer.from(value)
  return expected.length === supplied.length && timingSafeEqual(expected,supplied)
}

function isLoopback(address) {
  if (typeof address !== 'string') return false
  return address === '127.0.0.1'
    || address === '::1'
    || address === '::ffff:127.0.0.1'
    || address.startsWith('127.')
}

const settingsFileSeen = new Set()
async function loadSettings(options) {
  if (!options.configFile) return options
  try {
    const raw = await readFile(options.configFile, 'utf8')
    settingsFileSeen.add(options.configFile)
    const parsed = JSON.parse(raw.replace(/^\uFEFF/, ''))
    return { ...options, ...parsed, routePath:options.routePath, token:process.env.TRI_BRIDGE_TOKEN || parsed.token || options.token }
  } catch (error) {
    if (error.code === "ENOENT" && !settingsFileSeen.has(options.configFile)) return options
    throw error
  }
}

async function audit(settings, record) {
  const file = settings.auditFile
  if (!file) return
  try {
    await appendFile(file, `${JSON.stringify(record)}\n`, 'utf8')
  } catch {
    /* an audit failure must not fail the call */
  }
}

function readJson(req, limit = MAX_BODY_BYTES) {
  return new Promise((resolve, reject) => {
    const chunks = []
    let size = 0
    req.on('data', (chunk) => {
      size += chunk.length
      if (size > limit) {
        reject(new Error('request body is too large'))
        return
      }
      chunks.push(chunk)
    })
    req.on('end', () => {
      const text = Buffer.concat(chunks).toString('utf8').trim()
      if (text === '') return resolve({})
      try {
        resolve(JSON.parse(text))
      } catch (error) {
        reject(new Error(`invalid JSON body: ${error instanceof Error ? error.message : String(error)}`))
      }
    })
    req.on('error', reject)
  })
}

function send(res, status, payload) {
  const body = JSON.stringify(payload)
  res.writeHead(status, {
    'content-type': 'application/json; charset=utf-8',
    'cache-control': 'no-store',
    'content-length': Buffer.byteLength(body),
  })
  res.end(body)
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms))
}
