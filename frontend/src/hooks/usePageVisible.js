import { useSyncExternalStore } from 'react'

// Whether the page can be seen. In the app's WKWebView `document.hidden` turns
// true when the window is minimised, fully covered by another window, or
// hidden, and `visibilitychange` fires each time (checked 2026-12-05 with the
// app's pywebview 5.3.2). A phone's browser does the same when the screen
// locks or the tab goes to the background.
//
// Polls that only feed what is on screen stop while hidden and fetch once when
// the page shows again. The session list and approvals keep a slow poll,
// because the Dock badge is computed from them.

export const HIDDEN_POLL_MS = 10000

const subscribe = (onChange) => {
  document.addEventListener('visibilitychange', onChange)
  return () => document.removeEventListener('visibilitychange', onChange)
}
const read = () => document.visibilityState !== 'hidden'

export const pageHidden = () => document.visibilityState === 'hidden'

export function usePageVisible() {
  return useSyncExternalStore(subscribe, read, () => true)
}
