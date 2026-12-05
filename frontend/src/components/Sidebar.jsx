import { useEffect, useRef, useState } from 'react'
import { timeAgo } from '../utils'
import { getJSON } from '../api/client'
import { usePageVisible } from '../hooks/usePageVisible'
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

const USAGE_POLL_MS = 5 * 60 * 1000
const fmtCredits = (n) => (n >= 100 ? Math.round(n) : n >= 10 ? n.toFixed(1) : n.toFixed(2)).toString()

// Credits spent across every session, from what kiro-cli records per turn
// (`/api/usage`). Kiro does not report the plan's limit locally, so this shows
// spend, not what is left: today, this month, and a 14-day bar strip.
// Off by default (roadmap 2b): a meter on screen during the work takes
// attention, so credits live in the weekly review in Stats. Settings,
// Appearance brings it back; while it is off nothing polls /api/usage.
function UsageMeter({ onOpen }) {
  const [u, setU] = useState(null)
  const visible = usePageVisible()
  const loadedAt = useRef(0)
  useEffect(() => {
    // Hidden: no poll. Shown again: load only if the last one is due, so
    // switching windows back and forth does not refetch every time.
    if (!visible) return
    let alive = true
    const load = () => {
      loadedAt.current = Date.now()
      getJSON('/api/usage', 60000).then(d => { if (alive && d && !d.error) setU(d) }).catch(() => {})
    }
    const wait = Math.max(0, loadedAt.current + USAGE_POLL_MS - Date.now())
    let t = null
    const first = setTimeout(() => { load(); t = setInterval(load, USAGE_POLL_MS) }, wait)
    return () => { alive = false; clearTimeout(first); clearInterval(t) }
  }, [visible])
  if (!u) return null
  const peak = Math.max(...u.days.map(d => d.credits), 0.01)
  return (
    <button type="button" className="sb-usage" onClick={onOpen}
            title={`Credits used: ${fmtCredits(u.today)} today, ${fmtCredits(u.week)} in the last 7 days, ${fmtCredits(u.month)} in ${u.month_label}. Summed from every session's turns.`}>
      <span className="sb-usage-head">
        <span className="sb-usage-label">Credits</span>
        <span className="sb-usage-month"><b>{fmtCredits(u.month)}</b> in {u.month_label}</span>
      </span>
      <span className="sb-usage-bars" aria-hidden="true">
        {u.days.map((d, i) => (
          <span key={d.day} className={`sb-usage-bar ${i === u.days.length - 1 ? 'sb-usage-bar-today' : ''}`}
                style={{ height: `${Math.max(2, Math.round((d.credits / peak) * 100))}%` }} />
        ))}
      </span>
      <span className="sb-usage-sub">{fmtCredits(u.today)} today · {fmtCredits(u.week)} last 7 days</span>
    </button>
  )
}

export default function Sidebar({
  view, onNav, activeCount, needsYou, working, review,
  selectedId, onSelect, onNew, launcherOpen,
  onSnapshot, scanning, profileSlot, onSettings, settingsOn,
  mobileOpen, onCloseMobile, reviewSort, onSort, showCredits = false,
}) {
  const [showAll, setShowAll] = useState(false)
  const recent = showAll ? review : review.slice(0, RECENT_LIMIT)
  const pick = (s) => { onSelect(s); onCloseMobile?.() }

  return (
    <>
      {mobileOpen && <div className="sb-scrim" onClick={onCloseMobile} aria-hidden="true" />}
      <aside className={`sidebar ${mobileOpen ? 'sidebar-open' : ''}`} aria-label="Sessions and views">
        {/* No logo or name: the window title says Quarterdeck. On desktop this
            row only keeps New session clear of the fixed toolbar; on phones it
            holds the close button. */}
        <div className="sb-top">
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
          {/* First whenever something waits on the user, and the loudest
              thing here; absent when nothing does. */}
          {needsYou.length > 0 && (
            <section className="sb-group sb-needs sb-needs-on" aria-label="Needs you">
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
              <h2 className="sb-group-head sb-group-sortable">
                <span>Done <span className="sb-count">{review.length}</span></span>
                {onSort && (
                  <span className="sb-sort" role="group" aria-label="Sort done sessions">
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

        {showCredits ? (
          <UsageMeter onOpen={() => { onNav('stats'); onCloseMobile?.() }} />
        ) : (
          <button type="button" className="sb-review-link"
                  onClick={() => { onNav('stats'); onCloseMobile?.() }}
                  title="Credits per week, next to the sessions, commits and experiments of that week">
            <IconChart size={14} /> Weekly review
          </button>
        )}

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
