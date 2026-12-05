// One server-sent event stream for the whole page (GET /api/events): the
// session list, the held tool calls and the label on the Dock tile. The
// providers used to poll each of these on their own timers; while the stream
// is live they stop, and they poll again as soon as it drops.
//
// Read with fetch rather than EventSource, so the request carries the same
// auth as every other call: the app and the dev page patch fetch to add
// X-Local-Token, and the phone sends its login cookie. EventSource can send
// neither header, which would put the token in the URL.
//
// The stream says whether the page is visible. It reconnects when that
// changes, which also hands the page fresh snapshots the moment it is shown
// (the server sends every topic when a stream opens).

const STALE_MS = 40000       // the server sends a comment every 15 s
const CONNECT_MS = 10000     // the stream's headers come at once, before any data
const RETRY_FIRST_MS = 1000
const RETRY_MAX_MS = 30000

const topicListeners = new Map()   // topic -> Set(fn)
const statusListeners = new Set()
let status = 'down'                // 'live' from `hello` until the stream ends
let showHidden = false
let controller = null
let retryMs = RETRY_FIRST_MS
let retryTimer = null
let started = false

const hidden = () => typeof document !== 'undefined' && document.visibilityState === 'hidden'

// One SSE block (the text between two blank lines) as { event, data }, or null
// for a comment or a block without data. Exported for the tests.
export function parseBlock(block) {
  let event = 'message'
  const data = []
  for (const line of block.split(/\r?\n/)) {
    if (!line || line.startsWith(':')) continue
    const colon = line.indexOf(':')
    const field = colon < 0 ? line : line.slice(0, colon)
    let value = colon < 0 ? '' : line.slice(colon + 1)
    if (value.startsWith(' ')) value = value.slice(1)
    if (field === 'event') event = value
    else if (field === 'data') data.push(value)
  }
  return data.length ? { event, data: data.join('\n') } : null
}

// Splits a growing buffer into complete blocks; returns [blocks, rest].
export function splitBlocks(buffer) {
  const normal = buffer.replace(/\r\n/g, '\n')
  const parts = normal.split('\n\n')
  const rest = parts.pop()
  return [parts, rest]
}

function setStatus(next) {
  if (status === next) return
  status = next
  statusListeners.forEach(fn => { try { fn(next) } catch { /* a listener's bug is its own */ } })
}

function dispatch(event, payload) {
  const fns = topicListeners.get(event)
  if (!fns) return
  fns.forEach(fn => { try { fn(payload) } catch (e) { console.error('[events]', event, e) } })
}

function handle(block) {
  const msg = parseBlock(block)
  if (!msg) return
  let payload
  try { payload = JSON.parse(msg.data) } catch { return }
  if (msg.event === 'hello') {
    retryMs = RETRY_FIRST_MS
    setStatus('live')
  }
  dispatch(msg.event, payload)
}

async function connect() {
  clearTimeout(retryTimer)
  retryTimer = null
  const ctrl = new AbortController()
  controller = ctrl
  // No bytes for STALE_MS: the connection is dead without having said so
  // (a Mac waking from sleep, a phone back from the lock screen).
  let stale = null
  const armStale = (ms = STALE_MS) => {
    clearTimeout(stale)
    stale = setTimeout(() => ctrl.abort('stale'), ms)
  }
  const params = new URLSearchParams({ visible: hidden() ? 'false' : 'true' })
  if (showHidden) params.set('show_hidden', 'true')
  try {
    // Armed before the request too: a reconnect keeps the status 'live', so
    // a request that never answers would otherwise leave the polls asleep.
    armStale(CONNECT_MS)
    const res = await fetch(`/api/events?${params}`, {
      signal: ctrl.signal, cache: 'no-store', headers: { Accept: 'text/event-stream' },
    })
    if (!res.ok || !res.body) throw new Error(`events: HTTP ${res.status}`)
    const reader = res.body.getReader()
    const decoder = new TextDecoder()
    let buffer = ''
    armStale()
    for (;;) {
      const { value, done } = await reader.read()
      if (done) break
      armStale()
      buffer += decoder.decode(value, { stream: true })
      const [blocks, rest] = splitBlocks(buffer)
      buffer = rest
      blocks.forEach(handle)
    }
  } catch {
    // Aborted or failed; which one is decided below.
  }
  clearTimeout(stale)
  if (controller !== ctrl) return     // replaced by a reconnect on purpose
  controller = null
  setStatus('down')
  if (!started) return
  retryTimer = setTimeout(connect, retryMs)
  retryMs = Math.min(retryMs * 2, RETRY_MAX_MS)
}

// Open a new stream now, keeping the status: the old one is closed on
// purpose, and flipping to 'down' would start a round of fallback polls.
function reconnect() {
  if (!started) return
  const old = controller
  controller = null
  if (old) old.abort('reconnect')
  connect()
}

function onVisibility() {
  reconnect()
}

function start() {
  if (started || typeof window === 'undefined' || typeof fetch === 'undefined') return
  started = true
  document.addEventListener('visibilitychange', onVisibility)
  connect()
}

function stopIfUnused() {
  if (!started || topicListeners.size || statusListeners.size) return
  started = false
  document.removeEventListener('visibilitychange', onVisibility)
  clearTimeout(retryTimer)
  const old = controller
  controller = null
  if (old) old.abort('unused')
  setStatus('down')
}

// fn(payload) for each `topic` event. Returns the unsubscribe function.
export function subscribe(topic, fn) {
  if (!topicListeners.has(topic)) topicListeners.set(topic, new Set())
  topicListeners.get(topic).add(fn)
  start()
  return () => {
    const fns = topicListeners.get(topic)
    if (fns) {
      fns.delete(fn)
      if (!fns.size) topicListeners.delete(topic)
    }
    stopIfUnused()
  }
}

// fn('live' | 'down') now and on every change. Returns the unsubscribe function.
export function onStatus(fn) {
  statusListeners.add(fn)
  start()
  fn(status)
  return () => {
    statusListeners.delete(fn)
    stopIfUnused()
  }
}

export const streamLive = () => status === 'live'

// The list with or without the hidden titles; the stream reopens to switch.
export function setShowHidden(value) {
  if (showHidden === !!value) return
  showHidden = !!value
  reconnect()
}
