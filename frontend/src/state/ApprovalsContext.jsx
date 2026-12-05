import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'

import * as approvalsApi from '../api/approvals'
import { HIDDEN_POLL_MS, pageHidden } from '../hooks/usePageVisible'
import * as events from './eventStream'
import { useToast } from './ToastContext'

// Tool calls held by the preToolUse hook. Above the app because answering one
// has to work identically from the grid, from the card, from the detail panel
// and from any view added later — reimplementing this per view is exactly how
// two of them end up disagreeing about whether a call was already answered.
const ApprovalsContext = createContext(null)

export const useApprovals = () => useContext(ApprovalsContext)

// A gated session's tool calls are held until they reach the page and
// someone answers. The event stream pushes them within about a second; this
// poll carries them only while the stream is down, so its interval is the
// floor on how long a held call waits then. Gating is opt-in per session, so
// on a machine with nothing gated this is a cheap request against an empty
// directory.
const POLL_MS = 2000

// How long an answered request stays suppressed if the server never stops
// reporting it. A backstop only — normally the server dropping it is the
// acknowledgement. Without this a request the server never drops would stay
// invisible for the rest of the session.
const SUPPRESS_MAX_MS = 30000

export function ApprovalsProvider({ children }) {
  const notify = useToast()
  const [pendingApprovals, setPendingApprovals] = useState([])
  // Requests answered here that the server may still be reporting. Optimistic
  // removal is not enough on its own: the answer has to reach the hook, and
  // until it does /api/approvals still lists the call, so the next poll put the
  // row back a second after it was clicked. Answering read as not having worked.
  const answered = useRef(new Map())
  const emptyPolls = useRef(0)

  // Takes one list of held calls, from a poll or from the stream, into state.
  const apply = useCallback((d) => {
    const incoming = d.approvals || []
    const live = new Set(incoming.map(a => a.request_id))
    // Forget a suppression once the server stops reporting it — that is the
    // acknowledgement.
    for (const [id, at] of answered.current) {
      if (!live.has(id) || Date.now() - at > SUPPRESS_MAX_MS) answered.current.delete(id)
    }
    const visible = incoming.filter(a => !answered.current.has(a.request_id))
    setPendingApprovals(prev => (prev.length === 0 && visible.length === 0) ? prev : visible)
    emptyPolls.current = visible.length > 0 ? 0 : emptyPolls.current + 1
  }, [])

  useEffect(() => events.subscribe('approvals', apply), [apply])

  useEffect(() => {
    // Back off when nothing is pending: poll every 8s instead of 2s.
    // Most users have gating disabled, so this saves ~3 req/s of overhead.
    // While the window is hidden, every 10 s: the Dock badge counts held calls.
    // While the event stream is live this loop sleeps (after the first read
    // at mount) and wakes when the stream drops.
    const BACKOFF_THRESHOLD = 3  // after 3 empty polls, slow down
    let timer = null
    let stopped = false
    let inFlight = false
    let first = true
    const delay = () => pageHidden() ? HIDDEN_POLL_MS
      : emptyPolls.current < BACKOFF_THRESHOLD ? POLL_MS : POLL_MS * 4
    const poll = () => {
      timer = null
      if (!first && events.streamLive()) return
      first = false
      inFlight = true
      approvalsApi.listApprovals()
        .then(apply)
        .catch(() => {})
        .finally(() => {
          inFlight = false
          if (!stopped && !events.streamLive()) timer = setTimeout(poll, delay())
        })
    }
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
        poll()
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
  }, [apply])

  const respondApproval = useCallback((sessionId, requestId, allow) => {
    // Optimistic: remove from the UI immediately, don't wait for the server
    // round-trip, and suppress it until the server agrees it is gone.
    answered.current.set(requestId, Date.now())
    setPendingApprovals(prev => prev.filter(a => a.request_id !== requestId))
    approvalsApi.answerApproval(requestId, sessionId, allow)
      .then(d => {
        if (d.ok) return
        // It did not take, so stop hiding it — leaving the row hidden after a
        // failure is the one outcome worse than the flicker this replaced.
        answered.current.delete(requestId)
        notify(d.error || 'Could not respond', 'error')
      })
      .catch(() => {
        answered.current.delete(requestId)
        notify('Backend unreachable', 'error')
      })
  }, [notify])

  const dismissAll = useCallback(() => {
    // Optimistic clear, plus the same suppression a single answer gets —
    // otherwise the whole banner returns on the next poll.
    let ids = []
    setPendingApprovals(prev => {
      ids = prev.map(a => a.request_id)
      prev.forEach(a => answered.current.set(a.request_id, Date.now()))
      return []
    })
    approvalsApi.dismissAllApprovals().catch(() => {
      // Let the next poll bring them back: they are still waiting.
      ids.forEach(id => answered.current.delete(id))
      notify('Dismiss all failed: backend unreachable', 'error')
    })
  }, [notify])

  // The oldest held call per session: with several waiting, that is the one
  // that has blocked the agent longest, so it is the one to put an Allow next
  // to. `pendingApprovals` is sorted newest first, so the last match wins.
  const heldBySession = useMemo(() => {
    const m = new Map()
    pendingApprovals.forEach(a => m.set(a.session_id, a))
    return m
  }, [pendingApprovals])

  const value = { pendingApprovals, heldBySession, respondApproval, dismissAll }

  return <ApprovalsContext.Provider value={value}>{children}</ApprovalsContext.Provider>
}
