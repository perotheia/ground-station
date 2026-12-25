import React, { useEffect, useState } from 'react'
import { api } from '../api'
import { useSerialPoll } from '../App'

// Vehicles — several boards that are one vehicle, and an update that all of them keep or none.
// The state shown is the vehicle's own record (UCM on its first board); beside it Mender's word per board.

const STATE = {
  none: ['no update yet', 'text-muted'],
  open: ['under way', 'text-sky-300'],
  held: ['every board runs it and waits for the word', 'text-amber-300'],
  go: ['kept: every board writes it down', 'text-sky-300'],
  done: ['done: every board runs it', 'text-emerald-300'],
  back: ['taken back on every board', 'text-amber-300'],
  broken: ['broken: not every board kept it, a person is needed', 'text-red-300'],
}
const over = (c) => !c?.valid || !['open', 'held', 'go'].includes(c.state)

function left(ends) {
  const s = Math.max(0, Math.round(ends - Date.now() / 1000))
  return s >= 90 ? `${Math.round(s / 60)} min` : `${s} s`
}

function boardWord(b) {
  if (!b?.step) return 'not begun'
  if (b.step !== 'done') return b.step === 'checked' ? 'checked, waits' : b.step
  return b.result || '—'
}

function UpdateState({ v, u, onSaid }) {
  const [busy, setBusy] = useState(null)
  const [err, setErr] = useState(null)
  const c = u?.campaign
  const say = async (word) => {
    setBusy(word); setErr(null)
    try { await api.vehicleSay(v.id, word, c.name, c.try); onSaid() } catch (e) { setErr(e.message) }
    setBusy(null)
  }
  if (!u) return <div className="text-xs text-muted">reading the vehicle…</div>
  const [text, tone] = STATE[c?.state] || [c?.state, 'text-muted']
  const waits = c?.valid && ['open', 'held'].includes(c.state)
  return (
    <div data-testid={`update-${v.id}`} data-state={c?.valid ? c.state : 'unknown'}>
      {u.error && <div className="text-xs text-amber-300" data-testid="vehicle-error">the vehicle does not answer: {u.error}</div>}
      {c && !c.valid && <div className="text-xs text-amber-300">the vehicle's shared store does not answer</div>}
      {c?.valid && (
        <div className="flex items-center gap-3 text-sm mb-2">
          {c.name && <span className="font-medium">{c.name}</span>}
          <span className={tone} data-testid="update-state">{text}</span>
          {waits && <span className="text-xs text-muted">{left(c.ends_at)} left, else it goes back</span>}
          <span className="ml-auto flex gap-2">
            {c.state === 'held' && <button className="btn" disabled={!!busy} data-testid="say-go"
              onClick={() => say('go')}>Keep it on all boards</button>}
            {waits && <button className="btn-ghost border-red-500/40 text-red-300" disabled={!!busy} data-testid="say-back"
              onClick={() => say('back')}>Take it back</button>}
          </span>
        </div>
      )}
      {c?.reason && <div className="text-xs text-slate-200 mb-2 break-words" data-testid="update-reason">{c.reason}</div>}
      {err && <div className="text-xs text-red-400 mb-2">{err}</div>}
      {u.mender_error && <div className="text-xs text-amber-300 mb-2">{u.mender_error}</div>}
    </div>
  )
}

function Vehicle({ v }) {
  const [u, setU] = useState(null)
  const [err, setErr] = useState(null)
  const [n, again] = useState(0)
  const [dialog, setDialog] = useState(false)
  // one request at a time: every 5 s while an update runs, every 30 s else
  useEffect(() => {
    let live = true, timer = null
    const look = async () => {
      let wait = 30000
      try {
        const r = await api.vehicleUpdate(v.id)
        if (!live) return
        setU(r); setErr(null)
        if (r.error || !over(r.campaign)) wait = 5000
      } catch (e) { if (live) setErr(e.message) }
      if (live) timer = setTimeout(look, wait)
    }
    look()
    return () => { live = false; clearTimeout(timer) }
  }, [v.id, n])
  const said = Object.fromEntries((u?.campaign?.boards || []).map((b) => [b.board, b]))
  const running = u?.campaign && !over(u.campaign)
  return (
    <div className="card p-4 mb-3" data-testid={`vehicle-${v.id}`}>
      <div className="flex items-center gap-3 mb-2">
        <h3 className="font-semibold">Vehicle {v.id}</h3>
        <span className="text-xs text-muted">{v.boards.length} board(s)</span>
        <button className="btn ml-auto" disabled={!!v.problem || running || v.boards.length < 2} data-testid={`update-btn-${v.id}`}
                title={v.problem || (running ? 'an update is under way' : v.boards.length < 2 ? 'one board: use a rollout' : '')}
                onClick={() => setDialog(true)}>Update all boards</button>
      </div>
      {v.problem && <div className="text-xs text-amber-300 mb-2" data-testid="vehicle-problem">{v.problem}</div>}
      {err && <div className="text-xs text-red-400 mb-2">{err}</div>}
      <UpdateState v={v} u={u} onSaid={() => again((x) => x + 1)} />
      <table className="w-full">
        <thead><tr>{['Board', 'Device', 'Base runtime', 'Runs', 'This update', 'The board says', 'Mender says'].map((h) => <th key={h} className="th">{h}</th>)}</tr></thead>
        <tbody className="divide-y divide-edge/40">
          {v.boards.map((b) => {
            const s = said[b.board], w = u?.mender?.[b.device]
            return (
              <tr key={b.mender_id} data-testid={`board-${b.board}`}>
                <td className="cell text-xs font-mono">{b.board}</td>
                <td className="cell text-xs">{b.device}</td>
                <td className="cell text-xs font-mono">{b.base_version || '—'}</td>
                <td className="cell text-xs">{b.artifact || '—'}</td>
                <td className="cell text-xs">{s?.release || '—'}</td>
                <td className="cell text-xs" data-testid="board-word">{s ? boardWord(s) : '—'}
                  {s?.reason && <div className="text-[11px] text-muted break-words">{s.reason}</div>}</td>
                <td className="cell text-xs" title={(w?.reason || []).join('\n')}>{w?.status || '—'}</td>
              </tr>
            )
          })}
        </tbody>
      </table>
      {dialog && <UpdateDialog v={v} onClose={() => setDialog(false)}
                               onStarted={() => { setDialog(false); again((x) => x + 1) }} />}
    </div>
  )
}

function UpdateDialog({ v, onClose, onStarted }) {
  const [arts, setArts] = useState(null)
  const [name, setName] = useState('')
  const [pick, setPick] = useState({})
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState(null)
  useEffect(() => {
    api.menderArtifacts().then((d) => setArts((d?.artifacts || []).filter((a) => a.together))).catch((e) => setErr(e.message))
  }, [])
  const chosen = v.boards.filter((b) => pick[b.mender_id])
  const start = async () => {
    setBusy(true); setErr(null)
    try {
      await api.startVehicleUpdate(v.id, name.trim(), chosen.map((b) => ({ device: b.mender_id, artifact: pick[b.mender_id] })))
      onStarted()
    } catch (e) { setErr(e.message) }
    setBusy(false)
  }
  // the first choice is taken over for the boards that have none yet: mostly it is one package for all
  const set = (id, a) => setPick((p) => (Object.values(p).some(Boolean) ? { ...p, [id]: a }
    : Object.fromEntries(v.boards.map((b) => [b.mender_id, a]))))
  return (
    <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50" onClick={onClose}>
      <div className="card w-[36rem] p-4" data-testid="vehicle-update" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center mb-3">
          <h3 className="font-semibold">Update vehicle {v.id}</h3>
          <button className="btn-ghost ml-auto" onClick={onClose}>Close</button>
        </div>
        <label className="block text-xs text-muted mb-1">Name of this update</label>
        <input className="input w-full mb-3 text-sm" name="update-name" value={name} onChange={(e) => setName(e.target.value)} />
        {arts && arts.length === 0 && (
          <div className="text-xs text-amber-300 mb-3">No package for several boards on the Mender server:
            make one with <span className="font-mono">theia release-swp --together</span>.</div>
        )}
        {v.boards.map((b) => (
          <div key={b.mender_id} className="flex items-center gap-2 mb-2 text-sm">
            <span className="w-40"><span className="font-mono text-xs">{b.board}</span>
              <span className="block text-[11px] text-muted">{b.device} · runs {b.artifact || '—'}</span></span>
            <select className="input flex-1" name={`artifact-${b.board}`} value={pick[b.mender_id] || ''}
                    onChange={(e) => set(b.mender_id, e.target.value)}>
              <option value="">leave as it is</option>
              {(arts || []).map((a) => <option key={a.name} value={a.name}>{a.name}{a.signed ? '' : ' · UNSIGNED'}</option>)}
            </select>
          </div>
        ))}
        <p className="text-[11px] text-muted my-3">
          Each board lays its package, checks it and waits. Only when all of them run it does the vehicle keep it;
          if one fails or stays silent, all go back.
        </p>
        {err && <div className="text-xs text-red-400 mb-2" data-testid="update-error">{err}</div>}
        <button className="btn w-full" data-testid="update-start" disabled={busy || !name.trim() || chosen.length < 2}
                onClick={start}>{busy ? 'opening…' : `Update ${chosen.length} boards`}</button>
      </div>
    </div>
  )
}

export function Vehicles() {
  const { data, error, loading } = useSerialPoll(() => api.vehicles(), [], 15000)
  const list = data?.vehicles || []
  return (
    <div className="h-full overflow-auto" data-testid="vehicles">
      {error && <div className="text-xs text-red-400 mb-2">vehicles: {error}</div>}
      {loading && <div className="text-sm text-muted">loading…</div>}
      {data && list.length === 0 && (
        <div className="card p-4 text-sm text-muted">No vehicle of several boards. A board becomes part of one when it is
          added: Fleet, Add device, &quot;one of several boards of a vehicle&quot;.</div>
      )}
      {list.map((v) => <Vehicle key={v.id} v={v} />)}
    </div>
  )
}
