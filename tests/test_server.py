import base64
import os
import unittest
from unittest import mock

import httpx

os.environ.setdefault("NEXTCLOUD_HOST", "https://cloud.example.com")
os.environ.setdefault("NEXTCLOUD_USERNAME", "bot")
os.environ.setdefault("NEXTCLOUD_PASSWORD", "pw")

import server  # noqa: E402

_RealClient = httpx.Client


class FileTests(unittest.TestCase):
    def setUp(self):
        self.seen = []

    def patch(self, handler):
        def factory(*args, **kwargs):
            def wrapped(request):
                self.seen.append((request.method, request.url.host, request.url.path, request.read(), request.headers.get("content-type")))
                return handler(request)
            kwargs["transport"] = httpx.MockTransport(wrapped)
            return _RealClient(*args, **kwargs)
        return mock.patch.object(server.httpx, "Client", factory)

    def test_upload_from_url_creates_folders_and_puts_bytes(self):
        def handler(r):
            if r.url.host == "cdn.example.com":
                return httpx.Response(200, content=b"\x89PNG", headers={"content-type": "image/png"})
            if r.method == "MKCOL":
                return httpx.Response(405 if r.url.path.endswith("/Marketing") else 201)
            return httpx.Response(201)
        with self.patch(handler):
            out = server.upload_file("/Marketing/Carruseles/slide 1.png", source_url="https://cdn.example.com/s.png?sig=x")
        self.assertEqual(out, {"path": "/Marketing/Carruseles/slide 1.png", "size": 4, "content_type": "image/png"})
        methods = [(m, p) for m, h, p, _, _ in self.seen if h == "cloud.example.com"]
        self.assertEqual(methods, [
            ("MKCOL", "/remote.php/dav/files/bot/Marketing"),
            ("MKCOL", "/remote.php/dav/files/bot/Marketing/Carruseles"),
            ("PUT", "/remote.php/dav/files/bot/Marketing/Carruseles/slide 1.png"),
        ])
        self.assertEqual(self.seen[-1][3], b"\x89PNG")
        self.assertEqual(self.seen[-1][4], "image/png")

    def test_upload_base64_guesses_type_and_needs_one_source(self):
        with self.patch(lambda r: httpx.Response(201)):
            out = server.upload_file("informe.pdf", base64_content=base64.b64encode(b"%PDF").decode(), create_folders=False)
        self.assertEqual(out["content_type"], "application/pdf")
        with self.assertRaises(ValueError):
            server.upload_file("x.png")

    def test_download_returns_base64(self):
        with self.patch(lambda r: httpx.Response(200, content=b"\x00\x01", headers={"content-type": "video/mp4"})):
            out = server.download_file("/v.mp4")
        self.assertEqual(out["base64"], "AAE=")
        self.assertEqual(out["content_type"], "video/mp4")
        with self.patch(lambda r: httpx.Response(200, content=b"x" * 10)):
            with self.assertRaises(ValueError):
                server.download_file("/big.bin", max_bytes=5)

    def test_share_link_has_direct_url(self):
        body = {"ocs": {"data": {"url": "https://cloud.example.com/s/AbC", "id": "7", "path": "/a.png"}}}
        with self.patch(lambda r: httpx.Response(200, json=body)):
            out = server.create_share_link("/a.png")
        self.assertEqual(out["direct_url"], "https://cloud.example.com/s/AbC/download")


class UploadedFileTests(unittest.TestCase):
    """save_uploaded_file: first call asks for an upload, second call writes the staged bytes to Nextcloud."""

    patch = FileTests.patch

    def setUp(self):
        self.seen = []

    def test_two_call_upload_puts_staged_bytes(self):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace

        import file_transfer as ft

        os.environ["MCP_PUBLIC_URL"] = "https://mcp.example.com/mcp/nc"
        with tempfile.TemporaryDirectory() as tmp:
            server.files = ft.FileStore(directory=Path(tmp))
            caps = SimpleNamespace(extensions={ft.FILES: {"upload": {}}})
            file = {"id": "f1", "name": "r.pdf", "mimeType": "application/pdf", "size": 4}
            first = server.save_uploaded_file("/Docs/r.pdf", file, SimpleNamespace(client_capabilities=caps, request_state=None))
            upload_id = first.request_state
            staged = Path(tmp) / f"up-{upload_id}"
            staged.write_bytes(b"%PDF")
            server.files.uploads[upload_id].received = True
            with self.patch(lambda r: httpx.Response(201)):
                out = server.save_uploaded_file("/Docs/r.pdf", file, SimpleNamespace(client_capabilities=caps, request_state=upload_id))
            self.assertEqual(out, "Saved 4 bytes to /Docs/r.pdf")
            put = [s for s in self.seen if s[0] == "PUT"][-1]
            self.assertEqual((put[3], put[4]), (b"%PDF", "application/pdf"))
            self.assertFalse(staged.exists())


