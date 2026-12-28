"""com_client — GS's gRPC client to a rig's com at <rig>:7700: UcmView (updates of several boards, what a board's update
wrote) and SupervisorView.ListMachines.

The stubs are compiled from gs_api/proto/*.proto AT IMPORT (via grpcio-tools): no generated code in the repo. TLS
mirrors com's opt-in.
"""
from __future__ import annotations

import importlib
import os
import sys
import tempfile
from pathlib import Path

_PROTO = Path(__file__).resolve().parent / "proto" / "ucm_view.proto"
_SV_PROTO = Path(__file__).resolve().parent / "proto" / "supervisor_view.proto"
_pb = None
_pbg = None
_svpb = None
_svpbg = None


def _ensure_stubs():
    """Compile ucm_view.proto → _pb2 / _pb2_grpc once, into a temp dir on sys.path."""
    global _pb, _pbg
    if _pb is not None:
        return
    from grpc_tools import protoc  # noqa: PLC0415
    outdir = Path(tempfile.gettempdir()) / "gs_ucm_stubs"
    outdir.mkdir(exist_ok=True)
    rc = protoc.main([
        "protoc",
        f"-I{_PROTO.parent}",
        f"--python_out={outdir}",
        f"--grpc_python_out={outdir}",
        str(_PROTO),
    ])
    if rc != 0:
        raise RuntimeError("protoc failed compiling ucm_view.proto")
    if str(outdir) not in sys.path:
        sys.path.insert(0, str(outdir))
    _pb = importlib.import_module("ucm_view_pb2")
    _pbg = importlib.import_module("ucm_view_pb2_grpc")


def _ensure_sv_stubs():
    """Compile supervisor_view.proto → the ListMachines stub (the Connect com-half)."""
    global _svpb, _svpbg
    if _svpb is not None:
        return
    from grpc_tools import protoc  # noqa: PLC0415
    outdir = Path(tempfile.gettempdir()) / "gs_sv_stubs"
    outdir.mkdir(exist_ok=True)
    rc = protoc.main([
        "protoc",
        f"-I{_SV_PROTO.parent}",
        f"--python_out={outdir}",
        f"--grpc_python_out={outdir}",
        str(_SV_PROTO),
    ])
    if rc != 0:
        raise RuntimeError("protoc failed compiling supervisor_view.proto")
    if str(outdir) not in sys.path:
        sys.path.insert(0, str(outdir))
    _svpb = importlib.import_module("supervisor_view_pb2")
    _svpbg = importlib.import_module("supervisor_view_pb2_grpc")


def list_machines(target: str, timeout: float = 6.0) -> list[dict]:
    """The Observability cluster as com sees it (ListMachines on the aggregator at
    <target>:7700). Each {instance, name, present}. The Connect com-half is
    observational: a board joins by self-publishing over TIPC topology — GS just
    confirms it shows up `present=true`. Raises on an unreachable aggregator."""
    _ensure_sv_stubs()
    with _channel(target) as ch:
        stub = _svpbg.SupervisorViewStub(ch)
        rep = stub.ListMachines(_svpb.ListMachinesCall(), timeout=timeout)
        return [{"instance": m.instance, "name": m.name, "present": m.present,
                 # the LIVE base version reported by the supervisor (stateless) —
                 # empty until a runtime with release_version is deployed.
                 "release_version": (m.info.release_version
                                     if m.HasField("info") else "") or "",
                 "machine_name": (m.info.machine_name if m.HasField("info") else "") or ""}
                for m in rep.machines]



def _channel(target: str):
    """A channel to a rig's com. DEFAULT = mutual TLS with the fleet PKI: the rig's certificate must chain to
    the fleet CA and carry the fleet rig name; the GS presents its own client certificate (CN fleet-gs).
    Plaintext only with GS_COM_INSECURE=1 (a debug rig started with THEIA_COM_INSECURE=1): never by default,
    never as a fallback."""
    import grpc  # noqa: PLC0415
    if os.environ.get("GS_COM_INSECURE", "0") == "1":
        return grpc.insecure_channel(target)
    return _tls_channel(target)


