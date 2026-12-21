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


if __name__ == "__main__":
    unittest.main()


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
