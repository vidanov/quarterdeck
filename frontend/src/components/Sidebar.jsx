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
const SORTS = [['age', 'Recent'], ['cwd', 'Folder'], ['status', 'Status']]

function Row({ s, a, kind, selected, onSelect }) {
  const starting = s.control === 'starting'
  const dot = kind === 'needs'
    ? (s.status === 'error' ? 'sb-dot-error' : s.status === 'stalled' ? 'sb-dot-stalled' : 'sb-dot-wait')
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
  mobileOpen, onCloseMobile, reviewSort, onSort,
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
          {/* Always first and always present, so the eye has one fixed place
              to check: empty, it says so; full, it is the loudest thing here. */}
          <section className={`sb-group sb-needs ${needsYou.length ? 'sb-needs-on' : ''}`} aria-label="Needs you">
            <h2 className="sb-group-head sb-group-needs"><span>Needs you</span>{needsYou.length > 0 && <span>{needsYou.length}</span>}</h2>
            {needsYou.length === 0 && <p className="sb-needs-calm">Nothing is waiting on you.</p>}
            {needsYou.map(({ s, a }) => (
              <Row key={s.id} s={s} a={a} kind="needs" selected={selectedId === s.id} onSelect={pick} />
            ))}
          </section>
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
              <h2 className="sb-group-head sb-group-sortable">
                <span>Finished <span className="sb-count">{review.length}</span></span>
                {onSort && (
                  <span className="sb-sort" role="group" aria-label="Sort finished sessions">
                    {SORTS.map(([key, label]) => (
                      <button type="button" key={key}
                              className={`sb-sort-btn ${reviewSort?.key === key ? 'sb-sort-on' : ''}`}
                              aria-pressed={reviewSort?.key === key}
                              title={`Sort by ${label.toLowerCase()}${reviewSort?.key === key ? ' (click to reverse)' : ''}`}
                              onClick={() => onSort(key)}>
                        {label}{reviewSort?.key === key ? (reviewSort.dir === 1 ? ' ↑' : ' ↓') : ''}
                      </button>
                    ))}
                  </span>
                )}
              </h2>
              {recent.map(({ s, a }, i) => {
                // Sorted by folder: a small label wherever the folder changes.
                const folder = s.folder || (s.cwd || '').split('/').pop() || '~'
                const prev = i > 0 ? (recent[i - 1].s.folder || (recent[i - 1].s.cwd || '').split('/').pop() || '~') : null
                return (
                  <div key={s.id} className="sb-row-wrap">
                    {reviewSort?.key === 'cwd' && folder !== prev && <div className="sb-folder">{folder}</div>}
                    <Row s={s} a={a} kind="review" selected={selectedId === s.id} onSelect={pick} />
                  </div>
                )
              })}
              {review.length > RECENT_LIMIT && (
                <button type="button" className="sb-more" onClick={() => setShowAll(v => !v)}>
                  {showAll ? 'Show fewer' : `Show all ${review.length}`}
                </button>
              )}
            </section>
          )}
          {working.length + review.length === 0 && needsYou.length === 0 && (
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
