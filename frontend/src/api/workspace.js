import { getJSON, postJSON } from './client'

// Right pane: the open session's working folder (read-only).
export const getWorkspace = (sessionId) =>
  getJSON(`/api/sessions/${encodeURIComponent(sessionId)}/workspace`)
export const listFiles = (sessionId, path = '', hidden = false) =>
  getJSON(`/api/sessions/${encodeURIComponent(sessionId)}/files?path=${encodeURIComponent(path)}${hidden ? '&hidden=true' : ''}`)
export const revealPath = (path) => postJSON('/api/files/reveal', { path })
export const openFolder = (path) => postJSON('/api/open-folder', { path })
