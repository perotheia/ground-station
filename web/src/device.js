// How a device is called, the same on every page: its own name (the name tag or its device_id), else its
// identity (the MAC). Never the host name: every board of one image has the same. Beside it, the first eight
// signs of Mender's id. Takes a row of /api/fleet or of /api/devices.
export function deviceName(d) {
  const a = d.attributes || {}
  const mac = d.mac || a.mac
  const own = d.own_name || a.name || a.device_id
  return own || mac || d.name || menderId(d).slice(0, 8)
}
export function deviceLabel(d) {
  const id = menderId(d).slice(0, 8), name = deviceName(d)
  return !id || name.startsWith(id) ? name : `${name} · ${id}`
}
export const rowId = (d) => menderId(d) || d.name

// colony's play can go to a board that colony knows, or to an accepted one with an address.
export const canDeployRuntime = (d) =>
  d.source === 'colony' || !!d.last_run || (d.auth_status === 'accepted' && !!d.address)

function menderId(d) { return d.mender_id || d.id || '' }
