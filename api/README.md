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
`GS_PKI_PATH` and `THEIA_S3_ENDPOINT`; the install document writes that file.

```sh
docker compose up -d --build  # gs-s3 + gs-api + colony-api + gs-web
# UI on http://<GS_BIND>:8088  (GS_BIND defaults to 127.0.0.1)
```

`gs-api` holds the Mender token + the S3 credentials; the browser never sees them
(it talks to `gs-web`, which proxies `/api` to `gs-api` and adds the API key).
`gs-api` publishes no port on the host, and every route except `GET /api/health`
answers `401` without the `X-GS-Key` header.

## Extending (monitoring + goodies)

The backend is the home for the goodies. Add a router under `api/gs_api/routers/`,
include it in `app.py`, and add a view under `web/src/views/`. Natural next panels:
per-device Theia health/trace streams (com gRPC over the VPN), a fleet health
rollup, config/params drift, a campaign planner (phased rollout over the Mender
deployment API). The device inventory already carries `theia_health` /
`theia_sm_state` / `theia_ucm_version` slots for the rig to report into.
