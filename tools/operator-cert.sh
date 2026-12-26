#!/usr/bin/env bash
# tools/operator-cert.sh — a PERSON's certificate of the fleet: what you show to the ground station's page and
# to com on a board (supervisor-gui, rtdb, theia observer). Run it on YOUR machine, as often as you like: the
# certificate lasts 7 days (1 day with the role service), and this is also how you get the next one.
#
#   THEIA_FLEET=<fleet> GS=https://<ground station>:8088 tools/operator-cert.sh <your-name> [operator|service]
#
# You prove who you are with your own SSH key, the one the fleet owner listed for you at the ground station's
# host (vaultctl person-add). The request is signed with it (ssh-keygen -Y sign; an agent or a hardware key
# works) and goes to the one place of the page that asks for no certificate. No key of the ground station is
# sent, and none would change anything: the signer gives you YOUR certificate, with a role listed for you.
#
#   THEIA_SSH_KEY   your SSH key: the private file, or the .pub file when an agent or a hardware key holds it
#                   (default: the first of ~/.ssh/id_ed25519, id_ecdsa, id_rsa)
#   THEIA_GS_CA     the fleet's CA certificate, the FIRST time: a public file the fleet owner gives you with the
#                   fleet's name. It is what tells you that the page you talk to is your fleet's.
#   THEIA_FLEET     the fleet's name (remembered after the first time)
#
# The certificate's own key is made HERE and never leaves this machine.
# Writes ~/.config/theia-fleet/{ca.crt,operator.crt,operator.key} (or $THEIA_FLEET_DIR) and prints the
# environment to use:
#   THEIA_COM_TLS_CA / THEIA_COM_TLS_CLIENT_CERT / THEIA_COM_TLS_CLIENT_KEY   (read by supervisor-gui + rtdb)
#   THEIA_GS_CA / THEIA_GS_CERT / THEIA_GS_CERT_KEY                           (read by theia, tools/gs.py, contrib/mcp_gs.py)
# Connect to a rig BY ITS NAME (the certificate names it: e.g. ai64-proto:7700 over the fleet tailnet), or
# set THEIA_COM_TLS_NAME=rig.fleet.theia where the client supports an override (rtdb).
set -euo pipefail
say() { echo "operator-cert: $*" >&2; }
NAME="${1:?usage: operator-cert.sh <your-name> [operator|service]}"
ROLE="${2:-operator}"
case "$ROLE" in operator|service) ;; *) say "the role is operator or service (release needs no certificate: it is proved for each release)"; exit 1 ;; esac
GS="${GS:?set GS=https://<ground station>:8088 (the page)}"
case "$GS" in
  https://*) ;;
  *) say "$GS is not the page (https://...): a person's certificate is asked for at the page, from your own machine."
     say "The host's door gives none any more, and the host's key buys none."; exit 1 ;;
esac
D="${THEIA_FLEET_DIR:-$HOME/.config/theia-fleet}"; mkdir -p "$D"; chmod 700 "$D"

FLEET="${THEIA_FLEET:-$(cat "$D/fleet" 2>/dev/null || true)}"
[ -n "$FLEET" ] || { say "which fleet? set THEIA_FLEET=<the fleet's name> (the fleet owner tells you; it is remembered)"; exit 1; }

if [ -n "${THEIA_GS_CA:-}" ] && [ ! -f "$D/ca.crt" ]; then cp "$THEIA_GS_CA" "$D/ca.crt"; fi
[ -f "$D/ca.crt" ] || { say "$D/ca.crt is missing: the first time, set THEIA_GS_CA to the fleet's CA certificate,"
                        say "a public file the fleet owner gives you (at the host: web-tls/$FLEET/ca.crt)."; exit 1; }

SSHKEY="${THEIA_SSH_KEY:-}"
if [ -z "$SSHKEY" ]; then
  for f in "$HOME/.ssh/id_ed25519" "$HOME/.ssh/id_ecdsa" "$HOME/.ssh/id_rsa"; do [ -f "$f" ] && { SSHKEY="$f"; break; }; done
fi
[ -n "$SSHKEY" ] && [ -f "$SSHKEY" ] || { say "no SSH key found: set THEIA_SSH_KEY to yours (the one the fleet owner listed for you)"; exit 1; }

KEY="$D/$ROLE.key"; CRT="$D/$ROLE.crt"
[ -f "$KEY" ] || ( umask 077; openssl ecparam -genkey -name prime256v1 -noout -out "$KEY" )
CSR="$(openssl req -new -key "$KEY" -subj "/CN=$NAME")"

# The request: a small text that says what it is for, signed with your SSH key for exactly that purpose.
TEXT="$(python3 -c 'import json, secrets, sys, time
print(json.dumps({"purpose": "person-certificate", "fleet": sys.argv[1], "time": int(time.time()),
                  "nonce": secrets.token_urlsafe(24), "name": sys.argv[2], "role": sys.argv[3], "csr_pem": sys.argv[4]}))' \
        "$FLEET" "$NAME" "$ROLE" "$CSR")"
SIG="$(printf %s "$TEXT" | ssh-keygen -Y sign -f "$SSHKEY" -n theia-vault-person-certificate 2>/dev/null)" \
  || { say "ssh-keygen could not sign with $SSHKEY (a passphrase, an agent that does not hold it, a hardware key not touched?)"; exit 1; }

ANSWER="$(python3 -c 'import json, sys; print(json.dumps({"text": sys.argv[1], "signature": sys.argv[2]}))' "$TEXT" "$SIG" \
          | curl -sS --cacert "$D/ca.crt" -H 'Content-Type: application/json' -X POST --data-binary @- \
                 -w '\n%{http_code}' "$GS/vault/person-certificate")" \
  || { say "the page at $GS did not answer, or it is not the fleet's (checked against $D/ca.crt)"; exit 1; }
CODE="${ANSWER##*$'\n'}"; BODY="${ANSWER%$'\n'*}"
if [ "$CODE" != 200 ]; then
  say "refused ($CODE): $(python3 -c 'import json, sys
try: print(json.loads(sys.argv[1]).get("detail", sys.argv[1]))
except ValueError: print(sys.argv[1][:300])' "$BODY")"
  exit 1
fi
python3 -c 'import json, os, sys
d = json.loads(sys.argv[1]); crt, ca = sys.argv[2], sys.argv[3]
open(crt + ".new", "w").write(d["cert_pem"]); os.replace(crt + ".new", crt)
open(ca + ".new", "w").write(d["ca_pem"]); os.replace(ca + ".new", ca)
print("issued to", d["name"], "role", d["role"], "of the fleet", d["fleet"], "until", d["not_after"], file=sys.stderr)' \
  "$BODY" "$CRT" "$D/ca.crt"
openssl verify -CAfile "$D/ca.crt" "$CRT" >/dev/null
printf '%s\n' "$FLEET" > "$D/fleet"
cat <<ENV
export THEIA_COM_TLS_CA=$D/ca.crt
export THEIA_COM_TLS_CLIENT_CERT=$CRT
export THEIA_COM_TLS_CLIENT_KEY=$KEY
export THEIA_GS_CA=$D/ca.crt
export THEIA_GS_CERT=$CRT
export THEIA_GS_CERT_KEY=$KEY
ENV
