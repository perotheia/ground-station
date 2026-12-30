"""FastAPI app factory — the GS operator backend.

Mounts the routers (devices, deployments, planes) + a health probe. CORS is open
by default (dev); pin GS_CORS_ORIGINS in prod. The web UI is served separately
(gs-web / nginx) and proxies /api here.
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from . import __version__
from .routers import artifacts, assetdeeds, assets, deployments, devices, planes, rigs, ucm, vehicles
from .settings import settings


def _make_buckets(tries: int = 60, wait: float = 5.0) -> None:
    """A new store has no buckets: make them, as soon as it answers. What stays wrong is said by each catalog."""
    import logging
    import time

    from . import clients
    log = logging.getLogger("uvicorn.error")
    for _ in range(tries):
        try:
            new = clients.plane_client(settings()).make_buckets()
            if new:
                log.info("made the buckets %s", ", ".join(new))
            return
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(wait)
    log.warning("the store's buckets could not be made: %s", last)


def _say_vault_state() -> None:
    """At every start: what the signer says the fleet owner has to do (a fleet's keys in two places, a CA
    certificate from before). The signer may come up after the API; nothing here changes anything."""
    import logging
    import time
    from . import vault_client
    log = logging.getLogger("uvicorn.error")
    for _ in range(12):
        try:
            for n in vault_client.notices():
                log.warning("%s", n)
            return
        except Exception:  # noqa: BLE001  (not up yet)
            time.sleep(5)
    log.warning("%s: the fleets' state could not be read at this start", vault_client.DOWN)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # resume the followers of the provisioning runs this GS started (Mender auto-accept after a restart)
    import threading
    threading.Thread(target=rigs.resume_followers, daemon=True, name="resume-followers").start()
    threading.Thread(target=_make_buckets, daemon=True, name="make-buckets").start()
    threading.Thread(target=_say_vault_state, daemon=True, name="vault-state").start()
    # a unit the fleet owner revoked is rejected at the update server (gs_api/revoked.py)
    from . import revoked
    threading.Thread(target=revoked.follow, daemon=True, name="revoked-units").start()
    yield


def create_app() -> FastAPI:
    s = settings()
    from fastapi import Depends
    from . import fleetbind
    app = FastAPI(
        lifespan=_lifespan,
        dependencies=[Depends(fleetbind.who)],      # before every route: for whom this call is (bound to the fleet)
        title="Theia Ground Station",
        version=__version__,
        description="Fleet operator backend — Mender OTA control + the Theia "
                    "runtime/app vendoring planes.",
    )
    if not s.api_key:
        raise RuntimeError("GS_API_KEY is not set: the ground station controls fleet deployments and refuses "
                           "to start without an API key")

    # EVERY /api route needs the key (reads too), but two: the health probe, and the route where colony's
    # play asks a board's certificate. That one proves itself by the STATION's signed run it carries, as the
    # signer's routes do (the signer checks the run, the key would add nothing): so colony holds no API key.
    # By the page it is refused (routers/pki.py), and the page's block never sends a caller there.
    OPEN = {("GET", "/api/health"), ("POST", "/api/pki/board-certificate")}

    @app.middleware("http")
    async def _gate(request, call_next):
        from fastapi.responses import JSONResponse
        from .auth import key_ok
        if (request.method, request.url.path) not in OPEN and request.method != "OPTIONS" \
                and not key_ok(request.headers.get("x-gs-key")):
            return JSONResponse(status_code=401, content={"detail": "invalid or missing X-GS-Key"})
        request.state.fleet_refusal = note = {}
        response = await call_next(request)
        if note.get("refused") and response.status_code >= 400 and response.status_code != 403:
            # the route ended in an error after a call was refused as not this caller's (fleetbind.py): say that
            return JSONResponse(status_code=403, content={"detail": note["refused"]})
        return response

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[o.strip() for o in s.cors_origins.split(",") if o.strip()],
        allow_methods=["*"], allow_headers=["*"], allow_credentials=False,
    )

    @app.get("/api/health", tags=["meta"])
    def health() -> dict:
        return {"status": "ok", "service": "ground-station", "version": __version__}

    @app.get("/api/config", tags=["meta"])
    def config() -> dict:
        """Non-secret config the UI needs to render (server URL, bucket names)."""
        return {
            "mender_server": s.mender_server,
            "mender_flavor": s.mender_flavor,
            "runtime_bucket": s.s3_runtime_bucket,
            "swp_bucket": s.s3_swp_bucket,
            "token_set": bool(s.mender_token),
            "auth_required": bool(s.api_key),
        }

    app.include_router(devices.router)
    app.include_router(deployments.router)
    app.include_router(planes.router)
    app.include_router(ucm.router)
    app.include_router(vehicles.router)
    app.include_router(rigs.router)          # Add device / Deploy runtime / runs / ONE fleet list
    app.include_router(artifacts.router)     # the Mender artifacts a rollout can deploy
    app.include_router(assets.router)        # the depot: what cars are offered besides their software
    app.include_router(assetdeeds.router)    # the same, for a deed signed by who holds the role release
    from .routers import pki
    app.include_router(pki.router)
    return app


app = create_app()
