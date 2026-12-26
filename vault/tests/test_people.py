"""People, and a person's certificate for a request signed with their listed SSH key (step 2, lines 6 to 9).

Every SSH key here is made in the test with ssh-keygen, and the requests are signed with `ssh-keygen -Y sign`
as a person's tool does. On step 1's code there is no list of people and no such request: there a person's
certificate was given for the API key (test_the_relay_gives_a_boards_certificate... in test_signer.py)."""
from __future__ import annotations

import io
import json
import subprocess
import time

import pytest
from cryptography import x509
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from conftest import a_run, a_station, board, csr_for, person_request, ssh_key, ssh_sign
from gs_vault import certs, people, signer, store, vaultctl
from gs_vault.store import Refused


@pytest.fixture
def fleet(vault):
    signer.fleet_new("a")
    return "a"


@pytest.fixture
def ada(fleet, tmp_path):
    """ada, an operator of the fleet a, with her key."""
    key, pub = ssh_key(tmp_path / "ada")
    signer.person_add("a", "ada", ["operator"], pub)
    return key


def _cert(out: dict) -> x509.Certificate:
    return x509.load_pem_x509_certificate(out["cert_pem"].encode())


# ---- the list ------------------------------------------------------------------------------------------

def test_a_person_is_listed_with_roles_and_a_key_and_the_deed_is_logged(fleet, tmp_path):
    _, pub = ssh_key(tmp_path / "k")
    p = signer.person_add("a", "ada", ["release", "operator", "operator"], pub)
    assert p["roles"] == ["operator", "release"] and len(p["keys"]) == 1
    assert p["keys"][0]["key"] == " ".join(pub.split()[:2]) and "someone@a-machine" not in json.dumps(p)   # no comment
    assert p["keys"][0]["fingerprint"].startswith("SHA256:")
    f = store.fleet_dir("a") / "people" / "ada.json"
    assert json.loads(f.read_text()) == p and f.stat().st_mode & 0o777 == 0o600
    row = store.log_lines("a")[-1]
    assert (row["what"], row["for"], row["result"], row["person"], row["roles"], row["ssh_key"]) == (
        "a person is listed", "at the host", "given", "ada", ["operator", "release"], p["keys"][0]["fingerprint"])
    assert signer.fleet_state("a")["people"] == 1 and signer.fleet_state("a")["notices"] == []


def test_the_fingerprint_is_the_one_ssh_prints(fleet, tmp_path):
    key, pub = ssh_key(tmp_path / "k")
    shown = subprocess.run(["ssh-keygen", "-l", "-f", f"{key}.pub"], capture_output=True, text=True).stdout.split()[1]
    assert people.fingerprint(people.parse_key(pub)) == shown


@pytest.mark.parametrize("kind", ["ed25519", "ecdsa", "rsa"])
def test_the_usual_kinds_of_key_are_taken_and_prove_a_request(fleet, tmp_path, kind):
    key, pub = ssh_key(tmp_path / "k", kind=kind)
    signer.person_add("a", "ada", ["operator"], pub)
    text, sig, _ = person_request(key, "a", "ada")
    assert signer.person_certificate("a", text, sig)["role"] == "operator"


def test_what_is_no_good_key_is_not_listed(fleet, tmp_path):
    _, pub = ssh_key(tmp_path / "k")
    kind, b64 = pub.split()[:2]
    _, weak = ssh_key(tmp_path / "weak", kind="rsa2048")
    _, other = ssh_key(tmp_path / "other", kind="ecdsa")
    bad = ["", "not a key", f'command="/bin/sh" {kind} {b64}', f"{pub}{other}", f"ssh-dss {b64}", f"{kind} not-base64!",
           f"{kind} {b64[:-8]}", f"ecdsa-sha2-nistp256 {b64}", weak, f"{kind} {'A' * 4000}", f"-----BEGIN OPENSSH PRIVATE KEY-----"]
    for line in bad:
        with pytest.raises(Refused):
            signer.person_add("a", "ada", ["operator"], line)
        assert store.log_lines("a")[-1]["result"] == "refused"
    assert people.everyone("a") == []


@pytest.mark.parametrize("name", ["fleet-gs", "gs-web", "gs.fleet.theia", "localhost", "a b", "ada\n", "ada.", "", "x" * 64])
def test_a_reserved_or_ill_formed_name_is_no_persons(fleet, tmp_path, name):
    _, pub = ssh_key(tmp_path / "k")
    with pytest.raises(Refused):
        signer.person_add("a", name, ["operator"], pub)
    assert people.everyone("a") == []


