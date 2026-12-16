"""Tests for download_extract.sh against a local server that cuts
connections part way, refuses for a while, or changes the file mid-download.
Needs bash and curl; no real network calls.

Run with:

    python -m unittest test_download_extract.py
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SCRIPT = ROOT / "download_extract.sh"


class FakeGeofabrik:
    """Serves /x.osm.pbf (with Range support) and /x.osm.pbf.md5.

    - cut_after: for the first `cuts` file requests, send only this many bytes
      of the answer and then drop the connection.
    - fail_first: answer the first this-many file requests with 503.
    - change_after_first: serve `next_body` from the second file request on.
    """

    def __init__(self, body: bytes, cut_after: int = 0, cuts: int = 0, fail_first: int = 0, next_body: bytes | None = None):
        self.body = body
        self.cut_after = cut_after
        self.cuts = cuts
        self.fail_first = fail_first
        self.next_body = next_body
        self.requests: list[str | None] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                if self.path.endswith(".md5"):
                    digest = hashlib.md5(fake.current_body()).hexdigest()
                    payload = f"{digest}  x-latest.osm.pbf\n".encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                fake.requests.append(self.headers.get("Range"))
                n = len(fake.requests)
                if n <= fake.fail_first:
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                body = fake.current_body()
                start = 0
                rng = self.headers.get("Range")
                if rng:
                    start = int(rng.split("=")[1].split("-")[0])
                    if start >= len(body):
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{len(body)}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
                else:
                    self.send_response(200)
                chunk = body[start:]
                self.send_header("Content-Length", str(len(chunk)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                if n - fake.fail_first <= fake.cuts:
                    self.wfile.write(chunk[: fake.cut_after])
                    self.wfile.flush()
                    self.close_connection = True
                    self.connection.shutdown(2)
                    return
                self.wfile.write(chunk)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/x-latest.osm.pbf"

    def current_body(self) -> bytes:
        file_requests = len(self.requests)
        if self.next_body is not None and file_requests >= 2:
            return self.next_body
        return self.body

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@unittest.skipIf(shutil.which("curl") is None or shutil.which("bash") is None, "needs bash and curl")
class DownloadExtractTest(unittest.TestCase):
    BODY = bytes(range(256)) * 400  # 102,400 bytes

    def download(self, fake: FakeGeofabrik, tries: int = 6) -> tuple[int, bytes, str]:
        self.addCleanup(fake.close)
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        out = tmp / "x.osm.pbf"
        env = dict(os.environ, DOWNLOAD_TRIES=str(tries), DOWNLOAD_BACKOFF_SECONDS="0")
        env.pop("http_proxy", None)
        env.pop("HTTP_PROXY", None)
        env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1"
        result = subprocess.run(
            ["bash", str(SCRIPT), fake.url, str(out)], env=env, capture_output=True, text=True, timeout=120
        )
        return result.returncode, out.read_bytes() if out.exists() else b"", result.stdout + result.stderr

    def test_plain_download(self):
        code, data, log = self.download(FakeGeofabrik(self.BODY))
        self.assertEqual(code, 0, log)
        self.assertEqual(data, self.BODY)

    def test_dropped_connections_resume_instead_of_restarting(self):
        fake = FakeGeofabrik(self.BODY, cut_after=30_000, cuts=3)
        code, data, log = self.download(fake)
        self.assertEqual(code, 0, log)
        self.assertEqual(data, self.BODY)
        # The first request starts at zero; every later one continues.
        self.assertIsNone(fake.requests[0])
        self.assertEqual(len(fake.requests), 4)
        self.assertTrue(all(r and not r.startswith("bytes=0-") for r in fake.requests[1:]), fake.requests)

    def test_waits_out_server_errors(self):
        code, data, log = self.download(FakeGeofabrik(self.BODY, fail_first=3))
        self.assertEqual(code, 0, log)
        self.assertEqual(data, self.BODY)

    def test_a_file_that_changed_mid_download_is_fetched_again_whole(self):
        new_body = bytes(reversed(self.BODY))
        fake = FakeGeofabrik(self.BODY, cut_after=30_000, cuts=1, next_body=new_body)
        code, data, log = self.download(fake)
        self.assertEqual(code, 0, log)
        self.assertEqual(data, new_body)
        self.assertIn("Checksum mismatch", log)

    def test_gives_up_after_the_last_try(self):
        code, _data, log = self.download(FakeGeofabrik(self.BODY, fail_first=100), tries=3)
        self.assertNotEqual(code, 0)
        self.assertIn("Gave up", log)


if __name__ == "__main__":
    unittest.main()
