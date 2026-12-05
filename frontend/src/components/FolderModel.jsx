import { useEffect, useState, useCallback, useRef } from 'react'
import * as settingsApi from '../api/settings'
import { useToast } from '../state/ToastContext'
import { failText } from '../state/failure'

const base = (p) => (p || '').replace(/\/+$/, '').split('/').pop() || '/'

// The folder rule that applies to `cwd`: { folder, rule } from the backend.
// `reload` refetches after a change.
export function useFolderModel(cwd) {
  const [match, setMatch] = useState({ folder: '', rule: null })
  const reload = useCallback(() => {
    if (!cwd) { setMatch({ folder: '', rule: null }); return }
    settingsApi.getFolderModels(cwd)
      .then(d => setMatch(d?.match || { folder: '', rule: null }))
      .catch(() => {})
  }, [cwd])
  useEffect(() => { reload() }, [reload])
  return [match, reload]
}

// Chip in the composer: the model a new session in this folder gets, and a
// menu to set it for the folder. The rule is stored in Quarterdeck settings and
// covers subfolders too; a deeper folder can set its own.
export function FolderModelChip({ cwd, models = [], efforts = [], open, onToggle }) {
  const [match, reload] = useFolderModel(cwd)
  const [saving, setSaving] = useState(false)
  const notify = useToast()
  const rule = match.rule || {}
  const inherited = match.folder && match.folder.replace(/\/+$/, '') !== (cwd || '').replace(/\/+$/, '')
  const label = rule.model || 'Default model'

  const save = (model, effort) => {
    setSaving(true)
    settingsApi.setFolderModel(cwd, model, effort)
      .then(d => { if (d?.error) notify(failText('Folder model', d.error), 'error'); reload() })
      .catch(err => notify(failText('Folder model', err), 'error'))
      .finally(() => setSaving(false))
  }

  if (!cwd) return null
  return (
    <>
      <button
        type="button"
        className={`qc-model-btn${rule.model ? ' set' : ''}${open ? ' active' : ''}`}
        onClick={onToggle}
        title={rule.model
          ? `New sessions in ${base(match.folder)} use ${rule.model}${rule.effort ? ` (${rule.effort})` : ''}`
          : 'Choose a model for this folder'}
        aria-expanded={open}
      >
        <span className="qc-model-name">{label}</span>
        {rule.effort && <span className="qc-model-effort">{rule.effort}</span>}
        <span className="qc-prefix-arrow">▾</span>
      </button>
      {open && (
        <div className="qc-model-menu" role="dialog" aria-label="Model for this folder">
          <div className="qc-model-head">
            <div className="qc-model-title">Model for {base(cwd)}</div>
            <div className="qc-model-hint">
              {inherited
                ? <>Now set by <b title={match.folder}>{base(match.folder)}</b>. A choice here applies to this folder only.</>
                : 'New sessions here and in subfolders start with it. Resumed sessions keep their model.'}
            </div>
          </div>
          <div className="qc-model-list">
            {/* Under an inherited rule there is nothing here to clear: the
                parent's rule applies until it is changed there. */}
            <button type="button" disabled={saving || inherited}
                    className={`qc-model-item${!rule.model ? ' on' : ''}`}
                    onClick={() => save('', rule.effort)}>
              <span>Kiro default</span>
              <span className="qc-model-sub">{inherited ? `change it in ${base(match.folder)}` : 'agent or global setting'}</span>
            </button>
            {models.map(m => (
              <button key={m} type="button" disabled={saving}
                      className={`qc-model-item${rule.model === m ? ' on' : ''}`}
                      onClick={() => save(m, inherited ? '' : rule.effort)}>
                <span>{m}</span>
              </button>
            ))}
          </div>
          {efforts.length > 0 && (
            <label className="qc-model-effort-row">
              <span>Effort</span>
              <select value={inherited ? '' : (rule.effort || '')} disabled={saving}
                      onChange={(e) => save(inherited ? '' : rule.model, e.target.value)}>
                <option value="">default</option>
                {efforts.map(x => <option key={x} value={x}>{x}</option>)}
              </select>
            </label>
          )}
        </div>
      )}
    </>
  )
}

// Model and effort of a running session, in its composer. A choice sends
// `/model` or `/effort` to kiro-cli (queued if the session is busy); the label
// follows the session's own record once kiro-cli has switched.
export function SessionModelPicker({ model, effort, models = [], efforts = [], onModel, onEffort }) {
  const [open, setOpen] = useState(false)
  const [pending, setPending] = useState(null)
  const ref = useRef(null)
  useEffect(() => {
    if (!open) return
    const onDown = (e) => { if (ref.current && !ref.current.contains(e.target)) setOpen(false) }
    document.addEventListener('mousedown', onDown)
    return () => document.removeEventListener('mousedown', onDown)
  }, [open])
  // Drop the optimistic label once the session reports the new model, or
  // after a while if the switch never lands.
  useEffect(() => { if (pending && pending === model) setPending(null) }, [model, pending])
  useEffect(() => {
    if (!pending) return
    const t = setTimeout(() => setPending(null), 20000)
    return () => clearTimeout(t)
  }, [pending])

  // The composer footer scrolls (overflow: auto), so an absolute menu would be
  // cut off at its top edge. The menu is fixed to the viewport instead, above
  // the button, and never taller than the space there.
  const [pos, setPos] = useState(null)
  const toggle = (e) => {
    const r = e.currentTarget.getBoundingClientRect()
    setPos({ left: Math.max(8, r.left), bottom: window.innerHeight - r.top + 6, maxHeight: Math.max(160, r.top - 16) })
    setOpen(v => !v)
  }

  const shown = pending || model
  return (
    <div className="session-model" ref={ref}>
      <button type="button" className={`session-model-btn${open ? ' active' : ''}`}
              onClick={toggle}
              title={pending ? `Switching to ${pending}…` : shown ? `Model: ${shown}${effort ? `, effort ${effort}` : ''}. Click to switch` : 'Switch model'}
              aria-expanded={open}>
        <span className="qc-model-name">{shown || 'model'}</span>
        {effort && <span className="qc-model-effort">{effort}</span>}
        {pending && <span className="session-model-pending">…</span>}
        <span className="qc-prefix-arrow">▾</span>
      </button>
      {open && (
        <div className="qc-model-menu session-model-menu" role="dialog" aria-label="Model for this session" style={pos || undefined}>
          <div className="qc-model-head">
            <div className="qc-model-title">Model for this session</div>
            <div className="qc-model-hint">Applies from the next turn. A switch drops the prompt cache, so the next turn reads the whole context again.</div>
          </div>
          <div className="qc-model-list">
            {models.map(m => (
              <button key={m} type="button" className={`qc-model-item${shown === m ? ' on' : ''}`}
                      onClick={() => { if (m !== shown) { setPending(m); onModel?.(m) } setOpen(false) }}>
                <span>{m}</span>
              </button>
            ))}
          </div>
          {efforts.length > 0 && (
            <label className="qc-model-effort-row">
              <span>Effort</span>
              <select value={effort || ''} onChange={(e) => { if (e.target.value) onEffort?.(e.target.value) }}>
                {!effort && <option value="">current</option>}
                {efforts.map(x => <option key={x} value={x}>{x}</option>)}
              </select>
            </label>
          )}
        </div>
      )}
    </div>
  )
}
