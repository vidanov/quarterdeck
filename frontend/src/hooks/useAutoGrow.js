import { useCallback } from 'react'

/**
 * Make a textarea grow with its content, from its `rows` height up to its CSS
 * max-height, then scroll inside. Returns a cleanup function.
 *
 * The composer is uncontrolled and many code paths write `el.value` directly
 * (history recall, chips, clear after send), which fires no input event. So
 * besides listening to `input`, this wraps the element's own `value` setter.
 * It also re-measures when the width changes (panel resize, fullscreen).
 */
export function autoGrow(el) {
  const fit = () => {
    el.style.height = 'auto'
    const border = el.offsetHeight - el.clientHeight
    const want = el.scrollHeight + border
    const max = parseFloat(getComputedStyle(el).maxHeight)
    const capped = Number.isFinite(max) && want > max
    el.style.height = `${capped ? max : want}px`
    el.style.overflowY = capped ? 'auto' : 'hidden'
  }

  // Wrap whatever `value` descriptor is active (React's tracker or the prototype's).
  const own = Object.getOwnPropertyDescriptor(el, 'value')
  const base = own || Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')
  Object.defineProperty(el, 'value', {
    configurable: true,
    get() { return base.get.call(this) },
    set(v) { base.set.call(this, v); fit() },
  })

  el.addEventListener('input', fit)
  let lastW = el.clientWidth
  const ro = new ResizeObserver(() => {
    if (el.clientWidth !== lastW) { lastW = el.clientWidth; fit() }
  })
  ro.observe(el)
  fit()

  return () => {
    el.removeEventListener('input', fit)
    ro.disconnect()
    if (own) Object.defineProperty(el, 'value', own)
    else delete el.value
  }
}

/**
 * Callback ref that auto-grows the textarea and keeps `ref.current` in step,
 * so it works for textareas that mount and unmount conditionally.
 */
export default function useAutoGrow(ref) {
  return useCallback((el) => {
    if (ref) ref.current = el
    if (!el) return
    const off = autoGrow(el)
    return () => { off(); if (ref) ref.current = null }
  }, [ref])
}
