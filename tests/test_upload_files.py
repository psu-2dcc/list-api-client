"""Tests for Client.upload_files against a fake transport. Run: python -m unittest"""

from __future__ import annotations

import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import requests
from requests.adapters import BaseAdapter

from listapi import Client, NotFoundError


class FakeServer(BaseAdapter):
    """Activity 7 exists. ``has_many`` False mimics a server without files/upload-many."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[requests.PreparedRequest] = []
        self.has_many = True
        self.missing_status = 404

    def send(self, request, **kwargs):  # type: ignore[no-untyped-def]
        self.calls.append(request)
        resp = requests.Response()
        path = request.path_url
        many = request.method == "POST" and path.endswith("/sample-activities/7/files/upload-many")
        one = request.method == "POST" and path.endswith("/sample-activities/7/files/upload")
        ok = (many and self.has_many) or one
        resp.status_code = 200 if ok else (self.missing_status if many else 404)
        payload: object = {}
        if many and ok:
            payload = [{"id": 1}]
        elif one:
            payload = {"id": 2}
        resp._content = json.dumps(payload).encode()
        resp.headers["Content-Type"] = "application/json"
        resp.request = request
        resp.url = request.url
        return resp

    def close(self) -> None:
        pass


class UploadFilesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = FakeServer()
        self.client = Client("https://list.test", api_key="k")
        self.client._session.mount("https://", self.server)

    def _body(self) -> bytes:
        body = self.server.calls[-1].body
        return body if isinstance(body, bytes) else body.read()

    def test_folder_and_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.csv"
            path.write_bytes(b"x,y")
            path2 = Path(tmp) / "b.txt"
            path2.write_bytes(b"hello")
            out = self.client.upload_files(7, [path, path2], folder="raw/scan1")
        self.assertEqual(out, [{"id": 1}])
        body = self._body()
        self.assertEqual(body.count(b'name="UploadFile"'), 2)
        self.assertIn(b'filename="a.csv"', body)
        self.assertIn(b'filename="b.txt"', body)
        self.assertIn(b'name="Folder"\r\n\r\nraw/scan1', body)

    def test_no_folder_sends_no_field(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "b.txt"
            path.write_bytes(b"hello")
            self.client.upload_files(7, [path])
        self.assertNotIn(b'name="Folder"', self._body())

    def test_closes_file_handles(self) -> None:
        opened: list = []
        real = Path.open

        def spy(self_, *a, **k):  # type: ignore[no-untyped-def]
            fh = real(self_, *a, **k)
            opened.append(fh)
            return fh

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "b.txt"
            path.write_bytes(b"hello")
            with mock.patch.object(Path, "open", spy):
                self.client.upload_files(7, [path], folder="x")
        self.assertEqual(len(opened), 1)
        self.assertTrue(all(fh.closed for fh in opened))

    def _files(self, tmp: str) -> list[Path]:
        out = []
        for name in ("a.csv", "b.txt"):
            p = Path(tmp) / name
            p.write_bytes(name.encode())
            out.append(p)
        return out

    def test_falls_back_to_single_uploads_on_404(self) -> None:
        self.server.has_many = False
        with tempfile.TemporaryDirectory() as tmp:
            out = self.client.upload_files(7, self._files(tmp), folder="raw")
        self.assertEqual(out, [{"id": 2}, {"id": 2}])
        paths = [c.path_url for c in self.server.calls]
        self.assertTrue(paths[0].endswith("/files/upload-many"))
        self.assertEqual([p.rsplit("/", 1)[1] for p in paths[1:]], ["upload", "upload"])
        for call in self.server.calls[1:]:
            body = call.body if isinstance(call.body, bytes) else call.body.read()
            self.assertIn(b'name="Folder"\r\n\r\nraw', body)

    def test_falls_back_on_405_too(self) -> None:
        self.server.has_many = False
        self.server.missing_status = 405
        with tempfile.TemporaryDirectory() as tmp:
            out = self.client.upload_files(7, self._files(tmp), folder="raw")
        self.assertEqual(out, [{"id": 2}, {"id": 2}])

    def test_fallback_is_remembered(self) -> None:
        self.server.has_many = False
        with tempfile.TemporaryDirectory() as tmp:
            files = self._files(tmp)
            self.client.upload_files(7, files)
            self.server.calls.clear()
            self.client.upload_files(7, files)
        self.assertEqual(len(self.server.calls), 2)
        self.assertTrue(all(c.path_url.endswith("/files/upload") for c in self.server.calls))

    def test_unknown_activity_is_a_plain_404(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(NotFoundError):
                self.client.upload_files(8, self._files(tmp))
        self.assertFalse(self.client._upload_many_missing)


if __name__ == "__main__":
    unittest.main()
