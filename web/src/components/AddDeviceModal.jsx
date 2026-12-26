import React, { useEffect, useState } from 'react'
import { Overlay } from './Overlay'
import { api } from '../api'

// Add device — the page SHOWS the station's command; it provisions nothing itself (security model, work item
// G4a: provisioning is a station's deed). A board gets its certificate of the fleet only for a run that a
// STATION signed for it, with the station's key on the station's machine; a person's certificate at this page
// buys none. So this panel only composes `tools/station.py provision ...` from the fields below for whoever
// stands at the station, and shows the Ground Station's ssh key that the board must accept first. The run
// itself then shows here as before (Fleet, the Run drawer: a person follows it).
// The device NAME is the identity (Mender id, certificate CN, VPN host name).

const NAME_RE = /^[a-z0-9][a-z0-9-]{0,62}$/
const USER_RE = /^[a-z_][a-z0-9_-]{0,31}$/
const IPV4_RE = /^(25[0-5]|2[0-4]\d|1?\d?\d)(\.(25[0-5]|2[0-4]\d|1?\d?\d)){3}$/
const HOST_RE = /^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$/
const IFACE_RE = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,14}$/

function CopyBox({ text, testid, tall }) {
  const [done, setDone] = useState(false)
  const copy = async () => {
    try { await navigator.clipboard.writeText(text); setDone(true); setTimeout(() => setDone(false), 1500) }
    catch { /* no clipboard (http): the text is selectable */ }
  }
  return (
    <div className="flex gap-2 items-start">
      <textarea readOnly className={`input text-[10px] ${tall ? 'h-20' : 'h-14'} font-mono flex-1`} value={text}
                data-testid={testid} onFocus={(e) => e.target.select()} />
      <button className="btn-ghost text-xs" onClick={copy}>{done ? 'copied' : 'copy'}</button>
    </div>
  )
}

// The command for the station, or why it cannot be written yet. Every value is checked against the same shape
// the Ground Station checks, so what is shown can be pasted as it is (no quoting is needed for any of them).
export function stationCommand({ name, address, user, role, several, number, vehicle, link }, origin) {
  if (!NAME_RE.test(name)) return { error: 'name: lower-case letters, digits and -, starting with a letter or digit (max 63); it becomes the device identity' }
  const a = address.trim()
  if (!(IPV4_RE.test(a) || (HOST_RE.test(a) && !/^[\d.]+$/.test(a)))) return { error: 'address: an IPv4 address or a host name' }
  if (!USER_RE.test(user)) return { error: 'ssh user: lower-case letters, digits, _ and - (max 32)' }
  const words = [`GS=${origin}`, 'tools/station.py', 'provision', name, a, '--worker', '"$USER"', '--user', user]
  if (several) {
    if (!/^\d{1,2}$/.test(number) || Number(number) > 63) return { error: 'number: 0 to 63' }
    if (!/^\d{1,4}$/.test(vehicle) || Number(vehicle) < 1) return { error: 'vehicle: a number from 1 to 9999, the same for all its boards' }
    if (!IFACE_RE.test(link.trim())) return { error: "link: the board's network interface to the other boards, e.g. eth0" }
    words.push('--vehicle', String(Number(vehicle)), '--number', String(Number(number)), '--link', link.trim())
  } else {
    words.push('--role', role === 'zonal' ? 'zonal' : 'master')
  }
  return { command: words.join(' ') }
}

function OurKey() {
  const [key, setKey] = useState('')
  const [err, setErr] = useState(null)
  useEffect(() => {
    api.ourPubkey().then((d) => setKey((d?.pubkey || '').trim())).catch((e) => setErr(e.message))
  }, [])
  if (err) return <div className="text-amber-300 text-xs">the Ground Station's ssh key could not be read: {err}</div>
  if (!key) return <div className="text-muted text-xs">loading the Ground Station's ssh key…</div>
  return <CopyBox text={key} testid="gs-pubkey" />
}

