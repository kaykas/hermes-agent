"""Stalled-SSE replay: the stream watchdog must abort a hung gemini-4-argon completion.

gemini-4-argon streams through the native Gemini adapter (``GeminiNativeClient``): the
request client is not an OpenAI SDK client, its httpx client sits on ``_http``, and the
stream it returns is a plain generator with no ``.response``. A stale kill therefore
reaches the parked reader only through the pool-socket sweep in ``force_close_tcp_sockets``.
If that sweep cannot see the adapter's pool, the kill reports ``tcp_force_closed=0``, the
reader stays parked until the socket read timeout (1200s on the adapter's own client), and
the watchdog re-kills the same attempt every stale window. That is the "stale stream /
read timeout" loop reported for argon.

Each test replays a recorded argon SSE transcript from a loopback server that stops
sending data partway through. Contentless SSE comment frames keep arriving during the stall,
as a degraded proxy sends them. The production ``_StreamingCall`` worker and monitor threads
drive the request. The pass condition is that the stalled attempt aborts within one
chunk-timeout interval (the stale window) of the last real chunk, well before the read
timeout.
"""
import importlib
import json
import os
import shutil
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

# Module level on purpose: importing ``run_agent`` runs the bootstrap's interrupted-update check,
# which must happen at collection, before the home I/O guard is armed. The fallback exists only so
# the replay transcript and server stay importable by a bare interpreter without Hermes' deps.
try:
    import run_agent
    from agent import chat_completion_helpers as helpers
    from agent.agent_runtime_helpers import force_close_tcp_sockets
    from agent.process_bootstrap import build_keepalive_http_client, close_shared_transports
    from agent.ssl_verify import _stdlib_ssl_context_class, resolve_httpx_verify
except ModuleNotFoundError:
    run_agent = None

pytestmark = pytest.mark.skipif(run_agent is None, reason="needs the Hermes test environment")
GeminiNativeClient = None


@pytest.fixture
def gemini_native_adapter(monkeypatch):
    """Load the real client from the isolated home's external ``google`` plugin.

    FLEET_TEST_GOOGLE_PLUGIN_SOURCE provisions a disposable plugin copy for a
    local replay. Without it, use an already-installed plugin or skip exactly
    like the other external-provider integration tests.
    """
    from hermes_constants import get_hermes_home

    source = os.environ.get("FLEET_TEST_GOOGLE_PLUGIN_SOURCE")
    target = get_hermes_home() / "plugins/google"
    if source and not target.exists():
        source_path = Path(source).expanduser()
        assert (source_path / "native_adapter.py").is_file()
        shutil.copytree(
            source_path, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
        )

    import providers

    providers.refresh_bound_home()
    if not source and (
        providers.get_provider_profile("gemini") is None
        or providers.provider_source("gemini") != "user"
    ):
        pytest.skip("Requires Gemini installed in the isolated Hermes home")
    layer, _, home_key = providers._bound_home_layer()
    _, module = layer.trees[providers._user_module_name(target.name, home_key)]
    native_adapter = importlib.import_module(f"{module}.native_adapter")
    monkeypatch.setattr(
        sys.modules[__name__], "GeminiNativeClient", native_adapter.GeminiNativeClient
    )

MODEL = "gemini-4-argon"
STALE_WINDOW = 2.0  # providers.gemini.models.gemini-4-argon.stale_timeout_seconds in the replay
READ_TIMEOUT = 30.0  # the parked reader's only other way out; far past the stale window
# Monitor poll (0.3s) + worker unwind + scheduler jitter on a loaded CI host.
ABORT_TOLERANCE = 2.5


def _event(text=None, finish=None, usage=None):
    cand = {"content": {"role": "model", "parts": [{"text": text}] if text else []}, "index": 0}
    if finish:
        cand["finishReason"] = finish
    payload = {"candidates": [cand], "modelVersion": MODEL}
    if usage:
        payload["usageMetadata"] = usage
    return payload


# Recorded shape of a gemini-4-argon stream: a few text events, then a STOP with usage.
ARGON_TRANSCRIPT = [
    _event("Looking at the stack trace, "),
    _event("the watchdog fires after "),
    _event("the stale window."),
    _event(finish="STOP", usage={"promptTokenCount": 12, "candidatesTokenCount": 9, "totalTokenCount": 21}),
]


