# Ground station + provisioning server on a fleet host (as installed on 2026-11-19)

One directory (`~/fleet`), two compose projects (`fleet-mender`, `fleet-gs`), every image pinned, every secret
generated on the host into `~/fleet/secrets` (0700), nothing in git. Remove it all with the last section.

**The ground station's two doors:** the page (`gs-web`, `GS_BIND:8088`) speaks TLS and passes nothing, page or
call, without a verified certificate of the fleet with the role `operator` (`web/fleet-server.conf.in`). The
exceptions are for a request that a listed person's or build tool's SSH key signed: for their own certificate
(`POST /vault/person-certificate`) and for a release signature (`POST /vault/release-signature`), which go to the
signer and do nothing else; and for a deed at the depot (`POST /asset-deed/store`, `/asset-deed/state`), which goes
on to the API when the signer has said that it is good. For nothing else does the page add the API key to a call
without a certificate, and a key that a caller sends is dropped. Set `GS_BIND` to the
host's address in the fleet zone (`GS_BIND=$TS_IP` in `.env`, then `docker compose up -d gs-web`) when people
are to reach the page from their own machines; `gs-web` refuses to start on `0.0.0.0`. The host's door (`gs-api`,
`127.0.0.1:8090`) asks for the API key and is for what acts at this host: the host tools, a run driven from
here. The key never leaves the host, and it buys no person's certificate: people are listed by the fleet owner.
It buys no board's certificate either: a board's certificate is given for a run that a STATION of the fleet signed
for that board (below, "STATIONS"). **Who holds the host's door acts for every fleet on that host, so fleets of
different owners do not share a host.**

