import { readFile, stat } from 'node:fs/promises'
import { homedir } from 'node:os'
import { join } from 'node:path'

export function createRouter(ctx, requests, clock = Date.now) {
  const windows = new Map()
  const cache = new Map()
  let seen = false
  let auditStamp
  let auditIds = new Set()

  async function catalog(settings, existing) {
    const { items } = existing ?? await ctx.sessionController.list({}, AbortSignal.timeout(10000))
    const path = settings.workspaceFile ?? join(homedir(), '.dsh', 'storages', 'workspace.json')
    let archived
    try {
      const raw = await readFile(path, 'utf8')
      archived = JSON.parse(raw.replace(/^\uFEFF/, '')).global?.archivedSessionIds
      if (!Array.isArray(archived) || archived.some(id => typeof id !== 'string')) {
        throw Error('expected global.archivedSessionIds to be a list of session IDs')
      }
    } catch (cause) {
      throw Error('archive list unavailable: ' + path + ' (' + cause.message + ')', { cause })
    }
    return { items, archived: new Set(archived) }
  }
  function valid(item, archived) {
    return item && !item.parentSessionId && item.origin !== 'subagent' && !archived.has(item.sessionId)
  }
  async function report(body, settings) {
    const { windowId, seq, sessionId, reason, focused, isSubagent } = body
    if (typeof windowId !== 'string' || !windowId || windowId.length > 128 || !Number.isSafeInteger(seq) || seq < 0 ||
        (sessionId !== null && typeof sessionId !== 'string') || typeof focused !== 'boolean' ||
        !['init','switch','focus','blur','heartbeat'].includes(reason)) throw Error('invalid focus report')
    const action = !['heartbeat','blur'].includes(reason)
    const list = action && !isSubagent && sessionId ? await catalog(settings) : null
    const now = clock()
    for (const [id, record] of windows) {
      if (now-record.lastHeartbeatAt > 45000) windows.delete(id)
    }
    if (!windows.has(windowId) && !action) return { ok: true, needsInit: true }
    const row = windows.get(windowId) ?? { activatedAt: null, sessionId: null }
    if (seq <= row.seq) return { ok: true, ignored: 'stale-seq' }
    Object.assign(row, { windowId, seq, lastHeartbeatAt: now, focused })
    if (action) {
      const item = list?.items.find(x => x.sessionId === sessionId)
      const usable = Boolean(item && valid(item, list.archived))
      if (!usable || row.sessionId !== sessionId || reason === 'focus' || row.activatedAt === null) row.activatedAt = now
      Object.assign(row, { usable, sessionId: usable ? sessionId : null,
        unusableReason: usable ? null : isSubagent ? 'subagent' : !sessionId ? 'cleared' : list?.archived.has(sessionId) ? 'archived' : 'invalid' })
    }
    seen = true
    windows.set(windowId, row)
    return { ok: true, ...row, receivedAt: now }
  }
  async function bridgeIds(file) {
    if (file) {
      const info = await stat(file).catch(e => { if (e.code !== 'ENOENT') throw e })
      const stamp = [file, info?.size, info?.mtimeMs].join('|')
      if (stamp !== auditStamp) {
        const ids = new Set()
        for (const line of (info ? await readFile(file, 'utf8') : '').split(/\r?\n/)) {
          if (line.trim()) { const row = JSON.parse(line); ids.add(row.requestId) }
        }
        auditIds = ids
        auditStamp = stamp
        cache.clear()
      }
    }
    return new Set([...auditIds, ...requests.keys()])
  }
  async function scan(item, excluded) {
    const cached = cache.get(item.sessionId)
    if (cached?.stamp === item.updatedAt && !excluded.has(cached.rpcId)) return cached
    let beforeSeq, count = 0
    for (let pageIndex = 0; pageIndex < 10; pageIndex++) {
      const page = await ctx.sessionController.events({ address: { kind: 'session', sessionId: item.sessionId },
        beforeSeq, maxMessages: 200 }, AbortSignal.timeout(10000))
      const events = page.records.filter(r => r.type === 'event').map(r => r.event).sort((a,b) => b.seq-a.seq)
      for (const ev of events) {
        if (++count > 2000) return { truncated: true }
        const s = ev.data?.source
        if (ev.type === 'user/message' && s?.kind === 'user' && s.clientTimeZone && typeof s.rpcId === 'string' &&
            s.rpcId && !s.rpcId.startsWith('tri-') && !s.rpcId.startsWith('gpt-') && !excluded.has(s.rpcId)) {
          if (!Number.isFinite(ev.time)) return { truncated: true }
          const hit = { stamp: item.updatedAt, time: ev.time, seq: ev.seq, rpcId: s.rpcId }
          cache.set(item.sessionId, hit)
          return hit
        }
      }
      if (!page.hasMore) { const miss = { stamp: item.updatedAt }; cache.set(item.sessionId, miss); return miss }
      const next = events.at(-1)?.seq
      if (!Number.isFinite(next) || next >= beforeSeq || count >= 2000) break
      beforeSeq = next
    }
    return { truncated: true }
  }
  async function decide(settings, list = null) {
    list ??= await catalog(settings)
    const now = clock()
    const pool = list.items.filter(i => valid(i,list.archived)).sort((a,b) => b.updatedAt-a.updatedAt)
    const live = [...windows.values()].filter(w => now-w.lastHeartbeatAt <= 45000 && w.activatedAt !== null)
      .sort((a,b) => b.activatedAt-a.activatedAt)
    const [w] = live
    const eligibleIds = new Set(pool.map(item => item.sessionId))
    const selected = pool.find(item => item.sessionId === w?.sessionId)
    const ambiguous = Boolean(selected && live.some(other =>
      other.sessionId !== selected.sessionId && eligibleIds.has(other.sessionId) &&
      w.activatedAt - other.activatedAt <= 2000))
    const uiFocus = { activeSessionId: selected?.sessionId ?? null, windowId: w?.windowId ?? null, blank: !!selected?.blank,
      focused: !!w?.focused, stale: !w, ageMs: w ? now-w.lastHeartbeatAt : null, activatedAt: w?.activatedAt ?? null,
      activeWindowCount: live.length, ambiguous, ui_focus_seen_since_boot: seen }
    const lastHumanSession = { sessionId: null, lastHumanAt: null, lastHumanSeq: null, ageMinutes: null, scannedCount: 0, truncatedSessions: [], tiedSessionIds: [] }
    let hit = selected && !ambiguous && !(selected.blank && settings.autoBlankPolicy === 'fallback') ? selected : null
    let source = hit?.blank ? 'ui-focus-blank' : 'ui-focus'
    let reason = 'matched_ui_focus'
    const times = new Map()
    if (!hit) {
      const excluded = await bridgeIds(settings.auditFile)
      let best = -Infinity, winners = []
      const truncated = []
      for (const item of pool) {
        if (item.blank) continue
        if (item.updatedAt < best) break
        let match
        try { match = await scan(item, excluded) }
        catch { match = { truncated: true } }
        lastHumanSession.scannedCount++
        if (match.truncated) truncated.push(item)
        if (match.time === undefined) continue
        times.set(item.sessionId,match.time)
        if (match.time > best) { winners = []; best = match.time; lastHumanSession.lastHumanSeq = match.seq }
        if (match.time === best) winners.push(item)
      }
      lastHumanSession.truncatedSessions = truncated.map(i=>i.sessionId)
      if (winners.length > 1) lastHumanSession.tiedSessionIds = winners.map(i=>i.sessionId)
      source = 'unresolved'
      if (truncated.some(i => i.updatedAt >= best)) reason = 'dsh_auto_target_truncated'
      else if (winners.length > 1) reason = 'dsh_auto_target_ambiguous'
      else if (!winners.length) reason = 'dsh_auto_target_unresolved'
      else {
        Object.assign(lastHumanSession,{ sessionId: winners[0].sessionId,lastHumanAt: best,ageMinutes: (now-best)/60000 })
        if (settings.autoMaxIdleHours > 0 && now-best > settings.autoMaxIdleHours*3600000) reason = 'dsh_auto_target_stale'
        else { hit=winners[0]; source='last-human'; reason='matched_last_human' }
      }
    }
    return { uiFocus,lastHumanSession,autoTarget: { sessionId: hit?.sessionId ?? null, source,reason,blank: !!hit?.blank,
      running: !!hit?.running,ui_focus_seen_since_boot: seen,
      decisionChain: ['ui_focus_seen_since_boot: '+seen, 'ui_focus: '+(ambiguous?'ambiguous':w?.unusableReason??selected?.sessionId??'unavailable'),reason],
      candidates: pool.slice(0,3).map(({sessionId,updatedAt,running,blank,cwd})=>({sessionId,updatedAt,running,blank,cwd,lastHumanAt:times.get(sessionId)??null})) } }
  }
  return { report, decide, catalog, valid }
}
