"""A station's signed run, as it travels (security model: provisioning is a station's deed).

A board gets its certificate for a station's run and for nothing else. The run is three things: the text the
station signed, the signature, and the station's certificate. They travel as ONE word, so that a play can
carry it as a variable without reading it:

    <text>.<signature>.<certificate>      each base64 for URLs without padding; the certificate as DER

The API believes nothing of it. It unpacks the word and asks the signer, which checks the certificate, the
signature, the hour and the units. While the hour lasts the word is as good as the station's for those units:
it goes to colony as a secret of the run and is never written into a log or an answer.
"""
from __future__ import annotations

import base64
import binascii
import re
import ssl

from fastapi import HTTPException

RUN_RE = re.compile(r"[A-Za-z0-9_-]{16,11000}\.[A-Za-z0-9_-]{16,1400}\.[A-Za-z0-9_-]{100,8000}")
NO_RUN = ("provisioning is a station's deed: this call carries no run signed by a station. At the station: "
          "tools/station.py provision <unit> <address> (the page shows the command)")


def _b(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def unpack(run: str) -> dict:
    """The three fields as the signer's routes take them. 422 when the word has not the form."""
    if not isinstance(run, str) or not run:
        raise HTTPException(status_code=403, detail=NO_RUN)
    if not RUN_RE.fullmatch(run):
        raise HTTPException(status_code=422, detail="run: not a station's run (three parts, as tools/station.py writes it)")
    text, sig, cert = run.split(".")
    try:
        return {"text": _b(text).decode("utf-8"), "signature": base64.b64encode(_b(sig)).decode(),
                "cert_pem": ssl.DER_cert_to_PEM_cert(_b(cert))}
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=422, detail="run: not a station's run (a part is not base64, or the text not UTF-8)") from None


def pack(text: bytes, signature: bytes, cert_pem: str) -> str:
    """The word, from its parts (the tests and tools/station.py make it the same way)."""
    def u(b: bytes) -> str:
        return base64.urlsafe_b64encode(b).decode().rstrip("=")
    return ".".join((u(text), u(signature), u(ssl.PEM_cert_to_DER_cert(cert_pem))))