## What runs
| project | services | ports |
|---|---|---|
| `fleet-mender` | upstream Mender server **v4.1.5** as shipped (own traefik v3.7.15, SeaweedFS, mongo, nats), images pinned to the release | 443 on the addresses in `MENDER_BIND` (gateway, OUR certificate) |
| `fleet-gs` | `gs-api` (FastAPI: devices, deployments, fleet PKI signer, fleet VPN keys), `gs-web` (UI + API proxy), `colony-api` (Ansible provision / orchestrate / cleanup), `gs-s3` (SeaweedFS 4.48 by digest: runtime / swp / roles / distributions / rollouts planes, and the depot's assets), `gs-depot` (what a car asks for plugins and maps; source: `theia-depot`) | `GS_BIND:8088` (the page: TLS, an operator's certificate); `127.0.0.1:8090` (the host's door, with the key); S3 only through the gateway's TLS (`https://docker.mender.io/theia-*`) and `127.0.0.1:9000`; the depot only through that gateway (`https://docker.mender.io/depot/*`) |

## Prerequisites
Ubuntu 22.04+, Docker 25+ with compose v2, `git`, `openssl`, `curl`; nothing else on port 443 of the
addresses it is to answer on (`ss -ltn`, and `tailscale serve status`: an entry there holds the port and `ss` does not
always show it); the host joined to the FLEET tailnet as `tag:fleet-gs` (colony `docs/fleet-vpn.md`), with the policy
of colony `docs/tailscale-fleet-policy.hujson` applied.
For rigs that join the VPN by themselves: the fleet tailnet's API token in `~/.config/colony-fleet/ts_api_token`
(0600). Without it leave `TS_API_TOKEN_PATH` out of `.env`: the VPN part is then off and all else works. On a tailnet
that is not the fleet's own, do that.

## Install
```sh
mkdir -p ~/fleet/secrets && chmod 700 ~/fleet ~/fleet/secrets && cd ~/fleet
for r in ground-station colony theia-depot; do git clone https://github.com/perotheia/$r.git; done
TS_IP=<this host's fleet-tailnet IPv4>

# 1. Mender server (clones upstream at the pinned tag, replaces upstream's public demo TLS key pair with
#    our own, generates its S3 + presign secrets)
MENDER_SERVER_DIR=~/fleet/mender-server MENDER_SECRETS_FILE=~/fleet/secrets/mender-server.env \
  MENDER_BIND="127.0.0.1 $TS_IP" FLEET_TLS_NAMES="$TS_IP $(hostname)" ground-station/mender/server/up.sh up
(umask 077; openssl rand -hex 16 > secrets/mender_admin_pass)
MENDER_SERVER_DIR=~/fleet/mender-server MENDER_SECRETS_FILE=~/fleet/secrets/mender-server.env \
  ground-station/mender/server/up.sh user fleet-admin@perotheia.local secrets/mender_admin_pass
# a personal access token for gs-api (90 days)
MENDER_SERVER_DIR=~/fleet/mender-server ground-station/mender/server/up.sh token fleet-admin@perotheia.local \
  secrets/mender_admin_pass secrets/mender_pat

# 2. secrets + the GS environment
(umask 077; ssh-keygen -q -t ed25519 -N "" -C fleet-gs@$(hostname) -f secrets/fleet_ssh
 for s in s3_secret s3_depot_secret gs_api_key colony_api_key; do openssl rand -hex 24 > secrets/$s; done
 mkdir -p secrets/swp-signing web-tls theia-ws)                  # web-tls: the page's certificates
# Four services run as users of their own, by number: the signer 10501, gs-api 10502, colony-api 10503, gs-depot 10504
# (GS_VAULT_UID, GS_API_UID, COLONY_API_UID, GS_DEPOT_UID to change them). What each must read belongs to its number.
# The security vault is /security-vault on this host, made by root, the signer's alone; no other service
# mounts it. A production fleet's vault is not on a machine that developers use (security model, A8).
sudo install -d -m 0700 -o 10501 -g 10501 /security-vault && sudo chown 10501:10501 web-tls
sudo install -d -m 0700 -o 10502 -g 10502 secrets/gs-own                                   # gs-api's own client key
# A secret is one file with one owner, and no copy is made: the fleet's ssh key is colony-api's, the VPN token
# gs-api's. When a host tool needs one of them, the installing user reads it through sudo.
sudo chown 10503:10503 secrets/fleet_ssh && sudo chmod 0400 secrets/fleet_ssh
[ ! -e ~/.config/colony-fleet/ts_api_token ] || { sudo chown 10502:10502 ~/.config/colony-fleet/ts_api_token \
  && sudo chmod 0400 ~/.config/colony-fleet/ts_api_token; }
(umask 077; cat > ground-station/.env <<ENV
COMPOSE_PROJECT_NAME=fleet-gs
COMPOSE_FILE=docker-compose.yml
MENDER_NETWORK=fleet-mender_default
MENDER_SERVER=https://docker.mender.io
MENDER_GATEWAY_IP=$TS_IP
MENDER_CA_PATH=$HOME/fleet/mender-server/compose/certs/mender.crt
MENDER_TOKEN=$(cat secrets/mender_pat)
MENDER_INSECURE=0
MENDER_RIG_IP=$TS_IP
S3_ENDPOINT=http://gs-s3:9000
THEIA_S3_ENDPOINT=http://gs-s3:9000
S3_ACCESS_KEY=theia-gs
S3_SECRET_KEY=$(cat secrets/s3_secret)
COMPOSE_PROFILES=depot
DEPOT_DIR=$HOME/fleet/theia-depot
S3_DEPOT_ACCESS_KEY=theia-depot
S3_DEPOT_SECRET_KEY=$(cat secrets/s3_depot_secret)
GS_API_KEY=$(cat secrets/gs_api_key)
COLONY_API_KEY=$(cat secrets/colony_api_key)
COLONY_DIR=$HOME/fleet/colony
THEIA_WS_DIR=$HOME/fleet/theia-ws
SSH_KEY=$HOME/fleet/secrets/fleet_ssh
TS_API_TOKEN_PATH=$HOME/.config/colony-fleet/ts_api_token
GS_VAULT_PATH=/security-vault
GS_WEB_TLS_PATH=$HOME/fleet/web-tls
GS_OWN_PATH=$HOME/fleet/secrets/gs-own
GS_BIND=127.0.0.1
GS_WEB_PORT=8088
GS_COM_AGGREGATOR=<the master rig's tailnet address, or no-rig-yet.invalid>:7700
ENV
)
[ -e "$HOME/.config/colony-fleet/ts_api_token" ] || sed -i /^TS_API_TOKEN_PATH=/d ground-station/.env   # or Docker makes a folder of that name

# 3. the GS: everything but the page; then the fleet owner's deeds at the host (vaultctl, in the signer's
#    container); then the page, which does not serve without a fleet's certificate.
cd ground-station && dc() { docker compose "$@"; }
dc up -d --build gs-s3 gs-vault colony-api gs-api            # gs-api makes its buckets by itself
dc exec gs-vault vaultctl fleet-new main --kind production   # the fleet: its CA and its release key, made in the vault
#    THE KIND is chosen here and never changes: production (people only sign its releases) or development
#    (a build tool may also hold the role release, see BUILD TOOL below). A fleet made before kinds is given
#    one once, `vaultctl fleet-kind main development|production`; until then production's rules apply to it
#    and `vaultctl fleets` says so.
dc exec gs-vault vaultctl web-cert main --ip $TS_IP         # the page's certificate; name every address it answers on
#    gs-api's own certificate towards the boards' com: the first is made here, later it renews it itself
dc exec -T gs-api python -m gs_api.hostpki csr main | dc exec -T gs-vault vaultctl cert main fleet-gs --role gs \
  | dc exec -T gs-api python -m gs_api.hostpki take-cert main
dc up -d --build
#    the page's certificate lives 90 days: the same web-cert line again, then `dc restart gs-web`
#    a second fleet: fleet-new and web-cert with its name, and the own-certificate line; it is served under
#    the name <fleet>.gs.fleet.theia, the first fleet also by the address
#    `dc exec gs-vault vaultctl fleets` shows every fleet's state and what the owner has to do; `... log main`
#    every signature given or refused and every deed done here. A refusal at the page or at the API, where the
#    signer was not asked (a person at the call that provisions), is in gs-api's log (`dc logs gs-api`); the
#    signer's own are in the vault's log
#    PEOPLE. The fleet owner lists each person with their own public SSH key and their roles (operator: the
#    page and the boards' com; release: may have a release signed; service: maintenance, one day at a time).
#    Nothing secret changes hands: the person sends their .pub file, and gets the fleet's name and its CA
#    certificate (web-tls/main/ca.crt, a public file) back.
dc exec -T gs-vault vaultctl person-add main <name> --role operator < <their-key>.pub
dc exec gs-vault vaultctl people main                # names, roles, the keys' fingerprints
#    a second key of the same person (a hardware key and its spare): ... person-add main <name> --another-key < spare.pub
#    other roles: ... person-roles main <name> --role operator --role release;  gone: ... person-remove main <name>
#    A person who is operator AND release can sign an update and roll it out alone; whether one person holds
#    both is the fleet owner's choice when they list them. Whoever holds release signs from their own machine at
#    the page's open place, POST /vault/release-signature (tools/release-sign.py does it): no certificate is
#    asked there, only the fleet's CA to check the page, because the per-release SSH signature is the proof.
#    BUILD TOOL, a development fleet only (Security-Model A4): a machine that builds the fleet's images may have
#    its builds signed without a person. Its owner makes an SSH key on that machine (ssh-keygen -t ed25519, the
#    private file 0600, in no repository and no log) and sends you the .pub file; you list it:
dc exec -T gs-vault vaultctl tool-add main <tool-name> --role release --names 'vm1-20[0-9]*' < <the-tool's-key>.pub
#    --names, once or more: the update names the tool may sign, as globs (* ? [0-9]), each with three characters
#    at least that are no wildcard. The signer refuses any other name from that tool (a person signs any name).
#    Set them anew: ... vaultctl tool-names main <tool-name> --names '...' [--names '...']. A tool listed before
#    names existed signs nothing until it has them.
#    The tool then signs as a person does, from its own machine at the page's open place (tools/release-sign.py
#    with GS_API=https://<the page>, THEIA_GS_CA=<the fleet's ca.crt>, THEIA_FLEET, THEIA_PERSON=<tool-name>,
#    THEIA_SSH_KEY=<its key>), and the log says "release tool <tool-name>". It holds the role release and
#    nothing else, one key, no certificate. The vault refuses a tool in a production fleet (or one of no
#    kind), and the signer checks the kind again at each release. Whoever takes over the build machine can
#    have a development release signed (Security-Model U2): production boards trust nothing of a development
#    fleet.
#    A tool that builds plugins or maps also brings them to the depot by itself, with the same key: list it with
#    --names 'ivx-plugin-*' --names 'maps-20[0-9]*', and it runs theia-depot's tools/asset.py publish (its
#    docs/depot.md, "A build tool"). It may store and set a trial for units by name; to release, to withdraw and
#    to delete stay with people.
#    A new key: tool-remove, then tool-add.  Gone: dc exec gs-vault vaultctl tool-remove main <tool-name>
#    A person taken off the list gets no new certificate, but the one they hold lasts up to 7 days. When
#    someone leaves in a hurry, strike it as well: its serial is in `vaultctl log main`, and
#      dc exec gs-vault vaultctl strike main <serial> --why "..."
#    shuts the page and the signer to it from the next call on (`vaultctl struck main` lists them).
#    THE REGISTER. Every board that got a certificate of the fleet is a unit in its register; a unit is of ONE
#    fleet. The ground station serves a board only while its unit is active:
#      dc exec gs-vault vaultctl units main
#      dc exec gs-vault vaultctl unit-revoke main <unit> --why "..."     # and: unit-restore main <unit>
#    A revoke holds from the next call on: the signer gives the unit nothing and lets its certificate in
#    nowhere, the API deploys nothing to it (also not for the host's own tools), and within half a minute it is
#    REJECTED at the update server; the command waits for that word and prints it. A restored unit stays
#    rejected there until a person accepts it again. A board at the update server that is in NO register (one
#    without a certificate of the fleet) is not served either; it can still be rejected and removed.
#    BOUND TO THE FLEET. A person works by the page of their fleet and changes that fleet's units only; they
#    do not see another fleet's boards. What the station keeps once for all fleets (the catalog, an artifact's
#    upload, distributions, rollout plans, pins) is changed by a person of the station's FIRST fleet or at this
#    host. Bringing a new board in is a station's deed (STATIONS, below): the station's run names its fleet.
#    Reading the catalog and the update server's list of deployments is not bound to a fleet.
#    When the signer does not answer, the API serves nothing and the page lets nobody in.
#    The person then gets their certificate THEMSELVES, on their own machine, and every next one the same way
#    (7 days; the key of the certificate is made there and stays there):
#      THEIA_FLEET=main THEIA_GS_CA=<the ca.crt they were given> GS=https://<this host in the fleet zone>:8088 \
#        tools/operator-cert.sh <name>
#    The host's door gives no person's certificate, with the key or without.
#    STATIONS. A board is provisioned by a station of the fleet: a machine (a bench PC, a laptop at the line)
#    whose key was made on it and stays there, with a certificate of the role `station` that the fleet owner
#    signs here. At the station:  tools/station.py request <station-name> > <station-name>.csr
#    and here, with that request (a public file) brought over:
#      dc exec -T gs-vault vaultctl cert main <station-name> --role station < <station-name>.csr > <station-name>.crt
#    back at the station:  tools/station.py take-cert < <station-name>.crt   (it lasts 90 days; then the same again)
#    take-cert keeps it only for the station's own key and the role station; it does not check who issued it or
#    its end date: the ground station checks those at every call.
#    A fleet moved in from before has a CA without the fleet's name in it: its stations say the fleet with
#    THEIA_FLEET=<fleet> for `run` and `provision` (a CA made by fleet-new carries the name).
#    A station's name is its own: not a unit's, not a listed person's. Struck (vaultctl strike), it provisions
#    nothing from the next call on. For each board, at the station (the page's Add device shows the line):
#      GS=https://<this host in the fleet zone>:8088 tools/station.py provision <unit> <address> --worker <who>
#    The station signs a run for that unit (the unit, the worker's name, an hour). The page lets a station's
#    certificate through at that one call only; the signer checks the run before anything is done, and colony's
#    play shows it again with the board's own request: the board's certificate is given for the run, for that
#    unit and that board's key, and for nothing else. The run is kept in the register with the unit, so it
#    gives the unit one certificate for one key, also across a restart; a newer run of a station is needed for
#    the next. A board's certificate lasts the board's life (no end date, no renewal at a deploy); a unit that
#    is not to be served is revoked (unit-revoke) and its certificate struck. A run at a unit that is active
#    gives it a new certificate (the key changed, the board was re-flashed) and strikes the former one. No key
#    of this host, no person's certificate and no service of the ground station buys a board's certificate.
#    While its hour lasts a run is a bearer's secret: whoever holds a copy and comes first with a key of their own
#    gets the certificate of a unit it names, and the station's own play is then refused with "another key".
#    colony keeps it as a secret of the run (a 0600 file, under no_log), and it never goes into a log, a play's
#    output, a note or a command line. That refusal at a
#    station is an ALARM: revoke the unit (unit-revoke), which strikes nothing by itself, so also strike the
#    certificate it got (its serial is in `vaultctl log main`), then restore the unit and provision it with a
#    new run (which gives the station's board its certificate and strikes the one it replaces as well).
#    A station can re-key any active unit that it names in a run (a renewal at a station), so a station's
#    certificate is a strong thing: when a station is lost, strike its certificate at once (vaultctl strike).

# 4. the release key: its private half is in the vault since `fleet-new` (or the move) and stays there; its
#    PUBLIC half goes into the provisioning plane, where every rig takes it to check an update with
#    THE SPARE release key, once per fleet: a second key that can sign the fleet's updates, for the day the
#    working key is lost or no longer trusted. It is made into the SPARE vault, /security-vault-spare, on
#    ANOTHER DISK than the vault (a disk that is mounted for this one run and then put away, off this host).
#    Only its public half comes back. No service of the station has that folder, and the signer never opens it.
sudo mount <the spare's disk> /mnt/spare && sudo install -d -m 0700 -o 10501 -g 10501 /mnt/spare/security-vault-spare
dc run --rm --no-deps -v /mnt/spare/security-vault-spare:/security-vault-spare gs-vault vaultctl spare-make main
sudo umount /mnt/spare                               # and the disk goes where the host's disk cannot be lost with it
#    The command REFUSES a spare vault on the vault's own disk (another partition or a volume of it too), and
#    when it cannot tell the disks apart. On a station for trying things only, `spare-make main --emulated`
#    makes it there all the same, and the fleet then says "spare: emulated" in `vaultctl fleets`, at every
#    start of gs-api and with the release key's public halves. A spare is made once and never written over.
#    A disk-image FILE mounted as a disk counts as the disk the file lies on; a disk in memory or over a
#    network, and a file the run cannot see (the image's file, from inside the container), cannot be told
#    and is refused. If the run stops half-way (the disk full, pulled out), run it again: a folder without
#    its last note (made.json) was never the fleet's spare; it is moved aside (<fleet>.stopped-<time>) and
#    the spare is made anew.
#    A fleet whose spare is lost has ONE release key until a new one is given to every board (not built yet),
#    and no command can know it: the fleet owner looks at the spare's disk when they look at the vault.
#    THE DAY THE SPARE IS NEEDED the fleet owner signs an update with it, here, the disk mounted for that run.
#    No person's signature is asked: holding the disk is the proof. The command checks the file against its
#    manifest as the release tool does, has the update tool (mender-artifact sign) sign it and checks the whole
#    file with the spare's public half (mender-artifact validate) before it gives it out, and the vault's log has
#    the line (the update's name, the checksum, the spare, at the host). The signer itself never has the spare:
#      dc run --rm --no-deps -T -v /mnt/spare/security-vault-spare:/security-vault-spare gs-vault \
#        vaultctl spare-sign main < <unsigned update>.mender > <signed>.mender
publish() { docker exec -i gs-api python -c "
import boto3, os, sys
s3 = boto3.client('s3', endpoint_url=os.environ['S3_ENDPOINT'], aws_access_key_id=os.environ['MINIO_USER'],
                  aws_secret_access_key=os.environ['MINIO_PASSWORD'])
s3.put_object(Bucket='theia-runtime', Key='provisioning/' + sys.argv[1], Body=sys.stdin.buffer.read())" "$1" < "$1"; }
cd ~/fleet/secrets/swp-signing     # (public files only, since the move)
dc exec -T gs-vault vaultctl release-key main         > artifact-verify-key.pem       && publish artifact-verify-key.pem
dc exec -T gs-vault vaultctl release-key main --spare > artifact-verify-key-spare.pem && publish artifact-verify-key-spare.pem
#    Both public halves are what a board is given to trust (`GET /api/pki/release-key` answers with both).
#    That a board carries both and takes an update signed by the spare alone is the board's side (step 3).
#    A RELEASE is signed for a person the fleet owner listed with the role release (step 3), who signs the
#    update's checksum with their own SSH key; the tools carry the request to the signer:
#      THEIA_PERSON=<name> THEIA_FLEET=main tools/swp-publish.sh <app>-<ver>-<abi>.mender    # build, sign, upload
#      THEIA_PERSON=<name> THEIA_FLEET=main tools/release-sign.py <any unsigned update>.mender   # sign a given file as it is
#    The signature is made by the update tool, never by code of the station: the signer gives mender-artifact
#    (4.4.2, copied into gs-vault from the pinned update tool image) the update's version, manifest and header,
#    which must be the manifest's own, and checks its manifest.sig with openssl. release-sign.py needs
#    mender-artifact on its own machine too (PATH or MENDER_ARTIFACT): it checks the WHOLE signed file with it
#    (mender-artifact validate, as a board does) before it writes anything, so a part changed after the approval
#    is refused there.
#    Nobody else obtains that signature: not the API key, not a service of the ground station, not this host.
#    The log names the person, the update and the manifest's checksum. The update's NAME there is the person's
#    own word in what they signed; what the signature binds is the checksum (the header with the name is a
#    part of the manifest), so the line is as true as the person is.
```

## Checks
```sh
cd ~/fleet; CA=mender-server/compose/certs/mender.crt; code() { curl -s -m 10 -o /dev/null -w '%{http_code}\n' "$@"; }
C=~/.config/theia-fleet; op() { code --cacert $C/ca.crt "$@"; }         # a listed person's three files (step 3, operator-cert.sh)
P=https://127.0.0.1:8088                                               # with GS_BIND on another address, that one
op --cert $C/operator.crt --key $C/operator.key $P/api/devices         # 200: an operator passes, the page adds the key
op $P/api/devices; op $P/api/health; op $P/                            # 403 403 403: no certificate, no call and no page
op -H 'X-GS-Key: anything' $P/api/devices                              # 403: a key changes nothing at the page
code http://127.0.0.1:8090/api/devices                                 # 401: the host's door asks for its key
code -K <(printf 'header = "X-GS-Key: %s"\n' "$(cat secrets/gs_api_key)") http://127.0.0.1:8090/api/devices   # 200
gw() { code --cacert $CA --resolve docker.mender.io:443:$TS_IP https://docker.mender.io/$1; }
gw theia-runtime/; gw theia-runtime/provisioning/artifact-verify-key.pem; gw theia-swp/                              # 200 200 403
gw depot/healthz; gw 'depot/v1/catalog?kind=plugin'; gw theia-depot/   # 200 401 403: the depot is up, serves no stranger, and its bucket is closed
docker ps --format '{{.Ports}}' | grep -oE '[0-9.]+:[0-9]+->' | sort -u   # 443 on MENDER_BIND, 8088 on GS_BIND, 8090 and 9000 on 127.0.0.1
```
And from another machine of the host's local network: neither 80, 443, 8088, 8090 nor 9000 answers on the host's address there.

Every container has the rule to start again with the host; that a reboot brings all of it back is not tried yet.

## A station from before the vault: the move

Until the move the updated station serves everything that needs no new signature; what needs one answers that
no fleet is in the vault and names the command. Nothing moves a key by itself, and the new code opens no old
key file. Run the move right after the update.

```sh
cd ~/fleet && mkdir -p web-tls      # then the `sudo` lines of step 2: /security-vault, web-tls, gs-own, and the
                                    # ssh key and the VPN token given to their services' numbers
# in ground-station/.env: take GS_PKI_PATH out; add COMPOSE_FILE, GS_VAULT_PATH, GS_WEB_TLS_PATH, GS_OWN_PATH as in step 2
cd ground-station && dc() { docker compose "$@"; } && dc build
# colony-api's journal was root's: give the volume to its user, once (nothing does this by itself at a start)
dc run --rm --user 0 --entrypoint chown colony-api -R 10503:10503 /var/lib/colony
dc up -d gs-s3 gs-vault colony-api gs-api
# 1. the boards this station knows. Read the list: a board that is not in a fleet's register is not served.
dc exec -T gs-api python -m gs_api.hostpki units > ~/fleet/units.json
# 2. the first deed. Without --yes it shows what it would do and changes nothing. The old places are mounted
#    for this run only, which runs as root to read them and leaves the vault's files to the vault's user.
move() { dc run --rm --user 0 -v ~/fleet/secrets/fleet-ca:/run/old-ca -v ~/fleet/secrets/swp-signing:/run/old-release \
         -v ~/fleet/units.json:/run/units.json:ro gs-vault vaultctl move-in main --ca-from /run/old-ca \
         --release-from /run/old-release "$@"; }
move --units /run/units.json            # read it; then:
move --units /run/units.json --yes
# 3. the same CA is now the fleet "main" of the vault. gs-api's own client key is a service's key, not the
#    fleet's: it goes to gs-api's own folder. The page gets its certificate in the new place.
sudo install -d -m 0700 -o 10502 -g 10502 ~/fleet/secrets/gs-own/main
#    when the old CA folder has gs-api's client files (gs-client.key and .crt; a station that served a board's com):
sudo mv ~/fleet/secrets/fleet-ca/gs-client.key ~/fleet/secrets/fleet-ca/gs-client.crt ~/fleet/secrets/gs-own/main/ \
  && sudo chown -R 10502:10502 ~/fleet/secrets/gs-own
#    when it has none, the fleet owner makes gs-api's first one, as in step 3:
dc exec -T gs-api python -m gs_api.hostpki csr main | dc exec -T gs-vault vaultctl cert main fleet-gs --role gs \
  | dc exec -T gs-api python -m gs_api.hostpki take-cert main
dc exec gs-vault vaultctl web-cert main --ip $TS_IP && dc up -d --build
# 4. run the checks below. The fleet's keys are now in TWO places, and the station says so at every start and
#    in `vaultctl fleets`. Up to here the way back is the code from before on the old files.
#    From the update on, a board is provisioned only by a station's run (step 3, STATIONS): the host's key no
#    longer buys a board's certificate. Make a station before the next board comes in.
# 5. the second deed removes the old private files (the public ones stay). After it there is NO way back.
#    It refuses when an old place holds no key of this fleet (another folder, another key): nothing is removed then.
move --finish
```
The boards notice nothing: the CA and the release key are the same. A fleet CA from before keeps its end
date, which `vaultctl fleets` shows (`ca_not_after`); a new fleet's CA has no end.

## The depot

Plugins and maps for the fleets' cars: `gs-depot` offers them, `gs-api` (`/api/assets`) stores them, `gs-s3` keeps them in the
bucket `theia-depot`. How it is used: `docs/depot.md` of the repository `theia-depot`, whose checkout the service is built from.
**A new station has it by the steps above** (the clone, `s3_depot_secret` and the four lines from `COMPOSE_PROFILES` on in
`.env`). A station whose `.env` has none of them starts and works as before, without `gs-depot`.

Each fleet's assets are copies of its own, so the disk holds a map once for every fleet that has it. While one is stored it
lies there twice more for a moment: the API refuses an upload (507) that would leave less than 1 GiB free.

**A station from before the depot:**
```sh
cd ~/fleet && git clone https://github.com/perotheia/theia-depot.git
git -C ground-station rev-parse HEAD > before-depot && git -C ground-station pull --ff-only
(umask 077; openssl rand -hex 24 > secrets/s3_depot_secret
 cp -p ground-station/.env secrets/env.before-depot
 cat >> ground-station/.env <<ENV
COMPOSE_FILE=docker-compose.yml
COMPOSE_PROFILES=depot
DEPOT_DIR=$HOME/fleet/theia-depot
S3_DEPOT_ACCESS_KEY=theia-depot
S3_DEPOT_SECRET_KEY=$(cat secrets/s3_depot_secret)
ENV
)
cd ground-station && dc() { docker compose "$@"; }
dc build gs-api gs-web gs-depot                    # nothing stops while they are built
dc up -d gs-s3 gs-api gs-web gs-depot
```
What stops: `gs-s3` for half a minute (a board that loads a runtime just then tries again), `gs-api` and the page for some
seconds, so no roll-out is to be started just then. `gs-vault`, `colony-api` and the Mender server go on. Then the
lines of "Checks", and `dc logs gs-api | grep buckets` shows that it made `theia-depot`.

**Who may bring something there:** an operator with their certificate (everything); who holds the role `release`, a person,
with their SSH key alone (store, trial, release, withdraw); a development fleet's build tool (step 3, BUILD TOOL: store and
trial). Every one of these deeds is in the asset's history with the name, and those by SSH key are in the vault's log too.

