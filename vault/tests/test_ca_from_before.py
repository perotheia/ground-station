"""A fleet CA whose certificate was made before the signer wrote the key identifier (found on a real station
with Python 3.14, step 1). The signer changes nothing of it by itself; the fleet owner's deed writes it anew."""
from __future__ import annotations

import pytest

from conftest import csr_for
from gs_vault import certs, store, vaultctl


def test_a_ca_from_before_is_written_anew_only_by_the_hosts_deed(tmp_path, vault, caplog, capsys):
    """A fleet whose CA certificate has no key identifier (made before this). The signer changes nothing of it
    by itself: it signs as before and says at its start what to do. The host's command replaces the
    certificate by one for the same key, name and dates and keeps the former file; what was signed before
    still verifies, and what is signed after verifies with the former file too."""
    import datetime as dt
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    d = vault / "main" / "ca"
    d.mkdir(parents=True)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "perotheia fleet CA"),
                      x509.NameAttribute(NameOID.ORGANIZATION_NAME, "perotheia fleet")])
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    former = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
              .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=30))
              .not_valid_after(now + dt.timedelta(days=3000))
              .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
              .sign(key, hashes.SHA256()))
    (d / "ca.key").write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                 serialization.NoEncryption()))
    (d / "ca.crt").write_bytes(former.public_bytes(serialization.Encoding.PEM))
    key_file_before = (d / "ca.key").read_bytes()
    old_leaf_key = ec.generate_private_key(ec.SECP256R1())
    old_leaf = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "unit-old")]))
                .issuer_name(name).public_key(old_leaf_key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=30))
                .sign(key, hashes.SHA256()))

    ca_file_before = (d / "ca.crt").read_bytes()
    # the signer signs with the CA as it is, and touches nothing of it
    certs.issue("main", "unit-0000", "rig", csr_for("unit-0000")[1], days=90)
    assert certs.ca_names_its_key("main") is False
    assert (d / "ca.crt").read_bytes() == ca_file_before and not (d / "ca.crt.before-key-id").exists()
    # at its start it says so, with the command
    import asyncio
    import logging
    from gs_vault import app as vault_app

    async def start():
        async with vault_app._lifespan(vault_app.app):
            pass
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        asyncio.run(start())
    assert "vaultctl ca-key-id main" in caplog.text and (d / "ca.crt").read_bytes() == ca_file_before
    # the fleet owner's deed at the host
    assert vaultctl.main(["ca-key-id", "main"]) == 0
    assert certs.ca_names_its_key("main") is True
    capsys.readouterr()
    assert vaultctl.main(["ca-key-id", "main"]) == 0            # once: a second time there is nothing to do
    assert "nothing to do" in capsys.readouterr().out

    new_leaf = x509.load_pem_x509_certificate(
        certs.issue("main", "unit-0001", "rig", csr_for("unit-0001")[1], days=90)["cert_pem"].encode())
    now_ca = x509.load_pem_x509_certificate((d / "ca.crt").read_bytes())
    assert now_ca.extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
    assert now_ca.public_key().public_numbers() == former.public_key().public_numbers()      # the same key
    assert (now_ca.subject, now_ca.not_valid_before_utc, now_ca.not_valid_after_utc) == (
        former.subject, former.not_valid_before_utc, former.not_valid_after_utc)
    assert (d / "ca.crt.before-key-id").read_bytes() == former.public_bytes(serialization.Encoding.PEM)
    for ca in (former, now_ca):                      # both files verify what was signed before and after
        old_leaf.verify_directly_issued_by(ca)
        new_leaf.verify_directly_issued_by(ca)
    # the same, as a TLS library sees it (openssl's chain check), where openssl is there
    import shutil
    import subprocess
    if shutil.which("openssl"):
        (tmp_path / "former.crt").write_bytes(former.public_bytes(serialization.Encoding.PEM))
        (tmp_path / "new-leaf.crt").write_bytes(new_leaf.public_bytes(serialization.Encoding.PEM))
        (tmp_path / "old-leaf.crt").write_bytes(old_leaf.public_bytes(serialization.Encoding.PEM))

        def verify(ca: str, leaf: str, *flags: str) -> int:
            return subprocess.run(["openssl", "verify", *flags, "-CAfile", str(ca), str(tmp_path / leaf)],
                                  capture_output=True).returncode
        assert verify(tmp_path / "former.crt", "new-leaf.crt") == 0          # a board's old copy, a new certificate
        assert verify(d / "ca.crt", "old-leaf.crt") == 0                     # the new file, an old certificate
        assert verify(d / "ca.crt", "new-leaf.crt", "-x509_strict") == 0     # a strict client with the new file
        assert verify(tmp_path / "former.crt", "new-leaf.crt", "-x509_strict") != 0   # ...and why it needs the new file
    again = (d / "ca.crt").read_bytes()
    certs.issue("main", "unit-0002", "rig", csr_for("unit-0002")[1], days=90)
    assert (d / "ca.crt").read_bytes() == again       # once, not at every load
    assert (d / "ca.key").read_bytes() == key_file_before      # the CA's key is not touched


