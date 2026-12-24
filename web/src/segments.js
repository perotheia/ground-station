// The parts of a rollout's bar. Every device is in one of them, so the bar is always full: the same reading of
// Mender's states as the detail's (_device_outcome in gs-api).
const KINDS = [
  ['good', '#4CAF50', ['success', 'already-installed']],
  ['working', '#42A5F5', null],                       // whatever else Mender says: it is still under way
  ['waiting', '#FFC107', ['pending']],
  ['bad', '#E57373', ['failure', 'noartifact', 'decommissioned']],
  ['aborted', '#78909C', ['aborted']],
]
const NAMED = new Set(KINDS.flatMap(([, , states]) => states || []))

export function segments(stats) {
  const counts = Object.entries(stats || {}).filter(([, n]) => n > 0)
  const total = counts.reduce((a, [, n]) => a + n, 0)
  return KINDS.map(([kind, color, states]) => {
    const mine = counts.filter(([k]) => (states ? states.includes(k) : !NAMED.has(k)))
    return { kind, color, share: mine.reduce((a, [, n]) => a + n, 0) / (total || 1),
             title: mine.map(([k, n]) => `${k}: ${n}`).join(', ') }
  }).filter((s) => s.share > 0)
}