**Another key for the depot:** a new `s3_depot_secret`, the line in `.env`, then `dc up -d --force-recreate gs-s3 gs-depot`.
(Compose does not see by itself that the store's configuration has another text.)

**Without the depot again:** cars keep what they have, and are offered nothing new.
```sh
cd ~/fleet/ground-station && dc() { docker compose "$@"; }
dc rm -sf gs-depot                                 # only this: the depot is off, all else stays as it is
# or all of it, to the code from before:
cp -p ../secrets/env.before-depot .env && git checkout "$(cat ../before-depot)" && dc up -d --build gs-s3 gs-api gs-web
```
The bucket stays, and nothing of the code from before looks at it. To have its room back, delete the assets first
(`tools/asset.py`), while the depot is still there.

## Released images

A station builds its images from the checkout, or runs released ones; which, says one line in `.env`:
```sh
COMPOSE_FILE=docker-compose.yml                                  # build from the checkout (`up -d --build`)
COMPOSE_FILE=docker-compose.yml:docker-compose.images.yml        # run what docker-compose.images.yml names, build none of it
```
`docker-compose.images.yml` names each image by its DIGEST, the checksum of its bytes: the version beside it is for people, and
could be moved. A release of this repository has that file with its own three images (`gs-api`, `gs-vault`, `gs-web`) and with
the `gs-depot` and `colony-api` that were named here at the tag. The compose file, `fleet/` and
the documents come from the checkout still, so the two go together: the tag, and the file of its release. So do colony's plays,
which `colony-api` runs from the checkout of colony: that is put at the tag that its image names. (With a
`GS_..._UID` of your own, build: the released images are made for the usual numbers.)

**To take a version** (`V`), with its attestation checked first, on any machine that has GitHub's `gh` (2.49 or newer) logged in; the
station itself needs neither:
```sh
V=1.0.0; curl -fsSLO https://github.com/perotheia/ground-station/releases/download/v$V/docker-compose.images.yml
grep -oE 'ghcr\.io/perotheia/gs-(api|vault|web):[^"]+' docker-compose.images.yml | while read -r image; do
  gh attestation verify "oci://${image%%:*}@${image##*@}" --repo perotheia/ground-station \
    --signer-workflow perotheia/ground-station/.github/workflows/release.yml --source-ref "refs/tags/v$V" || echo "NOT TO BE TAKEN: $image"
done      # gs-depot (theia-depot) and colony-api (colony) the same way: --repo, its release.yml, refs/tags/v<its own version>
```
It says that GitHub built these bytes, from that tag, by that workflow; not that the source is good. Then at the station, with the file
that was checked:
```sh
cd ~/fleet/ground-station && cp -p .env ../secrets/env.before-$V && git rev-parse HEAD > ../before-$V
[ ! -e docker-compose.images.yml ] || cp docker-compose.images.yml ../images.before-$V
git fetch --tags && git checkout -f v$V && cp <the checked file> docker-compose.images.yml
grep -q ^COMPOSE_FILE= .env || sed -i '1i COMPOSE_FILE=' .env             # an older station has no such line
sed -i 's/^COMPOSE_FILE=.*/COMPOSE_FILE=docker-compose.yml:docker-compose.images.yml/' .env
docker compose pull gs-api gs-vault gs-web gs-depot colony-api && docker compose up -d       # pull first: nothing stops while it loads
```
Each service stops for some seconds. While `gs-vault` does, nobody is let in and no car is served.

**The way back** (with `up -d --build` when it was built before; the former images are on the host until somebody removes them):
```sh
git checkout -f "$(cat ../before-$V)" && { [ ! -e ../images.before-$V ] || cp ../images.before-$V docker-compose.images.yml; }
cp -p ../secrets/env.before-$V .env && docker compose up -d
```

**To make a release** (a person of the project): a tag `vX.Y.Z` on main; the workflow runs all tests, looks into each image
(`tools/image-contents.py`: nothing but its packages and our own files, no key and no address), publishes and attests it,
and makes the GitHub Release. For a new `gs-depot` or `colony-api`, first `tools/images.py set` with the line of its release's `image.txt`, in a commit.

## Day to day
- **Publish a runtime** (from a theia checkout, e.g. the AI-64: `--config=ai64`):
  `MINIO_USER=theia-gs MINIO_PASSWORD=<s3 secret> theia release services --arch ai64 --version <v> --s3 http://127.0.0.1:9000`
  (on the host, or through `ssh -L`); it never uploads key material.
- **Enroll a rig**: put the GS ssh key (`GET /api/devices/our-pubkey`) on the rig's provisioning user, then at a
  station of the fleet (step 3, STATIONS): `GS=https://<host>:8088 tools/station.py provision <rig> <address>
  --worker <who>`: Mender client + config, the board's certificate for the station's run, verify key; the
  board is accepted by its key. Then a deploy (`kind: orchestrate`) installs the runtime; com serves mutual TLS
  with the board's certificate. `POST /api/deployments/base` with `kind: provision` takes a station's run too
  (`"run"`), also at the host's door; without one nothing is provisioned.
- **A fleet CA made before the signer wrote the key identifier:** the signer and `gs-api` say so in their logs
  at every start, and `vaultctl fleets` shows it. A tool that checks certificates strictly (Python from 3.13 on)
  then refuses the page. The fleet owner, at the host: `docker compose exec gs-vault vaultctl ca-key-id <fleet>`
  writes the CA's certificate anew for the same key, name and dates and keeps the former file; then the
  `web-cert` line again and `docker compose restart gs-web`. Boards go on with their copy; people take the new file with their next renewal. It refuses a CA that
  another authority signed, and a certificate that is not the key file's.
- **A person's certificate** (the page, supervisor-gui, rtdb): the fleet owner lists the person with their SSH
  key (step 3 above); the person gets the certificate and every next one from their own machine, anywhere in
  the fleet zone: `THEIA_FLEET=main GS=https://$TS_IP:8088 tools/operator-cert.sh <name>`. It lasts 7 days. A
  person taken off the list (`vaultctl person-remove`) gets no new one, so they are out within 7 days. A person
  who held a certificate from before the vault keeps it until it ends, then needs a listed key.
  A board's certificate is made by the provisioning, for a station's run (step 3, STATIONS). For a
  browser, pack the three files: `openssl pkcs12 -export -inkey operator.key -in operator.crt -certfile ca.crt
  -out operator.p12`, and import `ca.crt` as an authority.
- **OTA**: build a `theia-swp` artifact, have it signed with the fleet's release key for a person with the role
  release, upload, deploy (`THEIA_PERSON=<name> tools/swp-publish.sh`; the commands are in
  `docs/two-plane-ota-ops.md`). The release key is in the vault; the tool never sees it.
- Rigs: colony provisions Debian rigs (and their base tools: apt, etcd, the Mender client). Any other rig is
  refused before anything is laid on it; opkg (TI Arago) was dropped on 26 December 2026.

## Remove
```sh
cd ~/fleet/ground-station && docker compose down -v
cd ~/fleet/mender-server && set -a && . ~/fleet/secrets/mender-server.env && set +a && \
  COMPOSE_PROJECT_NAME=fleet-mender MENDER_IMAGE_TAG=v4.1.5 docker compose down -v
rm -rf ~/fleet        # includes the fleet CA and the signing key: rigs must be re-enrolled after this
```
