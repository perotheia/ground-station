"""tools/station.py: the station's key stays on the station, its certificate is kept only when it is for that
key and a station's, and the run it signs is one the signer takes (work item G4a). Through the real page:
test_web_door.py::test_the_station_tool_provisions_through_the_real_door."""
from __future__ import annotations

import importlib.util
import json
import stat

import pytest

from vaulthelp import REPO, a_vault, any_cert, host_cert


def _tool():
    spec = importlib.util.spec_from_file_location("station_tool", REPO / "tools" / "station.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def station(tmp_path, monkeypatch):
    a_vault(tmp_path, monkeypatch, fleets=("main", "second"))
    monkeypatch.setenv("THEIA_FLEET_DIR", str(tmp_path / "station-files"))
    monkeypatch.delenv("THEIA_FLEET", raising=False)
    return _tool()


def test_the_stations_key_is_made_once_on_the_station_and_its_certificate_checked(station, tmp_path, capsys):
    csr = station.request("station-01")
    key = tmp_path / "station-files" / "station.key"
    assert "CERTIFICATE REQUEST" in csr and stat.S_IMODE(key.stat().st_mode) == 0o600
    first = key.read_bytes()
    assert "CERTIFICATE REQUEST" in station.request("station-01") and key.read_bytes() == first     # made once
    # refused: not PEM, another key's, a role that is not station; nothing is written
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    other = (x509.CertificateSigningRequestBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "station-01")]))
             .sign(ec.generate_private_key(ec.SECP256R1()), hashes.SHA256()).public_bytes(serialization.Encoding.PEM).decode())
    for pem, words in (("not a certificate", "not a PEM"), (host_cert("station", "station-01", other), "not for this station's key"),
                       (any_cert("station-01", "operator", csr)["cert_pem"], "role is 'operator'"),
                       (host_cert("gs", "fleet-gs", station.request("fleet-gs")), "role is 'gs'")):
        with pytest.raises(SystemExit, match=words):
            station.take_cert(pem)
        assert not (tmp_path / "station-files" / "station.crt").exists()
    assert "kept the station 'station-01'" in station.take_cert(host_cert("station", "station-01", csr))


def test_the_run_the_tool_signs_is_one_the_signer_takes(station):
    from gs_api import stationrun
    from gs_vault import signer
    station.take_cert(host_cert("station", "station-01", station.request("station-01"), fleet="second"))
    word = station.run_word(["car-7"], "wim")
    f = stationrun.unpack(word)
    assert json.loads(f["text"])["fleet"] == "second"                       # from the station's CA's name
    info = signer.run_check("second", f["text"].encode(), f["signature"], f["cert_pem"], "car-7")
    assert (info["station"], info["worker"], info["units"], info["known"]) == ("station-01", "wim", ["car-7"], False)
    with pytest.raises(Exception):
        signer.run_check("main", f["text"].encode(), f["signature"], f["cert_pem"], "car-7")


def test_a_run_is_written_to_a_new_private_file_and_never_shown(station, tmp_path, capsys):
    import stat
    from gs_api import stationrun
    station.take_cert(host_cert("station", "station-01", station.request("station-01")))
    out = tmp_path / "run"
    assert station.main(["run", "car-7", "car-8", "--worker", "wim", "--out", str(out)]) == 0
    word = out.read_text()
    assert stat.S_IMODE(out.stat().st_mode) == 0o600 and word not in capsys.readouterr().out
    assert json.loads(stationrun.unpack(word)["text"])["units"] == ["car-7", "car-8"]
    with pytest.raises(SystemExit, match="exists"):                       # never written over
        station.main(["run", "car-9", "--worker", "wim", "--out", str(out)])
    assert out.read_text() == word


def test_provision_needs_the_page_and_never_shows_the_run(station, monkeypatch, capsys):
    station.take_cert(host_cert("station", "station-01", station.request("station-01")))
    monkeypatch.delenv("GS", raising=False)
    with pytest.raises(SystemExit, match="set GS"):
        station.provision("car-7", "192.0.2.5", "wim", "debian", "master", None)
    monkeypatch.setenv("GS", "http://192.0.2.1:8090")           # plain http over a network: the host's key is not sent
    monkeypatch.setenv("GS_API_KEY", "the-hosts-key")
    with pytest.raises(SystemExit, match="not sent over a network"):
        station.provision("car-7", "192.0.2.5", "wim", "debian", "master", None)
    src = (REPO / "tools" / "station.py").read_text()
    assert "print(word" not in src and "print(run" not in src and "argv" not in src.split("def main")[0]
