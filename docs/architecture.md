# Architecture

`server.py` is a single-file MCP server (streamable-http transport, via the
`mcp` package's `MCPServer`) that proxies calls to a Nextcloud instance.

## Layers

- **Files**: WebDAV (`PROPFIND`, `GET`, `PUT`, `DELETE`, `MKCOL`, `MOVE`) under
  `/remote.php/dav/files/{user}/`, plus the unified search OCS endpoint and
  the file-sharing OCS API.
- **Calendars**: CalDAV under `/remote.php/dav/calendars/{user}/`. Events and
  tasks (VTODO) are built/parsed with `vobject`. `list_events` uses a
  server-side `calendar-query` with `c:expand` so recurring events come back
  as individual occurrences. `create_events`, `update_events` and
  `delete_events` handle up to 100 events per call over one connection and
  report success or failure per item (not transactional). Events are addressed
  by UID: `<uid>.ics` first, then a UID query for objects named otherwise.
- **Address books**: CardDAV under `/remote.php/dav/addressbooks/users/{user}/`,
  contacts as vCards via `vobject`.
- **Talk**: Nextcloud Talk's OCS Spreed API (`/ocs/v2.php/apps/spreed/api/`)
  for listing conversations and reading/sending chat messages.

All Nextcloud calls use HTTP Basic auth (`NEXTCLOUD_USERNAME` /
`NEXTCLOUD_PASSWORD`) through a short-lived `httpx.Client` per request
(`_client()`).

## Adding a tool

Add a function decorated with `@mcp.tool()`; its docstring becomes the tool
description shown to the agent. Keep request/response shaping (XML/vCard/
iCalendar parsing) in a private helper near the existing `_parse_*` /
`_summarize_*` functions so tools stay thin.

## File transfers (MCP files extension)

`file_transfer.py` implements the experimental `io.modelcontextprotocol/files` extension on top of `mcp` 2.4 (the server advertises `upload` in `capabilities.extensions`).

- `save_uploaded_file(path, file)`: file upload from Claude. The first call returns an `input_required` result with an upload target (`$MCP_PUBLIC_URL/files/<random id>`, `PUT`, `credentials: "omit"`); the second call, carrying `requestState`, checks size and digest of the staged file and writes it to Nextcloud with a WebDAV `PUT`.
- `fetch_file(path)`: file download to Claude. Streams the file into the staging directory and returns a download target in the result `_meta`.
- The existing `upload_file` / `download_file` (URL or base64) are unchanged and remain the fallback for clients without the extension.
- `GET`/`PUT /files/<id>` are the only HTTP routes of the server besides `/mcp`. The id is the credential (random, single use for uploads, one hour). remote-mcp-manager forwards exactly that path.
- Config: `MCP_PUBLIC_URL` (set by the manager; use the public `https://host` of the server when running standalone) and optional `FILE_STAGING_DIR` (default `$TMPDIR/mcp-files`). Staged files are deleted after use or after an hour.
- Claude only transfers files for connectors added from its Connectors Directory whose file hosts Anthropic approved.

### Link-based transfers (no extension, no approval)

Claude only uses the extension above for connectors from its directory with approved hosts. For every other client the same staging area works with plain URLs:

- `create_upload_url()` returns a one-shot `upload_url` (valid an hour, up to `MAX_UPLOAD_MB`) and an `upload_id`. The caller sends the file with `curl -sf -X PUT --data-binary @FILE '<upload_url>'` (Claude Code, or a sandbox that may reach the host) and then calls `upload_file(path, upload_id=...)`.
- `get_download_url(path)` stages a Nextcloud file and returns a one-hour `download_url` to `curl -O` or open in a browser.
- Both rely on `MCP_PUBLIC_URL` (the manager injects it) and the manager's `/mcp/<slug>/files/<id>` route; the random id is the credential.
