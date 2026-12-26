"""A request proves itself; the signer gives each caller its own kind and nothing else (step 2, lines 2, 3, 18)."""
from __future__ import annotations

import base64
import datetime as dt
import json
import time

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from conftest import RELAY_KEY, csr_for, new_key, signed
from gs_vault import certs, signer, store
from gs_vault.store import Refused


@pytest.fixture
def station(vault):
    """Fleet `a` with a station that holds its certificate, as the fleet owner made it at the host."""
    signer.fleet_new("a")
    key, csr = csr_for("station-1")
    return key, signer.host_cert("a", "station-1", "station", csr)["cert_pem"]


def renewal(key, fleet="a", name="station-1", **over):
    _, csr = csr_for(name, key)
    return signed(key, over.pop("purpose", "renew"), fleet, csr_pem=csr, **over)


def test_a_certificate_is_its_fleets_and_no_other_fleets(station):
    signer.fleet_new("b")
    _, cert = station
    assert signer.check("a", cert) == {"fleet": "a", "name": "station-1", "role": "station",
                                       "serial": signer.check("a", cert)["serial"]}
    with pytest.raises(Refused) as e:
        signer.check("b", cert)
    assert "not a certificate of the fleet 'b'" in e.value.reason


def test_a_certificate_out_of_its_time_or_struck_is_refused(station, vault, monkeypatch):
    _, cert = station
    serial = signer.check("a", cert)["serial"]
    (vault / "a/register/struck").write_text(serial.upper() + "  struck by the fleet owner\n")
    with pytest.raises(Refused, match="struck"):
        signer.check("a", cert)
    (vault / "a/register/struck").unlink()
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=91)
    monkeypatch.setattr(store, "now", lambda: later)
    with pytest.raises(Refused, match="not in its time"):
        signer.check("a", cert)


def test_a_certificate_that_only_carries_a_fleets_names_is_not_the_fleets(station):
    """Signed by a key of the caller's own, with the fleet CA's name as issuer: the signature decides."""
    signer.fleet_new("b")
    key = new_key()
    ca = certs.public_ca("a")
    now = dt.datetime.now(dt.timezone.utc)
    forged = (x509.CertificateBuilder().subject_name(ca.subject).issuer_name(ca.subject).public_key(key.public_key())
              .serial_number(1).not_valid_before(now - dt.timedelta(minutes=1)).not_valid_after(now + dt.timedelta(days=1))
              .add_extension(x509.SubjectAlternativeName([x509.UniformResourceIdentifier("theia:station:station-1")]),
                             critical=False).sign(key, hashes.SHA256()))
    with pytest.raises(Refused, match="not a certificate of the fleet"):
        signer.check("a", forged.public_bytes(certs.PEM).decode())


def test_a_station_renews_its_own_certificate_with_a_request_it_signed(station):
    key, cert = station
    text, sig = renewal(key)
    out = signer.renew("a", text, sig, cert)
    new = x509.load_pem_x509_certificate(out["cert_pem"].encode())
    assert certs.role_of(new) == ("station", "station-1") and certs.signed_by(new, certs.public_ca("a"))
    assert out["serial"] != signer.check("a", cert)["serial"]
    last = store.log_lines("a")[-1]
    assert (last["result"], last["for"], last["serial"]) == ("given", "station station-1", out["serial"])


def test_a_signed_request_passes_once(station):
    key, cert = station
    text, sig = renewal(key)
    signer.renew("a", text, sig, cert)
    with pytest.raises(Refused, match="used already"):
        signer.renew("a", text, sig, cert)
    assert store.log_lines("a")[-1]["result"] == "refused" and "used already" in store.log_lines("a")[-1]["reason"]


def test_a_request_signed_for_another_purpose_or_fleet_is_refused(station):
    key, cert = station
    signer.fleet_new("b")
    for text, sig in (renewal(key, purpose="provision-run"), renewal(key, purpose=""), renewal(key, fleet="b")):
        with pytest.raises(Refused, match="another (purpose|fleet)"):
            signer.renew("a", text, sig, cert)
    text, sig = renewal(key)                     # a good request for a, carried to b
    with pytest.raises(Refused, match="not a certificate of the fleet 'b'"):
        signer.renew("b", text, sig, cert)


@pytest.mark.parametrize("shift", [-signer.FRESH_S - 5, signer.AHEAD_S + 30])
def test_a_request_that_is_not_fresh_is_refused(station, shift):
    key, cert = station
    _, csr = csr_for("station-1", key)
    body = {"purpose": "renew", "fleet": "a", "time": int(time.time()) + shift, "nonce": "n" * 20, "csr_pem": csr}
    text = json.dumps(body).encode()
    sig = base64.b64encode(key.sign(text, ec.ECDSA(hashes.SHA256()))).decode()
    with pytest.raises(Refused, match="not fresh"):
        signer.renew("a", text, sig, cert)


