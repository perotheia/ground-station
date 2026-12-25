import React, { useState, useMemo } from 'react'
import { deviceLabel, deviceName, lastAsked, reachedNobody, olderThanHas } from '../device'
import { LastAsked } from '../components/LastAsked'
import { Overlay } from '../components/Overlay'
import { Empty, emptyWhy } from '../components/Empty'
import { api } from '../api'
import { segments } from '../segments'
import { usePoll, useDeploymentDevices } from '../App'
import { Rollout } from './Rollout'
import { SignedBadge, requirementText } from './Releases'
import { ComBadge } from './Fleet'

// Rollouts — phased-by-group APP upgrades/downgrades (UF "Rollout View", trimmed
// for a lab fleet: NO percent thresholds / auto-halt). A rollout is a NAMED,
// STATEFUL entity (persisted on S3 → theia-rollouts): it moves an app group FROM
// its installed SWP version TO a new one, in N SEQUENTIAL sub-groups the operator
// gates (Advance) and can Abort. Rollouts are APP-PLANE ONLY — base/runtime is
// re-provisioned by colony, never rolled.

function bar(stats) {
  if (!stats) return null
  return (
    <div className="flex h-2 w-40 overflow-hidden rounded bg-ink">
      {segments(stats).map((s) => (
        <div key={s.kind} style={{ width: `${s.share * 100}%`, background: s.color }} title={s.title} />
      ))}
    </div>
  )
}

// The DEVICES' outcome in a deployment (success / failure / ...), from its device
// list — not the deployment's own `finished`. A device theia-swp rolled back says
// so ("failure: rolled back to <release>").
function deviceOutcome(devs, fallback) {
  if (!devs || devs.length === 0) return fallback || '—'
  const by = {}
  for (const x of devs) {
    const t = x.rolled_back_to ? `${x.status}: rolled back to ${x.rolled_back_to}`
      : x.still_on ? `refused: still on ${x.still_on}` : (x.status || '?')
    by[t] = (by[t] || 0) + 1
  }
  const parts = Object.entries(by)
  if (devs.length === 1) return parts[0][0]
  return parts.map(([t, n]) => `${t} ×${n}`).join(' · ')
}

// abi encoded in an artifact/runtime label (bookworm-arm64, amd64, ...).
const ABIS = ['bookworm-arm64', 'focal-arm64', 'ubuntu24', 'amd64']
const abiOf = (key) => ABIS.find((x) => (key || '').includes(x)) || ''
// derive a device's abi from its Mender inventory (matches Deployment._devAbi).
function _devAbi(d) {
  const os = (d.attributes?.os || '').toLowerCase(), k = (d.attributes?.kernel || '').toLowerCase()
  const arch = /aarch64|arm64/.test(k + os) ? 'arm64' : /x86_64|amd64/.test(k) ? 'amd64' : ''
  const distro = /focal|20\.04/.test(os) ? 'focal' : /bookworm|trixie|debian gnu\/linux 1[23]/.test(os) ? 'bookworm'
    : /ubuntu.*24/.test(os) ? 'ubuntu24' : ''
  return [distro, arch].filter(Boolean).join('-')
}

// semver core (abi suffix stripped) → numeric tuple, for from/to compare.
const _semver = (v) => (v || '').split('-')[0].split('.').map((x) => parseInt(x, 10) || 0)
function _direction(frm, to) {
  const a = _semver(frm), b = _semver(to)
  for (let i = 0; i < Math.max(a.length, b.length); i++) {
    const x = a[i] || 0, y = b[i] || 0
    if (y > x) return 'upgrade'
    if (y < x) return 'downgrade'
  }
  return 'same'
}

