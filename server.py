import base64
import mimetypes
import os
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from urllib.parse import quote, unquote, urljoin
from xml.sax.saxutils import escape

import httpx
import vobject
from mcp.server.mcpserver import Context, MCPServer
from pydantic import BaseModel, ConfigDict
from mcp_types import CallToolResult
from vobject.icalendar import utc as ICAL_UTC

from file_transfer import FileStore, FileTransferError, FilesExtension, mark_file_argument, refusal

NC_HOST = os.environ["NEXTCLOUD_HOST"].rstrip("/")
NC_USER = os.environ["NEXTCLOUD_USERNAME"]
NC_PASS = os.environ["NEXTCLOUD_PASSWORD"]
# remote-mcp-manager injects HOST/PORT; BIND_HOST/BIND_PORT remain for standalone runs.
BIND_HOST = os.environ.get("HOST") or os.environ.get("BIND_HOST", "127.0.0.1")
BIND_PORT = int(os.environ.get("PORT") or os.environ.get("BIND_PORT", "8082"))
MAX_UPLOAD_MB = float(os.environ.get("MAX_UPLOAD_MB", "200"))
MAX_BATCH_EVENTS = 100

DAV_ROOT = f"{NC_HOST}/remote.php/dav/files/{quote(NC_USER)}/"
CALDAV_ROOT = f"{NC_HOST}/remote.php/dav/calendars/{quote(NC_USER)}/"
CARDDAV_ROOT = f"{NC_HOST}/remote.php/dav/addressbooks/users/{quote(NC_USER)}/"
SPREED_API = f"{NC_HOST}/ocs/v2.php/apps/spreed/api/v1"
SPREED_API_V4 = f"{NC_HOST}/ocs/v2.php/apps/spreed/api/v4"
OCS_HEADERS = {"OCS-APIRequest": "true", "Accept": "application/json"}
DAV_NS = "{DAV:}"
CALDAV_NS = "{urn:ietf:params:xml:ns:caldav}"
CARDDAV_NS = "{urn:ietf:params:xml:ns:carddav}"

files = FileStore()
mcp = MCPServer("nextcloud", extensions=[FilesExtension()])
files.register_routes(mcp)


def _client() -> httpx.Client:
    return httpx.Client(auth=(NC_USER, NC_PASS), timeout=30.0)


def _dav_url(path: str) -> str:
    path = path.strip("/")
    return urljoin(DAV_ROOT, quote(path))


def _parse_propfind(xml_text: str, base_path: str) -> list[dict]:
    root = ET.fromstring(xml_text)
    entries = []
    for resp in root.findall(f"{DAV_NS}response"):
        href = resp.findtext(f"{DAV_NS}href") or ""
        propstat = resp.find(f"{DAV_NS}propstat")
        if propstat is None:
            continue
        prop = propstat.find(f"{DAV_NS}prop")
        is_dir = prop.find(f"{DAV_NS}resourcetype/{DAV_NS}collection") is not None
        size = prop.findtext(f"{DAV_NS}getcontentlength")
        mtime = prop.findtext(f"{DAV_NS}getlastmodified")
        name = unquote(href.rstrip("/").split("/")[-1])
        rel = unquote(href.split(f"/dav/files/{quote(NC_USER)}/", 1)[-1])
        if rel.strip("/") == base_path.strip("/"):
            continue
        entries.append({
            "name": name,
            "path": "/" + rel.strip("/"),
            "is_dir": is_dir,
            "size": int(size) if size else None,
            "modified": mtime,
        })
    return entries


def _parse_dt(value: str) -> datetime:
    text = value.strip()
    if "T" not in text:
        text += "T00:00:00"
    text = text.replace("Z", "+00:00")
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ICAL_UTC)
    return dt


def _fmt_dt(value) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _set_field(component, name: str, value) -> None:
    if hasattr(component, name):
        getattr(component, name).value = value
    else:
        component.add(name).value = value


def _list_collections(root_url: str, resource_tag: str) -> list[dict]:
    body = """<?xml version="1.0"?>
<d:propfind xmlns:d="DAV:">
  <d:prop><d:displayname/><d:resourcetype/></d:prop>
</d:propfind>"""
    with _client() as c:
        r = c.request("PROPFIND", root_url, content=body,
                       headers={"Depth": "1", "Content-Type": "application/xml"})
        r.raise_for_status()
    root = ET.fromstring(r.text)
    results = []
    for resp in root.findall(f"{DAV_NS}response"):
        href = resp.findtext(f"{DAV_NS}href") or ""
        propstat = resp.find(f"{DAV_NS}propstat")
        if propstat is None:
            continue
        prop = propstat.find(f"{DAV_NS}prop")
        restype = prop.find(f"{DAV_NS}resourcetype")
        if restype is None or restype.find(resource_tag) is None:
            continue
        path = unquote(href.rstrip("/").split("/")[-1])
        name = prop.findtext(f"{DAV_NS}displayname") or path
        results.append({"name": name, "path": path})
    return results


