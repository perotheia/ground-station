"""A vehicle: the boards that share one TIPC network (its netid), told apart by their numbers.

What makes a board one of a vehicle is laid down when it is added: number, link, netid. colony lays them on the
board; the GS reads them back from the ONE place that knows them (the board's Mender tags, else colony's journal)
and passes them on at every later run, or "Deploy runtime" would make every board number 0 again.

UCM knows a board by <machine>-<number> ("master-0", "zonal-1"), the fleet by its device. That is put together here
only, once per update, and refused when it does not hold.
"""
from __future__ import annotations

import re

NETID = (1, 9999)                 # what `tipc node set netid` takes
NUMBER = (0, 63)
_LINK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,14}\Z")      # a network interface
KEYS = ("machine_instance", "tipc_bearer", "tipc_netid")


def _int(v, lo_hi) -> int | None:
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return None
    return n if lo_hi[0] <= n <= lo_hi[1] else None


def check(role: str, number, link, netid) -> str | None:
    """Why these cannot be a board's place in a vehicle, or None. None of them at all: a board alone."""
    if number is None and not link and netid is None:
        return None
    if number is None or not link or netid is None:
        return "a board of a vehicle needs all three: its number, the network link and the vehicle's number"
    if _int(number, NUMBER) is None:
        return f"number: {NUMBER[0]} to {NUMBER[1]}"
    if _int(netid, NETID) is None:
        return f"vehicle: {NETID[0]} to {NETID[1]}"
    if not _LINK_RE.match(str(link)):
        return "link: a network interface of the board, e.g. eth0"
    if (role == "master") != (int(number) == 0):
        return "number 0 is the master (it has the vehicle's shared store), every other number is zonal"
    return None


def settings_of(role: str, tags: dict | None, extra: dict | None) -> dict:
    """{machine_instance, tipc_bearer, tipc_netid} as laid down for this board, {} for a board alone."""
    for src in (tags or {}, extra or {}):
        n, link, net = (src.get(k) for k in KEYS)
        n, net = _int(n, NUMBER), _int(net, NETID)
        if n is not None and net is not None and link and not check(role, n, str(link), net):
            return dict(zip(KEYS, (n, str(link), net)))
    return {}


def place(role: str, laid: dict, said: str | None) -> dict | None:
    """The fleet row's `vehicle`: {id, number, link, board, problem}. `said` = the board's own word (theia_board)."""
    if not laid:
        return None
    n = laid["machine_instance"]
    board, problem = f"{role}-{n}", None
    if said:
        if said.rsplit("-", 1)[-1] == str(n):
            board = said                  # an application may call its machines otherwise
        else:
            problem = f"it says it is {said}, but was added as number {n}: deploy its runtime again"
    return {"id": laid["tipc_netid"], "number": n, "link": laid["tipc_bearer"], "board": board, "problem": problem}


def vehicles(rows: list[dict]) -> list[dict]:
    """The fleet's rows -> its vehicles: [{id, boards: [row...], first, problem}]."""
    by: dict[int, list] = {}
    for r in rows:
        if r.get("vehicle") and r.get("mender_id") and r.get("auth_status") == "accepted" and not r.get("replaced"):
            by.setdefault(r["vehicle"]["id"], []).append(r)
    out = []
    for vid, boards in sorted(by.items()):
        boards.sort(key=lambda r: (r["vehicle"]["number"], r["name"] or ""))
        numbers = [b["vehicle"]["number"] for b in boards]
        twice = sorted({n for n in numbers if numbers.count(n) > 1})
        problem = next((f"{b['name']}: {b['vehicle']['problem']}" for b in boards if b["vehicle"]["problem"]), None)
        if twice:
            problem = f"number {twice[0]} is there twice: " + ", ".join(b["name"] for b in boards if b["vehicle"]["number"] == twice[0])
        elif 0 not in numbers:
            problem = "its first board (number 0) is not there"
        out.append({"id": vid, "boards": boards, "first": next((b for b in boards if b["vehicle"]["number"] == 0), None),
                    "problem": problem})
    return out
