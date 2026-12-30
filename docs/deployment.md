# Deployment

The supported deployment is [remote-mcp-manager](https://github.com/Dasemu/remote-mcp-manager):
install this repo from its URL, set `NEXTCLOUD_HOST`, `NEXTCLOUD_USERNAME` and
`NEXTCLOUD_PASSWORD`, and the manager builds it with Nixpacks (`nixpacks.toml`:
`python server.py`), injects `HOST`/`PORT` and serves it at an authenticated
`/mcp/<slug>` URL. The server has no authentication of its own.

Standalone runs (`python server.py`) listen on `127.0.0.1:8082` by default;
override with `HOST`/`PORT` (or `BIND_HOST`/`BIND_PORT`).

This does not follow the org's LXC/VPS + systemd `web-deploy` standard, on purpose.
