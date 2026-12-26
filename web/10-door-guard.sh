#!/bin/sh
# gs-web refuses to serve as a door on every interface, or without its certificate (security model, rule N7:
# the ground station listens on the fleet zone and on its own host, never on every interface).
# Run by the nginx image's entrypoint before nginx starts; a failure here stops the container.
set -eu
bind="${GS_BIND:-}"
case "$bind" in
    ""|0.0.0.0|"::"|"[::]"|"*"|0)
        echo "gs-web: GS_BIND='$bind' would publish the people's door on every interface: refused." >&2
        echo "gs-web: set GS_BIND to the ground station's address in the fleet zone, or to 127.0.0.1." >&2
        exit 1 ;;
esac
for f in web.crt web.key ca.crt; do
    if [ ! -r "/run/gs-web-tls/$f" ]; then
        echo "gs-web: /run/gs-web-tls/$f is missing: the door has no certificate of the fleet." >&2
        echo "gs-web: make it at the host: docker compose exec gs-api python -m gs_api.hostpki web-cert --ip <GS_BIND>" >&2
        exit 1
    fi
done
