#!/usr/bin/env bash
# tools/s3-init.sh — create the store's buckets that are missing. gs-api does the same by itself each time it
# starts; this is for a store that was set up anew under a running gs-api. Idempotent.
set -euo pipefail
docker exec -i gs-api python - <<'P'
from gs_api.clients import plane_client
from gs_api.settings import settings
print("new buckets:", plane_client(settings()).make_buckets() or "none, all were there")
P
