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
  as individual occurrences.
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