class _ArgonReplayServer:
    """Loopback ``streamGenerateContent?alt=sse`` endpoint replaying ``ARGON_TRANSCRIPT``.

    Request #1 sends the first ``stall_after`` events, then holds the body open and sends
    only SSE comment frames (``: keepalive``), which carry no data and are never chunks. Later
    requests replay the whole transcript.
    """

    def __init__(self, stall_after: int, *, chunked: bool = False, tls_cert_key=None):
        self.stall_after = stall_after
        self.chunked = chunked
        self.requests: list[dict] = []
        self.release = threading.Event()
        self.stalling = threading.Event()  # request #1 reached its keepalive-only phase
        self.last_data_sent_at: float | None = None
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a):
                pass

            def do_GET(self):
                self.send_response(404)
                self.send_header("content-length", "0")
                self.end_headers()

            def do_POST(self):
                n = int(self.headers.get("content-length", 0))
                body = json.loads(self.rfile.read(n) or b"{}")
                if ":streamGenerateContent" not in self.path:
                    self.send_response(404)
                    self.send_header("content-length", "0")
                    self.end_headers()
                    return
                server.requests.append({"path": self.path, "body": body})
                stalled = len(server.requests) == 1
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                if server.chunked:
                    self.send_header("transfer-encoding", "chunked")
                self.send_header("connection", "close")  # the body ends at EOF, as Google's SSE does
                self.end_headers()
                self.close_connection = True
                frames = ARGON_TRANSCRIPT[: server.stall_after] if stalled else ARGON_TRANSCRIPT

                def write(data):
                    if server.chunked:
                        self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
                    else:
                        self.wfile.write(data)
                    self.wfile.flush()

                try:
                    for frame in frames:
                        write(f"data: {json.dumps(frame)}\r\n\r\n".encode())
                        server.last_data_sent_at = time.time()
                    if not stalled:
                        if server.chunked:
                            self.wfile.write(b"0\r\n\r\n")
                            self.wfile.flush()
                        return
                    # Hung completion: keepalives only, bounded so teardown never hangs.
                    server.stalling.set()
                    while not server.release.wait(timeout=0.25):
                        write(b": keepalive\r\n\r\n")
                except OSError:
                    pass  # the client aborted the stalled attempt (expected)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        scheme = "http"
        if tls_cert_key is not None:
            context = _stdlib_ssl_context_class()(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(*tls_cert_key)
            self.http.socket = context.wrap_socket(self.http.socket, server_side=True)
            scheme = "https"
        threading.Thread(target=lambda: self.http.serve_forever(poll_interval=0.05), daemon=True).start()
        self.base_url = f"{scheme}://127.0.0.1:{self.http.server_address[1]}/v1beta"

    def close(self):
        self.release.set()
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture
def argon_home(monkeypatch, gemini_native_adapter):
    """Operator config that shortens argon's 600s reasoning floor to the replay window.

    An explicit per-model ``stale_timeout_seconds`` is the operator's deadline and wins over
    the floor (#115024). ``HERMES_STREAM_STALE_TIMEOUT`` cannot shorten it."""
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    config = {"providers": {"gemini": {"models": {MODEL: {"stale_timeout_seconds": STALE_WINDOW}}}}}
    (home / "config.yaml").write_text(json.dumps(config))  # JSON is valid YAML
    monkeypatch.setenv("HERMES_STREAM_RETRIES", "1")
    monkeypatch.setenv("HERMES_STREAM_READ_TIMEOUT", str(READ_TIMEOUT))
    return home


def _argon_agent(base_url: str, shown: list[str] | None = None, ca_bundle=None):
    agent = run_agent.AIAgent(
        api_key="test-key", base_url=base_url, model=MODEL, provider="gemini",
        platform="cli",  # worker thread + monitor thread, the gateway shape
        quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=[], max_iterations=1,
    )
    agent.api_mode = "chat_completions"
    agent._interrupt_requested = False
    if shown is not None:  # a display consumer (CLI/gateway) that puts deltas in front of the user
        agent.stream_delta_callback = shown.append
    built: list = []

    def _native_request_client(**_kwargs):
        # The production builder (``_gemini_native_client``) only fires for a Google host;
        # this builds the same client on the same keepalive transport for the loopback replay.
        verify = resolve_httpx_verify(ca_bundle=str(ca_bundle)) if ca_bundle is not None else True
        client = GeminiNativeClient(api_key="test-key", base_url=base_url,
                                    http_client=build_keepalive_http_client(base_url, verify=verify))
        built.append(client)
        return client

    agent._create_request_openai_client = _native_request_client
    return agent, built


def _replay(server: _ArgonReplayServer, shown: list[str] | None = None, ca_bundle=None):
    agent, built = _argon_agent(server.base_url, shown, ca_bundle=ca_bundle)
    started = time.time()
    outcome: dict = {}
    try:
        outcome["response"] = agent._interruptible_streaming_api_call(
            {"model": MODEL, "messages": [{"role": "user", "content": "why did the stream hang?"}]})
    except Exception as exc:  # the no-delivery stall surfaces as an error, by design
        outcome["error"] = exc
    outcome["ended_at"] = time.time()
    outcome["elapsed"] = outcome["ended_at"] - started
    outcome["clients"] = built
    return outcome


@pytest.fixture
def stalled_mid_stream():
    server = _ArgonReplayServer(stall_after=2)
    yield server
    server.close()


@pytest.fixture
def stalled_before_first_chunk():
    server = _ArgonReplayServer(stall_after=0)
    yield server
    server.close()


@pytest.fixture
def stalled_chunked_before_first_chunk():
    server = _ArgonReplayServer(stall_after=0, chunked=True)
    yield server
    server.close()


@pytest.fixture
def stalled_tls_before_first_chunk(tmp_path, monkeypatch):
    from tests.fakes.providers.gemini_native import _write_tls_material

    ca_pem, cert_pem, key_pem = _write_tls_material(tmp_path / "argon-tls")
    server = _ArgonReplayServer(stall_after=0, chunked=True, tls_cert_key=(cert_pem, key_pem))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    close_shared_transports()
    try:
        yield server, ca_pem
    finally:
        close_shared_transports()
        server.close()


# ── the resolved window for argon ──────────────────────────────────────────────


def test_argon_stale_window_honours_operator_override(argon_home):
    agent, _ = _argon_agent("http://127.0.0.1:1/v1beta")
    call = helpers._StreamingCall(agent, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}, None)
    call._resolve_stale_timeout()
    assert call._stream_stale_timeout == STALE_WINDOW
    # The read timeout must stay the backstop, not race the stale detector.
    assert call._stream_timeouts()[1] == READ_TIMEOUT


