import { useEffect, useState } from 'react'
import { getJSON } from '../api/client'
import LoadError from './LoadError'

const fmt = (n) => (n >= 100 ? Math.round(n).toString() : n.toFixed(n >= 10 ? 1 : 2))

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

const dayLabel = (iso) => new Date(iso + 'T12:00:00').toLocaleDateString(undefined, { day: 'numeric', month: 'short' })
const epochLabel = (t) => new Date(t * 1000).toLocaleDateString(undefined, { day: 'numeric', month: 'short' })
const share = (c, total) => `${Math.round((c / Math.max(total, 0.01)) * 100)}%`
const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`
const PROJECT_ROWS = 10

function weekName(weeks, i) {
  if (i === weeks.length - 1) return 'This week'
  if (i === weeks.length - 2) return 'Last week'
  return `Week of ${dayLabel(weeks[i].start)}`
}

// The weekly review (roadmap 2b, after "The meter in the head"). Credits are
// shown once a week, next to what came out of them: sessions, your commits in
// the folders those sessions ran in, and experiments with a written result.
// Nothing here ranks spend: projects are ordered by what came out, and a week
// that spent far more than usual gets a note, never a block.
export default function StatsCredits({ onOpenFolder }) {
  const [u, setU] = useState(null)
  const [failed, setFailed] = useState(false)
  const [attempt, setAttempt] = useState(0)
  const [allProjects, setAllProjects] = useState(false)
  useEffect(() => {
    let alive = true
    getJSON('/api/usage/review', 60000)
      .then(d => { if (alive) { if (d && !d.error) setU(d); else setFailed(true) } })
      .catch(() => { if (alive) setFailed(true) })
    return () => { alive = false }
  }, [attempt])

  if (!u) {
    return (
      <div className="stats-section">
        <h3 className="stats-title">Weekly review</h3>
        {failed
          ? <LoadError what="the weekly review" onRetry={() => { setFailed(false); setAttempt(a => a + 1) }} />
          : <div className="stats-credits-note">Loading the weekly review…</div>}
      </div>
    )
  }

  const weeks = u.weeks || []
  const now = weeks[weeks.length - 1] || { credits: 0, sessions: 0, commits: 0, files: 0, experiments: 0, results: 0 }
  const flagged = weeks.map((w, i) => ({ w, i })).filter(({ w }) => w.flag)
  const exps = u.experiments || []
  const since = u.projects_since ? `since ${dayLabel(u.projects_since)}` : 'last 4 weeks'

  return (
    <div className="stats-section stats-credits">
      <h3 className="stats-title">Weekly review</h3>
      <p className="stats-credits-note stats-review-lead">
        What each week spent, next to what came out of it. Commits are yours, in the folders your sessions ran in.
      </p>
      <div className="stats-credits-cards">
        {[
          [fmt(now.credits), 'Credits this week'],
          [now.sessions, 'Sessions'],
          [now.commits, `Commits · ${plural(now.files, 'file', 'files')}`],
          [now.experiments ? `${now.results} of ${now.experiments}` : '0', 'Experiments with a result'],
        ].map(([v, k]) => (
          <div key={k} className="stats-credits-card">
            <div className="stats-credits-value">{v}</div>
            <div className="stats-credits-label">{k}</div>
          </div>
        ))}
      </div>

      <div className="stats-table-wrap">
        <table className="stats-review-table">
          <thead>
            <tr>
              <th scope="col">Week</th>
              <th scope="col" className="num">Credits</th>
              <th scope="col" className="num">Sessions</th>
              <th scope="col" className="num">Commits</th>
              <th scope="col" className="num">Files</th>
              <th scope="col" className="num">Experiments</th>
            </tr>
          </thead>
          <tbody>
            {weeks.map((w, i) => ({ w, i })).reverse().map(({ w, i }) => (
              <tr key={w.start} className={w.flag ? 'flagged' : ''}>
                <th scope="row">{weekName(weeks, i)}{w.flag && <span className="stats-review-mark" title="Spent far more than a usual week"> ⚑</span>}</th>
                <td className="num">{fmt(w.credits)}</td>
                <td className="num">{w.sessions}</td>
                <td className="num">{w.commits}</td>
                <td className="num">{w.files}</td>
                <td className="num">{w.experiments ? `${w.results} of ${w.experiments}` : '0'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {flagged.length > 0 && (
        <ul className="stats-review-flags">
          {flagged.reverse().map(({ w, i }) => (
            <li key={w.start}>
              ⚑ {weekName(weeks, i)} spent {w.flag.ratio} times your median week.
              {w.flag.top.length > 0 && <> Most went to {w.flag.top.map(t => `${t.name} (${fmt(t.credits)})`).join(', ')}.</>}
              {' '}A note to look at, nothing is blocked.
            </li>
          ))}
        </ul>
      )}

      <h4 className="stats-credits-sub stats-credits-sub-gap">Experiments</h4>
      {exps.length === 0 ? (
        <p className="stats-credits-note">
          No experiments yet. Turn on Experiment in New session to write down the hypothesis, a budget, a stop
          rule and what you will show. The session then runs without a meter, and you review the credits when you
          finish it. A failed run with a clear lesson counts as a result.
        </p>
      ) : (
        <div className="stats-table-wrap">
          <table className="stats-review-table">
            <thead>
              <tr>
                <th scope="col">Started</th>
                <th scope="col">Hypothesis</th>
                <th scope="col" className="num">Budget</th>
                <th scope="col" className="num">Used</th>
                <th scope="col">Result</th>
              </tr>
            </thead>
            <tbody>
              {exps.map(e => (
                <tr key={e.session_id} className={e.over_budget ? 'flagged' : ''}>
                  <td className="nowrap">{epochLabel(e.created_at)}</td>
                  <td title={[e.stop_rule && `Stop rule: ${e.stop_rule}`, e.show && `Show: ${e.show}`, e.folder && `Folder: ${e.folder}`].filter(Boolean).join('\n')}>
                    {e.hypothesis}
                  </td>
                  <td className="num">{e.budget ? fmt(e.budget) : 'none'}</td>
                  <td className="num">{fmt(e.credits)}{e.over_budget && <span className="stats-review-mark" title="Used more than its budget"> ⚑</span>}</td>
                  <td className={e.result ? '' : 'dim'}>{e.result || (e.finished ? 'Finished, no result written' : 'Not finished yet')}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {(u.projects || []).length > 0 && (
        <>
          <h4 className="stats-credits-sub stats-credits-sub-gap">By project, {since}</h4>
          <div className="stats-table-wrap">
            <table className="stats-review-table">
              <thead>
                <tr>
                  <th scope="col">Project</th>
                  <th scope="col" className="num">Commits</th>
                  <th scope="col" className="num">Files</th>
                  <th scope="col" className="num">Sessions</th>
                  <th scope="col" className="num">Credits</th>
                </tr>
              </thead>
              <tbody>
                {(allProjects ? u.projects : u.projects.slice(0, PROJECT_ROWS)).map(p => (
                  <tr key={p.name} className={p.cwd ? 'clickable' : ''}
                      onClick={() => { if (p.cwd) onOpenFolder?.(p.cwd) }}
                      title={p.cwd ? `Open ${p.cwd_display || p.cwd}` : 'Sessions whose folder is not known'}>
                    <th scope="row">{p.name}</th>
                    <td className="num">{p.commits}</td>
                    <td className="num">{p.files}</td>
                    <td className="num">{p.sessions}</td>
                    <td className="num">{fmt(p.credits)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {u.projects.length > PROJECT_ROWS && (
            <button type="button" className="stats-review-more" onClick={() => setAllProjects(v => !v)}>
              {allProjects ? 'Show fewer' : `Show all ${u.projects.length} projects`}
            </button>
          )}
        </>
      )}

      {(u.by_machine || []).length > 0 && (
        <>
          <h4 className="stats-credits-sub stats-credits-sub-gap">By machine, {since}</h4>
          <div className="stats-table-wrap">
            <table className="stats-review-table">
              <thead>
                <tr>
                  <th scope="col">Machine</th>
                  <th scope="col" className="num">Credits</th>
                  <th scope="col" className="num">Share</th>
                  <th scope="col">Sync</th>
                </tr>
              </thead>
              <tbody>
                {u.by_machine.map(m => {
                  const health = m.host ? machineHealth(m.status) : null
                  return (
                    <tr key={m.host || 'local'}>
                      <th scope="row" title={m.host || 'Sessions on this Mac'}>
                        {health && <span className={`machine-dot ${health.level}`} aria-hidden="true" />}
                        {m.name}
                      </th>
                      <td className="num">{fmt(m.credits)}</td>
                      <td className="num">{share(m.credits, u.total)}</td>
                      <td className={`stats-machine-health ${health?.level || ''}`}>{health ? health.text : ''}</td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </>
      )}

      {(u.by_model || []).length > 0 && (
        <>
          <h4 className="stats-credits-sub stats-credits-sub-gap">By model, {since}</h4>
          <div className="stats-table-wrap">
            <table className="stats-review-table">
              <thead>
                <tr>
                  <th scope="col">Model</th>
                  <th scope="col" className="num">Credits</th>
                  <th scope="col" className="num">Share</th>
                </tr>
              </thead>
              <tbody>
                {u.by_model.map(m => (
                  <tr key={m.model}>
                    <th scope="row" title={m.model === 'unknown' ? 'Deleted sessions read before models were recorded' : m.model}>{m.model}</th>
                    <td className="num">{fmt(m.credits)}</td>
                    <td className="num">{share(m.credits, u.total)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
    </div>
  )
}
