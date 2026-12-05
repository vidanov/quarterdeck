import { autoApprovePrompt } from '../state/autoApproval'
import React, { Suspense, lazy, useState, useEffect, useLayoutEffect, useCallback, useRef } from 'react'
import { createPortal } from 'react-dom'
import { errorOf } from '../api/client'
import * as api from '../api/sessions'
import * as secretsApi from '../api/secrets'
import * as settingsApi from '../api/settings'
import * as cliApi from '../api/cli'
import { useCLI } from '../hooks/useCLI'
import { pageHidden, usePageVisible } from '../hooks/usePageVisible'
import * as shellsApi from '../api/shells'
import { usePasteAttachments } from '../hooks/usePasteAttachments'
import useAutoGrow from '../hooks/useAutoGrow'
import { PasteAttachments } from './PasteAttachments'
import SideChat from './SideChat'
import { DocCard } from './DocCard'
// xterm.js is the largest library in the bundle and only the Shell pane uses it.
const XtermPane = lazy(() => import('./XtermPane'))
import ShellInputBar from './ShellInputBar'

// ---------------------------------------------------------------------------
// Save-as-template modal
// ---------------------------------------------------------------------------
function SaveAsTemplateModal({ session, afterSeq, onClose, notify }) {
  const [name, setName] = useState(session?.title || '')
  const [task, setTask] = useState('')
  const [saving, setSaving] = useState(false)

  // Close on Escape
  useEffect(() => {
    const h = (e) => { if (e.key === 'Escape') onClose() }
    document.addEventListener('keydown', h)
    return () => document.removeEventListener('keydown', h)
  }, [onClose])

  const handleSave = async () => {
    if (!name.trim()) { notify('Template name is required', 'error'); return }
    setSaving(true)
    try {
      const d = await api.saveAsTemplate(session.id, {
        after_seq: afterSeq,
        name: name.trim(),
        task: task.trim(),
        cwd: session.cwd || '',
      })
      if (d.ok) {
        notify(`Template "${name.trim()}" saved`, 'info')
        onClose()
      } else {
        notify(d.error || 'Save failed', 'error')
      }
    } catch (e) {
      notify(e.message || 'Save failed', 'error')
    } finally {
      setSaving(false)
    }
  }

  return createPortal(
    <div className="sat-overlay" onClick={(e) => { if (e.target === e.currentTarget) onClose() }}>
      <div className="sat-modal" role="dialog" aria-modal="true" aria-label="Save as template">
        <div className="sat-header">
          <span className="sat-title">Save as template</span>
          <button className="sat-close" onClick={onClose} aria-label="Close">✕</button>
        </div>
        <p className="sat-hint">
          Snapshot of this conversation up to turn&nbsp;<strong>{afterSeq}</strong> will be
          saved. Every time you use this template a new session starts from this exact context.
        </p>
        <label className="sat-label">
          Template name
          <input
            className="sat-input"
            value={name}
            onChange={e => setName(e.target.value)}
            placeholder="e.g. Refactor module"
            autoFocus
          />
        </label>
        <label className="sat-label">
          Task / prompt
          <span className="sat-hint-inline">Use {'{{var}}'} for variable slots</span>
          <textarea
            className="sat-textarea"
            value={task}
            onChange={e => setTask(e.target.value)}
            placeholder={'e.g. Refactor {{file}} using the patterns established in this session.'}
            rows={4}
          />
        </label>
        <div className="sat-footer">
          <button className="sat-btn-cancel" onClick={onClose}>Cancel</button>
          <button className="sat-btn-save" onClick={handleSave} disabled={saving || !name.trim()}>
            {saving ? 'Saving…' : '📋 Save template'}
          </button>
        </div>
      </div>
    </div>,
    document.body
  )
}

// Error boundary so a transcript rendering crash shows a recovery button
// instead of a blank white screen with no way out.
class TranscriptErrorBoundary extends React.Component {
  constructor(props) { super(props); this.state = { error: null } }
  static getDerivedStateFromError(e) { return { error: e } }
  componentDidCatch(e) { console.error('[Quarterdeck] transcript render error:', e) }
  render() {
    if (this.state.error) {
      return (
        <div className="transcript-error-boundary">
          <div className="transcript-error-msg">⚠ Transcript could not be rendered</div>
          <div className="transcript-error-detail">{String(this.state.error?.message || '')}</div>
          <button className="transcript-error-retry"
                  onClick={() => { this.setState({ error: null }); this.props.onRetry?.() }}>
            ↺ Retry
          </button>
        </div>
      )
    }
    return this.props.children
  }
}
import { useToast } from '../state/ToastContext'
import { failText } from '../state/failure'
import LoadError from './LoadError'
import ExperimentStrip from './ExperimentStrip'
import { useConfirm } from '../state/ConfirmContext'
import { useSessions } from '../state/SessionsContext'
import Markdown from './Markdown'
import {
  STATUS_CONFIG, showPath, PANEL_MIN, PANEL_DEFAULT, CELL_SAMPLE,
  PANE_MIN_COLS, PANE_MIN_ROWS, PANE_SCROLLBACK, PANE_FOLLOW_SLACK,
  clampPanelWidth, HISTORY_LIMIT, readHistory, writeHistory, loadHistoryFromPrefs,
  parseUserMessage,
} from '../utils'
import { IconStar, IconStarFilled, IconExpand, IconCollapse, IconMore, IconClose } from './Icons'
import RightPane, { RP_TOOLS } from './RightPane'
import { SessionModelPicker } from './FolderModel'

function StackItem({ item, index, count, sessionId, setStack, onDelete, onMove }) {
  const notify = useToast()
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState(item.text)

  const saveEdit = () => {
    if (!draft.trim()) { setEditing(false); setDraft(item.text); return }
    api.editStackItem(sessionId, item.id, draft.trim())
      .then(d => {
        if (d.items) setStack(d.items)
        else notify(d.error || 'Could not save the edit', 'error')
      })
      .catch(() => notify('Could not save the edit', 'error'))
    setEditing(false)
  }

  return (
    <li
      className="stack-item"
      onDragOver={e => e.preventDefault()}
      onDrop={e => {
        e.preventDefault()
        const fromIdx = parseInt(e.dataTransfer.getData('text/plain'), 10)
        if (Number.isNaN(fromIdx) || fromIdx === index) return
        onMove(fromIdx, index)
      }}
    >
      {/* Only the handle is draggable. With the whole row draggable, WebKit —
          which is what the packaged app runs — starts a text-selection drag
          from the item's own text and the reorder never begins. The handle
          carries no selectable text, so a drag from it is unambiguous. */}
      <span className="stack-drag" title="Drag to reorder" draggable
            onDragStart={e => {
              e.dataTransfer.setData('text/plain', String(index))
              e.dataTransfer.effectAllowed = 'move'
            }}>⠿</span>
      <span className="stack-index">{index + 1}</span>
      {editing ? (
        <input
          className="stack-edit-input"
          value={draft}
          autoFocus
          onChange={e => setDraft(e.target.value)}
          onBlur={saveEdit}
          onKeyDown={e => { if (e.key === 'Enter') saveEdit(); if (e.key === 'Escape') { setEditing(false); setDraft(item.text) } }}
        />
      ) : (
        <span className="stack-text" onDoubleClick={() => setEditing(true)} title="Double-click to edit">{item.text}</span>
      )}
      {/* Buttons rather than drag alone: a drag is unavailable on the phone,
          which is where most of the queueing happens, and double-click on text
          competes with selecting a word. */}
      {!editing && (
        <>
          <button className="stack-move" disabled={index === 0} title="Move up"
                  onClick={() => onMove(index, index - 1)}>↑</button>
          <button className="stack-move" disabled={index === count - 1} title="Move down"
                  onClick={() => onMove(index, index + 1)}>↓</button>
          <button className="stack-edit" title="Edit" onClick={() => setEditing(true)}>✎</button>
        </>
      )}
      <button className="stack-delete" onClick={() => onDelete(item.id)} title="Remove">×</button>
    </li>
  )
}

// ── Composer chips — shared defs, also used by the editor in Settings ─────
import { DEFAULT_COMPOSER_CHIPS, CHIP_MODES, validChip } from './composerChips'
import { getProjectSettings, saveProjectSettings } from '../api/projectSettings.js'

// Parse a pasted block into [{name, value}] pairs.
// Handles: KEY=VALUE, export KEY=VALUE, KEY="VALUE", AWS credentials file format,
// JSON {"key":"value"}, and dotenv style.
function parseSecretBlock(text) {
  const results = []
  const lines = text.split('\n')
  // Try JSON first
  try {
    const obj = JSON.parse(text.trim())
    if (typeof obj === 'object' && !Array.isArray(obj)) {
      for (const [k, v] of Object.entries(obj)) {
        if (typeof v === 'string' && v) results.push({ name: k.toUpperCase().replace(/[^A-Z0-9_]/g, '_'), value: v })
      }
      if (results.length) return results
    }
  } catch {}
  // AWS credentials file: aws_access_key_id = VALUE
  for (const line of lines) {
    const awsMatch = line.match(/^\s*(aws_[a-z_]+)\s*=\s*(.+)$/)
    if (awsMatch) {
      results.push({ name: awsMatch[1].toUpperCase(), value: awsMatch[2].trim() })
      continue
    }
    // export KEY=VALUE or KEY=VALUE (with optional quotes)
    const envMatch = line.match(/^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*["']?([^"'\n]+)["']?\s*$/)
    if (envMatch) {
      results.push({ name: envMatch[1].toUpperCase(), value: envMatch[2].trim() })
    }
  }
  return results
}

// ── ChipsPanel modal — per-project chips editor ───────────────────────────
function ChipsPanel({ cwd, onClose }) {
  const notify = useToast()
  const [projectChips, setProjectChips] = React.useState(null)
  const [includeGlobal, setIncludeGlobal] = React.useState(true)
  const [globalChips, setGlobalChips] = React.useState(DEFAULT_COMPOSER_CHIPS)

  React.useEffect(() => {
    getProjectSettings(cwd).then(s => {
      const v = s['composer-chips']
      setProjectChips(Array.isArray(v) ? v.filter(validChip) : [])
      setIncludeGlobal(s['chips-include-global'] !== false)
    }).catch(() => setProjectChips([]))
  }, [cwd])

  React.useEffect(() => {
    settingsApi.getSettings().then(s => {
      const v = s['composer-chips']
      if (Array.isArray(v) && v.length) setGlobalChips(v.filter(validChip))
    }).catch(() => {})
  }, [])

  React.useEffect(() => {
    const handler = (e) => { if (e.key === 'Escape') onClose() }
    document.addEventListener('keydown', handler)
    return () => document.removeEventListener('keydown', handler)
  }, [onClose])

  const save = (chips, include) => {
    saveProjectSettings(cwd, { 'composer-chips': chips, 'chips-include-global': include })
      .catch(() => notify('Could not save', 'error'))
  }

  const updateChips = (next) => { setProjectChips(next); save(next, includeGlobal) }
  const updateInclude = (v) => { setIncludeGlobal(v); save(projectChips || [], v) }

  const setChip = (i, patch) => updateChips((projectChips || []).map((x, j) => j === i ? { ...x, ...patch } : x))
  const move = (i, dir) => {
    const next = [...(projectChips || [])]
    const j = i + dir
    if (j < 0 || j >= next.length) return
    ;[next[i], next[j]] = [next[j], next[i]]
    updateChips(next)
  }

  const chips = projectChips || []

  return (
    <div className="secrets-modal-overlay" onClick={onClose}>
      <div className="secrets-modal-box chips-panel-box" onClick={e => e.stopPropagation()}>
        <div className="secrets-modal-header">
          <span className="secrets-modal-title">🧩 Project Chips</span>
          <button className="secrets-modal-close" onClick={onClose}>✕</button>
        </div>
        <p className="secrets-hint">
          Starter chips shown above the composer for this project.
          When empty, global chips from <strong>Settings → Chips</strong> are used.
        </p>

        <div className="chips-panel-include-row">
          <label className="chips-panel-include-label">
            <input type="checkbox" checked={includeGlobal}
              onChange={e => updateInclude(e.target.checked)} />
            {' '}Include global chips after project chips
          </label>
        </div>

        {chips.length === 0 && (
          <p className="project-chips-hint" style={{ marginBottom: 12 }}>
            No project chips yet — global chips will be shown.{' '}
            Add one below to override.
          </p>
        )}

        <div className="chip-list">
          {chips.map((c, i) => (
            <div className="chip-row" key={i}>
              <div className="chip-row-top">
                <input className="chip-label" value={c.label} placeholder="label"
                  onChange={e => setChip(i, { label: e.target.value })} />
                <select className="chip-mode" value={c.mode}
                  onChange={e => setChip(i, { mode: e.target.value })}>
                  {CHIP_MODES.map(m => <option key={m} value={m}>{m}</option>)}
                </select>
                <button className="chip-move" title="Move up" disabled={i === 0}
                  onClick={() => move(i, -1)}>↑</button>
                <button className="chip-move" title="Move down" disabled={i === chips.length - 1}
                  onClick={() => move(i, 1)}>↓</button>
                <button className="chip-del" title="Remove"
                  onClick={() => updateChips(chips.filter((_, j) => j !== i))}>×</button>
              </div>
              <textarea className="chip-prompt" rows={2} value={c.prompt}
                placeholder="Prompt text"
                onChange={e => setChip(i, { prompt: e.target.value })} />
            </div>
          ))}
        </div>

        <div className="settings-row" style={{ marginTop: 10, gap: 6 }}>
          <button className="launcher-btn"
            onClick={() => updateChips([...chips, { label: 'New chip', prompt: '', mode: 'send' }])}>
            + Add chip
          </button>
          {chips.length > 0 && (
            <button className="launcher-btn" onClick={() => updateChips([])}>
              Clear (use global only)
            </button>
          )}
        </div>

        {globalChips.length > 0 && (
          <div className="chips-panel-global-preview">
            <div className="secrets-section-label" style={{ marginBottom: 6 }}>
              Global chips {includeGlobal ? '(will appear after project chips)' : '(not included)'}
            </div>
            <div className="secrets-chips-row">
              {globalChips.map((c, i) => (
                <span key={i} className={`secrets-chip-btn ${includeGlobal ? '' : 'chip-excluded'}`}
                  title={c.prompt}>{c.label}</span>
              ))}
            </div>
          </div>
        )}
      </div>
    </div>
  )
}

// ── Per-project composer chips editor ────────────────────────────────────
function ProjectChipsSettings({ cwd, chips, onChange }) {
  const setChip = (i, patch) => onChange(chips.map((x, j) => j === i ? { ...x, ...patch } : x))

  const move = (i, dir) => {
    const next = [...chips]
    const j = i + dir
    if (j < 0 || j >= next.length) return
    ;[next[i], next[j]] = [next[j], next[i]]
    onChange(next)
  }

  return (
    <div className="project-chips-editor">
      <p className="project-chips-hint">
        Project chips appear instead of global chips when this project is open.
        Leave empty to use global chips.
      </p>
      <div className="chip-list chip-list-compact">
        {chips.map((c, i) => (
          <div className="chip-row" key={i}>
            <div className="chip-row-top">
              <input className="chip-label" value={c.label} placeholder="label"
                onChange={e => setChip(i, { label: e.target.value })} />
              <select className="chip-mode" value={c.mode}
                onChange={e => setChip(i, { mode: e.target.value })}>
                {CHIP_MODES.map(m => <option key={m} value={m}>{m}</option>)}
              </select>
              <button className="chip-move" title="Move up" disabled={i === 0}
                onClick={() => move(i, -1)}>↑</button>
              <button className="chip-move" title="Move down" disabled={i === chips.length - 1}
                onClick={() => move(i, 1)}>↓</button>
              <button className="chip-del" title="Remove"
                onClick={() => onChange(chips.filter((_, j) => j !== i))}>×</button>
            </div>
            <textarea className="chip-prompt" rows={2} value={c.prompt}
              placeholder="Prompt text"
              onChange={e => setChip(i, { prompt: e.target.value })} />
          </div>
        ))}
      </div>
      <div className="settings-row" style={{ marginTop: 6, gap: 6 }}>
        <button className="launcher-btn" onClick={() => onChange([...chips, { label: 'New chip', prompt: '', mode: 'send' }])}>
          + Add chip
        </button>
        {chips.length > 0 && (
          <button className="launcher-btn" onClick={() => onChange([])} title="Clear project chips, use global">
            Clear (use global)
          </button>
        )}
      </div>
    </div>
  )
}

function SecretsPanel({ cwd, onClose, modal, children }) {
  const notify = useToast()
  const [secrets, setSecrets] = React.useState(null)
  const [name, setName] = React.useState('')
  const [value, setValue] = React.useState('')
  const [showValue, setShowValue] = React.useState(false)
  const [saving, setSaving] = React.useState(false)
  const [pasteText, setPasteText] = React.useState('')
  const [parsed, setParsed] = React.useState([])   // [{name, value}] from paste
  const [savingBatch, setSavingBatch] = React.useState(false)

  const [loadErr, setLoadErr] = React.useState(false)
  const reload = React.useCallback(() => {
    if (!cwd) return
    secretsApi.listSecrets(cwd)
      .then(d => { setSecrets(d.secrets || []); setLoadErr(false) })
      .catch(() => { setSecrets(cur => cur || []); setLoadErr(true) })
  }, [cwd])
  React.useEffect(() => { reload() }, [reload])

  React.useEffect(() => {
    if (!modal || !onClose) return
    const handler = (e) => { if (e.key === 'Escape') onClose() }
    document.addEventListener('keydown', handler)
    return () => document.removeEventListener('keydown', handler)
  }, [modal, onClose])

  const handleAdd = () => {
    if (!name.trim() || !value.trim()) return
    setSaving(true)
    secretsApi.setSecret(cwd, name.trim(), value.trim())
      .then(d => {
        if (d.error) { notify(d.error, 'error'); return }
        setName(''); setValue(''); setShowValue(false)
        reload()
      })
      .catch(() => notify('Could not save', 'error'))
      .finally(() => setSaving(false))
  }

  const handlePasteChange = (text) => {
    setPasteText(text)
    setParsed(text.trim() ? parseSecretBlock(text) : [])
  }

  const handleSaveBatch = () => {
    if (!parsed.length) return
    setSavingBatch(true)
    Promise.all(parsed.map(p => secretsApi.setSecret(cwd, p.name, p.value)))
      .then(() => { setPasteText(''); setParsed([]); reload(); notify(`${parsed.length} secrets saved`, 'info') })
      .catch(() => notify('Some secrets could not be saved', 'error'))
      .finally(() => setSavingBatch(false))
  }

  const handleDelete = (secretName) => {
    secretsApi.deleteSecret(cwd, secretName)
      .then(d => {
        if (d.ok) setSecrets(prev => prev.filter(s => s.name !== secretName))
        else notify('Could not remove', 'error')
      })
      .catch(() => notify('Could not remove', 'error'))
  }

  const existingNames = new Set((secrets || []).map(s => s.name))

  const content = (
    <div className="secrets-modal-box" onClick={e => e.stopPropagation()}>
      <div className="secrets-modal-header">
        <span className="secrets-modal-title">🔑 Project Secrets</span>
        <button className="secrets-modal-close" onClick={onClose}>✕</button>
      </div>
      <p className="secrets-hint">Injected as env vars at session start. Values in macOS keychain — agent cannot read them.</p>

      {/* Existing secrets */}
      {loadErr && <LoadError what="secrets" onRetry={reload} />}
      {secrets === null ? (
        <div className="secrets-loading">Loading…</div>
      ) : secrets.length > 0 && (
        <ul className="secrets-list">
          {secrets.map(s => (
            <li key={s.name} className="secrets-row">
              <code className="secrets-name">{s.name}</code>
              <span className="secrets-value">••••••</span>
              <button className="secrets-delete" title="Remove" onClick={() => handleDelete(s.name)}>×</button>
            </li>
          ))}
        </ul>
      )}

      <div className="secrets-add-section">
        <div className="secrets-section-label">Add secret</div>

        {/* Smart paste */}
        <textarea
          className="secrets-paste-area"
          placeholder={'Paste credentials block, .env lines, or JSON:\nexport AWS_ACCESS_KEY_ID=AKIA...\nAWS_SECRET_ACCESS_KEY=abc...\n{"OPENAI_API_KEY":"sk-..."}'}
          value={pasteText}
          onChange={e => handlePasteChange(e.target.value)}
          rows={4}
        />
        {parsed.length > 0 && (
          <div className="secrets-parsed-preview">
            <span className="secrets-parsed-label">Detected {parsed.length} secret{parsed.length > 1 ? 's' : ''}:</span>
            {parsed.map(p => (
              <span key={p.name} className={`secrets-parsed-item ${existingNames.has(p.name) ? 'will-overwrite' : ''}`}
                    title={existingNames.has(p.name) ? 'Will overwrite existing' : ''}>
                {p.name}{existingNames.has(p.name) ? ' ↺' : ''}
              </span>
            ))}
            <button className="secrets-save-btn" disabled={savingBatch} onClick={handleSaveBatch}>
              {savingBatch ? '…' : `Save ${parsed.length}`}
            </button>
            <button className="secrets-cancel-btn" onClick={() => { setPasteText(''); setParsed([]) }}>Clear</button>
          </div>
        )}

        {/* Manual single entry */}
        <div className="secrets-manual-row">
          <input className="secrets-input" placeholder="NAME" value={name} autoFocus={!pasteText}
                 onChange={e => setName(e.target.value.toUpperCase().replace(/\s/g, '_'))}
                 onKeyDown={e => e.key === 'Enter' && document.querySelector('.secrets-input-value')?.focus()} />
          <div className="secrets-value-wrap">
            <input className="secrets-input secrets-input-value" placeholder="value"
                   type={showValue ? 'text' : 'password'}
                   value={value} onChange={e => setValue(e.target.value)}
                   onKeyDown={e => { if (e.key === 'Enter') handleAdd() }} />
            <button type="button" className="secrets-eye-btn" title={showValue ? 'Hide' : 'Show'}
                    onClick={() => setShowValue(v => !v)}>
              {showValue ? '🙈' : '👁'}
            </button>
          </div>
          <button className="secrets-save-btn" disabled={saving || !name.trim() || !value.trim()} onClick={handleAdd}>
            {saving ? '…' : 'Save'}
          </button>
        </div>
      </div>
    </div>
  )

  if (modal) {
    return (
      <div className="secrets-modal-overlay" onClick={onClose}>
        {content}
      </div>
    )
  }

  if (children) return children({ toggleBtn: null, body: content })
  return content
}