def test_a_unit_and_a_person_never_share_a_name_either_way(fleet, tmp_path):
    _, pub = ssh_key(tmp_path / "k")
    store.write_unit("a", {"unit": "car7", "state": "active"})
    with pytest.raises(Refused, match="a unit in this fleet's register"):
        signer.person_add("a", "car7", ["operator"], pub)
    with pytest.raises(Refused, match="a unit in this fleet's register"):
        signer.person_add("a", "Car7", ["operator"], pub)                # capitals make no other name
    signer.person_add("a", "ada", ["operator"], pub)
    for name in ("ada", "Ada", "ADA"):
        with pytest.raises(Refused, match="a listed person's name"):   # the other way round, by a station's run
            board("a", name)
        with pytest.raises(Refused, match="a listed person's name"):   # and a station is not named like one
            signer.host_cert("a", name, "station", csr_for(name)[1])
    with pytest.raises(Refused, match="a unit's or a listed person's name"):
        signer.host_cert("a", "car7", "station", csr_for("car7")[1])
    with pytest.raises(Refused, match="only by capitals"):
        signer.person_add("a", "Ada", ["operator"], ssh_key(tmp_path / "k2")[1])


@pytest.mark.parametrize("roles", [[], ["admin"], ["operator", "root"], ["rig"], ["station"], ["gs"]])
def test_roles_are_of_the_three_and_at_least_one(fleet, tmp_path, roles):
    _, pub = ssh_key(tmp_path / "k")
    with pytest.raises(Refused):
        signer.person_add("a", "ada", roles, pub)


def _pub(key) -> str:
    return (key.parent / (key.name + ".pub")).read_text()


def test_one_key_is_one_persons_and_a_person_may_have_a_spare_key(fleet, ada, tmp_path):
    with pytest.raises(Refused, match="listed already, for 'ada'"):
        signer.person_add("a", "bob", ["operator"], _pub(ada))
    spare, spare_pub = ssh_key(tmp_path / "spare")
    with pytest.raises(Refused, match="listed already"):                 # a second key is said as such
        signer.person_add("a", "ada", ["operator"], spare_pub)
    with pytest.raises(Refused, match="changes no roles"):
        signer.person_add("a", "ada", ["release"], spare_pub, another_key=True)
    with pytest.raises(Refused, match="not listed"):
        signer.person_add("a", "bob", [], spare_pub, another_key=True)
    p = signer.person_add("a", "ada", [], spare_pub, another_key=True)
    assert len(p["keys"]) == 2 and p["roles"] == ["operator"]
    assert store.log_lines("a")[-1]["what"] == "a further key of a person"
    for key in (ada, spare):                                              # each of the two proves her
        text, sig, _ = person_request(key, "a", "ada")
        out = signer.person_certificate("a", text, sig)
        assert store.log_lines("a")[-1]["ssh_key"] == people.fingerprint(people.parse_key(_pub(key)))
        assert out["name"] == "ada"
    for i in range(people.MAX_KEYS - 2):
        signer.person_add("a", "ada", [], ssh_key(tmp_path / f"more{i}")[1], another_key=True)
    with pytest.raises(Refused, match="keys already"):
        signer.person_add("a", "ada", [], ssh_key(tmp_path / "one-too-many")[1], another_key=True)


def test_a_key_or_a_person_taken_off_the_list_obtains_nothing_from_then_on(fleet, ada, tmp_path):
    spare, spare_pub = ssh_key(tmp_path / "spare")
    signer.person_add("a", "ada", [], spare_pub, another_key=True)
    fp = people.fingerprint(people.parse_key(spare_pub))
    with pytest.raises(Refused, match="no key with that fingerprint"):
        signer.person_remove("a", "ada", "SHA256:nothing")
    signer.person_remove("a", "ada", fp)
    assert store.log_lines("a")[-1]["what"] == "a person's key is taken off the list"
    text, sig, _ = person_request(spare, "a", "ada")
    with pytest.raises(Refused, match="no key that is listed"):
        signer.person_certificate("a", text, sig)
    with pytest.raises(Refused, match="the last key"):
        signer.person_remove("a", "ada", people.fingerprint(people.parse_key(_pub(ada))))
    text, sig, _ = person_request(ada, "a", "ada")
    assert signer.person_certificate("a", text, sig)["role"] == "operator"       # her first key still does
    signer.person_remove("a", "ada")
    assert people.everyone("a") == [] and store.log_lines("a")[-1]["what"] == "a person is taken off the list"
    text, sig, _ = person_request(ada, "a", "ada")
    with pytest.raises(Refused, match="no key that is listed"):
        signer.person_certificate("a", text, sig)
    with pytest.raises(Refused, match="not listed"):
        signer.person_remove("a", "ada")