def _parse_dav_items(xml_text: str, data_tag: str, summarize) -> list[dict]:
    root = ET.fromstring(xml_text)
    items = []
    for resp in root.findall(f"{DAV_NS}response"):
        href = resp.findtext(f"{DAV_NS}href") or ""
        propstat = resp.find(f"{DAV_NS}propstat")
        if propstat is None:
            continue
        prop = propstat.find(f"{DAV_NS}prop")
        data = prop.findtext(data_tag)
        if not data:
            continue
        uid = unquote(href.rstrip("/").split("/")[-1])
        uid = uid[:-4] if uid.endswith(".ics") or uid.endswith(".vcf") else uid
        items.append(summarize(uid, data))
    return items


def _event_summary(ev) -> dict:
    return {
        "uid": ev.uid.value if hasattr(ev, "uid") else None,
        "summary": ev.summary.value if hasattr(ev, "summary") else None,
        "start": _fmt_dt(ev.dtstart.value) if hasattr(ev, "dtstart") else None,
        "end": _fmt_dt(ev.dtend.value) if hasattr(ev, "dtend") else None,
        "location": ev.location.value if hasattr(ev, "location") else None,
        "recurring": hasattr(ev, "rrule") or hasattr(ev, "recurrence_id"),
    }


def _parse_expanded_events(xml_text: str) -> list[dict]:
    """Parse a calendar-query REPORT response where each calendar-data blob may
    contain multiple expanded VEVENT occurrences (one per recurrence instance)."""
    root = ET.fromstring(xml_text)
    items = []
    for resp in root.findall(f"{DAV_NS}response"):
        propstat = resp.find(f"{DAV_NS}propstat")
        if propstat is None:
            continue
        prop = propstat.find(f"{DAV_NS}prop")
        data = prop.findtext(f"{CALDAV_NS}calendar-data")
        if not data:
            continue
        cal = vobject.readOne(data)
        for ev in getattr(cal, "vevent_list", []):
            items.append(_event_summary(ev))
    items.sort(key=lambda e: e["start"] or "")
    return items


def _todo_summary(vt) -> dict:
    return {
        "uid": vt.uid.value if hasattr(vt, "uid") else None,
        "summary": vt.summary.value if hasattr(vt, "summary") else None,
        "due": _fmt_dt(vt.due.value) if hasattr(vt, "due") else None,
        "status": vt.status.value if hasattr(vt, "status") else None,
        "percent_complete": int(vt.percent_complete.value) if hasattr(vt, "percent_complete") else None,
        "priority": int(vt.priority.value) if hasattr(vt, "priority") else None,
    }


def _parse_todos(xml_text: str) -> list[dict]:
    root = ET.fromstring(xml_text)
    items = []
    for resp in root.findall(f"{DAV_NS}response"):
        propstat = resp.find(f"{DAV_NS}propstat")
        if propstat is None:
            continue
        prop = propstat.find(f"{DAV_NS}prop")
        data = prop.findtext(f"{CALDAV_NS}calendar-data")
        if not data:
            continue
        cal = vobject.readOne(data)
        for vt in getattr(cal, "vtodo_list", []):
            items.append(_todo_summary(vt))
    items.sort(key=lambda t: t["due"] or "")
    return items


def _summarize_contact(uid: str, vcf_text: str) -> dict:
    card = vobject.readOne(vcf_text)
    return {
        "uid": uid,
        "full_name": card.fn.value if hasattr(card, "fn") else None,
        "emails": [e.value for e in getattr(card, "email_list", [])],
        "phones": [t.value for t in getattr(card, "tel_list", [])],
    }


def _event_url(calendar: str, uid: str) -> str:
    return urljoin(CALDAV_ROOT, f"{quote(calendar.strip('/'))}/{quote(uid)}.ics")


def _contact_url(addressbook: str, uid: str) -> str:
    return urljoin(CARDDAV_ROOT, f"{quote(addressbook.strip('/'))}/{quote(uid)}.vcf")


@mcp.tool()
def list_files(path: str = "/") -> list[dict]:
    """List files and folders inside a Nextcloud directory (non-recursive)."""
    body = """<?xml version="1.0"?>
<d:propfind xmlns:d="DAV:">
  <d:prop><d:resourcetype/><d:getcontentlength/><d:getlastmodified/></d:prop>
</d:propfind>"""
    with _client() as c:
        r = c.request("PROPFIND", _dav_url(path), content=body,
                       headers={"Depth": "1", "Content-Type": "application/xml"})
        r.raise_for_status()
        return _parse_propfind(r.text, path)


@mcp.tool()
def read_file(path: str, max_bytes: int = 2_000_000) -> str:
    """Read a text file's contents from Nextcloud. Fails for files larger than max_bytes."""
    with _client() as c:
        r = c.get(_dav_url(path))
        r.raise_for_status()
        if len(r.content) > max_bytes:
            raise ValueError(f"File exceeds max_bytes ({len(r.content)} > {max_bytes})")
        return r.text


@mcp.tool()
def write_file(path: str, content: str, create_folders: bool = False) -> str:
    """Create or overwrite a text file in Nextcloud. With create_folders=true, missing
    parent folders are created first. For binary files use upload_file."""
    with _client() as c:
        if create_folders:
            _ensure_parents(c, path)
        r = c.put(_dav_url(path), content=content.encode("utf-8"))
        r.raise_for_status()
        return f"Wrote {len(content)} chars to {path}"


