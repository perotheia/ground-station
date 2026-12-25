import React, { useEffect, useState, useCallback } from 'react'
import { api } from './api'
import { Deployment } from './views/Deployment'
import { Releases } from './views/Releases'
import { Distributions } from './views/Distributions'
import { Rollouts } from './views/Rollouts'
import { Vehicles } from './views/Vehicles'
import { Fleet } from './views/Fleet'
import { RunsProvider } from './components/RunDrawer'

// Update-Factory-style left-rail nav. Deployment is the default landing view (the
// 3-column board). Scope-cut items (Usage, Users, Config-as-MFA) are dropped.
const NAV = [
  { id: 'deployment', label: 'Deployment', icon: '⊞' },
  { id: 'fleet', label: 'Fleet', icon: '▤' },
  { id: 'releases', label: 'Releases', icon: '◈' },
  { id: 'distributions', label: 'Distributions', icon: '◆' },
  { id: 'rollouts', label: 'Rollouts', icon: '⟳' },
  { id: 'vehicles', label: 'Vehicles', icon: '⛓' },
]

const TITLES = {
  deployment: 'Deployment Management',
  fleet: 'Fleet',
  releases: 'Releases & Distributions',
  distributions: 'Distributions Management',
  rollouts: 'Rollouts',
  vehicles: 'Vehicles of several boards',
}

export default function App() {
  const [view, setView] = useState('deployment')
  const [cfg, setCfg] = useState(null)
  const [err, setErr] = useState(null)

  useEffect(() => {
    api.config().then(setCfg).catch((e) => setErr(e.message))
  }, [])

  return (
    <RunsProvider>
    <div className="h-full flex">
      {/* ── Left sidebar — spans the FULL height (top to bottom) ────────── */}
      <aside className="w-52 bg-sidebar border-r border-edge flex flex-col shrink-0">
        {/* brand at the very top of the rail */}
        <div className="flex items-center gap-2 h-12 px-4 border-b border-edge">
          <span className="text-accent text-lg">◆</span>
          <span className="text-sm font-bold tracking-tight text-white">Ground Station</span>
        </div>
        <div className="px-4 py-4 border-b border-edge">
          <div className="flex items-center gap-2">
            <div className="w-7 h-7 rounded-full bg-accent/20 flex items-center justify-center text-accent text-xs font-bold">●</div>
            <div className="text-sm font-medium text-slate-100">operator</div>
          </div>
          <div className="mt-2 inline-block text-[10px] font-semibold tracking-wider text-ok px-2 py-0.5 rounded bg-ok/10 border border-ok/30">
            LAB
          </div>
        </div>
        <nav className="flex-1 py-2">
          {NAV.map((n) => (
            <div
              key={n.id}
              onClick={() => setView(n.id)}
              className={`nav-item ${view === n.id ? 'nav-item-active' : ''}`}
            >
              <span className="w-4 text-center opacity-80">{n.icon}</span>
              {n.label}
            </div>
          ))}
        </nav>
        <a
          href="https://github.com/perotheia/ground-station/blob/main/docs/design/gs-ux-design.md"
          target="_blank"
          rel="noreferrer"
          className="nav-item border-t border-edge text-xs"
        >
          <span className="w-4 text-center">?</span> Documentation
        </a>
      </aside>

      {/* ── Content column: its own header bar (title right of the nav) ─── */}
      <div className="flex-1 min-w-0 flex flex-col">
        <header className="flex items-center h-12 px-4 bg-sidebar border-b border-edge shrink-0">
          <h1 className="text-base font-semibold text-white">{TITLES[view]}</h1>
          <span className="ml-auto text-xs text-muted px-2 py-1 rounded-full border border-edge">
            {cfg ? (cfg.token_set ? '● authed' : '○ no token') : '…'}
          </span>
        </header>

        <main className="flex-1 min-w-0 min-h-0 p-3 overflow-hidden">
          {err && (
            <div className="card border-danger/40 bg-danger/10 px-4 py-2 text-sm text-danger mb-3">
              backend: {err}
            </div>
          )}
          {view === 'deployment' && <Deployment />}
          {view === 'fleet' && <Fleet />}
          {view === 'releases' && <Releases />}
          {view === 'distributions' && <Distributions />}
          {view === 'rollouts' && <Rollouts />}
          {view === 'vehicles' && <Vehicles />}
        </main>
      </div>
    </div>
    </RunsProvider>
  )
}

