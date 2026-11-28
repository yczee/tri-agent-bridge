window.__ModuleLoader__.load({
  id: 'dsh-tri-bridge',
  factory() {
    return { inject: ['sessions'], apply(ctx) {
      ctx.effect(() => {
        const windowId = crypto.randomUUID()
        const store = ctx.sessions.list
        let seq = 0, last, disposed = false, pending = Promise.resolve()
        function report(reason) {
          const config = globalThis.__DSH_TRI_FOCUS__
          if (disposed || !config?.key || !config?.path) return
          const snapshot = store.getSnapshot()
          if (snapshot.phase === 'pending') return
          const main = Object.values(snapshot.byId).filter(item => item.retainedBy?.mainView > 0)
          const sessionId = main.length === 1 ? main[0].id : null
          const isSubagent = main.length === 1 && (main[0].origin === 'subagent' || !!(main[0].parentId || main[0].parentSessionId))
          const selection = JSON.stringify([sessionId,isSubagent])
          if (reason === 'switch' && selection === last) return
          const effectiveReason = last === undefined ? 'init' : selection !== last ? 'switch' : reason
          last = selection
          const headers = { 'content-type': 'application/json', 'x-tri-bridge-focus-key': config.key }
          const body = { windowId,seq: ++seq,sessionId,isSubagent,reason: effectiveReason,focused: document.hasFocus(),clientTs: Date.now() }
          pending = pending.then(() => disposed ? undefined : fetch(config.path+'/ui-focus',{method:'POST',headers,body:JSON.stringify(body)})
            .then(async r => {
              if (!r.ok || (await r.json()).needsInit) last = undefined
            }))
            .catch(() => { last = undefined })
        }
        const focus = () => report('focus'), blur = () => report('blur')
        const off = store.subscribe(() => report('switch'))
        window.addEventListener('focus',focus)
        window.addEventListener('blur',blur)
        report('init')
        const timer = setInterval(() => report('heartbeat'),15000)
        return () => { disposed=true; clearInterval(timer); off(); window.removeEventListener('focus',focus); window.removeEventListener('blur',blur) }
      })
    } }
  }
})