def _ensure_parents(c: httpx.Client, path: str) -> None:
    """Create the missing parent folders of path (MKCOL answers 405 when one exists)."""
    parts = [p for p in path.strip("/").split("/")[:-1] if p]
    for i in range(1, len(parts) + 1):
        r = c.request("MKCOL", _dav_url("/".join(parts[:i])))
        if r.status_code not in (201, 405):
            r.raise_for_status()


@mcp.tool()
def upload_file(path: str, source_url: str | None = None, base64_content: str | None = None,
                content_type: str | None = None, create_folders: bool = True,
                upload_id: str | None = None) -> dict:
    """Upload a binary file (image, video, PDF...) to Nextcloud. Pass source_url (an
    http(s) URL the server downloads, e.g. a signed publicUrl from an image or video
    generator), base64_content for small files, or upload_id of a file you PUT to the URL
    from create_upload_url (best for local files; works without MCP file transfer support).
    Parent folders are created unless create_folders=false. Use create_share_link to get a
    public link afterwards."""
    if sum(bool(x) for x in (source_url, base64_content, upload_id)) != 1:
        raise ValueError("Pass exactly one of source_url, base64_content or upload_id")
    limit = int(MAX_UPLOAD_MB * 1024 * 1024)
    if upload_id:
        staged = files.take_upload(upload_id)
        try:
            data = staged.read_bytes()
        finally:
            files.discard(staged)
    elif source_url:
        if not source_url.lower().startswith(("http://", "https://")):
            raise ValueError("source_url must be http(s)")
        with httpx.Client(timeout=300.0, follow_redirects=True) as d:
            with d.stream("GET", source_url) as r:
                r.raise_for_status()
                chunks, size = [], 0
                for chunk in r.iter_bytes():
                    size += len(chunk)
                    if size > limit:
                        raise ValueError(f"File exceeds MAX_UPLOAD_MB ({MAX_UPLOAD_MB} MB)")
                    chunks.append(chunk)
                data = b"".join(chunks)
                content_type = content_type or r.headers.get("content-type", "").split(";")[0] or None
    else:
        data = base64.b64decode(base64_content)
        if len(data) > limit:
            raise ValueError(f"File exceeds MAX_UPLOAD_MB ({MAX_UPLOAD_MB} MB)")
    content_type = content_type or mimetypes.guess_type(path)[0] or "application/octet-stream"
    with httpx.Client(auth=(NC_USER, NC_PASS), timeout=300.0) as c:
        if create_folders:
            _ensure_parents(c, path)
        r = c.put(_dav_url(path), content=data, headers={"Content-Type": content_type})
        r.raise_for_status()
    return {"path": "/" + path.strip("/"), "size": len(data), "content_type": content_type}


@mcp.tool()
def create_upload_url() -> dict:
    """Get a one-shot URL (valid for an hour, up to MAX_UPLOAD_MB) to which a local file is
    sent with a plain HTTP PUT, e.g. `curl -sf -X PUT --data-binary @report.pdf '<upload_url>'`,
    without passing the bytes through the chat. Then call upload_file with the returned
    upload_id. Works with any client that can run curl or send an HTTP PUT; no MCP file
    transfer support or connector approval needed."""
    try:
        return files.reserve_upload(int(MAX_UPLOAD_MB * 1024 * 1024))
    except FileTransferError as e:
        raise ValueError(str(e)) from e


@mcp.tool()
def get_download_url(path: str) -> dict:
    """Get a one-hour download URL for a Nextcloud file, served by this MCP server (no
    Nextcloud login needed), e.g. to `curl -O` it or open it in a browser. No base64 and no
    MCP file transfer support needed. For a permanent public link use create_share_link."""
    import tempfile
    from pathlib import Path
    try:
        with _client() as c:
            with c.stream("GET", _dav_url(path)) as r:
                r.raise_for_status()
                ctype = r.headers.get("content-type", "").split(";")[0] or mimetypes.guess_type(path)[0] or "application/octet-stream"
                limit = int(MAX_UPLOAD_MB * 1024 * 1024)
                size = 0
                with tempfile.NamedTemporaryFile(dir=files.directory, delete=False) as tmp:
                    for chunk in r.iter_bytes():
                        size += len(chunk)
                        if size > limit:
                            Path(tmp.name).unlink(missing_ok=True)
                            raise ValueError(f"File exceeds MAX_UPLOAD_MB ({MAX_UPLOAD_MB} MB)")
                        tmp.write(chunk)
        return files.stage_download_link(Path(tmp.name), os.path.basename(path.rstrip("/")) or "file", ctype)
    except FileTransferError as e:
        raise ValueError(str(e)) from e


