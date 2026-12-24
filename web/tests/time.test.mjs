// TZ is set by the test itself: node --test web/tests/time.test.mjs
import test from 'node:test'
import assert from 'node:assert/strict'
import { when, whenShort, zone } from '../src/time.js'

test("colony's seconds and Mender's UTC text of one moment read the same, on this machine's clock", () => {
  process.env.TZ = 'Europe/Helsinki'
  assert.equal(when(1798148563.9), '2026-12-24 23:42:43 UTC+2')
  assert.equal(when('2026-12-24T21:42:43.900Z'), '2026-12-24 23:42:43 UTC+2')
  assert.equal(whenShort('2026-12-24T21:42:43Z'), '12-24 23:42')
  assert.equal(zone('2026-07-01T00:00:00Z'), 'UTC+3')
  process.env.TZ = 'UTC'
  assert.equal(when(1798148563), '2026-12-24 21:42:43 UTC')
})
test('no time is a dash, and a text that is no time stays what it is', () => {
  assert.equal(when(null), '—')
  assert.equal(whenShort(undefined), '')
  assert.equal(when('soon'), 'soon')
})
