// Right pane of an open session: one tool at a time (Session info, Files,
// Shell), picked from the icons at the right end of the session header.
// Info and Files load their own data here; the shell keeps living in
// DetailPanel (its tmux and xterm state belong to the panel) and is passed in
// as `shell`.
import { useCallback, useEffect, useRef, useState } from 'react'
import * as wsApi from '../api/workspace'
import * as profilesApi from '../api/profiles'
import { usePageVisible } from '../hooks/usePageVisible'
import { copyText, timeAgo } from '../utils'
import {
  IconInfo, IconFolder, IconTerminal, IconClose, IconBranch, IconUser, IconCpu,
  IconFile, IconRefresh, IconCopy, IconReveal, IconEye, IconEyeOff, IconAt,
  IconChevronRight,
} from './Icons'

export const RP_TOOLS = [
  { id: 'info', label: 'Session', title: 'Session info', Icon: IconInfo },
  { id: 'files', label: 'Files', title: 'Files', Icon: IconFolder },
  { id: 'shell', label: 'Shell', title: 'Shell', Icon: IconTerminal },
]

const CONTROL_LABEL = {
  managed: 'Started here',
  starting: 'Starting',
  foreign: 'Started elsewhere (read only)',
  acp: 'ACP',
  archived: 'Ended',
  crew: 'Crew',
}