@mcp.tool()
def save_uploaded_file(path: str, file: dict, ctx: Context, create_folders: bool = True):
    """Save a file the user attached in Claude to Nextcloud at `path` (the file name is not
    appended: pass the full target path). Needs a client with MCP file upload support;
    otherwise use upload_file with source_url or base64_content. Parent folders are created
    unless create_folders=false."""
    arguments = {"path": path, "file": file, "create_folders": create_folders}
    limit = int(MAX_UPLOAD_MB * 1024 * 1024)
    try:
        if ctx.request_state is None:
            pending = files.request_upload(ctx, "save_uploaded_file", arguments, max_size=limit)
            if pending is not None:
                return pending
            data_path = None  # empty file: nothing to stage
        else:
            data_path = files.finish_upload(ctx, "save_uploaded_file", arguments)
        try:
            content = data_path.read_bytes() if data_path else b""
            content_type = file.get("mimeType")
            if not content_type or content_type == "application/octet-stream":
                content_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
            with httpx.Client(auth=(NC_USER, NC_PASS), timeout=300.0) as c:
                if create_folders:
                    _ensure_parents(c, path)
                r = c.put(_dav_url(path), content=content, headers={"Content-Type": content_type})
                r.raise_for_status()
        finally:
            if data_path:
                files.discard(data_path)
    except FileTransferError as e:
        return refusal(str(e))
    return f"Saved {len(content)} bytes to /{path.strip('/')}"


@mcp.tool()
def fetch_file(path: str, ctx: Context) -> CallToolResult:
    """Hand a Nextcloud file to the user as a file download in Claude (MCP file transfer),
    without base64. Needs a client with MCP file download support; otherwise use
    download_file or create_share_link."""
    import tempfile
    from pathlib import Path
    try:
        with _client() as c:
            with c.stream("GET", _dav_url(path)) as r:
                r.raise_for_status()
                ctype = r.headers.get("content-type", "").split(";")[0] or mimetypes.guess_type(path)[0] or "application/octet-stream"
                limit = int(MAX_UPLOAD_MB * 1024 * 1024)
                size = 0
                with tempfile.NamedTemporaryFile(dir=files.directory, delete=False) as tmp:
                    for chunk in r.iter_bytes():
                        size += len(chunk)
                        if size > limit:
                            Path(tmp.name).unlink(missing_ok=True)
                            return refusal(f"File exceeds MAX_UPLOAD_MB ({MAX_UPLOAD_MB} MB)")
                        tmp.write(chunk)
        return files.offer_download(ctx, Path(tmp.name), os.path.basename(path.rstrip("/")) or "file", ctype)
    except FileTransferError as e:
        return refusal(str(e))


@mcp.tool()
def download_file(path: str, max_bytes: int = 5_000_000) -> dict:
    """Download any file (also binary) from Nextcloud as base64 with its content type.
    Fails for files larger than max_bytes; for big files use create_share_link and
    pass its direct_url to the tool that needs the file."""
    with _client() as c:
        r = c.get(_dav_url(path))
        r.raise_for_status()
    if len(r.content) > max_bytes:
        raise ValueError(f"File exceeds max_bytes ({len(r.content)} > {max_bytes})")
    ctype = r.headers.get("content-type", "").split(";")[0] or mimetypes.guess_type(path)[0]
    return {"path": path, "content_type": ctype, "size": len(r.content),
            "base64": base64.b64encode(r.content).decode("ascii")}


@mcp.tool()
def delete_path(path: str) -> str:
    """Delete a file or folder (recursively) in Nextcloud."""
    with _client() as c:
        r = c.delete(_dav_url(path))
        r.raise_for_status()
        return f"Deleted {path}"


@mcp.tool()
def make_directory(path: str) -> str:
    """Create a folder in Nextcloud."""
    with _client() as c:
        r = c.request("MKCOL", _dav_url(path))
        r.raise_for_status()
        return f"Created directory {path}"


@mcp.tool()
def move_path(source: str, destination: str) -> str:
    """Move or rename a file/folder in Nextcloud."""
    with _client() as c:
        r = c.request("MOVE", _dav_url(source),
                       headers={"Destination": _dav_url(destination), "Overwrite": "F"})
        r.raise_for_status()
        return f"Moved {source} -> {destination}"


@mcp.tool()
def search_files(term: str, limit: int = 20) -> list[dict]:
    """Search files by name across Nextcloud using the unified search API."""
    with _client() as c:
        r = c.get(f"{NC_HOST}/ocs/v2.php/search/providers/files/search",
                   params={"term": term, "limit": limit}, headers=OCS_HEADERS)
        r.raise_for_status()
        data = r.json()
        entries = data.get("ocs", {}).get("data", {}).get("entries", [])
        return [{"title": e.get("title"), "subline": e.get("subline"),
                  "resourceUrl": e.get("resourceUrl")} for e in entries]


@mcp.tool()
def create_share_link(path: str, password: str | None = None, expire_date: str | None = None) -> dict:
    """Create a public read-only share link for a file or folder. expire_date format:
    YYYY-MM-DD. For a file, direct_url downloads the file itself (no Nextcloud page)."""
    payload = {"path": path, "shareType": 3, "permissions": 1}
    if password:
        payload["password"] = password
    if expire_date:
        payload["expireDate"] = expire_date
    with _client() as c:
        r = c.post(f"{NC_HOST}/ocs/v2.php/apps/files_sharing/api/v1/shares",
                    data=payload, headers=OCS_HEADERS)
        r.raise_for_status()
        share = r.json()["ocs"]["data"]
        url = share.get("url")
        # For a shared file, <url>/download serves the bytes directly, which is what
        # publishing tools (Instagram, ads, email attachments) need.
        return {"url": url, "direct_url": f"{url}/download" if url else None,
                "id": share.get("id"), "path": share.get("path")}