def test_the_fleet_owners_commands_for_people(fleet, tmp_path, monkeypatch, capsys):
    _, pub = ssh_key(tmp_path / "k")
    _, pub2 = ssh_key(tmp_path / "k2")

    def run(*argv, stdin=""):
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
        code = vaultctl.main(list(argv))
        return code, capsys.readouterr()
    assert run("person-add", "a", "ada", "--role", "operator", stdin=pub)[0] == 0
    code, out = run("person-add", "a", "bob", "--role", "operator", stdin=pub)        # ada's key again
    assert code == 1 and "one key is one person's" in out.err
    assert run("person-add", "a", "ada", "--another-key", stdin=pub2)[0] == 0
    assert run("person-roles", "a", "ada", "--role", "release", "--role", "service")[0] == 0
    code, out = run("people", "a")
    shown = [json.loads(x) for x in out.out.splitlines()]
    assert code == 0 and [(p["name"], p["roles"], len(p["keys"])) for p in shown] == [("ada", ["release", "service"], 2)]
    assert "AAAA" not in out.out                                  # fingerprints, not the keys
    assert run("person-remove", "a", "ada", "--key", shown[0]["keys"][1])[0] == 0
    assert run("person-remove", "a", "ada")[0] == 0 and run("people", "a")[1].out == ""
    assert run("person-remove", "a", "ada")[0] == 1
    with pytest.raises(SystemExit):                               # a role that is none is not even parsed
        run("person-add", "a", "eve", "--role", "station", stdin=pub)
    whats = [r["what"] for r in store.log_lines("a")][1:]
    assert whats == ["a person is listed", "a person is listed", "a further key of a person", "a person's roles",
                     "a person's key is taken off the list", "a person is taken off the list",
                     "a person is taken off the list"]
    assert all(r["for"] == "at the host" for r in store.log_lines("a"))


# ---- a person's certificate ----------------------------------------------------------------------------

