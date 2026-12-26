# Local Mender server (`up.sh`)

`up.sh` stands up a Mender server (the fleet OTA transport) from the open-source
`mendersoftware/mender-server` repository on a fleet host. The OSS server is not
a single image but a multi-service compose; the script clones it at a pinned tag
(`MENDER_SERVER_REF`, default `v4.1.5`) and runs its own `docker compose up -d`.
Opt-in: it needs Docker, about 2-3 GB and the network.

For a whole fleet host (this server, the ground station on top of it, and their
secrets) follow [docs/INSTALL-FLEET-HOST.md](../../docs/INSTALL-FLEET-HOST.md):
it calls this script.

## Usage

```sh
export MENDER_BIND="127.0.0.1 <VPN address>"   # where the gateway answers; kept for later calls
mender/server/up.sh up                    # clone (if needed) + compose up -d
mender/server/up.sh user <email> <file>   # the file holds the password; create the initial admin
mender/server/up.sh token <email> <file> <out>  # mint a PAT into the file <out>
mender/server/up.sh down                  # compose down
mender/server/up.sh reset                 # wipe the server's state volumes, keep the images
```

There is no default admin login to copy from here: `docs/INSTALL-FLEET-HOST.md`
generates the admin's password on the host and passes it to `up.sh user`.

Besides the clone, `up` (see the script):

- pins the images to the same release as the checkout (`MENDER_IMAGE_TAG`) and
  runs them as one named compose project (`COMPOSE_PROJECT_NAME`, default
  `fleet-mender`);
- generates the server's own S3 and presign secrets once, into a mode-600 file
  (`MENDER_SECRETS_FILE`), in place of upstream's public defaults;
- replaces the demo TLS key pair that upstream commits by a generated one
  (CN `docker.mender.io`, plus the names in `FLEET_TLS_NAMES`); rigs and the
  ground station pin this certificate;
- waits until the login route answers.

The checkout is at `MENDER_SERVER_DIR` (default `~/mender-server`). The API
gateway listens on `https://localhost` (self-signed certificate, vhost
`docker.mender.io`). From another host, point `fleet.py` at
`https://<fleet-host>` with `--insecure`, or add `docker.mender.io` to
`/etc/hosts` with the fleet host's address.

## Drive it with fleet.py (the Management-API client)

```sh
# mint a PAT (up.sh token)
export MENDER_SERVER=https://localhost
export MENDER_TOKEN=<personal-access-token>

fleet/fleet.py --insecure upload 2.0.0.mender            # upload an artifact
fleet/fleet.py --insecure artifacts                      # list them
fleet/fleet.py --insecure devices                        # enrolled devices
fleet/fleet.py --insecure deploy 2.0.0 rig-lab           # deploy to a group
fleet/fleet.py --insecure status <deployment-id>         # track rollout
fleet/fleet.py --insecure release 2.0.0 /opt/theia/releases/2.0.0 rig-lab
```

`--api-flavor oss` (default) targets the self-hosted v4 paths
(`/api/management/v1/deployments/{artifacts,deployments}`); `--api-flavor hosted`
targets hosted.mender.io's v2 layout.