@mcp.tool()
def list_shares(path: str | None = None) -> list[dict]:
    """List active shares, optionally filtered to a specific path."""
    params = {"path": path} if path else {}
    with _client() as c:
        r = c.get(f"{NC_HOST}/ocs/v2.php/apps/files_sharing/api/v1/shares",
                   params=params, headers=OCS_HEADERS)
        r.raise_for_status()
        data = r.json()["ocs"]["data"]
        return [{"id": s.get("id"), "path": s.get("path"), "url": s.get("url"),
                  "share_type": s.get("share_type")} for s in data]


@mcp.tool()
def list_calendars() -> list[dict]:
    """List available Nextcloud calendars (name and path)."""
    return _list_collections(CALDAV_ROOT, f"{CALDAV_NS}calendar")


@mcp.tool()
def list_events(calendar: str, start: str, end: str) -> list[dict]:
    """List events in a Nextcloud calendar between start and end (ISO date/datetime
    strings, e.g. '2026-08-01' or '2026-08-01T00:00:00'). Recurring events are expanded
    server-side, so each occurrence in range is returned separately (marked
    recurring=true), not just the master event."""
    range_start = _parse_dt(start).astimezone(ICAL_UTC).strftime('%Y%m%dT%H%M%SZ')
    range_end = _parse_dt(end).astimezone(ICAL_UTC).strftime('%Y%m%dT%H%M%SZ')
    body = f"""<?xml version="1.0"?>
<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
  <d:prop><d:getetag/>
    <c:calendar-data>
      <c:expand start="{range_start}" end="{range_end}"/>
    </c:calendar-data>
  </d:prop>
  <c:filter>
    <c:comp-filter name="VCALENDAR">
      <c:comp-filter name="VEVENT">
        <c:time-range start="{range_start}" end="{range_end}"/>
      </c:comp-filter>
    </c:comp-filter>
  </c:filter>
</c:calendar-query>"""
    url = urljoin(CALDAV_ROOT, quote(calendar.strip("/")) + "/")
    with _client() as c:
        r = c.request("REPORT", url, content=body,
                       headers={"Depth": "1", "Content-Type": "application/xml"})
        r.raise_for_status()
    return _parse_expanded_events(r.text)


def _find_event_url(c: httpx.Client, calendar: str, uid: str) -> str:
    """Find an event's URL by UID, for objects whose file name is not <uid>.ics
    (the Nextcloud web app and other clients name them independently)."""
    body = f"""<?xml version="1.0"?>
<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
  <d:prop><c:calendar-data/></d:prop>
  <c:filter>
    <c:comp-filter name="VCALENDAR">
      <c:comp-filter name="VEVENT">
        <c:prop-filter name="UID">
          <c:text-match collation="i;octet">{escape(uid)}</c:text-match>
        </c:prop-filter>
      </c:comp-filter>
    </c:comp-filter>
  </c:filter>
</c:calendar-query>"""
    url = urljoin(CALDAV_ROOT, quote(calendar.strip("/")) + "/")
    r = c.request("REPORT", url, content=body,
                  headers={"Depth": "1", "Content-Type": "application/xml"})
    r.raise_for_status()
    # text-match is a substring match, so check the UID of each result.
    for resp in ET.fromstring(r.text).findall(f"{DAV_NS}response"):
        data = resp.findtext(f".//{CALDAV_NS}calendar-data")
        events = getattr(vobject.readOne(data), "vevent_list", []) if data else []
        if any(hasattr(ev, "uid") and ev.uid.value == uid for ev in events):
            return urljoin(CALDAV_ROOT, resp.findtext(f"{DAV_NS}href"))
    raise ValueError(f"No event with uid {uid} in calendar {calendar}")


def _fetch_event(c: httpx.Client, calendar: str, uid: str) -> tuple[str, str]:
    """Return (url, iCalendar text) of an event."""
    url = _event_url(calendar, uid)
    r = c.get(url)
    if r.status_code == 404:
        url = _find_event_url(c, calendar, uid)
        r = c.get(url)
    r.raise_for_status()
    return url, r.text


def _master_event(cal):
    """The series itself, not one of its overridden occurrences."""
    return next((ev for ev in cal.vevent_list if not hasattr(ev, "recurrence_id")), cal.vevent)


def _create_event(c: httpx.Client, calendar: str, summary: str, start: str, end: str,
                  location: str | None = None, description: str | None = None,
                  all_day: bool = False) -> dict:
    uid = str(uuid.uuid4())
    cal = vobject.iCalendar()
    ev = cal.add("vevent")
    ev.add("uid").value = uid
    ev.add("summary").value = summary
    if all_day:
        ev.add("dtstart").value = _parse_dt(start).date()
        ev.add("dtend").value = _parse_dt(end).date()
    else:
        ev.add("dtstart").value = _parse_dt(start)
        ev.add("dtend").value = _parse_dt(end)
    ev.add("dtstamp").value = datetime.now(ICAL_UTC)
    if location:
        ev.add("location").value = location
    if description:
        ev.add("description").value = description
    r = c.put(_event_url(calendar, uid), content=cal.serialize().encode("utf-8"),
              headers={"Content-Type": "text/calendar; charset=utf-8"})
    r.raise_for_status()
    return {"uid": uid, "summary": summary, "start": start, "end": end}