class LinkUploadTests(unittest.TestCase):
    patch = FileTests.patch

    def setUp(self):
        self.seen = []

    def test_upload_file_takes_an_upload_id(self):
        import tempfile
        from pathlib import Path

        import file_transfer as ft

        os.environ["MCP_PUBLIC_URL"] = "https://mcp.example.com/mcp/nc"
        with tempfile.TemporaryDirectory() as tmp:
            server.files = ft.FileStore(directory=Path(tmp))
            info = server.create_upload_url()
            self.assertTrue(info["upload_url"].startswith("https://mcp.example.com/mcp/nc/files/"))
            (Path(tmp) / f"up-{info['upload_id']}").write_bytes(b"data")
            server.files.uploads[info["upload_id"]].received = True
            with self.patch(lambda r: httpx.Response(201)):
                out = server.upload_file("/Docs/a.bin", upload_id=info["upload_id"])
            self.assertEqual(out["size"], 4)
            put = [s for s in self.seen if s[0] == "PUT"][-1]
            self.assertEqual(put[3], b"data")


class CalendarBatchTests(unittest.TestCase):
    patch = FileTests.patch

    CAL = "/remote.php/dav/calendars/bot/personal/"

    def setUp(self):
        self.seen = []

    def ics(self, uid, start="DTSTART:20270110T100000Z", end="DTEND:20270110T110000Z"):
        return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
                f"UID:{uid}\r\nSUMMARY:Old\r\n{start}\r\n{end}\r\n"
                "END:VEVENT\r\nEND:VCALENDAR\r\n")

    def report(self, uid, name):
        return httpx.Response(207, text=(
            '<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
            f"<d:response><d:href>{self.CAL}{name}</d:href><d:propstat><d:prop>"
            f"<c:calendar-data>{self.ics(uid)}</c:calendar-data>"
            "</d:prop></d:propstat></d:response></d:multistatus>"))

    def test_create_events_reports_each_result(self):
        def handler(r):
            return httpx.Response(500 if b"SUMMARY:Bad" in r.content else 201)
        events = [server.NewEvent(summary=s, start="2027-01-10", end="2027-01-11", all_day=True)
                  for s in ("One", "Bad", "Two")]
        with self.patch(handler):
            out = server.create_events("personal", events)
        self.assertEqual((out["succeeded"], out["failed"]), (2, 1))
        self.assertEqual([r["ok"] for r in out["results"]], [True, False, True])
        self.assertEqual(len({s[2] for s in self.seen}), 3)

    def test_batch_size_is_limited(self):
        with self.assertRaises(ValueError):
            server.delete_events("personal", [])
        with self.assertRaises(ValueError):
            server.delete_events("personal", [str(i) for i in range(101)])

    def test_delete_events_resolves_other_file_names_and_dedupes(self):
        def handler(r):
            if r.method == "REPORT":
                return self.report("web-uid", "ABC.ics") if b">web-uid<" in r.content else httpx.Response(
                    207, text='<d:multistatus xmlns:d="DAV:"/>')
            return httpx.Response(204 if r.url.path.endswith(("/mine.ics", "/ABC.ics")) else 404)
        with self.patch(handler):
            out = server.delete_events("personal", ["mine", "web-uid", "mine", "gone"])
        self.assertEqual([(r["uid"] if r["ok"] else None) for r in out["results"]], ["mine", "web-uid", None])
        self.assertIn("No event with uid gone", out["results"][2]["error"])
        self.assertIn(("DELETE", self.CAL + "ABC.ics"), [(s[0], s[2]) for s in self.seen])

    def test_partial_uid_match_is_not_deleted(self):
        def handler(r):
            if r.method == "REPORT":
                return self.report("abc-long", "X.ics")
            return httpx.Response(404)
        with self.patch(handler):
            out = server.delete_events("personal", ["abc"])
        self.assertEqual(out["failed"], 1)
        self.assertNotIn(self.CAL + "X.ics", [s[2] for s in self.seen])

    def test_update_events_keeps_all_day(self):
        def handler(r):
            if r.method == "GET":
                return httpx.Response(200, text=self.ics(
                    "u1", "DTSTART;VALUE=DATE:20270110", "DTEND;VALUE=DATE:20270111"))
            return httpx.Response(204)
        with self.patch(handler):
            out = server.update_events("personal", [server.EventChanges(
                uid="u1", summary="New", start="2027-02-01", end="2027-02-02")])
        self.assertEqual(out["succeeded"], 1)
        body = self.seen[-1][3]
        self.assertIn(b"SUMMARY:New", body)
        self.assertIn(b"DTSTART;VALUE=DATE:20270201", body)


if __name__ == "__main__":
    unittest.main()
