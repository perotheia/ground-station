"""Fleets, their CAs and the certificates made at the host (step 2, lines 1 to 4)."""
from __future__ import annotations

import datetime as dt
import ssl
import stat

import pytest
from cryptography import x509
from cryptography.x509.oid import ExtendedKeyUsageOID

from conftest import csr_for
from gs_vault import certs, signer, store
from gs_vault.store import AT_THE_HOST, Refused


def test_a_new_fleet_has_its_own_ca_and_release_key(vault):
    s = signer.fleet_new("a")
    assert s["ca_name"] == "perotheia fleet CA a" and s["release_key"] and s["default"] and s["units"] == 0
    for f in ("ca/ca.key", "ca/ca.crt", "release/release.key", "release/release.pub"):
        p = vault / "a" / f
        assert p.exists() and stat.S_IMODE(p.stat().st_mode) == 0o600
    assert stat.S_IMODE((vault / "a").stat().st_mode) == 0o700
    assert [(r["what"], r["for"], r["result"]) for r in store.log_lines("a")] == [
        ("a new fleet: its CA and its release key", AT_THE_HOST, "given")]


def test_two_fleets_have_two_cas_with_two_names_and_two_release_keys(vault):
    signer.fleet_new("a"), signer.fleet_new("b")
    assert store.fleets() == ["a", "b"] and store.default_fleet() == "a"
    ca_a, ca_b = certs.public_ca("a"), certs.public_ca("b")
    assert ca_a.subject != ca_b.subject and not certs.same_public_key(ca_a.public_key(), ca_b.public_key())
    assert (vault / "a/release/release.pub").read_bytes() != (vault / "b/release/release.pub").read_bytes()


