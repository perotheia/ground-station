#!/usr/bin/env python3
"""tools/images.py — docker-compose.images.yml: the released images that a station runs, by digest.

    tools/images.py set SERVICE=REFERENCE ...     e.g. gs-depot=ghcr.io/perotheia/gs-depot:1.0.0@sha256:<64 digits>
    tools/images.py show

A reference has the version, for people, and the digest, which is what counts. The release workflow writes this
repository's own three; gs-depot's comes with a release of theia-depot, colony-api's with one of colony: each is set here by hand, in a commit.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

FILE = Path(__file__).resolve().parents[1] / "docker-compose.images.yml"
SERVICE = "gs-[a-z]+|colony-api"
REFERENCE = r"ghcr\.io/perotheia/{}:[0-9]+\.[0-9]+\.[0-9]+@sha256:[0-9a-f]{{64}}"
LINE = r'(?m)^  {}: \{{build: !reset null, image: "(.*)"\}}$'


def main(argv: list[str]) -> int:
    text = FILE.read_text()
    if argv == ["show"]:
        for service, image in re.findall(LINE.format(f"({SERVICE})"), text):
            print(f"{service:10} {'not released yet' if image.startswith('$') else image}")
        return 0
    if len(argv) < 2 or argv[0] != "set":
        print(__doc__, file=sys.stderr)
        return 2
    for pair in argv[1:]:
        service, _, reference = pair.partition("=")
        if not re.fullmatch(SERVICE, service) or not re.fullmatch(REFERENCE.format(service), reference):
            raise SystemExit(f"images: {pair!r} is not <service>=ghcr.io/perotheia/<service>:X.Y.Z@sha256:<64 digits>")
        text, n = re.subn(LINE.format(service), f'  {service}: {{build: !reset null, image: "{reference}"}}', text)
        if n != 1:
            raise SystemExit(f"images: {FILE.name} has no line for {service}")
    FILE.write_text(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
