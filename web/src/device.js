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

// When a device last ASKED the server, and whether it counts as silent: the one rule for every page that
// shows or offers a device. Mender writes the time at a UTC day's first asking and not again, so the page
// says the day and no more: "asked today" is not "is running". Silent = it has not asked on the present
// UTC day; in the first hour of a day a device of yesterday gets no verdict (it may simply not have asked
// yet). Where Mender has no time, nothing is said. Takes a row of /api/fleet or of /api/devices.
const DAY_MS = 86400000, GRACE_MS = 3600000
export function lastAsked(d, now = Date.now()) {
  const at = d.last_asked || (d.attributes || {}).check_in_time || null
  const t = at ? Date.parse(at) : NaN
  if (Number.isNaN(t)) return { text: '', silent: null, at: null }
  const days = Math.floor(now / DAY_MS) - Math.floor(t / DAY_MS)
  if (days <= 0) return { text: 'asked today', silent: false, at }
  const date = new Date(t).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' })
  return { text: `last asked ${date}`, silent: days === 1 && now % DAY_MS < GRACE_MS ? null : true, at }
}

// Ended before any device was given it: a person's Abort, which Mender records as `finished` with every count 0.
// Not a success. (Colony's jobs count their one board; a row without counts says nothing here.)
export function reachedNobody(d) {
  const n = Object.values(d.statistics?.status || d.statistics || {}).filter((v) => typeof v === 'number')
  return d.status === 'finished' && d.authority !== 'base' && n.length > 0 && n.every((v) => v === 0)
}

// "14 min", "3 h", "2 days": how long ago, from seconds
export function ago(s) {
  if (s < 3600) return `${Math.max(1, Math.round(s / 60))} min`
  if (s < 2 * 86400) return `${Math.round(s / 3600)} h`
  return `${Math.round(s / 86400)} days`
}

// colony's play can go to a board that colony knows, or to an accepted one with an address.
export const canDeployRuntime = (d) =>
  d.source === 'colony' || !!d.last_run || (d.auth_status === 'accepted' && !!d.address)

function menderId(d) { return d.mender_id || d.id || '' }
