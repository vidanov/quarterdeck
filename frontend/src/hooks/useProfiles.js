import { useCallback, useEffect, useRef, useState } from 'react'
import * as profilesApi from '../api/profiles'
import { usePageVisible } from './usePageVisible'

const POLL_MS = 30000

// Both selectors consume committed switch results. Older reads must never
// overwrite a switch that completed while they were in flight.
export function useProfiles() {
  const [profiles, setProfiles] = useState([])
  const [current, setCurrent] = useState(null)
  const [switching, setSwitching] = useState('')
  const generation = useRef(0)
  const switchingRef = useRef('')
  const load = useCallback(async () => {
    if (switchingRef.current) return
    const version = ++generation.current
    try {
      const [identity, saved] = await Promise.all([
        profilesApi.currentProfile(), profilesApi.listProfiles(),
      ])
      if (version !== generation.current) return
      if (!identity.error) setCurrent(identity)
      if (!saved.error) setProfiles(saved.profiles || [])
    } catch { /* Keep the last confirmed identity during a temporary outage. */ }
  }, [])

  useEffect(() => {
    const changed = ({ detail }) => {
      generation.current++
      switchingRef.current = detail.switching || ''
      setSwitching(switchingRef.current)
      if (detail.current) setCurrent(detail.current)
    }
    window.addEventListener('quarterdeck:profile-change', changed)
    return () => {
      generation.current++
      window.removeEventListener('quarterdeck:profile-change', changed)
    }
  }, [])

  // Every 30 s while the window can be seen. Shown again, it reloads only if
  // a load is due, so switching windows does not refetch each time.
  const visible = usePageVisible()
  const loadedAt = useRef(0)
  useEffect(() => {
    if (!visible) return
    const tick = () => { loadedAt.current = Date.now(); load() }
    let timer = null
    const first = setTimeout(() => { tick(); timer = setInterval(tick, POLL_MS) },
      Math.max(0, loadedAt.current + POLL_MS - Date.now()))
    return () => { clearTimeout(first); clearInterval(timer) }
  }, [load, visible])
  return { profiles, current, switching, load }
}
