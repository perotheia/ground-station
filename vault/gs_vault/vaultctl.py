"""vaultctl: the fleet owner's deeds, at the ground station's host. No route reaches them.

    docker compose exec gs-vault vaultctl fleets
    docker compose exec gs-vault vaultctl fleet-new FLEET --kind development|production     (fixed for good)
    docker compose exec gs-vault vaultctl fleet-kind FLEET development|production     (once, a fleet from before)
    docker compose exec -T gs-vault vaultctl cert FLEET --role gs|station NAME < request.csr > NAME.crt
    docker compose exec gs-vault vaultctl web-cert FLEET [--name N]... [--ip A]...
    docker compose exec gs-vault vaultctl ca-key-id FLEET
    docker compose exec gs-vault vaultctl units FLEET
    docker compose exec gs-vault vaultctl unit-revoke FLEET UNIT --why "..."     (and unit-restore)
    docker compose exec gs-vault vaultctl strike FLEET SERIAL --why "..."        (a certificate, by its serial)
    docker compose exec -T gs-vault vaultctl release-key FLEET > artifact-verify-key.pem     (the PUBLIC half)
    docker compose run --rm --no-deps -v /security-vault-spare:/security-vault-spare gs-vault \
        vaultctl spare-make FLEET        (once, with the spare's disk mounted; then the disk is put away)
    docker compose exec -T gs-vault vaultctl release-key FLEET --spare > artifact-verify-key-spare.pem
    docker compose run --rm --no-deps -T -v /security-vault-spare:/security-vault-spare gs-vault \
        vaultctl spare-sign FLEET < unsigned.mender > signed.mender     (the day the spare is needed)
    docker compose exec gs-vault vaultctl people FLEET
    docker compose exec -T gs-vault vaultctl person-add FLEET NAME --role operator [--role release] < their-key.pub
    docker compose exec -T gs-vault vaultctl person-add FLEET NAME --another-key < their-spare-key.pub
    docker compose exec gs-vault vaultctl person-roles FLEET NAME --role operator [--role ...]
    docker compose exec gs-vault vaultctl person-remove FLEET NAME [--key SHA256:...]
    docker compose exec -T gs-vault vaultctl tool-add FLEET NAME --role release --names 'ivx-*' < the-tool's-key.pub
                                                                          (development only; --names once or more)
    docker compose exec gs-vault vaultctl tool-names FLEET NAME --names 'ivx-*' [--names ...]
    docker compose exec gs-vault vaultctl tool-remove FLEET NAME
    docker compose exec gs-vault vaultctl log FLEET

The move of a station's keys from before (docs/INSTALL-FLEET-HOST.md, "The move into the vault"); the old
places are mounted for these two runs only, which therefore run as root and leave the files to the vault's user:

    docker compose run --rm --user 0 -v OLD_CA:/run/old-ca -v OLD_RELEASE:/run/old-release -v LIST:/run/units.json:ro \\
        gs-vault vaultctl move-in FLEET --ca-from /run/old-ca --release-from /run/old-release --units /run/units.json [--yes]
    ... gs-vault vaultctl move-in FLEET --finish --ca-from /run/old-ca --release-from /run/old-release

Every deed is a line in the fleet's log, for whom: "at the host".
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import people, register, signer, store
from .store import Refused


def _web_dir() -> Path:
    return Path(os.environ.get("GS_WEB_TLS_DIR", "/run/gs-web-tls"))


def _the_update_servers_word(fleet: str, unit: str, wait_s: int) -> str:
    """After a revoke: the API has the unit rejected at the update server and says so to the signer, by a
    request that its own certificate proves. This waits for that word. Without it the revoke stands all the
    same; only the update server's part is then not known here."""
    import time
    end = time.time() + max(0, wait_s)
    while True:
        said = (store.unit(fleet, unit) or {}).get("update_server")
        if said:
            return {"rejected": "the update server: REJECTED there, it gets no update and no word any more.",
                    "not known there": "the update server: the unit is not known there; nothing to reject.",
                    }.get(said["says"], f"the update server: the API could NOT have it rejected "
                                        f"({said.get('detail', 'no reason given')}); it tries again every minute. "
                                        "Until then reject it there by hand.")
        if time.time() >= end:
            return ("the update server: no word from the API" + (f" within {wait_s} s" if wait_s else "") +
                    ". It rejects a revoked unit there within a minute when it runs and has its own certificate "
                    f"for this fleet; `vaultctl units {fleet}` shows its word when it came.")
        time.sleep(1)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="vaultctl", description="The fleet owner's deeds at the ground station's host.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("fleets", help="the fleets of this vault and their state (public things only)")
    fn = sub.add_parser("fleet-new", help="a new fleet of a kind: its CA and its release key")
    fn.add_argument("fleet")
    fn.add_argument("--kind", required=True, choices=signer.KINDS,
                    help="development (a build tool may sign its releases) or production (people only); never changes")
    fk = sub.add_parser("fleet-kind", help="the kind of a fleet made before kinds, once; it never changes after")
    fk.add_argument("fleet"), fk.add_argument("kind", choices=signer.KINDS)
    c = sub.add_parser("cert", help="the ground station's own or a station's certificate, for the request on stdin")
    c.add_argument("fleet"), c.add_argument("name"), c.add_argument("--role", required=True, choices=signer.HOST_ROLES)
    w = sub.add_parser("web-cert", help="the page's key and certificate for this fleet (a server's only)")
    w.add_argument("fleet")
    w.add_argument("--name", action="append", default=[], help="a further DNS name the page is reached by")
    w.add_argument("--ip", action="append", default=[], help="a further address the page is reached by")
    sub.add_parser("ca-key-id", help="write a CA certificate from before anew so that it names its key "
                                     "(same key, name and dates)").add_argument("fleet")
    sub.add_parser("people", help="the people of a fleet: names, roles, the keys' fingerprints").add_argument("fleet")
    pa = sub.add_parser("person-add", help="list a person with their public SSH key (on stdin), or a further key")
    pa.add_argument("fleet"), pa.add_argument("name")
    pa.add_argument("--role", action="append", default=[], choices=people.ROLES)
    pa.add_argument("--another-key", action="store_true", help="a further key of a person who is listed")
    pr = sub.add_parser("person-roles", help="set the roles of a person who is listed")
    pr.add_argument("fleet"), pr.add_argument("name")
    pr.add_argument("--role", action="append", default=[], choices=people.ROLES, required=True)
    ta = sub.add_parser("tool-add", help="a build tool's release identity, its public SSH key on stdin "
                                         "(a development fleet only)")
    ta.add_argument("fleet"), ta.add_argument("name")
    ta.add_argument("--role", action="append", required=True, choices=["release"],
                    help="release: the one role a tool may hold (said, so that nobody lists a tool by mistake)")
    ta.add_argument("--names", action="append", required=True, metavar="PATTERN",
                    help="an update name the tool may sign, as a glob ('ivx-*'); once or more")
    tn = sub.add_parser("tool-names", help="set anew the update names a build tool may sign")
    tn.add_argument("fleet"), tn.add_argument("name")
    tn.add_argument("--names", action="append", required=True, metavar="PATTERN")
    td = sub.add_parser("tool-remove", help="take a build tool off the list: its key signs nothing from then on")
    td.add_argument("fleet"), td.add_argument("name")
    pd = sub.add_parser("person-remove", help="take a person, or one of their keys, off the list")
    pd.add_argument("fleet"), pd.add_argument("name"), pd.add_argument("--key", default="", help="one key's fingerprint")
    rk = sub.add_parser("release-key", help="the PUBLIC half of the fleet's release key, as PEM: what a board checks "
                                            "an update with")
    rk.add_argument("fleet")
    rk.add_argument("--spare", action="store_true", help="the spare key's public half")
    sp = sub.add_parser("spare-make", help="make the fleet's spare release key into the spare vault (another disk, "
                                           "mounted for this run); prints its PUBLIC half")
    sp.add_argument("fleet")
    sp.add_argument("--emulated", action="store_true", help="the spare vault is on the vault's own disk: a station "
                                                            "for trying things; the fleet is marked so")
    sub.add_parser("spare-sign", help="sign an update with the SPARE release key (its disk mounted for this run): "
                                      "the unsigned update on stdin, the signed one on stdout").add_argument("fleet")
    sub.add_parser("units", help="the fleet's register: each unit, its state, its certificate's end").add_argument("fleet")
    ur = sub.add_parser("unit-revoke", help="revoke a unit: the station serves it nothing from now on, and the "
                                            "update server rejects it")
    ur.add_argument("fleet")
    ur.add_argument("unit")
    ur.add_argument("--why", default="", help="a few words for the log")
    ur.add_argument("--wait", type=int, default=90, help="seconds to wait for the API's word from the update "
                                                         "server (default 90; 0: do not wait)")
    us = sub.add_parser("unit-restore", help="a revoked unit is active again (accept it at the update server "
                                             "yourself afterwards)")
    us.add_argument("fleet")
    us.add_argument("unit")
    us.add_argument("--why", default="")
    sk = sub.add_parser("strike", help="strike a certificate by its serial number: the page and the signer refuse "
                                       "it from the next call on")
    sk.add_argument("fleet")
    sk.add_argument("serial")
    sk.add_argument("--why", default="")
    sub.add_parser("struck", help="the fleet's struck certificates").add_argument("fleet")
    lg = sub.add_parser("log", help="the fleet's log, newest last")
    lg.add_argument("fleet"), lg.add_argument("--last", type=int, default=50)
    m = sub.add_parser("move-in", help="a station's CA and release key from before become a fleet of the vault")
    m.add_argument("fleet")
    m.add_argument("--ca-from", type=Path, required=True, help="the folder with ca.key and ca.crt")
    m.add_argument("--release-from", type=Path, help="the folder with artifact-signing-key.pem and "
                                                     "artifact-verify-key.pem")
    m.add_argument("--no-release-key", action="store_true", help="this station has no release key")
    m.add_argument("--units", type=Path, help="the list of the boards the station knows (hostpki units)")
    m.add_argument("--yes", action="store_true", help="do it; without, the move is only shown")
    m.add_argument("--finish", action="store_true", help="the second deed: remove the old private files")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "fleets":
            for s in signer.fleets_state():
                print(json.dumps(s, sort_keys=True))
                for n in s["notices"]:
                    print(f"NOTICE {s['fleet']}: {n}", file=sys.stderr)
        elif a.cmd == "fleet-new":
            s = signer.fleet_new(a.fleet, a.kind)
            print(f"the fleet {a.fleet!r} ({a.kind}) is made: CA {s['ca_name']!r} until {s['ca_not_after'][:10]}, "
                  "a release key; next: vaultctl web-cert, and the first person (people)")
        elif a.cmd == "fleet-kind":
            signer.set_fleet_kind(a.fleet, a.kind)
            print(f"the fleet {a.fleet!r} is {a.kind}, for good.")
        elif a.cmd == "cert":
            sys.stdout.write(signer.host_cert(a.fleet, a.name, a.role, sys.stdin.read())["cert_pem"])
        elif a.cmd == "web-cert":
            d = signer.web_cert(a.fleet, a.name, a.ip, _web_dir())
            print(f"wrote web.key, web.crt, ca.crt to {d}; restart the page (gs-web) to take them")
        elif a.cmd == "ca-key-id":
            print("vaultctl: " + signer.ca_key_id(a.fleet))
        elif a.cmd == "people":
            for p in people.everyone(a.fleet):
                print(json.dumps({"name": p["name"], "roles": p["roles"], "added": p["added"],
                                  "keys": [k["fingerprint"] for k in p["keys"]],
                                  **({"tool": True, "names": p.get("names") or []} if people.is_tool(p) else {})},
                                 sort_keys=True))
        elif a.cmd == "person-add":
            p = signer.person_add(a.fleet, a.name, a.role, sys.stdin.read(), a.another_key)
            print(f"{p['name']!r} is listed for the fleet {a.fleet!r}: roles {', '.join(p['roles'])}; "
                  f"{len(p['keys'])} key(s), the new one {p['keys'][-1]['fingerprint']}")
        elif a.cmd == "person-roles":
            p = signer.person_roles(a.fleet, a.name, a.role)
            print(f"{p['name']!r}: roles {', '.join(p['roles'])}. A certificate given before keeps its role until it ends.")
        elif a.cmd == "tool-add":
            p = signer.tool_add(a.fleet, a.name, sys.stdin.read(), a.names)
            print(f"the build tool {p['name']!r} may sign releases of the development fleet {a.fleet!r} named "
                  f"{' or '.join(p['names'])}, with the key {p['keys'][0]['fingerprint']}. Whoever holds that key's "
                  "machine can have such a release signed here (Security-Model U2), and plugins and maps of these names stored "
                  "in this fleet's depot, on trial for its units; tool-remove ends it.")
        elif a.cmd == "tool-names":
            p = signer.tool_names(a.fleet, a.name, a.names)
            print(f"the build tool {p['name']!r} may sign updates named {' or '.join(p['names'])}, and no other.")
        elif a.cmd == "tool-remove":
            signer.tool_remove(a.fleet, a.name)
            print(f"the build tool {a.name!r} is off the list: its key signs nothing from now on.")
        elif a.cmd == "person-remove":
            signer.person_remove(a.fleet, a.name, a.key)
            print(f"{a.name!r}: " + ("that key obtains nothing any more." if a.key else "off the list.") +
                  " A certificate given before lasts until it ends (at most 7 days); to end it sooner, strike its serial.")
        elif a.cmd == "release-key":
            k = signer.release_public_key(a.fleet)
            if a.spare and not k["spare_public_key_pem"]:
                raise Refused(f"the fleet {a.fleet!r} has no spare release key (vaultctl spare-make)", 404)
            sys.stdout.write(k["spare_public_key_pem"] if a.spare else k["public_key_pem"])
        elif a.cmd == "spare-make":
            from . import spare                     # the one command that knows the spare vault
            s = spare.make(a.fleet, a.emulated)
            sys.stdout.write(s["public_key_pem"])
            print(f"the spare release key of {a.fleet!r} is made in {s['place']} (key sha256 {s['key_sha256'][:16]}...)"
                  + ("; the fleet is marked \"spare: emulated\"" if s["emulated"] else
                     ". Unmount that disk now and put it away; the signer never needs it"), file=sys.stderr)
        elif a.cmd == "spare-sign":
            import shutil
            import tempfile
            from . import spare
            if sys.stdin.isatty() or sys.stdout.isatty():
                raise Refused("spare-sign reads the unsigned update on stdin and writes the signed one to stdout: "
                              "vaultctl spare-sign FLEET < unsigned.mender > signed.mender", 422)
            with tempfile.TemporaryDirectory(prefix="spare-sign-") as d:
                src, out = Path(d) / "in.mender", Path(d) / "out.mender"
                with open(src, "wb") as f:
                    shutil.copyfileobj(sys.stdin.buffer, f)
                s = spare.sign(a.fleet, src, out)          # refused: nothing is written to stdout
                with open(out, "rb") as f:
                    shutil.copyfileobj(f, sys.stdout.buffer)
                sys.stdout.buffer.flush()
            print(f"{s['artifact']} is signed with the SPARE release key of {a.fleet!r} (manifest sha256 "
                  f"{s['manifest_sha256']}, key sha256 {s['key_sha256'][:16]}...). Unmount the disk and put it away.",
                  file=sys.stderr)
        elif a.cmd == "units":
            for u in register.units(a.fleet):
                print(json.dumps({k: u.get(k) for k in ("unit", "state", "lifecycle", "vehicle", "certificate_serial",
                                                        "certificate_not_after", "state_since", "state_why",
                                                        "update_server") if u.get(k) is not None}, sort_keys=True))
        elif a.cmd == "unit-revoke":
            register.revoke(a.fleet, a.unit, a.why)
            print(f"the unit {a.unit!r} of the fleet {a.fleet!r} is revoked: the signer gives it nothing and lets its "
                  "certificate in nowhere, and the ground station's own calls refuse it from now on.")
            print(_the_update_servers_word(a.fleet, a.unit, a.wait))
        elif a.cmd == "unit-restore":
            register.restore(a.fleet, a.unit, a.why)
            print(f"the unit {a.unit!r} of the fleet {a.fleet!r} is active again. At the update server it stays "
                  "rejected until a person accepts it there again (the page, or tools/gs.py).")
        elif a.cmd == "strike":
            n = register.strike(a.fleet, a.serial, a.why)
            print(f"the certificate {n:x} of the fleet {a.fleet!r} is struck: the page and the signer refuse it "
                  "from the next call on. A strike is not taken back; the person or service gets a new certificate.")
        elif a.cmd == "struck":
            f = store.fleet_dir(a.fleet) / "register" / "struck"
            sys.stdout.write(f.read_text() if f.exists() else "")
            signer.struck(a.fleet)                    # a line that is no number is said here too
        elif a.cmd == "log":
            for r in store.log_lines(a.fleet, a.last):
                print(json.dumps(r, sort_keys=True))
        elif a.cmd == "move-in":
            if (a.release_from is None) == (not a.no_release_key):
                raise Refused("name the release key's old place (--release-from), or say --no-release-key", 422)
            if a.finish:
                gone = signer.move_finish(a.fleet, a.ca_from, a.release_from)
                print(f"the move of {a.fleet!r} is finished: {len(gone)} old private file(s) removed; the fleet's "
                      "keys are in the vault only. There is no way back to the code from before.")
            else:
                if a.units is None:
                    raise Refused("name the list of the boards the station knows (--units FILE; an empty list "
                                  "is a list too): a board that is not in the register is not served", 422)
                p = signer.move_in(a.fleet, a.ca_from, a.release_from, signer.read_units(a.units), a.yes)
                print(f"fleet {p['fleet']!r}: CA {p['ca_name']!r} until {p['ca_not_after'][:10]}; release key: "
                      f"{'yes' if p['release_key'] else 'none'}; {len(p['units'])} board(s) into the register as active:")
                for u in p["units"]:
                    print(f"  {u}")
                if p["certified_but_not_listed"]:
                    print(f"{len(p['certified_but_not_listed'])} name(s) got a board's certificate once and are NOT on "
                          "the list; they are not written and will not be served:")
                    for u in p["certified_but_not_listed"]:
                        print(f"  {u}")
                print("MOVED. The old private files are still where they were: the fleet's keys are in two "
                      "places until 'move-in --finish'." if p["moved"] else
                      "NOTHING WAS CHANGED: read the list, then run the same command with --yes.")
    except Refused as e:
        print(f"vaultctl: {e.reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
