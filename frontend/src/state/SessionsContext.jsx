import React, { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react'

import * as api from '../api/sessions'
import * as settingsApi from '../api/settings'
import { HIDDEN_POLL_MS, pageHidden } from '../hooks/usePageVisible'
import * as events from './eventStream'

// The session list, kept in one place. Two views mounted at once must not
// mean two polls disagreeing about what is running, which is the whole reason
// this is a provider rather than a hook each view calls for itself.
//
// The server pushes the list over the event stream (./eventStream). The poll
// below runs only while that stream is down, and the first read at mount.
const SessionsContext = createContext(null)

export const useSessions = () => useContext(SessionsContext)

// Default poll intervals (ms). Overridden by settings if configured.
const DEFAULT_POLL_MS = 2000
// Backoff interval when all sessions are stable (idle/done, no recent jsonl change)
const BACKOFF_POLL_MS = 8000
// Sessions in these statuses count as "active" — keep fast polling
const ACTIVE_STATUSES = new Set(['thinking', 'running', 'awaiting-approval', 'starting'])

// How long a card stays flagged after its status changes to one that wants you.
const NOTIFY_MS = 5000
// How long an ended session stays hidden while it is still listed.
const KILL_HIDE_MS = 60000
// How long a dispatched ghost waits for its spawn to show up in the list.
const GHOST_WAIT_MS = 30000
// A single failed poll is usually a blip: the backend restarting after a code
// change, a slow tmux call, the Mac waking up. The banner waits until polls
// have failed for this long, so it only appears for a real outage.
const ERROR_BANNER_DELAY_MS = 8000

// Field-by-field equality of two session entries. Values are JSON from the
// list endpoint, so a nested array or object (delivery_notes, branch_point)
// is a fresh one on every poll and is compared by content.
function sameValue(a, b) {
  if (a === b) return true
  if (!a || !b || typeof a !== 'object' || typeof b !== 'object') return false
  if (Array.isArray(a) !== Array.isArray(b)) return false
  const ka = Object.keys(a)
  if (ka.length !== Object.keys(b).length) return false
  return ka.every(k => Object.prototype.hasOwnProperty.call(b, k) && sameValue(a[k], b[k]))
}

const sameSession = sameValue

export function SessionsProvider({ children }) {
  const [sessions, setSessions] = useState([])
  const [error, setError] = useState(null)
  // When polls started failing, and the timer that raises the banner if they
  // keep failing. Cleared by the next successful poll.
  const failingSince = useRef(0)
  const failMessage = useRef(null)
  const bannerTimer = useRef(null)
  const [loaded, setLoaded] = useState(false)  // true after first successful fetch
  const [notifiedIds, setNotifiedIds] = useState(new Set())
  const [ackedIds, setAckedIds] = useState(new Set())
  // Sessions asked to end. Held here so the card can go at once rather than
  // sitting there through a clean quit, which read as closing being broken.
  const [killing, setKilling] = useState(new Set())
  const killingSince = useRef(new Map())  // id -> when it was asked to end
  // Sessions deleted or dismissed from the UI: id -> when. Filtered out of
  // every poll until the server stops listing them, so a delete takes the row
  // away at once instead of after the backend's next scan.
  const removedSince = useRef(new Map())
  // Show hidden sessions (captain/bosun) — off by default
  const [showHidden, setShowHidden] = useState(false)
  const showHiddenRef = useRef(false)
  const prevStatuses = useRef({})
  const pollMs = useRef(DEFAULT_POLL_MS)

  // Load configured poll interval once
  useEffect(() => {
    settingsApi.getSettings().then(s => {
      const ms = s['poll-sessions-ms']
      if (ms && ms > 0) pollMs.current = ms
    }).catch(() => {})
  }, [])

  // Takes one list, from a poll or from the stream, into state. Returns the
  // sessions it kept.
  const applyList = useCallback((data) => {
    const now0 = Date.now()
    const listedIds = new Set((data.sessions || []).map(s => s.id))
    for (const [id, at] of removedSince.current) {
      if (!listedIds.has(id) || now0 - at > KILL_HIDE_MS) removedSince.current.delete(id)
    }
    const newSessions = (data.sessions || []).filter(s => !removedSince.current.has(s.id))
    setSessions(prev => {
      // Preserve ghost names: if a real session has "Untitled" as its name
      // but there is a ghost (optimistic or resolving) with the same cwd
      // dispatched recently, keep the ghost's task text until kiro-cli
      // writes a real title.  Ghosts stay alive until the real session has
      // a non-Untitled name, or until 90 s have elapsed, so the name does
      // not flash "Untitled" in the gap between ghost removal and the agent
      // writing a title.
      const ghosts = prev.filter(s => s._optimistic || s._resolving)
      const merged = newSessions.map(s => {
        if (s.title && s.title !== 'Untitled' && s.name && s.name !== 'Untitled') return s
        // Find a ghost for the same cwd dispatched in the last 90 seconds
        // A blank "+" chat has only a label, not task text worth keeping.
        const ghost = ghosts.find(g =>
          !g._blank && g.cwd && g.cwd === s.cwd &&
          Date.now() - new Date(g.updated_at).getTime() < 90000
        )
        if (ghost) return {
          ...s,
          name: (ghost.name && ghost.name !== 'Untitled') ? ghost.name : s.name,
          title: (s.title && s.title !== 'Untitled') ? s.title : ghost.title,
        }
        return s
      })
      // Drop ghosts that have been superseded by a real session with a title,
      // or that have aged past 90 s.
      const realIds = new Set(newSessions.map(s => s.id))
      const spawnOf = (g) => newSessions.find(s =>
        (g._spawnNonce && s.spawn_nonce === g._spawnNonce) || (g._spawnId && s.id === g._spawnId))
      const listed = (g) => !!spawnOf(g)
      const activeGhosts = ghosts.filter(g => {
        if (realIds.has(g.id)) return false          // nonce never becomes a real id
        const age = Date.now() - new Date(g.updated_at).getTime()
        if (age > 90000) return false
        // Keep a resolving ghost until its own spawn is listed with a proper
        // title. Matching any titled session in the same folder dropped it
        // on the first poll (older sessions there have titles), before the
        // spawn was listed, so the new card vanished and came back.
        if (g._resolving) {
          const real = g._spawnNonce || g._spawnId
            ? spawnOf(g)
            : newSessions.find(s => s.cwd === g.cwd)
          if (real && real.title && real.title !== 'Untitled') return false
        }
        return true
      })
      // Pure ghosts that are still _optimistic (server not yet replied) stay
      // at the front; resolved ghosts are invisible placeholders only.
      // A dispatched ghost stays visible until the list carries its spawn:
      // the list is served from a cache refreshed every few seconds, so the
      // first polls after dispatch often predate the `pending:` entry, and
      // dropping the ghost then made the card vanish and come back.
      const visibleGhosts = activeGhosts.filter(g => g._optimistic ||
        (g._spawnNonce && !listed(g) &&
          Date.now() - new Date(g.updated_at).getTime() < GHOST_WAIT_MS))
      // Keep the previous object for every session whose fields are all
      // unchanged, and the previous array when every entry is kept, so
      // DetailPanel and the cards keep stable identities and skip renders.
      // The old test compared only id, status, control, title and
      // updated_at, so a poll that changed nothing else was thrown away:
      // a session going stalled, a new summary, context_pct, gated,
      // sq_depth, last_message or jsonl_mtime waited for one of those five
      // to move, and a lone stall moves none of them.
      const prevById = new Map(prev.map(p => [p.id, p]))
      const next = [...visibleGhosts, ...merged].map(s => {
        const p = prevById.get(s.id)
        return p && sameSession(p, s) ? p : s
      })
      if (next.length === prev.length && next.every((s, i) => s === prev[i])) return prev
      return next
    })
    failingSince.current = 0
    clearTimeout(bannerTimer.current)
    bannerTimer.current = null
    setError(null)
    setLoaded(true)
    const newNotified = new Set()
    for (const s of newSessions) {
      const prev = prevStatuses.current[s.id]
      if (prev && prev !== s.status && (s.status === 'idle' || s.status === 'awaiting-approval')) {
        newNotified.add(s.id)
      }
    }
    if (newNotified.size > 0) {
      setNotifiedIds(prev => new Set([...prev, ...newNotified]))
      setTimeout(() => setNotifiedIds(prev => {
        const next = new Set(prev)
        newNotified.forEach(id => next.delete(id))
        return next
      }), NOTIFY_MS)
    }

    // Track statuses for next comparison
    const statusMap = {}
    for (const s of newSessions) statusMap[s.id] = s.status
    // Clear acked IDs for sessions no longer awaiting
    setAckedIds(prev => {
      const next = new Set(prev)
      for (const id of prev) {
        const s = newSessions.find(x => x.id === id)
        if (!s || s.status !== 'awaiting-approval') next.delete(id)
      }
      return next
    })
    prevStatuses.current = statusMap

    // Clear finished killing entries. A clean quit takes seconds, so the
    // session is still listed for a few polls after ×; clearing the flag as
    // soon as it was seen in the list made the card vanish, come back, and
    // vanish again. Keep it hidden until it is gone from the list, and give
    // up after a minute (the quit failed, or it was resumed on the same id).
    // An ended session stays listed as archived/done, which the Active view
    // already hides — so that counts as gone.
    const activeIds = new Set(newSessions
      .filter(s => s.control !== 'archived' && s.status !== 'done')
      .map(s => s.id))
    const now = Date.now()
    setKilling(prev => {
      if (prev.size === 0) return prev
      const next = new Set([...prev].filter(id =>
        activeIds.has(id) && now - (killingSince.current.get(id) || 0) < KILL_HIDE_MS))
      for (const id of prev) if (!next.has(id)) killingSince.current.delete(id)
      return next.size === prev.size ? prev : next
    })

    return newSessions
  }, [])

  // Resolves with the list it just read, so a caller that needs the sessions
  // themselves — taking a snapshot — does not have to fetch them again.
  const refresh = useCallback(() => api.listSessions(showHiddenRef.current)
    .then(applyList)
    .catch(err => {
      failMessage.current = err.status === 503 ? 'Sessions are refreshing. Retrying…'
        : ['TimeoutError', 'AbortError'].includes(err.name) ? 'Backend is slow to respond. Retrying…'
        : 'Backend not reachable'
      const now = Date.now()
      if (!failingSince.current) failingSince.current = now
      if (now - failingSince.current >= ERROR_BANNER_DELAY_MS) {
        setError(failMessage.current)
      } else if (!bannerTimer.current) {
        // Polls back off while failing, so do not rely on the next one
        // arriving in time: raise the banner on schedule if still failing.
        bannerTimer.current = setTimeout(() => {
          bannerTimer.current = null
          if (failingSince.current) setError(failMessage.current)
        }, ERROR_BANNER_DELAY_MS - (now - failingSince.current))
      }
      return []
    }), [applyList])

  // Pushed lists. `sessions_all` is the same list with the hidden titles,
  // sent instead while those are shown.
  useEffect(() => {
    const offA = events.subscribe('sessions', applyList)
    const offB = events.subscribe('sessions_all', applyList)
    return () => { offA(); offB() }
  }, [applyList])

  // Spawning, resuming and taking over all finish asynchronously somewhere the
  // poll cannot see — tmux correlating an id, kiro-cli redrawing after input.
  // So an action nudges the list on a schedule of its own choosing rather than
  // waiting out the interval. The delays are per-caller and deliberately not
  // averaged into one: id-correlation measures about 2.7s, a redraw after input
  // is under a second.
  const refreshBurst = useCallback((delays) => {
    delays.forEach(ms => setTimeout(refresh, ms))
  }, [refresh])

  useEffect(() => {
    let timer = null
    let stopped = false
    let inFlight = false
    const prevMtimes = {}

    const delay = (sessions) => {
      // Stay fast if any session is actively working
      const hasActive = sessions.some(s => ACTIVE_STATUSES.has(s.status))
      // Stay fast if any session's jsonl changed since last poll
      const hasChanged = sessions.some(s => {
        const prev = prevMtimes[s.id]
        return prev !== undefined && s.jsonl_mtime && s.jsonl_mtime !== prev
      })
      // Update mtime cache
      sessions.forEach(s => { if (s.jsonl_mtime) prevMtimes[s.id] = s.jsonl_mtime })
      // Hidden: nobody reads the list, but the Dock badge is computed from it.
      if (pageHidden()) return HIDDEN_POLL_MS
      return (hasActive || hasChanged) ? pollMs.current : BACKOFF_POLL_MS
    }

    // While the stream is live it carries the list and this loop sleeps; it
    // wakes when the stream drops. The first read always runs, so the grid
    // fills before the stream has said hello.
    let first = true
    const poll = () => {
      timer = null
      if (!first && events.streamLive()) return
      first = false
      inFlight = true
      refresh().then(result => {
        inFlight = false
        if (!stopped && !events.streamLive()) timer = setTimeout(poll, delay(result || []))
      })
    }

    // Shown again: poll now rather than out the rest of a 10 s wait. A poll
    // already in flight will schedule the next one at the visible pace. With
    // the stream live, its reconnect brings the fresh list instead.
    const onVisibility = () => {
      if (pageHidden() || inFlight || stopped || events.streamLive()) return
      clearTimeout(timer)
      poll()
    }
    const offStatus = events.onStatus(state => {
      if (stopped) return
      if (state === 'live') {
        clearTimeout(timer)
        timer = null
      } else if (!timer && !inFlight && !first) {
        poll()  // the stream dropped: polls carry the list until it is back
      }
    })
    document.addEventListener('visibilitychange', onVisibility)
    poll()
    return () => {
      stopped = true
      clearTimeout(timer)
      offStatus()
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [refresh])

  const markKilling = useCallback((id) => {
    killingSince.current.set(id, Date.now())
    setKilling(prev => new Set([...prev, id]))
  }, [])
  // Optimistic delete/dismiss: the row goes now; restoreSession undoes it when
  // the server refuses.
  const removeSession = useCallback((id) => {
    removedSince.current.set(id, Date.now())
    setSessions(prev => prev.filter(s => s.id !== id))
  }, [])
  const restoreSession = useCallback((id) => {
    removedSince.current.delete(id)
    refresh()
  }, [refresh])
  const unmarkKilling = useCallback((id) => setKilling(prev => {
    killingSince.current.delete(id)
    const next = new Set(prev)
    next.delete(id)
    return next
  }), [])

  // UI-only: dismiss the notification and suppress the awaiting animation.
  const ack = useCallback((id) => {
    setNotifiedIds(prev => {
      const next = new Set(prev)
      next.delete(id)
      return next
    })
    setAckedIds(prev => new Set([...prev, id]))
  }, [])

  // Optimistic dispatch: insert a ghost card immediately so the user sees
  // feedback in <50ms. The ghost uses the nonce as its id and is replaced once
  // the server returns a real session id via the normal poll. If the server
  // errors, the caller removes it via rejectOptimistic.
  const addOptimistic = useCallback((ghost) => {
    setSessions(prev => [ghost, ...prev.filter(s => s.id !== ghost.id)])
  }, [])

  const resolveOptimistic = useCallback((nonce, spawn = {}) => {
    // Transition the ghost from _optimistic (visible card) to _resolving
    // (invisible placeholder kept only so the merge loop can inherit the task
    // name onto the real session while it still says "Untitled").  The merge
    // loop removes _resolving entries once the real session has a proper title
    // or after 90 s. `spawn` is what the server answered ({ nonce, id }); the
    // ghost stays on screen until the list shows that spawn.
    setSessions(prev => prev.map(s =>
      s.id === nonce ? {
        ...s, _optimistic: false, _resolving: true,
        _spawnNonce: spawn.nonce || '', _spawnId: spawn.id || '',
      } : s
    ))
  }, [])

  const rejectOptimistic = useCallback((nonce) => {
    setSessions(prev => prev.filter(s => s.id !== nonce))
  }, [])

  // Keep ref in sync so the poll callback (which can't depend on showHidden
  // without recreating the interval) reads the latest value.
  const toggleShowHidden = useCallback((val) => {
    const next = typeof val === 'boolean' ? val : !showHiddenRef.current
    showHiddenRef.current = next
    setShowHidden(next)
    events.setShowHidden(next)
  }, [])

  const value = {
    sessions, error, loaded, refresh, refreshBurst,
    killing, markKilling, unmarkKilling, removeSession, restoreSession,
    notifiedIds, ackedIds, ack,
    addOptimistic, resolveOptimistic, rejectOptimistic,
    showHidden, toggleShowHidden,
  }

  return <SessionsContext.Provider value={value}>{children}</SessionsContext.Provider>
}
