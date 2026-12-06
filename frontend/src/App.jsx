import React, { Suspense, lazy, useState, useEffect, useCallback, useMemo, useRef } from 'react'
import { createPortal } from 'react-dom'

// Top-level error boundary — catches any render crash in the whole app and
// shows a recovery button instead of a permanent white screen.
export class AppErrorBoundary extends React.Component {
  constructor(props) { super(props); this.state = { error: null } }
  static getDerivedStateFromError(e) { return { error: e } }
  componentDidCatch(e, info) { console.error('[Quarterdeck] render crash:', e, info) }
  render() {
    if (this.state.error) {
      return (
        <div style={{display:'flex',flexDirection:'column',alignItems:'center',justifyContent:'center',height:'100vh',gap:16,padding:32,fontFamily:'system-ui,sans-serif'}}>
          <div style={{fontSize: 'var(--fs-title)',fontWeight:600,color:'#1e293b'}}>⚠ Something went wrong</div>
          <div style={{fontSize: 'var(--fs-meta)',color:'#94a3b8',fontFamily:'monospace',maxWidth:400,wordBreak:'break-all',textAlign:'center'}}>
            {String(this.state.error?.message || this.state.error)}
          </div>
          <button style={{padding:'8px 20px',border:'1px solid #d1d5db',borderRadius:6,background:'#fff',cursor:'pointer',fontSize: 'var(--fs-small)'}}
                  onClick={() => this.setState({ error: null })}>
            ↺ Reload view
          </button>
          <button style={{padding:'6px 14px',border:'none',background:'none',cursor:'pointer',fontSize: 'var(--fs-meta)',color:'#94a3b8'}}
                  onClick={() => window.location.reload()}>
            Full page reload
          </button>
        </div>
      )
    }
    return this.props.children
  }
}

import { errorOf, isTimeout } from './api/client'
import * as api from './api/sessions'
import * as settingsApi from './api/settings'
import * as collectionsApi from './api/collections'
import * as profilesApi from './api/profiles'
import * as scriptsApi from './api/scripts'
import { useToast } from './state/ToastContext'
import { useConfirm, useConfirmPending } from './state/ConfirmContext'
import { useSessions } from './state/SessionsContext'
import { useApprovals } from './state/ApprovalsContext'
import * as events from './state/eventStream'
import { partitionByAttention, dockBadgeCount, badgeLabel } from './state/attention'
import { failText, partialFailText } from './state/failure'
import LoadError from './components/LoadError'
import DetailPanel from './components/DetailPanel'
import { CardReply, SessionCard, AttentionBar, sortRows, useRowKeys } from './components/SessionGrid'
import StacksView from './components/StacksView'
// Views most visits never open load on demand, so the phone parses less on
// first load: Settings (2,900 lines), Collections and the Stats credits table.
// The xterm shell is split the same way in DetailPanel.
const SettingsPanel = lazy(() => import('./components/SettingsPanel'))
const CollectionsPanel = lazy(() => import('./components/CollectionsPanel'))
const StatsCredits = lazy(() => import('./components/StatsCredits'))
const viewLoading = <div className="loading">Loading…</div>
import Sidebar from './components/Sidebar'
import { IconMenu, IconPlus, IconChevronDown, IconChevronRight, IconChevronLeft, IconSidebar } from './components/Icons'
import { QuickCreate, CommandBar, PaletteBar, NewSessionLauncher, OrganizePanel } from './components/Launcher'
import Markdown from './components/Markdown'
import { PasteAttachments, PasteTileCompact } from './components/PasteAttachments'
import { useProfiles } from './hooks/useProfiles'
import { usePageVisible } from './hooks/usePageVisible'
import { usePasteAttachments } from './hooks/usePasteAttachments'
import { timeAgo, showPath, STATUS_CONFIG, CONTROL_NAMES, isBlocked, matchesStatusFilter, loadHistoryFromPrefs } from './utils'

// Re-asserts the Dock badge; the backend skips an unchanged label.
function postBadge(count) {
  return fetch('/api/badge', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ count }),
  }).catch(() => {})
}

const SB_MIN_W = 200
const SB_MAX_W = 420
const SB_DEFAULT_W = 264
const clampSidebarWidth = (w) => Math.round(Math.min(SB_MAX_W, Math.max(SB_MIN_W, w)))