def test_a_person_gets_their_own_certificate_for_a_request_signed_with_their_listed_key(fleet, ada):
    text, sig, key = person_request(ada, "a", "ada")
    out = signer.person_certificate("a", text, sig)
    crt = _cert(out)
    assert certs.signed_by(crt, certs.public_ca("a")) and certs.role_of(crt) == ("operator", "ada")
    assert crt.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == "ada"
    life = crt.not_valid_after_utc - store.now()
    assert 6.99 < life.total_seconds() / 86400 <= 7                                    # 7 days
    assert list(crt.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == [ExtendedKeyUsageOID.CLIENT_AUTH]
    uris = crt.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(
        x509.UniformResourceIdentifier)
    assert uris == ["theia:operator:ada"]                                              # one role, one name
    assert certs.same_public_key(crt.public_key(), key.public_key())
    row = store.log_lines("a")[-1]
    assert (row["what"], row["for"], row["result"], row["serial"]) == ("a person's certificate", "operator ada", "given", out["serial"])
    assert row["ssh_key"] == people.fingerprint(people.parse_key(_pub(ada)))
    assert signer.check("a", out["cert_pem"], ("operator",))["name"] == "ada"          # the page lets it in


def test_the_role_is_one_of_those_listed_and_service_lasts_a_day(fleet, tmp_path):
    key, pub = ssh_key(tmp_path / "k")
    signer.person_add("a", "sam", ["operator", "service", "release"], pub)
    text, sig, _ = person_request(key, "a", "sam", role="service")
    crt = _cert(signer.person_certificate("a", text, sig))
    assert certs.role_of(crt) == ("service", "sam")
    assert 0.99 < (crt.not_valid_after_utc - store.now()).total_seconds() / 86400 <= 1
    assert list(crt.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == [ExtendedKeyUsageOID.CLIENT_AUTH]
    with pytest.raises(Refused, match="operator"):                       # the page is for operators
        signer.check("a", crt.public_bytes(certs.PEM).decode(), ("operator",))
    text, sig, _ = person_request(key, "a", "sam")                       # no role named: operator
    assert signer.person_certificate("a", text, sig)["role"] == "operator"
    for role in ("rig", "gs", "station", "admin", "", 7, ["operator"]):
        text, sig, _ = person_request(key, "a", "sam", role=role)
        with pytest.raises(Refused):
            signer.person_certificate("a", text, sig)
    assert [r["role"] for r in signer.issued("a") if r.get("device_id") == "sam"] == ["service", "operator"]


def test_a_role_that_is_not_listed_for_the_person_is_not_given(fleet, ada):
    text, sig, _ = person_request(ada, "a", "ada", role="service")
    with pytest.raises(Refused, match="'service' is not listed for 'ada'"):
        signer.person_certificate("a", text, sig)
    assert store.log_lines("a")[-1]["for"] == "ada" and store.log_lines("a")[-1]["result"] == "refused"


def test_the_role_release_gives_no_certificate(fleet, tmp_path):
    key, pub = ssh_key(tmp_path / "k")
    signer.person_add("a", "rita", ["release"], pub)
    for role in (None, "release", "operator"):
        text, sig, _ = person_request(key, "a", "rita", role=role)
        with pytest.raises(Refused, match="release gives no certificate"):
            signer.person_certificate("a", text, sig)
    assert signer.issued("a") == []


def test_a_name_that_is_not_listed_and_a_key_that_is_not_theirs_get_the_same_answer(fleet, ada, tmp_path):
    mallory, pub = ssh_key(tmp_path / "mallory")
    answers = set()
    for key, name in ((mallory, "ada"), (mallory, "nobody"), (ada, "bob")):
        text, sig, _ = person_request(key, "a", name)
        with pytest.raises(Refused) as e:
            signer.person_certificate("a", text, sig)
        answers.add((e.value.status, e.value.reason))
        assert store.log_lines("a")[-1]["for"] == "unknown"              # the log does not take the claim for a name
    assert answers == {(403, "no key that is listed for this name in this fleet signed this request")}
    signer.person_add("a", "mallory", ["operator"], pub)                 # listed as herself, she is not ada
    text, sig, _ = person_request(mallory, "a", "ada")
    with pytest.raises(Refused, match="no key that is listed"):
        signer.person_certificate("a", text, sig)
    assert [r["device_id"] for r in signer.issued("a")] == []


def test_a_request_serves_one_purpose_one_fleet_once_and_only_fresh(fleet, ada, tmp_path):
    signer.fleet_new("b")
    signer.person_add("b", "ada", ["operator"], ssh_key(tmp_path / "ada-b")[1])       # ada of b has another key
    # signed for another purpose (the namespace and the text both say so)
    text, sig, _ = person_request(ada, "a", "ada", purpose="release")
    with pytest.raises(Refused, match="another purpose"):
        signer.person_certificate("a", text, sig)
    # the right text, signed in another purpose's namespace
    text, _, _ = person_request(ada, "a", "ada")
    with pytest.raises(Refused, match="no key that is listed"):
        signer.person_certificate("a", text, ssh_sign(ada, "release", text))
    # signed for the fleet a, sent to b; and a's key is not listed in b
    text, sig, _ = person_request(ada, "a", "ada")
    with pytest.raises(Refused, match="another fleet"):
        signer.person_certificate("b", text, sig)
    text, sig, _ = person_request(ada, "b", "ada")
    with pytest.raises(Refused, match="no key that is listed"):
        signer.person_certificate("b", text, sig)
    # changed after it was signed
    text, sig, _ = person_request(ada, "a", "ada")
    with pytest.raises(Refused, match="no key that is listed"):
        signer.person_certificate("a", text.replace(b'"ada"', b'"bob"'), sig)
    with pytest.raises(Refused, match="no key that is listed"):
        signer.person_certificate("a", text + b" ", sig)
    # once
    assert signer.person_certificate("a", text, sig)["name"] == "ada"
    with pytest.raises(Refused, match="once|already"):
        signer.person_certificate("a", text, sig)
    # fresh
    for t in (int(time.time()) - 301, int(time.time()) + 3600):
        text, sig, _ = person_request(ada, "a", "ada", time=t)
        with pytest.raises(Refused, match="not fresh"):
            signer.person_certificate("a", text, sig)
    assert len(signer.issued("a")) == 1 and signer.issued("b") == []


def test_a_request_that_does_not_prove_itself_does_not_use_up_the_nonce(fleet, ada, tmp_path):
    """Otherwise anybody who saw a nonce on its way could spend it before the person's request arrives."""
    mallory, _ = ssh_key(tmp_path / "mallory")
    text, sig, _ = person_request(ada, "a", "ada")
    with pytest.raises(Refused):
        signer.person_certificate("a", text, ssh_sign(mallory, "person-certificate", text))
    assert signer.person_certificate("a", text, sig)["name"] == "ada"


@pytest.mark.parametrize("signature", ["", "AAAA", "-----BEGIN SSH SIGNATURE-----\n", "x" * 9000,
                                       "-----BEGIN SSH SIGNATURE-----\n-f /etc/passwd\n-----END SSH SIGNATURE-----\n"])
def test_what_is_no_ssh_signature_is_refused_before_ssh_keygen_sees_it(fleet, ada, signature, monkeypatch):
    text, _, _ = person_request(ada, "a", "ada")
    monkeypatch.setattr(people, "_ssh_keygen", lambda *a, **k: pytest.fail("ssh-keygen was asked"))
    with pytest.raises(Refused) as e:
        signer.person_certificate("a", text, signature)
    assert e.value.status == 422


def test_the_text_is_small_and_names_a_person(fleet, ada):
    text, sig, _ = person_request(ada, "a", "ada", padding="x" * 9000)
    with pytest.raises(Refused) as e:
        signer.person_certificate("a", text, sig)
    assert e.value.status == 413
    for name in (None, 7, "ada\n", "a b", "../ada", "ada/../bob"):
        text, sig, _ = person_request(ada, "a", "ada")
        body = json.loads(text)
        body["name"] = name
        text = json.dumps({k: v for k, v in body.items() if v is not None}).encode()
        with pytest.raises(Refused):
            signer.person_certificate("a", text, ssh_sign(ada, "person-certificate", text))
    assert signer.issued("a") == []


def test_the_certificate_request_must_be_for_the_persons_name_and_carry_a_good_key(fleet, ada):
    _, bobs = csr_for("bob")
    text, sig, _ = person_request(ada, "a", "ada", csr_pem=bobs)             # ada signs a request for "bob"
    with pytest.raises(Refused, match="CN must equal"):
        signer.person_certificate("a", text, sig)
    text, sig, _ = person_request(ada, "a", "ada", csr_pem=7)
    with pytest.raises(Refused, match="csr_pem"):
        signer.person_certificate("a", text, sig)
    assert signer.issued("a") == []


def test_a_person_whose_name_became_a_units_gets_no_certificate(fleet, ada):
    store.write_unit("a", {"unit": "ada", "state": "active"})                # written by other means than the deed
    text, sig, _ = person_request(ada, "a", "ada")
    with pytest.raises(Refused, match="a unit's"):
        signer.person_certificate("a", text, sig)


def test_without_ssh_keygen_nobody_is_let_through(fleet, ada, monkeypatch):
    text, sig, _ = person_request(ada, "a", "ada")
    monkeypatch.setattr(people.shutil, "which", lambda _n: None)
    with pytest.raises(Refused) as e:
        signer.person_certificate("a", text, sig)
    assert e.value.status == 503


# ---- a key that writes its curve out in numbers (theia's and revisor's point) ---------------------------

def _explicit_curve_request(tmp_path, name: str) -> str:
    key = tmp_path / "explicit.key"
    subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-param_enc", "explicit",
                    "-out", str(key)], check=True, capture_output=True)
    r = subprocess.run(["openssl", "req", "-new", "-key", str(key), "-subj", f"/CN={name}"], check=True, capture_output=True)
    return r.stdout.decode()


