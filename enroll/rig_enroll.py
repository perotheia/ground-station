#!/usr/bin/env python3
"""theia rig-enroll: what a rig holds of its enrolment, read over com.

  rig_enroll.py status --target <rig>:7700

This tool once sent a rig its identity over com: a private key, its certificate and a VPN auth key in one
call (Provision, of the service Provisioning). That call is gone from com (security model, rule Z2: a private key is made on
the board and no interface carries one; rule P4: a secret that travels to a board is for one board and one
use). A rig is enrolled by colony's provisioning: the key is made on the rig and only a certificate request
leaves it (colony ansible/tasks/pki-enroll.yml), and the VPN auth key is a deployment secret of one use
(api/gs_api/vpn.py, colony ansible/tasks/install-tailscale.yml).

What stays here is the read: GetProvisionStatus, which needs an operator's certificate on a deployed rig.
The channel is mutual TLS when THEIA_COM_TLS_CA / THEIA_COM_TLS_CLIENT_CERT / THEIA_COM_TLS_CLIENT_KEY are set
(tools/operator-cert.sh prints them), else plain, for a developer's own run.

The generated stubs of services/com/proto/supervisor_bridge.proto must be importable (theia's
tools/rtdb/_gen, or THEIA_BRIDGE_STUBS=<dir>).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _stubs():
    for d in (os.environ.get("THEIA_BRIDGE_STUBS", ""), str(HERE.parents[1] / "tools" / "rtdb" / "_gen")):
        if d:
            sys.path.insert(0, d)
    import supervisor_bridge_pb2 as br
    import supervisor_bridge_pb2_grpc as brg
    return br, brg


def _channel(target: str):
    """gRPC channel to the rig's com: mutual TLS with the operator's certificate when the environment names
    one, else plain (a developer's own run; a deployed rig refuses it)."""
    import grpc

    def read(var: str) -> bytes | None:
        p = os.environ.get(var, "")
        return Path(p).read_bytes() if p and os.path.isfile(p) else None

    ca = read("THEIA_COM_TLS_CA")
    if ca:
        creds = grpc.ssl_channel_credentials(root_certificates=ca,
                                             private_key=read("THEIA_COM_TLS_CLIENT_KEY"),
                                             certificate_chain=read("THEIA_COM_TLS_CLIENT_CERT"))
        name = os.environ.get("THEIA_COM_TLS_NAME", "")
        opts = [("grpc.ssl_target_name_override", name)] if name else None
        return grpc.secure_channel(target, creds, options=opts)
    return grpc.insecure_channel(target)


def cmd_status(args) -> int:
    import grpc
    br, brg = _stubs()
    ch = _channel(args.target)
    try:
        rep = brg.ProvisioningStub(ch).GetProvisionStatus(br.ProvisionStatusRequest(), timeout=8.0)
    except grpc.RpcError as e:
        print(f"FAILED: {e.code().name}: {e.details()}")
        return 1
    finally:
        ch.close()
    print(f"machine={rep.machine}")
    print(f"  uuid={rep.uuid or '(unset)'}")
    print(f"  vin={rep.vin or '(unset)'}")
    print(f"  client.key={'yes' if rep.has_client_key else 'no'} "
          f"client.crt={'yes' if rep.has_client_cert else 'no'} "
          f"server_ca.crt={'yes' if rep.has_ca_chain else 'no'} "
          f"vpn.authkey={'yes' if rep.has_vpn_authkey else 'no'}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(prog="rig-enroll", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    ps = sub.add_parser("status", help="what a rig holds of its enrolment (a read)")
    ps.add_argument("--target", required=True, help="com gRPC endpoint (host:7700)")
    args = ap.parse_args()
    return cmd_status(args)


if __name__ == "__main__":
    raise SystemExit(main())