# ── the kill reaches the adapter's in-flight socket ────────────────────────────


def test_pool_sweep_reaches_gemini_native_in_flight_socket(
    gemini_native_adapter, stalled_before_first_chunk
):
    """The adapter keeps its httpx client on ``_http``. A sweep that only looks for the
    OpenAI SDK's ``_client`` finds no pool, returns 0, and leaves the reader parked."""
    base_url = stalled_before_first_chunk.base_url
    client = GeminiNativeClient(api_key="k", base_url=base_url, http_client=build_keepalive_http_client(base_url))
    stream = client.chat.completions.create(model=MODEL, messages=[{"role": "user", "content": "hi"}], stream=True)
    result: dict = {}

    def _read():
        try:
            result["chunks"] = list(stream)
        except Exception as exc:
            result["error"] = exc
        result["unwound_at"] = time.time()

    reader = threading.Thread(target=_read, daemon=True)
    reader.start()
    assert stalled_before_first_chunk.stalling.wait(timeout=10.0), "the replay never reached its stall"

    killed_at = time.time()
    assert force_close_tcp_sockets(client) >= 1, "stale-kill sweep found no socket on the Gemini native client"
    reader.join(timeout=5.0)
    assert not reader.is_alive(), "the reader stayed parked after the socket shutdown"
    assert result["unwound_at"] - killed_at < 2.0
    # The shutdown surfaces as a read error or a clean EOF, depending on timing; either way
    # the reader unwound with nothing from the stalled body.
    assert not result.get("chunks")
    client.close()


