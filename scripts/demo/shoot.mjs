// Screenshots of the demo backend for the README, with headless Chrome over
// the DevTools protocol (Node 22+ has WebSocket built in; no packages).
//
//   node scripts/demo/shoot.mjs [http://127.0.0.1:19461] [docs/assets/screens]
//
// Start scripts/demo/run_demo.py first. Writes PNGs at 2x.
import { spawn } from 'node:child_process'
import { mkdirSync, writeFileSync, mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

const BASE = process.argv[2] || 'http://127.0.0.1:19461'
const OUT = process.argv[3] || 'docs/assets/screens'
const CHROME = process.env.CHROME || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
const PORT = 9333 + Math.floor(Math.random() * 500)
mkdirSync(OUT, { recursive: true })

const profile = mkdtempSync(join(tmpdir(), 'qd-shoot-'))
const chrome = spawn(CHROME, [
  '--headless=new', `--remote-debugging-port=${PORT}`, `--user-data-dir=${profile}`,
  '--no-first-run', '--no-default-browser-check', '--hide-scrollbars', 'about:blank',
], { stdio: 'ignore' })

const sleep = (ms) => new Promise(r => setTimeout(r, ms))
async function target() {
  for (let i = 0; i < 50; i++) {
    try {
      const list = await (await fetch(`http://127.0.0.1:${PORT}/json/list`)).json()
      const page = list.find(t => t.type === 'page')
      if (page) return page.webSocketDebuggerUrl
    } catch {}
    await sleep(200)
  }
  throw new Error('Chrome did not start')
}

const ws = new WebSocket(await target())
await new Promise(r => ws.addEventListener('open', r, { once: true }))
let seq = 0
const pending = new Map()
ws.addEventListener('message', (e) => {
  const m = JSON.parse(e.data)
  if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id) }
})
const send = (method, params = {}) => new Promise((resolve, reject) => {
  const id = ++seq
  pending.set(id, (m) => m.error ? reject(new Error(`${method}: ${m.error.message}`)) : resolve(m.result))
  ws.send(JSON.stringify({ id, method, params }))
})
const js = async (expr) => (await send('Runtime.evaluate', { expression: expr, awaitPromise: true, returnByValue: true })).result?.value

async function view(w, h, mobile = false) {
  await send('Emulation.setDeviceMetricsOverride', { width: w, height: h, deviceScaleFactor: 2, mobile })
}
async function scheme(s) {
  await send('Emulation.setEmulatedMedia', { features: [{ name: 'prefers-color-scheme', value: s }] })
}
async function open(path = '/') {
  await send('Page.navigate', { url: BASE + path })
  await sleep(2500)
}
async function click(text, sel = '*') {
  const ok = await js(`(() => {
    const els = [...document.querySelectorAll(${JSON.stringify(sel)})].filter(e => e.offsetParent && e.textContent.trim().startsWith(${JSON.stringify(text)}))
    const el = els.sort((a, b) => a.textContent.length - b.textContent.length)[0]
    if (!el) return false
    el.click(); return true })()`)
  if (!ok) console.warn('not found:', text)
  await sleep(1200)
}
async function shot(name) {
  const r = await send('Page.captureScreenshot', { format: 'png' })
  writeFileSync(join(OUT, name), Buffer.from(r.data, 'base64'))
  console.log('wrote', join(OUT, name))
}

// Just one element, with a margin, at its full height.
async function shotOf(sel, name, pad = 24) {
  const r = await js(`(() => { const e = document.querySelector(${JSON.stringify(sel)}); if (!e) return null
    const b = e.getBoundingClientRect(); return { x: b.left + scrollX, y: b.top + scrollY, w: b.width, h: b.height } })()`)
  if (!r) { console.warn('not found:', sel); return }
  const shotR = await send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: true,
    clip: { x: r.x - pad, y: r.y - 8, width: r.w + 2 * pad, height: r.h + 8 + pad, scale: 1 } })
  writeFileSync(join(OUT, name), Buffer.from(shotR.data, 'base64'))
  console.log('wrote', join(OUT, name))
}

await send('Page.enable')
await send('Runtime.enable')
await view(1440, 900)
await open('/')
await js(`localStorage.setItem('session-view-mode','list'); localStorage.setItem('session-view-mode-desktop','list'); true`)

for (const s of ['light', 'dark']) {
  await scheme(s)
  await open('/')
  await click('Add idempotency keys')
  await shot(`session-${s}.png`)
}

await scheme('light')
await open('/')
await click('Stats')
await shotOf('.stats-credits', 'stats-credits-light.png')

await open('/')
await click('Sessions')
await js(`document.querySelector('.qc-model-btn')?.click(); true`)
await sleep(600)
await shot('home-model-light.png')

await view(390, 844, true)
await open('/')
await click('Fix crash on cold start')
await shot('phone-session-light.png')

ws.close()
chrome.kill()
await sleep(300)
rmSync(profile, { recursive: true, force: true })