def test_a_new_fleets_ca_has_no_end_and_a_strict_library_takes_it(vault, tmp_path):
    """A board's certificate is for the board's life; under a CA that ends, every board is refused that day."""
    import shutil
    import subprocess
    s = signer.fleet_new("a")
    assert s["ca_not_after"] == "9999-12-31T23:59:59+00:00"
    leaf = tmp_path / "leaf.crt"
    leaf.write_text(signer.host_cert("a", "station-1", "station", csr_for("station-1")[1])["cert_pem"])
    if shutil.which("openssl"):
        r = subprocess.run(["openssl", "verify", "-x509_strict", "-CAfile", str(vault / "a/ca/ca.crt"), str(leaf)],
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr


def test_a_fleet_is_made_once(vault):
    signer.fleet_new("a")
    before = (vault / "a/ca/ca.crt").read_bytes()
    with pytest.raises(Refused) as e:
        signer.fleet_new("a")
    assert e.value.status == 409 and (vault / "a/ca/ca.crt").read_bytes() == before


@pytest.mark.parametrize("name", ["", "A", "a.b", "a/b", "../a", "a.incoming", "-a", "a-", "a" * 33, "a b", "a_b", ".default-fleet", "a\n", "\na"])
def test_a_fleets_name_is_a_small_dns_label(vault, name):
    with pytest.raises(Refused):
        signer.fleet_new(name)
    assert store.fleets() == []


def test_no_fleets_name_can_be_a_file_of_the_vaults_own(vault):
    signer.fleet_new("default-fleet"), signer.fleet_new("b")
    assert store.fleets() == ["b", "default-fleet"] and store.default_fleet() == "default-fleet"


def test_a_deed_cut_off_before_its_last_step_leaves_no_fleet_and_is_begun_anew(vault):
    (vault / "a.incoming" / "ca").mkdir(parents=True)
    (vault / "a.incoming" / "ca" / "ca.crt").write_text("half")
    assert store.fleets() == []                       # the signer has no such fleet
    signer.fleet_new("a")
    assert store.fleets() == ["a"] and not (vault / "a.incoming").exists()


def test_the_ca_names_its_key_so_that_a_strict_client_takes_the_fleets_certificates(vault, tmp_path):
    signer.fleet_new("a")
    ctx = ssl.create_default_context(cafile=str(vault / "a/ca/ca.crt"))
    ctx.verify_flags |= ssl.VERIFY_X509_STRICT
    assert certs.ca_names_its_key("a") and ctx.cert_store_stats()["x509_ca"] == 1


def test_the_ground_stations_and_a_stations_certificate_are_made_at_the_host(vault):
    signer.fleet_new("a")
    _, csr = csr_for("fleet-gs")
    gs = x509.load_pem_x509_certificate(signer.host_cert("a", "fleet-gs", "gs", csr)["cert_pem"].encode())
    assert certs.role_of(gs) == ("gs", "fleet-gs") and certs.signed_by(gs, certs.public_ca("a"))
    _, csr = csr_for("station-1")
    st = signer.host_cert("a", "station-1", "station", csr)
    assert st["role"] == "station" and st["fleet"] == "a"
    days = (dt.datetime.fromisoformat(st["not_after"]) - dt.datetime.now(dt.timezone.utc)).days
    assert 88 <= days <= 90
    assert [r["for"] for r in store.log_lines("a")[1:]] == [AT_THE_HOST, AT_THE_HOST]


@pytest.mark.parametrize("role", ["rig", "operator", "release", "ca", ""])
def test_the_hosts_command_gives_only_the_hosts_roles(vault, role):
    signer.fleet_new("a")
    with pytest.raises(Refused):
        signer.host_cert("a", "unit-1", role, csr_for("unit-1")[1])


@pytest.mark.parametrize("name", ["gs-web", "localhost", "docker.mender.io", "fleet.theia", "x.fleet.theia",
                                  "a.gs.fleet.theia", "x.localhost", "fleet-gs"])
def test_a_station_cannot_carry_a_name_of_a_server_of_the_ground_station(vault, name):
    signer.fleet_new("a")
    with pytest.raises(Refused):
        signer.host_cert("a", name, "station", csr_for(name)[1])
    last = store.log_lines("a")[-1]
    assert (last["result"], last["for"], last["device_id"]) == ("refused", AT_THE_HOST, name)


def test_the_pages_certificate_is_a_servers_only_and_answers_by_the_fleets_name(vault, tmp_path):
    signer.fleet_new("a")
    d = signer.web_cert("a", ["gs.example"], ["192.0.2.7"], tmp_path / "web-tls")
    assert d == tmp_path / "web-tls" / "a" and sorted(p.name for p in d.iterdir()) == ["ca.crt", "web.crt", "web.key"]
    assert (tmp_path / "web-tls" / "default-fleet").read_text() == "a\n"
    c = x509.load_pem_x509_certificate((d / "web.crt").read_bytes())
    assert list(c.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == [ExtendedKeyUsageOID.SERVER_AUTH]
    san = c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert {"a.gs.fleet.theia", "gs.fleet.theia", "localhost", "gs.example"} <= set(san.get_values_for_type(x509.DNSName))
    assert (d / "ca.crt").read_bytes() == (vault / "a/ca/ca.crt").read_bytes()
    assert stat.S_IMODE((d / "web.key").stat().st_mode) == 0o600
    # and from now on nobody else gets one of the page's names
    assert certs.reserved_name("gs.example") and certs.reserved_name("192.0.2.7")


@pytest.mark.parametrize("names, ips", [(["not a name"], []), ([], ["not-an-address"]), (["gs.example."], [])])
def test_the_pages_certificate_is_not_made_for_a_bad_name_or_address(vault, tmp_path, names, ips):
    signer.fleet_new("a")
    with pytest.raises(Refused):
        signer.web_cert("a", names, ips, tmp_path / "web-tls")
    assert not (tmp_path / "web-tls").exists()


def test_what_is_shown_of_a_fleet_is_public(vault):
    signer.fleet_new("a")
    s = signer.fleets_state()
    assert [x["fleet"] for x in s] == ["a"] and s[0]["spare"] == "none" and s[0]["people"] == 0
    assert s[0]["notices"] == [signer.NO_PEOPLE.replace("FLEET", "a")]        # until the first person is listed
    assert "PRIVATE" not in repr(s)


def test_a_ca_from_before_without_a_key_identifier_is_said_and_written_anew_only_by_the_deed(vault):
    signer.fleet_new("a")
    key, crt = certs._private_ca("a")
    from cryptography.hazmat.primitives import hashes
    old = (x509.CertificateBuilder().subject_name(crt.subject).issuer_name(crt.subject).public_key(key.public_key())
           .serial_number(x509.random_serial_number()).not_valid_before(crt.not_valid_before_utc)
           .not_valid_after(crt.not_valid_after_utc)
           .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True).sign(key, hashes.SHA256()))
    (vault / "a/ca/ca.crt").write_bytes(old.public_bytes(certs.PEM))
    before = (vault / "a/ca/ca.crt").read_bytes()
    s = signer.fleet_state("a")
    assert not s["ca_names_its_key"] and "vaultctl ca-key-id a" in " ".join(s["notices"])
    assert (vault / "a/ca/ca.crt").read_bytes() == before             # showing changes nothing
    assert "anew for the same key" in signer.ca_key_id("a")
    new = certs.public_ca("a")
    assert certs.ca_names_its_key("a") and certs.same_public_key(new.public_key(), key.public_key())
    assert (new.subject, new.not_valid_after_utc) == (crt.subject, crt.not_valid_after_utc)
    assert (vault / "a/ca/ca.crt.before-key-id").read_bytes() == before
    assert "nothing to do" in signer.ca_key_id("a")