# ── end to end: replay the stall through the real watchdog ────────────────────


def test_mid_stream_stall_aborts_within_one_chunk_timeout_interval(argon_home, stalled_mid_stream):
    """Argon delivered two text events, then hung behind keepalives. The watchdog must
    cut the attempt within one stale window of the last real chunk. Text was already
    delivered, so the call ends with the partial-delivery stub (finish_reason ``length``),
    which hands off to the continuation machinery."""
    shown: list[str] = []
    outcome = _replay(stalled_mid_stream, shown)

    assert "error" not in outcome, f"stalled stream ended with {outcome.get('error')!r}"
    abort_latency = outcome["ended_at"] - stalled_mid_stream.last_data_sent_at
    assert abort_latency <= STALE_WINDOW + ABORT_TOLERANCE, (
        f"stalled argon stream took {abort_latency:.2f}s after the last chunk to abort; "
        f"the chunk-timeout interval is {STALE_WINDOW:.0f}s (read timeout {READ_TIMEOUT:.0f}s)")
    choice = outcome["response"].choices[0]
    assert choice.finish_reason == "length"
    assert choice.message.content.startswith("Looking at the stack trace, the watchdog fires after")
    assert "".join(shown) == "Looking at the stack trace, the watchdog fires after "
    assert len(stalled_mid_stream.requests) == 1  # delivered text is never replayed from scratch


def test_stall_before_first_chunk_aborts_and_reconnects_within_one_interval(argon_home, stalled_before_first_chunk):
    """No text reached the user: the kill must unwedge the reader and the in-stream retry
    must reconnect within the window. The replayed second request completes normally."""
    outcome = _replay(stalled_before_first_chunk)

    assert "error" not in outcome, f"stalled stream ended with {outcome.get('error')!r}"
    assert len(stalled_before_first_chunk.requests) == 2, "the stalled attempt never reconnected"
    assert outcome["elapsed"] <= STALE_WINDOW + ABORT_TOLERANCE, (
        f"stall before the first chunk took {outcome['elapsed']:.2f}s to recover; "
        f"the chunk-timeout interval is {STALE_WINDOW:.0f}s")
    assert outcome["response"].choices[0].message.content == (
        "Looking at the stack trace, the watchdog fires after the stale window.")


def test_chunked_http_stall_before_first_chunk_reconnects(argon_home, stalled_chunked_before_first_chunk):
    outcome = _replay(stalled_chunked_before_first_chunk)
    assert "error" not in outcome, f"requests={len(stalled_chunked_before_first_chunk.requests)} error={outcome.get('error')!r}"
    assert len(stalled_chunked_before_first_chunk.requests) == 2
    assert outcome["elapsed"] <= STALE_WINDOW + ABORT_TOLERANCE
    assert outcome["response"].choices[0].message.content == (
        "Looking at the stack trace, the watchdog fires after the stale window.")


def test_tls_stall_before_first_chunk_reconnects(argon_home, stalled_tls_before_first_chunk):
    server, ca_pem = stalled_tls_before_first_chunk
    outcome = _replay(server, ca_bundle=ca_pem)
    assert "error" not in outcome, f"requests={len(server.requests)} error={outcome.get('error')!r}"
    assert len(server.requests) == 2
    assert outcome["elapsed"] <= STALE_WINDOW + ABORT_TOLERANCE
    assert outcome["response"].choices[0].message.content == (
        "Looking at the stack trace, the watchdog fires after the stale window.")


def test_unhung_stream_is_never_cut(argon_home):
    """Control: a stream whose events keep arriving inside the window is left alone."""
    server = _ArgonReplayServer(stall_after=len(ARGON_TRANSCRIPT))
    server.release.set()  # request #1 replays the full transcript and closes
    try:
        outcome = _replay(server)
    finally:
        server.close()
    assert "error" not in outcome
    assert outcome["response"].choices[0].finish_reason == "stop"
    assert len(server.requests) == 1
    assert outcome["elapsed"] < STALE_WINDOW