def _tls_channel(target: str):
    """The (mutual) TLS channel, never plaintext: the fleet PKI identity, else THEIA_COM_TLS_CA; raises when
    neither is configured."""
    import grpc  # noqa: PLC0415
    if os.environ.get("GS_OWN_DIR"):
        from .routers.pki import FLEET_DNS, gs_client_identity  # noqa: PLC0415
        ca, key, cert = gs_client_identity()
        creds = grpc.ssl_channel_credentials(root_certificates=ca, private_key=key, certificate_chain=cert)
        return grpc.secure_channel(target, creds,
                                   options=(("grpc.ssl_target_name_override", f"rig.{FLEET_DNS}"),))
    ca = os.environ.get("THEIA_COM_TLS_CA")          # a dev box with `theia manifest` certs
    if ca and Path(ca).is_file():
        return grpc.secure_channel(target, grpc.ssl_channel_credentials(Path(ca).read_bytes()))
    raise RuntimeError("no client key of the ground station's own (GS_OWN_DIR) and no THEIA_COM_TLS_CA: refusing a plaintext channel to a rig "
                       "(GS_COM_INSECURE=1 for a debug rig)")


def com_state(target: str | None, timeout: float = 4.0) -> dict:
    """The com state of a rig for the fleet list: a ListMachines over MUTUAL TLS to <target> (host:7700)
    answered = "mtls"; else a PLAINTEXT ListMachines answered (the rig serves plaintext, the TLS handshake
    fails) = "plaintext"; connection refused / timeout = "down"; anything else (no fleet PKI on the GS, a
    certificate the rig rejects) = "unknown". Ignores GS_COM_INSECURE: this reports what the rig serves.
    Returns {state, detail}."""
    if not target:
        return {"state": "unknown", "detail": "no reachable address (no remote_ip / local_ip)"}
    import grpc  # noqa: PLC0415
    _ensure_sv_stubs()

    def _ask(ch):
        with ch:
            _svpbg.SupervisorViewStub(ch).ListMachines(_svpb.ListMachinesCall(), timeout=timeout)

    try:
        _ask(_tls_channel(target))
        return {"state": "mtls", "detail": f"{target}: ListMachines over mutual TLS"}
    except Exception as e:  # noqa: BLE001
        tls_err = e
    try:
        _ask(grpc.insecure_channel(target))
        return {"state": "plaintext", "detail": f"{target} serves PLAINTEXT com (no mutual TLS)"}
    except Exception as e:  # noqa: BLE001
        plain_err = e
    code = getattr(plain_err, "code", None)
    code = code() if callable(code) else None
    text = short_error(plain_err).lower()
    if code == grpc.StatusCode.DEADLINE_EXCEEDED or (
            code == grpc.StatusCode.UNAVAILABLE and ("connect" in text or "unreachable" in text)):
        return {"state": "down", "detail": f"{target}: {short_error(plain_err)}"}
    if not hasattr(tls_err, "code"):         # the GS has no fleet PKI: it cannot tell mTLS from a closed door
        return {"state": "unknown", "detail": f"{target}: {short_error(tls_err)}"}
    return {"state": "unknown", "detail": f"{target}: mTLS {short_error(tls_err)}; plaintext {short_error(plain_err)}"}


def short_error(e: Exception) -> str:
    """One line for the UI instead of the raw gRPC dump: '<STATUS>: <details>'."""
    code, details = getattr(e, "code", None), getattr(e, "details", None)
    if callable(code) and callable(details):
        try:
            c = code()
            d = (details() or "").strip().splitlines()
            return f"{getattr(c, 'name', c)}: {d[0] if d else ''}".strip(": ")[:200]
        except Exception:  # noqa: BLE001
            pass
    lines = str(e).strip().splitlines()
    return (lines[0] if lines else type(e).__name__)[:200]


# system_services_sm.SmState
SM_STATE = ["OFF", "STARTING", "RUNNING", "DEGRADED", "UPDATE", "SHUTDOWN"]
# system_services_ucm.CampaignState
CAMPAIGN_STATE = ["none", "open", "held", "go", "done", "back", "broken"]