function ProfilePill({ visibleSessionIds, onProfileSwitch, onCurrentProfile }) {
  const notify = useToast()
  const [open, setOpen] = useState(false)
  const { current, profiles, switching, load } = useProfiles()
  const [busy, setBusy] = useState('')
  const [loginOpen, setLoginOpen] = useState(false)
  const [loginUrl, setLoginUrl] = useState('')
  const [loginRegion, setLoginRegion] = useState('')
  // The saved profile the login form logs in to again ('' = a new login).
  const [loginTarget, setLoginTarget] = useState('')
  const ref = useRef(null)

  useEffect(() => {
    onCurrentProfile?.(current?.active_profile || '')
  }, [current, onCurrentProfile])

  useEffect(() => {
    const changed = ({ detail }) => { if (detail.current) onProfileSwitch?.() }
    window.addEventListener('quarterdeck:profile-change', changed)
    return () => window.removeEventListener('quarterdeck:profile-change', changed)
  }, [onProfileSwitch])

  // A saved login can die while unused (its Identity Center session ran out).
  // Check when the list is opened so an expired one is marked before it is picked.
  useEffect(() => {
    if (!open) return
    profilesApi.checkProfiles().then(load).catch(() => {})
  }, [open, load])

  // Close on outside click
  useEffect(() => {
    if (!open) return
    const handler = (e) => { if (ref.current && !ref.current.contains(e.target)) setOpen(false) }
    document.addEventListener('mousedown', handler)
    return () => document.removeEventListener('mousedown', handler)
  }, [open])

  const handleSwitch = async (name) => {
    setBusy('switch-' + name)
    const d = await profilesApi.switchProfile(name).catch(() => ({ error: 'Network error' }))
    setBusy('')
    if (d.expired) { load(); relogin(name); return }
    if (d.error) { notify(d.error, 'error'); return }
    if (d.warning) notify(d.warning, 'error')
    else notify(d.unchanged ? `"${name}" is already active` : `"${name}" is active. Restart existing sessions to apply it there.`, 'info')
  }

  // An expired profile is fixed by logging in to it again. The form opens with
  // the profile's start URL so a moved Identity Center can be given its new
  // one; Quarterdeck then saves the new login back into the profile.
  const relogin = (name) => {
    const p = profiles.find(x => x.name === name)
    setLoginUrl(p?.start_url || '')
    setLoginRegion(p?.region || '')
    setLoginTarget(name)
    setLoginOpen(true)
    notify(`The login in "${name}" expired. Check the start URL and open the login.`, 'info')
  }

  const handleLogout = async () => {
    setBusy('logout')
    const d = await profilesApi.kiroLogout().catch(() => ({ error: 'Network error' }))
    setBusy('')
    if (d.error) { notify(d.error, 'error'); return }
    notify('Logged out', 'info')
    load()
    setOpen(false)
  }

  // Re-login usually means the active profile's session expired, so preset
  // its SSO start URL and region rather than making the user retype them.
  const openLogin = () => {
    if (!loginOpen) {
      const p = profiles.find(x => x.name === current?.active_profile)
      setLoginUrl(p?.start_url || ''); setLoginRegion(p?.region || '')
      setLoginTarget(p?.name || '')
    }
    setLoginOpen(v => !v)
  }

  const targetProfile = profiles.find(x => x.name === loginTarget)
  const normUrl = (u) => (u || '').trim().replace(/\/+$/, '').toLowerCase()
  const urlMoved = !!targetProfile && normUrl(loginUrl) !== normUrl(targetProfile.start_url)

  const handleLogin = async () => {
    setBusy('login')
    const url = loginUrl.trim()
    const opts = targetProfile
      ? { profile: targetProfile.name, identity_provider: url, region: loginRegion.trim() }
      : url ? { license: 'pro', identity_provider: url, region: loginRegion.trim() || 'eu-central-1' } : { license: 'free' }
    const d = await profilesApi.kiroLogin(opts).catch(() => ({ error: 'Network error' }))
    setBusy('')
    if (d.error) { notify(d.error, 'error'); return }
    notify(targetProfile
      ? (urlMoved
          ? `Sign in in Terminal, then pick the subscription. "${targetProfile.name}" is saved with the new start URL and selected when you finish.`
          : `Sign in in Terminal. "${targetProfile.name}" is saved and selected automatically when you finish.`)
      : 'Login window opened in Terminal', 'info')
    setLoginOpen(false)
    setOpen(false)
  }

  const handleRestartVisible = async () => {
    if (!visibleSessionIds?.length) { notify('No visible sessions to restart', 'info'); return }
    setBusy('restart')
    const d = await profilesApi.restartVisibleSessions(visibleSessionIds).catch(() => ({ error: 'Network error' }))
    setBusy('')
    if (d.error) { notify(d.error, 'error'); return }
    notify(`Restarted ${d.restarted} session${d.restarted === 1 ? '' : 's'}`, 'info')
    setOpen(false)
  }

  const label = current?.active_profile || (current?.email ? current.email.split('@')[0] : '···')
  const email = current?.email || ''

  return (
    <div className="profile-pill-wrap" ref={ref}>
      <button className={`profile-pill ${open ? 'active' : ''}`} onClick={() => setOpen(v => !v)} title={email}>
        <span className="profile-pill-icon">◉</span>
        <span className="profile-pill-label">{switching ? `Switching to ${switching}…` : label}</span>
        {!switching && current?.drift && (
          <span className="profile-pill-drift"
                title={current.guessed
                  ? `The live kiro-cli login does not match "${current.active_profile}" — a running session of another account refreshed into it. Pick the profile once below and new sessions will restore it automatically.`
                  : `A running session of another account refreshed its login into kiro-cli. New sessions get "${current.active_profile}" back automatically; running ones keep the login they started with.`}>⚠</span>
        )}
      </button>

      {open && (
        <div className="profile-dropdown">
          <div className="profile-dropdown-header">
            <div className="profile-dropdown-email">{email || (current?.active_profile ? 'Signed in' : 'Not logged in')}</div>
            {current?.active_profile && (
              <div className="profile-dropdown-active">profile: {current.active_profile}</div>
            )}
          </div>

          {profiles.length > 0 && (
            <div className="profile-dropdown-section">
              <div className="profile-dropdown-label">Profile for new sessions</div>
              {profiles.map(p => (
                <button key={p.name}
                        className={`profile-dropdown-item ${current?.active_profile === p.name ? 'active' : ''}`}
                        disabled={!!busy || !!switching || (current?.active_profile === p.name && !current?.drift)}
                        title={p.health === 'expired'
                          ? `The login saved in "${p.name}" has expired. Click to log in again; it is saved back into "${p.name}" automatically.`
                          : (p.profile_arn || p.email)}
                        onClick={() => handleSwitch(p.name)}>
                  <span className="profile-dropdown-name">
                    {p.name}
                    {p.health === 'expired' && <span className="profile-dropdown-expired">expired</span>}
                  </span>
                  <span className="profile-dropdown-meta">{p.email}{p.profile_arn ? ` · ${p.profile_arn.split('/').pop()}` : ''}</span>
                  {current?.active_profile === p.name && <span className="profile-dropdown-check">✓</span>}
                  {busy === 'switch-' + p.name && <span className="profile-dropdown-check">⟳</span>}
                </button>
              ))}
            </div>
          )}

          <div className="profile-dropdown-section">
            <div className="profile-dropdown-label">Actions</div>
            <button className="profile-dropdown-item" disabled={!!busy || !!switching}
                    onClick={openLogin}>
              🔑 Login…
            </button>
            <button className="profile-dropdown-item" disabled={!!busy || !!switching}
                    onClick={handleLogout}>
              {busy === 'logout' ? '⟳ Logging out…' : '⎋ Logout'}
            </button>
            <button className="profile-dropdown-item" disabled={!!busy || !!switching || !visibleSessionIds?.length}
                    title={`Restart ${visibleSessionIds?.length || 0} visible session(s)`}
                    onClick={handleRestartVisible}>
              {busy === 'restart' ? '⟳ Restarting…' : `↺ Apply profile to visible sessions (${visibleSessionIds?.length || 0})`}
            </button>
          </div>

          {loginOpen && (
            <div className="profile-dropdown-login">
              <div className="profile-dropdown-label">Identity Center (leave blank for Builder ID)</div>
              <input className="profile-login-input" placeholder="Start URL (https://…awsapps.com/start)"
                     value={loginUrl} onChange={e => setLoginUrl(e.target.value)} />
              <input className="profile-login-input" placeholder="Region (e.g. eu-central-1)"
                     value={loginRegion} onChange={e => setLoginRegion(e.target.value)} />
              {targetProfile ? (
                <div className="profile-login-target">
                  Saves into "{targetProfile.name}"
                  {urlMoved && <> with this start URL; you pick its subscription after signing in</>}
                  {' · '}
                  <button className="profile-login-link" onClick={() => setLoginTarget('')}>new login instead</button>
                </div>
              ) : null}
              <button className="dispatch-btn" disabled={!!busy || !!switching} onClick={handleLogin}>
                {busy === 'login' ? '⟳ Opening…' : 'Open login in Terminal'}
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

function WallTile({ s, cfg, isLive, isWaiting, focused, onFocus, onOpenFull, onRestart, onKill, held, onRespondApproval, isFavourite }) {
  const [renaming, setRenaming] = React.useState(false)
  const [nameDraft, setNameDraft] = React.useState('')
  const [confirmKill, setConfirmKill] = React.useState(false)
  const notify = useToast()

  const startRename = (e) => {
    e.stopPropagation()
    setNameDraft(s.title || s.name || '')
    setRenaming(true)
  }

  const saveRename = (e) => {
    if (e) e.stopPropagation()
    const title = nameDraft.trim()
    setRenaming(false)
    if (!title || title === (s.title || s.name)) return
    api.renameSession(s.id, title)
      .then(d => { if (d.error) notify(failText('Rename', d.error), 'error') })
      .catch(err => notify(failText('Rename', err), 'error'))
  }

  return (
    <div className={`wall-tile wall-tile-${s.status} ${isLive ? 'wall-tile-live' : ''} ${isWaiting ? 'wall-tile-waiting' : ''} ${s.stalled ? 'wall-tile-stalled' : ''} ${focused ? 'wall-tile-selected' : ''}`}
         onClick={onFocus}
         role="button" tabIndex={0}
         onKeyDown={e => e.key === 'Enter' && onFocus()}>
      <div className="wall-tile-status" style={{ color: cfg.color }}>{cfg.label}{s.stalled ? ' ⚠' : ''}{isFavourite ? ' ★' : ''}</div>
      {renaming ? (
        <input
          className="wall-tile-rename-input"
          value={nameDraft}
          autoFocus
          onClick={e => e.stopPropagation()}
          onChange={e => setNameDraft(e.target.value)}
          onBlur={saveRename}
          onKeyDown={e => {
            e.stopPropagation()
            if (e.key === 'Enter') saveRename(e)
            if (e.key === 'Escape') setRenaming(false)
          }}
        />
      ) : (
        <div className="wall-tile-name" title="Click to rename"
             onClick={e => { e.stopPropagation(); startRename(e) }}>{s.name || s.folder || 'Session'}</div>
      )}
      <div className="wall-tile-folder">{showPath(s)}</div>
      {s.kiro_profile && (
        <div className="wall-tile-profile" title={`Kiro profile: ${s.kiro_profile}`}>◉ {s.kiro_profile}</div>
      )}
      {(s.summary || s.last_message || s.last_output) && (
        <div className={`wall-tile-last${s.summary ? ' wall-tile-summary' : ''}`}>
          {s.summary || s.last_message || s.last_output?.replace(/\s+/g, ' ').trim().slice(0, 120)}
        </div>
      )}
      {held && onRespondApproval && (
        <div className="wall-tile-approval" onClick={e => e.stopPropagation()}>
          <button className="wall-tile-allow"
                  onClick={() => onRespondApproval(s.id, held.request_id, true)}>Allow</button>
          <button className="wall-tile-deny"
                  onClick={() => onRespondApproval(s.id, held.request_id, false)}>Deny</button>
          <span className="wall-tile-tool" title={JSON.stringify(held.tool_input)}>
            {held.tool_name || 'tool'}
          </span>
        </div>
      )}
      {confirmKill ? (
        <div className="wall-tile-kill-confirm" onClick={e => e.stopPropagation()}>
          <span>Kill session?</span>
          <button className="wall-tile-kill-yes" onClick={e => { e.stopPropagation(); setConfirmKill(false); onKill(e) }}>Kill</button>
          <button className="wall-tile-kill-no" onClick={e => { e.stopPropagation(); setConfirmKill(false) }}>Cancel</button>
        </div>
      ) : (
        <button className="wall-tile-kill" title="Kill session" onClick={e => { e.stopPropagation(); setConfirmKill(true) }}>✕</button>
      )}
      <button className="wall-tile-open" title="Open full session" onClick={e => { e.stopPropagation(); onOpenFull && onOpenFull(s) }}>↗</button>
    </div>
  )
}

function ScriptOutputPanel({ scriptId, name, cwd, onClose }) {
  const notify = useToast()
  const [lines, setLines] = React.useState([])
  const [exitCode, setExitCode] = React.useState(null)
  const [running, setRunning] = React.useState(true)
  const [after, setAfter] = React.useState(0)
  const bottomRef = React.useRef(null)

  React.useEffect(() => {
    if (!running) return
    const poll = setInterval(() => {
      scriptsApi.getOutput(scriptId, after)
        .then(d => {
          if (d.lines && d.lines.length > 0) {
            setLines(prev => [...prev, ...d.lines])
            setAfter(d.total)
          }
          if (!d.running) {
            setExitCode(d.exit_code)
            setRunning(false)
          }
        })
        .catch(() => {})
    }, 400)
    return () => clearInterval(poll)
  }, [scriptId, running, after])

  React.useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [lines])

  return createPortal(
    <div className="script-output-overlay" onClick={onClose}>
      <div className="script-output-panel" onClick={e => e.stopPropagation()}>
        <div className="script-output-header">
          <span className="script-output-name">{name}</span>
          {!running && (
            <span className={`script-exit-badge ${exitCode === 0 ? 'ok' : 'fail'}`}>
              {exitCode === 0 ? '✓ exited 0' : `✗ exited ${exitCode}`}
            </span>
          )}
          {running && <span className="script-running-badge">running…</span>}
          {running && (
            <button className="script-kill-btn"
              onClick={() => scriptsApi.killScript(scriptId).then(() => setRunning(false))
                .catch(err => notify(failText('Kill script', err), 'error'))}
              title="Kill script">■ Kill</button>
          )}
          <button className="script-output-close" onClick={onClose}>×</button>
        </div>
        <div className="script-output-body">
          {lines.length === 0 && running && (
            <span className="script-output-waiting">Waiting for output…</span>
          )}
          {lines.map((line, i) => (
            <div key={i} className="script-output-line">{line || '\u00a0'}</div>
          ))}
          <div ref={bottomRef} />
        </div>
      </div>
    </div>,
    document.body
  )
}

export default function App() {
  const notify = useToast()
  const askConfirm = useConfirm()
  const confirmPending = useConfirmPending()
  const {
    sessions, error, loaded: sessionsLoaded, refresh: fetchSessions, refreshBurst,
    killing, markKilling, unmarkKilling, removeSession, restoreSession,
    notifiedIds, ackedIds, ack: handleAckSession,
    addOptimistic, resolveOptimistic, rejectOptimistic,
    showHidden: showCaptain, toggleShowHidden: toggleShowCaptain,
  } = useSessions()
  const [selected, setSelected] = useState(null)

  // Wrap setSelected to also persist the session id to backend settings
  const selectSession = (session) => {
    setSelected(session)
    // Ghost and pending placeholders are not worth restoring on reload.
    if (session?.id && /^(opt-|pending:)/.test(session.id)) return
    if (session?.id) {
      localStorage.setItem('last-session-id', session.id)
      settingsApi.saveSettings({ 'last-session-id': session.id }).catch(() => {})
    } else {
      localStorage.removeItem('last-session-id')
      settingsApi.saveSettings({ 'last-session-id': '' }).catch(() => {})
    }
  }
  // Lifted out of DetailPanel so a card's double-click can open straight into
  // the maximised view, and so F works wherever focus happens to be.
  const [expanded, setExpanded] = useState(false)
  // A chat started from the maximised view is followed through three ids: the
  // ghost (before the server answers), `pending:<nonce>` (tmux is up, kiro-cli
  // has no id yet) and finally the real session. The view moves with it, and
  // anything typed on the way waits in `outbox` until the session is idle.
  // { ghostId, nonce, id, outbox: {text, attachments}[], sending: bool, sentAt: number }
  const [newChat, setNewChat] = useState(null)
  const newChatSession = useMemo(() => {
    if (!newChat) return null
    const matches = sessions.filter(s =>
      s.id === newChat.ghostId ||
      (newChat.id && s.id === newChat.id) ||
      (newChat.nonce && s.spawn_nonce === newChat.nonce))
    // Most advanced stage wins: real id, then pending placeholder, then ghost.
    const rank = (s) => s.id === newChat.ghostId ? 0 : s.id.startsWith('pending:') ? 1 : 2
    return matches.sort((a, b) => rank(b) - rank(a))[0] || null
  }, [newChat, sessions])
  // Checked by id, not by looking the session up: the ghost and the pending
  // placeholder leave the list as the chat advances, and the user may still be
  // sitting on one of them when the real session arrives.
  const inNewChat = (id) => !!newChat && !!id && (id === newChat.ghostId ||
    (newChat.nonce && id === `pending:${newChat.nonce}`) ||
    (newChat.id && id === newChat.id) ||
    (newChat.nonce && sessions.some(s => s.id === id && s.spawn_nonce === newChat.nonce)))

  // Follow the chat to its next id — but only while the user is still on it.
  useEffect(() => {
    if (!newChatSession || !selected || selected.id === newChatSession.id) return
    if (inNewChat(selected.id)) selectSession(newChatSession)
  }, [newChatSession])

  // Deliver early messages one at a time, each only once the session is idle
  // again, so kiro-cli sees them as separate turns in the order typed.
  useEffect(() => {
    const s = newChatSession
    if (!newChat || !s || s.id === newChat.ghostId || s.id.startsWith('pending:')) return
    if (s.control !== 'managed') return
    if (newChat.sending) return
    if (newChat.sentAt && s.status === 'idle' && Date.now() - newChat.sentAt < 4000) return
    if (s.status !== 'idle') {
      if (newChat.sentAt) setNewChat(c => c && { ...c, sentAt: 0 })
      return
    }
    // Done only once the view sits on the real session: cleared while it still
    // shows the ghost or `pending:`, the panel saw the id change without the
    // chat key and dropped whatever had been typed but not yet sent.
    if (!newChat.outbox.length) {
      if (!selected || !inNewChat(selected.id) || selected.id === s.id) setNewChat(null)
      return
    }
    const [item, ...rest] = newChat.outbox
    setNewChat(c => c && { ...c, sending: true })
    api.sendInput(s.id, item.text, item.attachments || [])
      .then(d => {
        if (d.error) throw new Error(d.error)
        setNewChat(c => c && { ...c, outbox: rest, sending: false, sentAt: Date.now() })
        refreshBurst([400, 1200])
      })
      .catch(err => {
        setNewChat(null)
        notify(`Send failed: ${err.message || 'backend unreachable'} — ${newChat.outbox.length} message(s) not delivered`, 'error')
      })
  }, [newChatSession, newChat, selected?.id])
  // Fallback clock: a poll can miss the busy phase of a very short turn.
  useEffect(() => {
    if (!newChat?.sentAt) return
    const t = setTimeout(() => refreshBurst([0]), 4200)
    return () => clearTimeout(t)
  }, [newChat?.sentAt])
  const queueEarly = useCallback((text, attachments = []) =>
    setNewChat(c => c && { ...c, outbox: [...c.outbox, { text, attachments }] }), [])
  const [returnView, setReturnView] = useState(null) // view to return to when closing expanded detail
  // Focus mode: grid collapses to a thin attention strip, panel takes full width.
  // Different from expanded (which overlays): the grid stays visible.
  const [focusMode, setFocusMode] = useState(false)
  const toggleFocus = () => setFocusMode(v => !v)
  const [launcherOpen, setLauncherOpen] = useState(false)
  // Phone only: the sidebar is a drawer; on wider screens it is always shown.
  const [sidebarOpen, setSidebarOpen] = useState(false)
  // Desktop: the rail can be put away for a wider reading column (⌘\).
  const [sidebarHidden, setSidebarHidden] = useState(() => {
    try { return localStorage.getItem('sidebar-hidden') === '1' } catch { return false }
  })
  // Sidebar width: drag its right edge, arrow keys on the handle, double-click
  // to reset. Kept per device, like the hidden state.
  const [sidebarWidth, setSidebarWidth] = useState(() => {
    try {
      const v = parseInt(localStorage.getItem('sidebar-width'), 10)
      return v >= SB_MIN_W && v <= SB_MAX_W ? v : SB_DEFAULT_W
    } catch { return SB_DEFAULT_W }
  })
  const commitSidebarWidth = useCallback((w) => {
    const c = clampSidebarWidth(w)
    setSidebarWidth(c)
    try { localStorage.setItem('sidebar-width', String(c)) } catch { /* private window */ }
  }, [])
  const startSidebarResize = (e) => {
    if (e.button !== 0) return
    e.preventDefault()
    const handle = e.currentTarget
    handle.setPointerCapture?.(e.pointerId)
    document.body.classList.add('sb-resizing')
    // The sidebar starts at the window's left edge, so its width is the
    // pointer's x.
    const move = (ev) => setSidebarWidth(clampSidebarWidth(ev.clientX))
    const up = (ev) => {
      handle.removeEventListener('pointermove', move)
      handle.removeEventListener('pointerup', up)
      handle.removeEventListener('pointercancel', up)
      document.body.classList.remove('sb-resizing')
      commitSidebarWidth(ev.clientX)
    }
    handle.addEventListener('pointermove', move)
    handle.addEventListener('pointerup', up)
    handle.addEventListener('pointercancel', up)
  }
  const onSidebarResizeKey = (e) => {
    const step = e.shiftKey ? 40 : 10
    if (e.key === 'ArrowLeft') { e.preventDefault(); commitSidebarWidth(sidebarWidth - step) }
    else if (e.key === 'ArrowRight') { e.preventDefault(); commitSidebarWidth(sidebarWidth + step) }
    else if (e.key === 'Home') { e.preventDefault(); commitSidebarWidth(SB_MIN_W) }
    else if (e.key === 'End') { e.preventDefault(); commitSidebarWidth(SB_MAX_W) }
  }
  const toggleSidebar = useCallback(() => {
    setSidebarHidden(v => {
      try { localStorage.setItem('sidebar-hidden', v ? '0' : '1') } catch { /* private window */ }
      return !v
    })
  }, [])
  const [launcherCwd, setLauncherCwd] = useState('')

  // Script chips — load scripts for selected session's cwd
  const [scriptChips, setScriptChips] = useState([])
  const [scriptOutput, setScriptOutput] = useState(null) // {id, name} of running script to show output for
  const [wallFocused, setWallFocused] = useState(null)
  const [wallInput, setWallInput] = useState('')
  const [wallOutput, setWallOutput] = useState('')
  const [wallGrouped, setWallGrouped] = useState(() => localStorage.getItem('wall-grouped') === '1')
  const [wallCollections, setWallCollections] = useState([])
  const [cmdBarOpen, setCmdBarOpen] = useState(false)
  const [paletteOpen, setPaletteOpen] = useState(false)
  const [organizeOpen, setOrganizeOpen] = useState(false)
  const [controlFilter, setControlFilter] = useState(() => localStorage.getItem('control-filter') || 'all')
  const [statusFilter, setStatusFilter] = useState(() => localStorage.getItem('status-filter') || null)
  const [folderFilter, setFolderFilter] = useState(() => localStorage.getItem('folder-filter') || null)
  const [sessionViewMode, setSessionViewMode] = useState(() => {
    const isMobile = window.innerWidth <= 768
    const deviceKey = isMobile ? 'session-view-mode-mobile' : 'session-view-mode-desktop'
    // Prefer device-specific key; fall back to legacy key for existing installs.
    // If localStorage is empty (WKWebView cleared it on app restart), return null
    // so the backend hydration can set the correct value before we render.
    const v = localStorage.getItem(deviceKey) || localStorage.getItem('session-view-mode')
    if (!v) return null  // defer to backend hydration
    // Card and list views were merged into one; an old "list" choice opens it.
    if (v === 'list') return 'cards'
    return ['cards', 'wall'].includes(v) ? v : null
  })
  const [cwdSuggestion, setCwdSuggestion] = useState(null)
  const { pendingApprovals, heldBySession, respondApproval, dismissAll } = useApprovals()
  const [paneTheme, setPaneThemeApp] = useState(() => localStorage.getItem('pane-theme') || 'light')
  const togglePaneTheme = () => {
    const next = paneTheme === 'dark' ? 'light' : 'dark'
    setPaneThemeApp(next)
    localStorage.setItem('pane-theme', next)
    settingsApi.saveSettings({ 'pane-theme': next }).catch(() => {})
  }

  // Transcript text size (Settings → Appearance). Named steps map to px and
  // drive the --chat-font-size CSS variable; chat text scales from it in em.
  const CHAT_FONT_PX = { small: 14, medium: 16, large: 17.5, xlarge: 19 }
  const [chatFontSize, setChatFontSizeState] = useState(
    () => localStorage.getItem('chat-font-size') || 'medium')
  useEffect(() => {
    const px = CHAT_FONT_PX[chatFontSize] || CHAT_FONT_PX.medium
    document.documentElement.style.setProperty('--chat-font-size', `${px}px`)
  }, [chatFontSize])
  const changeChatFontSize = (v) => {
    if (!CHAT_FONT_PX[v]) return
    setChatFontSizeState(v)
    localStorage.setItem('chat-font-size', v)
    settingsApi.saveSettings({ 'chat-font-size': v }).catch(() => {})
  }

  // Working sessions are collapsed by default: the point of the view is what
  // needs you, and a list of agents getting on with it competes with that.
  const [showWorking, setShowWorking] = useState(
    () => localStorage.getItem('show-working') === '1')
  const changeShowWorking = (v) => {
    setShowWorking(v)
    if (v) localStorage.setItem('show-working', '1')
    else localStorage.removeItem('show-working')
    settingsApi.saveSettings({ 'show-working': v ? '1' : '0' }).catch(() => {})
  }
  // Credits in the sidebar are off by default (roadmap 2b): a meter on screen
  // during the work takes attention. Stats has the weekly review instead.
  const [showCredits, setShowCredits] = useState(
    () => localStorage.getItem('show-credits') === '1')
  const changeShowCredits = (v) => {
    setShowCredits(v)
    if (v) localStorage.setItem('show-credits', '1')
    else localStorage.removeItem('show-credits')
    settingsApi.saveSettings({ 'show-credits': v ? '1' : '0' }).catch(() => {})
  }
  const changeControlFilter = (v) => {
    setControlFilter(v)
    localStorage.setItem('control-filter', v)
    // Filters are mutually exclusive — clear status when picking a control filter
    setStatusFilter(null)
    localStorage.removeItem('status-filter')
    settingsApi.saveSettings({ 'control-filter': v, 'status-filter': '' }).catch(() => {})
  }
  const changeStatusFilter = (v) => {
    setStatusFilter(v)
    if (v) {
      localStorage.setItem('status-filter', v)
      // Filters are mutually exclusive — reset control filter when picking a status filter
      setControlFilter('all')
      localStorage.setItem('control-filter', 'all')
      settingsApi.saveSettings({ 'status-filter': v, 'control-filter': 'all' }).catch(() => {})
    } else {
      localStorage.removeItem('status-filter')
      settingsApi.saveSettings({ 'status-filter': '' }).catch(() => {})
    }
  }
  const changeFolderFilter = (v) => {
    setFolderFilter(v || null)
    if (v) localStorage.setItem('folder-filter', v)
    else localStorage.removeItem('folder-filter')
  }
  const changeSessionViewMode = (v) => {
    if (v === 'list') v = 'cards'
    // Remember the last non-wall mode so wall exit restores it
    if (v !== 'wall') localStorage.setItem('session-view-mode-flat', v)
    setSessionViewMode(v)
    localStorage.setItem('session-view-mode', v)
    // Also persist to device-specific key so Settings can show separate defaults
    const isMobile = window.innerWidth <= 768
    const deviceKey = isMobile ? 'session-view-mode-mobile' : 'session-view-mode-desktop'
    localStorage.setItem(deviceKey, v)
    settingsApi.saveSettings({ 'session-view-mode': v }).catch(() => {})
  }
  // Handler for Settings panel: sets default for a specific device type
  const handleChangeViewDefault = (device, v) => {
    const key = device === 'mobile' ? 'session-view-mode-mobile' : 'session-view-mode-desktop'
    localStorage.setItem(key, v)
    // Apply immediately if the current device matches
    const isMobile = window.innerWidth <= 768
    if ((device === 'mobile') === isMobile) {
      changeSessionViewMode(v)
    }
  }
  const toggleWall = () => {
    if (sessionViewMode === 'wall') {
      changeSessionViewMode('cards')
    } else {
      changeSessionViewMode('wall')
    }
  }
  // Icon names the *destination*, not the current mode
  const WallToggleBtn = () => {
    if (sessionViewMode === 'wall') {
      return (
        <button className="wall-toggle-btn active" title="Exit wall view" onClick={toggleWall}>⊞</button>
      )
    }
    return (
      <button className="wall-toggle-btn" title="Wall / ambient view" onClick={toggleWall}>⬚</button>
    )
  }

  // Finished sessions, newest first unless the user picks another order.
  const [reviewSort, setReviewSort] = useState(() => {
    try {
      const v = JSON.parse(localStorage.getItem('review-sort') || 'null')
      if (v && ['age', 'cwd', 'status'].includes(v.key) && (v.dir === 1 || v.dir === -1)) return v
    } catch {}
    return { key: 'age', dir: -1 }
  })
  const toggleReviewSort = (key) => setReviewSort(prev => {
    const next = prev.key === key ? { key, dir: -prev.dir } : { key, dir: key === 'age' ? -1 : 1 }
    try { localStorage.setItem('review-sort', JSON.stringify(next)) } catch {}
    return next
  })
  const [showHidden, setShowHidden] = useState(() => localStorage.getItem('show-hidden') === '1')
  const changeShowHidden = (v) => { setShowHidden(v); if (v) localStorage.setItem('show-hidden', '1'); else localStorage.removeItem('show-hidden'); settingsApi.saveSettings({ 'show-hidden': v ? '1' : '0' }).catch(() => {}) }
  const [showCrew, setShowCrew] = useState(() => localStorage.getItem('show-crew') !== '0')
  const changeShowCrew = (v) => { setShowCrew(v); localStorage.setItem('show-crew', v ? '1' : '0'); settingsApi.saveSettings({ 'show-crew': v ? '1' : '0' }).catch(() => {}) }
  const [activeProfileName, setActiveProfileName] = useState('')
  const openFull = useCallback((session) => {
    selectSession(session)
    setExpanded(true)
  }, [])

  // Closing the panel drops the maximised state with it, so the next session
  // does not open full screen unless it was asked to.
  useEffect(() => { if (!selected) { setExpanded(false); setReturnView(null) } }, [selected])

  // Load script chips when selected session's cwd changes
  useEffect(() => {
    const cwd = selected?.cwd
    if (!cwd) { setScriptChips([]); return }
    scriptsApi.listScripts(cwd)
      .then(d => setScriptChips(d.scripts || []))
      .catch(() => setScriptChips([]))
  }, [selected?.cwd])

  // F maximises the open session. Deliberately unmodified — the composer and
  // every other text field is excluded below, so a bare letter is free.
  useEffect(() => {
    if (!selected) return
    const onKey = (e) => {
      if (e.key !== 'f' && e.key !== 'F') return
      if (e.metaKey || e.ctrlKey || e.altKey) return
      if (confirmPending) return
      const el = e.target
      if (el?.isContentEditable) return
      if (['INPUT', 'TEXTAREA', 'SELECT'].includes(el?.tagName)) return
      e.preventDefault()
      setExpanded(v => !v)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [selected, confirmPending])

  // ⌘K opens the command bar (concierge assistant).
  // ⌘Enter opens the launcher — also fired by the native Session menu via custom event.
  // Guard: ⌘Enter is also "send" in textareas, so skip if an input has focus.
  useEffect(() => {
    const onKey = (e) => {
      if (e.key === 'k' && e.metaKey && !e.shiftKey && !e.altKey) {
        e.preventDefault()
        setPaletteOpen(v => !v)
      }
      if (e.key === 'j' && e.metaKey && !e.shiftKey && !e.altKey) {
        e.preventDefault()
        setCmdBarOpen(v => !v)
      }
      if (e.key === 'Enter' && e.metaKey && !e.shiftKey && !e.altKey) {
        const el = e.target
        if (el?.tagName === 'TEXTAREA' || el?.tagName === 'INPUT' || el?.isContentEditable) return
        e.preventDefault()
        setLauncherOpen(v => !v)
        setView(v => v !== 'active' ? 'active' : v)
        localStorage.setItem('active-view', 'active')
      }
      if ((e.key === 'l' || e.key === 'L') && e.metaKey && e.shiftKey && !e.altKey) {
        e.preventDefault()
        setLauncherOpen(v => !v)
        setView(v => v !== 'active' ? 'active' : v)
        localStorage.setItem('active-view', 'active')
      }
    }
    const onNative = () => {
      setFocusMode(false)
      setLauncherOpen(true)
      setView(v => v !== 'active' ? 'active' : v)
      localStorage.setItem('active-view', 'active')
    }
    window.addEventListener('keydown', onKey)
    window.addEventListener('quarterdeck:open-launcher', onNative)
    return () => {
      window.removeEventListener('keydown', onKey)
      window.removeEventListener('quarterdeck:open-launcher', onNative)
    }
  }, [])

  const [options, setOptions] = useState({ models: [], efforts: [], commands: [] })
  const [showRecent, setShowRecent] = useState(false)
  const [scanning, setScanning] = useState(false)
  const [view, setView] = useState(() => {
    const v = localStorage.getItem('active-view') || 'active'
    // migrate old view names to new ones
    if (['projects','snapshots','archive'].includes(v)) return 'collections'
    return v
  }) // 'active' | 'collections' | 'stats' | 'settings' | 'stacks'
  const changeView = (v) => {
    setView(v)
    localStorage.setItem('active-view', v)
    settingsApi.saveSettings({ 'last-view': v }).catch(() => {})
    // Exit focus mode and close the detail panel when leaving the active grid
    if (v !== 'active') {
      setFocusMode(false)
      setSelected(null)
    }
  }
  const [collectionSource, setCollectionSource] = useState(() => localStorage.getItem('collection-source') || 'archive')
  const changeCollectionSource = (s) => { setCollectionSource(s); localStorage.setItem('collection-source', s) }
  const [restoring, setRestoring] = useState(false)
  const [snapshots, setSnapshots] = useState([])
  const snapshotsLoaded = useRef(false)
  const wallInputRef = useRef(null)
  // Wall tile paste attachments — hook at App level since the wall IIFE can't call hooks
  const {
    attachments: wallAttachments,
    onPaste: onWallPaste,
    removeAttachment: removeWallAttachment,
    clearAttachments: clearWallAttachments,
  } = usePasteAttachments({ sessionId: wallFocused?.id || null })
  // Archive state
  const [archiveQuery, setArchiveQuery] = useState('')
  const [archiveResults, setArchiveResults] = useState([])
  const [archiveTotal, setArchiveTotal] = useState(0)
  const [archiveError, setArchiveError] = useState(null)
  const [favourites, setFavourites] = useState([])
  const [stats, setStats] = useState(null)
  const [statsErr, setStatsErr] = useState(false)
  const [statsPeriod, setStatsPeriod] = useState('all')
  const [statsFrom, setStatsFrom] = useState('')
  const [statsTo, setStatsTo] = useState('')
  const [statsShowMessages, setStatsShowMessages] = useState(false)
  const [archiveSelected, setArchiveSelected] = useState(new Set())
  // Cleanup state
  const [cleanupPreview, setCleanupPreview] = useState(null)
  const [cleanupLoading, setCleanupLoading] = useState(false)
  const [allCorrections, setAllCorrections] = useState(null)
  const loadCleanupPreview = () => {
    setCleanupLoading(true)
    collectionsApi.getCleanupPreview()
      .then(d => { setCleanupPreview(d); setCleanupLoading(false) })
      .catch(err => { setCleanupLoading(false); notify(failText('Zombie scan', err), 'error') })
  }
  const applyCleanup = async (sessionIds) => {
    if (!(await askConfirm('Delete zombie sessions?', `${sessionIds.length} sessions will be deleted.`, 'Delete'))) return
    collectionsApi.applyCleanup(sessionIds)
      .then(d => {
        if (d?.error) notify(failText('Cleanup', d.error), 'error')
        loadCleanupPreview() // Refresh
        loadStats() // Refresh stats
      })
      .catch(err => notify(failText('Cleanup', err), 'error'))
  }
  // Projects state
  const [projectsData, setProjectsData] = useState(null)
  const [projectsLoading, setProjectsLoading] = useState(false)
  const [projectsError, setProjectsError] = useState(null)
  const [expandedProjects, setExpandedProjects] = useState(new Set())
  const loadProjects = (refresh = false) => {
    setProjectsLoading(true)
    setProjectsError(null)
    collectionsApi.getProjects(refresh)
      .then(d => { setProjectsData(d); setProjectsLoading(false) })
      .catch(e => { setProjectsError(e.message); setProjectsLoading(false) })
  }
  const deleteProject = async (cwd, name, sessionCount, e) => {
    e.stopPropagation()

    // Ask the server what it would delete. Matching is by path containment, so a
    // nested directory listed as its own project is included too \u2014 the number in
    // the project card is not always the number that would go.
    let preview = null
    try {
      preview = await collectionsApi.previewProjectDelete(cwd)
    } catch { /* fall back to the listed count below */ }

    const previewErr = errorOf(preview)
    if (previewErr) { notify(previewErr, 'error'); return }

    const count = preview?.session_count ?? sessionCount
    const running = preview?.active_sessions?.length || 0
    let detail = `${count} session${count === 1 ? '' : 's'} for "${name}" will be deleted.`
    if (preview && count > sessionCount) {
      detail += ` That is more than the ${sessionCount} listed, because sessions in subdirectories count as part of this project.`
    }
    if (running) {
      detail += ` ${running} of them ${running === 1 ? 'is' : 'are'} still running, so the delete will be refused until ${running === 1 ? 'it is' : 'they are'} ended.`
    }
    if (count === 0) { notify(`No sessions to delete for ${name}`); return }
    if (!(await askConfirm('Delete this project\u2019s sessions?', detail, 'Delete'))) return

    collectionsApi.deleteProjectSessions(cwd)
      .then(d => {
        const err = errorOf(d)
        if (err) {
          // The endpoint is all-or-nothing: one running session refuses the
          // whole project, and it names them, so say which.
          const active = d.active_sessions?.length
          notify(active ? `${err} (${active} still running)` : err, 'error')
          return
        }
        notify(`Deleted ${d.deleted_sessions} session${d.deleted_sessions === 1 ? '' : 's'} from ${name}`)
      })
      .catch(() => notify('Delete failed', 'error'))
      .then(() => loadProjects())
  }
  const toggleProject = (name) => {
    setExpandedProjects(prev => {
      const next = new Set(prev)
      if (next.has(name)) next.delete(name)
      else next.add(name)
      return next
    })
  }
  const loadStats = (period, from_, to_) => {
    const p = period || statsPeriod
    setStatsErr(false)
    collectionsApi.getStats({ period: p, from: from_ || statsFrom, to: to_ || statsTo })
      .then(d => setStats(d)).catch(() => setStatsErr(true))
  }
  // The view is restored on reload; Stats then has nothing loaded yet.
  useEffect(() => { if (view === 'stats' && !stats) loadStats() }, [view]) // eslint-disable-line react-hooks/exhaustive-deps
  // Model / effort / command lists come from the backend so the UI never
  // offers a value kiro-cli would reject.
  useEffect(() => {
    settingsApi.getCwdSuggestion()
      .then(suggestion => {
        setCwdSuggestion(suggestion)
        const cwd = suggestion?.path || ''
        return settingsApi.getOptions(cwd)
      })
      .then(setOptions)
      .catch(() => settingsApi.getOptions().then(setOptions).catch(() => {}))
  }, [])
  // Build freshness — poll every 30s so a STALE BUILD banner appears when
  // source has changed without a rebuild. Prevents false "done" claims.
  // Paused while the window is hidden; it checks once when it shows again.
  const pageVisible = usePageVisible()
  const [buildHealth, setBuildHealth] = useState(null)
  const [dismissedBuildHash, setDismissedBuildHash] = useState(null)
  const [rebuilding, setRebuilding] = useState(false)
  const [rebuildLog, setRebuildLog] = useState([])
  const [rebuildDone, setRebuildDone] = useState(false)
  useEffect(() => {
    if (!pageVisible) return
    const check = () => fetch('/api/health/build')
      .then(r => r.json()).then(setBuildHealth).catch(() => {})
    check()
    const t = setInterval(check, 30000)
    return () => clearInterval(t)
  }, [pageVisible])
  // Load favourites on mount
  useEffect(() => {
    collectionsApi.getFavourites().then(d => setFavourites(d.favourites || [])).catch(() => {})
  }, [])
  // Load snapshots from backend on mount
  useEffect(() => {
    collectionsApi.getSnapshots().then(d => {
      setSnapshots(d.snapshots || [])
      snapshotsLoaded.current = true
    }).catch(() => {
      // Leave saving locked: the list is still empty here, and saving it would
      // overwrite the snapshots the backend holds.
      notify('Could not load snapshots. Reload to try again.', 'error')
    })
  }, [])
  // Save snapshots to backend on change (only after initial load)
  useEffect(() => {
    if (!snapshotsLoaded.current) return
    collectionsApi.saveSnapshots(snapshots).catch(err => notify(failText('Saving snapshots', err), 'error'))
  }, [snapshots])
  // Load settings from backend on mount
  const [settingsLoaded, setSettingsLoaded] = useState(false)
  const lastSessionIdRef = useRef(localStorage.getItem('last-session-id') || '')
  useEffect(() => {
    settingsApi.getSettings().then(d => {
      if (d['detail-tab']) setDetailTab(d['detail-tab'])
      // Restore last view — backend survives app restart even when WKWebView clears localStorage
      if (d['last-view']) {
        const v = d['last-view']
        const valid = ['active', 'collections', 'stats', 'stacks', 'settings']
        if (valid.includes(v)) {
          setView(v)
          localStorage.setItem('active-view', v)
        }
      }
      // Store last session id for restoration once sessions list loads
      if (d['last-session-id']) {
        lastSessionIdRef.current = d['last-session-id']
        localStorage.setItem('last-session-id', d['last-session-id'])
      }
      // Restore grid settings that localStorage loses on WKWebView restart
      if (d['control-filter']) {
        setControlFilter(d['control-filter'])
        localStorage.setItem('control-filter', d['control-filter'])
      }
      if (d['status-filter']) {
        setStatusFilter(d['status-filter'])
        localStorage.setItem('status-filter', d['status-filter'])
      } else if (d['status-filter'] === '') {
        setStatusFilter(null)
        localStorage.removeItem('status-filter')
      }
      if (d['session-view-mode']) {
        const v = d['session-view-mode'] === 'list' ? 'cards' : d['session-view-mode']
        if (['cards', 'wall'].includes(v)) {
          setSessionViewMode(v)
          localStorage.setItem('session-view-mode', v)
        }
      } else {
        // No backend setting — apply device default now (deferred from useState)
        const isMobile = window.innerWidth <= 768
        const deviceKey = isMobile ? 'session-view-mode-mobile' : 'session-view-mode-desktop'
        const v = localStorage.getItem(deviceKey) || (isMobile ? 'cards' : 'wall')
        setSessionViewMode(v)
      }
      if (d['show-working'] !== undefined) {
        const v = d['show-working'] === '1'
        setShowWorking(v)
        if (v) localStorage.setItem('show-working', '1')
        else localStorage.removeItem('show-working')
      }
      if (d['show-credits'] !== undefined) {
        const v = d['show-credits'] === '1'
        setShowCredits(v)
        if (v) localStorage.setItem('show-credits', '1')
        else localStorage.removeItem('show-credits')
      }
      if (d['show-hidden'] !== undefined) {
        const v = d['show-hidden'] === '1'
        setShowHidden(v)
        if (v) localStorage.setItem('show-hidden', '1')
        else localStorage.removeItem('show-hidden')
      }
      if (d['show-crew'] !== undefined) {
        const v = d['show-crew'] !== '0'
        setShowCrew(v)
        localStorage.setItem('show-crew', v ? '1' : '0')
      }
      if (d['pane-theme']) {
        const v = d['pane-theme']
        if (v === 'dark' || v === 'light') {
          setPaneThemeApp(v)
          localStorage.setItem('pane-theme', v)
        }
      }
      if (d['chat-font-size'] && CHAT_FONT_PX[d['chat-font-size']]) {
        setChatFontSizeState(d['chat-font-size'])
        localStorage.setItem('chat-font-size', d['chat-font-size'])
      }
    }).catch(() => {}).finally(() => setSettingsLoaded(true))
  }, [])

  // Once sessions load and settings are ready, restore the last open session
  const sessionRestoredRef = useRef(false)
  useEffect(() => {
    if (sessionRestoredRef.current) return
    if (!settingsLoaded) return
    if (!sessions.length) return
    const id = lastSessionIdRef.current
    if (!id) return
    const match = sessions.find(s => s.id === id)
    if (match) {
      setSelected(match)
      sessionRestoredRef.current = true
    }
  }, [settingsLoaded, sessions])

  // When the wall-focused session finishes (→ idle/done), refresh the output
  const wallFocusedPrevStatus = useRef(null)
  useEffect(() => {
    if (!wallFocused) { wallFocusedPrevStatus.current = null; return }
    const live = sessions.find(s => s.id === wallFocused.id)
    if (!live) return
    const prev = wallFocusedPrevStatus.current
    const isNowDone = live.status === 'idle' || live.status === 'done'
    const wasActive = prev === 'thinking' || prev === 'running'
    if (isNowDone && wasActive) {
      api.getSession(live.id).then(d => { if (d.last_output) setWallOutput(d.last_output) })
    }
    wallFocusedPrevStatus.current = live.status
  }, [sessions, wallFocused])

  // Fetch collections for board view on mount if it was already active
  useEffect(() => {
    if (!wallGrouped) return
    fetch('/api/collections').then(r => r.json())
      .then(d => setWallCollections((d.collections || []).filter(c => c.source !== 'snapshot')))
      .catch(() => {})
  }, []) // eslint-disable-line react-hooks/exhaustive-deps

  // Auto-trigger summary for managed sessions that just went idle and have no summary yet.
  // Also fires for sessions that were already idle/done when first seen (e.g. after page reload).
  const prevSessionStatuses = useRef({})
  useEffect(() => {
    const prev = prevSessionStatuses.current
    sessions.forEach(s => {
      if (s.control !== 'managed') return
      if (s.summary) return
      const isNowIdle = s.status === 'idle' || s.status === 'done'
      const wasActive = prev[s.id] === 'thinking' || prev[s.id] === 'running'
      const isNewToUs = !(s.id in prev)
      if (isNowIdle && (wasActive || isNewToUs)) {
        api.summarize(s.id).catch(() => {})
      }
    })
    sessions.forEach(s => { prev[s.id] = s.status })
  }, [sessions])

  // A snapshot is of the list as it is right now, so it reads through the same
  // refresh the grid uses rather than fetching a second copy of it.
  const takeSnapshot = () => {
    setScanning(true)
    fetchSessions()
      .then(async list => {
        setScanning(false)
        const now = new Date()
        const timeStr = now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
        const dateStr = now.toLocaleDateString([], { month: 'short', day: 'numeric' })
        const activeSessions = list.filter(s => {
          if (!['thinking', 'running', 'awaiting-approval', 'idle'].includes(s.status)) return false
          if (s.status === 'idle' && s.updated_at) {
            const age = Date.now() - new Date(s.updated_at).getTime()
            if (age > 2 * 24 * 60 * 60 * 1000) return false
          }
          return true
        })
        if (!activeSessions.length) return
        // Create a collection instead of a local snapshot
        const name = `Snapshot ${dateStr} ${timeStr}`
        try {
          const col = await collectionsApi.createCollection(name, { source: 'snapshot' })
          if (col.error) { notify(col.error, 'error'); return }
          await Promise.all(activeSessions.map(s =>
            collectionsApi.addMember(col.collection.id, { session_id: s.id, cwd: s.cwd })
          ))
          notify(`Collection "${name}" created with ${activeSessions.length} sessions`, 'info')
          // Reload snapshots list so the Snapshots tab refreshes
          collectionsApi.getSnapshots().then(d => setSnapshots(d.snapshots || [])).catch(() => {})
        } catch {
          notify('Could not create snapshot collection', 'error')
        }
      })
      .catch(err => { setScanning(false); notify(failText('Snapshot', err), 'error') })
  }

  // Answering and replying from the grid, without opening anything. The detail
  // panel is where a session gets driven; it is the wrong place to be forced
  // into for one line of text or one yes. See CardReply for the reasoning.
  const sendToSession = (sessionId, text, attachments = []) =>
    api.sendInput(sessionId, text, attachments)
      .then(d => {
        if (d.error) { notify(`Send failed: ${d.error}`, 'error'); return false }
        // The card's status is derived from the pane, so nudge the list rather
        // than leaving it to say "your turn" at something now thinking.
        refreshBurst([400, 1200])
        return true
      })
      .catch(() => { notify('Send failed: backend unreachable', 'error'); return false })

  const respondPrompt = (sessionId, choice) =>
    api.respond(sessionId, choice)
      .then(d => {
        if (d.error) { notify(`Could not answer: ${d.error}`, 'error'); return false }
        refreshBurst([400, 1200])
        return true
      })
      .catch(() => { notify('Could not answer: backend unreachable', 'error'); return false })

  const handleDispatch = (request, { follow: followNew = false } = {}) => {
    setLauncherOpen(false)
    // Optimistic: insert a ghost card immediately so the user sees feedback in
    // under 50ms. The ghost has a unique nonce as its id. Once the server
    // returns (or errors), the ghost is removed and replaced by the real session
    // that will appear on the next poll.
    const nonce = `opt-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`
    const folderName = request.cwd ? request.cwd.split('/').pop() : ''
    // A blank "new chat" has no task text — show a label instead of the "…"
    // placeholder so the tab and card read sensibly until the real one lands.
    const display = request.task || request.label || '…'
    const ghost = {
      id: nonce,
      nonce,
      title: display,
      name: display === '…' ? '…' : display.slice(0, 40),
      folder: folderName,
      cwd: request.cwd || '',
      status: 'starting',
      control: 'starting',
      updated_at: new Date().toISOString(),
      kiro_profile: activeProfileName || undefined,
      _optimistic: true,
      _blank: !request.task,
    }
    addOptimistic(ghost)
    // Dispatched from the maximised detail view: select the ghost so the new
    // chat becomes the active tab in the same view instead of dropping back to
    // the grid. Once the real session lands on the next poll, its tab replaces
    // the ghost and the user selects it.
    // Follow the new chat when it came from a panel's "+" (side or maximised)
    // or from anywhere while maximised; a grid dispatch leaves the view alone.
    const follow = followNew || expanded
    if (follow) {
      selectSession(ghost)
      setNewChat({ ghostId: nonce, nonce: '', id: '', outbox: [], sending: false, sentAt: 0 })
    }
    api.dispatch(request)
      .then(d => {
        resolveOptimistic(nonce, d.error ? {} : { nonce: d.nonce, id: d.id })
        if (d.error) {
          if (follow) setNewChat(c => c?.ghostId === nonce ? null : c)
          notify(`Dispatch failed: ${d.error}`, 'error')
          return
        }
        // The spawn returns before kiro-cli has an id: keep the nonce so the
        // view can follow `pending:<nonce>` and then the real session.
        if (follow) setNewChat(c => c?.ghostId === nonce ? { ...c, nonce: d.nonce || '', id: d.id || '' } : c)
        fetchSessions()
        refreshBurst([800, 2000, 4000, 8000])
      })
      .catch(() => {
        rejectOptimistic(nonce)
        if (follow) setNewChat(c => c?.ghostId === nonce ? null : c)
        notify('Dispatch failed: backend unreachable', 'error')
      })
  }

  // The "+" tab in the maximised view: start a fresh, empty session (no task
  // prompt) in the same working directory and drop it in as a new tab. The
  // backend spawns `kiro-cli chat` with no initial message; the user types the
  // first turn in the new tab. Reuses handleDispatch so the ghost/select/swap
  // behaviour is identical to a normal dispatch.
  const handleNewChat = (cwd) => {
    const dir = cwd || cwdSuggestion?.path || ''
    handleDispatch({ task: '', label: 'New chat', cwd: dir, allow_empty: true }, { follow: true })
  }

  const handleKillSession = async (sessionId, e) => {
    if (e) e.stopPropagation()
    const s = sessions.find(x => x.id === sessionId)
    // Crew sessions can't be killed — dismiss (archive) them instead
    if (s?.control === 'crew') {
      removeSession(sessionId)
      if (selected?.id === sessionId) setSelected(null)
      api.dismissSession(sessionId)
        .then(d => {
          if (d.error) { notify(`Could not dismiss: ${d.error}`, 'error'); restoreSession(sessionId) }
        })
        .catch(() => { notify('Could not dismiss: backend unreachable', 'error'); restoreSession(sessionId) })
      return
    }
    // Archived and foreign sessions have no process — delete files directly
    if (s?.control === 'archived' || s?.control === 'foreign') {
      const label = s ? (s.name || s.id) : sessionId
      const ok = await askConfirm(
        'Delete this session?',
        `"${(label || '').slice(0, 80)}" — the conversation files will be permanently deleted.`,
        'Delete',
      )
      if (!ok) return
      removeSession(sessionId)
      if (selected?.id === sessionId) selectSession(null)
      api.deleteSession(sessionId)
        .then(d => {
          if (d.error) { notify(`Could not delete: ${d.error}`, 'error'); restoreSession(sessionId) }
        })
        .catch(() => { notify('Could not delete: backend unreachable', 'error'); restoreSession(sessionId) })
      return
    }
    const label = s ? (s.name || s.id) : sessionId
    const ok = await askConfirm(
      'End this session?',
      `"${(label || '').slice(0, 80)}" — ` + (s?.control === 'managed'
        ? 'it will be asked to quit cleanly, so the conversation is kept and can be resumed later.'
        : 'its process will be signalled to stop. The conversation is kept and can be resumed later.'),
      'End session',
    )
    if (!ok) return
    // Hide it straight away: the clean quit happens in the background, and
    // leaving the card sitting there made closing feel broken.
    markKilling(sessionId)
    if (selected?.id === sessionId) setSelected(null)
    api.killSession(sessionId)
      .then(d => {
        if (d.error) {
          notify(`Could not end session: ${d.error}`, 'error')
          unmarkKilling(sessionId)
          return
        }
        notify('Session ending…')
      })
      .catch(() => {
        notify('Could not end session: backend unreachable', 'error')
        unmarkKilling(sessionId)
      })
      .finally(() => refreshBurst([500, 1500, 4000, 9000]))
  }

  // Skip askConfirm — used by wall tile which has its own inline confirm
  const killSessionDirect = (sessionId) => {
    markKilling(sessionId)
    if (selected?.id === sessionId) setSelected(null)
    api.killSession(sessionId)
      .then(d => {
        if (d.error) { notify(`Could not end session: ${d.error}`, 'error'); unmarkKilling(sessionId); return }
        notify('Session ending…')
      })
      .catch(() => { notify('Could not end session: backend unreachable', 'error'); unmarkKilling(sessionId) })
      .finally(() => refreshBurst([500, 1500, 4000, 9000]))
  }

  const handleRestartSession = async (sessionId, e) => {
    if (e) e.stopPropagation()
    // Preserve the current title through the restart window so the card
    // doesn't flash "Untitled" while kiro-cli is starting and hasn't written
    // its title yet. Inject a resolving ghost keyed by the session's cwd;
    // the ghost merge loop will overlay the saved title onto the real session
    // until kiro-cli writes its own.
    const existing = sessions.find(s => s.id === sessionId)
    if (existing?.title && existing.title !== 'Untitled') {
      addOptimistic({
        id: `restart-${sessionId}`,
        nonce: `restart-${sessionId}`,
        title: existing.title,
        name: existing.name || existing.title.slice(0, 40),
        cwd: existing.cwd || '',
        status: 'starting',
        control: 'starting',
        updated_at: new Date().toISOString(),
        _optimistic: false,
        _resolving: true,
      })
    }
    markKilling(sessionId)
    profilesApi.restartVisibleSessions([sessionId])
      .then(d => {
        unmarkKilling(sessionId)
        if (d.error) { notify(d.error, 'error'); return }
        const result = d.results?.[sessionId]
        if (result && result !== 'ok') { notify(`Restart failed: ${result}`, 'error'); return }
        notify('Session restarted', 'info')
        refreshBurst([800, 2000, 5000])
      })
      .catch(() => { unmarkKilling(sessionId); notify('Could not restart session', 'error') })
  }

  const handleCorrectSession = (sessionId) => {
    api.addCorrection(sessionId)
      .then(rec => {
        if (rec.ok) notify('Correction logged — open the session to confirm or withdraw', 'info')
        else notify(rec.error || 'Could not log correction', 'error')
      })
      .catch(() => notify('Backend unreachable', 'error'))
  }

  const handleCancelPending = async (nonce) => {
    const ok = await askConfirm(
      'Give up on this spawn?',
      'It never reported a session id. Its tmux session is killed if one is still ' +
      'running; anything it wrote to disk is kept and will show up as an archived session.',
      'Give up',
    )
    if (!ok) return
    api.cancelPending(nonce)
      .then(d => notify(d.error ? `Could not cancel: ${d.error}` : 'Spawn abandoned',
                        d.error ? 'error' : 'info'))
      .catch(() => notify('Could not cancel: backend unreachable', 'error'))
      .finally(() => fetchSessions())
  }

  const handleRestartHere = async (sessionId) => {
    const d = await api.restartHere(sessionId)
      .catch(() => ({ error: 'Network error' }))
    if (d.error) { notify(d.error, 'error'); return }
    notify('Session archived — fresh session started', 'info')
    fetchSessions()
    // Refresh favourites — backend may have added the new session if old was starred
    collectionsApi.getFavourites().then(fd => setFavourites(fd.favourites || [])).catch(() => {})
    const newId = d.new_session_id
    if (newId && newId.length > 8) {
      // Seed localStorage with transferred composer history + draft from backend prefs,
      // then switch to the new session so DetailPanel mounts with history already in place.
      loadHistoryFromPrefs(newId).catch(() => {}).finally(() => {
        setTimeout(() => {
          // Pass a minimal session object so selected.id is valid — full data arrives
          // on the next poll. DetailPanel falls back to fetching detail via the id.
          selectSession({ id: newId, title: '…', cwd: '', status: 'starting', control: 'managed' })
        }, 800)
      })
    }
  }

  const handleTakeover = async (session) => {
    const ok = await askConfirm(
      'Take over this session?',
      `"${(session.title || session.name || '').slice(0, 80)}" — this stops the running ` +
      'kiro-cli process and restarts it under tmux, continuing the same conversation. ' +
      'Unsaved terminal state is lost.',
      'Take over',
    )
    if (!ok) return
    notify('Taking over…')
    api.takeoverSession(session.id)
      .then(d => {
        if (d.error) notify(`Takeover failed: ${d.error}`, 'error')
        else notify('Session is now managed — you can send input')
      })
      .catch(() => notify('Takeover failed: backend unreachable', 'error'))
      .finally(() => refreshBurst([800, 2500, 5000]))
  }

  // Resume, say so, and open the session once the list shows it. Restore in
  // Collections used to fire the request and ignore the answer: an error was
  // silent, and a success left the user in Collections with nothing to see.
  const [openWhenListed, setOpenWhenListed] = useState(null)
  useEffect(() => {
    if (!openWhenListed) return
    const s = sessions.find(x => x.id === openWhenListed.id)
    if (!s) return
    // "Resumed" only once the session is really in the list: the backend can
    // start it while the list still fails, and claiming success then was false.
    setOpenWhenListed(null)
    notify(openWhenListed.already ? 'Already running' : 'Session resumed')
    changeView('active'); selectSession(s)
  }, [sessions, openWhenListed]) // eslint-disable-line react-hooks/exhaustive-deps
  const resumeAndOpen = (id, { onNotFound } = {}) => {
    unmarkKilling(id)  // ended a moment ago? show it again at once
    notify('Resuming…')
    return api.resumeSession(id)
      .then(d => {
        if (d.error && onNotFound && d.error.includes('not found')) return onNotFound()
        if (d.error) { notify(`Resume failed: ${d.error}`, 'error'); return }
        notify('Starting session…')
        setOpenWhenListed({ id, already: !!d.already_running })
        // Polls change `sessions`, which runs the effect above. If the session
        // never shows up, say so instead of going quiet.
        setTimeout(() => setOpenWhenListed(cur => {
          if (cur?.id !== id) return cur
          notify('The session started but has not shown up yet. It may still be loading; check Sessions in a minute.', 'error')
          return null
        }), 60000)
      })
      .catch(err => notify(err?.status ? `Resume failed: ${err.message}` : 'Resume failed: backend unreachable', 'error'))
      .finally(() => refreshBurst([800, 2500, 5000, 10000, 20000]))
  }
  const handleResumeSession = (session) => resumeAndOpen(session.id)

  const handleBranchSession = (sessionId) => {
    api.branchSession(sessionId)
      .then(d => { if (d?.error) notify(failText('Fork', d.error), 'error') })
      .catch(err => notify(failText('Fork', err), 'error'))
      .finally(() => refreshBurst([3000]))
  }

  const handleCmdBarAction = (action) => {
    if (action.action === 'resume' && action.session_id) {
      unmarkKilling(action.session_id)
      api.resumeSession(action.session_id)
        .then(d => {
          if (d.error) notify(failText('Resume', d.error), 'error')
          else notify('Session resumed')
        })
        .catch(err => notify(failText('Resume', err), 'error'))
        .finally(() => refreshBurst([800, 2500]))
    } else if (action.action === 'dispatch') {
      api.dispatch({ task: action.task || '', cwd: action.cwd || '' })
        .then(d => {
          if (d.error) notify(`Dispatch failed: ${d.error}`, 'error')
          else notify(`Launched: ${(action.task || '').slice(0, 50)}`)
        })
        .catch(err => notify(failText('Dispatch', err), 'error'))
        .finally(() => refreshBurst([800, 2500]))
    } else if (action.action === 'filter_project') {
      changeView('projects')
      if (!projectsData) loadProjects()
    } else if (action.action === 'search') {
      changeView('collections')
      changeCollectionSource('archive')
      setArchiveQuery(action.query || '')
      runArchiveSearch(action.query || '')
    }
  }

  const handleRestore = (sessionId) => resumeAndOpen(sessionId)

  const handleRestoreAll = (snap) => {
    if (!snap || snap.sessions.length === 0) return
    setRestoring(true)
    // Sequential with a gap: each resume spawns a process and waits for its
    // session id, so firing them all at once would race for correlation.
    let failed = 0
    const fail = () => { failed += 1 }
    snap.sessions.reduce((chain, s, i) => chain.then(() => new Promise(resolve => {
      setTimeout(() => {
        api.resumeSession(s.id).then(d => { if (d?.error) fail() }, fail).finally(resolve)
      }, i * 2000)
    })), Promise.resolve()).then(() => {
      setRestoring(false)
      if (failed) notify(partialFailText('Resume', failed, snap.sessions.length), 'error')
      refreshBurst([2000])
    })
  }

  const handleDeleteSnapshot = (snapId) => {
    collectionsApi.deleteCollection(snapId)
      .then(d => {
        if (d?.error) { notify(failText('Delete snapshot', d.error), 'error'); return }
        return collectionsApi.getSnapshots().then(d2 => setSnapshots(d2.snapshots || []))
      })
      .catch(err => notify(failText('Delete snapshot', err), 'error'))
  }

  // Immediate search — used for the initial tab load and programmatic calls.
  // A sequence counter drops any response that arrives after a newer request,
  // so a slow query for "cap" can't overwrite the results for "captain".
  const archiveSeq = useRef(0)
  const archiveTimer = useRef(null)
  const runArchiveSearch = (query) => {
    const seq = ++archiveSeq.current
    collectionsApi.searchArchive(query)
      .then(d => {
        if (seq !== archiveSeq.current) return  // stale response, ignore
        setArchiveResults(d.sessions || []); setArchiveTotal(d.total || 0); setArchiveError(null)
      })
      .catch(err => {
        if (seq !== archiveSeq.current) return
        // A timeout keeps what is on screen: an empty list would read as
        // "nothing matches", which is not what happened.
        if (isTimeout(err)) { setArchiveError('Search took too long. Try again, or narrow it down.'); return }
        setArchiveResults([]); setArchiveTotal(0); setArchiveError(err.message ? `Search failed: ${err.message}` : 'Search failed')
      })
  }

  // Keystroke-driven search: update the input immediately, debounce the network
  // call. Without this, typing "captain" fired seven requests; now only the
  // pause at the end hits the backend.
  const searchArchive = (query) => {
    setArchiveQuery(query)
    if (archiveTimer.current) clearTimeout(archiveTimer.current)
    archiveTimer.current = setTimeout(() => runArchiveSearch(query), 200)
  }
  const handleArchiveSearch = searchArchive

  // Load the archive list when its tab opens, not only when the search box is
  // focused. Without this the panel shows an empty list until the user clicks in.
  useEffect(() => {
    if (view === 'collections' && collectionSource === 'archive'
        && !archiveResults.length && !archiveQuery) {
      runArchiveSearch('')
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [view, collectionSource])

  const handleToggleArchiveSelect = (id) => {
    setArchiveSelected(prev => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id); else next.add(id)
      return next
    })
  }

  const handleSelectAllArchive = (results, allSelected) => {
    if (allSelected) {
      // Deselect all current results
      setArchiveSelected(prev => {
        const next = new Set(prev)
        results.forEach(s => next.delete(s.id))
        return next
      })
    } else {
      // Select all current results
      setArchiveSelected(prev => {
        const next = new Set(prev)
        results.forEach(s => next.add(s.id))
        return next
      })
    }
  }

  const handleToggleProject = (name) => {
    setExpandedProjects(prev => {
      const next = new Set(prev)
      if (next.has(name)) next.delete(name); else next.add(name)
      return next
    })
  }

  const handleDeleteProject = async (cwd, name, count, e) => {
    if (e) e.stopPropagation()
    const ok = await askConfirm(
      `Delete all sessions in "${name}"?`,
      `${count} session${count === 1 ? '' : 's'} at or below ${cwd} will be permanently deleted.`,
      'Delete')
    if (!ok) return
    collectionsApi.deleteProjectSessions(cwd)
      .then(d => {
        if (d.error) { notify(d.error, 'error'); return }
        notify(`Deleted ${d.deleted?.length || 0} sessions`, 'info')
        loadProjects(true)
        fetchSessions()
      })
      .catch(() => notify('Could not delete project sessions', 'error'))
  }

  const handleToggleFavourite = (session) => {
    const isFav = favourites.some(f => f.id === session.id)
    if (isFav) {
      collectionsApi.removeFavourite(session.id)
        .then(() => setFavourites(prev => prev.filter(f => f.id !== session.id)))
        .catch(err => notify(failText('Removing the favourite', err), 'error'))
    } else {
      collectionsApi.addFavourite(session.id)
        .then(() => setFavourites(prev => [...prev, { id: session.id, title: session.title, cwd: session.cwd, cwd_display: session.cwd_display, name: session.name || '' }]))
        .catch(err => notify(failText('Adding the favourite', err), 'error'))
    }
  }

  const handleLaunchFavourite = (fav) => resumeAndOpen(fav.id, {
    // Session no longer exists: start a fresh session in the same folder.
    onNotFound: () => api.dispatch({ cwd: fav.cwd })
      .then(r => {
        if (r.error) notify(`Launch failed: ${r.error}`, 'error')
        else refreshBurst([1000, 3000])
      })
      .catch(err => notify(failText('Launch', err), 'error')),
  })

  // The backend refuses to delete a live session, and says so in a 200 body.
  // Resolves to the id when the session really is gone, null when it is not, so
  // callers only drop rows the server actually deleted.
  const deleteOneSession = (sessionId) =>
    api.deleteSession(sessionId)
      .then(d => {
        const err = errorOf(d)
        if (err) { notify(err, 'error'); return null }
        return sessionId
      })
      .catch(() => { notify('Delete failed', 'error'); return null })

  // Rows go at once; the ones the server refused come back where they were.
  const removeArchiveRows = (ids) => {
    let removed = []
    setArchiveResults(prev => {
      removed = prev.map((s, i) => [i, s]).filter(([, s]) => ids.has(s.id))
      return prev.filter(s => !ids.has(s.id))
    })
    ids.forEach(id => removeSession(id))
    return (keep) => {
      const back = removed.filter(([, s]) => keep.has(s.id))
      if (!back.length) return
      keep.forEach(id => restoreSession(id))
      setArchiveResults(prev => {
        const next = [...prev]
        for (const [i, s] of back) next.splice(Math.min(i, next.length), 0, s)
        return next
      })
    }
  }

  const handleDeleteArchive = (sessionId) => {
    const undo = removeArchiveRows(new Set([sessionId]))
    deleteOneSession(sessionId).then(gone => {
      if (!gone) undo(new Set([sessionId]))
    })
  }

  const handleBatchDelete = async () => {
    if (archiveSelected.size === 0) return
    if (!(await askConfirm('Delete selected sessions?', `${archiveSelected.size} sessions will be deleted.`, 'Delete'))) return
    const ids = [...archiveSelected]
    const undo = removeArchiveRows(new Set(ids))
    Promise.all(ids.map(deleteOneSession))
      .then(results => {
        const gone = new Set(results.filter(Boolean))
        undo(new Set(ids.filter(id => !gone.has(id))))
        // Anything the server refused stays selected, so a retry after ending
        // the session does not need the selection rebuilt by hand.
        setArchiveSelected(prev => new Set([...prev].filter(id => !gone.has(id))))
      })
  }

  const toggleArchiveSelect = (id) => {
    setArchiveSelected(prev => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const handleRenameArchive = (session) => {
    const newName = window.prompt('Rename session:', session.title)
    if (newName !== null && newName.trim() && newName !== session.title) {
      api.renameSession(session.id, newName.trim())
        .then(d => {
          if (d?.error) { notify(failText('Rename', d.error), 'error'); return }
          setArchiveResults(prev => prev.map(s => s.id === session.id ? { ...s, title: newName.trim() } : s))
        })
        .catch(err => notify(failText('Rename', err), 'error'))
    }
  }

  const handleDuplicateArchive = (session) => {
    fetch(`/api/sessions/${session.id}/duplicate`, { method: 'POST' })
      .then(r => r.json())
      .then(d => {
        if (d.error) { notify(failText('Duplicate', d.error), 'error'); return }
        // Switch to active view so the new session appears immediately
        setView('active')
      })
      .catch(err => notify(failText('Duplicate', err), 'error'))
  }

  const handleRunScript = async (script) => {
    if (script.confirm) {
      const ok = await askConfirm(
        `Run "${script.name}"?`,
        script.command,
        'Run'
      )
      if (!ok) return
    }
    const cwd = selected?.cwd
    if (!cwd) return
    scriptsApi.runScript(script.id, cwd)
      .then(d => {
        if (d.error) { notify(d.error, 'error'); return }
        setScriptOutput({ id: script.id, name: script.name, cwd })
      })
      .catch(() => notify('Could not start script', 'error'))
  }

  const active = sessions.filter(s => {
    // 'stalled' (link lost) waits on the user to reanimate it. 'error' is a
    // V3 turn that failed with the session still alive (acp_observer); a V1
    // lock with a dead pid is deleted by the next /api/sessions pass, so it
    // only flickers. Both need the user, so both stay.
    if (!['thinking', 'running', 'awaiting-approval', 'stalled', 'error', 'idle', 'starting'].includes(s.status)) return false
    // Hide machine-owned workers unless showHidden is on. Defaults: if
    // visible is undefined (old server), treat as true for safety.
    if (s.visible === false && !showHidden) return false
    // Hide crew sessions when showCrew is off.
    if (s.control === 'crew' && !showCrew) return false
    return true
  })

  // Group sessions sharing a group_id into synthetic group cards.
  // Workers (visible:false) that passed the filter above are children.
  const { groupedActive, groupMap } = (() => {
    const groups = {}  // group_id -> [session, ...]
    const ungrouped = []
    for (const s of active) {
      if (s.group_id) {
        if (!groups[s.group_id]) groups[s.group_id] = []
        groups[s.group_id].push(s)
      } else {
        ungrouped.push(s)
      }
    }
    const groupCards = Object.entries(groups).map(([gid, members]) => {
      // Aggregate state: worst status wins
      const statusPriority = ['awaiting-approval', 'error', 'stalled', 'thinking', 'running', 'idle', 'starting']
      const status = statusPriority.find(p => members.some(m => m.status === p)) || members[0].status
      const primary = members.find(m => m.role === 'primary') || members[0]
      return {
        ...primary,
        id: gid,
        _isGroupCard: true,
        _members: members,
        group_id: gid,
        title: `[Group] ${primary.title || gid}`,
        status,
        workerCount: members.length,
        handoverable: false,
      }
    })
    const result = [...ungrouped, ...groupCards]
    return { groupedActive: result, groupMap: groups }
  })()

  const shownActive = groupedActive.filter(s => {
    // A session still starting will become managed — treat it as managed for filter purposes.
    const effectiveControl = s.control === 'starting' ? 'managed' : s.control
    return (
      !killing.has(s.id) &&
      matchesStatusFilter(s, statusFilter) &&
      // Group cards have no single control value — show in all views.
      (controlFilter === 'all' || effectiveControl === controlFilter || s._isGroupCard) &&
      (!folderFilter || s.cwd === folderFilter || s._isGroupCard)
    )
  })

  // Annotate with is_favourite so cards can show the star and sort to top.
  const favSet = new Set(favourites.map(f => f.id))
  const shownActiveWithFav = shownActive.map(s => ({ ...s, is_favourite: favSet.has(s.id) }))

  // Sessions filtered out by any active filter — shown as "(N hidden)" next to
  // the active tab label so the count is always visible without expanding.
  const hiddenCount = active.length - shownActive.length

  // Debounce the awaiting-approval → "Needs you" signal to suppress false
  // positives from auto-approved tool calls. A session only counts as needing
  // attention after it has been in awaiting-approval for APPROVAL_ATTENTION_DELAY_MS
  // without resolving. Auto-approved calls (trust TTL, deny rules) clear within
  // one poll cycle (~2s) and never make it into the stable set.
  const APPROVAL_ATTENTION_DELAY_MS = 1500
  const awaitingFirstSeenRef = useRef(new Map()) // id → timestamp when first seen awaiting
  const [stableAwaitingIds, setStableAwaitingIds] = useState(new Set())

  // Derive a stable key from the IDs currently awaiting approval.
  // shownActiveWithFav is a new array reference every render (.map creates new
  // objects), so using it as a useEffect dependency caused an infinite
  // setState → re-render → new ref → re-run loop. A sorted ID string only
  // changes when the set of awaiting sessions actually changes.
  const awaitingKey = shownActiveWithFav
    .filter(s => s.status === 'awaiting-approval')
    .map(s => s.id)
    .sort()
    .join(',')

  useEffect(() => {
    const nowAwaiting = new Set(awaitingKey ? awaitingKey.split(',') : [])
    // Drop sessions that are no longer awaiting
    for (const id of awaitingFirstSeenRef.current.keys()) {
      if (!nowAwaiting.has(id)) awaitingFirstSeenRef.current.delete(id)
    }
    // Record first-seen time for new awaiting sessions
    const now = Date.now()
    for (const id of nowAwaiting) {
      if (!awaitingFirstSeenRef.current.has(id)) awaitingFirstSeenRef.current.set(id, now)
    }
    // Stable = awaiting for longer than the delay
    const computeNext = () => new Set(
      [...awaitingFirstSeenRef.current.entries()]
        .filter(([, t]) => Date.now() - t >= APPROVAL_ATTENTION_DELAY_MS)
        .map(([id]) => id)
    )
    const apply = () => setStableAwaitingIds(prev => {
      const next = computeNext()
      // Only update state if the set actually changed — avoids re-render when
      // the timer fires but nothing graduated to stable yet.
      if (prev.size === next.size && [...next].every(id => prev.has(id))) return prev
      return next
    })
    apply()
    // This effect only re-runs when awaitingKey changes. A session that enters
    // awaiting-approval and then just sits there never changes the key again, so
    // without a timer it would never graduate to "stable" — the badge would
    // either never light for it, or (paired with the separately-polled held
    // path) flip between two counts. Schedule one re-evaluation past the delay.
    const timer = setTimeout(apply, APPROVAL_ATTENTION_DELAY_MS + 50)
    return () => clearTimeout(timer)
  }, [awaitingKey]) // eslint-disable-line react-hooks/exhaustive-deps

  // Three bands: Needs you (needs:true), Working (running/thinking/etc.),
  // Review (reviewed:true — idle sessions that have finished and are ready to read).
  const { needsYou: needsYouRaw, working: workingRaw } = partitionByAttention(shownActiveWithFav, heldBySession, stableAwaitingIds)
  // Starred sessions float to the top within each partition.
  const sortFav = arr => [...arr.filter(({s}) => s.is_favourite), ...arr.filter(({s}) => !s.is_favourite)]
  const needsYou = sortFav(needsYouRaw)
  // Split the non-needs partition into active workers vs idle-reviewed sessions.
  const working = sortFav(workingRaw.filter(({ a }) => !a.reviewed))
  const review = sortFav(sortRows(workingRaw.filter(({ a }) => a.reviewed), reviewSort))
  const visibleSessionIds = shownActiveWithFav.filter(s => s.id && !s.nonce).map(s => s.id)
  // Keyboard moves through the rows in the order they are shown.
  useRowKeys(
    view === 'active' && sessionViewMode !== 'wall' ? [...needsYou, ...(showWorking ? working : []), ...review] : [],
    selected, selectSession, openFull)

  const badgeCount = dockBadgeCount(needsYou)

  // Dock badge — approvals and errors, excluding ordinary idle sessions.
  //
  // The tile is a persistent OS artifact: it survives a backend restart, a
  // window close, and a tab that stopped re-rendering. Writing it only when the
  // count *changes* therefore lets it go stale — the true count drops to 0 but
  // no transition is observed, so the old number sticks on the dock. So this
  // re-asserts the current count on a heartbeat and whenever the window is shown
  // again, not just on change. The backend dedupes against the last applied
  // label (_set_badge_native), so re-posting an unchanged count is a no-op there
  // and costs nothing.
  //
  // While the window is hidden the heartbeat stops. The session list and
  // approvals still arrive (pushed, or by the slow hidden poll), so a change
  // in the count still re-runs this effect and is pushed at once; showing the
  // window pushes again.
  //
  // While the event stream is live the heartbeat is skipped: the stream
  // reports the tile's label instead (the effect below), and a mismatch is
  // put right once per connection, a backend restart included.
  const badgeCountRef = useRef(badgeCount)
  badgeCountRef.current = badgeCount
  useEffect(() => {
    const count = badgeCount
    const push = () => postBadge(count)
    push()
    if (!pageVisible) return
    const beat = setInterval(() => { if (!events.streamLive()) push() }, 5000)
    return () => clearInterval(beat)
  }, [badgeCount, pageVisible])

  // The label on the Dock tile, as the server last applied it. Without a
  // native Dock (dev, headless) it says so and there is nothing to correct.
  // Checked once per connection, on the first label after `hello`: two pages
  // whose counts differ (the app window and the phone) would otherwise each
  // put the tile back to their own count on every label the other set. A
  // change in this page's own count still posts through the effect above.
  useEffect(() => {
    let check = false
    const offHello = events.subscribe('hello', () => { check = true })
    const offBadge = events.subscribe('badge', tile => {
      if (!check) return
      check = false
      if (!tile || !tile.native) return
      const count = badgeCountRef.current
      if (tile.label !== badgeLabel(count)) postBadge(count)
    })
    return () => { offHello(); offBadge() }
  }, [])

  // Back / forward, as in a browser or the Claude app. A step is a place:
  // a view, or a session open in it. Ghost and pending ids of a chat still
  // starting are skipped, so its real id lands as one step.
  const [hist, setHist] = useState({ stack: [], idx: -1 })
  const here = `${view}|${selected?.id || ''}`
  const herePassing = /^(opt-|pending:)/.test(selected?.id || '')
  useEffect(() => {
    if (herePassing) return
    setHist(h => {
      if (h.stack[h.idx] === here) return h
      const stack = [...h.stack.slice(0, h.idx + 1), here].slice(-50)
      return { stack, idx: stack.length - 1 }
    })
  }, [here, herePassing])
  const reachable = (loc) => {
    const id = loc.split('|')[1]
    return !id || sessions.some(x => x.id === id)
  }
  const historyGo = (delta) => {
    let idx = hist.idx + delta
    // Skip sessions that are gone since; their step has nothing to show.
    while (hist.stack[idx] && !reachable(hist.stack[idx])) idx += delta
    const loc = hist.stack[idx]
    if (!loc) return
    const [v, id] = loc.split('|')
    setHist(h => ({ ...h, idx }))
    setExpanded(false)
    if (id) {
      if (v !== view) changeView(v)
      selectSession(sessions.find(x => x.id === id))
    } else {
      if (selected) selectSession(null)
      if (v !== view) changeView(v)
    }
  }
  const canBack = hist.stack.slice(0, Math.max(hist.idx, 0)).some(reachable)
  const canForward = hist.stack.slice(hist.idx + 1).some(reachable)
  const historyGoRef = useRef(historyGo)
  historyGoRef.current = historyGo
  // ⌘[ / ⌘] step through it, ⌘\ shows or hides the sidebar.
  useEffect(() => {
    const onKey = (e) => {
      if (!e.metaKey || e.shiftKey || e.altKey || e.ctrlKey) return
      if (e.key === '[') { e.preventDefault(); historyGoRef.current(-1) }
      else if (e.key === ']') { e.preventDefault(); historyGoRef.current(1) }
      else if (e.key === '\\') { e.preventDefault(); toggleSidebar() }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [toggleSidebar])

  return (
    <div className={`app ${sidebarHidden ? 'app-sb-hidden' : ''}`}
         style={{ '--sb-w': `${sidebarWidth}px` }}>
      {!sidebarHidden && (
        <div className="sb-resize" role="separator" aria-orientation="vertical"
             aria-label="Sidebar width" aria-valuemin={SB_MIN_W} aria-valuemax={SB_MAX_W}
             aria-valuenow={sidebarWidth} tabIndex={0}
             title="Drag to resize, double-click to reset"
             onPointerDown={startSidebarResize}
             onDoubleClick={() => commitSidebarWidth(SB_DEFAULT_W)}
             onKeyDown={onSidebarResizeKey} />
      )}
      <div className="app-nav" role="toolbar" aria-label="Navigation">
        <button type="button" onClick={toggleSidebar}
                title={sidebarHidden ? 'Show sidebar (⌘\\)' : 'Hide sidebar (⌘\\)'}
                aria-label={sidebarHidden ? 'Show sidebar' : 'Hide sidebar'} aria-pressed={!sidebarHidden}>
          <IconSidebar size={17} />
        </button>
        <button type="button" onClick={() => historyGo(-1)} disabled={!canBack}
                title="Back (⌘[)" aria-label="Back">
          <IconChevronLeft size={17} />
        </button>
        <button type="button" onClick={() => historyGo(1)} disabled={!canForward}
                title="Forward (⌘])" aria-label="Forward">
          <IconChevronRight size={17} />
        </button>
      </div>
      {/* Claude-style shell: sessions and views live in the left rail, the
          main column shows the open session, or the current view when none is
          open. On a phone the rail becomes a drawer behind the menu button. */}
      <Sidebar
        view={view}
        onNav={(v) => {
          setExpanded(false)
          if (selected) selectSession(null)
          changeView(v)
          if (v === 'collections' && !projectsData) loadProjects()
          if (v === 'stats') { if (!stats) loadStats(); if (!allCorrections) fetch('/api/corrections').then(r=>r.json()).then(d=>setAllCorrections(d.corrections||[])).catch(()=>{}) }
        }}
        activeCount={active.length}
        needsYou={needsYou}
        working={working}
        review={review}
        selectedId={selected?.id}
        onSelect={(s) => { if (view !== 'active') changeView('active'); selectSession(s) }}
        onNew={() => {
          if (selected) { selectSession(null); setExpanded(false) }
          if (view !== 'active') changeView('active')
          setLauncherOpen(v => (selected || view !== 'active') ? true : !v)
        }}
        launcherOpen={launcherOpen && !selected && view === 'active'}
        onSnapshot={takeSnapshot}
        scanning={scanning}
        profileSlot={<ProfilePill visibleSessionIds={visibleSessionIds}
                       onProfileSwitch={() => settingsApi.getOptions().then(setOptions).catch(() => {})}
                       onCurrentProfile={setActiveProfileName} />}
        settingsOn={view === 'settings' && !selected}
        onSettings={() => {
          setExpanded(false)
          if (selected) selectSession(null)
          changeView(view === 'settings' && !selected ? 'active' : 'settings')
        }}
        mobileOpen={sidebarOpen}
        onCloseMobile={() => setSidebarOpen(false)}
        reviewSort={reviewSort}
        onSort={toggleReviewSort}
        showCredits={showCredits}
      />

      <div className="app-main">
      <header className="mobile-bar">
        <button type="button" className="mobile-bar-btn" onClick={() => setSidebarOpen(true)} aria-label="Open sidebar">
          <IconMenu size={18} />
          {needsYou.length > 0 && <span className="mobile-bar-badge">{needsYou.length}</span>}
        </button>
        <span className="mobile-bar-title">
          {/* An open session names itself in its own header just below. */}
          {selected ? ''
            : ({ active: 'Sessions', collections: 'Collections', stats: 'Stats', stacks: 'Stacks', settings: 'Settings' }[view] || 'Quarterdeck')}
        </span>
        <button type="button" className="mobile-bar-btn" aria-label="New session"
                onClick={() => { if (selected) selectSession(null); if (view !== 'active') changeView('active'); setLauncherOpen(true) }}>
          <IconPlus size={18} />
        </button>
      </header>

      {error && <div className="error-banner">{error}</div>}

      {buildHealth?.stale && !buildHealth?.dev_mode && buildHealth?.stale_reason !== dismissedBuildHash && (
        <div className="stale-build-banner">
          <span className="stale-build-icon">⚠</span>
          <span className="stale-build-msg" title={buildHealth.stale_reason}>
            Running build is behind main
            {buildHealth.changed_files?.length > 0 && (
              <>: {buildHealth.changed_files.length} file{buildHealth.changed_files.length !== 1 ? 's' : ''} changed on main since the build</>
            )}
          </span>
          {/* Rebuild builds only a clean main checkout; say why it would refuse
              instead of offering a button that fails. */}
          {buildHealth.rebuild_blocker && !rebuilding ? (
            <span className="stale-build-blocked" title={buildHealth.rebuild_blocker}>
              {buildHealth.rebuild_blocker}
            </span>
          ) : <button
            className="stale-build-action"
            disabled={rebuilding}
            onClick={() => {
              setRebuilding(true)
              setRebuildLog([])
              setRebuildDone(false)
              fetch('/api/build/rebuild', { method: 'POST' })
                .then(r => {
                  if (!r.ok) {
                    r.text().then(t => setRebuildLog([`✗ Request failed (${r.status}): ${t}`]))
                    setRebuilding(false)
                    return
                  }
                  const reader = r.body.getReader()
                  const decoder = new TextDecoder()
                  const pump = () => reader.read().then(({ done, value }) => {
                    if (done) { setRebuilding(false); return }
                    const text = decoder.decode(value)
                    const lines = text.split('\n').filter(Boolean)
                    setRebuildLog(prev => [...prev, ...lines])
                    if (lines.some(l => l.includes('__DONE__'))) {
                      setRebuildDone(true)
                      setRebuilding(false)
                    } else if (lines.some(l => l.includes('__ERROR__'))) {
                      setRebuilding(false)
                    } else {
                      pump()
                    }
                  })
                  pump()
                })
                .catch(e => { setRebuildLog([`✗ ${e.message}`]); setRebuilding(false) })
            }}
          >
            {rebuilding ? 'Building…' : 'Rebuild →'}
          </button>}
          <button
            className="stale-build-dismiss"
            title="Dismiss until next change"
            onClick={() => setDismissedBuildHash(buildHealth.stale_reason)}
          >✕</button>
        </div>
      )}

      {(rebuilding || rebuildLog.length > 0) && (
        <div className="rebuild-modal">
          <div className="rebuild-modal-header">
            <span>{rebuildDone ? '✓ Rebuild complete' : rebuilding ? 'Rebuilding…' : rebuildLog.some(l => l.includes('__ERROR__') || l.startsWith('✗')) ? '✗ Build failed' : 'Build output'}</span>
            {!rebuilding && (
              <button className="rebuild-modal-close" onClick={() => { setRebuildLog([]); setRebuildDone(false) }}>✕</button>
            )}
          </div>
          <pre className="rebuild-modal-log">
            {rebuildLog.filter(l => l !== '__DONE__' && l !== '__ERROR__').join('\n')}
          </pre>
        </div>
      )}

      {pendingApprovals.filter(a => (a.age || 0) >= 1.5).length > 0 && (() => {
        // Only show approvals that have been pending ≥1.5s — filters out auto-approved
        // calls (trust TTL, deny rules) that resolve within one poll cycle.
        const stableApprovals = pendingApprovals.filter(a => (a.age || 0) >= 1.5)
        return (
        <div className="approval-banner">
          <div className="approval-banner-header">
            <span className="approval-banner-title">
              🔧 {stableApprovals.length} tool call{stableApprovals.length > 1 ? 's' : ''} waiting for approval
            </span>
            <button
              className="approval-dismiss-all"
              onClick={dismissAll}
              title="Deny all and clear banner"
            >
              Dismiss all
            </button>
          </div>
          {stableApprovals.map(a => {
            const session = sessions.find(s => s.id === a.session_id)
            const sessionTitle = session?.title || a.session_id.slice(0, 8)
            const ageSec = Math.round(a.age || 0)
            // Extract a short preview from tool_input
            let inputPreview = ''
            if (a.tool_input && typeof a.tool_input === 'object') {
              const keys = Object.keys(a.tool_input)
              if (keys.length > 0) {
                const val = a.tool_input[keys[0]]
                const str = typeof val === 'string' ? val : JSON.stringify(val)
                inputPreview = str.length > 80 ? str.slice(0, 80) + '…' : str
              }
            }
            return (
              <div key={a.request_id} className="approval-item">
                <div className="approval-item-row">
                  <span className="approval-tool">
                    🔧 <strong>{a.tool_name && a.tool_name !== 'unknown' ? a.tool_name : 'tool call'}</strong>
                  </span>
                  <span className="approval-session">{sessionTitle}</span>
                  {ageSec > 0 && <span className="approval-age">{ageSec}s</span>}
                  <button className="approval-allow" onClick={() => respondApproval(a.session_id, a.request_id, true)}>Allow</button>
                  <button className="approval-deny" onClick={() => respondApproval(a.session_id, a.request_id, false)}>Deny</button>
                </div>
                {inputPreview && <div className="approval-input" title={JSON.stringify(a.tool_input)}>{inputPreview}</div>}
              </div>
            )
          })}
        </div>
        )
      })()}

      <div className={`main-layout${focusMode ? ' focus-mode' : ''}${selected && typeof selected === 'object' ? ' has-detail' : ''}`}>
        <div className="grid">
          {view === 'active' && (
            <>
              {/* Filter + view toolbar — one bar that holds control filter,
                  status filter chips, and the three view-mode buttons. */}
              <div className="active-toolbar">
                <div className="active-toolbar-filters">
                  {/* Control filter */}
                  {[
                    ['all', 'All'],
                    ['managed', CONTROL_NAMES.managed],
                    ['foreign', CONTROL_NAMES.foreign],
                    ['crew', CONTROL_NAMES.crew],
                  ].filter(([key]) => key !== 'crew' || showCrew).map(([key, label]) => {
                    const n = key === 'all' ? active.length : active.filter(s => s.control === key).length
                    const isActive = controlFilter === key
                    return (
                      <button key={key}
                              className={`control-filter-btn ${isActive ? 'active' : ''}`}
                              data-filter={key}
                              onClick={() => changeControlFilter(key)}>
                        {label} <span className="control-filter-count">{n}</span>
                        {isActive && hiddenCount > 0 && (
                          <span className="control-filter-hidden">({hiddenCount} hidden)</span>
                        )}
                      </button>
                    )
                  })}
                  {/* One status chip: Blocked (approval waiting or failed), the
                      same set the rows and the pill call Blocked. */}
                  <span className="toolbar-divider" />
                  {active.filter(isBlocked).length > 0 && (
                    <button
                      className={`status-chip ${statusFilter === 'awaiting-approval' ? 'active' : ''}`}
                      onClick={() => changeStatusFilter(statusFilter === 'awaiting-approval' ? null : 'awaiting-approval')}>
                      Blocked <span className="control-filter-count">{active.filter(isBlocked).length}</span>
                    </button>
                  )}
                  {showHidden && (
                  <button
                    className={`status-chip ${showCaptain ? 'active' : ''}`}
                    onClick={() => { toggleShowCaptain(); setTimeout(fetchSessions, 100) }}
                    title={showCaptain ? 'Showing captain/subagent sessions — click to hide' : 'Captain sessions hidden — click to show'}>
                    🧭 Captain
                  </button>
                  )}
                  {/* Folder filter — only rendered when there are 2+ distinct cwds */}
                  {(() => {
                    const folders = [...new Map(
                      active.filter(s => s.cwd).map(s => [s.cwd, s.folder || s.cwd.split('/').pop() || s.cwd])
                    ).entries()]
                    if (folders.length < 2) return null
                    return (
                      <>
                        <span className="toolbar-divider" />
                        <select
                          className={`folder-filter-select ${folderFilter ? 'active' : ''}`}
                          value={folderFilter || ''}
                          onChange={e => changeFolderFilter(e.target.value)}
                          title="Filter by folder"
                        >
                          <option value="">📁 All folders</option>
                          {folders.map(([cwd, label]) => (
                            <option key={cwd} value={cwd}>{label}</option>
                          ))}
                        </select>
                        {folderFilter && (
                          <button className="folder-filter-clear" onClick={() => changeFolderFilter(null)} title="Clear folder filter">✕</button>
                        )}
                      </>
                    )
                  })()}
                </div>
              </div>
              {/* Script chips — shown when selected session's cwd has scripts */}
              {scriptChips.length > 0 && selected?.cwd && (
                <div className="script-chips-bar">
                  <span className="script-chips-label">Scripts:</span>
                  {scriptChips.map(s => (
                    <button
                      key={s.id}
                      className="script-chip-btn"
                      onClick={() => handleRunScript(s)}
                      title={`${s.command}${s.confirm ? ' (asks before run)' : ''}`}
                    >
                      {s.confirm && <span className="script-chip-warn">⚠ </span>}
                      {s.name}
                    </button>
                  ))}
                </div>
              )}
              {/* Script output modal */}
              {scriptOutput && (
                <ScriptOutputPanel
                  scriptId={scriptOutput.id}
                  name={scriptOutput.name}
                  cwd={scriptOutput.cwd}
                  onClose={() => setScriptOutput(null)}
                />
              )} 
              {/* One prompt box at a time. The launcher is the quick line with
                  its options unfolded — showing both left two "what should the
                  agent do" fields on screen, only one of which was listening. */}
              {launcherOpen ? (
                <NewSessionLauncher options={options} onDispatch={handleDispatch} initialCwd={launcherCwd} onCancel={() => { setLauncherOpen(false); setLauncherCwd('') }}
                                    onOpenSession={selectSession} onResumeSession={handleResumeSession} />
              ) : (
                <QuickCreate onDispatch={handleDispatch} suggestion={cwdSuggestion} sessions={sessions} options={options}
                             onOpenSession={selectSession} onResumeSession={handleResumeSession} />
              )}
              {/* Focus mode: launcher is hidden but work still needs to start.
                  Clicking + exits focus mode and opens the launcher normally. */}
              <button
                className="focus-launch-btn"
                onClick={() => { setFocusMode(false); setLauncherOpen(true) }}
                title="New session (⌘↩)"
              >+</button>

              {/* Cards view (default) — needs-you / working / review bands */}
              {(sessionViewMode === 'cards' || sessionViewMode === null) && (
                <>
                  {needsYou.length > 0 && (
                    <>
                      {!focusMode && (
                        <div className="section-head section-head-needs">
                          <span className="section-title">Needs you</span>
                          <span className="section-count">{needsYou.length}</span>
                        </div>
                      )}
                      {focusMode ? (
                        <ul className="working-list">
                          {needsYou.map(({ s, a }) => (
                            <li key={s.id} className={`working-row working-row-needs ${selected?.id === s.id ? 'working-selected' : ''}`}
                                onClick={() => selectSession(s)}>
                              <span className="sb-dot sb-dot-wait" aria-hidden="true" />
                              <span className="working-name" title={s.title || ''}>{s.name}</span>
                              <span className="working-state">{a.action}</span>
                            </li>
                          ))}
                        </ul>
                      ) : (
                        <div className="cards cards-needs">
                          {needsYou.map(({ s, a }) => <SessionCard key={s.id} session={s} attention={a} onClick={selectSession} onOpenFull={openFull} isSelected={selected?.id === s.id} onKill={handleKillSession} onRestart={handleRestartSession} onCancelPending={handleCancelPending} onTakeover={handleTakeover} onAck={handleAckSession} notified={notifiedIds.has(s.id)} acked={ackedIds.has(s.id)} ending={killing.has(s.id)} held={heldBySession.get(s.id)} onRespondApproval={respondApproval} onRespondPrompt={respondPrompt} onSendText={sendToSession} onCorrect={handleCorrectSession} isFavourite={s.is_favourite} />)}
                        </div>
                      )}
                    </>
                  )}
                  {working.length > 0 && (
                    <>
                      <button className="section-head section-toggle"
                              onClick={() => changeShowWorking(!showWorking)}
                              title={showWorking ? 'Collapse' : 'Show what is running'}>
                        <span className="section-title">Working</span>
                        <span className="section-count">{working.length}</span>
                        <span className="section-chevron" aria-hidden="true">{showWorking ? <IconChevronDown size={14} /> : <IconChevronRight size={14} />}</span>
                      </button>
                      {showWorking && (
                        <ul className="working-list">
                          {working.map(({ s, a }) => (
                            <li key={s.id} className={`working-row ${selected?.id === s.id ? 'working-selected' : ''}`}
                                onClick={() => s.control !== 'starting' && selectSession(s)}
                                onDoubleClick={() => s.control !== 'starting' && openFull(s)}>
                              <span className="sb-dot sb-dot-run" aria-hidden="true" />
                              <span className="working-name" title={s.title || ''}>{s.name}</span>
                              {s.gated && <span className="card-gated" title="Tool calls held for approval">🔒</span>}
                              <span className="working-folder">{s.folder || showPath(s)}</span>
                              <span className="working-state">{a.action}</span>
                              <span className="working-time">{timeAgo(s.updated_at)}</span>
                              {s.nonce ? (
                                <button className="card-kill" title="Give up on this spawn"
                                        onClick={(e) => { e.stopPropagation(); handleCancelPending(s.nonce) }}>×</button>
                              ) : (
                                <button className="card-kill" disabled={killing.has(s.id)}
                                        title="End session (asks it to quit cleanly)"
                                        onClick={(e) => handleKillSession(s.id, e)}>
                                  {killing.has(s.id) ? '⟳' : '×'}
                                </button>
                              )}
                            </li>
                          ))}
                        </ul>
                      )}
                    </>
                  )}
                  {review.length > 0 && (
                    <>
                      <div className="section-head">
                        <span className="section-title">Done</span>
                        <span className="section-count">{review.length}</span>
                        <span className="review-sort">
                          {[['age', 'Recent'], ['cwd', 'Folder'], ['status', 'Status']].map(([key, label]) => (
                            <button key={key} className={`list-sort-btn${reviewSort.key === key ? ' active' : ''}`}
                                    title={`Sort by ${label.toLowerCase()}`}
                                    onClick={() => toggleReviewSort(key)}>
                              {label}{reviewSort.key === key ? (reviewSort.dir === 1 ? ' ↑' : ' ↓') : ''}
                            </button>
                          ))}
                        </span>
                      </div>
                      <ul className="working-list">
                        {review.map(({ s, a }) => (
                          <li key={s.id} className={`working-row working-row-review ${selected?.id === s.id ? 'working-selected' : ''}`}
                              onClick={() => s.control !== 'starting' && selectSession(s)}
                              onDoubleClick={() => s.control !== 'starting' && openFull(s)}>
                            <span className="sb-dot" aria-hidden="true" />
                            <span className="working-name" title={s.title || ''}>{s.name}</span>
                            {s.gated && <span className="card-gated" title="Tool calls held for approval">🔒</span>}
                            <span className="working-folder">{s.folder || showPath(s)}</span>
                            <span className="working-state">{a.action}</span>
                            <span className="working-time">{timeAgo(s.updated_at)}</span>
                            {s.nonce ? (
                              <button className="card-kill" title="Give up on this spawn"
                                      onClick={(e) => { e.stopPropagation(); handleCancelPending(s.nonce) }}>×</button>
                            ) : (
                              <button className="card-kill" disabled={killing.has(s.id)}
                                      title="End session"
                                      onClick={(e) => handleKillSession(s.id, e)}>
                                {killing.has(s.id) ? '⟳' : '×'}
                              </button>
                            )}
                          </li>
                        ))}
                      </ul>
                    </>
                  )}
                </>
              )}

              {shownActiveWithFav.length === 0 && (
                <div className="empty">
                  {!sessionsLoaded && !error
                    ? 'Loading…'
                    : active.length === 0
                      ? <>No active sessions. Press <strong>+</strong> to launch one, or resume from Snapshots.</>
                      : <>No {controlFilter} sessions. <button className="link-btn" onClick={() => changeControlFilter('all')}>Show all {active.length}</button></>}
                </div>
              )}
              {shownActiveWithFav.length > 0 && sessionViewMode !== 'wall' && needsYou.length === 0 && working.length > 0 && review.length === 0 && (
                <div className="empty empty-calm">
                  Nothing needs you. {working.length} agent{working.length === 1 ? '' : 's'} working.
                </div>
              )}
            </>
          )}
          {view === 'collections' && (
            <Suspense fallback={viewLoading}>
              <CollectionsPanel
                archiveQuery={archiveQuery}
                archiveResults={archiveResults}
                archiveTotal={archiveTotal}
                archiveError={archiveError}
                archiveSelected={archiveSelected}
                onArchiveSearch={handleArchiveSearch}
                onToggleArchiveSelect={handleToggleArchiveSelect}
                onBatchDelete={handleBatchDelete}
                onDeleteArchive={handleDeleteArchive}
                onRenameArchive={handleRenameArchive}
                onSelectAllArchive={handleSelectAllArchive}
                onDuplicateArchive={handleDuplicateArchive}
                favourites={favourites}
                onToggleFavourite={handleToggleFavourite}
                onLaunchFavourite={handleLaunchFavourite}
                sessions={sessions}
                snapshots={snapshots}
                onRestoreAll={handleRestoreAll}
                onDeleteSnapshot={handleDeleteSnapshot}
                restoring={restoring}
                projectsData={projectsData}
                projectsLoading={projectsLoading}
                projectsError={projectsError}
                onLoadProjects={loadProjects}
                expandedProjects={expandedProjects}
                onToggleProject={handleToggleProject}
                onDeleteProject={handleDeleteProject}
                selected={selected}
                onSelectSession={selectSession}
                source={collectionSource}
                onChangeSource={changeCollectionSource}
              />
            </Suspense>
          )}
          {/* Weekly review first (roadmap 2b). It has its own fixed weeks and
              loads on its own, so it does not wait for the session stats. */}
          {view === 'stats' && (
            <div className="stats-panel stats-review-panel">
              <Suspense fallback={null}>
                <StatsCredits onOpenFolder={(cwd) => settingsApi.openFolder(cwd).catch(err => notify(failText('Open folder', err), 'error'))} />
              </Suspense>
            </div>
          )}
          {view === 'stats' && !stats && (statsErr
            ? <LoadError what="stats" onRetry={() => loadStats()} />
            : <div className="empty">Loading stats…</div>)}
          {view === 'stats' && stats && (
            <div className="stats-panel">
              <div className="stats-period-bar">
                {['7d', '30d', '90d', 'all'].map(p => (
                  <button key={p} className={`stats-period-btn ${statsPeriod === p ? 'active' : ''}`} onClick={() => { setStatsPeriod(p); loadStats(p) }}>{p === 'all' ? 'All Time' : p === '7d' ? '7 Days' : p === '30d' ? '30 Days' : '90 Days'}</button>
                ))}
                <button className={`stats-period-btn ${statsPeriod === 'custom' ? 'active' : ''}`} onClick={() => setStatsPeriod('custom')}>Custom</button>
                {statsPeriod === 'custom' && (
                  <span className="stats-date-range">
                    <input type="date" value={statsFrom} onChange={(e) => setStatsFrom(e.target.value)} />
                    <span>→</span>
                    <input type="date" value={statsTo} onChange={(e) => setStatsTo(e.target.value)} />
                    <button className="stats-period-btn active" onClick={() => loadStats('custom')}>Go</button>
                  </span>
                )}
              </div>

              <div className="stats-grid">
                <div className="stat-card">
                  <div className="stat-value">{stats.total_sessions}</div>
                  <div className="stat-label">Total Sessions</div>
                </div>
                <div className="stat-card">
                  <div className="stat-value">{stats.avg_duration_min}m</div>
                  <div className="stat-label">Avg Duration</div>
                </div>
                <div className="stat-card">
                  <div className="stat-value">{stats.messages_sampled}</div>
                  <div className="stat-label">Messages (recent 100)</div>
                </div>
              </div>

              <div className="stats-section">
                <h3 className="stats-title">Top Projects (by messages)</h3>
                <div className="stats-bars">
                  {stats.top_projects.map((p) => (
                    <div key={p.name} className="stats-bar-row clickable" onClick={() => { if (p.cwd) settingsApi.openFolder(p.cwd).catch(err => notify(failText('Open folder', err), 'error')) }}>
                      <span className="stats-bar-label" title={p.cwd}>{p.name}</span>
                      <div className="stats-bar-track">
                        <div className="stats-bar-fill" style={{ width: `${(p.messages / stats.top_projects[0].messages) * 100}%` }}></div>
                      </div>
                      <span className="stats-bar-count">{p.messages} msg / {p.sessions} sess</span>
                    </div>
                  ))}
                </div>
              </div>

              <div className="stats-section">
                <h3 className="stats-title">Monthly Activity
                  <span className="stats-toggle">
                    <button className={`stats-toggle-btn ${!statsShowMessages ? 'active' : ''}`} onClick={() => setStatsShowMessages(false)}>Sessions</button>
                    <button className={`stats-toggle-btn ${statsShowMessages ? 'active' : ''}`} onClick={() => setStatsShowMessages(true)}>Messages</button>
                  </span>
                </h3>
                <div className="stats-bars">
                  {(statsShowMessages ? (stats.monthly_messages || []) : stats.monthly_activity).map(([month, count]) => (
                    <div key={month} className="stats-bar-row">
                      <span className="stats-bar-label">{month}</span>
                      <div className="stats-bar-track">
                        <div className="stats-bar-fill monthly" style={{ width: `${(count / Math.max(...(statsShowMessages ? (stats.monthly_messages || []) : stats.monthly_activity).map(m => m[1]), 1)) * 100}%` }}></div>
                      </div>
                      <span className="stats-bar-count">{count}</span>
                    </div>
                  ))}
                </div>
              </div>

              <div className="stats-section">
                <h3 className="stats-title">Weekday Activity</h3>
                <div className="stats-weekdays">
                  {stats.weekday_activity.map(([day, count]) => (
                    <div key={day} className="stats-weekday">
                      <div className="stats-weekday-bar" style={{ height: `${(count / Math.max(...stats.weekday_activity.map(d => d[1]))) * 60}px` }}></div>
                      <span className="stats-weekday-label">{day}</span>
                    </div>
                  ))}
                </div>
              </div>

              <div className="stats-section">
                <h3 className="stats-title">Longest Sessions</h3>
                <div className="stats-list">
                  {stats.longest_sessions.map((s) => (
                    <div key={s.id} className="stats-list-row" onClick={() => selectSession({ id: s.id, title: s.title, cwd: s.cwd, cwd_display: s.cwd_display, status: 'done' })}>
                      <span className="stats-list-duration">{s.duration_min >= 60 ? `${Math.floor(s.duration_min/60)}h${s.duration_min%60}m` : `${s.duration_min}m`}</span>
                      <span className="stats-list-title">{s.title}</span>
                      <span className="stats-list-cwd" title={s.cwd}>{showPath(s)}</span>
                    </div>
                  ))}
                </div>
              </div>

              <div className="stats-section">
                <h3 className="stats-title">Top Tools (recent 100 sessions)</h3>
                <div className="stats-bars">
                  {stats.top_tools.map(([name, count]) => (
                    <div key={name} className="stats-bar-row">
                      <span className="stats-bar-label">{name}</span>
                      <div className="stats-bar-track">
                        <div className="stats-bar-fill tools" style={{ width: `${(count / stats.top_tools[0][1]) * 100}%` }}></div>
                      </div>
                      <span className="stats-bar-count">{count}</span>
                    </div>
                  ))}
                </div>
              </div>

              {stats.empty_sessions.length > 0 && (
                <div className="stats-section">
                  <h3 className="stats-title">Empty Sessions ({stats.empty_sessions.length}) <button className="stats-delete-all" onClick={async () => { if (await askConfirm('Delete empty sessions?', `${stats.empty_sessions.length} sessions will be deleted.`, 'Delete')) { Promise.all(stats.empty_sessions.map(s => deleteOneSession(s.id))).then(() => loadStats()) } }}>Delete All</button></h3>
                  <div className="stats-list">
                    {stats.empty_sessions.map((s) => (
                      <div key={s.id} className="stats-list-row">
                        <span className="stats-list-date">{s.created_at}</span>
                        <span className="stats-list-title">{s.title}</span>
                        <button className="archive-delete" onClick={() => { deleteOneSession(s.id).then(() => loadStats()) }}>×</button>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {allCorrections && allCorrections.length > 0 && (
                <div className="stats-section">
                  <h3 className="stats-title">⚑ Corrections ({allCorrections.filter(c=>c.status==='confirmed').length} confirmed)</h3>
                  <div className="corrections-dashboard">
                    {allCorrections.filter(c => c.status === 'confirmed').map(c => (
                      <div key={c.id} className="corrections-dash-row">
                        <div className="corrections-dash-meta">
                          <span className="correction-time">{new Date(c.ts * 1000).toLocaleString()}</span>
                          <span className="correction-seq" title="Message sequence number">seq {c.last_message_seq ?? '?'}</span>
                          <span className="correction-session" title={c.session_id}>{c.session_id.slice(0,8)}</span>
                        </div>
                        {c.note && <div className="corrections-dash-note">📝 {c.note}</div>}
                        {c.assistant_message && (
                          <details className="corrections-dash-msg">
                            <summary>What the agent said</summary>
                            <div className="corrections-dash-msg-body">{c.assistant_message.slice(0, 500)}{c.assistant_message.length > 500 ? '…' : ''}</div>
                          </details>
                        )}
                      </div>
                    ))}
                  </div>
                </div>
              )}

              <div className="stats-section cleanup-section">
                <h3 className="stats-title">🧹 Cleanup
                  <button className="stats-scan-btn" onClick={loadCleanupPreview} disabled={cleanupLoading}>
                    {cleanupLoading ? '⟳ Scanning…' : 'Scan for Zombies'}
                  </button>
                </h3>
                {cleanupPreview && (
                  <div className="cleanup-results">
                    <div className="cleanup-summary">
                      <span className="cleanup-stat">🧟 {cleanupPreview.summary.zombie_count} one-shot zombies</span>
                      <span className="cleanup-stat">💤 {cleanupPreview.summary.stale_count} stale (idle &gt;24h)</span>
                      {cleanupPreview.summary.total_cleanable > 0 && (
                        <button className="stats-delete-all" onClick={() => applyCleanup([...cleanupPreview.zombies.map(z => z.id), ...cleanupPreview.stale.map(s => s.id)])}>
                          Delete All ({cleanupPreview.summary.total_cleanable})
                        </button>
                      )}
                    </div>
                    {cleanupPreview.zombies.length > 0 && (
                      <div className="cleanup-group">
                        <h4 className="cleanup-group-title">One-shot sessions (0-1 turns, &lt;5 min)
                          <button className="stats-delete-all small" onClick={() => applyCleanup(cleanupPreview.zombies.map(z => z.id))}>Delete {cleanupPreview.zombies.length}</button>
                        </h4>
                        <div className="stats-list">
                          {cleanupPreview.zombies.slice(0, 10).map((z) => (
                            <div key={z.id} className="stats-list-row">
                              <span className="stats-list-date">{z.created_at}</span>
                              <span className="stats-list-title">{z.title}</span>
                              <span className="stats-list-meta">{z.turns} turns, {z.duration_min}m</span>
                              <button className="archive-delete" onClick={() => applyCleanup([z.id])}>×</button>
                            </div>
                          ))}
                          {cleanupPreview.zombies.length > 10 && (
                            <div className="stats-list-more">...and {cleanupPreview.zombies.length - 10} more</div>
                          )}
                        </div>
                      </div>
                    )}
                    {cleanupPreview.stale.length > 0 && (
                      <div className="cleanup-group">
                        <h4 className="cleanup-group-title">Stale sessions (idle &gt;24h)
                          <button className="stats-delete-all small" onClick={() => applyCleanup(cleanupPreview.stale.map(s => s.id))}>Delete {cleanupPreview.stale.length}</button>
                        </h4>
                        <div className="stats-list">
                          {cleanupPreview.stale.slice(0, 10).map((s) => (
                            <div key={s.id} className="stats-list-row">
                              <span className="stats-list-duration">{Math.round(s.hours_idle)}h idle</span>
                              <span className="stats-list-title">{s.title}</span>
                              <span className="stats-list-meta">{s.turns} turns</span>
                              <button className="archive-delete" onClick={() => applyCleanup([s.id])}>×</button>
                            </div>
                          ))}
                          {cleanupPreview.stale.length > 10 && (
                            <div className="stats-list-more">...and {cleanupPreview.stale.length - 10} more</div>
                          )}
                        </div>
                      </div>
                    )}
                    {cleanupPreview.summary.total_cleanable === 0 && (
                      <div className="cleanup-empty">✓ No zombie sessions found. Your session list is clean!</div>
                    )}
                  </div>
                )}
                {!cleanupPreview && (
                  <p className="cleanup-hint">Scans for sessions with 0-1 turns and &lt;5 min duration (subagent one-shots) and sessions idle for &gt;24 hours.</p>
                )}
              </div>
            </div>
          )}
          {view === 'settings' && (
            <Suspense fallback={viewLoading}>
              <SettingsPanel options={options} paneTheme={paneTheme} onTogglePaneTheme={togglePaneTheme} chatFontSize={chatFontSize} onChangeChatFontSize={changeChatFontSize} showCredits={showCredits} onChangeShowCredits={changeShowCredits} showHidden={showHidden} onChangeShowHidden={changeShowHidden} showCrew={showCrew} onChangeShowCrew={changeShowCrew} sessionViewMode={sessionViewMode} onChangeViewDefault={handleChangeViewDefault} />
            </Suspense>
          )}
          {view === 'stacks' && (
            <div className="stacks-panel">
              <StacksView onSelectSession={(s) => { selectSession(s); changeView('active') }} />
            </div>
          )}
        </div>
        <AttentionBar sessions={sessions} selectedId={selected?.id} onPick={selectSession} />
        <PaletteBar
          open={paletteOpen}
          onClose={() => setPaletteOpen(false)}
          favourites={favourites}
          onOpenSession={(id) => {
            const session = sessions.find(s => s.id === id)
            if (session) selectSession(session)
            else api.getSession(id).then(d => { if (!d.error) selectSession({ id, ...d }) })
          }}
          onCommand={(cmd) => {
            if (cmd.type === 'view') {
              changeView(cmd.view)
              if (cmd.view === 'collections' && !projectsData) loadProjects()
              if (cmd.view === 'stats' && !stats) loadStats()
            } else if (cmd.type === 'archive') {
              changeView('collections')
              changeCollectionSource('archive')
            } else if (cmd.type === 'new') {
              setLauncherOpen(true)
            } else if (cmd.type === 'organize') {
              setOrganizeOpen(true)
            } else if (cmd.type === 'ask') {
              setCmdBarOpen(true)
            }
          }}
        />
        <OrganizePanel
          open={organizeOpen}
          onClose={() => setOrganizeOpen(false)}
          onArchived={() => refreshBurst([800, 2500, 5000])}
        />
        <CommandBar open={cmdBarOpen} onClose={() => setCmdBarOpen(false)} onAction={handleCmdBarAction} onOpenSession={(id) => {
          // Find the session and open it in the detail panel
          const session = sessions.find(s => s.id === id)
          if (session) {
            selectSession(session)
          } else {
            // Session not in current list — fetch it
            api.getSession(id)
              .then(d => {
                if (!d.error) selectSession({ id, ...d })
              })
          }
        }} />
        {selected && typeof selected === 'object' && <DetailPanel session={sessions.find(s => s.id === selected.id) || selected} onClose={() => { 
          if (returnView) { changeSessionViewMode(returnView); setReturnView(null) }
          selectSession(null); setFocusMode(false)
        }} onTakeover={handleTakeover} onResume={handleResumeSession} onRefresh={fetchSessions} onSelect={selectSession} options={options} expanded={expanded} onToggleExpand={() => setExpanded(v => !v)} focusMode={focusMode} onToggleFocus={toggleFocus} paneTheme={paneTheme} sessions={shownActiveWithFav} onNewSession={(cwd) => { if (expanded) setExpanded(false); setLauncherOpen(true); if (cwd) setLauncherCwd(cwd) }} onNewChat={handleNewChat} earlyOutbox={inNewChat(selected.id) ? newChat.outbox : undefined} onEarlySend={inNewChat(selected.id) ? queueEarly : undefined} chatKey={inNewChat(selected.id) ? newChat.ghostId : undefined} onRestartHere={handleRestartHere} fromWall={returnView === 'wall'} favourites={favourites} onToggleFavourite={handleToggleFavourite} />}
        {/* Wall / ambient view overlay — big tiles, interactive, full screen */}
        {sessionViewMode === 'wall' && (() => {
          const wallSendInput = () => {
            const readyAtts = wallAttachments.filter(a => !a.uploading)
            if (!wallInput.trim() && readyAtts.length === 0) return
            if (!wallFocused) return
            const sent = wallInput.trim()
            api.sendInput(wallFocused.id, sent, readyAtts)
              .then(d => { if (d?.error) { notify(failText('Send', d.error), 'error'); setWallInput(cur => cur || sent) } })
              .catch(err => { notify(failText('Send', err), 'error'); setWallInput(cur => cur || sent) })
            setWallInput('')
            clearWallAttachments()
            // Keep sheet open so user can see response arrive — don't close
          }
          const focusedLive = wallFocused
            ? (shownActiveWithFav.find(s => s.id === wallFocused.id) || wallFocused)
            : null
          return (
            <div className="wall-overlay">
              <div className="wall-header">
                <div className="wall-header-stats">
                  <img src="/app/icon-32.png" alt="" className="wall-logo" />
                  <span className="wall-brand">Quarterdeck</span>
                  {[
                    { key: 'thinking', label: 'working', filter: s => s.status === 'thinking' || s.status === 'running' },
                    { key: 'waiting', label: 'blocked', filter: isBlocked },
                  ].map(({ key, label, filter }) => {
                    const count = shownActiveWithFav.filter(filter).length
                    return count > 0 ? (
                      <span key={key} className={`wall-stat wall-stat-${key}`}>{count} {label}</span>
                    ) : null
                  })}
                </div>
                <div className="wall-header-actions">
                  <ProfilePill visibleSessionIds={shownActiveWithFav.map(s => s.id)}
                          onProfileSwitch={() => settingsApi.getOptions().then(setOptions).catch(() => {})}
                          onCurrentProfile={setActiveProfileName} />
                  <button className="wall-new" title="New session (⌘↩)"
                          onClick={() => setLauncherOpen(true)}>+ <span className="wall-new-label">New session</span></button>
                  <button className="wall-settings" title="Settings"
                          onClick={() => { changeSessionViewMode('cards'); changeView('settings') }}>⚙</button>
                  <WallToggleBtn />
                </div>
              </div>
              {launcherOpen && (
                <div className="wall-launcher-wrap">
                  <NewSessionLauncher options={options} onDispatch={handleDispatch} onCancel={() => setLauncherOpen(false)}
                                      onOpenSession={selectSession} onResumeSession={handleResumeSession} />
                </div>
              )}
              {shownActiveWithFav.length === 0 ? (
                <div className="wall-empty">No active sessions</div>
              ) : wallGrouped ? (() => {
                // Group by collection; sessions in no collection go to "Other"
                const sessionIdSet = new Set(shownActiveWithFav.map(s => s.id))
                // Build column list: one per non-snapshot collection, plus "Other"
                const colMap = new Map() // colId -> { name, sessions: [] }
                for (const c of wallCollections) {
                  colMap.set(c.id, { name: c.name, sessions: [] })
                }
                const assigned = new Set()
                for (const c of wallCollections) {
                  for (const m of (c.members || [])) {
                    const sid = m.session_id || m.id
                    if (sid && sessionIdSet.has(sid)) {
                      colMap.get(c.id).sessions.push(shownActiveWithFav.find(s => s.id === sid))
                      assigned.add(sid)
                    }
                  }
                }
                // Sessions not in any collection → "Other" column
                const unassigned = shownActiveWithFav.filter(s => !assigned.has(s.id))
                const columns = [...colMap.values()].filter(c => c.sessions.length > 0)
                if (unassigned.length > 0) columns.push({ name: 'Other', sessions: unassigned })
                // Fallback: no collections defined → group by folder
                const fallback = columns.length === 0
                if (fallback) {
                  const seen = new Map()
                  for (const s of shownActiveWithFav) {
                    const key = s.folder || s.cwd || '—'
                    if (!seen.has(key)) seen.set(key, [])
                    seen.get(key).push(s)
                  }
                  for (const [name, sessions] of seen) columns.push({ name, sessions })
                }
                const makeTile = s => {
                  const cfg = STATUS_CONFIG[s.status] || STATUS_CONFIG.idle
                  const isLive = s.status === 'thinking' || s.status === 'running'
                  const isWaiting = s.status === 'awaiting-approval'
                  return (
                    <WallTile key={s.id} s={s} cfg={cfg} isLive={isLive} isWaiting={isWaiting} isFavourite={s.is_favourite}
                              focused={wallFocused?.id === s.id}
                              onFocus={() => {
                                if (window.innerWidth <= 768) {
                                  setWallFocused(s); setWallOutput('')
                                  api.getSession(s.id).then(d => {
                                    const last = d.output ? [...d.output].reverse().find(e => e.type === 'assistant' || e.role === 'assistant') : null
                                    setWallOutput(last?.text || s.last_message || s.last_output || '')
                                  }).catch(() => {})
                                } else { setReturnView('wall'); changeSessionViewMode('cards'); selectSession(s); setExpanded(true) }
                              }}
                              held={heldBySession.get(s.id)}
                              onRespondApproval={respondApproval}
                              onRestart={e => { e.stopPropagation(); handleRestartSession(s.id, e) }}
                              onKill={e => { e && e.stopPropagation(); killSessionDirect(s.id) }}
                              onOpenFull={s => { setReturnView('wall'); changeSessionViewMode('cards'); selectSession(s); setExpanded(true) }} />
                  )
                }
                return (
                  <div className="wall-board">
                    {columns.map(col => (
                      <div key={col.name} className="wall-board-col">
                        <div className="wall-board-col-header">
                          <span className="wall-board-col-name">{col.name}</span>
                          <span className="wall-board-col-count">{col.sessions.length}</span>
                        </div>
                        <div className="wall-board-col-tiles">
                          {col.sessions.map(makeTile)}
                        </div>
                      </div>
                    ))}
                  </div>
                )
              })() : (
                <div className="wall-grid">
                  {shownActiveWithFav.map(s => {
                    const cfg = STATUS_CONFIG[s.status] || STATUS_CONFIG.idle
                    const isLive = s.status === 'thinking' || s.status === 'running'
                    const isWaiting = s.status === 'awaiting-approval'
                    return (
                      <WallTile key={s.id} s={s} cfg={cfg} isLive={isLive} isWaiting={isWaiting} isFavourite={s.is_favourite}
                                focused={wallFocused?.id === s.id}
                                onFocus={() => {
                                  if (window.innerWidth <= 768) {
                                    // Mobile: open bottom sheet
                                    setWallFocused(s)
                                    setWallOutput('')
                                    api.getSession(s.id).then(d => {
                                      const last = d.output
                                        ? [...d.output].reverse().find(e => e.type === 'assistant' || e.role === 'assistant')
                                        : null
                                      setWallOutput(last?.text || s.last_message || s.last_output || '')
                                    }).catch(() => {})
                                  } else {
                                    setReturnView('wall')
                                    changeSessionViewMode('cards')
                                    selectSession(s)
                                    setExpanded(true)
                                  }
                                }}
                                onRestart={e => { e.stopPropagation(); handleRestartSession(s.id, e) }}
                                onKill={e => { e && e.stopPropagation(); killSessionDirect(s.id) }}
                                onOpenFull={s => {
                                  setReturnView('wall')
                                  changeSessionViewMode('cards')
                                  selectSession(s)
                                  setExpanded(true)
                                }}
                                held={heldBySession.get(s.id)}
                                onRespondApproval={respondApproval} />
                    )
                  })}
                </div>
              )}
              {focusedLive && (
                <div className="wall-sheet-backdrop" onClick={() => { setWallFocused(null); setWallOutput('') }}>
                  <div className="wall-sheet" onClick={e => e.stopPropagation()}>
                    <div className="wall-sheet-header">
                      <span className="wall-sheet-name">{wallFocused.name || wallFocused.folder}</span>
                      <button className="wall-sheet-close" onClick={() => { setWallFocused(null); setWallOutput('') }}>✕</button>
                    </div>
                    {wallOutput ? (
                      <div className="wall-sheet-message"><Markdown text={wallOutput} /></div>
                    ) : (
                      <div className="wall-sheet-empty">Loading…</div>
                    )}
                    <div className="wall-sheet-input-row">
                      {wallAttachments.length > 0 && (
                        <PasteAttachments attachments={wallAttachments} onRemove={removeWallAttachment} />
                      )}
                      <textarea
                        ref={wallInputRef}
                        className="wall-sheet-input"
                        placeholder="Reply…"
                        value={wallInput}
                        rows={2}
                        spellCheck={false}
                        autoCorrect="off"
                        autoCapitalize="off"
                        onChange={e => setWallInput(e.target.value)}
                        onPaste={onWallPaste}
                        onKeyDown={e => {
                          if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); wallSendInput() }
                          if (e.key === 'Escape') { setWallFocused(null); setWallOutput('') }
                        }}
                      />
                      <button className="wall-sheet-send" disabled={!wallInput.trim() && wallAttachments.length === 0} onClick={wallSendInput}>↵</button>
                    </div>
                  </div>
                </div>
              )}
            </div>
          )
        })()}
      </div>
      </div>
    </div>
  )
}
