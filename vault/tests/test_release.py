"""A release is signed for a person (step 2, lines 12 and 13).

The release key signs an update's manifest only for a request that a person with the role release signed with
their listed SSH key: for this fleet, this update's name and exactly this manifest. On step 1's code the key
lay in a folder of the station and whoever ran the publishing tool signed with it."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from fastapi.testclient import TestClient

from conftest import PEM, an_update, csr_for, old_station, parts, person_request, signed, ssh_key, ssh_sign
from gs_vault import signer, store
from gs_vault.app import app
from gs_vault.store import Refused


def a_manifest(name: str = "app-1.2.3-arm64") -> bytes:
    """An update's manifest as the update tool writes it: a SHA-256 and a name a line; its header and version are
    its own (conftest.parts)."""
    return an_update(name)[0]


def release_request(keyfile, fleet: str, person: str, manifest: bytes, artifact: str = "app-1.2.3-arm64",
                    **over) -> tuple[bytes, str]:
    body = {"purpose": "release-signature", "fleet": fleet, "time": int(time.time()), "nonce": secrets.token_urlsafe(18),
            "name": person, "artifact": artifact, "manifest_sha256": hashlib.sha256(manifest).hexdigest(), **over}
    text = json.dumps({k: v for k, v in body.items() if v is not None}).encode()
    return text, ssh_sign(keyfile, body["purpose"], text)


def verifies(fleet: str, manifest: bytes, answer: dict) -> bool:
    """As a board checks an update: the manifest against the fleet's public release key."""
    pub = serialization.load_pem_public_key((store.fleet_dir(fleet) / "release" / "release.pub").read_bytes())
    raw = base64.b64decode(answer["signature"])
    try:
        if isinstance(pub, rsa.RSAPublicKey):
            pub.verify(raw, manifest, padding.PKCS1v15(), hashes.SHA256())
        else:
            assert len(raw) == 64
            pub.verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
                       manifest, ec.ECDSA(hashes.SHA256()))
        return True
    except InvalidSignature:
        return False


@pytest.fixture
def rita(vault, tmp_path):
    """The fleet a, with rita (release) and ada (operator only)."""
    signer.fleet_new("a")
    key, pub = ssh_key(tmp_path / "rita")
    signer.person_add("a", "rita", ["release"], pub)
    ada, adas = ssh_key(tmp_path / "ada")
    signer.person_add("a", "ada", ["operator"], adas)
    return {"rita": key, "ada": ada}


def test_the_release_key_signs_a_manifest_for_a_person_with_the_role_release(rita):
    m = a_manifest()
    text, sig = release_request(rita["rita"], "a", "rita", m)
    out = signer.release_signature("a", text, sig, m, *parts(m))
    assert verifies("a", m, out) and out["algorithm"] == "ecdsa-p256-sha256"
    assert (out["fleet"], out["artifact"], out["manifest_sha256"]) == ("a", "app-1.2.3-arm64", hashlib.sha256(m).hexdigest())
    assert out["public_key_pem"] == (store.fleet_dir("a") / "release" / "release.pub").read_text()
    assert "PRIVATE" not in json.dumps(out)
    row = store.log_lines("a")[-1]
    assert (row["what"], row["for"], row["result"], row["artifact"], row["manifest_sha256"]) == (
        "a release signature", "release rita", "given", "app-1.2.3-arm64", out["manifest_sha256"])
    assert row["ssh_key"].startswith("SHA256:")
    assert not verifies("a", m + b" ", out) and not verifies("a", a_manifest(), out)