// Phased rollout dialog — NAME the rollout, pick an APP + target version + group.
// The rollout is app-plane only; from_version is inferred from the group's
// installed build; direction (upgrade|downgrade) is derived from from→to.
function NewRolloutDialog({ onClose, onCreated }) {
  const appPoll = usePoll(() => api.appsPlane(), [], 60000), { data: appData } = appPoll
  const { data: gdata } = usePoll(() => api.groups(), [], 60000)
  const groups = gdata?.groups || []
  // the flat published-SWP catalog: {app, version, abi, artifact, ...}
  const swp = useMemo(() => (appData?.swp || []).filter((r) => r.app), [appData])

  const [name, setName] = useState('')
  const [app, setApp] = useState('')
  const [toVersion, setToVersion] = useState('')
  const [group, setGroup] = useState('')
  const [phases, setPhases] = useState(2)
  const [when, setWhen] = useState('now')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState(null)

  // The selected group's accepted devices → their abi set → COMPATIBLE apps only.
  const { data: gdevs } = usePoll(() => group ? api.devices(group, 'accepted') : Promise.resolve({ devices: [] }), [group], 30000)
  const gDevices = gdevs?.devices || []
  const groupAbis = useMemo(() => new Set(gDevices.map(_devAbi).filter(Boolean)), [gdevs])
  const gSilent = gDevices.filter((d) => lastAsked(d).silent)

  // apps whose abi an accepted device in the group runs (no group → all apps).
  const apps = useMemo(() => {
    const compat = (r) => !group || groupAbis.size === 0 || !r.abi || groupAbis.has(r.abi)
    return [...new Set(swp.filter(compat).map((r) => r.app))].sort()
  }, [swp, group, groupAbis])

  // versions published for the chosen app (compat-filtered), newest first.
  const versions = useMemo(() => {
    const compat = (r) => !group || groupAbis.size === 0 || !r.abi || groupAbis.has(r.abi)
    return [...new Set(swp.filter((r) => r.app === app && compat(r)).map((r) => r.version))]
      .sort((a, b) => (_direction(a, b) === 'upgrade' ? 1 : -1))
  }, [swp, app, group, groupAbis])

  // from_version = the version the group's devices currently report installed (if
  // discernible from Mender inventory), for the upgrade/downgrade direction.
  const fromVersion = useMemo(() => {
    const vs = gDevices.map((d) => d.attributes?.artifact_name || d.attributes?.rootfs_image_version || '')
      .map((s) => (s.match(/(\d+\.\d+(\.\d+)?)/) || [])[1]).filter(Boolean)
    return vs[0] || ''
  }, [gDevices])
  const direction = toVersion ? _direction(fromVersion, toVersion) : ''

  const create = async () => {
    if (!name.trim()) { setErr('name the rollout'); return }
    if (!app || !toVersion || !group) { setErr('pick an app, target version, and group'); return }
    setBusy(true); setErr(null)
    try {
      const r = await api.createRollout({
        name: name.trim(), app, to_version: toVersion,
        from_version: fromVersion || undefined, direction: direction || undefined,
        group, phases: Number(phases), when,
      })
      onCreated(r)
    } catch (e) { setErr(e.message) }
    setBusy(false)
  }
  return (
    <Overlay onClose={onClose}>
      <div className="card w-[32rem] p-4" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center mb-3">
          <h3 className="font-semibold">Phased rollout</h3>
          <button className="btn-ghost ml-auto" onClick={onClose}>Close</button>
        </div>

        {emptyWhy(appPoll) && <div className="mb-2"><Empty of={appPoll} /></div>}
        <label className="block text-xs text-muted mb-1">Name (rollout identity)</label>
        <input className="input w-full mb-3" placeholder="e.g. counter-canary" value={name}
               onChange={(e) => setName(e.target.value)} />

        <label className="block text-xs text-muted mb-1">Group</label>
        <select className="input w-full mb-3" value={group}
                onChange={(e) => { setGroup(e.target.value); setApp(''); setToVersion('') }}>
          <option value="">— pick —</option>
          {groups.map((g) => <option key={g.name} value={g.name}>{g.name} ({g.count})</option>)}
        </select>

        <div className="flex gap-3 mb-3">
          <div className="flex-1">
            <label className="block text-xs text-muted mb-1">App</label>
            <select className="input w-full" value={app}
                    onChange={(e) => { setApp(e.target.value); setToVersion('') }}>
              <option value="">— pick —</option>
              {apps.map((a) => <option key={a} value={a}>{a}</option>)}
              {group && apps.length === 0 && <option value="" disabled>-- no app matches this group's abi --</option>}
            </select>
          </div>
          <div className="flex-1">
            <label className="block text-xs text-muted mb-1">Target version</label>
            <select className="input w-full" value={toVersion} disabled={!app}
                    onChange={(e) => setToVersion(e.target.value)}>
              <option value="">— pick —</option>
              {versions.map((v) => <option key={v} value={v}>{v}</option>)}
            </select>
          </div>
        </div>

        {toVersion && (
          <p className="text-[11px] mb-3">
            <span className="text-muted">{fromVersion || 'installed'}</span>
            <span className="mx-1">{direction === 'downgrade' ? '↓' : '→'}</span>
            <span className="text-accent">{toVersion}</span>
            <span className={`ml-2 badge ${direction === 'downgrade'
              ? 'bg-amber-500/15 text-amber-300' : 'bg-emerald-500/15 text-emerald-300'}`}>{direction || 'upgrade'}</span>
          </p>
        )}

        <div className="flex gap-4 mb-3">
          <div>
            <label className="block text-xs text-muted mb-1">Phases (sub-groups)</label>
            <input type="number" min={1} max={8} className="input w-20" value={phases}
                   onChange={(e) => setPhases(e.target.value)} />
          </div>
          <div>
            <label className="block text-xs text-muted mb-1">Mode</label>
            <select className="input" value={when} onChange={(e) => setWhen(e.target.value)}>
              <option value="now">Now (launch phase 1)</option>
              <option value="scheduled">Scheduled (plan only)</option>
            </select>
          </div>
        </div>
        <p className="text-[11px] text-muted mb-3">
          The group is split into {phases} sequential sub-groups. Phase 1 deploys
          {when === 'now' ? ' immediately' : ' on your first Advance'}; you gate each
          subsequent phase. The rollout is saved by name — it survives a reload.
        </p>
        {gSilent.length > 0 && (
          <div className="rounded border border-amber-500/40 bg-amber-500/10 text-amber-200 text-xs p-2 mb-3"
               data-testid="phased-silent-warning">
            {gSilent.length} of {gDevices.length} devices of this group {gSilent.length === 1 ? 'has' : 'have'} not
            asked the server today ({gSilent.map((d) => `${deviceName(d)}, ${lastAsked(d).text}`).join('; ')}):
            the phase {gSilent.length === 1 ? 'it is' : 'they are'} in waits for {gSilent.length === 1 ? 'it' : 'them'}.
          </div>
        )}
        {err && <div className="text-xs text-red-400 mb-2">{err}</div>}
        <button className="btn w-full" disabled={busy} onClick={create}>
          {busy ? 'creating…' : 'Create Rollout'}
        </button>
      </div>
    </Overlay>
  )
}

// The device's base runtime vs what the artifact needs (mirrors the GS gate, G3): a hint only —
// the GS refuses the mismatch itself (422) and the dialog shows its answer.
function runtimeMismatch(art, baseVersion) {
  const r = art?.requirement
  if (!r) return null
  const need = r.runtime || `${r.abi} runtime`
  if (!baseVersion) return `no base runtime recorded; needs ${need}`
  const i = baseVersion.indexOf('-')
  const ver = i < 0 ? baseVersion : baseVersion.slice(0, i)
  const abi = i < 0 ? '' : baseVersion.slice(i + 1)
  const mm = (v) => (v || '').split('.').slice(0, 2).join('.')
  if (r.abi && abi !== r.abi) return `needs ${need}`
  if (r.version && mm(ver) !== mm(r.version)) return `needs ${need}`
  return null
}

// New Rollout — ONE Mender artifact to one or more devices (one device = a HIL iteration). The
// operator never opens the Mender UI: the artifact list, the device pick and the outcome live here.
function AppRolloutDialog({ onClose, onCreated }) {
  const { data: artData, error: artErr } = usePoll(() => api.menderArtifacts(), [], 60000)
  const { data: fleet } = usePoll(() => api.fleet(), [], 60000)
  const arts = (artData?.artifacts || []).filter((a) => !a.together)     // those go from Vehicles
  // Mender devices only (an opkg/colony-only rig has no Mender client), accepted ones
  const devices = (fleet || []).filter((d) => d.mender_id && d.auth_status === 'accepted')
  const [artifact, setArtifact] = useState('')
  const [picked, setPicked] = useState([])
  const [ack, setAck] = useState(false)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState(null)
  const art = arts.find((a) => a.name === artifact)
  const unsigned = art && !art.signed

  const toggle = (id) => setPicked((p) => (p.includes(id) ? p.filter((x) => x !== id) : [...p, id]))
  // accepted says that its key was let in once, not that the device still asks: a ticked silent one is named
  const silent = devices.filter((d) => picked.includes(d.mender_id) && lastAsked(d).silent)
  const create = async () => {
    if (!artifact) { setErr('pick an artifact'); return }
    if (picked.length === 0) { setErr('pick at least one target device'); return }
    if (unsigned && !ack) { setErr('this artifact is unsigned: confirm first'); return }
    setBusy(true); setErr(null)
    try { onCreated(await api.createAppRollout(artifact, picked)) } catch (e) { setErr(e.message) }
    setBusy(false)
  }
  return (
    <Overlay onClose={onClose}>
      <div className="card w-[36rem] p-4" onClick={(e) => e.stopPropagation()} data-testid="app-rollout">
        <div className="flex items-center mb-3">
          <h3 className="font-semibold">New Rollout</h3>
          <button className="btn-ghost ml-auto" onClick={onClose}>Close</button>
        </div>

        <label className="block text-xs text-muted mb-1">Artifact (Mender)</label>
        <select className="input w-full mb-2" name="artifact" value={artifact}
                onChange={(e) => { setArtifact(e.target.value); setAck(false); setErr(null) }}>
          <option value="">{artErr ? `artifacts: ${artErr}` : '— pick —'}</option>
          {arts.map((a) => (
            <option key={a.id || a.name} value={a.name}>
              {a.name}{a.kind ? ` · ${a.kind}` : ''}{a.signed ? '' : ' · UNSIGNED'}
            </option>
          ))}
        </select>
        {art && (
          <div className="text-[11px] text-muted mb-3 flex flex-wrap items-center gap-2" data-testid="ro-artifact-info">
            <SignedBadge signed={art.signed} />
            <span>for {(art.device_types || []).join(', ')}</span>
            {requirementText(art) && <span>needs <span className="font-mono text-violet-300">{requirementText(art)}</span></span>}
          </div>
        )}
        {unsigned && (
          <div className="rounded border border-red-500/40 bg-red-500/10 text-red-200 text-xs p-2 mb-3"
               data-testid="unsigned-warning">
            <b>{art.name} is NOT signed.</b> A rig with an artifact verify key (every rig the GS
            provisions) refuses it at download: the rollout will end in failure.
            <label className="flex items-center gap-2 mt-1.5">
              <input type="checkbox" name="ack-unsigned" checked={ack} onChange={(e) => setAck(e.target.checked)} />
              roll it out anyway
            </label>
          </div>
        )}

        <label className="block text-xs text-muted mb-1">Target devices (Mender, accepted)</label>
        <div className="rounded border border-edge max-h-48 overflow-auto mb-3 divide-y divide-edge/40">
          {fleet && devices.length === 0 && <div className="p-2 text-xs text-muted">no accepted Mender device</div>}
          {devices.map((d) => {
            const mm = art ? runtimeMismatch(art, d.base_version) : null
            const older = olderThanHas(artifact, d.artifact) === true
            return (
              <label key={d.mender_id} className="flex items-center gap-2 px-2 py-1.5 text-sm cursor-pointer"
                     data-testid={`ro-dev-${d.name}`}>
                <input type="checkbox" checked={picked.includes(d.mender_id)} onChange={() => toggle(d.mender_id)} />
                <span className="font-medium font-mono whitespace-nowrap">{deviceLabel(d)}</span>
                <span className="text-xs text-muted font-mono">
                  has {d.artifact || '—'} · base {d.base_version || '—'}
                </span>
                <LastAsked d={d} />
                {d.com && d.com.state !== 'unknown' && <ComBadge com={d.com} />}
                {older && <span className={`${mm ? '' : 'ml-auto '}badge bg-amber-500/15 text-amber-300`}
                                data-testid={`ro-older-${d.name}`}>older than what the board has</span>}
                {mm && <span className={`${older ? '' : 'ml-auto '}badge bg-amber-500/15 text-amber-300`}
                             data-testid={`ro-mismatch-${d.name}`}>{mm}</span>}
              </label>
            )
          })}
        </div>
        <p className="text-[11px] text-muted mb-3">
          One device is a HIL iteration. The GS refuses a device whose base runtime the artifact
          does not run on; the device commits only when the app's processes stay up, else it rolls back.
        </p>
        {silent.length > 0 && (
          <div className="rounded border border-amber-500/40 bg-amber-500/10 text-amber-200 text-xs p-2 mb-3"
               data-testid="ro-silent-warning">
            {silent.map((d) => `${deviceName(d)} (${lastAsked(d).text})`).join(', ')}{' '}
            {silent.length === 1 ? 'has' : 'have'} not asked the server today: the rollout waits
            for {silent.length === 1 ? 'it' : 'them'} until {silent.length === 1 ? 'it asks' : 'they ask'} again
            or you end it.
          </div>
        )}
        {err && <div className="text-xs text-red-400 mb-2" data-testid="ro-error">{err}</div>}
        <button className="btn w-full" disabled={busy || (unsigned && !ack)} onClick={create} data-testid="ro-create">
          {busy ? 'creating…' : unsigned ? 'Create Rollout (unsigned)' : 'Create Rollout'}
        </button>
      </div>
    </Overlay>
  )
}

// Phase-plan tracker — the active NAMED rollout's sub-groups + Advance/Abort.
// State lives on the server (S3) keyed by name; Advance re-reads it there.
function PhasePlan({ rollout, onClose }) {
  const [doc, setDoc] = useState(rollout)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState(null)
  const phases = doc.phases || []
  const next = phases.find((p) => p.status === 'queued')
  const advance = async () => {
    if (!next) return
    setBusy(true); setErr(null)
    try {
      await api.advanceRollout(doc.name)
      const fresh = await api.getRollout(doc.name)
      setDoc(fresh)
    } catch (e) { setErr(e.message) }
    setBusy(false)
  }
  const abort = async () => {
    setBusy(true); setErr(null)
    try {
      await api.abortRollout(doc.name)
      const fresh = await api.getRollout(doc.name)
      setDoc(fresh)
    } catch (e) { setErr(e.message) }
    setBusy(false)
  }
  const tgt = doc.target?.group || doc.target?.fleet || ''
  return (
    <div className="card p-3 mb-3 border border-accent/40">
      <div className="flex items-center mb-2">
        <span className="font-semibold text-sm">{doc.name}</span>
        <span className="text-xs text-muted ml-2">
          {doc.app} {doc.from_version || '·'} {doc.direction === 'downgrade' ? '↓' : '→'} {doc.to_version} · {tgt}
        </span>
        <span className={`ml-2 badge ${doc.status === 'aborted' ? 'bg-red-500/15 text-red-300'
          : doc.status === 'completed' ? 'bg-emerald-500/15 text-emerald-300' : 'bg-sky-500/15 text-sky-300'}`}>
          {doc.status}
        </span>
        <button className="btn-ghost ml-auto text-xs" onClick={onClose}>Dismiss</button>
      </div>
      <div className="flex gap-2 flex-wrap mb-2">
        {phases.map((p) => (
          <div key={p.phase} className={`px-2 py-1 rounded text-xs border ${
            p.status === 'queued' ? 'border-edge text-muted'
            : p.status === 'aborted' ? 'border-red-500/40 text-red-300 bg-red-500/10'
            : 'border-accent/50 text-accent bg-accent/10'}`}>
            phase {p.phase} · {p.count} dev · {p.status}
          </div>
        ))}
      </div>

      {/* SW patch-compare: each targeted board's installed version vs the
          rollout's to_version — which are at target (green) vs behind (amber). */}
      {(doc.sw || []).length > 0 && (
        <div className="mb-2">
          <div className="text-xs text-muted mb-1">SW per machine (installed → target {doc.to_version})</div>
          <div className="flex flex-col gap-0.5">
            {doc.sw.map((r) => (
              <div key={r.machine} className="flex items-center gap-2 text-xs">
                <span className="font-medium w-24">{r.machine}</span>
                <span className="text-muted">{r.current || '—'}</span>
                <span className="mx-1">→</span>
                <span>{r.target || '—'}</span>
                <span className={`badge ${r.at_target
                  ? 'bg-emerald-500/15 text-emerald-300' : 'bg-amber-500/15 text-amber-300'}`}>
                  {r.at_target ? 'at target' : 'behind'}
                </span>
                {r.state && <span className="text-muted">{r.state}</span>}
              </div>
            ))}
          </div>
        </div>
      )}
      {err && <div className="text-xs text-red-400 mb-1">{err}</div>}
      <div className="flex gap-2">
        {next && doc.status !== 'aborted'
          ? <button className="btn" disabled={busy} onClick={advance}>
              {busy ? '…' : `Advance → phase ${next.phase} (${next.count} device${next.count > 1 ? 's' : ''})`}
            </button>
          : <span className="text-xs text-ok">{doc.status === 'aborted' ? 'aborted' : 'all phases launched'}</span>}
        {doc.status !== 'aborted' && doc.status !== 'completed' &&
          <button className="btn-ghost text-xs" style={{ color: '#E57373' }} disabled={busy} onClick={abort}>Abort</button>}
      </div>
    </div>
  )
}

export function Rollouts() {
  const { data, loading, refresh } = usePoll(() => api.deployments(), [], 6000)
  // the persisted named rollouts (S3) — the durable entities, restored on reload.
  const named = usePoll(() => api.listRollouts(), [], 8000), { data: rdata, refresh: refreshRollouts } = named
  const [sel, setSel] = useState(null)
  const [showNew, setShowNew] = useState(false)
  const [showPhased, setShowPhased] = useState(false)
  const [active, setActive] = useState(null)   // the in-progress phase plan
  const [busyAbort, setBusyAbort] = useState(null)
  const deps = (data?.deployments || []).filter((d) => d.authority !== 'base')  // app rollouts
  const depDevices = useDeploymentDevices(deps)
  const rollouts = rdata?.rollouts || []

  const abort = async (id) => {
    setBusyAbort(id)
    try { await api.abort(id); refresh() } catch (e) { alert(`abort: ${e.message}`) }
    setBusyAbort(null)
  }
  return (
    <div className="pane h-full">
      <div className="pane-head">
        Rollouts
        <span className="text-muted font-normal text-xs ml-2">{deps.length}</span>
        <span className="ml-auto flex gap-1">
          <button className="btn-ghost text-xs" onClick={() => setShowPhased(true)}
                  title="a named, phased upgrade of a group to a published app SWP">Phased rollout</button>
          <button className="btn" data-testid="new-rollout-btn" onClick={() => setShowNew(true)}>New Rollout</button>
        </span>
      </div>
      <div className="flex-1 overflow-auto p-3">
        {active && <PhasePlan rollout={active} onClose={() => { setActive(null); refreshRollouts() }} />}

        {emptyWhy(named) && <div className="mb-2 text-xs">Named rollouts: <Empty of={named} /></div>}
        {/* Named, persisted rollouts (durable across reload) */}
        {rollouts.length > 0 && (
          <div className="mb-4">
            <div className="text-xs text-muted mb-1">Named rollouts</div>
            <div className="flex flex-col gap-1">
              {rollouts.map((r) => (
                <div key={r.name} className="flex items-center gap-2 text-sm card px-3 py-1.5">
                  <span className="font-medium">{r.name}</span>
                  <span className="text-xs text-muted">
                    {r.app} {r.from_version || '·'} {r.direction === 'downgrade' ? '↓' : '→'} {r.to_version}
                  </span>
                  <span className={`badge ${r.status === 'aborted' ? 'bg-red-500/15 text-red-300'
                    : r.status === 'completed' ? 'bg-emerald-500/15 text-emerald-300' : 'bg-sky-500/15 text-sky-300'}`}>
                    {r.status}
                  </span>
                  <button className="btn-ghost text-xs ml-auto" onClick={() => setActive(r)}>Manage</button>
                </div>
              ))}
            </div>
          </div>
        )}

        <table className="w-full">
          <thead className="sticky top-0 bg-sidebar/60">
            <tr><th className="th">Name</th><th className="th">Artifact</th><th className="th">Status</th><th className="th">Progress</th><th className="th text-right">ACT</th></tr>
          </thead>
          <tbody className="divide-y divide-edge/40">
            {loading && <tr><td className="cell text-muted" colSpan={5}>loading…</td></tr>}
            {deps.map((d) => {
              const done = ['finished', 'aborted'].includes(d.status)
              return (
                <tr key={d.id} data-testid={`dep-${d.id}`}
                    onClick={() => setSel(sel === d.id ? null : d.id)}
                    className={`cursor-pointer hover:bg-edge/20 ${sel === d.id ? 'row-sel' : ''}`}>
                  <td className="cell text-sm">{d.name}</td>
                  <td className="cell"><span className="badge bg-slate-500/15 text-slate-300">{d.artifact_name}</span></td>
                  <td className="cell text-xs" title={`deployment: ${d.status}`}>
                    {deviceOutcome(depDevices[d.id], reachedNobody(d) ? 'ended: no device was given it' : d.status)}</td>
                  <td className="cell">{bar(d.statistics?.status || d.statistics)}</td>
                  <td className="cell text-right whitespace-nowrap" onClick={(e) => e.stopPropagation()}>
                    <button className="icon-btn" title={done ? 'finished' : 'abort'}
                            disabled={done || busyAbort === d.id}
                            style={{ color: done ? '#5a6b7d' : '#E57373' }}
                            onClick={() => !done && abort(d.id)}>⊘</button>
                  </td>
                </tr>
              )
            })}
            {deps.length === 0 && <tr><td className="cell text-muted" colSpan={5}>no rollouts</td></tr>}
          </tbody>
        </table>
      </div>
      {sel && <Rollout key={sel} depId={sel} onClose={() => setSel(null)} />}
      {showPhased && <NewRolloutDialog onClose={() => setShowPhased(false)}
        onCreated={(r) => { setShowPhased(false); setActive(r); refresh(); refreshRollouts() }} />}
      {showNew && <AppRolloutDialog onClose={() => setShowNew(false)}
        onCreated={(r) => { setShowNew(false); setSel(r.id); refresh() }} />}
    </div>
  )
}
