// One clock for the whole page: this browser's own, and it says so. The API speaks both ways: Mender's times
// are ISO texts in UTC, colony's are unix seconds.
const two = (n) => String(n).padStart(2, '0')

export function toDate(t) {
  if (t == null || t === '') return null
  const d = typeof t === 'number' ? new Date(t > 1e12 ? t : t * 1000) : new Date(t)
  return isNaN(d.getTime()) ? null : d
}

// 'UTC+2', 'UTC-3:30', 'UTC': the clock at that moment (summer time included)
export function zone(t) {
  const m = -(toDate(t) || new Date()).getTimezoneOffset()
  if (!m) return 'UTC'
  const a = Math.abs(m)
  return `UTC${m > 0 ? '+' : '-'}${Math.floor(a / 60)}${a % 60 ? ':' + two(a % 60) : ''}`
}

const day = (d) => `${two(d.getMonth() + 1)}-${two(d.getDate())}`
const clock = (d) => `${two(d.getHours())}:${two(d.getMinutes())}`

// '2026-12-24 23:42:43 UTC+2': on its own in a text
export function when(t) {
  const d = toDate(t)
  if (!d) return t == null || t === '' ? '—' : String(t)
  return `${d.getFullYear()}-${day(d)} ${clock(d)}:${two(d.getSeconds())} ${zone(d)}`
}

// '12-24 23:42': in a column whose heading carries zone()
export function whenShort(t) {
  const d = toDate(t)
  return d ? `${day(d)} ${clock(d)}` : t == null || t === '' ? '' : String(t)
}