function TaskStack({ sessionId, stack, setStack, canSend }) {
  const notify = useToast()
  const [autoAdvance, setAutoAdvanceState] = useState(false)
  const [expanded, setExpanded] = useState(false)

  useEffect(() => {
    if (!sessionId) return
    api.getAutoAdvance(sessionId)
      .then(d => setAutoAdvanceState(!!d.enabled)).catch(() => {})
  }, [sessionId])

  const toggleAutoAdvance = () => {
    const next = !autoAdvance
    setAutoAdvanceState(next)
    api.setAutoAdvance(sessionId, next).catch(err => {
      setAutoAdvanceState(!next)
      notify(failText('Auto-advance', err), 'error')
    })
  }

  const deleteItem = (itemId) => {
    api.deleteStackItem(sessionId, itemId)
      .then(d => { if (d.items) setStack(d.items) })
      .catch(err => notify(failText('Removing the queue item', err), 'error'))
  }

  const moveItem = (fromIdx, toIdx) => {
    if (fromIdx === toIdx || toIdx < 0 || toIdx >= stack.length) return
    const next = [...stack]
    const [moved] = next.splice(fromIdx, 1)
    next.splice(toIdx, 0, moved)
    setStack(next)
    api.reorderStack(sessionId, next.map(i => i.id))
      .then(d => { if (d.items) setStack(d.items) })
      .catch(() => notify('Could not reorder the queue', 'error'))
  }

  const sendNext = () => {
    api.sendNextStackItem(sessionId)
      .then(d => {
        if (d.error) { notify(d.error, 'error'); return }
        setStack(d.remaining || [])
      })
      .catch(() => notify('Could not send', 'error'))
  }

  if (!stack.length) return null

  return (
    <div className="task-stack">
      {/* Compact toggle bar — no full-width header */}
      <div className="stack-toggle-row">
        <button className="stack-toggle-btn" onClick={() => setExpanded(v => !v)}
                title={expanded ? 'Collapse queue' : 'Expand queue'}>
          {expanded ? '▾' : '▸'} Queue ({stack.length})
        </button>
        <label className="stack-auto" title="Automatically send next item when session goes idle">
          <input type="checkbox" checked={autoAdvance} onChange={toggleAutoAdvance} />
          auto
        </label>
        {canSend && (
          <button className="stack-send-next" onClick={sendNext} title="Send next item now">
            ↗ Send next
          </button>
        )}
      </div>
      {expanded && (
        <ul className="stack-list">
          {stack.map((item, i) => (
            <StackItem
              key={item.id}
              item={item}
              index={i}
              count={stack.length}
              sessionId={sessionId}
              setStack={setStack}
              onDelete={deleteItem}
              onMove={moveItem}
            />
          ))}
        </ul>
      )}
    </div>
  )
}

function CopyButton({ text }) {
  const [copied, setCopied] = useState(false)
  if (!text) return null
  const copy = () => {
    const done = () => { setCopied(true); setTimeout(() => setCopied(false), 1500) }
    // navigator.clipboard requires a secure context (HTTPS).
    // Over plain HTTP (Tailscale without TLS) fall back to execCommand.
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done).catch(() => fallback())
    } else {
      fallback()
    }
    function fallback() {
      const el = document.createElement('textarea')
      el.value = text
      el.style.cssText = 'position:fixed;top:-9999px;left:-9999px;opacity:0'
      document.body.appendChild(el)
      el.focus()
      el.select()
      try { document.execCommand('copy'); done() } catch (_) {}
      document.body.removeChild(el)
    }
  }
  return (
    <button className={`chat-copy-btn${copied ? ' chat-copy-btn--copied' : ''}`} onClick={copy} title="Copy to clipboard">
      {copied ? '✓' : '⎘'}
    </button>
  )
}

// Renders a markdown message in full. Very long messages are collapsed to a
// head by default (rendering a 100k-char string on every transcript update is
// expensive), with a toggle to reveal the rest. The old behavior sliced at 16k
// and showed a dead "…truncated" marker, so the tail of long agent turns was
// simply lost.
const MARKDOWN_COLLAPSE_AT = 16000

function ExpandableMarkdown({ text }) {
  const [expanded, setExpanded] = useState(false)
  if (!text) return null
  const long = text.length > MARKDOWN_COLLAPSE_AT
  if (!long || expanded) {
    return (
      <>
        <Markdown text={text} />
        {long && (
          <button className="chat-expand-btn" onClick={() => setExpanded(false)}>
            Show less
          </button>
        )}
      </>
    )
  }
  return (
    <>
      <Markdown text={text.slice(0, MARKDOWN_COLLAPSE_AT)} />
      <button className="chat-expand-btn" onClick={() => setExpanded(true)}>
        Show full message ({(text.length / 1000).toFixed(0)}k characters)
      </button>
    </>
  )
}

// Context use, shown only once it asks for action (roadmap 2b). From 25 % it
// turned amber on almost every session and read like a fuel gauge during the
// work. kiro-cli has no compaction threshold to follow (`kiro-cli settings
// list` offers only chat.enableContextUsageIndicator), so the chip appears at
// 70 % with the /compact offer and turns red at 85 %. The right pane still
// shows the exact figure for anyone who looks.
const CTX_SHOW = 70
const CTX_WARN = 85
function ContextPct({ pct, onCompact }) {
  if (!pct) return null
  const n = parseFloat(pct)
  if (!(n >= CTX_SHOW)) return null
  const cls = `detail-context-pct ${n >= CTX_WARN ? 'ctx-warn' : 'ctx-medium'}`
  return (
    <span className={cls}
          data-tooltip={onCompact ? 'Compact?' : `Context: ${pct}`}
          onClick={onCompact || undefined}
          role={onCompact ? 'button' : undefined}
          aria-label={onCompact ? 'Run /compact to reduce context' : undefined}
          tabIndex={onCompact ? 0 : undefined}
          onKeyDown={onCompact ? (e) => { if (e.key === 'Enter' || e.key === ' ') onCompact() } : undefined}
          style={onCompact ? { cursor: 'pointer' } : {}}>
      ◔ {pct}{onCompact ? ' · compact?' : ''}
    </span>
  )
}

// Composer for a chat that is still starting: kiro-cli has no prompt yet, so
// only text and pastes are offered (no keys, chips, or queue that need a live
// pane). The text is the panel's own draft, so it is still there when the
// chat comes up and the full composer takes over.
function EarlyComposer({ value, onChange, onSend, attachments, onPaste, onRemove }) {
  const ref = useRef(null)
  const growRef = useAutoGrow(ref)
  useEffect(() => { ref.current?.focus() }, [])
  const ready = attachments.filter(a => !a.uploading)
  const uploading = attachments.length > ready.length
  const canSubmit = !uploading && (!!value.trim() || ready.length > 0)
  const submit = (e) => {
    e?.preventDefault()
    if (!canSubmit) return
    onSend(value, ready)
  }
  return (
    <form className="composer-row" onSubmit={submit}>
      {attachments.length > 0 && <PasteAttachments attachments={attachments} onRemove={onRemove} />}
      <textarea ref={growRef} className="composer-input" rows={2} value={value}
                placeholder="Starting… type now, it sends as soon as the session is ready"
                onChange={e => onChange(e.target.value)}
                onPaste={onPaste}
                onKeyDown={e => { if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) submit(e) }} />
      <button type="submit" className="dispatch-btn" disabled={!canSubmit}>Send</button>
    </form>
  )
}

// Right pane width: drag its left edge, arrow keys on the handle, double-click
// to reset. The transcript column keeps at least RP_MAIN_MIN.
// Pane poll while the window is hidden and auto-approve is on: a held prompt
// waits at most this long. WebKit throttles hidden timers to about 1 s anyway.
const HIDDEN_AUTO_APPROVE_MS = 2000

const RP_MIN_W = 280
const RP_MAX_W = 720
const RP_DEFAULT_W = 360
const RP_MAIN_MIN = 380

