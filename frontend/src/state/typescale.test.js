import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

// ROADMAP 2a: six type steps as custom properties, 12px floor on the desk and
// 13px on the phone. Every font-size in the two stylesheets uses a step,
// except the few marks listed below.
const css = ['../App.css', '../shell.css']
  .map(f => readFileSync(new URL(f, import.meta.url), 'utf8').replace(/\/\*[\s\S]*?\*\//g, ''))

const STEPS = ['meta', 'small', 'ui', 'body', 'title', 'heading']

// Glyph-only marks and the phone's 16px text fields (iOS zooms on focus of
// anything smaller). Keyed by a piece of the rule's selector.
const EXEMPT = [
  [':root', '16px'],              // rem base
  ['.dsn-tab-dot', '7px'],        // dot glyph
  ['.dsn-tab-dot', '8px'],
  ['.stacks-empty-icon', '32px'], // empty-state icon
  ['input[type="date"]', '16px'], // phone text fields
  ['textarea', '16px'],
]

function rules(text) {
  const out = []
  const re = /([^{}]+)\{([^{}]*)\}/g
  let m
  while ((m = re.exec(text))) out.push({ selector: m[1].trim(), body: m[2] })
  return out
}

function steps(body) {
  const found = {}
  for (const [, name, px] of body.matchAll(/--fs-(\w+):\s*(\d+(?:\.\d+)?)px/g)) found[name] = Number(px)
  return found
}

test('every font-size is a step, relative, or a listed mark', () => {
  const stray = []
  for (const text of css) {
    for (const { selector, body } of rules(text)) {
      for (const [, raw] of body.matchAll(/(?<![-\w])font-size:\s*([^;]+)/g)) {
        const value = raw.replace(/!important/, '').trim()
        if (/^var\(--fs-(meta|small|ui|body|title|heading)\)$/.test(value)) continue
        if (value.includes('--chat-font-size')) continue // chat S/M/L/XL setting
        if (/^[\d.]+em$/.test(value) || value === 'inherit') continue
        if (EXEMPT.some(([sel, px]) => selector.includes(sel) && value === px)) continue
        stray.push(`${selector.split('\n').pop()} { font-size: ${value} }`)
      }
    }
  }
  assert.deepEqual(stray, [])
})

test('the steps have a 12px floor on the desk and 13px on the phone', () => {
  const app = css[0]
  const desk = rules(app).find(r => r.selector === ':root' && /--fs-meta/.test(r.body))
  assert.ok(desk, 'App.css defines the steps on :root')
  const d = steps(desk.body)
  assert.deepEqual(Object.keys(d), STEPS)
  const sizes = STEPS.map(s => d[s])
  assert.deepEqual([...sizes].sort((a, b) => a - b), sizes, 'steps grow in order')
  assert.ok(sizes[0] >= 12, `desk floor is ${sizes[0]}px`)

  const phoneAt = app.search(/@media \(max-width: 768px\) \{\s*:root \{[^}]*--fs-meta/)
  assert.ok(phoneAt >= 0, 'App.css bumps the steps at the phone breakpoint')
  const p = { ...d, ...steps(app.slice(phoneAt, app.indexOf('}', phoneAt))) }
  assert.ok(Math.min(...STEPS.map(s => p[s])) >= 13, 'phone floor is 13px')
})
