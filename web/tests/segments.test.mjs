// node --test web/tests/segments.test.mjs
import test from 'node:test'
import assert from 'node:assert/strict'
import { segments } from '../src/segments.js'

const seen = (stats) => segments(stats).map((s) => [s.kind, s.share])

test('a board that had the update already is no half-empty bar', () => {
  assert.deepEqual(seen({ success: 1, 'already-installed': 1, pending: 0 }), [['good', 1]])
  assert.equal(segments({ success: 1, 'already-installed': 1 })[0].title, 'success: 1, already-installed: 1')
})
test('every state has a part, also one that this page does not know', () => {
  assert.deepEqual(seen({ success: 1, pause_before_committing: 1, pending: 1, noartifact: 1 }),
    [['good', 0.25], ['working', 0.25], ['waiting', 0.25], ['bad', 0.25]])
  assert.deepEqual(seen({ aborted: 2 }), [['aborted', 1]])
  assert.deepEqual(seen(null), [])
})
