// Words for a failure the user should see.
//
// An action the user started (send, rename, delete, save) must never fail in
// silence: it looks as if nothing happened, and they click again or give up.
// These build the toast text so every handler says it the same way.

// `err` is what a rejected request threw (client.js gives HTTP failures a
// `status` and the server's own message) or the `error` string from a 200
// body. With neither, the request never reached the backend.
export function failText(what, err) {
  const reason = typeof err === 'string' && err
    ? err
    : err?.status
      ? err.message || `HTTP ${err.status}`
      : 'backend unreachable'
  return `${what} failed: ${reason}`
}

// Several sequential calls (Restore all): say how many did not go through.
export function partialFailText(what, failed, total) {
  if (!failed) return ''
  return failed === total
    ? `${what} failed for all ${total}`
    : `${what} failed for ${failed} of ${total}`
}