const ago = (t) => { const a = timeAgo(t); return !a ? '' : a === 'now' ? 'just now' : `${a} ago` }
const folderName = (p) => (p || '').replace(/\/+$/, '').replace(/.*\//, '') || p || ''

function formatSize(n) {
  if (n == null) return ''
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`
  if (n < 1024 ** 3) return `${(n / 1024 / 1024).toFixed(1)} MB`
  return `${(n / 1024 ** 3).toFixed(1)} GB`
}

function Row({ icon, children, action, title }) {
  return (
    <div className="rp-row" title={title}>
      <span className="rp-row-icon">{icon}</span>
      <span className="rp-row-text">{children}</span>
      {action}
    </div>
  )
}

// ── Session info ────────────────────────────────────────────────────────
function InfoView({ session, onCompact, notify }) {
  const [ws, setWs] = useState(null)
  const [profile, setProfile] = useState(null)
  const sid = session?.id
  const pageVisible = usePageVisible()

  useEffect(() => { setWs(null) }, [sid])
  useEffect(() => {
    // Paused while the window is hidden; loads once when it shows again.
    if (!sid || !pageVisible) return
    let alive = true
    const load = () => wsApi.getWorkspace(sid)
      .then(d => { if (alive) setWs(d) })
      .catch(() => { if (alive) setWs({ error: 'unreachable' }) })
    load()
    // Branch and changed-file count move while an agent works.
    const iv = setInterval(load, 30000)
    return () => { alive = false; clearInterval(iv) }
  }, [sid, pageVisible])

  useEffect(() => {
    let alive = true
    profilesApi.currentProfile().then(p => { if (alive) setProfile(p) }).catch(() => {})
    return () => { alive = false }
  }, [sid])

  const cwd = ws?.cwd || session?.cwd || ''
  const git = ws?.git
  const pct = parseFloat(session?.context_pct)
  const hasPct = !Number.isNaN(pct)
  const model = session?.model || ''
  const effort = session?.effort || ''

  const reveal = () => wsApi.openFolder(cwd)
    .then(d => { if (d?.error) notify(d.error === 'local only' ? 'Finder opens only on this Mac' : d.error, 'error') })
    .catch(() => notify('Could not open the folder', 'error'))
  const copy = (text, what) => {
    Promise.resolve(copyText(text)).then(() => notify(`${what} copied`, 'info')).catch(() => {})
  }

  return (
    <div className="rp-scroll">
      <section className="rp-section">
        <h3 className="rp-h">Environment</h3>
        {cwd ? (
          <Row icon={<IconFolder />} title={cwd}
               action={<button className="rp-mini" onClick={reveal} aria-label="Open folder in Finder" title="Open in Finder"><IconReveal size={14} /></button>}>
            <span className="rp-strong">{folderName(cwd)}</span>
            <span className="rp-dim"> · {ws?.cwd_display || session?.cwd_display || cwd}</span>
          </Row>
        ) : (
          <Row icon={<IconFolder />}><span className="rp-dim">No folder</span></Row>
        )}
        <Row icon={<IconBranch />}>
          {ws == null ? <span className="rp-dim">…</span>
            : git?.branch ? (<>
                <span className="rp-strong rp-mono">{git.branch}</span>
                {git.detached && <span className="rp-dim"> · detached</span>}
                {git.changed > 0 && <span className="rp-dim"> · {git.changed} changed</span>}
              </>)
            : <span className="rp-dim">Not a git folder</span>}
        </Row>
        <Row icon={<IconUser />} title="The login new sessions use">
          {profile?.active_profile
            ? <><span className="rp-strong">{profile.active_profile}</span>{profile.drift && <span className="rp-warn"> · login drifted</span>}</>
            : <span className="rp-dim">{profile ? 'No profile chosen' : '…'}</span>}
        </Row>
        <Row icon={<IconCpu />}>
          {model || effort
            ? <><span className="rp-strong">{model || 'default model'}</span>{effort && <span className="rp-dim"> · effort {effort}</span>}</>
            : <span className="rp-dim">Model not reported</span>}
        </Row>
        {session?.agent && (
          <Row icon={<IconAt />}><span className="rp-dim">Agent </span><span className="rp-strong">{session.agent}</span></Row>
        )}
      </section>

      <section className="rp-section">
        <h3 className="rp-h">Context</h3>
        {hasPct ? (<>
          <div className="rp-ctx-line">
            <span className="rp-strong">{Math.round(pct)}% used</span>
            {onCompact && (
              <button className="rp-link" onClick={onCompact} title="Run /compact">Compact</button>
            )}
          </div>
          <div className={`rp-meter${pct >= 75 ? ' rp-meter-high' : pct >= 50 ? ' rp-meter-mid' : ''}`}
               role="meter" aria-valuenow={Math.round(pct)} aria-valuemin={0} aria-valuemax={100}
               aria-label="Context used">
            <span style={{ width: `${Math.min(100, Math.max(0, pct))}%` }} />
          </div>
          <p className="rp-note">Read from the session's status line.</p>
        </>) : (
          <p className="rp-note">Shown while the session runs here.</p>
        )}
      </section>

      <section className="rp-section">
        <h3 className="rp-h">Session</h3>
        <Row icon={<IconTerminal />}><span className="rp-dim">{CONTROL_LABEL[session?.control] || session?.control || '—'}</span></Row>
        <Row icon={<IconInfo />} title={session?.id}
             action={<button className="rp-mini" onClick={() => copy(session.id, 'Session ID')} aria-label="Copy session ID" title="Copy ID"><IconCopy size={14} /></button>}>
          <span className="rp-mono rp-dim">{(session?.id || '').slice(0, 13)}</span>
        </Row>
        {(session?.created_at || session?.updated_at) && (
          <p className="rp-note">
            {session.created_at && <>Started {ago(session.created_at)}</>}
            {session.created_at && session.updated_at && ' · '}
            {session.updated_at && <>updated {ago(session.updated_at)}</>}
          </p>
        )}
      </section>
    </div>
  )
}

// ── Files ───────────────────────────────────────────────────────────────
// Where each session's file list was left, so switching tools or sessions
// comes back to the same folder.
const lastFolder = new Map()

function FilesView({ session, onMention, notify }) {
  const sid = session?.id
  const [rel, setRel] = useState(() => lastFolder.get(sid) || '')
  const [hidden, setHidden] = useState(() => {
    try { return localStorage.getItem('rpane-hidden-files') === '1' } catch { return false }
  })
  const [data, setData] = useState(null)
  const [loading, setLoading] = useState(false)
  const reqRef = useRef(0)

  useEffect(() => { if (sid) lastFolder.set(sid, rel) }, [sid, rel])

  const load = useCallback(() => {
    if (!sid) return
    const n = ++reqRef.current
    setLoading(true)
    wsApi.listFiles(sid, rel, hidden)
      .then(d => {
        if (n !== reqRef.current) return
        // A folder that went away (or a stale remembered one) falls back to the root.
        if (d?.error && rel) { setRel(''); return }
        setData(d)
      })
      .catch(() => { if (n === reqRef.current) setData({ error: 'Could not load the folder' }) })
      .finally(() => { if (n === reqRef.current) setLoading(false) })
  }, [sid, rel, hidden])
  useEffect(() => { load() }, [load])

  const toggleHidden = () => setHidden(v => {
    try { localStorage.setItem('rpane-hidden-files', v ? '0' : '1') } catch { /* private window */ }
    return !v
  })

  const root = data?.root || session?.cwd || ''
  const parts = (data?.rel ?? rel).split('/').filter(Boolean)
  const fullPath = (name) => `${data?.path || root}/${name}`
  const relPath = (name) => [...parts, name].join('/')

  const reveal = (p) => wsApi.revealPath(p)
    .then(d => { if (d?.error) notify(d.error === 'local only' ? 'Finder opens only on this Mac' : d.error, 'error') })
    .catch(() => notify('Could not reveal the file', 'error'))
  const copy = (p) => Promise.resolve(copyText(p)).then(() => notify('Path copied', 'info')).catch(() => {})

  return (
    <div className="rp-files">
      <div className="rp-files-bar">
        <nav className="rp-crumbs" aria-label="Folder">
          <button className={`rp-crumb${parts.length ? '' : ' current'}`} onClick={() => setRel('')} title={root}>
            {folderName(root) || 'Folder'}
          </button>
          {parts.map((p, i) => (
            <span key={i} className="rp-crumb-wrap">
              <IconChevronRight size={12} className="rp-crumb-sep" />
              <button className={`rp-crumb${i === parts.length - 1 ? ' current' : ''}`}
                      onClick={() => setRel(parts.slice(0, i + 1).join('/'))}>{p}</button>
            </span>
          ))}
        </nav>
        <button className={`rp-mini${hidden ? ' on' : ''}`} onClick={toggleHidden}
                aria-pressed={hidden} aria-label={hidden ? 'Hide dotfiles' : 'Show dotfiles'}
                title={hidden ? 'Hide dotfiles' : 'Show dotfiles'}>
          {hidden ? <IconEye size={14} /> : <IconEyeOff size={14} />}
        </button>
        <button className="rp-mini" onClick={load} aria-label="Refresh" title="Refresh"><IconRefresh size={14} /></button>
      </div>
      <div className="rp-scroll rp-file-list" aria-busy={loading}>
        {data?.error && <p className="rp-note rp-pad">{data.error}</p>}
        {data && !data.error && data.entries.length === 0 && (
          <p className="rp-note rp-pad">Empty folder{data.hidden ? ` · ${data.hidden} hidden` : ''}</p>
        )}
        {data && !data.error && data.entries.map(e => (
          <div key={e.name} className={`rp-file${e.dir ? ' dir' : ''}`}>
            <button className="rp-file-main"
                    onClick={() => e.dir ? setRel(relPath(e.name)) : onMention?.(relPath(e.name))}
                    title={e.dir ? `Open ${e.name}` : `Add ${relPath(e.name)} to the message`}>
              <span className="rp-row-icon">{e.dir ? <IconFolder /> : <IconFile />}</span>
              <span className="rp-file-name">{e.name}{e.link ? ' ↗' : ''}</span>
              {!e.dir && <span className="rp-file-meta">{formatSize(e.size)}</span>}
            </button>
            <span className="rp-file-actions">
              {onMention && (
                <button className="rp-mini" onClick={() => onMention(relPath(e.name))}
                        aria-label={`Add ${e.name} to the message`} title="Add to message"><IconAt size={14} /></button>
              )}
              <button className="rp-mini" onClick={() => copy(fullPath(e.name))}
                      aria-label={`Copy path of ${e.name}`} title="Copy path"><IconCopy size={14} /></button>
              <button className="rp-mini" onClick={() => reveal(fullPath(e.name))}
                      aria-label={`Show ${e.name} in Finder`} title="Show in Finder"><IconReveal size={14} /></button>
            </span>
          </div>
        ))}
        {data?.truncated && (
          <p className="rp-note rp-pad">Showing {data.entries.length} of {data.total}.</p>
        )}
        {data && !data.error && data.entries.length > 0 && data.hidden > 0 && !hidden && (
          <p className="rp-note rp-pad">{data.hidden} hidden</p>
        )}
      </div>
    </div>
  )
}

// ── Pane frame ──────────────────────────────────────────────────────────
export default function RightPane({
  tool, onTool, onClose, session, shell, onCompact, onMention, notify,
  width, onResizeStart, onResizeKey, onResizeReset,
}) {
  const current = RP_TOOLS.find(t => t.id === tool) || RP_TOOLS[0]

  // Escape closes the sheet on phones, where it covers the transcript.
  useEffect(() => {
    if (!window.matchMedia?.('(max-width: 768px)').matches) return
    const h = (e) => { if (e.key === 'Escape') onClose() }
    document.addEventListener('keydown', h)
    return () => document.removeEventListener('keydown', h)
  }, [onClose])

  return (<>
    <div className="rp-scrim" onClick={onClose} aria-hidden="true" />
    <aside className="rp" aria-label={current.title}>
      <div className="rp-resize" role="separator" aria-orientation="vertical"
           aria-label="Resize pane" aria-valuenow={width} tabIndex={0}
           onPointerDown={onResizeStart} onKeyDown={onResizeKey} onDoubleClick={onResizeReset}
           title="Drag to resize · double-click to reset" />
      {/* Phones get the tool switch inside the sheet; on desktop the session
          header icons do this job. */}
      <div className="rp-head">
        <div className="rp-tabs" role="tablist">
          {RP_TOOLS.map(t => (
            <button key={t.id} role="tab" aria-selected={t.id === current.id}
                    className={`rp-tab${t.id === current.id ? ' active' : ''}`}
                    onClick={() => onTool(t.id)}>
              <t.Icon size={15} /> {t.label}
            </button>
          ))}
        </div>
        <button className="rp-mini rp-close" onClick={onClose} aria-label="Close pane" title="Close"><IconClose size={15} /></button>
      </div>
      <div className="rp-body">
        {current.id === 'info' && <InfoView session={session} onCompact={onCompact} notify={notify} />}
        {current.id === 'files' && <FilesView key={session?.id} session={session} onMention={onMention} notify={notify} />}
        {current.id === 'shell' && <div className="rp-shell">{shell}</div>}
      </div>
    </aside>
  </>)
}
