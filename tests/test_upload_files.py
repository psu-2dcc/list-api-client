"""Tests for Client.upload_files against a fake transport. Run: python -m unittest"""

from __future__ import annotations

import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import requests
from requests.adapters import BaseAdapter

from listapi import Client


class FakeServer(BaseAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[requests.PreparedRequest] = []

    def send(self, request, **kwargs):  # type: ignore[no-untyped-def]
        self.calls.append(request)
        resp = requests.Response()
        ok = request.method == "POST" and request.path_url.endswith("/sample-activities/7/files/upload-many")
        resp.status_code = 200 if ok else 404
        resp._content = json.dumps([{"id": 1}] if ok else {}).encode()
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


if __name__ == "__main__":
    unittest.main()