def _update_event(c: httpx.Client, calendar: str, uid: str, summary: str | None = None,
                  start: str | None = None, end: str | None = None,
                  location: str | None = None, description: str | None = None) -> dict:
    url, text = _fetch_event(c, calendar, uid)
    cal = vobject.readOne(text)
    ev = _master_event(cal)
    if summary is not None:
        _set_field(ev, "summary", summary)
    for name, value in (("dtstart", start), ("dtend", end)):
        if value is None:
            continue
        parsed = _parse_dt(value)
        # A date without time keeps an all-day event all-day.
        current = getattr(ev, name, None)
        if current is not None and not isinstance(current.value, datetime) and "T" not in value:
            parsed = parsed.date()
        _set_field(ev, name, parsed)
    if location is not None:
        _set_field(ev, "location", location)
    if description is not None:
        _set_field(ev, "description", description)
    r = c.put(url, content=cal.serialize().encode("utf-8"),
              headers={"Content-Type": "text/calendar; charset=utf-8"})
    r.raise_for_status()
    return {"uid": uid, "updated": True}


def _delete_event(c: httpx.Client, calendar: str, uid: str) -> dict:
    r = c.delete(_event_url(calendar, uid))
    if r.status_code == 404:
        r = c.delete(_find_event_url(c, calendar, uid))
    r.raise_for_status()
    return {"uid": uid, "deleted": True}


def _run_batch(items: list, apply) -> dict:
    """Apply an operation to every item over one connection. A failure does not
    stop the rest; each result carries the item's position in the request."""
    if not items:
        raise ValueError("The list is empty")
    if len(items) > MAX_BATCH_EVENTS:
        raise ValueError(f"Too many items ({len(items)} > {MAX_BATCH_EVENTS}); split the request")
    results = []
    with _client() as c:
        for index, item in enumerate(items):
            try:
                results.append({"index": index, "ok": True, **apply(c, item)})
            except Exception as e:  # reported per item, the batch goes on
                results.append({"index": index, "ok": False, "error": str(e)})
    failed = sum(not r["ok"] for r in results)
    return {"succeeded": len(results) - failed, "failed": failed, "results": results}


class NewEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str
    start: str
    end: str
    location: str | None = None
    description: str | None = None
    all_day: bool = False


class EventChanges(BaseModel):
    model_config = ConfigDict(extra="forbid")

    uid: str
    summary: str | None = None
    start: str | None = None
    end: str | None = None
    location: str | None = None
    description: str | None = None


@mcp.tool()
def get_event(calendar: str, uid: str) -> dict:
    """Get full details (including description) of a calendar event by uid."""
    with _client() as c:
        _, text = _fetch_event(c, calendar, uid)
    ev = _master_event(vobject.readOne(text))
    return {
        "uid": uid,
        "summary": ev.summary.value if hasattr(ev, "summary") else None,
        "start": _fmt_dt(ev.dtstart.value) if hasattr(ev, "dtstart") else None,
        "end": _fmt_dt(ev.dtend.value) if hasattr(ev, "dtend") else None,
        "location": ev.location.value if hasattr(ev, "location") else None,
        "description": ev.description.value if hasattr(ev, "description") else None,
    }


@mcp.tool()
def create_event(calendar: str, summary: str, start: str, end: str,
                  location: str | None = None, description: str | None = None,
                  all_day: bool = False) -> dict:
    """Create an event in a Nextcloud calendar. start/end are ISO date ('2026-08-20')
    or datetime ('2026-08-20T10:00:00') strings; set all_day=True for whole-day events
    (end is exclusive: a one-day event ends the next day)."""
    with _client() as c:
        return _create_event(c, calendar, summary, start, end, location, description, all_day)


@mcp.tool()
def create_events(calendar: str, events: list[NewEvent]) -> dict:
    """Create several events (up to 100) in one call; prefer it over repeating create_event.
    Each event takes the same fields as create_event. A failed event does not stop the
    others: check each result and retry only the failed ones, or you will duplicate events."""
    return _run_batch(events, lambda c, e: _create_event(c, calendar, **e.model_dump()))


@mcp.tool()
def update_event(calendar: str, uid: str, summary: str | None = None, start: str | None = None,
                  end: str | None = None, location: str | None = None,
                  description: str | None = None) -> dict:
    """Update fields of an existing calendar event. Only the fields passed are changed.
    For a recurring event this changes the whole series."""
    with _client() as c:
        return _update_event(c, calendar, uid, summary, start, end, location, description)


@mcp.tool()
def update_events(calendar: str, updates: list[EventChanges]) -> dict:
    """Update several events (up to 100) in one call. Each item has the uid plus only the
    fields to change. Recurring events are changed as a whole series. A failed item does
    not stop the others."""
    return _run_batch(updates, lambda c, u: _update_event(c, calendar, **u.model_dump()))


@mcp.tool()
def delete_event(calendar: str, uid: str) -> str:
    """Delete a calendar event by uid. For a recurring event this deletes the whole series."""
    with _client() as c:
        _delete_event(c, calendar, uid)
    return f"Deleted event {uid}"


