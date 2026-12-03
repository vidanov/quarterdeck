import { useEffect, useState, useCallback } from 'react'
import * as settingsApi from '../api/settings'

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
  const rule = match.rule || {}
  const inherited = match.folder && match.folder.replace(/\/+$/, '') !== (cwd || '').replace(/\/+$/, '')
  const label = rule.model || 'Default model'

  const save = (model, effort) => {
    setSaving(true)
    settingsApi.setFolderModel(cwd, model, effort)
      .then(() => reload())
      .catch(() => {})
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
