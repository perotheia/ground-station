# rig-enroll: what a rig holds of its enrolment

```sh
python3 enroll/rig_enroll.py status --target <rig-address>:7700
```

A read over com gRPC (`Provisioning/GetProvisionStatus`): the rig's machine name, its UUID and VIN, and whether
the files of the former enrolment are present. On a deployed rig com asks for an operator's certificate
(`tools/operator-cert.sh` prints the environment to set).

## What is no longer here

This tool once enrolled a rig over com: one call, `Provisioning/Provision`, carried a private key, its
certificate and a VPN auth key to the rig. The call is gone from com and from this tool, by two rules of the
[security model](https://github.com/perotheia/theia/wiki/Security-Model):

- **Z2.** A private key is made on the board. No interface carries one.
- **P4.** A secret that travels to a board at enrolment is for one board, for one use, and short-lived.

A rig is enrolled by colony's provisioning instead:

| what | how |
|---|---|
| the rig's key and certificate | the key is made on the rig; only a certificate request leaves it and the fleet's signer answers (colony `ansible/tasks/pki-enroll.yml`, `api/gs_api/routers/pki.py`) |
| the VPN auth key | made per rig by the ground station, for one use and an hour (a day at most), delivered as a deployment secret and removed after the join (`api/gs_api/vpn.py`, colony `ansible/tasks/install-tailscale.yml`) |

`tailscale_client.py` is a thin client for the Tailscale API (keys, devices, routes). The keys it makes are
single-use and live a day at most.