def test_a_release_key_from_before_signs_as_the_update_tool_does(vault, tmp_path):
    """A station's key of today is RSA: the signature is PKCS#1 v1.5 over the manifest, which has one value
    only (the comparison with `mender-artifact sign`, byte for byte, is in api/tests with the pinned tool)."""
    old = old_station(tmp_path / "old")
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    (old["rel_dir"] / "artifact-signing-key.pem").write_bytes(
        key.private_bytes(PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    (old["rel_dir"] / "artifact-verify-key.pem").write_bytes(
        key.public_key().public_bytes(PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    signer.move_in("main", old["ca_dir"], old["rel_dir"], [], yes=True)
    ssh, pub = ssh_key(tmp_path / "rita")
    signer.person_add("main", "rita", ["release", "operator"], pub)
    m = a_manifest()
    text, sig = release_request(ssh, "main", "rita", m)
    out = signer.release_signature("main", text, sig, m, *parts(m))
    assert out["algorithm"] == "rsa-pkcs1v15-sha256" and verifies("main", m, out)
    assert base64.b64decode(out["signature"]) == key.sign(m, padding.PKCS1v15(), hashes.SHA256())


def test_without_the_role_release_nothing_is_signed(rita, tmp_path):
    m = a_manifest()
    text, sig = release_request(rita["ada"], "a", "ada", m)                  # listed, an operator, not release
    with pytest.raises(Refused, match="the role release is not listed for 'ada'"):
        signer.release_signature("a", text, sig, m, *parts(m))
    stranger, _ = ssh_key(tmp_path / "stranger")
    for key, name in ((stranger, "rita"), (stranger, "nobody"), (rita["ada"], "rita")):
        text, sig = release_request(key, "a", name, m)
        with pytest.raises(Refused, match="no key that is listed"):
            signer.release_signature("a", text, sig, m, *parts(m))
    signer.person_roles("a", "rita", ["operator"])                            # the role taken away
    text, sig = release_request(rita["rita"], "a", "rita", m)
    with pytest.raises(Refused, match="not listed for 'rita'"):
        signer.release_signature("a", text, sig, m, *parts(m))
    # a line for each refusal of someone who proved who they are; of the three for callers who proved nothing,
    # all of one kind in one minute, one line (the others are counted: vault/tests/test_register.py)
    rows = [r for r in store.log_lines("a") if r["what"] == "a release signature"]
    assert [(r["result"], r["for"]) for r in rows] == [("refused", "ada"), ("refused", "unknown"), ("refused", "rita")]


def test_the_person_signs_this_manifest_for_this_update_once(rita):
    m, other = a_manifest(), a_manifest()
    text, sig = release_request(rita["rita"], "a", "rita", m)
    with pytest.raises(Refused, match="not the one whose checksum"):          # another manifest under her signature
        signer.release_signature("a", text, sig, other, *parts(other))
    text, sig = release_request(rita["rita"], "a", "rita", m)
    assert verifies("a", m, signer.release_signature("a", text, sig, m, *parts(m)))
    with pytest.raises(Refused, match="once"):
        signer.release_signature("a", text, sig, m, *parts(m))
    for over in ({"manifest_sha256": None}, {"manifest_sha256": 7}, {"artifact": None}, {"artifact": "a b"},
                 {"artifact": "x\n"}, {"artifact": "../x"}, {"artifact": ["x"]}, {"time": int(time.time()) - 400}):
        text, sig = release_request(rita["rita"], "a", "rita", m, **over)
        with pytest.raises(Refused):
            signer.release_signature("a", text, sig, m, *parts(m))


def test_one_purposes_request_serves_no_other(rita, tmp_path):
    """A signed request for a certificate obtains no release signature, and the other way round."""
    signer.person_roles("a", "rita", ["release", "operator"])
    m = a_manifest()
    text, sig, _ = person_request(rita["rita"], "a", "rita", artifact="app-1.2.3-arm64",
                                  manifest_sha256=hashlib.sha256(m).hexdigest())
    with pytest.raises(Refused, match="another purpose"):
        signer.release_signature("a", text, sig, m, *parts(m))
    text, sig = release_request(rita["rita"], "a", "rita", m, csr_pem=csr_for("rita")[1])
    with pytest.raises(Refused, match="another purpose"):
        signer.person_certificate("a", text, sig)
    # the right text in the other purpose's namespace
    text, _ = release_request(rita["rita"], "a", "rita", m)
    with pytest.raises(Refused, match="no key that is listed"):
        signer.release_signature("a", text, ssh_sign(rita["rita"], "person-certificate", text), m, *parts(m))


@pytest.mark.parametrize("junk", [b"", b"hello\n", b"x" * 64 + b"  version\n", ("0" * 64 + "  version\n").encode(),
                                  ("0" * 64 + "  version\n" + "0" * 64 + "  header.tar.gz").encode(),      # no line end
                                  ("0" * 64 + "  version\n" + "0" * 64 + " header.tar.gz\n").encode(),     # one space
                                  ("0" * 64 + "  version\n" + "1" * 64 + "  version\n" + "0" * 64 + "  header.tar.gz\n").encode(),
                                  ("A" * 64 + "  version\n" + "0" * 64 + "  header.tar.gz\n").encode(),
                                  b"\x30\x82\x01\x0a" + b"\x00" * 300, ("0" * 64 + "  version\n").encode() * 2000])
def test_the_release_key_signs_nothing_but_an_updates_manifest(rita, junk):
    """A person with the role release cannot have the fleet's release key sign any bytes they like."""
    text, sig = release_request(rita["rita"], "a", "rita", junk)
    with pytest.raises(Refused):
        signer.release_signature("a", text, sig, junk, *parts(junk))
    assert store.log_lines("a")[-1]["result"] == "refused"


def test_an_update_signed_for_one_fleet_is_not_the_others(rita, tmp_path):
    signer.fleet_new("b")
    ssh_b, pub_b = ssh_key(tmp_path / "rita-b")
    signer.person_add("b", "rita", ["release"], pub_b)
    m = a_manifest()
    text, sig = release_request(rita["rita"], "a", "rita", m)
    with pytest.raises(Refused, match="another fleet"):                      # a's request sent to b
        signer.release_signature("b", text, sig, m, *parts(m))
    text, sig = release_request(rita["rita"], "b", "rita", m)               # a's rita is not b's
    with pytest.raises(Refused, match="no key that is listed"):
        signer.release_signature("b", text, sig, m, *parts(m))
    text, sig = release_request(rita["rita"], "a", "rita", m)
    for_a = signer.release_signature("a", text, sig, m, *parts(m))
    text, sig = release_request(ssh_b, "b", "rita", m)
    for_b = signer.release_signature("b", text, sig, m, *parts(m))
    assert verifies("a", m, for_a) and verifies("b", m, for_b)
    assert not verifies("b", m, for_a) and not verifies("a", m, for_b)     # line 13: A's update is not B's
    assert for_a["key_sha256"] != for_b["key_sha256"]


def test_a_fleet_without_a_release_key_signs_no_release(vault, tmp_path):
    old = old_station(tmp_path / "old", release=False)
    signer.move_in("main", old["ca_dir"], None, [], yes=True)
    ssh, pub = ssh_key(tmp_path / "rita")
    signer.person_add("main", "rita", ["release"], pub)
    m = a_manifest()
    text, sig = release_request(ssh, "main", "rita", m)
    with pytest.raises(Refused, match="no release key") as e:
        signer.release_signature("main", text, sig, m, *parts(m))
    assert e.value.status == 409
    with pytest.raises(Refused, match="no release key"):
        signer.release_public_key("main")


def test_no_service_station_or_key_of_the_ground_station_obtains_a_release_signature(rita):
    """Line 13: also when the ground station's own services ask, also with the API key, also at the host."""
    http = TestClient(app)
    m = a_manifest()
    b64 = base64.b64encode(m).decode()
    # a station and a service of the ground station, each signing with its certificate's key
    for role, name in (("station", "station-1"), ("gs", "fleet-gs")):
        key, csr = csr_for(name)
        cert = signer.host_cert("a", name, role, csr)["cert_pem"]
        text, sig = signed(key, "release-signature", "a", name=name, artifact="app-1.2.3-arm64",
                           manifest_sha256=hashlib.sha256(m).hexdigest())
        for body in ({"text": text.decode(), "signature": sig, "manifest": b64},
                     {"text": text.decode(), "signature": sig, "manifest": b64, "cert_pem": cert},
                     {"fleet": "a", "text": text.decode(), "signature": sig, "cert_pem": cert, "manifest": b64}):
            r = http.post("/v1/release-signature", json=body, headers={"X-GS-Key": "any-key", "X-GS-Fleet": "a"})
            assert r.status_code == 422 and "signature" not in r.json(), r.text
        with pytest.raises(Refused):
            signer.release_signature("a", text, sig, m, *parts(m))
    # the API key alone, at any route of the signer
    for path in ("/v1/release-signature", "/v1/board-certificate", "/v1/provision-run", "/v1/renew"):
        r = http.post(path, json={"fleet": "a", "manifest": b64, "artifact": "app-1.2.3-arm64", "role": "release",
                                  "device_id": "rita", "csr_pem": csr_for("rita")[1]}, headers={"X-GS-Key": "any-key"})
        assert r.status_code in (403, 422) and "signature" not in r.json(), (path, r.text)
    assert not [r for r in store.log_lines("a") if r["what"] == "a release signature" and r["result"] == "given"]


def test_the_fleet_owner_reads_the_public_half_at_the_host(rita, capsys):
    from gs_vault import vaultctl
    assert vaultctl.main(["release-key", "a"]) == 0
    out = capsys.readouterr().out
    assert out == (store.fleet_dir("a") / "release" / "release.pub").read_text() and "PRIVATE" not in out


def test_the_routes_for_a_release(rita):
    http = TestClient(app)
    m = a_manifest()
    text, sig = release_request(rita["rita"], "a", "rita", m)
    h, v = parts(m)
    both = {"header": base64.b64encode(h).decode(), "version": base64.b64encode(v).decode()}
    r = http.post("/v1/release-signature", json={"text": text.decode(), "signature": sig,
                                                 "manifest": base64.b64encode(m).decode(), **both}, headers={"X-GS-Fleet": "a"})
    assert r.status_code == 200 and verifies("a", m, r.json())
    key = http.get("/v1/release-key", params={"fleet": "a"}).json()
    assert key["public_key_pem"] == r.json()["public_key_pem"] and key["algorithm"] == "ecdsa-p256-sha256"
    assert sorted(key) == ["algorithm", "fleet", "key_sha256", "public_key_pem", "spare", "spare_key_sha256",
                           "spare_public_key_pem"] and (key["spare"], key["spare_public_key_pem"]) == ("none", "")
    text, sig = release_request(rita["rita"], "a", "rita", m)
    for bad in ("not base64 !", ""):
        r = http.post("/v1/release-signature", json={"text": text.decode(), "signature": sig, "manifest": bad, **both},
                      headers={"X-GS-Fleet": "a"})
        assert r.status_code == 422
