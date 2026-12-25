// node --test web/tests/device.test.mjs
import test from 'node:test'
import assert from 'node:assert/strict'
import { deviceLabel, canDeployRuntime, labelOf, olderThanHas } from '../src/device.js'

const id = (n) => `${String(n).repeat(8)}-0000-4000-8000-000000000000`
const mac = (n) => `02:00:00:00:00:0${n}`
// one device as the two pages get it: /api/fleet (Fleet, Rollouts) and /api/devices (Deployment)
const fleet = (n) => ({ name: 'qemux86-64', mender_id: id(n), mac: mac(n), auth_status: 'accepted', source: 'mender+colony' })
const device = (n) => ({ name: 'qemux86-64', id: id(n), mac: null, attributes: { hostname: 'qemux86-64', mac: mac(n) } })

test('two devices of one host name have two labels, and each the same on both pages', () => {
  assert.notEqual(deviceLabel(fleet(1)), deviceLabel(fleet(2)))
  assert.equal(deviceLabel(fleet(1)), deviceLabel(device(1)))
  assert.equal(deviceLabel(fleet(2)), '02:00:00:00:00:02 · 22222222')
})
test('a name of its own goes first; a pending device that is known by its id alone has its address', () => {
  assert.equal(deviceLabel({ ...fleet(1), own_name: 'bench' }), 'bench · 11111111')
  assert.equal(deviceLabel({ ...device(1), attributes: { name: 'bench', mac: mac(1) } }), 'bench · 11111111')
  assert.equal(deviceLabel({ name: id(3), mender_id: id(3), mac: mac(3) }), '02:00:00:00:00:03 · 33333333')
  assert.equal(deviceLabel({ name: 'bench-board', mender_id: null, source: 'colony' }), 'bench-board')
})
test('the runtime is offered only where colony can go', () => {
  assert.equal(canDeployRuntime({ ...fleet(1), auth_status: 'pending' }), false)
  assert.equal(canDeployRuntime(fleet(1)), false)                               // accepted, no address
  assert.equal(canDeployRuntime({ ...fleet(1), address: '192.0.2.7' }), true)
  assert.equal(canDeployRuntime({ name: 'bench-board', source: 'colony' }), true)
})

test('a board is named in the list of boards as in the table above it', () => {
  const rows = [{ id: id(1), name: 'qemux86-64', own_name: 'bench' }, { id: id(2), name: 'qemux86-64', mac: mac(2) }]
  assert.equal(labelOf(id(1), rows), 'bench · 11111111')
  assert.equal(labelOf(id(2), rows), deviceLabel(rows[1]))
  assert.equal(labelOf(id(3), rows), '33333333')                  // in no row: its id, as the label cuts it
  assert.equal(labelOf(id(3), undefined), '33333333')
})
test('an older artifact than the board has is said, and only where it can be known', () => {
  assert.equal(olderThanHas('services-0.1.1-amd64', 'services-0.1.2-amd64'), true)
  assert.equal(olderThanHas('services-0.1.2-amd64', 'services-0.1.2-amd64'), false)
  assert.equal(olderThanHas('services-0.1.3-amd64', 'services-0.1.2-amd64'), false)
  assert.equal(olderThanHas('services-0.9.0-amd64', 'services-0.10.0-amd64'), true)   // numbers, not letters
  assert.equal(olderThanHas('services-1.0-amd64', 'services-1.0.1-amd64'), true)
  assert.equal(olderThanHas('wc-0.1.0-amd64', 'services-0.1.2-amd64'), null)          // another package
  assert.equal(olderThanHas('services-0.1.1-amd64', ''), null)                        // nothing recorded
  assert.equal(olderThanHas('services-0.1.1-amd64', 'unknown'), null)
  assert.equal(olderThanHas('', 'services-0.1.2-amd64'), null)
})
