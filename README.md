# ground-station — Theia fleet Operations & Monitoring

The **cloud ground station** for a Theia fleet: it augments a Mender OTA backend
with the operator-facing surface for **day-2 fleet operations** — enroll devices,
plan + push software campaigns, watch rollouts, and aggregate device health.

It is a **separate repo from `theia` by design**: deployment and fleet tooling are
*swappable adapters*, not part of the on-device product. ground-station speaks the
**Mender Management API** + a standalone `docker compose`; it never compiles or
checks out the Theia source. The only coupling to `theia` is the **`.mender`
artifact contract** — the tarball shape the on-device `theia-release` update module
consumes (a data contract, not a code dependency).

```
                         Cloud / operator
                              |
                       ground-station          <- THIS repo
                    +---------+----------+
                  Mender GW  fleet ops  enroll
                    |          |          |
                    +---- Mender Mgmt API + device pull ----+
                                                            v
   colony (provision/orchestrate)  --runtime from S3---->  fleet rigs (theia)
                                                            on-device: theia-update, UCM
```

The separation of concerns (the governing principle): **users / devices / packages
/ deployments** stay distinct — Mender already models this (useradm / deviceauth +
inventory / deployments + S3 / deployment CRUD), and ground-station's surface
preserves it. Device fleet *deployment* (provision/orchestrate) lives in the
sibling **`colony`** repo; this repo is *operations & monitoring*.

## Layout

| Dir | What | Origin |
| --- | --- | --- |
| `docker-compose.yml` | the ground station's services: `gs-s3` (SeaweedFS: the runtime / swp / roles / distributions / rollouts planes, and the depot's assets), `gs-api`, `gs-vault` (the signer), `colony-api`, `gs-web`, `gs-depot`; it joins the Mender server's network | NEW |
| `docker-compose.images.yml` | the released images by digest, for a station that does not build its own ([how](docs/INSTALL-FLEET-HOST.md#released-images)) | NEW |
| `api/` | `gs-api` — the FastAPI backend of the operator surface (devices, deployments, planes, rollouts, the fleet PKI signer, fleet VPN keys); see [api/README.md](api/README.md) | NEW |
| [`theia-depot`](https://github.com/perotheia/theia-depot) (a repository of its own) | `gs-depot`, the depot's door for cars: the plugins and maps that a fleet offers them; and `tools/asset.py`, which publishes one. Here is `gs-api`'s part, `/api/assets` | NEW |
| `web/` | `gs-web` — the operator UI (a React SPA served by nginx, which proxies `/api` to `gs-api`) | NEW |
| `tools/` | `s3-init.sh` (make missing buckets; gs-api does it at its start), `operator-cert.sh` (a listed person's own certificate, by their SSH key), `release-sign.py` (have an update signed with the fleet's release key, for a person with the role release), `swp-publish.sh` (build, have signed and upload an application SWP), `gs.py` (scriptable client of the GS API), `mender_check.py` (ask Mender directly whether a GS action landed) | NEW |
| `contrib/` | `mcp_gs.py` — an MCP server over the GS API; see [contrib/README.md](contrib/README.md) | NEW |
| `mender/server/` | Mender OSS server bring-up (`up.sh` clones + composes Mender at a pinned tag, with its own secrets and gateway certificate) | theia `deploy/mender/server/` |
| `mender/artifact/` | `build-artifact.sh` — pack a Theia release-dir into a `.mender` artifact | theia `deploy/mender/build-artifact.sh` |
| `fleet/` | `fleet.py` — Mender Management API client (upload / deploy / status / devices / release) | NEW |
| `enroll/` | `rig_enroll.py status`: what a rig holds of its enrolment, read over com gRPC; `tailscale_client.py`. A rig is enrolled by colony's provisioning, not from here | theia `tools/rig-enroll/` |
| `docs/` | [INSTALL-FLEET-HOST.md](docs/INSTALL-FLEET-HOST.md) (the setup), [two-plane-ota-ops.md](docs/two-plane-ota-ops.md) (the operator's command reference), design notes and dated records | NEW |

## Bring-up

Follow **[docs/INSTALL-FLEET-HOST.md](docs/INSTALL-FLEET-HOST.md)**: the Mender
server (`mender/server/up.sh`), the secrets and the `.env` without which
`docker-compose.yml` refuses to start, the ground station itself, the checks,
day-to-day use (publish a runtime, enroll a rig) and removal. Operating it from
the UI is described in the
[wiki](https://github.com/perotheia/ground-station/wiki) (Operator Guide).

A campaign from the command line, without the UI:

    fleet/fleet.py release <version> <release-dir> <device-group>
    #   build-artifact.sh packs the .mender, fleet.py uploads + deploys via the API

The device's on-device side (the `theia-release` and `theia-swp` Mender update
modules, which call `theia-update` of the runtime) lives in the **`theia` repo** and travels with
the S3 runtime manifest (colony installs it) — ground-station drives it remotely,
it does not contain it.

## The operator UX

The operator UX is `gs-web` over `gs-api`: six views (Deployment, Fleet,
Releases, Distributions, Rollouts, Vehicles; `web/src/App.jsx`). `fleet.py` remains the
command-line client of the Mender Management API and `tools/gs.py` the scriptable
client of the GS API. The design it was built from is kept in `docs/design/`.

### Vehicles: an update that all boards keep or none

A vehicle is several boards. A package made for several boards at once (`theia release-swp … --together`) is laid
by a board only while an update is open for it on the vehicle, and all boards keep it or all go back. Mender brings
the packages, one deployment for each board; UCM on the vehicle's first board lets all commit or takes all back.
The ground station opens the update with UCM first and makes the deployments after it.

| call | what it does |
|---|---|
| `GET /api/vehicles` | the vehicles of the fleet and their boards |
| `GET /api/vehicles/{vid}/update` | the vehicle's last update: UCM's own record, a row for each board, and Mender's word beside it, so that a board that cannot reach the vehicle's store is still seen |
| `POST /api/vehicles/{vid}/update` | start one: a `name` and, for each board, its `device` and its `artifact`. Everything is checked first (each board is the vehicle's, the package is one made with `--together`, its device type and runtime fit); then UCM opens its record or says why not; then a deployment for each board that does not run its release yet. If one of them cannot be made, UCM is told to go back and nothing stays |
| `POST /api/vehicles/{vid}/go` | the person's word to keep it, where UCM is set to wait for it (`name`, `try_nr`) |
| `POST /api/vehicles/{vid}/back` | take it back, at any time before `go`. After `go` the way back is a new update with the former release |

The three calls that change something need the API key. A package made without `--together` is refused here, and
one made with it is refused on the Rollouts page: there each board would keep it alone. The operator's walk through
the Vehicles page is in the wiki (Operator Guide, section 9); what a board does with such a package is in the
`theia` repository, `platform/runtime/ota/README.md`.
