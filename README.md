# nextcloud-mcp

MCP server that exposes a Nextcloud instance (files, calendars, address books,
and Talk) as tools for an MCP-compatible AI agent.

## Quick start

```bash
pip install -r requirements.txt
cp .env.example .env   # fill in NEXTCLOUD_HOST, NEXTCLOUD_USERNAME, NEXTCLOUD_PASSWORD
python server.py
```

See [`docs/architecture.md`](docs/architecture.md) for how it works and
[`docs/deployment.md`](docs/deployment.md) for running it in production.

## Deploying with remote-mcp-manager

This server is meant to run behind [remote-mcp-manager](https://github.com/Dasemu/remote-mcp-manager),
which builds it with Nixpacks (`nixpacks.toml`), runs it in a container and exposes it at an
authenticated `https://<your-domain>/mcp/<slug>` URL guarded by a bearer token.

1. In the manager, install from this repo's URL. It reads the variables from `.env.example`.
2. Fill in the required variables (`NEXTCLOUD_HOST`, `NEXTCLOUD_USERNAME` and `NEXTCLOUD_PASSWORD`). Leave `HOST`/`PORT` alone: the manager injects them.
3. Build, deploy, then point your MCP client at the manager's `/mcp/<slug>` URL with its token.

The server has **no authentication of its own**; never expose its port directly.
