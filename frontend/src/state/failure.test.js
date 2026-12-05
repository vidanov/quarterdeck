import test from 'node:test'
import assert from 'node:assert/strict'
import { failText, partialFailText } from './failure.js'

test('a network rejection reads as backend unreachable', () => {
  assert.equal(failText('Rename', new TypeError('Load failed')), 'Rename failed: backend unreachable')
  assert.equal(failText('Rename'), 'Rename failed: backend unreachable')
})

test('an HTTP failure carries the server message', () => {
  const err = Object.assign(new Error('session not found'), { status: 404 })
  assert.equal(failText('Delete', err), 'Delete failed: session not found')
  const bare = Object.assign(new Error(''), { status: 500 })
  assert.equal(failText('Delete', bare), 'Delete failed: HTTP 500')
})

test('an error string from a 200 body is used as is', () => {
  assert.equal(failText('Queue', 'queue is full'), 'Queue failed: queue is full')
})

test('partial failures count what did not go through', () => {
  assert.equal(partialFailText('Resume', 0, 3), '')
  assert.equal(partialFailText('Resume', 1, 3), 'Resume failed for 1 of 3')
  assert.equal(partialFailText('Resume', 3, 3), 'Resume failed for all 3')
})
