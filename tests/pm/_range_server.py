"""Shared Range-honoring loopback server for pm downloader tests.

Both test_downloader.py and test_store_resume.py exercise real downloads
through this one server instead of each re-implementing it. Behaviour is
configured with class attributes on :class:`RangeHandler`; the ``dl_server``
fixture starts one and resets its state.
"""

from __future__ import annotations

import hashlib
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


class RangeServer(ThreadingHTTPServer):
    # Eight range workers connect at once; the stdlib backlog of five resets valid requests on macOS.
    request_queue_size = 64
    # server_close() joins handlers so class-level fixture state cannot leak into the next test.
    daemon_threads = False


class RangeHandler(BaseHTTPRequestHandler):
    payloads: dict = {}
    ranges_seen: list = []           # (path, start, end) from real Range requests
    abort_after: int | None = None   # refuse bytes beyond this payload offset
    slow_per_chunk: float = 0.0      # sleep per served piece (pause tests)
    no_range: bool = False           # ignore Range, serve 200 full body
    etags: bool = True
    chunk: int = 1 << 20             # serve piece size
    # Pause tests hold one range in flight after its first real chunk until
    # the route has accepted the pause; other ranges report progress meanwhile.
    # Fixture teardown always releases the gate.
    pause_gate: threading.Event | None = None
    pause_gate_claimed: bool = False
    pause_gate_lock = threading.Lock()

    def log_message(self, *args):
        pass

    def end_headers(self):
        payload = self.payloads.get(self.path)
        if payload is not None and self.etags:
            self.send_header("ETag", '"' + hashlib.sha256(payload).hexdigest() + '"')
        super().end_headers()

    def do_GET(self):
        payload = self.payloads.get(self.path)
        if payload is None:
            self.send_error(404)
            return
        if self.no_range:
            # A server that ignores Range: 200 with the full body, even
            # when the client asked for a byte range.
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            served = 0
            while served < len(payload):
                if self.abort_after is not None and served >= self.abort_after:
                    self.connection.close()
                    return
                if self.slow_per_chunk:
                    time.sleep(self.slow_per_chunk)
                piece = payload[served:served + self.chunk]
                self.wfile.write(piece)
                self.wfile.flush()
                served += len(piece)
            return
        rng = self.headers.get("Range")
        if rng:
            spec = rng.removeprefix("bytes=")
            if spec == "0-0":
                # probe: 206 with total from Content-Range, 1 byte body
                total = len(payload)
                self.send_response(206)
                self.send_header("Content-Range", f"bytes 0-0/{total}")
                self.send_header("Content-Length", "1")
                self.end_headers()
                self.wfile.write(payload[:1])
                self.wfile.flush()
                return
            start_s, end_s = spec.split("-", 1)
            start, end = int(start_s), int(end_s)
            self.ranges_seen.append((self.path, start, end))
            body = payload[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range",
                             f"bytes {start}-{end}/{len(payload)}")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            served = 0
            while served < len(body):
                if self.abort_after is not None and start + served >= self.abort_after:
                    self.connection.close()
                    return
                if self.slow_per_chunk:
                    time.sleep(self.slow_per_chunk)
                end = served + self.chunk
                if self.abort_after is not None:
                    end = min(end, self.abort_after - start)
                piece = body[served:end]
                first_piece = served == 0
                self.wfile.write(piece)
                self.wfile.flush()
                served += len(piece)
                gate = self.pause_gate
                if first_piece and gate is not None:
                    with self.pause_gate_lock:
                        should_wait = not self.pause_gate_claimed
                        if should_wait:
                            type(self).pause_gate_claimed = True
                    if should_wait:
                        gate.wait()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        self.wfile.flush()


def _reset_handler() -> None:
    RangeHandler.payloads = {}
    RangeHandler.ranges_seen = []
    RangeHandler.abort_after = None
    RangeHandler.slow_per_chunk = 0.0
    RangeHandler.no_range = False
    RangeHandler.etags = True
    RangeHandler.chunk = 1 << 20
    RangeHandler.pause_gate = None
    RangeHandler.pause_gate_claimed = False


@pytest.fixture
def dl_server():
    _reset_handler()
    server = RangeServer(("127.0.0.1", 0), RangeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        if RangeHandler.pause_gate is not None:
            RangeHandler.pause_gate.set()
        server.shutdown()
        server.server_close()
        # Tests configure the shared class directly; subclasses served without
        # this fixture inherit whatever the last test left (e.g. no_range).
        _reset_handler()


def url(server, path: str) -> str:
    return f"http://127.0.0.1:{server.server_port}{path}"
