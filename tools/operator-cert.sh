#!/usr/bin/env bash
# tools/operator-cert.sh — an OPERATOR's certificate of the fleet: what a person shows to the ground station's
# page and to com on a board (supervisor-gui, rtdb, theia observer). The key is generated HERE and never leaves
# this machine; the ground station signs the request (fleet CA, role operator, 30 days).
#
# The FIRST certificate is made at the ground station's own host, through the host's door, by who holds the
# host's key (it never leaves that host):
#   GS=http://127.0.0.1:8090 GS_API_KEY_FILE=<the file with the host's key> tools/operator-cert.sh <your-name>
# The key is read from its file and handed to curl on its standard input: it is on no command line.
# With THEIA_FLEET_DIR=<a directory> the three files go there, to be handed to the person they are for.
#
# A RENEWAL is made from anywhere in the fleet zone, through the page's port, with the certificate you hold:
#   GS=https://<ground station>:8088 tools/operator-cert.sh <your-name>
# No key is sent there, and one would change nothing. By the page you get only YOUR OWN certificate again:
# <your-name> must be the name in the certificate you hold. Another person's first certificate, and every
# board's, are made at the ground station's host.
#
# Writes ~/.config/theia-fleet/{ca.crt,operator.crt,operator.key} and prints the environment to use:
#   THEIA_COM_TLS_CA / THEIA_COM_TLS_CLIENT_CERT / THEIA_COM_TLS_CLIENT_KEY   (read by supervisor-gui + rtdb)
#   THEIA_GS_CA / THEIA_GS_CERT / THEIA_GS_CERT_KEY                           (read by theia, tools/gs.py, contrib/mcp_gs.py)
# Connect to a rig BY ITS NAME (the certificate names it: e.g. ai64-proto:7700 over the fleet tailnet), or
# set THEIA_COM_TLS_NAME=rig.fleet.theia where the client supports an override (rtdb).
set -euo pipefail
NAME="${1:?usage: operator-cert.sh <operator-name>}"
GS="${GS:?set GS=https://<ground station>:8088 (the page), or at its host GS=http://127.0.0.1:8090}"
D="${THEIA_FLEET_DIR:-$HOME/.config/theia-fleet}"; mkdir -p "$D"; chmod 700 "$D"
case "$GS" in
  https://*)   # the people's door: show the certificate you hold; the host's key stays out of it
    for f in ca.crt operator.crt operator.key; do
      [ -f "$D/$f" ] || { echo "operator-cert: $D/$f is missing: the page's port asks for the certificate you already hold." >&2
                          echo "operator-cert: the first one is made at the ground station's host (see the head of this file)." >&2; exit 1; }
    done
    AUTH=(--cacert "$D/ca.crt" --cert "$D/operator.crt" --key "$D/operator.key"); HOSTKEY="" ;;
  http://127.0.0.1:*|http://localhost:*|http://\[::1\]:*)   # the host's door
    if [ -n "${GS_API_KEY_FILE:-}" ]; then HOSTKEY="$(cat "$GS_API_KEY_FILE")"; else HOSTKEY="${GS_API_KEY:-}"; fi
    [ -n "$HOSTKEY" ] || { echo "operator-cert: the door of the host asks for its key: set GS_API_KEY_FILE to the file that holds it." >&2; exit 1; }
    AUTH=(-K -) ;;      # the header comes on curl's standard input, below
  *) echo "operator-cert: $GS is neither the page (https://) nor the host's door (http://127.0.0.1:<port>): the host's key is not sent over a network." >&2; exit 1 ;;
esac
[ -f "$D/operator.key" ] || ( umask 077; openssl ecparam -genkey -name prime256v1 -noout -out "$D/operator.key" )
CSR="$(openssl req -new -key "$D/operator.key" -subj "/CN=$NAME")"
BODY="$(python3 -c 'import json,sys; print(json.dumps({"device_id": sys.argv[1], "csr_pem": sys.argv[2], "role": "operator"}))' "$NAME" "$CSR")"
OUT="$( { [ -z "$HOSTKEY" ] || printf 'header = "X-GS-Key: %s"\n' "$HOSTKEY"; } \
        | curl -fsS "${AUTH[@]}" -H 'Content-Type: application/json' -X POST -d "$BODY" "$GS/api/pki/sign")"
python3 -c 'import json,sys; d=json.loads(sys.argv[1]); open(sys.argv[2]+"/operator.crt","w").write(d["cert_pem"]); open(sys.argv[2]+"/ca.crt","w").write(d["ca_pem"]); print("issued to", d["device_id"], "until", d["not_after"][:10])' "$OUT" "$D"
openssl verify -CAfile "$D/ca.crt" "$D/operator.crt" >/dev/null
cat <<ENV
export THEIA_COM_TLS_CA=$D/ca.crt
export THEIA_COM_TLS_CLIENT_CERT=$D/operator.crt
export THEIA_COM_TLS_CLIENT_KEY=$D/operator.key
export THEIA_GS_CA=$D/ca.crt
export THEIA_GS_CERT=$D/operator.crt
export THEIA_GS_CERT_KEY=$D/operator.key
ENV
