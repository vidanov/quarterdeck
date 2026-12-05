import { useEffect, useState } from 'react'
import { errorOf, getJSON, postJSON } from '../api/client'
import { useToast } from '../state/ToastContext'
import { failText } from '../state/failure'

const fmt = (n) => (n >= 100 ? Math.round(n).toString() : n.toFixed(n >= 10 ? 1 : 2))

function usedText(v) {
  if (!v) return ''
  if (!v.budget) return `Used ${fmt(v.credits)} credits; no budget was set.`
  return `Used ${fmt(v.credits)} of ${fmt(v.budget)} credits${v.over_budget ? ', over the budget' : ''}.`
}

// The experiment brief of a session (roadmap 2b), above the composer. While
// the experiment runs it shows the hypothesis and nothing about credits, so
// the work happens without a meter. Finish shows the credits against the
// budget once and asks for one line on what came out; a failed run with a
// clear lesson is a result too. The parent keys this by session id.
export default function ExperimentStrip({ session }) {
  const exp = session?.experiment
  const sid = session?.id
  const notify = useToast()
  const [finishing, setFinishing] = useState(false)
  const [view, setView] = useState(null) // credits, loaded at Finish or when finished
  const [text, setText] = useState('')
  const [saving, setSaving] = useState(false)
  const finished = !!(exp?.finished || view?.finished)

  const load = () => getJSON(`/api/experiments/${encodeURIComponent(sid)}`)
    .then(d => { const e = errorOf(d); if (e) throw new Error(e); setView(d); return d })

  useEffect(() => {
    if (exp?.finished && !view && sid) load().catch(() => {})
  }, [exp?.finished, sid]) // eslint-disable-line react-hooks/exhaustive-deps

  if (!exp || !sid) return null

  const startFinish = () => {
    setFinishing(true)
    load().catch(err => notify(failText('Load the experiment', err), 'error'))
  }
  const save = (e) => {
    e?.preventDefault()
    if (!text.trim() || saving) return
    setSaving(true)
    postJSON(`/api/experiments/${encodeURIComponent(sid)}/result`, { result: text })
      .then(d => {
        const err = errorOf(d)
        if (err) throw new Error(err)
        setView(d)
        setFinishing(false)
        setText('')
      })
      .catch(err => notify(failText('Save the result', err), 'error'))
      .finally(() => setSaving(false))
  }

  const details = [exp.stop_rule && `Stop rule: ${exp.stop_rule}`, exp.show && `Show: ${exp.show}`]
    .filter(Boolean).join('\n')
  const result = view?.result || exp.result

  return (
    <div className={`exp-strip${finished ? ' done' : ''}`}>
      <div className="exp-strip-head">
        <span className="exp-strip-tag">🧪 Experiment</span>
        <span className="exp-strip-hyp" title={details || undefined}>{exp.hypothesis}</span>
        {!finished && !finishing && (
          <button type="button" className="exp-strip-btn" onClick={startFinish}
                  title="See the credits it used against the budget and write what came out">
            Finish
          </button>
        )}
      </div>
      {finished && (
        <div className="exp-strip-body">
          {view && <span className="exp-strip-used">{usedText(view)}</span>}
          <span className="exp-strip-result">Result: {result || 'none written'}</span>
        </div>
      )}
      {!finished && finishing && (
        <form className="exp-strip-body" onSubmit={save}>
          <span className="exp-strip-used">{view ? usedText(view) : 'Reading the credits…'}</span>
          <input className="exp-strip-input" value={text} onChange={e => setText(e.target.value)}
                 maxLength={300} autoFocus spellCheck={false}
                 placeholder={exp.show ? `What came out? You planned to show: ${exp.show}` : 'What came out? A failed run with a clear lesson counts.'}
                 onKeyDown={e => { if (e.key === 'Escape') setFinishing(false) }} />
          <div className="exp-strip-actions">
            <button type="button" className="exp-strip-btn ghost" onClick={() => setFinishing(false)}>Cancel</button>
            <button type="submit" className="exp-strip-btn" disabled={!text.trim() || saving}>
              {saving ? 'Saving…' : 'Save result'}
            </button>
          </div>
        </form>
      )}
    </div>
  )
}
