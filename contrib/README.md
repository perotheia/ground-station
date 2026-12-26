# contrib/ — agent integrations

## mcp_gs.py — MCP server over the GS web API

Exposes the Ground Station web API as MCP tools so an agent can drive fleet ops
directly (list devices/apps/runtime/deployments, deploy an app version, watch a
rollout). It calls the GS API — never Mender or the S3 planes directly — so the backend's
credentials never leave it.

It takes one of the ground station's two doors, by the address: the page's port (`https://`), where the agent
shows an operator's certificate of the fleet and no key is sent, or the host's door (`http://127.0.0.1`), on
the ground station's own host, with the key from the file `GS_API_KEY_FILE` names.

```sh
pip install fastmcp
THEIA_FLEET=<fleet> GS=https://<gs-host>:8088 tools/operator-cert.sh <name>   # every 7 days: your certificate, proved with your listed SSH key
GS_API=https://<gs-host>:8088 python contrib/mcp_gs.py                     # GS_API defaults to https://localhost:8088
GS_API=http://127.0.0.1:8090 GS_API_KEY_FILE=<file> python contrib/mcp_gs.py   # at the ground station's host only
```

Register it with an MCP client (Claude Code, etc.) as a stdio server. Tools:
`list_devices`, `list_apps`, `list_runtime`, `list_deployments`,
`deployment_status`, `deploy_app(fleet, app, version, deploy=True)`.

It's a thin 1:1 mapping to `/api`, so it tracks the backend without drift — the
same surface as `tools/gs.py` and the web UI, for the agent.