def ucm_error(e: Exception) -> str:
    text = short_error(e)
    code = getattr(e, "code", None)
    if callable(code) and getattr(code(), "name", "") == "UNIMPLEMENTED":
        return "the board's runtime does not know this call (UcmView 0.3.4; its image door: theia ea17965d): update its Theia"
    return text


def _ucm(target: str, call, timeout: float):
    _ensure_stubs()
    with _channel(target) as ch:
        return call(_pbg.UcmViewStub(ch), timeout)


def _board(b) -> dict:
    return {k: getattr(b, k) for k in ("board", "device", "release", "step", "result", "reason", "campaign", "at",
                                       "runs", "former", "silent_s")}


def _answer(r) -> dict:
    return {"accepted": r.accepted, "reason": r.reason, "try": r.try_nr}


def campaign_start(target: str, name: str, parts: list[dict], timeout: float = 12.0) -> dict:
    _ensure_stubs()
    q = _pb.UcmStartCall(name=name, parts=[_pb.UcmPart(board=p["board"], release=p["release"], device=p["device"]) for p in parts])
    return _answer(_ucm(target, lambda s, t: s.Start(q, timeout=t), timeout))


def campaign_go(target: str, name: str, nr: int, timeout: float = 12.0) -> dict:
    _ensure_stubs()
    return _answer(_ucm(target, lambda s, t: s.Go(_pb.UcmWordCall(name=name, try_nr=nr), timeout=t), timeout))


def campaign_back(target: str, name: str, nr: int, reason: str, timeout: float = 12.0) -> dict:
    _ensure_stubs()
    return _answer(_ucm(target, lambda s, t: s.Back(_pb.UcmWordCall(name=name, try_nr=nr, reason=reason), timeout=t), timeout))


def campaign(target: str, timeout: float = 10.0) -> dict:
    _ensure_stubs()
    c = _ucm(target, lambda s, t: s.GetCampaign(_pb.UcmCampaignCall(), timeout=t), timeout)
    return {"valid": c.valid, "name": c.name, "try": c.try_nr, "reason": c.reason, "opened_at": c.opened_at, "ends_at": c.ends_at,
            "state": CAMPAIGN_STATE[c.state] if c.state < len(CAMPAIGN_STATE) else str(c.state),
            "boards": [_board(b) for b in c.boards]}


IMAGE_STEP = ("unknown", "checking", "up_to_date", "offered", "downloading", "installing", "done", "failed", "no_server")


def image(target: str, timeout: float = 10.0) -> dict:
    """The board's own image, as its UCM reads it: what it runs, what the server offers it, and the step it is at."""
    _ensure_stubs()
    r = _ucm(target, lambda s, t: s.GetImage(_pb.UcmImageCall(), timeout=t), timeout)
    return {"valid": r.valid, "runs": r.runs, "offered": r.offered, "reason": r.reason, "checked_at": r.checked_at, "at": r.at,
            "step": IMAGE_STEP[r.step] if r.step < len(IMAGE_STEP) else str(r.step)}


def image_check(target: str, timeout: float = 10.0) -> dict:
    """UCM asks the board to ask the update server what it offers."""
    _ensure_stubs()
    return _answer(_ucm(target, lambda s, t: s.Check(_pb.UcmCheckCall(), timeout=t), timeout))


def image_install(target: str, release: str, timeout: float = 10.0) -> dict:
    """UCM lets in the release on offer: only that one, only while the car is parked, never during another step."""
    _ensure_stubs()
    return _answer(_ucm(target, lambda s, t: s.Install(_pb.UcmInstallCall(release=release), timeout=t), timeout))


def board_progress(target: str, board: str = "", timeout: float = 8.0) -> dict:
    """What `board`'s update wrote last ("" = the board that is asked), and the vehicle's state machine."""
    _ensure_stubs()
    r = _ucm(target, lambda s, t: s.GetBoard(_pb.UcmBoardCall(board=board), timeout=t), timeout)
    b = _board(r.board)
    return {**b, "ok": True, "state_name": b["result"] or (b["step"] if b["step"] not in ("", "done") else "idle"),
            "sm_ok": r.sm_ok, "sm_ts_ns": r.sm_ts_ns,
            "sm_state_name": SM_STATE[r.sm_state] if r.sm_state < len(SM_STATE) else str(r.sm_state)}
