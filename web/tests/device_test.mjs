// Unit tests of web/src/device.js: how a device is called, and when it last asked the server.
//     cd web && node --test tests/device_test.mjs
import test from 'node:test'
import assert from 'node:assert/strict'
import { lastAsked, ago, deviceLabel, reachedNobody } from '../src/device.js'

const at = (iso) => Date.parse(iso)

test('a device that asked on the present UTC day: "asked today", not silent', () => {
  const d = { last_asked: '2026-12-25T00:00:14.000Z' }
  assert.deepEqual(lastAsked(d, at('2026-12-25T10:44:00Z')), { text: 'asked today', silent: false, at: d.last_asked })
  // the day is Mender's, UTC: 23:59 of that day is still today
  assert.equal(lastAsked(d, at('2026-12-25T23:59:59Z')).silent, false)
})

test('a device that last asked on an earlier day is silent and its day is named', () => {
  const d = { last_asked: '2026-12-22T00:00:03.000Z' }
  const a = lastAsked(d, at('2026-12-25T10:44:00Z'))
  assert.equal(a.text, 'last asked 22 Dec')
  assert.equal(a.silent, true)
})

test('the first hour of a day gives a device of yesterday no verdict; after it, and for an older one, silent', () => {
  const y = { last_asked: '2026-12-24T00:00:14.000Z' }
  assert.equal(lastAsked(y, at('2026-12-25T00:30:00Z')).silent, null)
  assert.equal(lastAsked(y, at('2026-12-25T00:30:00Z')).text, 'last asked 24 Dec')
  assert.equal(lastAsked(y, at('2026-12-25T01:00:00Z')).silent, true)             // the grace is over
  const older = { last_asked: '2026-12-23T12:00:00.000Z' }
  assert.equal(lastAsked(older, at('2026-12-25T00:30:00Z')).silent, true)         // two days: no grace
})

test('where Mender has no time nothing is said: no verdict from the inventory time', () => {
  for (const d of [{}, { last_asked: null }, { last_asked: 'never' }, { updated_ts: '2026-12-24T22:52:00Z', last_seen: '2026-12-24T22:52:00Z' }])
    assert.deepEqual(lastAsked(d, at('2026-12-25T10:44:00Z')), { text: '', silent: null, at: null })
})

test('a row of /api/devices carries the time in its attributes', () => {
  const d = { attributes: { check_in_time: '2026-12-25T00:00:26.000Z' } }
  assert.equal(lastAsked(d, at('2026-12-25T08:00:00Z')).text, 'asked today')
})

test('ago: minutes, hours, days', () => {
  assert.equal(ago(120), '2 min')
  assert.equal(ago(14 * 60 + 20), '14 min')
  assert.equal(ago(20), '1 min')
  assert.equal(ago(3 * 3600), '3 h')
  assert.equal(ago(47 * 3600), '47 h')
  assert.equal(ago(3 * 86400), '3 days')
})

test('two devices of one host name are told apart in an outcome row as on the fleet', () => {
  const a = deviceLabel({ id: '9bfdaec6-1111', name: 'qemux86-64', own_name: null, mac: '52:54:00:00:00:01' })
  const b = deviceLabel({ id: '7e1a0300-2222', name: 'qemux86-64', own_name: null, mac: '52:54:00:00:00:02' })
  assert.equal(a, '52:54:00:00:00:01 · 9bfdaec6')
  assert.notEqual(a, b)
  assert.equal(deviceLabel({ id: '94b200f0-3333', name: 'ai64-proto', own_name: 'ai64-proto', mac: null }), 'ai64-proto · 94b200f0')
})

test('a rollout ended before any device was given it is not a success', () => {
  const none = { aborted: 0, success: 0, failure: 0, pending: 0 }
  assert.equal(reachedNobody({ status: 'finished', statistics: { status: none, total_size: 0 } }), true)
  assert.equal(reachedNobody({ status: 'finished', statistics: none }), true)
  assert.equal(reachedNobody({ status: 'finished', statistics: { status: { ...none, success: 1 } } }), false)
  assert.equal(reachedNobody({ status: 'pending', statistics: { status: none } }), false)
  assert.equal(reachedNobody({ status: 'finished' }), false)                       // no counts: nothing is said
  assert.equal(reachedNobody({ status: 'finished', authority: 'base', statistics: { status: none } }), false)
})
