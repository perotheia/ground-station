import React from 'react'
import { lastAsked } from '../device'

// When a device last asked the server, in the same words on every page (the rule: lastAsked in device.js).
// "asked today" gets no colour: it is a day, not a sign that the device runs. A silent one is marked.
export function LastAsked({ d }) {
  const a = lastAsked(d)
  if (!a.text) return null
  return (
    <span className={a.silent ? 'badge bg-amber-500/15 text-amber-300' : 'text-xs text-muted'}
          title={`Mender keeps the first asking of each UTC day and no later one: ${a.at}`}
          data-testid="last-asked" data-silent={String(a.silent)}>
      {a.silent ? `silent · ${a.text}` : a.text}
    </span>
  )
}
