"""For the depot's tests, here and in the repository theia-depot: a store that both write and read, and signed files to put there.

The files are made by the pinned update tool (mender-artifact) and signed with keys of the test, as test_signed.py's. All
names are invented."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

INTERFACE = "0123456789abcdef"
SOURCE = {"repository": "https://code.example/lamp", "commit": "c" * 40}


class Store(ThreadingHTTPServer):
    """As much of S3 as is used: PUT, GET, DELETE of an object, and the list. (theia-depot's tests have the real one.)"""
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.objects: dict[str, bytes] = {}         # "<bucket>/<key>"
        self.asked: list[tuple[str, str]] = []
        self.away = False
        self.page = 1000
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"

    def json(self, key: str) -> dict:
        return json.loads(self.objects[f"theia-depot/{key}"])


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _say(self, status: int, body: bytes = b"", **headers):
        self.send_response(status)
        for k, v in {"Content-Length": str(len(body)), **headers}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _any(self):
        s: Store = self.server
        at = urlsplit(self.path)
        key, query = unquote(at.path).lstrip("/"), parse_qs(at.query)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        s.asked.append((self.command, key))
        if s.away:
            return self._say(503)
        if self.command == "PUT":
            if self.headers.get("Content-Encoding") == "aws-chunked" or "STREAMING" in self.headers.get("x-amz-content-sha256", ""):
                body = _unchunked(body)
            s.objects[key] = body
            return self._say(200, ETag=f'"{hashlib.md5(body).hexdigest()}"')
        if self.command == "DELETE":
            s.objects.pop(key, None)
            return self._say(204)
        if "list-type" in query:
            bucket, prefix, after = key.strip("/"), query.get("prefix", [""])[0], query.get("continuation-token", [""])[0]
            keys = sorted(k[len(bucket) + 1:] for k in s.objects if k.startswith(f"{bucket}/{prefix}"))
            keys = [k for k in keys if k > after]
            rows = "".join(f"<Contents><Key>{quote(k)}</Key><ETag>&#34;{hashlib.md5(s.objects[f'{bucket}/{k}']).hexdigest()}&#34;</ETag>"
                           "</Contents>" for k in keys[:s.page])
            more = len(keys) > s.page
            return self._say(200, ('<?xml version="1.0"?><ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                                   f"<IsTruncated>{str(more).lower()}</IsTruncated>{rows}" + (
                                       f"<NextContinuationToken>{keys[s.page - 1]}</NextContinuationToken>" if more else "")
                                   + "</ListBucketResult>").encode())
        if key not in s.objects:
            return self._say(404, b"<Error><Code>NoSuchKey</Code></Error>")
        return self._say(200, s.objects[key])
    do_GET = do_PUT = do_DELETE = _any


def _unchunked(body: bytes) -> bytes:
    out = b""
    while body:
        size, _, rest = body.partition(b"\r\n")
        n = int(size.split(b";")[0], 16)
        if n == 0:
            break
        out, body = out + rest[:n], rest[n + 2:]
    return out


# ---- signed files ----------------------------------------------------------------------------------------------------

def tool(*args) -> None:
    r = subprocess.run([os.environ["GS_MENDER_ARTIFACT"], *map(str, args)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def release_key(vault: Path, fleet: str) -> Path:
    return vault / fleet / "release" / "release.key"


def update(at: Path, name: str, type_: str, files: dict[str, bytes], meta: dict | None = None, key: Path | None = None) -> Path:
    """An update file as the update tool writes it, signed when a key is given."""
    d = at / f"u-{uuid.uuid4().hex[:8]}"
    d.mkdir()
    for f, data in files.items():
        (d / f).write_bytes(data)
    if meta is not None:
        (d / "meta").write_text(json.dumps(meta))
    tool("write", "module-image", "-T", type_, "-n", name, "-t", "bench", "-o", d / "out.mender",
         *(x for f in files for x in ("-f", d / f)), *(("-m", d / "meta") if meta is not None else ()))
    if key is not None:
        tool("sign", "-k", key, d / "out.mender", "-o", d / "signed.mender")
        return d / "signed.mender"
    return d / "out.mender"


def plugin(at: Path, name: str = "lamp", version: str = "1.0.0", machine: str = "x86_64", key: Path | None = None,
           payload: bytes = b"a package\n", bundle: str | None = None, artifact: str | None = None) -> Path:
    """A plugin's package in the form of today's: `bundle`, and one that stands for an .rpm."""
    return update(at, artifact or f"ivx-plugin-{name}-{version}", "ivx-plugin",
                  {"bundle": (bundle or f"plugin {name} {version}\npackage p 1-r0 {'0' * 64} p.rpm\n").encode(), "p.rpm": payload},
                  {"machine": machine} if machine == "any" else {"machine": machine, "qt": "6.12.0", "interface": INTERFACE}, key)


def plugin_words(name: str = "lamp", version: str = "1.0.0", machine: str = "x86_64", **about) -> dict:
    words = {"title": "Lamp", "description": "a lamp to read by", "category": "services/light", "removable": True,
             "needs": ["ivx-view/2"], "services": [], **({} if machine == "any" else {"interface": INTERFACE, "qt": "6.12.0"}), **about}
    return {"kind": "plugin", "name": name, "version": version, "machine": machine, "source": SOURCE,
            "about": {k: v for k, v in words.items() if v is not None}}


def map_files(at: Path, region: str = "atlantis", version: str = "2026-12-24", key: Path | None = None, search: bool = False,
              blob: bytes = b"tiles " * 1000, **over) -> tuple[Path, bytes, dict]:
    """(the small signed file, the package that it names, what is said of it)."""
    name = region + ("-search" if search else "")
    entry = {"region": region, "name": region.title(), "version": version, "size": len(blob), "unpacked": 2 * len(blob),
             "sha256": hashlib.sha256(blob).hexdigest(), "file": f"{name}-{version}.ivxmap", "attribution": "invented",
             **({"fits": ["2026-12-24"]} if search else {}), **over}
    said = {"schema": 2, "maps": [], "searches": [], "searches" if search else "maps": [entry]}
    signed = update(at, f"maps-{version.replace('-', '')}-{name}", "ivx-maps", {"maps.json": json.dumps(said).encode()}, None, key)
    about = {"part": "search" if search else "map", **{k: entry[k] for k in ("region", "name", "unpacked", "attribution", "fits") if k in entry}}
    return signed, blob, {"kind": "map", "name": name, "version": version, "machine": "any", "about": about}
