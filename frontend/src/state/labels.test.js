import test from 'node:test'
import assert from 'node:assert/strict'
import { STATUS_CONFIG, CONTROL_NAMES, isBlocked, matchesStatusFilter } from '../utils.js'
import { attentionOf } from './attention.js'

// ROADMAP 2a: one word per state. A finished session is "Done" in the pill
// and in the row; a waiting or failed one is "Blocked" in both.
test('finished reads Done in the pill and the row', () => {
  for (const status of ['idle', 'done']) {
    assert.equal(STATUS_CONFIG[status].canonical, 'Done')
    assert.match(STATUS_CONFIG[status].label, /Done$/)
  }
  assert.equal(attentionOf({ status: 'idle', control: 'managed' }).action, 'Done')
})

test('approval and error read Blocked in the pill and the row', () => {
  for (const status of ['awaiting-approval', 'error']) {
    assert.match(STATUS_CONFIG[status].label, /Blocked$/)
    assert.equal(attentionOf({ id: 'x', status, control: 'managed' }).action, 'Blocked')
  }
})

test('control types read as where the session was started', () => {
  assert.equal(CONTROL_NAMES.managed, 'Started here')
  assert.equal(CONTROL_NAMES.foreign, 'Started elsewhere')
  assert.equal(CONTROL_NAMES.crew, 'Crew')
})

test('the Blocked chip counts approvals and errors, as the rows do', () => {
  const sessions = [
    { status: 'awaiting-approval' }, { status: 'error' },
    { status: 'thinking' }, { status: 'running' }, { status: 'idle' },
  ]
  assert.equal(sessions.filter(isBlocked).length, 2)
  // 'awaiting-approval' is the chip's stored key; it must match errors too.
  assert.deepEqual(
    sessions.filter(s => matchesStatusFilter(s, 'awaiting-approval')).map(s => s.status),
    ['awaiting-approval', 'error'])
  assert.equal(sessions.filter(s => matchesStatusFilter(s, 'thinking')).length, 2)
  assert.equal(sessions.filter(s => matchesStatusFilter(s, null)).length, 5)
  assert.equal(sessions.filter(s => matchesStatusFilter(s, 'idle')).length, 1)
})