@pytest.mark.parametrize("bad", [{"time": "now"}, {"time": True}, {"time": 1.5}, {"nonce": "short"},
                                 {"nonce": "x" * 65}, {"nonce": "has space in it ok?"}, {"nonce": 7}])
def test_time_and_nonce_have_one_form(station, bad):
    key, cert = station
    body = {"purpose": "renew", "fleet": "a", "time": int(time.time()), "nonce": "n" * 20, **bad}
    text = json.dumps(body).encode()
    sig = base64.b64encode(key.sign(text, ec.ECDSA(hashes.SHA256()))).decode()
    with pytest.raises(Refused):
        signer.renew("a", text, sig, cert)


def test_a_text_changed_after_the_signing_or_signed_by_another_key_is_refused(station):
    key, cert = station
    text, sig = renewal(key)
    with pytest.raises(Refused, match="not this certificate's"):
        signer.renew("a", text.replace(b'"purpose"', b' "purpose"'), sig, cert)
    text, sig = renewal(new_key())               # the thief has the certificate, not its key
    with pytest.raises(Refused, match="not this certificate's"):
        signer.renew("a", text, sig, cert)
    with pytest.raises(Refused, match="base64"):
        signer.renew("a", text, "not base64 !", cert)


def test_a_refused_signature_does_not_use_up_the_request(station):
    """Who cannot sign cannot burn another's request either: the nonce is taken after the signature holds."""
    key, cert = station
    text, sig = renewal(key)
    with pytest.raises(Refused):
        signer.renew("a", text, base64.b64encode(b"x" * 70).decode(), cert)
    assert signer.renew("a", text, sig, cert)["role"] == "station"


def test_a_renewal_is_for_the_same_name_and_role_only(station):
    key, cert = station
    other, csr = csr_for("station-2")
    text, sig = signed(key, "renew", "a", csr_pem=csr)
    with pytest.raises(Refused, match="CN must equal"):
        signer.renew("a", text, sig, cert)
    text, sig = signed(key, "renew", "a", csr_pem=csr_for("station-1", key)[1], role="gs", name="fleet-gs")
    out = signer.renew("a", text, sig, cert)     # fields a caller adds change nothing of what is given
    assert (out["role"], out["device_id"]) == ("station", "station-1")


def test_a_board_or_a_person_renews_nothing_and_the_pages_certificate_is_the_hosts(station, tmp_path):
    from conftest import person_request, ssh_key
    key, csr = csr_for("rig-1")
    board = signer.relay_sign("a", "rig-1", "rig", csr, key=RELAY_KEY)["cert_pem"]
    ssh, pub = ssh_key(tmp_path / "ssh")
    signer.person_add("a", "operator-1", ["operator"], pub)
    text, sig, pkey = person_request(ssh, "a", "operator-1")
    person = signer.person_certificate("a", text, sig)["cert_pem"]
    for k, name, cert in ((key, "rig-1", board), (pkey, "operator-1", person)):
        text, sig = renewal(k, name=name)
        with pytest.raises(Refused, match="a service's or a station's"):
            signer.renew("a", text, sig, cert)
    d = signer.web_cert("a", [], [], tmp_path / "web-tls")
    from cryptography.hazmat.primitives import serialization
    key = serialization.load_pem_private_key((d / "web.key").read_bytes(), None)
    text, sig = renewal(key, name="gs-web")
    with pytest.raises(Refused, match="made at the host"):
        signer.renew("a", text, sig, (d / "web.crt").read_text())


def test_every_signature_and_every_refusal_is_a_line_of_the_log(station):
    key, cert = station
    text, sig = renewal(key)
    signer.renew("a", text, sig, cert)
    with pytest.raises(Refused):
        signer.renew("a", text, sig, cert)
    rows = store.log_lines("a")
    assert [r["result"] for r in rows] == ["given", "given", "given", "refused"]
    assert all({"time", "what", "for", "result"} <= set(r) for r in rows) and rows[-1]["reason"]
    assert [r["serial"] for r in signer.issued("a")] == [rows[1]["serial"], rows[2]["serial"]]
    assert "PRIVATE KEY" not in (store.fleet_dir("a") / "log").read_text()


def test_the_memory_of_used_requests_forgets_what_is_too_old_to_pass_anyway(station, vault):
    store.once("a", "n" * 20, keep_s=-1)
    store.once("a", "m" * 20, keep_s=600)
    assert len(list((vault / "a/seen").iterdir())) == 1      # the old one was dropped at the next use
    with pytest.raises(Refused):
        store.once("a", "m" * 20, keep_s=600)


