// Thin fetch wrapper over the GS backend (/api). All calls return parsed JSON or
// throw with the backend's detail message (so the UI can surface 502s from Mender).
async function call(path, opts = {}) {
  const res = await fetch(`/api${path}`, {
    headers: { 'Content-Type': 'application/json' },
    ...opts,
  })
  const text = await res.text()
  // Parse defensively: a 500 (or any non-JSON error) returns a plain-text body
  // like "Internal Server Error" — JSON.parse would throw "Unexpected token 'I'"
  // BEFORE we reach the !res.ok branch, masking the real status. Keep the raw
  // text as the fallback message.
  let body = null
  if (text) {
    try { body = JSON.parse(text) } catch { body = text }
  }
  if (!res.ok) {
    const msg = (body && body.detail) || (typeof body === 'string' && body)
      || `${res.status} ${res.statusText}`
    const err = new Error(typeof msg === 'string' ? msg : JSON.stringify(msg))
    // the status + parsed body ride along: the provisioning UI reads the 422
    // preflight reason and the 409 run_id from them.
    err.status = res.status
    err.body = body
    throw err
  }
  return body
}

export const api = {
  config: () => call('/config'),
  health: () => call('/health'),
  devices: (group, status, observe) => {
    const q = new URLSearchParams()
    if (group) q.set('group', group)
    if (status) q.set('status', status)
    if (observe) q.set('observe', 'true')
    const s = q.toString()
    return call(`/devices${s ? `?${s}` : ''}`)
  },
  deployments: () => call('/deployments'),
  clearActions: (rig, before) =>
    call('/deployments/clear', { method: 'POST', body: JSON.stringify({ rig, before }) }),
  cancelAction: (id, authority) =>
    call('/deployments/cancel', { method: 'POST', body: JSON.stringify({ id, authority }) }),
  deployment: (id) => call(`/deployments/${id}`),
  // the devices of a Mender deployment (who it touched + each device's status)
  deploymentDevices: (id) => call(`/deployments/${id}/devices`),
  artifacts: () => call('/deployments/artifacts/list'),
  // ── App rollouts (hil-app-ota G2): the Mender artifacts (summarised) → ONE artifact to the
  // chosen devices (one device = HIL) → per-device progress + outcome.
  menderArtifacts: () => call('/artifacts'),
  createAppRollout: (artifact_name, devices, name) =>
    call('/deployments/app', { method: 'POST',
      body: JSON.stringify({ artifact_name, devices, ...(name ? { name } : {}) }) }),
  deploymentOutcome: (id) => call(`/deployments/${encodeURIComponent(id)}/outcome`),
  createDeployment: (artifact_name, group, name) =>
    call('/deployments', { method: 'POST', body: JSON.stringify({ artifact_name, group, name }) }),
  runtimePlane: () => call('/planes/runtime'),
  appsPlane: () => call('/planes/apps'),
  rolesPlane: () => call('/planes/roles'),
  distributions: () => call('/planes/distributions'),
  createDistribution: (body) =>
    call('/planes/distributions', { method: 'POST', body: JSON.stringify(body) }),
  deleteDistribution: (name, version) =>
    call('/planes/distributions', { method: 'DELETE', body: JSON.stringify({ name, version }) }),
  deployDistribution: (body) =>
    call('/deployments/distribution', { method: 'POST', body: JSON.stringify(body) }),
  publishApp: (fleet, app, version, deploy) =>
    call('/planes/apps/publish', {
      method: 'POST',
      body: JSON.stringify({ fleet, app, version, deploy }),
    }),
  // rollout — one deployment: Mender's side, and what each board says over com
  rollout: (depId) => call(`/deployments/${depId}/rollout`),
  abort: (depId) => call(`/deployments/${depId}/abort`, { method: 'POST' }),
  // one board's own image door (UCM over com): the station's deployment says what, a person here says when
  boardImage: (id) => call(`/ucm/${id}/image`),
  boardImageCheck: (id) => call(`/ucm/${id}/image/check`, { method: 'POST' }),
  boardImageInstall: (id, release = '') =>
    call(`/ucm/${id}/image/install`, { method: 'POST', body: JSON.stringify({ release }) }),
  // ── Phased rollouts (P6): a NAMED, STATEFUL entity on S3 (theia-rollouts) ──
  // create persists the plan; advance/abort/get key on the NAME (state lives on
  // the server, not the client — survives a GS reload).
  createRollout: (body) =>
    call('/deployments/rollouts', { method: 'POST', body: JSON.stringify(body) }),
  listRollouts: () => call('/deployments/rollouts'),
  getRollout: (name) => call(`/deployments/rollouts/${encodeURIComponent(name)}`),
  advanceRollout: (name) =>
    call('/deployments/rollouts/advance', { method: 'POST', body: JSON.stringify({ name }) }),
  abortRollout: (name) =>
    call(`/deployments/rollouts/${encodeURIComponent(name)}/abort`, { method: 'POST' }),
  deleteRollout: (name) =>
    call(`/deployments/rollouts/${encodeURIComponent(name)}`, { method: 'DELETE' }),
  // ── Vehicles: several boards, one update that all of them keep or none ──
  vehicles: () => call('/vehicles'),
  vehicleUpdate: (id) => call(`/vehicles/${id}/update`),
  startVehicleUpdate: (id, name, boards) =>
    call(`/vehicles/${id}/update`, { method: 'POST', body: JSON.stringify({ name, boards }) }),
  vehicleSay: (id, word, name, try_nr) =>
    call(`/vehicles/${id}/${word}`, { method: 'POST', body: JSON.stringify({ name, try_nr }) }),

  // ── Connect Device (the GS funnel) ────────────────────────────────────────
  pending: () => call('/devices/pending'),
  connect: (mac, fleet, group, name) =>
    call('/devices/connect', { method: 'POST', body: JSON.stringify({ mac, fleet, group, name }) }),
  decommission: (id) => call(`/devices/${id}`, { method: 'DELETE' }),
  // a device that waits and that nobody will accept
  rejectDevice: (id) => call(`/devices/${id}/reject`, { method: 'POST' }),
  // pin guards a device from deletion (unpin before delete)
  pinDevice: (id, pinned) =>
    call(`/devices/${id}/pin`, { method: 'POST', body: JSON.stringify({ pinned }) }),
  // ── Provisioning (spec ui-provisioning §0): ONE identity = the device name ──
  // A board is provisioned by a STATION (tools/station.py provision: POST /api/rigs with the run it signs);
  // the page shows that command and follows the run. It has no call that provisions.
  deployRig: (name, runtime_version) =>
    call(`/rigs/${encodeURIComponent(name)}/deploy`, { method: 'POST', body: JSON.stringify({ runtime_version }) }),
  run: (id) => call(`/runs/${encodeURIComponent(id)}`),
  // the runs of a rig, newest first (a bare list; {runs:[..]} accepted too)
  runs: (rig) => call(`/runs?rig=${encodeURIComponent(rig)}`)
    .then((r) => (Array.isArray(r) ? r : (r?.runs || []))),
  // ONE list: Mender devices + colony-only rigs (bare list; {fleet:[..]} accepted)
  fleet: () => call('/fleet').then((r) => (Array.isArray(r) ? r : (r?.fleet || r?.devices || []))),

  // ── Create New Target (enrolment) — SSH-probe a host + the Type options ───
  // (probe / setIdentity / preauthorize / setIp / addToVpn are HIDDEN from the UI
  // since the provisioning path; the backend endpoints stay for the CLI.)
  probe: (host, user) => call(`/devices/probe?host=${encodeURIComponent(host)}`
    + (user ? `&user=${encodeURIComponent(user)}` : '')),
  deviceTypes: () => call('/devices/types'),
  setIdentity: (host, controller_id) =>
    call('/devices/set-identity', { method: 'POST', body: JSON.stringify({ host, controller_id }) }),
  // ── Fleet panel (P3): groups + per-device merged timeline ─────────────────
  groups: () => call('/devices/groups/list'),
  preauthorize: (controller_id, pubkey, name, fleet, description) =>
    call('/devices/preauthorize', { method: 'POST', body: JSON.stringify({ controller_id, pubkey, name, fleet, description }) }),
  ourPubkey: () => call('/devices/our-pubkey'),
  // Per-device SWP artifact-verify key (opt-in override of the fleet key). Empty
  // pubkey clears it. Stored as a Mender tag; colony provisions it onto the rig.
  getVerifyKey: (id) => call(`/devices/${id}/verify-key`),
  setVerifyKey: (id, pubkey) =>
    call(`/devices/${id}/verify-key`, { method: 'POST', body: JSON.stringify({ pubkey }) }),
  setIp: (id, ip, kind) =>
    call(`/devices/${id}/ip`, { method: 'POST', body: JSON.stringify({ ip, kind }) }),
  addToVpn: (id, ip) =>
    call(`/devices/${id}/vpn`, { method: 'POST', body: JSON.stringify({ ip, kind: 'remote' }) }),
  assignGroup: (id, group) =>
    call(`/devices/${id}/group`, { method: 'POST', body: JSON.stringify({ group }) }),
  removeGroup: (id, group) =>
    call(`/devices/${id}/group?group=${encodeURIComponent(group)}`, { method: 'DELETE' }),
  deviceTimeline: (id) => call(`/devices/${id}/timeline`),
  // The per-device Mender deployment LOG (the on-device update-module output) —
  // the timeline's app-deployment events expand to show it.
  deploymentDeviceLog: (depId, deviceId) =>
    call(`/deployments/${depId}/devices/${deviceId}/log`),

  // ── BASE deployment (colony) ──────────────────────────────────────────────
  deployBase: (rig, kind = 'orchestrate', ip, device_id, scope) =>
    call('/deployments/base', { method: 'POST', body: JSON.stringify({ rig, kind, ip, device_id, scope }) }),

  // ── Releases plane management (ACT: pin/delete) ───────────────────────────
  pinApp: (fleet, app, version, pinned) =>
    call('/planes/apps/pin', { method: 'POST', body: JSON.stringify({ fleet, app, version, pinned }) }),
  deleteApp: (fleet, app, version) =>
    call('/planes/apps', { method: 'DELETE', body: JSON.stringify({ fleet, app, version }) }),
  pinRuntime: (key, pinned) =>
    call('/planes/runtime/pin', { method: 'POST', body: JSON.stringify({ key, pinned }) }),
  deleteRuntime: (key) =>
    call('/planes/runtime', { method: 'DELETE', body: JSON.stringify({ key }) }),
}