def _a_ca_from_before(d, *, issuer_key=None, issuer_cn=None, key_file_of=None):
    """Write ca.key and a ca.crt without key identifier into d. issuer_*: signed by another authority.
    key_file_of: ca.key holds this other key (the two files do not belong together)."""
    import datetime as dt
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    d.mkdir(parents=True, exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "perotheia fleet CA")])
    issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer_cn)]) if issuer_cn else name
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    crt = (x509.CertificateBuilder().subject_name(name).issuer_name(issuer).public_key(key.public_key())
           .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
           .not_valid_after(now + dt.timedelta(days=300))
           .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
           .sign(issuer_key or key, hashes.SHA256()))
    (d / "ca.key").write_bytes((key_file_of or key).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    (d / "ca.crt").write_bytes(crt.public_bytes(serialization.Encoding.PEM))


def _refused_and_untouched(d, capsys, match: str) -> None:
    before = {p.name: p.read_bytes() for p in d.iterdir()}
    with pytest.raises(ValueError, match=match):
        certs.rewrite_ca_certificate("main")
    assert vaultctl.main(["ca-key-id", "main"]) == 1 and match in capsys.readouterr().err
    assert {p.name: p.read_bytes() for p in d.iterdir()} == before          # nothing changed, nothing added
    last = store.log_lines("main")[-1]                                      # and the refused deed is a line
    assert (last["result"], last["for"]) == ("refused", "at the host") and match in last["reason"]


def test_a_ca_that_another_authority_signed_is_not_written_anew(vault, capsys):
    """It would become self-signed, and no copy of it on a board would match any more."""
    from cryptography.hazmat.primitives.asymmetric import ec
    _a_ca_from_before(vault / "main" / "ca", issuer_key=ec.generate_private_key(ec.SECP256R1()), issuer_cn="a company's root")
    _refused_and_untouched(vault / "main" / "ca", capsys, "not self-signed")


def test_a_ca_whose_own_signature_does_not_verify_is_not_written_anew(vault, capsys):
    """Issuer and subject are the same name, but another key signed it."""
    from cryptography.hazmat.primitives.asymmetric import ec
    _a_ca_from_before(vault / "main" / "ca", issuer_key=ec.generate_private_key(ec.SECP256R1()))
    _refused_and_untouched(vault / "main" / "ca", capsys, "not self-signed")


def test_a_certificate_that_is_not_the_key_files_is_not_written_anew(vault, capsys):
    """ca.crt and ca.key do not belong together: a certificate for the other key would match no board's copy."""
    from cryptography.hazmat.primitives.asymmetric import ec
    _a_ca_from_before(vault / "main" / "ca", key_file_of=ec.generate_private_key(ec.SECP256R1()))
    _refused_and_untouched(vault / "main" / "ca", capsys, "not the certificate of ca.key")


def test_a_station_with_a_new_ca_is_told_nothing(vault, caplog):
    import asyncio
    import logging
    from gs_vault import app as vault_app, signer

    async def start():
        async with vault_app._lifespan(vault_app.app):
            pass
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        asyncio.run(start())                                        # no fleet yet, and asking makes none
        assert list(vault.iterdir()) == []
        signer.fleet_new("main")
        asyncio.run(start())
    # nothing about its CA; that nobody is listed yet is said until the first person is
    assert [r.getMessage().split(":")[1].split(",")[0].strip() for r in caplog.records] == ["nobody is listed for this fleet"]
