import React from 'react'
import { api } from '../api'
import { usePoll } from '../App'

// What an empty list says: the reason when its store or server could not be read, "there is none" only when it was.
// `of` = what usePoll gave; `none` = the words for a list that is really empty. Nothing while it is still read.
export function emptyWhy(of) { return of.error || of.data?.error || null }
export function Empty({ of, none, colSpan, some = false }) {
  const why = emptyWhy(of)
  if (some && !why) return null
  const text = why
    ? <span className="text-red-400 text-xs" data-testid="store-error">{why}</span>
    : <span className="text-muted text-sm">{of.data ? none : 'loading…'}</span>
  return colSpan ? <tr><td className="cell" colSpan={colSpan}>{text}</td></tr> : <div>{text}</div>
}

// The Mender artifacts that are a release of Theia itself (kind theia-release), not an app: Set of names.
export function useTheiaReleases() {
  const { data } = usePoll(() => api.menderArtifacts(), [], 30000)
  return (data?.artifacts || []).filter((a) => a.kind === 'theia-release')
}
// What Mender last installed on a device, called by its kind.
export function Installed({ name, releases }) {
  if (!name) return <span className="text-muted">—</span>
  return releases.some((a) => a.name === name)
    ? <><span className="badge bg-violet-500/15 text-violet-300 mr-1">Runtime</span>{name}</> : <>{name}</>
}
