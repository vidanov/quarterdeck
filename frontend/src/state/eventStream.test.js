import test from 'node:test'
import assert from 'node:assert/strict'
import { parseBlock, splitBlocks } from './eventStream.js'
import { badgeLabel } from './attention.js'

test('a block gives its event name and data', () => {
  assert.deepEqual(parseBlock('event: sessions\ndata: {"sessions":[]}'),
    { event: 'sessions', data: '{"sessions":[]}' })
})

test('comments and retry lines carry no event', () => {
  assert.equal(parseBlock(': keepalive'), null)
  assert.equal(parseBlock('retry: 3000'), null)
  assert.deepEqual(parseBlock('retry: 3000\nevent: hello\ndata: {"boot":"1"}'),
    { event: 'hello', data: '{"boot":"1"}' })
})

test('data lines join with newlines and a missing event name is "message"', () => {
  assert.deepEqual(parseBlock('data: a\ndata: b'), { event: 'message', data: 'a\nb' })
  assert.deepEqual(parseBlock('data:x'), { event: 'message', data: 'x' })
})

test('a chunk split mid-block keeps the unfinished part for the next read', () => {
  const [blocks, rest] = splitBlocks('event: a\ndata: 1\n\nevent: b\nda')
  assert.deepEqual(blocks, ['event: a\ndata: 1'])
  assert.equal(rest, 'event: b\nda')
  const [more, tail] = splitBlocks(rest + 'ta: 2\n\n')
  assert.deepEqual(more, ['event: b\ndata: 2'])
  assert.equal(tail, '')
})

test('CRLF line ends split like LF', () => {
  const [blocks, rest] = splitBlocks('event: a\r\ndata: 1\r\n\r\n')
  assert.deepEqual(blocks, ['event: a\ndata: 1'])
  assert.equal(rest, '')
})

test('badge label matches what POST /api/badge writes', () => {
  assert.equal(badgeLabel(0), '')
  assert.equal(badgeLabel(3), '3')
  assert.equal(badgeLabel(1000), '999+')
})