@mcp.tool()
def delete_events(calendar: str, uids: list[str]) -> dict:
    """Delete several events (up to 100) in one call, by uid (get them with list_events).
    Deleting a recurring event's uid deletes the whole series, not one occurrence.
    A failed uid does not stop the others."""
    unique = list(dict.fromkeys(uids))  # expanded occurrences repeat the uid
    return _run_batch(unique, lambda c, uid: _delete_event(c, calendar, uid))


@mcp.tool()
def list_tasks(calendar: str, include_completed: bool = True) -> list[dict]:
    """List tasks (VTODO) in a Nextcloud calendar/task list. Set include_completed=False
    to only return tasks that are not yet COMPLETED."""
    body = """<?xml version="1.0"?>
<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
  <d:prop><d:getetag/><c:calendar-data/></d:prop>
  <c:filter>
    <c:comp-filter name="VCALENDAR">
      <c:comp-filter name="VTODO"/>
    </c:comp-filter>
  </c:filter>
</c:calendar-query>"""
    url = urljoin(CALDAV_ROOT, quote(calendar.strip("/")) + "/")
    with _client() as c:
        r = c.request("REPORT", url, content=body,
                       headers={"Depth": "1", "Content-Type": "application/xml"})
        r.raise_for_status()
    tasks = _parse_todos(r.text)
    if not include_completed:
        tasks = [t for t in tasks if t["status"] != "COMPLETED"]
    return tasks


@mcp.tool()
def get_task(calendar: str, uid: str) -> dict:
    """Get full details (including description) of a task by uid."""
    with _client() as c:
        r = c.get(_event_url(calendar, uid))
        r.raise_for_status()
    vt = vobject.readOne(r.text).vtodo
    summary = _todo_summary(vt)
    summary["description"] = vt.description.value if hasattr(vt, "description") else None
    return summary


@mcp.tool()
def create_task(calendar: str, summary: str, due: str | None = None,
                 description: str | None = None, priority: int | None = None) -> dict:
    """Create a task (VTODO) in a Nextcloud calendar/task list. due is an ISO date
    ('2026-08-20') or datetime ('2026-08-20T10:00:00') string. priority is 0-9
    (1=highest, 9=lowest, 0/None=undefined), matching the iCalendar VTODO convention."""
    uid = str(uuid.uuid4())
    cal = vobject.iCalendar()
    vt = cal.add("vtodo")
    vt.add("uid").value = uid
    vt.add("summary").value = summary
    vt.add("dtstamp").value = datetime.now(ICAL_UTC)
    vt.add("status").value = "NEEDS-ACTION"
    if due:
        vt.add("due").value = _parse_dt(due)
    if description:
        vt.add("description").value = description
    if priority is not None:
        vt.add("priority").value = priority
    with _client() as c:
        r = c.put(_event_url(calendar, uid), content=cal.serialize().encode("utf-8"),
                   headers={"Content-Type": "text/calendar; charset=utf-8"})
        r.raise_for_status()
    return {"uid": uid, "summary": summary, "due": due}


@mcp.tool()
def update_task(calendar: str, uid: str, summary: str | None = None, due: str | None = None,
                 description: str | None = None, completed: bool | None = None,
                 percent_complete: int | None = None, priority: int | None = None) -> dict:
    """Update fields of an existing task. Only the fields passed are changed. Set
    completed=True to mark the task COMPLETED (percent_complete is set to 100 and a
    COMPLETED timestamp is stamped); completed=False reopens it as NEEDS-ACTION."""
    with _client() as c:
        r = c.get(_event_url(calendar, uid))
        r.raise_for_status()
        cal = vobject.readOne(r.text)
        vt = cal.vtodo
        if summary is not None:
            _set_field(vt, "summary", summary)
        if due is not None:
            _set_field(vt, "due", _parse_dt(due))
        if description is not None:
            _set_field(vt, "description", description)
        if percent_complete is not None:
            _set_field(vt, "percent-complete", percent_complete)
        if priority is not None:
            _set_field(vt, "priority", priority)
        if completed is True:
            _set_field(vt, "status", "COMPLETED")
            _set_field(vt, "percent-complete", 100)
            _set_field(vt, "completed", datetime.now(ICAL_UTC))
        elif completed is False:
            _set_field(vt, "status", "NEEDS-ACTION")
        r2 = c.put(_event_url(calendar, uid), content=cal.serialize().encode("utf-8"),
                    headers={"Content-Type": "text/calendar; charset=utf-8"})
        r2.raise_for_status()
    return {"uid": uid, "updated": True}


@mcp.tool()
def delete_task(calendar: str, uid: str) -> str:
    """Delete a task by uid."""
    with _client() as c:
        r = c.delete(_event_url(calendar, uid))
        r.raise_for_status()
    return f"Deleted task {uid}"


@mcp.tool()
def list_addressbooks() -> list[dict]:
    """List available Nextcloud address books (name and path)."""
    return _list_collections(CARDDAV_ROOT, f"{CARDDAV_NS}addressbook")


@mcp.tool()
def list_contacts(addressbook: str) -> list[dict]:
    """List contacts (uid, full name, emails, phones) in a Nextcloud address book."""
    body = """<?xml version="1.0"?>
<c:addressbook-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav">
  <d:prop><d:getetag/><c:address-data/></d:prop>
</c:addressbook-query>"""
    url = urljoin(CARDDAV_ROOT, quote(addressbook.strip("/")) + "/")
    with _client() as c:
        r = c.request("REPORT", url, content=body,
                       headers={"Depth": "1", "Content-Type": "application/xml"})
        r.raise_for_status()
    return _parse_dav_items(r.text, f"{CARDDAV_NS}address-data", _summarize_contact)