function DetailPanel({ session, onClose, onTakeover, onResume, onRefresh, onSelect, options, expanded, onToggleExpand, focusMode, onToggleFocus, paneTheme, sessions, onNewSession, onNewChat, onRestartHere, fromWall, favourites, onToggleFavourite , earlyOutbox, onEarlySend, chatKey}) {
  const notify = useToast()
  const askConfirm = useConfirm()
  const sessionsCtx = useSessions()
  // xterm.js requires canvas — doesn't work in mobile browsers
  const isMobileBrowser = window.innerWidth <= 768 || navigator.maxTouchPoints > 1
  const [detail, setDetail] = useState(null)
  // Mirrors the derived view below. Kept because the pane-poll and auto-scroll
  // Which terminal `Hand off` uses. Configurable in Settings → General; the
  // button applies it directly rather than making you pick every time.
  const [handoffTerminal, setHandoffTerminal] = useState(
    () => localStorage.getItem('handoff-terminal') || 'terminal')
  useEffect(() => {
    settingsApi.getSettings()
      .then(s => { if (s['handoff-terminal']) setHandoffTerminal(s['handoff-terminal']) })
      .catch(() => {})
  }, [])
  // Transcript is always the default view — it streams live updates while the
  // agent is active. `viewOverride` pins to raw pane or shell explicitly.
  const [viewOverride, setViewOverride] = useState(null)  // null | 'raw' | 'transcript'
  // Right pane: Session info, Files or Shell, one at a time. It starts closed
  // every time a session opens and opens only from its header icons; the last
  // tool and the width are kept per device.
  const [rpOpen, setRpOpen] = useState(false)
  const [rpTool, setRpTool] = useState(() => {
    try { const t = localStorage.getItem('rpane-tool'); return RP_TOOLS.some(x => x.id === t) ? t : 'info' } catch { return 'info' }
  })
  const [rpWidth, setRpWidth] = useState(() => {
    try { const v = parseInt(localStorage.getItem('rpane-width'), 10); return v >= RP_MIN_W && v <= RP_MAX_W ? v : RP_DEFAULT_W } catch { return RP_DEFAULT_W }
  })
  const shellShown = rpOpen && rpTool === 'shell'
  const panelRef = useRef(null)
  const headerRef = useRef(null)
  const [headerH, setHeaderH] = useState(54)
  const [panelW, setPanelW] = useState(0)
  // The pane starts below the session header, which grows when its title or
  // actions wrap; and it gives way when the window narrows, so the stored
  // width never squeezes the transcript below RP_MAIN_MIN.
  useLayoutEffect(() => {
    const head = headerRef.current, panel = panelRef.current
    if (!head || !panel || typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver(() => {
      setHeaderH(Math.round(head.getBoundingClientRect().height))
      setPanelW(Math.round(panel.getBoundingClientRect().width))
    })
    ro.observe(head)
    ro.observe(panel)
    return () => ro.disconnect()
  }, [])
  const rpShownW = panelW ? Math.max(RP_MIN_W, Math.min(rpWidth, panelW - RP_MAIN_MIN)) : rpWidth
  const [pane, setPane] = useState('')
  const [width, setWidth] = useState(() =>
    clampPanelWidth(Number(localStorage.getItem('detail-width')) || PANEL_DEFAULT))
  const widthRef = useRef(width)
  const [draft, setDraft] = useState(() => localStorage.getItem(`draft:${session?.id}`) || '')
  // Paste attachment tiles — large pastes are stored as files, tiles replace the text wall
  const { attachments, onPaste: onPasteAttachment, removeAttachment, clearAttachments, setAttachments } =
    usePasteAttachments({ sessionId: session?.id })
  // Per-session composer history, survives closing the panel and a reload.
  const [history, setHistory] = useState(
    () => readHistory(session.id))
  const [historyIndex, setHistoryIndex] = useState(-1)
  const preDraftRef = useRef('')  // draft saved before first ↑ recall, restored on ↓ to -1
  const draftInitializedRef = useRef(false)  // true once loadHistoryFromPrefs has run
  // Whose text the composer holds. A chat opened from "+" changes id twice
  // (ghost, pending:<nonce>, real session) while it stays one conversation;
  // `chatKey` is the same across those, so what is typed meanwhile stays put.
  const draftOwnerRef = useRef(chatKey || session?.id)
  const keepDraftRef = useRef(false)
  const draftValueRef = useRef(draft)
  draftValueRef.current = draft
  const [echo, setEcho] = useState('')
  const [prompting, setPrompting] = useState(false)
  // When a prompt was last answered, and the pane loader, so answering can hide
  // the menu at once and re-capture rather than waiting out the poll. See
  // `respond` below for why both are refs.
  const answeredPromptRef = useRef(0)
  const loadPaneRef = useRef(null)
  const autoApproveKey = `auto-approve:${session?.id}`
  const [autoApprove, setAutoApprove] = useState(() => !!localStorage.getItem(`auto-approve:${session?.id}`))
  // Polls that only feed the screen stop while the window is hidden (minimised
  // or covered) and fetch once when it shows again. See usePageVisible.
  const pageVisible = usePageVisible()
  const toggleAutoApprove = () => {
    const next = !autoApprove
    setAutoApprove(next)
    if (next) localStorage.setItem(autoApproveKey, '1')
    else localStorage.removeItem(autoApproveKey)
  }

  // Corrections — one-press logging, confirm/withdraw after the fact
  const [corrections, setCorrections] = useState([])
  const [showCorrections, setShowCorrections] = useState(false)
  // Save-as-template modal state
  const [satModal, setSatModal] = useState(null) // { afterSeq: number } | null
  useEffect(() => {
    if (!session?.id || !showCorrections) return
    api.getCorrections(session.id)
      .then(d => { if (d.corrections) setCorrections(d.corrections) })
      .catch(() => {})
  }, [session?.id, showCorrections])
  const logCorrection = () => {
    api.addCorrection(session.id)
      .then(rec => {
        if (rec.ok) {
          notify('Correction logged — confirm and add a note below', 'info')
          setCorrections(c => [rec, ...c])
          setShowCorrections(true)
        } else {
          notify(rec.error || 'Could not log correction', 'error')
        }
      })
      .catch(() => notify('Backend unreachable', 'error'))
  }
  const setStatus = (id, status, note = '') => {
    api.updateCorrection(id, status, note)
      .then(rec => {
        if (rec.ok) setCorrections(c => c.map(x => x.id === id ? { ...x, status, note } : x))
        else notify(rec.error || 'Update failed', 'error')
      })
      .catch(() => notify('Backend unreachable', 'error'))
  }

  // Applies to Live, Activity and Last Output alike, and persists.
  // paneTheme is now lifted to App and passed as a prop.
  const liveRef = useRef(null)
  const metricRef = useRef(null)
  const paneBoxRef = useRef(null)
  // Whether the Live view is following the newest output. Set false when the
  // user scrolls up, so polling does not fight them for the scrollbar.
  const followPaneRef = useRef(true)
  const followTranscriptRef = useRef(true)
  const prevMsgCountRef = useRef(0)
  const [atBottom, setAtBottom] = useState(true)
  const [atTranscriptBottom, setAtTranscriptBottom] = useState(true)
  // Last geometry we asked tmux for, so an unchanged measurement costs nothing.
  const sentSizeRef = useRef({ cols: 0, rows: 0 })
  const [paneRows, setPaneRows] = useState(0)
  const [renaming, setRenaming] = useState(false)
  const [titleDraft, setTitleDraft] = useState('')
  const [sending, setSending] = useState(false)
  const [stack, setStack] = useState([])
  const [slashQueue, setSlashQueue] = useState([])
  const [slashDraft, setSlashDraft] = useState('')
  const [checkpoints, setCheckpoints] = useState([])  // rewind markers
  // True while the backend is driving kiro-cli's /rewind picker. Blocks a
  // second click: two overlapping rewinds would fight over the same keystrokes.
  const [rewinding, setRewinding] = useState(false)
  const [delivery, setDelivery] = useState(null)  // steering delivery record
  const [durationRecord, setDurationRecord] = useState(null)  // task 7: duration data
  const [pendingScreenshots, setPendingScreenshots] = useState([])
  const [chipPreview, setChipPreview] = useState(null) // {url, x, y}
  const [chipPreviewBlob, setChipPreviewBlob] = useState(null) // blob URL for the preview img
  const [chipPreviewError, setChipPreviewError] = useState(null)
  // Fetch screenshot via JS (carries X-Local-Token injected by app.py) and
  // create a blob URL — <img src> bypasses fetch/XHR and cannot carry auth headers.
  useEffect(() => {
    if (!chipPreview?.url) { setChipPreviewBlob(null); setChipPreviewError(null); return }
    let revoked = false
    setChipPreviewError(null)
    fetch(chipPreview.url)
      .then(r => {
        if (!r.ok) { setChipPreviewError(`HTTP ${r.status}`); return null }
        return r.blob()
      })
      .then(blob => {
        if (!blob || revoked) return
        setChipPreviewBlob(URL.createObjectURL(blob))
      })
      .catch(e => { if (!revoked) setChipPreviewError(e.message) })
    return () => {
      revoked = true
      setChipPreviewBlob(prev => { if (prev) URL.revokeObjectURL(prev); return null })
    }
  }, [chipPreview?.url])
  const dismissedScreenshots = useRef(new Set()) // names dismissed this session
  const [autoAdvance, setAutoAdvance] = useState(false)

  // --- CLI binding ---
  const {
    cliStatus, cliSendMode, setCLISendMode,
    openCliBinder, cliBindOpen, setCliBindOpen,
    cliInstances, bindCli, unbindCli,
  } = useCLI(session?.id, notify)
  const sendToCli = (text) => {
    cliApi.sendToCLI(session.id, text)
      .then(d => {
        if (d.ok) {
          notify('Sent to CLI', 'info')
          setDraft(''); if (draftRef.current) draftRef.current.value = ''
          setHistory(prev => { const h = [text, ...prev.filter(x => x !== text)].slice(0, HISTORY_LIMIT); writeHistory(session.id, h); return h })
          setHistoryIndex(-1)
        } else if (d.busy) {
          notify('CLI is busy — use "New session here" to start a parallel session', 'warn')
        } else {
          notify(d.error || 'Send failed', 'error')
        }
      })
      .catch(err => notify(failText('Send to CLI', err), 'error'))
  }
  // Chips bar: auto-open when session is active, collapsible when idle
  const [chipsOpen, setChipsOpen] = useState(() => localStorage.getItem('detail-chips-open') === '1')
  // Restore from backend on mount — localStorage is wiped when WKWebView restarts
  useEffect(() => {
    settingsApi.getSettings().then(d => {
      if (d['detail-chips-open'] !== undefined) {
        const v = d['detail-chips-open'] === true || d['detail-chips-open'] === '1'
        setChipsOpen(v)
        localStorage.setItem('detail-chips-open', v ? '1' : '0')
      }
    }).catch(() => {})
  }, [])
  const termRef = useRef(null)
  const draftRef = useRef(null)
  const draftGrowRef = useAutoGrow(draftRef)
  // Transcript with seq numbers for branch-at-turn
  const [messages, setMessages] = useState(null)
  const [loadingMessages, setLoadingMessages] = useState(false)
  const [messagesError, setMessagesError] = useState(null)
  const transcriptMaxSeq = useRef(-1)
  // Live streaming text from ACP agent_message_chunk events (word-by-word)
  const [streamingText, setStreamingText] = useState('')
  const streamingCursorRef = useRef(-1)  // last ACP event index consumed
  const streamingEsRef = useRef(null)    // active EventSource
  // In-memory transcript cache — keyed by session id, capped at 20 sessions.
  // Allows instant display when switching back to a previously-viewed session.
  const transcriptCache = useRef({})
  // Guard ref: tracks which session id we've already triggered a load for,
  // so the effect fires exactly once per session rather than on every render
  // that finds messages===null (which caused an infinite retry storm on error).
  const transcriptLoadedFor = useRef(null)

  const sideChatRef = useRef(null)
  const [overflowOpen, setOverflowOpen] = useState(false)
  const [secretsModalOpen, setSecretsModalOpen] = useState(false)
  const [chipsModalOpen, setChipsModalOpen] = useState(false)
  // Merged starter chips shown above composer: project chips (+ global if includeGlobal), or global only
  const [starterChips, setStarterChips] = useState([])
  // Close overflow menu when clicking outside it or pressing Escape
  useEffect(() => {
    if (!overflowOpen) return
    const handler = (e) => {
      if (e.key === 'Escape') { setOverflowOpen(false); return }
      if (!e.target.closest('.detail-overflow-wrap')) setOverflowOpen(false)
    }
    document.addEventListener('keydown', handler)
    document.addEventListener('mousedown', handler)
    return () => {
      document.removeEventListener('keydown', handler)
      document.removeEventListener('mousedown', handler)
    }
  }, [overflowOpen])

  // Derived from detail (once loaded) or the session prop while loading.
  // Declared here — before any effect — so every effect can reference them.
  const [reanimating, setReanimating] = useState(false)
  const control = detail?.control || session.control
  const status = detail?.status || session.status
  // A stalled session is still 'managed' and its composer still accepts
  // keystrokes — which is the trap: every submit dies at the dropped link and
  // never reaches the JSONL. Lock the composer until it is reanimated so no
  // prompt is typed into the void.
  const canSend = (control === 'managed' || control === 'acp') && status !== 'stalled'

  // Transcript is always the default. Raw pane requires an explicit override.
  const isWorking = status === 'thinking' || status === 'running' || status === 'awaiting-approval'
  const canLive = canSend
  // The starting composer gives way to the full one when the chat comes up.
  // Keep the caret in it, or Enter after typing early goes nowhere.
  const hadEarlyRef = useRef(false)
  if (onEarlySend && !canSend) hadEarlyRef.current = true
  useEffect(() => {
    if (!canSend || !hadEarlyRef.current) return
    hadEarlyRef.current = false
    const t = draftRef.current
    if (!t || (document.activeElement && document.activeElement !== document.body)) return
    t.focus(); t.setSelectionRange(t.value.length, t.value.length)
  }, [canSend])
  const effectiveView = viewOverride
    ? (viewOverride === 'raw' && !canLive ? 'transcript' : viewOverride)
    : 'transcript'

  // --- Multi-shell state (per-folder named sessions) ---
  const [activeShellId, setActiveShellId] = useState(null) // which shell tab is open
  const [shells, setShells] = useState([])          // list of known shells for this cwd
  const [shellPane, setShellPane] = useState('')
  const [shellSt, setShellSt] = useState(null)
  const [shellCmd, setShellCmd] = useState('')
  const [shellBusy, setShellBusy] = useState(false)
  const [shellRawMode, setShellRawMode] = useState(() => localStorage.getItem('shell-raw-mode') === '1')
  const shellRawRef = useRef(null)
  const shellLastEscRef = useRef(0)  // timestamp of last Esc press for double-Esc exit

  const setShellRaw = (val) => {
    setShellRawMode(val)
    localStorage.setItem('shell-raw-mode', val ? '1' : '0')
  }
  const shellPaneRef = useRef(null)
  const shellMetricRef = useRef(null)
  const shellSentSizeRef = useRef({ cols: 0, rows: 0 })

  // --- Minimized session tabs ---
  // Closing a tab does NOT stop the session — it just hides its tab from the
  // strip (a browser-tab minimize). Selecting the session again (from the grid
  // or the restore control) brings the tab back. Persisted so it survives
  // navigation and reloads.
  const [minimizedTabs, setMinimizedTabs] = useState(() => {
    try { return new Set(JSON.parse(localStorage.getItem('minimized-tabs') || '[]')) }
    catch { return new Set() }
  })
  const persistMinimized = (nextSet) => {
    setMinimizedTabs(nextSet)
    localStorage.setItem('minimized-tabs', JSON.stringify([...nextSet]))
  }
  const minimizeTab = (id) => {
    const next = new Set(minimizedTabs); next.add(id); persistMinimized(next)
  }
  const restoreTab = (id) => {
    const next = new Set(minimizedTabs); next.delete(id); persistMinimized(next)
  }
  // The active session is always visible — you're looking at it. Un-minimize it
  // as a side effect so re-selecting a minimized session restores its tab.
  useEffect(() => {
    if (session?.id && minimizedTabs.has(session.id)) restoreTab(session.id)
  }, [session?.id])
  const dsnSessionsRef = useRef(null)  // scroll container for the tab strip arrows
  // Enable the tab arrows only when the strip actually overflows, and reflect
  // whether there's room to scroll further in each direction.
  const [dsnScroll, setDsnScroll] = useState({ left: false, right: false })
  const measureDsn = () => {
    const el = dsnSessionsRef.current
    if (!el) return
    const maxScroll = el.scrollWidth - el.clientWidth
    setDsnScroll({
      left: el.scrollLeft > 1,
      right: maxScroll > 1 && el.scrollLeft < maxScroll - 1,
    })
  }
  useEffect(() => {
    measureDsn()
    const el = dsnSessionsRef.current
    if (!el) return
    el.addEventListener('scroll', measureDsn, { passive: true })
    const ro = new ResizeObserver(measureDsn)
    ro.observe(el)
    window.addEventListener('resize', measureDsn)
    return () => {
      el.removeEventListener('scroll', measureDsn)
      ro.disconnect()
      window.removeEventListener('resize', measureDsn)
    }
  }, [session?.id, minimizedTabs])
  // Keep the active tab in view. Scroll only the strip horizontally — never let
  // scrollIntoView move the surrounding panel. Runs after paint so layout is settled.
  useEffect(() => {
    const el = dsnSessionsRef.current
    if (!el) return
    const active = el.querySelector('.dsn-tab[data-active]')
    if (!active) return
    const elRect = el.getBoundingClientRect()
    const aRect = active.getBoundingClientRect()
    let delta = 0
    if (aRect.left < elRect.left) delta = aRect.left - elRect.left - 8
    else if (aRect.right > elRect.right) delta = aRect.right - elRect.right + 8
    if (delta !== 0) el.scrollBy({ left: delta, behavior: 'smooth' })
  }, [session?.id, minimizedTabs])

  // Refresh shell list when session changes — useLayoutEffect for instant clear before paint
  useLayoutEffect(() => {
    setActiveShellId(null)
    setShellPane('')
    setShellSt(null)
    shellsApi.listShells().then(d => {
      const all = d.shells || []
      setShells(all)
      const cwd = session?.cwd || ''
      const match = all.find(sh => sh.cwd === cwd || sh.cwd.startsWith(cwd + '/') || cwd.startsWith(sh.cwd + '/'))
      if (match) setActiveShellId(match.shell_id)
    }).catch(() => {})
  }, [session?.id])

  // Poll active shell pane — only when shell view is visible.
  // In raw mode poll faster for responsive feel, but NEVER resurrect 150ms
  // on load — require the user to have the shell tab open.
  useEffect(() => {
    if (!activeShellId || !shellShown || !pageVisible) return
    let active = true
    const poll = () => shellsApi.getShellPane(activeShellId)
      .then(d => { if (!active) return; setShellSt(d); setShellPane(d.pane || '') })
      .catch(() => {})
    poll()
    const iv = setInterval(poll, shellRawMode ? 150 : 1200)
    return () => { active = false; clearInterval(iv) }
  }, [activeShellId, shellRawMode, shellShown, pageVisible])

  // Auto-scroll shell pane
  useEffect(() => {
    const box = shellPaneRef.current
    if (box) box.scrollTop = box.scrollHeight
  }, [shellPane])

  // Resize shell tmux window to match rendered box
  useEffect(() => {
    if (!activeShellId || !shellSt?.alive) return
    const box = shellPaneRef.current, probe = shellMetricRef.current
    if (!box || !probe) return
    let timer
    const measure = () => {
      const cell = probe.getBoundingClientRect()
      const cw = cell.width / CELL_SAMPLE
      if (!(cw > 0) || !(cell.height > 0)) return
      const style = getComputedStyle(box)
      const usable = box.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight)
      const cols = Math.max(PANE_MIN_COLS, Math.floor(usable / cw))
      const rows = Math.max(PANE_MIN_ROWS, Math.floor(box.clientHeight / cell.height))
      const sent = shellSentSizeRef.current
      if (sent.cols === cols && sent.rows === rows) return
      shellSentSizeRef.current = { cols, rows }
      shellsApi.shellResize(activeShellId, cols, rows)
        .catch(() => { shellSentSizeRef.current = { cols: 0, rows: 0 } })
    }
    const observer = new ResizeObserver(() => { clearTimeout(timer); timer = setTimeout(measure, 120) })
    observer.observe(box)
    measure()
    return () => { clearTimeout(timer); observer.disconnect() }
  }, [activeShellId, shellSt?.alive])

  const openShellForCwd = (cwd) => {
    setShellBusy(true)
    shellsApi.openShell(cwd || session?.cwd || '~')
      .then(d => {
        if (d.ok) {
          setActiveShellId(d.shell_id)
          setShellSt(d)
          setShellPane('')
          shellsApi.listShells().then(r => setShells(r.shells || [])).catch(() => {})
        } else {
          notify(d.error || 'Failed to open shell', 'error')
        }
      })
      .catch(() => notify('Shell open failed', 'error'))
      .finally(() => setShellBusy(false))
  }

  const closeShellTab = (shellId) => {
    shellsApi.closeShell(shellId).then(() => {
      shellsApi.listShells().then(d => {
        const sessionCwd = session?.cwd || ''
        const remaining = (d.shells || []).filter(sh =>
          !sessionCwd || sh.cwd === sessionCwd ||
          sh.cwd.startsWith(sessionCwd + '/') ||
          sessionCwd.startsWith(sh.cwd + '/')
        )
        setShells(d.shells || [])
        if (activeShellId === shellId) {
          if (remaining.length > 0) {
            setActiveShellId(remaining[remaining.length - 1].shell_id)
          } else {
            setActiveShellId(null) // the pane shows "Open shell" again
          }
        }
      }).catch(() => {})
    }).catch(err => notify(failText('Closing the shell', err), 'error'))
  }

  const shellAct = (path, body) => {
    if (!activeShellId) return
    setShellBusy(true)
    const fn = path === 'input'
      ? shellsApi.shellInput(activeShellId, body.text)
      : path === 'key'
        ? shellsApi.shellKey(activeShellId, body.key)
        : path === 'close'
          ? shellsApi.closeShell(activeShellId)
          : Promise.resolve({})
    fn.then(() => shellsApi.getShellPane(activeShellId)
        .then(d => { setShellSt(d); setShellPane(d.pane || '') }).catch(() => {}))
      .catch(() => {})
      .finally(() => setShellBusy(false))
  }

  const shellSend = (text) => {
    if (!text.trim() || !activeShellId) return
    setShellCmd('')
    setShellBusy(true)
    shellsApi.shellInput(activeShellId, text)
      .finally(() => setShellBusy(false))
  }

  // Translate a browser KeyboardEvent to a tmux send-keys string.
  // Returns null for keys we want to let the browser handle (F5, browser shortcuts).
  const keyEventToTmux = (e) => {
    const c = e.ctrlKey, a = e.altKey, s = e.shiftKey, k = e.key
    // Ctrl combos
    if (c && !a) {
      const map = {
        'a':'C-a','b':'C-b','c':'C-c','d':'C-d','e':'C-e','f':'C-f',
        'g':'C-g','h':'C-h','i':'C-i','j':'C-j','k':'C-k','l':'C-l',
        'm':'C-m','n':'C-n','o':'C-o','p':'C-p','q':'C-q','r':'C-r',
        's':'C-s','t':'C-t','u':'C-u','v':'C-v','w':'C-w','x':'C-x',
        'y':'C-y','z':'C-z',
        '[':'Escape','\\':'C-\\',']':'C-]',
      }
      if (map[k.toLowerCase()]) return map[k.toLowerCase()]
    }
    // Alt/Meta combos — tmux uses M- prefix
    if (a && !c) {
      if (k.length === 1) return `M-${k}`
      const amap = { 'ArrowLeft':'M-Left','ArrowRight':'M-Right','ArrowUp':'M-Up','ArrowDown':'M-Down','Backspace':'M-BSpace' }
      if (amap[k]) return amap[k]
    }
    // Special keys
    const specials = {
      'Enter':'Enter','Escape':'Escape','Tab': s ? 'BTab' : 'Tab',
      'Backspace':'BSpace','Delete':'DC','Insert':'IC',
      'ArrowUp':'Up','ArrowDown':'Down','ArrowLeft':'Left','ArrowRight':'Right',
      'Home':'Home','End':'End','PageUp':'PageUp','PageDown':'PageDown',
      'F1':'F1','F2':'F2','F3':'F3','F4':'F4','F5':'F5',
      'F6':'F6','F7':'F7','F8':'F8','F9':'F9','F10':'F10',
      'F11':'F11','F12':'F12',
    }
    if (specials[k]) return specials[k]
    // Printable single chars
    if (k.length === 1 && !c) return k
    return null
  }

  // When raw mode is active, focus the capture div and relay all keys to tmux
  useEffect(() => {
    if (shellRawMode && shellRawRef.current) shellRawRef.current.focus()
  }, [shellRawMode])

  // Reset transcript when the session changes so stale messages never bleed across.
  // useLayoutEffect runs before paint — prevents one render frame of old content showing.
  useLayoutEffect(() => {
    // Seed from cache for instant display; fall back to null (loading state)
    const cached = session?.id ? (transcriptCache.current[session.id] || null) : null
    setMessages(cached)
    setLoadingMessages(!cached)
    setMessagesError(null)
    transcriptMaxSeq.current = -1
    transcriptLoadedFor.current = null
    finalFetchTimersRef.current.forEach(clearTimeout)
    finalFetchTimersRef.current = []
    prevJsonlMtimeRef.current = null
    lastSyncedMtimeRef.current = 0
    setViewOverride(null)  // clear any manual pin when switching sessions
    setCorrections([])     // clear stale corrections before the fetch for the new session
    // Reset streaming state
    setStreamingText('')
    streamingCursorRef.current = -1
    if (streamingEsRef.current) { streamingEsRef.current.close(); streamingEsRef.current = null }
    // Close side chat when switching sessions
    sideChatRef.current?.close()
  }, [session.id])

  // Auto-open chips only when awaiting approval — user needs keys then.
  // Don't auto-open during thinking/running: it eats vertical space and the
  // user can open manually with the ⌃ toggle when needed.
  useEffect(() => {
    if (status === 'awaiting-approval') setChipsOpen(true)
  }, [status])

  // Keep a ref to messages so the polling interval can read the latest seq
  // without restarting on every append.
  const messagesRef = useRef(null)
  useEffect(() => { messagesRef.current = messages }, [messages])

  // The session id the panel is currently showing. Read inside fetch callbacks
  // so a response that lands after the user switched sessions is dropped.
  const sessionIdRef = useRef(session.id)
  sessionIdRef.current = session.id
  // jsonl mtime at the last completed sync, so an idle tick can skip the fetch
  // when the file has not moved. Walking a large JSONL is not free, and idle
  // polling exists only as a safety net behind the mtime signal.
  const lastSyncedMtimeRef = useRef(0)

  // Merge a fetched page into the transcript: append entries we do not have and
  // replace ones the backend returned a fuller version of. kiro can write a
  // message line and complete its text a moment later, so "same seq, more text"
  // is a real case, not a defensive one.
  const applyTranscriptPage = useCallback((sid, incoming) => {
    if (!incoming || !incoming.length) return
    setMessages(prev => {
      if (!prev || !prev.length) {
        transcriptMaxSeq.current = Math.max(transcriptMaxSeq.current, incoming[incoming.length - 1].seq)
        transcriptCache.current[sid] = incoming
        return incoming
      }
      const bySeq = new Map(prev.map(m => [m.seq, m]))
      let changed = false
      for (const m of incoming) {
        const old = bySeq.get(m.seq)
        if (!old) { bySeq.set(m.seq, m); changed = true }
        else if (old.text !== m.text
                 || (old.tools?.length || 0) !== (m.tools?.length || 0)
                 || (old.results || 0) !== (m.results || 0)) {
          bySeq.set(m.seq, m); changed = true
        }
      }
      if (!changed) return prev
      const next = [...bySeq.values()].sort((a, b) => a.seq - b.seq)
      transcriptMaxSeq.current = Math.max(transcriptMaxSeq.current, next[next.length - 1].seq)
      transcriptCache.current[sid] = next
      return next
    })
  }, [])

  // One incremental transcript fetch. It asks from one seq *before* the newest
  // entry we hold: the endpoint returns strictly seq > after, so asking from the
  // newest seq could never return an updated version of that same line. That is
  // how a last message written short (or written just as we read it) stayed
  // short until the panel was closed and reopened.
  const syncTranscript = useCallback((sid, limit = 200) => {
    const after = Math.max(transcriptMaxSeq.current - 1, -1)
    return api.getMessages(sid, after, limit).then(d => {
      if (sessionIdRef.current !== sid) return
      applyTranscriptPage(sid, d.messages || [])
    }).catch(() => {})
  }, [applyTranscriptPage])

  // Incremental transcript polling while the transcript view is open: fetch
  // new lines and append. Fast while the session is working, slow once it is
  // idle — idle ticks skip entirely while the jsonl mtime has not moved.
  const messagesLoaded = messages !== null
  useEffect(() => {
    if (effectiveView !== 'transcript') return
    if (!messagesLoaded) return  // wait for initial load
    if (!pageVisible) return
    const activeStatus = detail?.status || session.status
    const isActive = activeStatus === 'thinking' || activeStatus === 'running' || activeStatus === 'awaiting-approval'
    // Poll while idle too, just slowly. The last line of a turn is often
    // flushed to the JSONL *after* the status has flipped to idle; with polling
    // stopped at that instant nothing ever fetched it, and the message only
    // appeared when the panel was reopened and did a full load.
    const sid = session.id

    const interval = setInterval(() => {
      const mtime = sessionRef.current?.jsonl_mtime || 0
      if (!isActive && mtime && mtime === lastSyncedMtimeRef.current) return
      const after = Math.max(transcriptMaxSeq.current - 1, -1)
      api.getMessages(sid, after, 200).then(d => {
        if (sessionIdRef.current !== sid) return
        lastSyncedMtimeRef.current = mtime
        const newMsgs = d.messages || []
        if (!newMsgs.length) return
        const maxSeen = transcriptMaxSeq.current
        // ACP accumulates streamingText from chunks, so a committed assistant
        // message makes it stale — clear it and let the real message show.
        // V1 (managed) drives streamingText from the live pane poll, which is
        // self-correcting and must NOT be cleared here: a mid-turn tool step
        // commits an AssistantMessage while the turn continues, and clearing
        // would blank the live bubble every time a tool ran. The "turn ended"
        // effect clears V1 when the session actually goes idle.
        const ctrl = detail?.control || session.control
        if (ctrl === 'acp' && newMsgs.some(m => m.role === 'assistant' && m.seq > maxSeen)) {
          setStreamingText('')
          streamingCursorRef.current = -1
          if (streamingEsRef.current) { streamingEsRef.current.close(); streamingEsRef.current = null }
        }
        applyTranscriptPage(sid, newMsgs)
      }).catch(() => {})
    }, isActive ? 500 : 3000)

    return () => clearInterval(interval)
  }, [effectiveView, messagesLoaded, session.id, session.status, detail?.status, applyTranscriptPage, pageVisible])

  // Shown again: catch the transcript up now rather than at the next tick.
  useEffect(() => {
    if (pageVisible && messagesLoaded && effectiveView === 'transcript') syncTranscript(session.id)
  }, [pageVisible]) // eslint-disable-line react-hooks/exhaustive-deps

  // ACP word-by-word streaming: open an EventSource to /stream when the
  // session is active and the ACP observer is attached. Accumulate text
  // chunks into streamingText. Close when done or session goes idle.
  useEffect(() => {
    const isAcp = (detail?.control || session.control) === 'acp'
    if (!isAcp || !isWorking || effectiveView !== 'transcript') {
      // Not ACP or not active — close any open stream and clear
      if (streamingEsRef.current) {
        streamingEsRef.current.close()
        streamingEsRef.current = null
      }
      if (!isWorking) {
        setStreamingText('')
        streamingCursorRef.current = -1
      }
      return
    }
    // Already streaming for this session
    if (streamingEsRef.current) return

    const cursor = streamingCursorRef.current
    const localToken = window._qdLocalToken || ''
    const url = `/api/sessions/${session.id}/stream?after=${cursor}&t=${encodeURIComponent(localToken)}`
    const es = new EventSource(url)
    streamingEsRef.current = es

    es.onmessage = (e) => {
      try {
        const chunk = JSON.parse(e.data)
        if (chunk.done) {
          es.close()
          streamingEsRef.current = null
          // Don't clear streamingText here — wait for the JSONL poll to
          // deliver the real message, then clear it in the messages effect.
          return
        }
        streamingCursorRef.current = chunk.index
        setStreamingText(prev => prev + chunk.text)
      } catch (_) {}
    }
    es.onerror = () => {
      es.close()
      streamingEsRef.current = null
    }

    return () => {
      es.close()
      streamingEsRef.current = null
    }
  }, [isWorking, effectiveView, session.id, session.control, detail?.control])

  // V1 (tmux) live narration: managed sessions have no incremental JSONL to
  // read mid-turn, so the pane is the only source of what the agent is saying
  // as it says it. Poll the cleaned pane tail into the same streamingText the
  // ACP path uses, so the transcript shows generation-time text rather than a
  // bare spinner until the finished message lands. The messages poll clears
  // streamingText when the real AssistantMessage arrives.
  useEffect(() => {
    const ctrl = detail?.control || session.control
    const isAcp = ctrl === 'acp'
    const isManaged = ctrl === 'managed'
    if (isAcp || !isManaged || !isWorking || effectiveView !== 'transcript' || !pageVisible) return

    let active = true
    const poll = () => api.getLive(session.id).then(d => {
      if (!active) return
      const text = (d && d.text) || ''
      if (text) setStreamingText(text)
    }).catch(() => {})
    poll()
    const iv = setInterval(poll, 700)
    return () => { active = false; clearInterval(iv) }
  }, [isWorking, effectiveView, session.id, session.control, detail?.control, pageVisible])

  // When a session finishes a turn (goes idle/done), do one final fetch to
  // catch anything the 2s polling interval might have missed.
  const prevActiveRef = useRef(false)
  const finalFetchTimersRef = useRef([])
  useEffect(() => {
    const activeNow = isWorking
    const wasActive = prevActiveRef.current
    prevActiveRef.current = activeNow
    if (wasActive && !activeNow) {
      // Turn ended: the finished AssistantMessage is now (or about to be) in
      // the transcript, so drop the live pane bubble. Safe for ACP too — its
      // stream already closed. Without this the last narration would flash on
      // the next turn's first frame before the pane poll overwrites it.
      setStreamingText('')
      streamingCursorRef.current = -1
      // Final fetches: always run when the session goes idle, regardless of
      // whether the transcript view is active or messages were pre-loaded.
      // One fetch here is a coin toss — the answer's last line can be flushed
      // to the JSONL a second or more after the status flips — so retry with
      // backoff. Each retry is a no-op once the text has arrived.
      const sid = session.id
      const timers = [0, 600, 1500, 3000, 6000].map(ms =>
        setTimeout(() => syncTranscript(sid, 2000), ms))
      finalFetchTimersRef.current.forEach(clearTimeout)
      finalFetchTimersRef.current = timers
    }
    // When session goes idle, refresh the slash queue — the backend may have
    // just drained an item and the local state is stale.
    if (wasActive && !activeNow) {
      api.getSlashQueue(session.id).then(d => setSlashQueue(d.items || [])).catch(() => {})
    }
  }, [isWorking, syncTranscript])

  // The session list poll (every 2s) carries the transcript file's mtime. When
  // it moves, the conversation gained or completed a line — sync immediately
  // rather than waiting out the idle tick. Costs nothing when nothing changed.
  const prevJsonlMtimeRef = useRef(null)
  useEffect(() => {
    const mtime = session.jsonl_mtime ?? null
    const prev = prevJsonlMtimeRef.current
    prevJsonlMtimeRef.current = mtime
    if (mtime === null || prev === null || mtime === prev) return
    if (effectiveView !== 'transcript') return
    if (messagesRef.current === null) return   // initial load will cover it
    syncTranscript(session.id, 200)
  }, [session.jsonl_mtime, effectiveView, session.id, syncTranscript])

  // Keep slash queue display in sync with the session-list poll.
  // session.sq_depth is updated every 2s by App; when it diverges from what
  // we have locally, re-fetch the full list so the UI stays accurate.
  const prevSqDepthRef = useRef(null)
  useEffect(() => {
    const depth = session.sq_depth ?? null
    if (depth === null) return
    if (prevSqDepthRef.current !== null && prevSqDepthRef.current !== depth) {
      api.getSlashQueue(session.id).then(d => setSlashQueue(d.items || [])).catch(() => {})
    }
    prevSqDepthRef.current = depth
  }, [session.sq_depth])

  // Keep transcript scrolled to bottom when new messages arrive while active,
  // but only if the user hasn't scrolled up to read something.
  useLayoutEffect(() => {
    if (effectiveView !== 'transcript' || !termRef.current) return
    if (!messages) return  // null during load or session switch
    const isActive = session.status === 'thinking' || session.status === 'running'
    if (!isActive) return
    const count = messages.length
    if (count <= prevMsgCountRef.current) return   // no new messages, don't scroll
    prevMsgCountRef.current = count
    if (followTranscriptRef.current) termRef.current.scrollTop = termRef.current.scrollHeight
  }, [messages, effectiveView, session.status])

  // When switching to transcript view and messages are already loaded (e.g. toggling
  // live → transcript or auto switching), jump to the end immediately.
  const prevEffectiveViewRef = useRef(null)
  useLayoutEffect(() => {
    if (effectiveView !== 'transcript') { prevEffectiveViewRef.current = effectiveView; return }
    if (prevEffectiveViewRef.current === 'transcript') return  // already on transcript, no jump needed
    prevEffectiveViewRef.current = 'transcript'
    if (!messages?.length || !termRef.current) return
    termRef.current.scrollTop = termRef.current.scrollHeight
  }, [effectiveView, messages])
  // Configurable poll intervals (ms). Loaded from settings once.
  const pollBusyMs = useRef(400)
  const pollIdleMs = useRef(1200)
  useEffect(() => {
    settingsApi.getSettings().then(s => {
      if (s['poll-busy-ms'] > 0) pollBusyMs.current = s['poll-busy-ms']
      if (s['poll-idle-ms'] > 0) pollIdleMs.current = s['poll-idle-ms']
    }).catch(() => {})
  }, [])

  // Drag the left edge. Pointer events rather than mouse events so a trackpad
  // or touch drag behaves the same, and the listeners live on the window so the
  // drag survives the pointer leaving the 8px handle.
  const startResize = (e) => {
    e.preventDefault()
    const startX = e.clientX
    const startWidth = widthRef.current
    const onMove = (ev) => {
      const next = clampPanelWidth(startWidth + (startX - ev.clientX))
      widthRef.current = next
      setWidth(next)
    }
    const onUp = () => {
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', onUp)
      window.removeEventListener('pointercancel', onUp)
      window.removeEventListener('blur', onUp)
      document.body.classList.remove('resizing')
      // Written once, on release — a write per pointermove would be hundreds.
      localStorage.setItem('detail-width', String(widthRef.current))
    }
    // Capture the pointer so the release is delivered even if it happens
    // outside the window. Without it a drag that ended off-window left
    // `body.resizing` — and its `user-select: none` — stuck on, which killed
    // text selection everywhere until a reload. pointercancel and blur are
    // belt-and-braces for the cases capture cannot cover.
    try { e.currentTarget.setPointerCapture(e.pointerId) } catch { /* not fatal */ }
    document.body.classList.add('resizing')
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', onUp)
    window.addEventListener('pointercancel', onUp)
    window.addEventListener('blur', onUp)
  }

  const resetWidth = () => {
    widthRef.current = PANEL_DEFAULT
    setWidth(PANEL_DEFAULT)
    localStorage.setItem('detail-width', String(PANEL_DEFAULT))
  }

  // A window that shrank below the stored width would push the card list off
  // screen, so re-clamp rather than keeping a width that no longer fits.
  useEffect(() => {
    // Insurance: if a previous drag ever left this on, selection stays broken
    // for the whole app, and a reload is not an obvious remedy to reach for.
    document.body.classList.remove('resizing')
    const onResize = () => {
      const next = clampPanelWidth(widthRef.current)
      if (next !== widthRef.current) { widthRef.current = next; setWidth(next) }
    }
    window.addEventListener('resize', onResize)
    return () => {
      window.removeEventListener('resize', onResize)
      document.body.classList.remove('resizing')
    }
  }, [])

  // Keep a ref to the latest session prop so the seed reads current fields
  // without making the effect depend on the full object (which changes identity
  // every poll tick via SessionsContext).
  const sessionRef = useRef(session)
  sessionRef.current = session

  useEffect(() => {
    if (!session) return
    const s = sessionRef.current
    // Seed detail immediately from the card-level data we already have.
    // This gives the panel something to render (title, status, path, summary)
    // while the real fetch — which includes the full transcript — completes.
    // The real fetch overwrites this within ~200ms on a local connection.
    setDetail(prev => {
      if (prev?.id === s.id) return prev   // already have real data, keep it
      return {
        id: s.id,
        title: s.title,
        cwd: s.cwd,
        status: s.status,
        control: s.control,
        summary: s.summary,
        last_message: s.last_message,
        last_output: s.last_output,
        model: s.model,
        effort: s.effort,
        kiro_profile: s.kiro_profile,
        agent: s.agent,
        output: null,   // not yet loaded — transcript shows loading state
        _seeded: true,
      }
    })
    const prevOutputLen = { current: 0 }
    const lastDetailJson = { current: '' }
    const fetchDetail = () => {
      // Ghost and pending placeholders have no session on disk to fetch.
      if (/^(opt-|pending:)/.test(session.id)) return
      api.getSession(session.id)
        .then(d => {
          // Skip setState when payload hasn't actually changed — avoids a
          // full DetailPanel re-render (2600 lines) on every poll tick.
          const sig = `${d.status}|${d.control}|${(d.output||[]).length}|${d.last_output||''}`
          if (sig === lastDetailJson.current) return
          lastDetailJson.current = sig
          const newLen = (d.output || []).length
          setDetail(d)
          if (newLen > prevOutputLen.current) {
            prevOutputLen.current = newLen
            setTimeout(() => {
              if (termRef.current && followTranscriptRef.current) termRef.current.scrollTop = termRef.current.scrollHeight
            }, 50)
          }
        })
    }
    fetchDetail()
    // Back off for idle/done sessions — the initial load has the data, and
    // no new output will arrive. Active sessions keep the 2s cadence so status
    // transitions and last_output update promptly. Idle sessions poll every
    // 10s (5 ticks × 2s) to catch late status corrections or resumes.
    let idleTick = 0
    const interval = setInterval(() => {
      if (pageHidden()) return  // nothing on screen to update
      const st = lastDetailJson.current.split('|')[0]
      const idle = st === 'idle' || st === 'done' || st === 'error'
      if (!idle) { idleTick = 0; fetchDetail() }
      else if (++idleTick >= 5) { idleTick = 0; fetchDetail() }
    }, 2000)
    const onVisibility = () => { if (!pageHidden()) fetchDetail() }
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      clearInterval(interval)
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [session?.id])

  // Reset per-session UI state when switching sessions.
  useEffect(() => {
    const owner = chatKey || session?.id
    keepDraftRef.current = owner === draftOwnerRef.current
    draftOwnerRef.current = owner
    if (!keepDraftRef.current) {
      const restored = localStorage.getItem(`draft:${session?.id}`) || ''
      setDraft(restored); if (draftRef.current) draftRef.current.value = restored
    }
    setRenaming(false); setPane(''); setEcho(''); setPrompting(false)
    // Or the next session's first prompt would be suppressed by this one's answer.
    answeredPromptRef.current = 0
    followPaneRef.current = true; setAtBottom(true)
    followTranscriptRef.current = true
    setAtTranscriptBottom(true)
    prevMsgCountRef.current = 0
    setStack([])
    setAutoAdvance(false)
    setAutoApprove(!!localStorage.getItem(`auto-approve:${session?.id}`))
    if (!session?.id) return
    api.getStack(session.id).then(d => setStack(d.items || [])).catch(() => {})
    api.getSlashQueue(session.id).then(d => setSlashQueue(d.items || [])).catch(() => {})
    api.getCheckpoints(session.id).then(d => setCheckpoints(d.checkpoints || [])).catch(() => {})
    api.getAutoAdvance(session.id).then(d => setAutoAdvance(!!d.enabled)).catch(() => {})
    api.getSessionDuration(session.id).then(d => setDurationRecord(d?.record || null)).catch(() => {})
  }, [session?.id])

  // One screenshot request at a time. An unbounded fetch every five seconds
  // used to occupy every browser connection when folder scans slowed down.
  useEffect(() => {
    if (!canSend || !pageVisible) return
    let stopped = false
    let timer
    let controller
    const poll = async () => {
      controller = new AbortController()
      const deadline = setTimeout(() => controller.abort(), 10000)
      try {
        const response = await fetch('/api/screenshots/recent-files?minutes=5', { signal: controller.signal })
        if (!response.ok) return
        const d = await response.json()
        if (!stopped && d.items?.length) setPendingScreenshots(prev => {
          const existing = new Set(prev.map(s => s.name))
          const fresh = d.items.filter(s => !existing.has(s.name) && !dismissedScreenshots.current.has(s.name))
          return fresh.length ? [...prev, ...fresh] : prev
        })
      } catch { /* Retry after temporary folder/backend failures. */ }
      finally {
        clearTimeout(deadline)
        if (!stopped) timer = setTimeout(poll, 5000)
      }
    }
    poll()
    return () => {
      stopped = true
      clearTimeout(timer)
      controller?.abort()
    }
  }, [canSend, session?.id, pageVisible])

  // The transcript is the resting view now, so it loads whenever we land on it
  // rather than only on an explicit tab click.
  // Guard: only fire once per session id to avoid a retry storm when a fetch
  // fails (messages===null + loadingMessages===false re-triggers indefinitely).
  useEffect(() => {
    if (effectiveView !== 'transcript') return
    if (transcriptLoadedFor.current === session.id) return
    transcriptLoadedFor.current = session.id
    setLoadingMessages(true)
    setMessagesError(null)
    const sid = session.id
    api.getMessages(sid, -1, 2000)
      .then(d => {
        const msgs = d.messages || []
        setMessages(msgs)
        if (msgs.length) transcriptMaxSeq.current = msgs[msgs.length - 1].seq
        // Update cache — evict oldest entry if over 20 sessions
        transcriptCache.current[sid] = msgs
        const keys = Object.keys(transcriptCache.current)
        if (keys.length > 20) delete transcriptCache.current[keys[0]]
        // Scroll to end after load — regardless of whether the session is active.
        setTimeout(() => {
          if (termRef.current) termRef.current.scrollTop = termRef.current.scrollHeight
        }, 50)

        // For sessions that are already idle/done when the panel opens, the
        // turn-ended effect never fires (no active→idle transition observed).
        // The initial load can also race the final JSONL write by a few hundred
        // milliseconds.  Schedule one delayed re-fetch so a late-arriving last
        // assistant message is always picked up.  The retry is unconditional —
        // the guard and empty-result early-return make it cheap when there is
        // nothing new.
        setTimeout(() => {
          if (transcriptLoadedFor.current !== sid) return  // session switched
          syncTranscript(sid, 200)
        }, 1500)
      })
      .catch(err => {
        setMessagesError(err?.message || 'Failed to load transcript')
        // Reset the guard so an explicit Retry can re-trigger the load.
        transcriptLoadedFor.current = null
      })
      .finally(() => setLoadingMessages(false))
  }, [effectiveView, session.id, syncTranscript])


  // The jsonl only gains entries once a turn completes, so it lags badly while
  // the agent is mid-answer. The tmux pane shows output as it is produced, so
  // poll it continuously for managed sessions — fast while something is
  // happening, slower when idle.
  useEffect(() => {
    if (control !== 'managed') { setPane(''); return }
    // Hidden: stop, unless auto-approve is on. It answers prompts from this
    // poll and nowhere else, and a covered window is the usual state while an
    // agent works through its tools.
    if (!pageVisible && !autoApprove) return
    let alive = true
    let loadingPane = false
    // Ask for a good deal more than fits. How tall the tmux window is and how
    // much of it is worth reading are different questions: the window has to
    // match the box so the TUI reflows correctly, but capturing only that many
    // lines throws away all the scrollback. A 480px panel is about 14 rows, so
    // asking for exactly the visible rows showed roughly two percent of a
    // session that had 771 lines of history behind it.
    const wanted = Math.max((paneRows || 0) * 6, PANE_SCROLLBACK)
    let lastPaneText = ''
    const load = () => {
      if (!alive || loadingPane) return
      loadingPane = true
      return api.getPane(session.id, wanted)
      .then(d => {
        if (!alive) return
        const newPane = d.pane || ''
        if (newPane !== lastPaneText) { lastPaneText = newPane; setPane(newPane) }
        // A capture taken before kiro-cli had finished redrawing still shows the
        // menu, so an answered prompt would flash back for one poll. Ignore
        // `awaiting_prompt` briefly after answering — but only briefly: a prompt
        // that is still there after that is a new one, and must be shown.
        if (d.awaiting_prompt && Date.now() - answeredPromptRef.current < 1500) return
        setPrompting(!!d.awaiting_prompt)
        // Auto-approve: if enabled for this session, trust the tool call immediately.
        if (d.awaiting_prompt && localStorage.getItem(`auto-approve:${session.id}`)) {
          answeredPromptRef.current = Date.now()
          setPrompting(false)
          autoApprovePrompt(session.id, () => api.respond(session.id, 'trust'))
            .then(sent => {
              if (sent && alive) answeredPromptRef.current = Date.now()
            })
            .catch(error => {
              localStorage.removeItem(`auto-approve:${session.id}`)
              if (!alive) return
              setAutoApprove(false)
              answeredPromptRef.current = 0
              setPrompting(true)
              notify(`Auto-approve stopped: ${error.message || 'Approval failed'}`, 'error')
            })
        }
      })
      .catch(() => {})
      .finally(() => { loadingPane = false })
    }
    load()
    // Held so `respond` can capture the pane the moment it has acted, instead of
    // waiting out the interval. A ref rather than an effect dependency: nudging
    // through the deps would tear down and rebuild the interval on every
    // keystroke sent to the menu.
    loadPaneRef.current = load
    const busy = sending || status === 'thinking' || status === 'running'
    const every = !pageVisible ? Math.max(pollIdleMs.current, HIDDEN_AUTO_APPROVE_MS)
      : busy ? pollBusyMs.current : pollIdleMs.current
    const interval = setInterval(load, every)
    return () => { alive = false; clearInterval(interval); loadPaneRef.current = null }
  }, [session.id, control, status, sending, paneRows, pageVisible, autoApprove]) // eslint-disable-line react-hooks/exhaustive-deps

  // Follow the newest output, the way a terminal does — but only until the user
  // scrolls up to read something, or every poll would yank them back down.
  // This has to run after the new text is in the DOM: scrolling from inside the
  // fetch callback measures the previous content's height and lands nowhere.
  useLayoutEffect(() => {
    const box = paneBoxRef.current
    if (box && followPaneRef.current) box.scrollTop = box.scrollHeight
  }, [pane])

  const onPaneScroll = () => {
    const box = paneBoxRef.current
    if (!box) return
    const isAtBottom = box.scrollHeight - box.scrollTop - box.clientHeight < PANE_FOLLOW_SLACK
    followPaneRef.current = isAtBottom
    setAtBottom(isAtBottom)
  }

  const scrollToBottom = () => {
    const box = paneBoxRef.current
    if (!box) return
    box.scrollTop = box.scrollHeight
    followPaneRef.current = true
    setAtBottom(true)
  }

  const TRANSCRIPT_FOLLOW_SLACK = 40
  const onTranscriptScroll = () => {
    const box = termRef.current
    if (!box) return
    const isAtBottom = box.scrollHeight - box.scrollTop - box.clientHeight < TRANSCRIPT_FOLLOW_SLACK
    followTranscriptRef.current = isAtBottom
    setAtTranscriptBottom(isAtBottom)
  }

  const scrollTranscriptToBottom = () => {
    const box = termRef.current
    if (!box) return
    box.scrollTop = box.scrollHeight
    followTranscriptRef.current = true
    setAtTranscriptBottom(true)
  }

  // Keep the tmux window the size of the box it is being displayed in, so the
  // TUI reflows with the window instead of rendering a fixed frame surrounded
  // by dead space. Driven by ResizeObserver, so maximising, dragging the panel
  // edge and resizing the OS window all go through the same path.
  useEffect(() => {
    if (control !== 'managed' || effectiveView !== 'raw') return
    const box = paneBoxRef.current
    if (!box || typeof ResizeObserver === 'undefined') return

    let timer = null
    const measure = () => {
      const probe = metricRef.current
      if (!probe) return
      const cell = probe.getBoundingClientRect()
      const cellWidth = cell.width / CELL_SAMPLE
      const cellHeight = cell.height
      if (!(cellWidth > 0) || !(cellHeight > 0)) return
      // clientWidth already excludes the scrollbar; the padding does not come
      // out of it, so subtract that too.
      const style = getComputedStyle(box)
      const usableWidth = box.clientWidth
        - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight)
      const usableHeight = box.clientHeight
        - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom)
      const cols = Math.floor(usableWidth / cellWidth)
      const rows = Math.floor(usableHeight / cellHeight)
      // A box measured mid-layout reports next to nothing. Clamping that to the
      // floor and sending it would shrink a real session to 6 rows, so skip the
      // measurement instead and wait for the observer to fire again.
      if (cols < PANE_MIN_COLS || rows < PANE_MIN_ROWS) return
      setPaneRows(rows)
      const sent = sentSizeRef.current
      if (sent.cols === cols && sent.rows === rows) return
      sentSizeRef.current = { cols, rows }
      api.resizeSession(session.id, cols, rows)
        .catch(() => { sentSizeRef.current = { cols: 0, rows: 0 } })
    }

    // Debounced: a drag emits a resize per frame, and each one would be a tmux
    // call plus a full TUI redraw.
    const observer = new ResizeObserver(() => {
      clearTimeout(timer)
      timer = setTimeout(measure, 120)
    })
    observer.observe(box)
    measure()
    return () => { clearTimeout(timer); observer.disconnect() }
  }, [session.id, control, effectiveView, expanded])

  // allow / trust / deny / dismiss end the menu. Up, Down and Enter move around
  // inside it, so they must not hide it — Enter's effect depends on what is
  // highlighted, and guessing wrong would hide a prompt that is still waiting.
  const ENDS_PROMPT = new Set(['allow', 'trust', 'deny', 'dismiss'])

  const respond = (choice) => {
    // The prompt block is driven by the pane poll, and while a prompt is up
    // nothing is thinking — so the interval is the slow 1200ms one. Waiting for
    // it means the button sits there looking unclicked for over a second after
    // the keys have already gone to tmux. So: hide it now, and capture the pane
    // as soon as kiro-cli has had time to redraw rather than on the next tick.
    if (ENDS_PROMPT.has(choice)) {
      answeredPromptRef.current = Date.now()
      setPrompting(false)
    }
    api.respond(session.id, choice)
      .then(d => {
        if (!d.error) return
        // It did not go through, so stop hiding the prompt: a menu that is still
        // waiting while the UI pretends it was answered is the worse failure.
        answeredPromptRef.current = 0
        setPrompting(true)
        notify(`Could not answer the prompt: ${d.error}`, 'error')
      })
      .catch(err => {
        answeredPromptRef.current = 0
        setPrompting(true)
        notify(failText('Answering the prompt', err), 'error')
      })
      .then(() => onRefresh && setTimeout(onRefresh, 800))
    // Two nudges: the first catches the common case, the second covers a slower
    // redraw. Cheap — one capture-pane each.
    setTimeout(() => loadPaneRef.current && loadPaneRef.current(), 200)
    setTimeout(() => loadPaneRef.current && loadPaneRef.current(), 700)
  }

  const handoff = async (terminal) => {
    if (!terminal) return
    const label = (options.terminals || []).find(x => x.id === terminal)?.label || terminal
    const ok = await askConfirm(
      `Hand this session over to ${label}?`,
      'It will be asked to quit here, then reopened there with ' +
      '`cd <dir> && kiro-cli chat --resume-id <id>`. After that it runs outside ' +
      'the app and shows as Started elsewhere.',
      'Hand off',
    )
    if (!ok) return
    notify(`Handing off to ${label}…`)
    api.handoffSession(session.id, terminal)
      .then(d => {
        if (d.error) { notify(`Handoff failed: ${d.error}`, 'error'); return }
        if (!d.ran_command) {
          notify(
            'Warp cannot be told to run a command, so a tab opened in the directory' +
            (d.clipboard ? ' and the resume command is on your clipboard — paste it.' : '.'),
            'error',
          )
        } else {
          notify(`Reopened in ${label}` + (d.quit_mode === 'kill' ? ' (it did not quit cleanly)' : ''))
        }
        onClose()
      })
      .catch(err => notify(failText('Handoff', err), 'error'))
      .then(() => { if (onRefresh) setTimeout(onRefresh, 2000) })
  }

  const sendEarly = (text, ready) => {
    if (!text.trim() && ready.length === 0) return
    onEarlySend(text, ready)
    clearAttachments()
    setDraft(''); if (draftRef.current) draftRef.current.value = ''
  }

  const sendText = (text) => {
    if (!text.trim() && attachments.length === 0) return
    // A chat opened from the "+" tab: until it is up and everything typed
    // early has been delivered, App owns the queue so the order holds.
    // Pastes go along: a large paste is an attachment, not text, and leaving
    // it out made the send do nothing.
    if (onEarlySend) { sendEarly(text, attachments.filter(a => !a.uploading)); return }
    if (!canSend) return
    setSending(true)
    // Echo immediately: the pane needs a moment to redraw, and silence right
    // after pressing send reads as a dropped message.
    setEcho(text)
    const readyAttachments = attachments.filter(a => !a.uploading)
    // The composer was cleared on submit; a send that did not go through gives
    // the text back, unless something new was typed meanwhile.
    const giveBack = () => {
      if (draftRef.current && !draftRef.current.value) {
        draftRef.current.value = text
        setDraft(text)
      }
    }
    api.sendInput(session.id, text, readyAttachments)
      .then(d => {
        if (d.error) { notify(failText('Send', d.error), 'error'); setEcho(''); giveBack() }
        else clearAttachments()
      })
      .catch(err => { notify(failText('Send', err), 'error'); setEcho(''); giveBack() })
      .finally(() => {
        setSending(false)
        if (onRefresh) setTimeout(onRefresh, 1000)
      })
  }

  // Toolbar / chip commands: queue when the session is working so they don't
  // interrupt the current turn. Send directly only when the session is idle.
  const queueOrSend = (text) => {
    if (!text.trim()) return
    if (isWorking) {
      api.pushSlashQueue(session.id, text)
        .then(d => {
          if (d.ok) {
            setSlashQueue(d.queue)
            notify(`Queued: ${text}`, 'info')
          } else {
            notify(failText('Queue', d.error || 'not accepted'), 'error')
          }
        })
        .catch(err => notify(failText('Queue', err), 'error'))
    } else {
      sendText(text)
    }
  }

  // Drop the echo once the pane actually shows it, so it is not duplicated.
  useEffect(() => {
    if (!echo || effectiveView !== 'pane') return
    const head = echo.trim().slice(0, 40)
    if (head && pane.includes(head)) setEcho('')
  }, [pane, echo, effectiveView])

  // Scroll transcript to bottom when a pending bubble appears
  useEffect(() => {
    if (!echo || !termRef.current) return
    termRef.current.scrollTop = termRef.current.scrollHeight
  }, [echo])
  // Clear the echo indicator when session status changes (agent picked it up)
  // or after a 8s fallback timeout.
  const echoTimerRef = useRef(null)
  useEffect(() => {
    if (!echo) { clearTimeout(echoTimerRef.current); return }
    if (echo.startsWith('/')) {
      clearTimeout(echoTimerRef.current)
      echoTimerRef.current = setTimeout(() => setEcho(''), 12000)
    }
    return () => clearTimeout(echoTimerRef.current)
  }, [echo])

  // Clear echo when transcript messages update with the new entry (bubble is now real)
  useEffect(() => {
    if (!echo || !messages?.length) return
    const head = echo.trim().slice(0, 40)
    const found = messages.some(m =>
      (m.role === 'user' || m.type === 'user') &&
      (m.text || m.content?.[0]?.text || '').startsWith(head)
    )
    if (found) setEcho('')
  }, [messages])

  // Load merged starter chips (project chips + optionally global) for this session's cwd
  useEffect(() => {
    if (!session?.cwd) return
    let cancelled = false

    const loadChips = () => {
      if (cancelled) return
      Promise.all([
        settingsApi.getSettings(),
        getProjectSettings(session.cwd),
      ]).then(([globalSettings, projectSettings]) => {
        if (cancelled) return
        const globalChips = Array.isArray(globalSettings['composer-chips']) && globalSettings['composer-chips'].length
          ? globalSettings['composer-chips'].filter(validChip)
          : DEFAULT_COMPOSER_CHIPS.filter(validChip)
        const projectChips = Array.isArray(projectSettings['composer-chips'])
          ? projectSettings['composer-chips'].filter(validChip)
          : []
        const includeGlobal = projectSettings['chips-include-global'] !== false
        // If project has chips: show them + optionally global
        // If no project chips: only show global if includeGlobal is explicitly true
        //   (default true when never set, false when user turned it off)
        const hasProjectSetting = 'chips-include-global' in projectSettings
        if (projectChips.length) {
          setStarterChips(includeGlobal ? [...projectChips, ...globalChips] : projectChips)
        } else if (!hasProjectSetting || includeGlobal) {
          // No project chips and global not explicitly excluded — show global
          setStarterChips(globalChips)
        } else {
          // User explicitly turned off global chips and has no project chips
          setStarterChips([])
        }
      }).catch(() => {})
    }

    loadChips()
    // Reload whenever the window regains focus — catches edits made in Settings tab
    window.addEventListener('focus', loadChips)
    document.addEventListener('visibilitychange', loadChips)
    return () => {
      cancelled = true
      window.removeEventListener('focus', loadChips)
      document.removeEventListener('visibilitychange', loadChips)
    }
  }, [session?.cwd, chipsModalOpen])

  const submitDraft = (e) => {
    if (e) e.preventDefault()
    // Read from DOM ref — draft state is not updated on every keystroke
    const text = draftRef.current ? draftRef.current.value : draft
    if (!text.trim() && attachments.length === 0) return
    // Route to CLI when in CLI send mode and a CLI is bound and idle
    if (cliSendMode && cliStatus?.bound) {
      sendToCli(text)
      return
    }
    sendText(text)
    // Newest first, deduped against the immediately preceding entry
    if (text.trim()) {
      const next = (history[0] === text ? history : [text, ...history]).slice(0, HISTORY_LIMIT)
      setHistory(next)
      writeHistory(session.id, next)  // write immediately — don't rely on effect timing
    }
    setHistoryIndex(-1)
    setDraft('')
    if (draftRef.current) draftRef.current.value = ''
  }

  // Persist draft per session — write to both localStorage and backend prefs
  // so it survives WKWebView's non-synchronous localStorage flush on close.
  useEffect(() => {
    if (!session?.id) return
    const key = `draft:${session.id}`
    // Read from DOM ref — draft state is only updated on empty/non-empty flip
    const text = draftRef.current ? draftRef.current.value : draft
    if (text) {
      localStorage.setItem(key, text)
      fetch('/api/prefs', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ [key]: text }) }).catch(() => {})
    } else {
      localStorage.removeItem(key)
      // Only clear from backend after initialization — don't overwrite a saved
      // draft before loadHistoryFromPrefs has had a chance to restore it.
      if (draftInitializedRef.current) {
        fetch('/api/prefs', { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ [key]: null }) }).catch(() => {})
      }
    }
  }, [draft, session?.id])
  // to follow the session explicitly or it would leak between them.
  // Load history from backend on session switch (survives WKWebView restarts)
  useEffect(() => {
    draftInitializedRef.current = false
    let cancelled = false
    const typedNow = () => (draftRef.current ? draftRef.current.value : draftValueRef.current)
    const before = typedNow()
    const keep = keepDraftRef.current
    loadHistoryFromPrefs(session.id).then(fromBackend => {
      if (cancelled) return
      setHistory(fromBackend || readHistory(session.id))
      // After seeding localStorage from backend, reload draft too — unless
      // this is the same chat under a new id, or something was typed or
      // pasted while the prefs were loading: that text is newer.
      if (!keep && typedNow() === before) {
        const savedDraft = localStorage.getItem(`draft:${session.id}`) || ''
        setDraft(savedDraft); if (draftRef.current) draftRef.current.value = savedDraft
      }
      preDraftRef.current = ''
      draftInitializedRef.current = true
    })
    setHistoryIndex(-1)
    return () => { cancelled = true }
  }, [session.id])

  // Shell-style recall. Only when the caret is on the first line, so arrow-up
  // still moves within a multi-line draft instead of replacing it.
  const recallHistory = (e, direction) => {
    if (!history.length) return
    const box = e.target
    // ArrowDown: only recall if caret is at end
    if (direction < 0 && box.selectionStart !== box.value.length) return
    // ArrowUp: only block when draft has multiple lines AND caret isn't on first line
    if (direction > 0 && box.value.includes('\n')) {
      const caretOnFirstLine = box.value.slice(0, box.selectionStart).indexOf('\n') === -1
      if (!caretOnFirstLine) return
    }
    const next = historyIndex + direction
    if (next < -1 || next >= history.length) return
    e.preventDefault()
    // Save the current draft before the first recall so ↓ back to -1 restores it
    if (historyIndex === -1 && direction > 0) preDraftRef.current = draftRef.current ? draftRef.current.value : draft
    setHistoryIndex(next)
    const recalled = next === -1 ? preDraftRef.current : history[next]
    setDraft(recalled)
    if (draftRef.current) draftRef.current.value = recalled
  }

  // Button-triggered history recall (no keyboard event available)
  const recallByButton = (direction) => {
    if (!history.length) return
    const next = historyIndex + direction
    if (next < -1 || next >= history.length) return
    if (historyIndex === -1 && direction > 0) preDraftRef.current = draft
    setHistoryIndex(next)
    setDraft(next === -1 ? preDraftRef.current : history[next])
    draftRef.current?.focus()
  }

  // Commands needing an argument are staged in the composer so the user can
  // finish the sentence; the rest are sent straight through.
  const runCommand = (cmd) => {
    if (cmd.needs_arg) {
      // For /goal, prepend --max N from the per-device setting if set
      let prefix = cmd.cmd
      if (cmd.cmd.startsWith('/goal ')) {
        const maxIter = localStorage.getItem('goal-max-iterations')
        if (maxIter && parseInt(maxIter, 10) > 0) {
          prefix = `/goal --max ${maxIter} `
        }
      }
      setDraft(prefix)
      if (draftRef.current) { draftRef.current.value = prefix; draftRef.current.focus() }
      return
    }
    queueOrSend(cmd.cmd)
  }

  const changeModel = (model) => { if (model) queueOrSend(`/model ${model}`) }
  const changeEffort = (level) => { if (level) queueOrSend(`/effort ${level}`) }

  const startRename = () => {
    setTitleDraft(detail?.title || session.title || '')
    setRenaming(true)
  }

  const saveRename = () => {
    const title = titleDraft.trim()
    setRenaming(false)
    if (!title || title === (detail?.title || session.title)) return
    api.renameSession(session.id, title)
      .then(d => { if (d.error) notify(failText('Rename', d.error), 'error') })
      .catch(err => notify(failText('Rename', err), 'error'))
      .then(() => onRefresh && onRefresh())
  }

  // ── Right pane controls ──
  const openPaneTool = (tool, keepOpen = false) => {
    const closing = rpOpen && rpTool === tool && !keepOpen
    const nextOpen = !closing
    setRpOpen(nextOpen)
    setRpTool(tool)
    try { localStorage.setItem('rpane-tool', tool) } catch { /* private window */ }
    if (nextOpen && tool === 'shell' && !activeShellId && !shellBusy) openShellForCwd(session?.cwd)
  }
  const closePane = useCallback(() => setRpOpen(false), [])
  const clampPaneWidth = (w) => {
    const panelW = panelRef.current?.getBoundingClientRect().width || window.innerWidth
    const max = Math.max(RP_MIN_W, Math.min(RP_MAX_W, panelW - RP_MAIN_MIN))
    return Math.round(Math.min(max, Math.max(RP_MIN_W, w)))
  }
  const commitPaneWidth = (w) => {
    const c = clampPaneWidth(w)
    setRpWidth(c)
    try { localStorage.setItem('rpane-width', String(c)) } catch { /* private window */ }
  }
  const startPaneResize = (e) => {
    if (e.button !== 0) return
    e.preventDefault()
    const handle = e.currentTarget
    handle.setPointerCapture?.(e.pointerId)
    document.body.classList.add('rp-resizing')
    // The pane hangs off the panel's right edge, so its width is that edge
    // minus the pointer's x.
    const right = panelRef.current?.getBoundingClientRect().right ?? window.innerWidth
    const move = (ev) => setRpWidth(clampPaneWidth(right - ev.clientX))
    const up = (ev) => {
      handle.removeEventListener('pointermove', move)
      handle.removeEventListener('pointerup', up)
      handle.removeEventListener('pointercancel', up)
      document.body.classList.remove('rp-resizing')
      commitPaneWidth(right - ev.clientX)
    }
    handle.addEventListener('pointermove', move)
    handle.addEventListener('pointerup', up)
    handle.addEventListener('pointercancel', up)
  }
  const onPaneResizeKey = (e) => {
    const step = e.shiftKey ? 40 : 10
    // The handle is on the pane's left edge: left widens the pane.
    if (e.key === 'ArrowLeft') { e.preventDefault(); commitPaneWidth(rpShownW + step) }
    else if (e.key === 'ArrowRight') { e.preventDefault(); commitPaneWidth(rpShownW - step) }
    else if (e.key === 'Home') { e.preventDefault(); commitPaneWidth(RP_MIN_W) }
    else if (e.key === 'End') { e.preventDefault(); commitPaneWidth(RP_MAX_W) }
  }
  // Puts a path from the file list into the composer, after what is there.
  const mentionPath = (p) => {
    const cur = draftRef.current?.value ?? draft ?? ''
    const sep = cur && !/\s$/.test(cur) ? ' ' : ''
    const v = `${cur}${sep}${p} `
    setDraft(v)
    if (draftRef.current) {
      draftRef.current.value = v
      draftRef.current.focus()
      draftRef.current.setSelectionRange(v.length, v.length)
    }
  }

  if (!session) return null
  // The shell lives in the right pane, next to the transcript.
  const shellBlock = (
        <div className="detail-shell-full">
          {/* Shell tabs strip — only shells in the same folder */}
          {(() => {
            const sessionCwd = session?.cwd || ''
            const sameFolder = shells.filter(sh =>
              !sessionCwd || sh.cwd === sessionCwd ||
              sh.cwd.startsWith(sessionCwd + '/') ||
              sessionCwd.startsWith(sh.cwd + '/')
            )
            const folderName = sessionCwd.replace(/.*\//, '') || sessionCwd
            return (
              <div className="detail-shell-strip">
                {sameFolder.map(sh => {
                  const label = sh.cwd.replace(/.*\//, '') || sh.cwd
                  return (
                    <button
                      key={sh.shell_id}
                      className={`detail-shell-tab${activeShellId === sh.shell_id ? ' active' : ''}${!sh.alive ? ' dead' : ''}`}
                      onClick={() => setActiveShellId(activeShellId === sh.shell_id ? null : sh.shell_id)}
                      title={sh.cwd}>
                      <span className="detail-shell-tab-dot">{sh.alive ? '🟢' : '⚪'}</span>
                      <span className="detail-shell-tab-label">{label}</span>
                      <span className="detail-shell-tab-close"
                            onClick={e => { e.stopPropagation(); closeShellTab(sh.shell_id) }}
                            title="Close this shell">×</span>
                    </button>
                  )
                })}
                <button className="detail-shell-add-btn"
                        disabled={shellBusy}
                        onClick={() => openShellForCwd(sessionCwd)}
                        title={`New shell in ${folderName || '~'}`}>
                  + New
                </button>
              </div>
            )
          })()}
          {/* Shell pane content */}
          {!activeShellId ? (
            <div className="detail-shell-empty">
              <button className="detail-shell-open-btn"
                      disabled={shellBusy}
                      onClick={() => openShellForCwd(session?.cwd)}>
                Open shell{session?.cwd ? ` in ${session.cwd.replace(/.*\//, '')}` : ''}
              </button>
            </div>
          ) : (
            <div className={`detail-shell-view terminal terminal-live pane-${paneTheme}`} style={{ display: 'flex', flexDirection: 'column', flex: 1, minHeight: 0 }}>
              {!shellSt?.alive && !shellSt?.exists && (
                <div className="detail-shell-open-row">
                  <span className="detail-shell-hint">Shell not found.</span>
                  <button className="detail-shell-open-btn" disabled={shellBusy}
                          onClick={() => openShellForCwd(session?.cwd)}>Restart</button>
                </div>
              )}
              {!shellSt?.alive && shellSt?.exists && (
                <div className="detail-shell-open-row">
                  <span className="detail-shell-hint">⚠ Shell exited.</span>
                  <button className="detail-shell-open-btn" disabled={shellBusy}
                          onClick={() => openShellForCwd(session?.cwd)}>Restart</button>
                </div>
              )}
              {isMobileBrowser ? (
                <div className="shell-mobile-unavailable">
                  Terminal shell is not available in mobile browsers.
                </div>
              ) : (
                <Suspense fallback={null}>
                  <XtermPane
                    shellId={activeShellId}
                    cwd={session?.cwd || '~'}
                    active={shellShown}
                    localToken={window._qdLocalToken || ''}
                    onReady={() => { setShellSt(st => st ? { ...st, alive: true } : st) }}
                    onDead={() => { setShellSt(st => st ? { ...st, alive: false } : st) }}
                    cmdToSend={shellCmd || null}
                    onCmdSent={() => setShellCmd('')}
                  />
                </Suspense>
              )}
              <ShellInputBar
                disabled={!shellSt?.alive}
                onSend={(text) => setShellCmd(text)}
                onKey={(seq) => setShellCmd(seq)}
              />
            </div>
          )}
        </div>
  )

  const cfg = STATUS_CONFIG[status] || STATUS_CONFIG.done
  const title = detail?.title || session.title
  // The app sidebar lists every session, so the per-session tabs are hidden
  // (shell.css) and the top-right × is the one close control for all sessions.

  return (<>
    <div ref={panelRef}
         className={`detail-panel ${expanded ? 'detail-expanded' : ''} ${fromWall ? 'detail-from-wall' : ''}${rpOpen ? ' rp-open' : ''}`}
         style={{ ...(expanded ? {} : { width }), '--rp-w': `${rpShownW}px`, '--dh-h': `${headerH}px` }}>
      {!expanded && (
        <div className="detail-resize" onPointerDown={startResize} onDoubleClick={resetWidth}
             title="Drag to resize · double-click to reset" />
      )}
      <div className="detail-header" ref={headerRef}>
        <span className="detail-status" style={{ color: cfg.color }}>{cfg.label}</span>
        <div className="detail-header-title">
          {renaming ? (
            <input className="detail-rename-inline" value={titleDraft} autoFocus
                   onChange={(e) => setTitleDraft(e.target.value)}
                   onBlur={saveRename}
                   onKeyDown={(e) => { if (e.key === 'Enter') saveRename(); if (e.key === 'Escape') setRenaming(false) }} />
          ) : (
            <span className="detail-title-inline" title="Click to rename" onClick={startRename}>
              {title}
            </span>
          )}
          {session.parent_id && (
            <span className="detail-lineage" title={`Forked from session ${session.parent_id}`}>
              ⎇ {session.parent_id.slice(0, 8)}{session.branch_point != null ? ` @ turn ${session.branch_point}` : ''}
            </span>
          )}
          {detail?.attach && (
            <button className="detail-attach-copy"
                    title={detail.attach}
                    onClick={() => {
                      navigator.clipboard?.writeText(detail.attach).catch(() => {})
                      notify('Attach command copied', 'info')
                    }}>
              ⎘ attach
            </button>
          )}
        </div>
        <div className="detail-actions">
          {/* A chat still starting from "+" can read as foreign for a poll
              before correlation lands; taking it over would kill that spawn. */}
          {control === 'foreign' && !onEarlySend && (
            <button className="detail-switch" onClick={() => onTakeover(session)}>⇩ Take over</button>
          )}
          {control === 'archived' && (
            <button className="detail-switch" onClick={() => onResume(session)}>▶ Resume</button>
          )}
          {control === 'acp' && (
            <span className="detail-acp-badge" title="Input routed via ACP — no tmux pane needed">◉ ACP</span>
          )}
          {/* Favourite — always present */}
          {onToggleFavourite && (() => {
            const isFav = (favourites || []).some(f => f.id === session.id)
            return (
              <button className={`detail-icon detail-icon-fav${isFav ? ' active' : ''}`}
                      title={isFav ? 'Remove from favourites' : 'Add to favourites'}
                      aria-label={isFav ? 'Remove from favourites' : 'Add to favourites'} aria-pressed={isFav}
                      onClick={() => onToggleFavourite(session)}>
                {isFav ? <IconStarFilled /> : <IconStar />}
              </button>
            )
          })()}
          {/* Expand/fullscreen — always present */}
          <button className="detail-icon detail-icon-expand" onClick={onToggleExpand}
                  title={expanded ? 'Exit fullscreen (F)' : 'Fullscreen (F)'}
                  aria-label={expanded ? 'Exit fullscreen' : 'Fullscreen'}>
            {expanded ? <IconCollapse /> : <IconExpand />}
          </button>
          {/* Items below hidden for foreign/archived sessions — no input possible */}
          {control !== 'foreign' && control !== 'archived' && (<>
          {/* Side chat — keep label, it's a mode */}
          <SideChat
            ref={sideChatRef}
            sessionId={session.id}
            notify={notify}
            respond={respond}
            runCommand={runCommand}
            options={options}
          />
          {/* CLI binding chip — only for foreign sessions (manually started kiro-cli).
              Managed sessions already accept input directly via the composer. */}
          {control === 'foreign' && (() => {
            const st = cliStatus
            if (!st) return null
            const isBound = st.bound
            const chipStatus = st.status
            const isNatural = st.tmux_session === `kiro-${session.id}`
            const dot = chipStatus === 'idle' ? '🟢' : chipStatus === 'thinking' ? '🟡' : chipStatus === 'awaiting-approval' ? '🔴' : isBound ? '⚪' : null
            const label = chipStatus === 'idle' ? 'CLI idle' : chipStatus === 'thinking' ? 'CLI busy' : chipStatus === 'awaiting-approval' ? 'CLI waiting' : chipStatus === 'dead' ? 'CLI dead' : null
            if (!isBound) {
              return (
                <button className="detail-cli-chip detail-cli-unbound" onClick={openCliBinder}
                        title="Connect to this CLI's tmux pane — send commands and track idle/busy status">
                  + CLI
                </button>
              )
            }
            return (
              <button className={`detail-cli-chip detail-cli-${chipStatus}`}
                      onClick={openCliBinder}
                      title={isNatural
                        ? `CLI connected — click to switch to a different pane`
                        : `Bound to ${st.tmux_session} — click to change`}>
                {dot} {label || chipStatus}
              </button>
            )
          })()}
          {/* CLI bind picker */}
          {cliBindOpen && (
            <div className="detail-cli-picker" onClick={() => setCliBindOpen(false)}>
              <div className="detail-cli-picker-inner" onClick={e => e.stopPropagation()}>
                <div className="detail-cli-picker-title">Attach a CLI pane</div>
                {cliInstances.length === 0 && (
                  <div className="detail-cli-picker-empty">No kiro-cli panes found in tmux.</div>
                )}
                {cliInstances.map(inst => (
                  <div key={inst.tmux_session} className="detail-cli-picker-row"
                       onClick={() => bindCli(inst.tmux_session)}>
                    <span className={`detail-cli-status-dot detail-cli-dot-${inst.status}`}>
                      {inst.status === 'idle' ? '🟢' : inst.status === 'thinking' ? '🟡' : '⚪'}
                    </span>
                    <span className="detail-cli-picker-name">{inst.tmux_session}</span>
                    <span className="detail-cli-picker-cwd">{inst.cwd_short || inst.cwd}</span>
                    <span className={`detail-cli-picker-status detail-cli-picker-status-${inst.status}`}>{inst.status}</span>
                  </div>
                ))}
                {cliStatus?.bound && (
                  <button className="detail-cli-picker-unbind" onClick={() => { setCliBindOpen(false); unbindCli() }}>
                    Detach current
                  </button>
                )}
                <button className="detail-cli-picker-cancel" onClick={() => setCliBindOpen(false)}>Cancel</button>
              </div>
            </div>
          )}
          {/* Overflow: More actions — single-glyph toolbar items + hand-off + new session */}
          <div className="detail-overflow-wrap">
            <button className="detail-icon detail-overflow-btn"
                    aria-label="More actions"
                    title="More actions"
                    onClick={() => setOverflowOpen(v => !v)}><IconMore /></button>
            {overflowOpen && (
              <div className="detail-overflow-menu" role="menu" onClick={() => setOverflowOpen(false)}>
                {/* On the phone the star lives here, so the title keeps its room. */}
                {onToggleFavourite && (
                  <button className="detail-overflow-item detail-overflow-fav" role="menuitem"
                          onClick={() => onToggleFavourite(session)}>
                    {(favourites || []).some(f => f.id === session.id) ? '★ Remove from favourites' : '☆ Add to favourites'}
                  </button>
                )}
                {/* Single-glyph actions moved here from the toolbar */}
                <button className="detail-overflow-item" role="menuitem"
                        title="Log a correction — agent did something wrong"
                        onClick={(e) => { e.stopPropagation(); setOverflowOpen(false); logCorrection() }}>
                  ⚑ Log correction
                </button>
                {control === 'managed' && onRestartHere && (
                  <button className="detail-overflow-item" role="menuitem"
                          title="Restart here — archive this session and start a fresh one with the same name and queue"
                          onClick={(e) => { e.stopPropagation(); setOverflowOpen(false); onRestartHere(session.id) }}>
                    ↺ Restart here
                  </button>
                )}
                {canSend && (
                  <button className="detail-overflow-item" role="menuitem" onClick={() => handoff(handoffTerminal)}
                          title={`Reopen in ${(options.terminals || []).find(x => x.id === handoffTerminal)?.label || handoffTerminal}`}>
                    ⇱ Hand off
                  </button>
                )}
                {onNewSession && (
                  <button className="detail-overflow-item" role="menuitem" onClick={() => onNewSession(session.cwd)}>
                    ＋ New session
                  </button>
                )}
                {onToggleFocus && !expanded && (
                  <button className="detail-overflow-item" role="menuitem" onClick={onToggleFocus}>
                    {focusMode ? '◧ Exit focus' : '▣ Focus mode'}
                  </button>
                )}
                {session.cwd && (
                  <button className="detail-overflow-item" role="menuitem" onClick={() => setSecretsModalOpen(true)}>
                    🔑 Secrets
                  </button>
                )}
                {session.cwd && (
                  <button className="detail-overflow-item" role="menuitem" onClick={() => setChipsModalOpen(true)}>
                    🧩 Chips
                  </button>
                )}
              </div>
            )}
          </div>
          </>)}
          {/* Right pane tools: each icon opens the pane on its tool; the lit
              one closes it again. */}
          <span className="detail-rp-tools" role="group" aria-label="Side pane">
            {RP_TOOLS.map(t => {
              const on = rpOpen && rpTool === t.id
              return (
                <button key={t.id} className={`detail-icon detail-rp-btn${on ? ' active' : ''}`}
                        aria-pressed={on} aria-label={on ? `Hide ${t.title.toLowerCase()}` : t.title}
                        title={on ? `Hide ${t.title.toLowerCase()}` : t.title}
                        onClick={() => openPaneTool(t.id)}>
                  <t.Icon />
                </button>
              )
            })}
          </span>
          {(
            <button className="detail-close" onClick={onClose} aria-label="Close session" title="Close"><IconClose /></button>
          )}
        </div>
      </div>
      {showCorrections && (
        <div className="detail-corrections">
          <div className="corrections-header">
            <span>
              {(() => {
                const claims = corrections.filter(c => c.kind === 'unverified_claim')
                const corrs  = corrections.filter(c => c.kind !== 'unverified_claim')
                if (claims.length > 0 && corrs.length > 0)
                  return `${corrs.length} correction${corrs.length !== 1 ? 's' : ''} · ${claims.length} unverified claim${claims.length !== 1 ? 's' : ''}`
                if (claims.length > 0)
                  return `${claims.length} unverified claim${claims.length !== 1 ? 's' : ''}`
                return `Corrections (${corrs.length})`
              })()}
            </span>
            <button className="corrections-close" onClick={() => setShowCorrections(false)}>×</button>
          </div>
          {corrections.length === 0 && (
            <div className="corrections-empty">No corrections yet.</div>
          )}
          {corrections.map(c => {
            const isClaim = c.kind === 'unverified_claim'
            return (
              <div key={c.id} className={`correction-row correction-${c.status}${isClaim ? ' correction-claim' : ''}`}>
                <div className="correction-meta">
                  <span className="correction-time">{new Date(c.ts * 1000).toLocaleTimeString()}</span>
                  {isClaim
                    ? <span className="correction-kind-badge" title="Machine-detected: claim keyword found with no observation tool in the turn">⚠ auto-detected</span>
                    : <span className="correction-status">{c.status}</span>
                  }
                  {c.rules_in_context?.length > 0 && (
                    <span className="correction-rules" title={c.rules_in_context.join(', ')}>
                      {c.rules_in_context.length} rule{c.rules_in_context.length !== 1 ? 's' : ''} in context
                    </span>
                  )}
                  {c.last_message_seq != null && (
                    <span className="correction-seq">seq {c.last_message_seq}</span>
                  )}
                </div>
                {isClaim && c.claim_text && (
                  <div className="correction-message correction-claim-text" title="Sentence that triggered claim detection">
                    "{c.claim_text.slice(0, 300)}{c.claim_text.length > 300 ? '…' : ''}"
                  </div>
                )}
                {!isClaim && c.assistant_message && (
                  <div className="correction-message" title="What the agent said at correction time">
                    {c.assistant_message.slice(0, 300)}{c.assistant_message.length > 300 ? '…' : ''}
                  </div>
                )}
                {!isClaim && c.status === 'open' && (
                  <div className="correction-note-row">
                    <input
                      className="correction-note-input"
                      placeholder="What went wrong? (optional)"
                      defaultValue={c.note || ''}
                      id={`correction-note-${c.id}`}
                    />
                  </div>
                )}
                {c.note && c.status !== 'open' && (
                  <div className="correction-note-display">📝 {c.note}</div>
                )}
                <div className="correction-actions">
                  {!isClaim && c.status !== 'confirmed' && (
                    <button className="correction-btn correction-confirm"
                            onClick={() => {
                              const input = document.getElementById(`correction-note-${c.id}`)
                              setStatus(c.id, 'confirmed', input?.value || c.note || '')
                            }}>Confirm</button>
                  )}
                  {c.status !== 'withdrawn' && (
                    <button className="correction-btn correction-withdraw"
                            onClick={() => setStatus(c.id, 'withdrawn', c.note || '')}>
                      {isClaim ? 'False positive' : 'Withdraw'}
                    </button>
                  )}
                  {c.status === 'withdrawn' && isClaim && (
                    <span className="correction-dismissed">dismissed</span>
                  )}
                </div>
              </div>
            )
          })}
        </div>
      )}
      {detail?.dead_pane && (
        <div className="detail-warning">Process exited — the tmux pane is kept so its error stays readable.</div>
      )}
      {/* Only shown when the pane really is displaying the permission menu —
          an ordinary question from the agent is not an approval request. */}
      {prompting && (
        <div className="detail-prompt">
          <div className="detail-prompt-label">Permission required</div>
          <pre className="prompt-pane">{pane.trimEnd().split('\n').slice(-14).join('\n').replace(/^(\s*\n)+/, '')}</pre>
          <div className="detail-prompt-actions">
            <button className="prompt-allow" onClick={() => respond('allow')} aria-label="Allow once">Allow once</button>
            <button onClick={() => respond('trust')} aria-label="Trust for session">Trust for session</button>
            <button onClick={() => respond('deny')} aria-label="Deny">Deny</button>
            <button
              className={`prompt-auto-approve ${autoApprove ? 'active' : ''}`}
              onClick={toggleAutoApprove}
              title={autoApprove ? 'Auto-approve on — click to disable' : 'Enable auto-approve for this session'}
            >
              {autoApprove ? '⚡ Auto on' : '⚡ Auto'}
            </button>
            <span className="launcher-spacer" />
            <button onClick={() => respond('Up')} title="Move up">↑</button>
            <button onClick={() => respond('Down')} title="Move down">↓</button>
            <button onClick={() => respond('Enter')} title="Select">↵</button>
            <button onClick={() => respond('dismiss')} title="Close the menu">esc</button>
          </div>
        </div>
      )}
      {/* Session navigation strip — only for managed sessions, shows siblings
          so you can hop between sessions without closing the panel. Tabs behave
          like browser tabs: the × minimizes (hides) a tab without stopping the
          session; re-selecting it restores the tab. */}
      {sessions && sessions.length > 0 && onSelect && (() => {
        const managed = sessions.filter(s => s.control === 'managed' || s.control === 'starting')
        // A chat that is still starting can drop out of the list between its
        // ghost and its pending entry; keep its tab so the strip does not blink.
        if (session.control === 'starting' && !managed.some(s => s.id === session.id)) managed.unshift(session)
        if (!managed.length) return null
        // Visible tabs = managed minus minimized, but the active session always shows.
        const visible = managed.filter(s => s.id === session.id || !minimizedTabs.has(s.id))
        const hidden = managed.filter(s => s.id !== session.id && minimizedTabs.has(s.id))
        const idx = visible.findIndex(s => s.id === session.id)
        const prev = idx > 0 ? visible[idx - 1] : null
        const next = idx >= 0 && idx < visible.length - 1 ? visible[idx + 1] : null
        // Closing a tab minimizes it (session keeps running). Closing the last
        // visible tab has nowhere to hop, so it closes the whole panel — same
        // as the old top-right ×, which this replaces.
        const onMinimize = (s) => {
          if (s.id === session.id) {
            const fallback = next || prev
            if (fallback) { onSelect(fallback); minimizeTab(s.id); return }
            onClose()   // last visible tab — close the panel
            return
          }
          minimizeTab(s.id)
        }
        return (
          <div className="detail-compact-bar">
            <button className="dsn-arrow"
                    title="Scroll tabs left"
                    disabled={!dsnScroll.left}
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={() => { const el = dsnSessionsRef.current; if (el) el.scrollBy({ left: -160, behavior: 'smooth' }) }}>‹</button>
            <div className="dsn-sessions" ref={dsnSessionsRef}>
              {visible.map(s => {
                const chipCfg = STATUS_CONFIG[s.status] || STATUS_CONFIG.done
                const needsYouChip = s.status === 'awaiting-approval' || s.status === 'error'
                const isActive = s.id === session.id
                const isLast = visible.length === 1 && hidden.length === 0
                return (
                  <span key={s.id}
                        data-active={isActive ? '1' : undefined}
                        className={`dsn-tab ${isActive ? 'active' : ''} ${needsYouChip ? 'dsn-tab-attention' : ''}`}
                        title={`${s.title || s.name} — ${chipCfg.label}`}
                        onClick={() => onSelect(s)}>
                    <span className="dsn-tab-dot" style={{ color: chipCfg.color }}>●</span>
                    <span className="dsn-tab-label">{s.name || s.folder || '…'}</span>
                    <button className="dsn-tab-close"
                            title={isLast ? 'Close panel' : 'Minimize tab (session keeps running)'}
                            onClick={(e) => { e.stopPropagation(); onMinimize(s) }}>×</button>
                  </span>
                )
              })}
            </div>
            {onNewChat && (
              <button className="dsn-new"
                      title="New chat in this view"
                      onMouseDown={(e) => e.preventDefault()}
                      onClick={() => onNewChat(session?.cwd)}>+</button>
            )}
            <button className="dsn-arrow"
                    title="Scroll tabs right"
                    disabled={!dsnScroll.right}
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={() => { const el = dsnSessionsRef.current; if (el) el.scrollBy({ left: 160, behavior: 'smooth' }) }}>›</button>
            {hidden.length > 0 && (
              <button className="dsn-restore" title={`Restore ${hidden.length} minimized tab${hidden.length > 1 ? 's' : ''}`}
                      onClick={() => hidden.forEach(s => restoreTab(s.id))}>
                +{hidden.length}
              </button>
            )}
            <span className="detail-bar-sep" />
            {/* When the transcript/raw toggle is rendered it already names the view —
                showing the name here too duplicates it. Keep only the count / live dot. */}
            <span className="detail-view-label">
              {!canLive && (effectiveView === 'raw' ? 'Raw' : 'Transcript')}
              {effectiveView === 'raw' && isWorking ? (canLive ? '●' : ' ●') : ''}
              {effectiveView === 'transcript' && messages ? (canLive ? `${messages.length} msg` : ` · ${messages.length}`) : ''}
            </span>
            {canLive && (
              <div className="detail-view-pin">
                <button className={`detail-pin-btn ${(!viewOverride || viewOverride === 'transcript') ? 'active' : ''}`} onClick={() => setViewOverride(null)} title="Streaming transcript">transcript</button>
                <button className={`detail-pin-btn ${viewOverride === 'raw' ? 'active' : ''}`} onClick={() => setViewOverride('raw')} title="Raw tmux pane">raw</button>
              </div>
            )}
            {session.context_pct != null && session.context_pct !== '' && (
              <ContextPct pct={session.context_pct} onCompact={() => queueOrSend('/compact')} />
            )}
          </div>
        )
      })()}
      {!(sessions && sessions.length > 0 && onSelect) && (
        <div className="detail-compact-bar detail-compact-bar-solo">
          <span className="detail-view-label">
            {!canLive && (effectiveView === 'raw' ? 'Raw' : 'Transcript')}
            {effectiveView === 'raw' && isWorking ? (canLive ? '●' : ' ●') : ''}
            {effectiveView === 'transcript' && messages ? (canLive ? `${messages.length} msg` : ` · ${messages.length}`) : ''}
          </span>
          {session.context_pct != null && session.context_pct !== '' && (
            <ContextPct pct={session.context_pct} onCompact={() => queueOrSend('/compact')} />
          )}
          {canLive && (
            <div className="detail-view-pin">
              <button className={`detail-pin-btn ${(!viewOverride || viewOverride === 'transcript') ? 'active' : ''}`} onClick={() => setViewOverride(null)}>transcript</button>
              <button className={`detail-pin-btn ${viewOverride === 'raw' ? 'active' : ''}`} onClick={() => setViewOverride('raw')}>raw</button>
            </div>
          )}
          {session.context_pct != null && session.context_pct !== '' && (
            <ContextPct pct={session.context_pct} onCompact={() => queueOrSend('/compact')} />
          )}
        </div>
      )}
      {effectiveView === 'raw' && canLive && (
        <div className={`terminal terminal-live pane-${paneTheme}`} ref={liveRef}>
          {/* Off-screen cell probe: the tmux geometry is derived from what a
              character actually measures in this font at this zoom, not from a
              guessed constant. */}
          <pre className="live-metric" ref={metricRef} aria-hidden="true">{'M'.repeat(CELL_SAMPLE)}</pre>
          <pre className="live-pane" ref={paneBoxRef} onScroll={onPaneScroll}>{pane.replace(/\s+$/, '')}</pre>
          {echo && <pre className="live-echo">❯ {echo}</pre>}
          {!atBottom && (
            <button className="live-scroll-btn" onClick={scrollToBottom} title="Scroll to latest">↓</button>
          )}
        </div>
      )}
      {effectiveView === 'transcript' && (
        <div className={`chat-transcript pane-${paneTheme}`} ref={termRef} onScroll={onTranscriptScroll}>
              {/* Rewind checkpoints — click a marker to rewind the session there.
                  kiro-cli's /rewind is a TUI picker, so the backend drives it and
                  the result lands a few seconds later; we poll for it. */}
              {checkpoints.length > 0 && (
                <div className="checkpoint-strip">
                  {checkpoints.map((cp) => (
                    <span key={cp.id} className="checkpoint-chip" title={`Rewind to turn ${cp.seq}`}>
                      <button
                        className="checkpoint-rewind"
                        disabled={rewinding}
                        onClick={() => {
                          setRewinding(true)
                          api.rewindToCheckpoint(session.id, cp.id)
                            .then(d => {
                              if (!d.ok) {
                                setRewinding(false)
                                notify(d.error || 'Rewind failed', 'error')
                                return
                              }
                              if (d.dispatched === 'queued') {
                                notify(`Rewind to "${cp.label}" queued for turn end`, 'info')
                                api.getSlashQueue(session.id).then(q => setSlashQueue(q.items || [])).catch(() => {})
                              } else {
                                notify(`Rewinding to "${cp.label}"…`, 'info')
                              }
                              // The backend navigates kiro-cli's picker, which
                              // takes a few seconds; poll until it reports.
                              let tries = 0
                              // Polls overlap when a request outlives the
                              // interval; two late replies would both report.
                              let settled = false
                              const poll = setInterval(() => {
                                tries += 1
                                api.getCheckpoints(session.id).then(r => {
                                  const st = r.rewind
                                  if (settled) return
                                  if (!st || st.state === 'running') {
                                    if (tries > 40) { clearInterval(poll); setRewinding(false) }
                                    return
                                  }
                                  settled = true
                                  clearInterval(poll)
                                  setRewinding(false)
                                  if (st.state === 'error') {
                                    notify(st.error || 'Rewind failed', 'error')
                                    return
                                  }
                                  notify(`Rewound to "${cp.label}"`, 'info')
                                  onRefresh()
                                  if (onSelect && st.new_id) {
                                    setTimeout(() => onSelect({
                                      id: st.new_id,
                                      title: session.title || '',
                                      cwd: session.cwd, status: 'idle', control: 'managed'
                                    }), 800)
                                  }
                                }).catch(() => {})
                              }, 1000)
                            })
                            .catch(() => { setRewinding(false); notify('Could not rewind', 'error') })
                        }}
                      >⚑ {cp.label}</button>
                      <button
                        className="checkpoint-jump"
                        title="Jump to this turn in the transcript"
                        onClick={() => {
                          const el = document.getElementById(`turn-${cp.seq}`)
                          if (!el) { notify('That turn is not loaded in this view', 'info'); return }
                          el.scrollIntoView({ behavior: 'smooth', block: 'center' })
                          // Flash it, so the eye lands on the right message in a
                          // transcript where every user bubble looks the same.
                          el.classList.add('chat-row-flash')
                          setTimeout(() => el.classList.remove('chat-row-flash'), 1600)
                        }}
                      >◎</button>
                      <button
                        className="checkpoint-remove"
                        title="Forget checkpoint"
                        onClick={() => {
                          api.deleteCheckpoint(session.id, cp.id)
                            .then(d => {
                              if (d.error) { notify(failText('Forget checkpoint', d.error), 'error'); return }
                              setCheckpoints(d.checkpoints || [])
                            })
                            .catch(err => notify(failText('Forget checkpoint', err), 'error'))
                        }}
                      >×</button>
                    </span>
                  ))}
                </div>
              )}
          <TranscriptErrorBoundary onRetry={() => { setMessages(null); setLoadingMessages(false); setMessagesError(null); transcriptLoadedFor.current = null }}>
          {messagesError && !loadingMessages && (
            <div className="transcript-load-error">
              <span>Failed to load transcript: {messagesError}</span>
              <button onClick={() => { setMessagesError(null); transcriptLoadedFor.current = null }}>Retry</button>
            </div>
          )}
          {(loadingMessages || messages === null) && !messagesError && (() => {
            // Use session prop fields — always available without waiting for detail fetch.
            // last_message is the last assistant text; title is the first user prompt.
            // Show the last user entry from detail.output if available, otherwise title.
            const lastUser = detail?.output
              ? [...detail.output].reverse().find(e => e.type === 'user')
              : null
            // A blank "+" chat has a label, not a prompt, until kiro-cli is up.
            const placeholder = /^(opt-|pending:)/.test(session.id)
            const blank = placeholder && (session._blank || session.title === 'Starting…')
            const lastUserText = lastUser?.text || (blank ? null : session.title) || null
            return (
              <>
                {lastUserText && (
                  <div className="chat-row chat-row-user">
                    <div className="chat-bubble-user">
                      <div className="chat-bubble-text">{lastUserText.slice(0, 500)}</div>
                    </div>
                  </div>
                )}
                {session.last_message && (
                  <div className="chat-row chat-row-assistant">
                    <div className="chat-assistant-text chat-assistant-placeholder">
                      {session.last_message.slice(0, 300)}
                    </div>
                  </div>
                )}
                <div className="chat-empty chat-loading-hint">{placeholder ? 'Starting session…' : 'Loading full transcript…'}</div>
              </>
            )
          })()}
          {messages && messages.length === 0 && !isWorking && <div className="chat-empty">No messages yet.</div>}
          {messages && (() => {
            // Pre-group messages into renderable blocks:
            // - user turns → bubble
            // - consecutive assistant+tool pairs (agentic loop) → one collapsed tool cluster
            // - final assistant text in a turn (no tools) → plain response
            const blocks = []
            let i = 0
            while (i < messages.length) {
              const msg = messages[i]
              if (msg.role === 'user') {
                blocks.push({ type: 'user', msg, key: msg.seq })
                i++
                continue
              }
              if (msg.role === 'assistant') {
                // Collect the agentic loop: all assistant(tools)+tool pairs
                const toolCalls = []  // { assistantMsg, toolResult }
                let j = i
                while (j < messages.length) {
                  const a = messages[j]
                  if (a.role !== 'assistant') break
                  const hasTools = a.tools?.length > 0
                  // Look ahead for a tool result
                  const t = messages[j + 1]
                  const hasResult = t && t.role === 'tool'
                  if (hasTools || hasResult) {
                    toolCalls.push({ assistantMsg: a, toolResult: hasResult ? t : null })
                    j += hasResult ? 2 : 1
                  } else {
                    break
                  }
                }
                // What's left at j: final assistant text (no tools), or nothing
                const finalMsg = j < messages.length && messages[j].role === 'assistant' && !messages[j].tools?.length
                  ? messages[j]
                  : null
                if (finalMsg) j++

                if (toolCalls.length > 0) {
                  blocks.push({ type: 'tool-cluster', toolCalls, finalMsg, key: msg.seq })
                } else if (finalMsg) {
                  blocks.push({ type: 'assistant', msg: finalMsg, key: finalMsg.seq })
                } else if (msg.role === 'assistant') {
                  // lone assistant with no tools and no following text (shouldn't happen, but be safe)
                  blocks.push({ type: 'assistant', msg, key: msg.seq })
                  j = i + 1
                }
                i = j
                continue
              }
              // tool entries not consumed above — skip
              i++
            }

            return blocks.map(block => {
              if (!block || !block.type) return null
              if (block.type === 'user') {
                const msg = block.msg
                if (!msg) return null
                const ts = msg.timestamp
                  ? new Date(msg.timestamp * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
                  : null
                const forkFn = msg.is_turn ? () => {
                  const branchSeq = msg.seq > 0 ? msg.seq - 1 : 0
                  api.branchAt(session.id, branchSeq)
                    .then(d => {
                      if (d.ok) {
                        notify(`Forked → ${d.new_id?.slice(0, 8)}`, 'info')
                        onRefresh()
                        if (onSelect && d.new_id) {
                          setTimeout(() => onSelect({
                            id: d.new_id,
                            title: `(fork @${branchSeq}) ${session.title || ''}`,
                            cwd: session.cwd, status: 'thinking', control: 'managed'
                          }), 600)
                        }
                      } else notify(d.error || 'Fork failed', 'error')
                    })
                    .catch(() => notify('Could not fork', 'error'))
                } : null
                // A turn that carries a checkpoint is marked permanently: the
                // hover-only controls were invisible until you happened to
                // sweep the mouse over the right message.
                const cpHere = checkpoints.find(c => c.seq === msg.seq)
                return (
                  <div key={block.key} id={`turn-${msg.seq}`}
                       className={`chat-row chat-row-user${cpHere ? ' chat-row-checkpoint' : ''}`}>
                    {msg.text?.startsWith('[LIVE STEERING') ? (
                      <details className="chat-steering">
                        <summary className="chat-steering-summary">📡 Live steering</summary>
                        <div className="chat-steering-body">{msg.text?.slice(0, 2000)}</div>
                      </details>
                    ) : (
                      <>
                        {cpHere && (
                          <div className="chat-checkpoint-tag">⚑ {cpHere.label}</div>
                        )}
                        <div className="chat-bubble-user">
                          {parseUserMessage(msg.text).map((seg, si) =>
                            seg.type === 'doc'
                              ? <DocCard key={si} segment={seg} />
                              : <div key={si} className="chat-bubble-text">{seg.content}</div>
                          )}
                        </div>
                        <div className="chat-meta-user">
                          {ts && <span className="chat-ts">{ts}</span>}
                          <CopyButton text={msg.text} />
                          {forkFn && <button className="chat-fork" title="Fork from this point" onClick={forkFn}>⑂</button>}
                          {msg.is_turn && (
                            <button
                              className="chat-fork"
                              title="Save as template from this point"
                              onClick={() => setSatModal({ afterSeq: msg.seq > 0 ? msg.seq - 1 : 0 })}
                            >📋</button>
                          )}
                          {msg.is_turn && (
                            <button
                              className={`chat-fork chat-checkpoint-btn${cpHere ? ' is-set' : ''}`}
                              title={cpHere
                                ? `Checkpoint "${cpHere.label}" — click to forget it`
                                : 'Set a rewind checkpoint at this turn'}
                              onClick={() => {
                                if (cpHere) {
                                  api.deleteCheckpoint(session.id, cpHere.id)
                                    .then(d => {
                                      setCheckpoints(d.checkpoints || [])
                                      notify(`Checkpoint forgotten: ${cpHere.label}`, 'info')
                                    })
                                    .catch(() => notify('Could not forget checkpoint', 'error'))
                                  return
                                }
                                const label = (msg.text || '').trim().slice(0, 40) || `turn ${msg.seq}`
                                api.addCheckpoint(session.id, msg.seq, label)
                                  .then(d => {
                                    if (d.ok) {
                                      setCheckpoints(d.checkpoints || [])
                                      notify(`Checkpoint set: ${label}`, 'info')
                                    } else notify(d.error || 'Could not set checkpoint', 'error')
                                  })
                                  .catch(() => notify('Could not set checkpoint', 'error'))
                              }}
                            >⚑</button>
                          )}
                        </div>
                      </>
                    )}
                  </div>
                )
              }

              if (block.type === 'tool-cluster') {
                const { toolCalls, finalMsg } = block
                // Flatten all tool names across all calls in the cluster
                const allTools = toolCalls.flatMap(tc => tc.assistantMsg.tools?.map(t => t.name || t) || [])
                const unique = [...new Set(allTools)]
                const totalResults = toolCalls.reduce((n, tc) => n + (tc.toolResult?.results || 0), 0)
                const label = `${allTools.length} tool call${allTools.length !== 1 ? 's' : ''}: ${unique.join(', ')} · ${totalResults} result${totalResults !== 1 ? 's' : ''}`
                // Collect prose that precedes tools within each assistantMsg entry.
                // This is the reasoning/narration the model emits before calling a tool —
                // it lives in assistantMsg.text and was never rendered before this fix.
                const leadingProse = toolCalls
                  .map(tc => tc.assistantMsg.text)
                  .filter(Boolean)
                return (
                  <div key={block.key} className="chat-row chat-row-assistant">
                    {leadingProse.map((prose, idx) => (
                      <div key={idx} className="chat-assistant-text">
                        <ExpandableMarkdown text={prose} />
                      </div>
                    ))}
                    <details className="chat-tools">
                      <summary className="chat-tools-summary">▶ {label}</summary>
                      {/* One line per call: its name and what it acted on (the
                          command, path or pattern), from the backend's summary. */}
                      <ul className="chat-tools-list">
                        {toolCalls.flatMap((tc, idx) => {
                          const tools = tc.assistantMsg.tools?.length ? tc.assistantMsg.tools : [{ name: '?' }]
                          return tools.map((t, k) => {
                            const name = t.name || (typeof t === 'string' ? t : 'tool')
                            const summary = t.summary || ''
                            return (
                              <li key={`${idx}-${k}`} className="chat-tool-line" title={summary ? `${name}: ${summary}` : name}>
                                <span className="chat-tool-name">{name}</span>
                                {summary && <span className="chat-tool-summary">{summary}</span>}
                              </li>
                            )
                          })
                        })}
                      </ul>
                    </details>
                    {finalMsg?.text && (
                      <div className="chat-assistant-text">
                        <ExpandableMarkdown text={finalMsg.text} />
                        <CopyButton text={finalMsg.text} />
                      </div>
                    )}
                  </div>
                )
              }

              if (block.type === 'assistant') {
                const msg = block.msg
                return (
                  <div key={block.key} className="chat-row chat-row-assistant">
                    {msg.text && (
                      <div className="chat-assistant-text">
                        <ExpandableMarkdown text={msg.text} />
                        <CopyButton text={msg.text} />
                      </div>
                    )}
                  </div>
                )
              }
              return null
            })
          })()}
          {isWorking && (
            <div className="chat-row chat-row-assistant">
              {streamingText ? (
                <div className="chat-assistant-text chat-assistant-streaming">
                  <Markdown text={streamingText} />
                  <span className="chat-streaming-cursor">▋</span>
                </div>
              ) : (
                <div className="chat-assistant-thinking">
                  <span className="chat-spinner">●</span> working…
                </div>
              )}
            </div>
          )}
          {/* Pending bubble: show sent text immediately before server confirms it */}
          {echo && (() => {
            const head = echo.trim().slice(0, 40)
            const alreadyShown = messages?.some(m =>
              (m.role === 'user' || m.type === 'user') &&
              (m.text || m.content?.[0]?.text || '').startsWith(head)
            )
            if (alreadyShown) return null
            return (
              <div className="chat-row chat-row-user chat-row-pending">
                <div className="chat-bubble-user">
                  <div className="chat-bubble-text">{echo}</div>
                </div>
              </div>
            )
          })()}
          {(earlyOutbox || []).map((item, i) => (
            <div key={i} className="chat-row chat-row-user chat-row-pending">
              <div className="chat-bubble-user">
                {item.attachments?.length > 0 && (
                  <div className="chat-bubble-queued">
                    {item.attachments.map(a => `📎 ${a.lines} lines, ${a.size_display}`).join(' · ')}
                  </div>
                )}
                {item.text.trim() && <div className="chat-bubble-text">{item.text}</div>}
                <div className="chat-bubble-queued">sends when the session is ready</div>
              </div>
            </div>
          ))}
          {!atTranscriptBottom && (
            <button className="live-scroll-btn transcript-scroll-btn" onClick={scrollTranscriptToBottom} title="Scroll to latest">↓</button>
          )}
          </TranscriptErrorBoundary>
        </div>
      )}
      {/* Composer lives with the output it belongs to, so reading and replying
          happen in one place. */}
      <div className="detail-footer">
      <ExperimentStrip key={session.id} session={session} />
      <div className="composer">
        {canSend ? (
          <>
            {chipsOpen && (
              <div className="composer-commands-wrap">
                <button className="composer-commands-arrow composer-commands-arrow-left"
                        onClick={() => { const el = document.querySelector('.composer-commands'); if (el) el.scrollBy({ left: -120, behavior: 'smooth' }) }}
                        tabIndex={-1} aria-hidden="true">‹</button>
                <div className="composer-commands">
                <button className="composer-chip composer-key" title="Send Escape — cancels the current turn or closes a menu"
                        onClick={() => respond('Escape')}>esc</button>
                <button className="composer-chip composer-key" title="Send Ctrl+C — interrupt"
                        onClick={() => respond('C-c')}>ctrl-c</button>
                <button className="composer-chip composer-key" title="Send Ctrl+X — kiro-cli shortcut"
                        onClick={() => respond('C-x')}>ctrl-x</button>
                <button className="composer-chip composer-key" title="Send Delete key"
                        onClick={() => respond('DC')}>del</button>
                <button className="composer-chip composer-key" title="Previous message (history ↑)"
                        onClick={() => recallByButton(1)}>↑</button>
                <button className="composer-chip composer-key" title="Next message (history ↓)"
                        onClick={() => recallByButton(-1)}>↓</button>
                <button className="composer-chip composer-key" title="Send Enter on its own"
                        onClick={() => respond('Enter')}>↵</button>
                {(options.commands || []).map(c => (
                  <button key={c.cmd} className="composer-chip" title={c.hint} onClick={() => runCommand(c)}>
                    {c.label}{c.needs_arg ? '…' : ''}
                  </button>
                ))}
              </div>
                <button className="composer-commands-arrow composer-commands-arrow-right"
                        onClick={() => { const el = document.querySelector('.composer-commands'); if (el) el.scrollBy({ left: 120, behavior: 'smooth' }) }}
                        tabIndex={-1} aria-hidden="true">›</button>
              </div>
            )}
            {pendingScreenshots.length > 0 && (
              <div className="screenshot-pending-bar">
                {pendingScreenshots.slice(-5).map((s) => (
                  <button key={s.name} className="screenshot-pending-chip"
                          type="button"
                          title={s.path}
                          onMouseEnter={e => setChipPreview({ url: `/api/screenshots/file?path=${encodeURIComponent(s.path)}`, x: e.clientX, y: e.clientY })}
                          onMouseMove={e => setChipPreview(p => p ? { ...p, x: e.clientX, y: e.clientY } : p)}
                          onMouseLeave={() => setChipPreview(null)}
                          onClick={() => {
                            const newVal = (draftRef.current?.value || draft) ? `${draftRef.current?.value || draft}\n${s.path}` : s.path
                            setDraft(newVal)
                            if (draftRef.current) draftRef.current.value = newVal
                            dismissedScreenshots.current.add(s.name)
                            setPendingScreenshots(prev => prev.filter(x => x.name !== s.name))
                            setChipPreview(null)
                            draftRef.current?.focus()
                          }}>
                    📎 {s.name}
                  </button>
                ))}
                <button className="screenshot-pending-dismiss"
                        type="button"
                        onClick={() => {
                          pendingScreenshots.forEach(s => dismissedScreenshots.current.add(s.name))
                          setPendingScreenshots([])
                        }}>✕</button>
              </div>
            )}
            {chipPreview && createPortal(
              <div className="wall-tile-preview" style={{
                position: 'fixed',
                left: Math.min(chipPreview.x + 12, window.innerWidth - 280),
                top: Math.max(chipPreview.y - 200, 8),
                pointerEvents: 'none',
                zIndex: 9999,
              }}>
                {chipPreviewBlob
                  ? <img src={chipPreviewBlob} alt="screenshot preview" />
                  : chipPreviewError
                    ? <div className="chip-preview-loading">⚠ {chipPreviewError}</div>
                    : <div className="chip-preview-loading">Loading…</div>}
              </div>,
              document.body
            )}
            {starterChips.length > 0 && (
              <div className="starter-chips">
                {starterChips.map((c, i) => (
                  <button key={i} type="button" className="starter-chip"
                    title={c.prompt}
                    onClick={() => {
                      if (c.mode === 'send') {
                        if (draftRef.current) draftRef.current.value = c.prompt
                        setDraft(c.prompt)
                        setTimeout(() => submitDraft(null), 0)
                      } else {
                        const cur = draftRef.current?.value || draft
                        const next = cur ? `${cur}\n${c.prompt}` : c.prompt
                        if (draftRef.current) draftRef.current.value = next
                        setDraft(next)
                        draftRef.current?.focus()
                      }
                    }}>
                    {c.label}
                  </button>
                ))}
              </div>
            )}
            <form className="composer-row" onSubmit={submitDraft}>
              {attachments.length > 0 && (
                <PasteAttachments attachments={attachments} onRemove={removeAttachment} />
              )}
              <button type="button" className="composer-chips-toggle"
                      title={chipsOpen ? 'Hide controls' : 'Show controls (keys and commands)'}
                      onClick={() => setChipsOpen(v => { const next = !v; localStorage.setItem('detail-chips-open', next ? '1' : '0'); settingsApi.saveSettings({ 'detail-chips-open': next }).catch(() => {}); return next })}>
                {chipsOpen ? '⌄' : '⌃'}
              </button>
              <textarea
                ref={draftGrowRef}
                className="composer-input"
                rows={expanded ? 3 : 2}
                defaultValue={draft}
                spellCheck={false}
                autoCorrect="off"
                autoCapitalize="off"
                onInput={(e) => {
                  // Only sync state when empty/non-empty flips — avoids re-rendering
                  // DetailPanel on every keystroke (the controlled-input lag).
                  const empty = !e.target.value.trim()
                  const wasEmpty = !draft.trim()
                  if (empty !== wasEmpty) setDraft(e.target.value)
                }}
                onPaste={onPasteAttachment}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !e.shiftKey) submitDraft(e)
                  if (e.key === 'ArrowUp') recallHistory(e, 1)
                  if (e.key === 'ArrowDown') recallHistory(e, -1)
                  if (e.key === 'Escape') {
                    e.preventDefault()
                    if (draftRef.current?.value) {
                      draftRef.current.value = ''
                      setDraft('')
                    } else respond('Escape')
                  }
                  if (e.key === 'x' && e.ctrlKey) {
                    e.preventDefault()
                    respond('C-x')
                  }
                }}
                placeholder="Reply to this session…  (Enter to send, Shift+Enter for a new line)"
              />
              <SessionModelPicker
                model={session?.model || ''}
                effort={session?.effort || ''}
                models={options.models || []}
                efforts={options.efforts || []}
                onModel={changeModel}
                onEffort={changeEffort}
              />
              <button className="dispatch-btn" type="submit" aria-label="Send" disabled={(!draft.trim() && attachments.filter(a => !a.uploading).length === 0) || sending}>
                {sending ? '…' : cliSendMode && cliStatus?.bound ? '↗ CLI' : '↗ Send'}
              </button>
              {/* CLI send mode toggle — only for foreign sessions with a bound CLI */}
              {control === 'foreign' && cliStatus?.bound && cliStatus.status !== 'unbound' && (
                <button
                  type="button"
                  className={`detail-cli-mode-btn${cliSendMode ? ' active' : ''}`}
                  title={cliSendMode
                    ? `Sending to CLI (${cliStatus.tmux_session}) — click to send to session instead`
                    : `Click to send to CLI (${cliStatus.tmux_session}) instead of this session`}
                  onClick={() => setCLISendMode(v => !v)}>
                  {cliStatus.status === 'idle' ? '🟢' : cliStatus.status === 'thinking' ? '🟡' : '⚪'} CLI
                </button>
              )}

              <button className="queue-btn" type="button"
                      title="Add to task queue instead of sending now"
                      disabled={!draft.trim() && attachments.filter(a => !a.uploading).length === 0}
                      onClick={() => {
                        const text = draftRef.current ? draftRef.current.value : draft
                        const readyAtts = attachments.filter(a => !a.uploading)
                        if (!text.trim() && readyAtts.length === 0) return
                        api.addStackItem(session.id, text, readyAtts).then(d => {
                          if (d.ok) {
                            setStack(d.items)
                            setDraft('')
                            if (draftRef.current) draftRef.current.value = ''
                            clearAttachments()
                          } else {
                            notify(failText('Queue', d.error || 'not accepted'), 'error')
                          }
                        }).catch(err => notify(failText('Queue', err), 'error'))
                      }}>
                + Queue
              </button>
            </form>
            <TaskStack sessionId={session.id} stack={stack} setStack={setStack} canSend={canSend} />
            {/* Slash command queue — items display only, input removed */}
            <div className="slash-queue">
              {slashQueue.length > 0 && (
                <ul className="slash-queue-list">
                  {slashQueue.map((item, i) => (
                    <li key={item.id} className="slash-queue-item">
                      <span className="slash-queue-index">{i + 1}</span>
                      <span className="slash-queue-text">{item.text}</span>
                      <button className="slash-queue-cancel"
                        title="Remove from queue"
                        onClick={() => {
                          api.deleteSlashQueueItem(session.id, item.id)
                            .then(d => setSlashQueue(d.queue || []))
                            .catch(err => notify(failText('Removing the queued command', err), 'error'))
                        }}>×</button>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          </>
        ) : onEarlySend ? (
          <EarlyComposer value={draft} onChange={setDraft} onSend={sendEarly}
                         attachments={attachments} onPaste={onPasteAttachment} onRemove={removeAttachment} />
        ) : (
          <div className="composer-locked">
            {status === 'stalled' ? (
              <>
                The agent link dropped — anything typed here would not reach it.
                Reanimating restarts on the same id and keeps the conversation.
                <button className="composer-reanimate" disabled={reanimating}
                        onClick={() => {
                          setReanimating(true)
                          api.reanimateSession(session.id)
                            .then(d => {
                              if (d.error) { notify(d.error, 'error'); return }
                              notify(d.carried_prompt
                                ? `Reanimated — re-sending: "${d.carried_prompt.slice(0, 60)}"`
                                : 'Reanimated', 'info')
                            })
                            .catch(() => notify('Could not reanimate — backend unreachable', 'error'))
                            .finally(() => setReanimating(false))
                        }}>
                  {reanimating ? '⟳ Reanimating…' : '⚡ Reanimate'}
                </button>
              </>
            ) : control === 'foreign'
              ? 'Started outside the app — take it over to send input.'
              : 'Not running — resume it to send input.'}
          </div>
        )}
        {/* Always show queues if items exist, even in read-only / transcript view */}
        {!canSend && stack.length > 0 && (
          <TaskStack sessionId={session.id} stack={stack} setStack={setStack} canSend={false} />
        )}
        {!canSend && slashQueue.length > 0 && (
          <ul className="slash-queue-list slash-queue-readonly">
            {slashQueue.map((item, i) => (
              <li key={item.id} className="slash-queue-item">
                <span className="slash-queue-index">{i + 1}</span>
                <span className="slash-queue-text">{item.text}</span>
              </li>
            ))}
          </ul>
        )}
      </div>
      {/* Steering delivery: which rules are configured for this session */}
      {delivery && delivery.expected_count > 0 && (
        <details className="detail-delivery">
          <summary className="detail-delivery-summary">
            <span className="detail-delivery-label">
              ◈ {delivery.expected_count} rule{delivery.expected_count !== 1 ? 's' : ''} configured
            </span>
            {delivery.probes_run > 0 && (
              <span className="detail-delivery-probes" title={`${delivery.probes_run} probe echo tests recorded`}>
                {delivery.probe_results.filter(p => p.delivered).length}/{delivery.probes_run} confirmed
              </span>
            )}
          </summary>
          <ul className="detail-delivery-files">
            {delivery.expected_files.map(f => {
              const probe = delivery.probe_results.find(p => p.token && f.includes(p.token.split('_')[0]))
              return (
                <li key={f} className={`detail-delivery-file ${probe ? (probe.delivered ? 'delivered' : 'not-delivered') : ''}`}>
                  {probe?.delivered ? '✓' : probe ? '✗' : '·'} {f}
                </li>
              )
            })}
          </ul>
          {delivery.notes.map((n, i) => (
            <div key={i} className="detail-delivery-note">{n}</div>
          ))}
        </details>
      )}
      {delivery && !delivery.history_loading && delivery.expected_count === 0 && (
        <div className="detail-delivery-empty" title="No always-mode steering files found for this session">
          ⚠ no steering rules configured
        </div>
      )}
      {/* Folder · model · agent · profile · duration · delete: one line. */}
      <div className="detail-meta-strip">
        <button type="button" className="detail-meta-strip-path" title="Open in Finder" onClick={() => {
          // The raw path, never the display form — the endpoint opens what it is given.
          const cwd = detail?.cwd || session.cwd
          if (!cwd) return
          settingsApi.openFolder(cwd)
            .then(d => { const e = errorOf(d); if (e) notify(`Could not open folder: ${e}`, 'error') })
            .catch(() => notify('Could not open folder', 'error'))
        }}>{showPath(detail) || showPath(session)}</button>
        {!canSend && session?.model && (
          <span className="detail-meta-strip-item" title="Model this session last used">
            {session.model}{session.effort ? ` · ${session.effort}` : ''}
          </span>
        )}
        {/* kiro-cli does not record the agent; known for sessions Quarterdeck started. */}
        {(detail?.agent || session.agent) && (
          <span className="detail-meta-strip-item" title="Agent this session was started with">
            ⌥ {detail?.agent || session.agent}
          </span>
        )}
        {(detail?.kiro_profile || session.kiro_profile) && (
          <span className="detail-meta-strip-profile" title="Kiro profile used for this session">
            ◉ {detail?.kiro_profile || session.kiro_profile}
          </span>
        )}
        {durationRecord?.outcome?.wall_clock_min != null && (
          <span className="detail-meta-strip-duration"
                title={`Type: ${durationRecord.features?.type_tag || 'unknown'} · Project: ${durationRecord.features?.project || ''}`}>
            ⏱ {Math.round(durationRecord.outcome.wall_clock_min)} min
            {durationRecord.outcome.tool_calls_total > 0 && (
              <> · {durationRecord.outcome.tool_calls_total} calls</>
            )}
          </span>
        )}
        {/* Auto-approve used to be reachable only from inside an open
            permission prompt, so whether it was on could not be seen. It
            works wherever the pane is polled: managed sessions. */}
        {control === 'managed' && !session._optimistic && (
          <button
            className={`prompt-auto-approve detail-auto-approve ${autoApprove ? 'active' : ''}`}
            onClick={toggleAutoApprove}
            title={autoApprove ? 'Auto-approve is on: tool calls are trusted without asking. Click to turn off.' : 'Turn on auto-approve: trust tool calls in this session without asking'}
          >
            {autoApprove ? '⚡ Auto on' : '⚡ Auto off'}
          </button>
        )}
        {!session._optimistic && !session._resolving && control !== 'crew' && !String(session.id).startsWith('pending:') && (
          <button className="detail-delete-btn" aria-label="Delete session" onClick={async () => {
            const title = detail?.title || session.title || 'this session'
            const isRunning = control !== 'archived' && status !== 'done'
            const ok = await askConfirm(
              `Delete "${title}"?`,
              isRunning
                ? 'This session is still running. It will be stopped, and its conversation and files permanently removed.'
                : 'The conversation history and all session files will be permanently removed.',
              'Delete'
            )
            if (!ok) return
            // Optimistic: the row and the panel go now, and come back only if
            // the server refuses.
            sessionsCtx?.removeSession(session.id)
            onClose()
            api.deleteSession(session.id)
              .then(d => {
                if (d && d.error) { notify(d.error, 'error'); sessionsCtx?.restoreSession(session.id) }
              })
              .catch(() => { notify('Could not delete session', 'error'); sessionsCtx?.restoreSession(session.id) })
          }}>
            Delete session
          </button>
        )}
      </div>
      </div>{/* detail-footer */}
      {rpOpen && (
        <RightPane tool={rpTool} onTool={(t) => openPaneTool(t, true)} onClose={closePane}
                   session={session} shell={shellBlock} notify={notify}
                   onCompact={canSend ? () => queueOrSend('/compact') : undefined}
                   onMention={canSend ? mentionPath : undefined}
                   width={rpShownW} onResizeStart={startPaneResize} onResizeKey={onPaneResizeKey}
                   onResizeReset={() => commitPaneWidth(RP_DEFAULT_W)} />
      )}
    </div>
    {secretsModalOpen && createPortal(
      <SecretsPanel cwd={session.cwd} onClose={() => setSecretsModalOpen(false)} modal />,
      document.body
    )}
    {chipsModalOpen && session.cwd && createPortal(
      <ChipsPanel cwd={session.cwd} onClose={() => setChipsModalOpen(false)} />,
      document.body
    )}
    {satModal && (
      <SaveAsTemplateModal
        session={session}
        afterSeq={satModal.afterSeq}
        onClose={() => setSatModal(null)}
        notify={notify}
      />
    )}
    </>
  )
}


export default DetailPanel
