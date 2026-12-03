import { useEffect, useState } from 'react'
import { getJSON } from '../api/client'

const fmt = (n) => (n >= 100 ? Math.round(n).toString() : n.toFixed(n >= 10 ? 1 : 2))
// Label above a daily bar: whole numbers from 10 up, one decimal below.
const short = (n) => (n >= 10 ? Math.round(n).toString() : n < 0.1 ? '<.1' : n.toFixed(1))

const ago = (t) => {
  if (!t) return 'never'
  const s = Math.max(0, Date.now() / 1000 - t)
  if (s < 90) return 'just now'
  if (s < 5400) return `${Math.round(s / 60)} min ago`
  if (s < 172800) return `${Math.round(s / 3600)} h ago`
  return `${Math.round(s / 86400)} days ago`
}

// Health of a remote machine from its last sync (backend/remote_usage.py).
// level: ok, warn or bad; text: one line for a person.
export function machineHealth(st) {
  if (!st || !st.synced_at) return { level: 'warn', text: 'Not synced yet' }
  if (!st.ok) {
    const since = st.last_ok_at ? `; last good sync ${ago(st.last_ok_at)}` : ''
    return { level: 'bad', text: `Sync failed ${ago(st.synced_at)}: ${st.error || 'unknown error'}${since}` }
  }
  if (st.internet === false) {
    return { level: 'bad', text: `No internet on the machine (DNS fails), checked ${ago(st.synced_at)}` }
  }
  const parts = [`Synced ${ago(st.synced_at)}`]
  if (st.kiro_version) parts.push(st.kiro_version)
  if (st.newest_session_at) parts.push(`last session ${ago(st.newest_session_at)}`)
  const stale = Date.now() / 1000 - st.synced_at > 1800
  return { level: stale ? 'warn' : 'ok', text: parts.join(' · ') }
}

// Credits in Stats: kiro-cli records what every turn cost. The backend keeps
// 35 days of per-day totals (deleted sessions included), so this section shows
// fixed windows rather than following the period buttons above it.
export default function StatsCredits({ onOpenFolder }) {
  const [u, setU] = useState(null)
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    let alive = true
    getJSON('/api/usage/detail', 60000)
      .then(d => { if (alive) { if (d && !d.error) setU(d); else setFailed(true) } })
      .catch(() => { if (alive) setFailed(true) })
    return () => { alive = false }
  }, [])

  if (!u) {
    return (
      <div className="stats-section">
        <h3 className="stats-title">Credits</h3>
        <div className="stats-credits-note">{failed ? 'Credit figures could not be loaded.' : 'Loading credits…'}</div>
      </div>
    )
  }
  const max = Math.max(...u.last30.map(d => d.credits), 0.01)
  const top = u.by_project[0]?.credits || 1
  const today = u.last30[u.last30.length - 1]?.day
  const label = (day) => new Date(day + 'T12:00:00').toLocaleDateString(undefined, { day: 'numeric', month: 'short' })
  return (
    <div className="stats-section stats-credits">
      <h3 className="stats-title">Credits</h3>
      <div className="stats-credits-cards">
        {[['Today', u.today], ['Last 7 days', u.week], [`In ${u.month_label}`, u.month], ['Last 30 days', u.total30]].map(([k, v]) => (
          <div key={k} className="stats-credits-card">
            <div className="stats-credits-value">{fmt(v)}</div>
            <div className="stats-credits-label">{k}</div>
          </div>
        ))}
      </div>
      <div className="stats-credits-chart" role="img" aria-label="Credits per day, last 30 days">
        {u.last30.map(d => (
          <div key={d.day} className="stats-credits-col" title={`${label(d.day)}: ${fmt(d.credits)} credits`}>
            {d.credits > 0 && <span className="stats-credits-num">{short(d.credits)}</span>}
            <div
              className={`stats-credits-bar ${d.day === today ? 'today' : ''}`}
              style={{ height: `calc((100% - 16px) * ${Math.max(d.credits / max, d.credits ? 0.03 : 0)})` }}
            />
          </div>
        ))}
      </div>
      <div className="stats-credits-days" aria-hidden="true">
        {u.last30.map(d => {
          const dt = new Date(d.day + 'T12:00:00')
          return <span key={d.day} className={dt.getDay() === 1 || d.day === today ? 'mark' : ''}>{dt.getDate()}</span>
        })}
      </div>
      <div className="stats-credits-axis">
        <span>{label(u.last30[0].day)}</span>
        <span>Today</span>
      </div>
      {u.by_project.length > 0 && (
        <>
          <h4 className="stats-credits-sub">By project, last 30 days</h4>
          <div className="stats-bars">
            {u.by_project.map(p => (
              <div key={p.name} className={`stats-bar-row ${p.cwd ? 'clickable' : ''}`} onClick={() => { if (p.cwd) onOpenFolder?.(p.cwd) }}>
                <span className="stats-bar-label" title={p.cwd || 'Sessions whose folder is not known'}>{p.name}</span>
                <div className="stats-bar-track">
                  <div className="stats-bar-fill credits" style={{ width: `${(p.credits / top) * 100}%` }} />
                </div>
                <span className="stats-bar-count wide">{fmt(p.credits)}</span>
              </div>
            ))}
          </div>
        </>
      )}
      {(u.by_machine || []).length > 0 && (
        <>
          <h4 className="stats-credits-sub stats-credits-sub-gap">By machine, last 30 days</h4>
          <div className="stats-bars">
            {u.by_machine.map(m => {
              const top = Math.max(...u.by_machine.map(x => x.credits), 0.01)
              const health = m.host ? machineHealth(m.status) : null
              return (
                <div key={m.host || 'local'} className="stats-machine">
                  <div className="stats-bar-row">
                    <span className="stats-bar-label" title={m.host || 'Sessions on this Mac'}>
                      {health && <span className={`machine-dot ${health.level}`} aria-hidden="true" />}
                      {m.name}
                    </span>
                    <div className="stats-bar-track">
                      <div className="stats-bar-fill credits" style={{ width: `${(m.credits / top) * 100}%` }} />
                    </div>
                    <span className="stats-bar-count wide">{fmt(m.credits)}</span>
                    <span className="stats-bar-share">{Math.round((m.credits / Math.max(u.total30, 0.01)) * 100)}%</span>
                  </div>
                  {health && <div className={`stats-machine-health ${health.level}`}>{health.text}</div>}
                </div>
              )
            })}
          </div>
        </>
      )}
      {(u.by_model || []).length > 0 && (
        <>
          <h4 className="stats-credits-sub stats-credits-sub-gap">By model, last 30 days</h4>
          <div className="stats-bars">
            {u.by_model.map(m => (
              <div key={m.model} className="stats-bar-row">
                <span className="stats-bar-label" title={m.model === 'unknown' ? 'Deleted sessions read before models were recorded' : m.model}>{m.model}</span>
                <div className="stats-bar-track">
                  <div className="stats-bar-fill credits-model" style={{ width: `${(m.credits / u.by_model[0].credits) * 100}%` }} />
                </div>
                <span className="stats-bar-count wide">{fmt(m.credits)}</span>
                <span className="stats-bar-share">{Math.round((m.credits / Math.max(u.total30, 0.01)) * 100)}%</span>
              </div>
            ))}
          </div>
        </>
      )}
    </div>
  )
}