export function AddDeviceModal({ onClose }) {
  const [name, setName] = useState('')
  const [address, setAddress] = useState('')
  const [user, setUser] = useState('debian')
  const [role, setRole] = useState('master')
  const [several, setSeveral] = useState(false)  // one of several boards of a vehicle
  const [number, setNumber] = useState('0')
  const [vehicle, setVehicle] = useState('')
  const [link, setLink] = useState('eth0')

  const origin = typeof window !== 'undefined' ? window.location.origin : 'https://<this page>'
  const out = stationCommand({ name, address, user, role, several, number, vehicle, link }, origin)

  const field = (label, el, hint) => (
    <div className="flex items-start gap-2">
      <label className="w-24 text-right text-xs text-muted pt-2">{label}</label>
      <div className="flex-1">{el}{hint && <div className="text-[10px] text-slate-500 mt-0.5">{hint}</div>}</div>
    </div>
  )

  return (
    <Overlay onClose={onClose}>
      <div className="card w-[36rem] p-5" data-testid="add-device" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center mb-3">
          <h3 className="font-medium text-center flex-1" style={{ color: '#4A90E2' }}>Add device</h3>
          <button className="text-slate-400 hover:text-slate-200 -mt-3 -mr-1" onClick={onClose}>✕</button>
        </div>
        <div className="text-xs text-slate-300 mb-3">
          A board is provisioned by a <b>station</b> of the fleet: the run it signs for the board is what buys the
          board its certificate, and nothing at this page does. Fill in the board, then run the command at the
          station; the run shows here as it goes.
        </div>
        <div className="space-y-3">
          {field('Name', <input className="input w-full text-sm font-mono" placeholder="ai64-2" name="name"
                                value={name} onChange={(e) => setName(e.target.value.toLowerCase())} autoFocus />,
                 'the device identity: Mender id, certificate name, VPN host name')}
          {field('Address', <input className="input w-full text-sm font-mono" placeholder="192.0.2.22" name="address"
                                   value={address} onChange={(e) => setAddress(e.target.value)} />,
                 'IPv4 address or host name the Ground Station can ssh to')}
          {field('SSH user', <input className="input w-full text-sm font-mono" name="user"
                                    value={user} onChange={(e) => setUser(e.target.value)} />)}
          {field('', (
            <label className="flex items-center gap-2 text-xs text-slate-300 pt-1">
              <input type="checkbox" name="several" checked={several} onChange={(e) => setSeveral(e.target.checked)} />
              one of several boards of a vehicle
            </label>
          ))}
          {several && field('Vehicle', <input className="input w-full text-sm font-mono" name="vehicle" placeholder="4801"
                                              value={vehicle} onChange={(e) => setVehicle(e.target.value.trim())} />,
                            'a number from 1 to 9999: the same for all boards of this vehicle, different from every other vehicle')}
          {several && field('Number', <input className="input w-full text-sm font-mono" name="number" value={number}
                                             onChange={(e) => setNumber(e.target.value.trim())} />,
                            "the board's number in it: 0 is the master, with the vehicle's shared store; the others are 1, 2, …")}
          {several && field('Link', <input className="input w-full text-sm font-mono" name="link" value={link}
                                           onChange={(e) => setLink(e.target.value)} />,
                            'the network interface that leads to the other boards')}
          {!several && field('Role', (
            <select className="input w-full text-sm" name="role" value={role} onChange={(e) => setRole(e.target.value)}>
              <option value="master">master</option>
              <option value="zonal">zonal</option>
            </select>
          ))}
        </div>
        <div className="mt-4 space-y-2 text-xs">
          <div className="text-slate-300">1. The board accepts the Ground Station's ssh key (in <span className="font-mono">~{user}/.ssh/authorized_keys</span>):</div>
          <OurKey />
          <div className="text-slate-300">2. At the station (its certificate and key in <span className="font-mono">~/.config/theia-fleet</span>):</div>
          {out.error
            ? <div className="text-red-400" data-testid="station-command-why">{out.error}</div>
            : <CopyBox text={out.command} testid="station-command" tall />}
        </div>
        <div className="flex justify-end gap-2 mt-4">
          <button className="btn-ghost" onClick={onClose}>Close</button>
        </div>
        <div className="text-[10px] text-slate-500 mt-2">
          The Ground Station checks ssh (8 s) when the station asks, then provisions the board and accepts it in Mender.
          A station is made once by the fleet owner at the host (see the guide, docs/INSTALL-FLEET-HOST.md).
        </div>
      </div>
    </Overlay>
  )
}
