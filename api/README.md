# ground-station — fleet operator surface

The operator side of a Theia fleet: a **web UI + API** over the Mender GW (OTA
control), colony-api (base deployments) and the ground station's own **S3 planes**
in SeaweedFS (`gs-s3`). This is what an operator uses day-2 — see what's enrolled,
what's published, and roll an app version out to a fleet.

```
  browser ──▶ gs-web (nginx, the SPA)  ──/api─▶  gs-api (FastAPI)
                                                   ├─▶ Mender GW Management API
                                                   │     (devices, deployments, artifacts)
                                                   ├─▶ colony-api
                                                   │     (provision / orchestrate / cleanup)
                                                   └─▶ gs-s3 planes
                                                         theia-runtime/<ver>-<distro>/
                                                         theia-swp/user-software/<fleet>/<app>/<ver>/
```

## The views

The left rail of the UI (`web/src/App.jsx`): **Deployment** (the landing view),
**Fleet**, **Releases**, **Distributions**, **Rollouts**. The
[wiki](https://github.com/perotheia/ground-station/wiki) says what each is for
and walks through a deployment (Operator Guide).

## Run

Follow [docs/INSTALL-FLEET-HOST.md](../docs/INSTALL-FLEET-HOST.md). The Mender GW
must be up first (`mender/server/up.sh up`): it owns the docker network this
stack joins. `docker compose` refuses to start until `.env` sets `MENDER_TOKEN`
(a Mender PAT), `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `GS_API_KEY`, `COLONY_API_KEY`,
`GS_COM_AGGREGATOR`, `MENDER_CA_PATH`, `MENDER_GATEWAY_IP`, `SSH_KEY`,
`GS_VAULT_PATH`, `GS_WEB_TLS_PATH`, `GS_OWN_PATH` and `THEIA_S3_ENDPOINT`; the install document writes that file.

```sh
docker compose up -d --build gs-s3 gs-vault colony-api gs-api
docker compose exec gs-vault vaultctl fleet-new main --kind production   # once: the fleet, its CA and release key in the vault
docker compose exec gs-vault vaultctl web-cert main --ip <GS_BIND>    # the page's own certificate
docker compose up -d --build                                          # + gs-web
# UI on https://<GS_BIND>:8088  (GS_BIND defaults to 127.0.0.1), with an operator's certificate in the browser
```

`gs-api` holds the Mender token + the S3 credentials; the browser never sees them.
The ground station has two doors:

- **the people's door**, `gs-web` on `GS_BIND:8088`: TLS with a certificate of the fleet, and nothing passes,
  page or call, without a verified certificate of the fleet with the role `operator`
  (`web/nginx.conf.template`). After that proof it adds the API key itself; a key that a caller sends is
  dropped. It refuses to start on every interface.
- **the host's door**, `gs-api` on `127.0.0.1:8090` of the ground station's host: every route except
  `GET /api/health` answers `401` without the `X-GS-Key` header. The key is a secret of that host; it is for
  what acts at the host itself (the host tools, a run driven from the host). It buys no person's certificate.

`gs-api` holds no key of a fleet. The fleet CA and the release key live in the security vault, which only the
signer `gs-vault` mounts (folder `vault/`); `gs-api` carries requests to it (`gs_api/vault_client.py`). The
roles that are the ground station's own (`gs`, `station`), the page's certificate and a new fleet are made at
the host only, by `vaultctl` in the signer's container, and so is the list of people. A person's certificate
is not `gs-api`'s business at all: the person signs a request with the SSH key the fleet owner listed for them
and posts it to the page's one open place, which hands it to the signer (`tools/operator-cert.sh`).
A board's certificate is given for a run that a STATION of the fleet signed for that unit
(`POST /api/pki/board-certificate`, which colony's play calls with the run and no key; `tools/station.py`
signs the run). No key buys one; by the page nothing is signed.

## Extending (monitoring + goodies)

The backend is the home for the goodies. Add a router under `api/gs_api/routers/`,
include it in `app.py`, and add a view under `web/src/views/`. Natural next panels:
per-device Theia health/trace streams (com gRPC over the VPN), a fleet health
rollup, config/params drift, a campaign planner (phased rollout over the Mender
deployment API). The device inventory already carries `theia_health` /
`theia_sm_state` / `theia_ucm_version` slots for the rig to report into.