def test_the_relay_gives_a_boards_certificate_at_the_hosts_door_and_nothing_else(station):
    """Until sec/G4a. A person's certificate is not given on the API's word any more: by no door, for no key,
    for no role of a person (step 2, line 9, for people)."""
    ok = signer.relay_sign("a", "unit-7", "rig", csr_for("unit-7")[1], key=RELAY_KEY)
    assert ok["role"] == "rig" and store.log_lines("a")[-1]["for"] == "rig unit-7, at the host's door"
    for name, role, door, caller in (("ada", "operator", "", ""), ("ada", "operator", "page", "ada"),
                                     ("ada", "service", "", ""), ("ada", "release", "", ""),
                                     ("bob", "operator", "page", "ada"), ("unit-8", "rig", "page", "ada"),
                                     ("ada", "operator", "page", ""), ("fleet-gs", "gs", "", ""),
                                     ("station-9", "station", "", ""), ("gs-web", "rig", "", ""),
                                     ("localhost", "operator", "", ""), ("unit-8", "admin", "", "")):
        with pytest.raises(Refused):
            signer.relay_sign("a", name, role, csr_for(name)[1], door=door, caller=caller, key=RELAY_KEY)
        assert store.log_lines("a")[-1]["result"] == "refused"


def test_the_relay_signs_for_who_holds_the_api_key_and_for_nobody_else(station, monkeypatch):
    """theia's review: without this, whatever stands on the signer's network had an operator's certificate
    for the asking. As in step 1, the key is asked for; with no key in the signer's hands the relay is shut."""
    for key in ("", "another-key", RELAY_KEY + "x", RELAY_KEY[:-1]):
        with pytest.raises(Refused) as e:
            signer.relay_sign("a", "unit-6", "rig", csr_for("unit-6")[1], key=key)
        assert e.value.status == 401 and store.log_lines("a")[-1]["result"] == "refused"
    monkeypatch.delenv("GS_API_KEY")
    with pytest.raises(Refused) as e:
        signer.relay_sign("a", "unit-1", "rig", csr_for("unit-1")[1], key="")
    assert e.value.status == 503
    assert not [r for r in signer.issued("a") if r.get("device_id") in ("unit-6", "unit-1")]


@pytest.mark.parametrize("name", ["fleet-gs\n", "gs-web\n", "docker.mender.io\n", "unit-1\n", "\nunit-1", "unit\n-1"])
@pytest.mark.parametrize("role", ["rig"])
def test_a_name_with_a_line_break_is_not_a_name(station, name, role):
    """A pattern's `$` matches before a line end: "fleet-gs" with a line break behind it walked past the
    reserved names. The whole text must be the name."""
    from conftest import new_key
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.x509.oid import NameOID
    key = new_key()
    csr = (x509.CertificateSigningRequestBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
           .sign(key, hashes.SHA256()).public_bytes(certs.PEM).decode())
    before = len(signer.issued("a"))
    with pytest.raises(Refused):
        signer.relay_sign("a", name, role, csr, key=RELAY_KEY)
    with pytest.raises(Refused):
        signer.host_cert("a", name, "station", csr)
    assert len(signer.issued("a")) == before
    assert not store.good_unit_name(name) and not certs.well_formed(name)


def test_a_nonce_or_a_fleets_name_with_a_line_break_is_refused(station):
    key, cert = station
    _, csr = csr_for("station-1", key)
    body = {"purpose": "renew", "fleet": "a", "time": int(time.time()), "nonce": "n" * 20 + "\n", "csr_pem": csr}
    text = json.dumps(body).encode()
    sig = base64.b64encode(key.sign(text, ec.ECDSA(hashes.SHA256()))).decode()
    with pytest.raises(Refused, match="nonce"):
        signer.renew("a", text, sig, cert)
    for fleet in ("a\n", "b\n"):
        with pytest.raises(Refused):
            signer.fleet_new(fleet)
        with pytest.raises(Refused):
            signer.check(fleet, cert)
    assert store.fleets() == ["a"]


def test_a_strike_is_a_number_however_it_is_written(station, vault):
    """openssl prints a serial with colons, in capitals, with 0x or a nought in front: each strikes."""
    _, cert = station
    serial = signer.check("a", cert)["serial"]
    f = vault / "a/register/struck"
    forms = [serial, serial.upper(), "0x" + serial, "0X" + serial.upper(), "0" + serial, "000" + serial,
             ":".join(("0" * (len(serial) % 2) + serial)[i:i + 2] for i in range(0, len(serial) + len(serial) % 2, 2)).upper()]
    for form in forms:
        f.write_text("# struck by the fleet owner\n\n" + form + "   ada left the fleet\n")
        with pytest.raises(Refused, match="struck"):
            signer.check("a", cert)
    f.write_text("1\n")                                     # another certificate's: this one passes
    assert signer.check("a", cert)["serial"] == serial


@pytest.mark.parametrize("line", ["ruth", "serial=1a2b", "1a2b,3c4d", "0x", "--", "zz 1a2b"])
def test_a_line_of_the_strikes_that_is_no_number_lets_nobody_in(station, vault, line):
    _, cert = station
    (vault / "a/register/struck").write_text(line + "\n")
    with pytest.raises(Refused) as e:
        signer.check("a", cert)
    assert e.value.status == 503 and "no serial number" in e.value.reason
