#!/bin/sh
# gs-web refuses to serve as a door on every interface, or without a fleet's certificate (security model,
# rule N7: the ground station listens on the fleet zone and on its own host, never on every interface), and
# it writes one server block per fleet that has a page certificate (fleet-server.conf.in).
# Run by the nginx image's entrypoint before nginx starts; a failure here stops the container.
set -eu
bind="${GS_BIND:-}"
case "$bind" in
    ""|0.0.0.0|"::"|"[::]"|"*"|0)
        echo "gs-web: GS_BIND='$bind' would publish the people's door on every interface: refused." >&2
        echo "gs-web: set GS_BIND to the ground station's address in the fleet zone, or to 127.0.0.1." >&2
        exit 1 ;;
esac
tls="${GS_WEB_TLS_DIR:-/run/gs-web-tls}"
out="${GS_WEB_BLOCKS_DIR:-/etc/nginx/templates}"
default="$(cat "$tls/default-fleet" 2>/dev/null || true)"
n=0
has_default=0
for d in "$tls"/*/; do
    [ -d "$d" ] || continue
    fleet="$(basename "$d")"
    case "$fleet" in ""|*[!a-z0-9-]*|-*|*-) echo "gs-web: '$fleet' is not a fleet's name: left out." >&2; continue ;; esac
    for f in web.crt web.key ca.crt; do
        if [ ! -r "$d$f" ]; then
            echo "gs-web: $d$f is missing: the door has no certificate of the fleet '$fleet'." >&2
            echo "gs-web: make it at the host: docker compose exec gs-vault vaultctl web-cert $fleet --ip <GS_BIND>" >&2
            exit 1
        fi
    done
    mark=""
    if [ "$fleet" = "$default" ]; then mark=" default_server"; has_default=1; fi
    sed -e "s/@FLEET@/$fleet/g" -e "s/@DEFAULT@/$mark/" /etc/nginx/fleet-server.conf.in > "$out/fleet-$fleet.conf.template"
    n=$((n + 1))
done
if [ "$n" -eq 0 ]; then
    echo "gs-web: no fleet has a page certificate in $tls: the door has nothing to serve with." >&2
    echo "gs-web: make it at the host: docker compose exec gs-vault vaultctl web-cert FLEET --ip <GS_BIND>" >&2
    exit 1
fi
if [ "$has_default" -ne 1 ]; then
    echo "gs-web: the station's first fleet ('$default') has no page certificate: who comes by the address would" >&2
    echo "gs-web: land in another fleet's block. Make it: docker compose exec gs-vault vaultctl web-cert ${default:-FLEET} --ip <GS_BIND>" >&2
    exit 1
fi
echo "gs-web: $n fleet(s) served; by the address: '$default'."
