import { useState } from 'react'
import { timeAgo } from '../utils'
import {
  IconPlus, IconChat, IconFolder, IconChart, IconLayers, IconGear, IconCamera, IconClose,
} from './Icons'

// Left rail, Claude-app style: brand, New session, the four views, then every
// live session grouped the way the user acts on them (Needs you, Working,
// Recent). Selecting a row opens it in the main area; the main area shows the
// selected view only while nothing is open.
const NAV = [
  ['active', 'Sessions', IconChat],
  ['collections', 'Collections', IconFolder],
  ['stats', 'Stats', IconChart],
  ['stacks', 'Stacks', IconLayers],
]

const RECENT_LIMIT = 30

function Row({ s, a, kind, selected, onSelect }) {
  const starting = s.control === 'starting'
  const dot = kind === 'needs'
    ? (s.status === 'error' ? 'sb-dot-error' : 'sb-dot-wait')
    : kind === 'working' ? 'sb-dot-run' : ''
  return (
    <button type="button"
            className={`sb-row ${selected ? 'sb-row-on' : ''} ${starting ? 'sb-row-starting' : ''}`}
            aria-current={selected ? 'true' : undefined}
            title={[s.title || s.name, a?.action].filter(Boolean).join(' · ')}
            onClick={() => !starting && onSelect(s)}>
      <span className={`sb-dot ${dot}`} aria-hidden="true" />
      <span className="sb-row-title">{s.name || s.title || s.folder || '…'}</span>
      {s.is_favourite && <span className="sb-row-fav" aria-label="Favourite">★</span>}
      <span className="sb-row-time">{kind === 'needs' && a?.action ? a.action : timeAgo(s.updated_at)}</span>
    </button>
  )
}

export default function Sidebar({
  view, onNav, activeCount, needsYou, working, review,
  selectedId, onSelect, onNew, launcherOpen,
  onSnapshot, scanning, profileSlot, onSettings, settingsOn,
  mobileOpen, onCloseMobile,
}) {
  const [showAll, setShowAll] = useState(false)
  const recent = showAll ? review : review.slice(0, RECENT_LIMIT)
  const pick = (s) => { onSelect(s); onCloseMobile?.() }

  return (
    <>
      {mobileOpen && <div className="sb-scrim" onClick={onCloseMobile} aria-hidden="true" />}
      <aside className={`sidebar ${mobileOpen ? 'sidebar-open' : ''}`} aria-label="Sessions and views">
        <div className="sb-brand">
          <img src="/app/icon-32.png" alt="" className="sb-logo" />
          <span className="sb-wordmark">Quarterdeck</span>
          <button type="button" className="sb-icon sb-close-mobile" onClick={onCloseMobile} aria-label="Close sidebar">
            <IconClose />
          </button>
        </div>

        <button type="button" className={`sb-new ${launcherOpen ? 'sb-new-on' : ''}`}
                onClick={() => { onNew(); onCloseMobile?.() }}
                title="Launch a new session (⌘↩)">
          <span className="sb-new-plus"><IconPlus size={14} /></span>
          New session
        </button>

        <nav className="sb-nav">
          {NAV.map(([key, label, Icon]) => (
            <button type="button" key={key}
                    className={`sb-nav-item ${view === key && !selectedId ? 'sb-nav-on' : ''}`}
                    onClick={() => { onNav(key); onCloseMobile?.() }}>
              <Icon />
              <span>{label}</span>
              {key === 'active' && activeCount > 0 && <span className="sb-nav-count">{activeCount}</span>}
            </button>
          ))}
        </nav>

        <div className="sb-list">
          {needsYou.length > 0 && (
            <section className="sb-group">
              <h2 className="sb-group-head sb-group-needs"><span>Needs you</span><span>{needsYou.length}</span></h2>
              {needsYou.map(({ s, a }) => (
                <Row key={s.id} s={s} a={a} kind="needs" selected={selectedId === s.id} onSelect={pick} />
              ))}
            </section>
          )}
          {working.length > 0 && (
            <section className="sb-group">
              <h2 className="sb-group-head"><span>Working</span><span>{working.length}</span></h2>
              {working.map(({ s, a }) => (
                <Row key={s.id} s={s} a={a} kind="working" selected={selectedId === s.id} onSelect={pick} />
              ))}
            </section>
          )}
          {review.length > 0 && (
            <section className="sb-group">
              <h2 className="sb-group-head"><span>Recent</span><span>{review.length}</span></h2>
              {recent.map(({ s, a }) => (
                <Row key={s.id} s={s} a={a} kind="review" selected={selectedId === s.id} onSelect={pick} />
              ))}
              {review.length > RECENT_LIMIT && (
                <button type="button" className="sb-more" onClick={() => setShowAll(v => !v)}>
                  {showAll ? 'Show fewer' : `Show all ${review.length}`}
                </button>
              )}
            </section>
          )}
          {needsYou.length + working.length + review.length === 0 && (
            <p className="sb-empty">No sessions yet. Start one with New session.</p>
          )}
        </div>

        <div className="sb-foot">
          <div className="sb-profile">{profileSlot}</div>
          <button type="button" className="sb-icon" onClick={onSnapshot} disabled={scanning}
                  title={scanning ? 'Saving snapshot…' : 'Snapshot open sessions'} aria-label="Snapshot open sessions">
            <IconCamera />
          </button>
          <button type="button" className={`sb-icon ${settingsOn ? 'sb-icon-on' : ''}`}
                  onClick={() => { onSettings(); onCloseMobile?.() }} title="Settings" aria-label="Settings">
            <IconGear />
          </button>
        </div>
      </aside>
    </>
  )
}