@mcp.tool()
def get_contact(addressbook: str, uid: str) -> dict:
    """Get full details of a contact by uid, including organization if set."""
    with _client() as c:
        r = c.get(_contact_url(addressbook, uid))
        r.raise_for_status()
    card = vobject.readOne(r.text)
    return {
        "uid": uid,
        "full_name": card.fn.value if hasattr(card, "fn") else None,
        "emails": [e.value for e in getattr(card, "email_list", [])],
        "phones": [t.value for t in getattr(card, "tel_list", [])],
        "org": card.org.value[0] if hasattr(card, "org") and card.org.value else None,
    }


@mcp.tool()
def create_contact(addressbook: str, full_name: str, email: str | None = None,
                    phone: str | None = None, org: str | None = None) -> dict:
    """Create a contact in a Nextcloud address book."""
    uid = str(uuid.uuid4())
    card = vobject.vCard()
    card.add("uid").value = uid
    card.add("fn").value = full_name
    card.add("n").value = vobject.vcard.Name(family=full_name)
    if email:
        card.add("email").value = email
    if phone:
        card.add("tel").value = phone
    if org:
        card.add("org").value = [org]
    with _client() as c:
        r = c.put(_contact_url(addressbook, uid), content=card.serialize().encode("utf-8"),
                   headers={"Content-Type": "text/vcard; charset=utf-8"})
        r.raise_for_status()
    return {"uid": uid, "full_name": full_name}


@mcp.tool()
def update_contact(addressbook: str, uid: str, full_name: str | None = None,
                    email: str | None = None, phone: str | None = None,
                    org: str | None = None) -> dict:
    """Update fields of an existing contact. Only the fields passed are changed."""
    with _client() as c:
        r = c.get(_contact_url(addressbook, uid))
        r.raise_for_status()
        card = vobject.readOne(r.text)
        if full_name is not None:
            _set_field(card, "fn", full_name)
        if email is not None:
            _set_field(card, "email", email)
        if phone is not None:
            _set_field(card, "tel", phone)
        if org is not None:
            _set_field(card, "org", [org])
        r2 = c.put(_contact_url(addressbook, uid), content=card.serialize().encode("utf-8"),
                    headers={"Content-Type": "text/vcard; charset=utf-8"})
        r2.raise_for_status()
    return {"uid": uid, "updated": True}


@mcp.tool()
def delete_contact(addressbook: str, uid: str) -> str:
    """Delete a contact by uid."""
    with _client() as c:
        r = c.delete(_contact_url(addressbook, uid))
        r.raise_for_status()
    return f"Deleted contact {uid}"


@mcp.tool()
def list_talk_conversations() -> list[dict]:
    """List Nextcloud Talk conversations (rooms) visible to this user, with their token,
    display name, type and unread message count."""
    with _client() as c:
        r = c.get(f"{SPREED_API_V4}/room", headers=OCS_HEADERS)
        r.raise_for_status()
    rooms = r.json()["ocs"]["data"]
    return [{
        "token": rm.get("token"),
        "name": rm.get("displayName"),
        "type": rm.get("type"),
        "unread_messages": rm.get("unreadMessages"),
        "last_activity": rm.get("lastActivity"),
    } for rm in rooms]


@mcp.tool()
def get_talk_messages(token: str, last_known_message_id: int | None = None,
                       limit: int = 100) -> list[dict]:
    """Read chat messages from a Nextcloud Talk conversation identified by its token
    (see list_talk_conversations). Pass last_known_message_id (from a previous call) to
    fetch only messages after it; omit to get the most recent `limit` messages."""
    params = {"lookIntoFuture": 0, "limit": limit}
    if last_known_message_id:
        params["lastKnownMessageId"] = last_known_message_id
        params["includeLastKnown"] = 0
    with _client() as c:
        r = c.get(f"{SPREED_API}/chat/{quote(token)}", params=params, headers=OCS_HEADERS)
        r.raise_for_status()
    msgs = r.json()["ocs"]["data"]
    return [{
        "id": m.get("id"),
        "actor": m.get("actorDisplayName"),
        "message": m.get("message"),
        "timestamp": m.get("timestamp"),
    } for m in msgs]


@mcp.tool()
def send_talk_message(token: str, message: str) -> dict:
    """Send a chat message to a Nextcloud Talk conversation identified by its token
    (see list_talk_conversations)."""
    with _client() as c:
        r = c.post(f"{SPREED_API}/chat/{quote(token)}", data={"message": message},
                    headers=OCS_HEADERS)
        r.raise_for_status()
    data = r.json()["ocs"]["data"]
    return {"id": data.get("id"), "timestamp": data.get("timestamp")}


mark_file_argument(mcp, "save_uploaded_file", "file", max_size=int(MAX_UPLOAD_MB * 1024 * 1024),
                   description="The file to save.")


if __name__ == "__main__":
    mcp.run(transport="streamable-http", host=BIND_HOST, port=BIND_PORT)