def test_a_request_whose_key_writes_its_curve_in_numbers_is_refused_everywhere(fleet, ada, tmp_path):
    csr = _explicit_curve_request(tmp_path, "unit-3")
    # it IS such a request, and the library reads it without a word:
    loaded = x509.load_pem_x509_csr(csr.encode())
    assert loaded.is_signature_valid and certs._key_parameters_tag(loaded.tbs_certrequest_bytes) == 0x30
    assert certs._key_parameters_tag(x509.load_pem_x509_csr(csr_for("unit-3")[1].encode()).tbs_certrequest_bytes) == 0x06
    with pytest.raises(Refused, match="curve by its name"):
        signer.board_certificate("a", unit="unit-3", csr_pem=csr, **a_run("a", a_station("a"), ["unit-3"]))
    with pytest.raises(Refused, match="curve by its name"):
        signer.host_cert("a", "unit-3", "station", csr)
    text, sig, _ = person_request(ada, "a", "ada", csr_pem=_explicit_curve_request(tmp_path / "..", "ada"))
    with pytest.raises(Refused, match="curve by its name"):
        signer.person_certificate("a", text, sig)
    assert [r["role"] for r in signer.issued("a")] == ["station"]     # (the station of this test, and nothing more)


@pytest.mark.parametrize("junk", [b"", b"\x30", b"\x30\x82\xff\xff", b"\x30\x03\x02\x01\x00", bytes(range(40))])
def test_the_small_reader_of_a_requests_key_never_takes_junk_for_a_named_curve(junk):
    assert certs._key_parameters_tag(junk) != 0x06
