# CLAUDE.md

## Overview
MCP server exposing a Nextcloud instance (files, calendars, address books,
Talk) as tools for an MCP-compatible AI agent. Single file: `server.py`.

## Commands
- Install: `pip install -r requirements.txt`
- Run: `python server.py` (reads `NEXTCLOUD_HOST`, `NEXTCLOUD_USERNAME`,
  `NEXTCLOUD_PASSWORD` from the environment; see `.env.example`)
- Test: `python -m unittest discover -s tests` (stdlib unittest, HTTP mocked with `httpx.MockTransport`).
- Lint: none yet.
- Quick / full CI: `bash .github/scripts/ci.sh quick|full` (compile check + unittest, same as the `check` job in ci.yml).
- Build: none (no packaging step; Nixpacks runs `python server.py` directly,
  see `nixpacks.toml`).
- Sanity check: `python -m py_compile server.py`

## Architecture
See [`docs/architecture.md`](docs/architecture.md).

## Conventions
- One `@mcp.tool()` function per Nextcloud operation; docstring = tool
  description shown to the agent.
- Parsing/formatting helpers are private (`_`-prefixed) and live near the
  tools that use them.

## Workflow quirks
- No linter is configured yet. CI runs `python -m py_compile server.py` and the
  unit tests.

## Deployment
See [`docs/deployment.md`](docs/deployment.md). Deployed through
[remote-mcp-manager](https://github.com/Dasemu/remote-mcp-manager) (Nixpacks build, injects `HOST`/`PORT`,
authenticated `/mcp/<slug>` proxy), not the org's standard LXC/VPS + systemd setup.

## Gotchas
- `NEXTCLOUD_HOST`, `NEXTCLOUD_USERNAME`, `NEXTCLOUD_PASSWORD` are required
  env vars; the process raises `KeyError` on import if any is missing.
- Recurring calendar events are expanded server-side (`c:expand`) in
  `list_events`, so each occurrence is a separate item, unlike `get_event`.

## Git workflow
- Forge: GitHub (Dasemu/nextcloud-mcp). Remote name: origin.
- Branches: `feat/*` and `fix/*` from `development`, PR into `development`; `hotfix/*` from `main`, PR into `main`; release = PR `development` → `main`, merge commit only.
- `main` and `development` are protected: no direct commits, no force push, no deletion; required check: `ci`.
- Versions are bumped only by `.github/workflows/version.yml`; files with the version: see `.github/version-files` (`VERSION`).
- No packages: no `release.yml` (deployed via Nixpacks).
- Hooks in `.claude/` block commits when quick CI fails or the branch name is wrong, block pushes to protected branches and run full CI before finishing. In cloud sessions they also install dependencies at start and require the branch to be pushed at the end.
- Cloud sessions: reachable (GitHub).
- Note: `version.yml` is the repo's own (pushes with the `RELEASE_DEPLOY_KEY` secret and bumps `VERSION` directly).