// Per-deployment device lists (Mender /deployments/{id}/devices), cached for the
// session: a finished/aborted deployment's list never changes; a live one is
// re-read when its status or statistics change. Returns { [dep id]: devices[] }.
const _depDevices = new Map()        // dep id -> { devices, final }
const _depInflight = new Set()
export const _depFailed = new Set()  // the last try to read its list failed
export function useDeploymentDevices(deps, enabled = true) {
  const [, bump] = useState(0)
  const [round, again] = useState(0)
  const key = enabled
    ? deps.map((d) => `${d.id}:${d.status}:${JSON.stringify(d.statistics?.status || '')}`).join(',')
    : ''
  useEffect(() => {
    if (!enabled) return
    let live = true
    for (const d of deps) {
      const hit = _depDevices.get(d.id)
      if ((hit && hit.final) || _depInflight.has(d.id)) continue
      _depInflight.add(d.id); _depFailed.delete(d.id)
      api.deploymentDevices(d.id)
        .then((r) => {
          _depDevices.set(d.id, { devices: r?.devices || [],
                                  final: ['finished', 'aborted'].includes(d.status) })
          if (live) bump((n) => n + 1)
        })
        // not read: ask again; a finished deployment changes no more, so nothing else would
        .catch(() => { _depFailed.add(d.id); if (live) bump((n) => n + 1); setTimeout(() => { if (live) again((n) => n + 1) }, 5000) })
        .finally(() => _depInflight.delete(d.id))
    }
    return () => { live = false }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, round])
  const out = {}
  if (enabled) for (const d of deps) { const h = _depDevices.get(d.id); if (h) out[d.id] = h.devices }
  return out
}

// shared polling hook — keeps the dashboard live (Mender-like auto-refresh)
export function usePoll(fn, deps = [], intervalMs = 8000) {
  const [data, setData] = useState(null)
  const [error, setError] = useState(null)
  const [loading, setLoading] = useState(true)
  const run = useCallback(() => {
    fn()
      .then((d) => { setData(d); setError(null) })
      .catch((e) => setError(e.message))
      .finally(() => setLoading(false))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps)
  useEffect(() => {
    run()
    const t = setInterval(run, intervalMs)
    return () => clearInterval(t)
  }, [run, intervalMs])
  return { data, error, loading, refresh: run }
}

// Serial poll: the next request starts intervalMs AFTER the previous answered, so
// two requests are never in flight (a slow backend call — e.g. /api/fleet with its
// per-rig com probe — cannot pile up). refresh() polls now, or right after the
// request in flight answers.
export function useSerialPoll(fn, deps = [], intervalMs = 8000) {
  const [data, setData] = useState(null)
  const [error, setError] = useState(null)
  const kick = React.useRef(() => {})
  useEffect(() => {
    let live = true, timer = null, inflight = false, again = false
    const tick = async () => {
      clearTimeout(timer); inflight = true
      try { const d = await fn(); if (live) { setData(d); setError(null) } }
      catch (e) { if (live) setError(e.message) }
      inflight = false
      if (!live) return
      if (again) { again = false; tick() } else timer = setTimeout(tick, intervalMs)
    }
    kick.current = () => { if (inflight) again = true; else tick() }
    tick()
    return () => { live = false; clearTimeout(timer); kick.current = () => {} }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, intervalMs])
  const refresh = useCallback(() => kick.current(), [])
  return { data, error, loading: data === null && error === null, refresh }
}
