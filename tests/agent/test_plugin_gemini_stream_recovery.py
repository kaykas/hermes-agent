"""Core recovery for the external Google plugin's native Gemini stream client.

The plugin ships outside this repo, so core only sees its shape: an httpx client on ``_http``, a lazy
generator without ``.response``, transport drops re-raised as ``GeminiAPIError(code="gemini_stream_error")``
from the httpx error, and a dropped stream resumed from its last ``continuationToken``. ``_PluginClient``
reproduces that shape on a real socket.
"""
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

import run_agent
from agent import chat_completion_helpers as cch
from agent.agent_runtime_helpers import force_close_tcp_sockets
from agent.api_error_summary import ApiErrorSummaryMixin
from agent.error_classifier import FailoverReason, classify_api_error
from agent.process_bootstrap import build_keepalive_http_client
from agent.turn_recovery_autorecover import ladder_eligible
from tests.agent.test_auxiliary_error_policy import run_ladder
from tests.agent.test_stream_retry_backoff import _agent as _retry_agent, _bare_call
from tests.waiting import wait_until

MODEL = "gemini-4-argon"
STALE_WINDOW = 2.0
MAX_TOKEN_SENDS = 3


class GeminiAPIError(Exception):
    def __init__(self, message, *, code="gemini_api_error", status_code=None):
        super().__init__(message)
        self.code, self.status_code, self.response = code, status_code, None
        self.retry_after, self.details = None, {}


def _wrapped(cause, **kw):
    error = GeminiAPIError(f"Gemini streaming request failed: {cause}", **{"code": "gemini_stream_error", **kw})
    error.__cause__ = cause
    return error


TRANSPORT_DROPS = [httpx.ReadTimeout, httpx.ConnectTimeout, httpx.PoolTimeout,
                   httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError]
NOT_TRANSPORT = {
    "prompt-blocked": GeminiAPIError("blocked", code="gemini_prompt_blocked"),
    "http-400": _wrapped(httpx.ReadError("x"), code="gemini_http_400", status_code=400),
    "invalid-json": _wrapped(ValueError("bad json"), code="gemini_invalid_json"),
    "early-end": GeminiAPIError("Gemini stream ended before a terminal finishReason", code="gemini_stream_error"),
    "local-protocol": _wrapped(httpx.LocalProtocolError("illegal header value")),
}


# ── classification of the wrapped error ────────────────────────────────────────


@pytest.mark.parametrize("drop", TRANSPORT_DROPS)
def test_wrapped_transport_drop_retries_before_delivery(drop):
    call = _bare_call(_retry_agent())
    with patch.object(cch, "_wait_stream_retry_backoff", lambda *a, **kw: None):
        assert call._handle_stream_error(_wrapped(drop("x")), 0, max_retries=1) is True
    assert "error" not in call.result


@pytest.mark.parametrize("error", NOT_TRANSPORT.values(), ids=NOT_TRANSPORT)
def test_other_gemini_failures_are_not_stream_retried(error):
    call = _bare_call(_retry_agent())
    assert call._handle_stream_error(error, 0, max_retries=1) is False
    assert call.result["error"] is error


@pytest.mark.parametrize("drop", TRANSPORT_DROPS)
def test_exhausted_drop_classifies_like_the_bare_transport_error(drop):
    wrapped, bare = (classify_api_error(e, provider="gemini", model=MODEL) for e in (_wrapped(drop("x")), drop("x")))
    assert (wrapped.reason, wrapped.retryable) == (FailoverReason.timeout, True)
    assert wrapped.error_context.get("transport") == bare.error_context.get("transport")
    agent = SimpleNamespace(_auto_recovery_cycles=5, _has_content_after_think_block=bool)
    assert ladder_eligible(agent, wrapped)


@pytest.mark.parametrize("case", NOT_TRANSPORT)
def test_other_gemini_failures_keep_their_verdict(case):
    expected = {"prompt-blocked": FailoverReason.content_policy_blocked, "http-400": FailoverReason.format_error}
    verdict = classify_api_error(NOT_TRANSPORT[case], provider="gemini", model=MODEL)
    assert verdict.reason is expected.get(case, FailoverReason.unknown)


def test_exhausted_timeout_summary_names_the_phase():
    summarize = ApiErrorSummaryMixin._summarize_api_error
    assert summarize(_wrapped(httpx.ReadTimeout("timed out"))).startswith("Request timed out waiting for the provider")
    assert summarize(_wrapped(httpx.ConnectTimeout("timed out"))).startswith("Connection to the provider timed out")
    assert summarize(_wrapped(httpx.ReadError("reset"))) == "Gemini streaming request failed: reset"


def test_auxiliary_call_retries_the_same_provider():
    outcome = run_ladder(_wrapped(httpx.ReadError("x")), provider="gemini")
    assert (outcome.attempts, outcome.fell_back) == (2, True)


def _make_agent(base_url="http://127.0.0.1:9/v1beta"):
    agent = run_agent.AIAgent(
        api_key="test-key", base_url=base_url, model=MODEL, provider="gemini", platform="cli",
        quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=[], max_iterations=1)
    agent.api_mode = "chat_completions"
    return agent


@pytest.mark.parametrize("cause,recovered", [(httpx.ReadTimeout, True), (httpx.LocalProtocolError, False)])
def test_primary_transport_recovery_rebuilds_the_client(cause, recovered):
    agent = _make_agent()
    with patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()), patch("time.sleep"):
        assert agent._try_recover_primary_transport(_wrapped(cause("x")), retry_count=3, max_retries=3) is recovered


# ── the stale kill on a real socket ────────────────────────────────────────────


class _PluginClient:
    """The plugin client's stream loop, reduced to checkpoints, resumes and wrapping."""

    def __init__(self, base_url):
        self._http = build_keepalive_http_client(base_url)
        self._url = f"{base_url}/models/{MODEL}:streamGenerateContent?alt=sse"
        self.is_closed, self.checkpoint = False, None
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=lambda **_kw: self._stream()))

    def close(self):
        self.is_closed = True
        self._http.close()

    def _stream(self):
        resume, sends, body = None, 0, {}
        while True:
            try:
                with self._http.stream("POST", self._url, json=body, timeout=30.0) as response:
                    for line in response.iter_lines():
                        if not line.startswith("data: "):
                            continue
                        event = json.loads(line[6:])
                        self.checkpoint = resume = event.get("token")
                        sends = 0
                        if event.get("text") or event.get("finish"):
                            yield _chunk(event.get("text"), event.get("finish"))
                        if event.get("finish"):
                            return
            except httpx.HTTPError as exc:
                if not resume or sends >= MAX_TOKEN_SENDS:
                    raise GeminiAPIError(f"Gemini streaming request failed: {exc}", code="gemini_stream_error") from exc
            if not resume or sends >= MAX_TOKEN_SENDS:
                raise GeminiAPIError("Gemini stream ended before a terminal finishReason", code="gemini_stream_error")
            body, sends = {"continuationToken": resume}, sends + 1


def _chunk(text, finish):
    delta = SimpleNamespace(content=text, tool_calls=None, reasoning_content=None, reasoning=None, role=None)
    return SimpleNamespace(id="r1", model=MODEL, usage=None,
                           choices=[SimpleNamespace(index=0, delta=delta, finish_reason=finish)])


ANSWER = [{"text": "whole "}, {"text": "answer"}, {"finish": "stop"}]


@contextmanager
def _sse_server(first_events, *, then="stall"):
    """Request #1 sends ``first_events`` then stalls (or drops the socket); later requests get ``ANSWER``."""
    seen = SimpleNamespace(bodies=[], stalling=threading.Event(), release=threading.Event())

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_a):
            pass

        def _send(self, data):
            self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            self.wfile.flush()

        def do_GET(self):
            self.send_error(404)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            if ":streamGenerateContent" not in self.path:
                self.send_error(404)
                return
            seen.bodies.append(body)
            first = len(seen.bodies) == 1
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("transfer-encoding", "chunked")
            self.end_headers()
            for event in first_events if first else ANSWER:
                self._send(f"data: {json.dumps(event)}\n\n".encode())
            if not first:
                self.wfile.write(b"0\r\n\r\n")
                return
            self.close_connection = True
            if then == "stall":
                seen.stalling.set()
                seen.release.wait(timeout=30.0)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    seen.base_url = f"http://127.0.0.1:{server.server_address[1]}/v1beta"
    try:
        yield seen
    finally:
        seen.release.set()
        server.shutdown()
        server.server_close()


def _read_in_thread(client):
    out = {}

    def _read():
        try:
            out["text"] = "".join(c.choices[0].delta.content or "" for c in client.chat.completions.create())
        except GeminiAPIError as exc:
            out["error"] = exc

    thread = threading.Thread(target=_read, daemon=True)
    thread.start()
    return thread, out


def test_pool_sweep_reaches_only_this_clients_socket():
    """Clients on one base URL share a pool: the sweep must find its own stream and leave the sibling's alone."""
    with _sse_server([]) as killed, _sse_server([]) as sibling:
        client, other = _PluginClient(killed.base_url), _PluginClient(sibling.base_url)
        assert client._http._transport._pool is other._http._transport._pool
        (reader, out), (other_reader, _) = _read_in_thread(client), _read_in_thread(other)
        assert killed.stalling.wait(10.0) and sibling.stalling.wait(10.0)
        assert force_close_tcp_sockets(client) == 1
        reader.join(10.0)
        assert not reader.is_alive() and isinstance(out["error"].__cause__, httpx.HTTPError)
        assert other_reader.is_alive()
        client.close()


def test_aborted_client_does_not_resume_from_its_checkpoint():
    with _sse_server([{"token": "ckpt"}]) as server:
        agent, client = _make_agent(server.base_url), _PluginClient(server.base_url)
        sibling = _PluginClient(server.base_url)
        reader, out = _read_in_thread(client)
        wait_until(lambda: client.checkpoint, what="the checkpoint to be read")
        agent._abort_request_openai_client(client, reason="stale_stream_kill")
        reader.join(10.0)
        assert not reader.is_alive()
        assert server.bodies == [{}], "the aborted stream was resumed upstream"
        assert classify_api_error(out["error"], provider="gemini", model=MODEL).reason is FailoverReason.timeout
        assert "".join(c.choices[0].delta.content or "" for c in sibling.chat.completions.create()) == "whole answer"


def test_live_client_still_resumes_a_dropped_stream():
    with _sse_server([{"text": "part, ", "token": "ckpt"}], then="drop") as server:
        text = "".join(c.choices[0].delta.content or "" for c in _PluginClient(server.base_url)._stream())
        assert (text, server.bodies) == ("part, whole answer", [{}, {"continuationToken": "ckpt"}])


@pytest.fixture
def stale_window(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    config = {"providers": {"gemini": {"models": {MODEL: {"stale_timeout_seconds": STALE_WINDOW}}}}}
    (home / "config.yaml").write_text(json.dumps(config))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_STREAM_RETRIES", "1")


@pytest.mark.parametrize("first_events,requests,content,finish", [
    pytest.param([], 2, "whole answer", "stop", id="no-bytes"),
    pytest.param([{"token": "ckpt"}], 2, "whole answer", "stop", id="checkpoint-before-text"),
    pytest.param([{"text": "part"}, {"token": "ckpt"}], 1, "part", "length", id="checkpoint-after-text"),
])
def test_stale_kill_restarts_without_resuming(stale_window, first_events, requests, content, finish):
    """End to end through the watchdog: the killed attempt never resumes; only the retry loop reopens."""
    with _sse_server(first_events) as server:
        agent = _make_agent(server.base_url)
        agent.stream_delta_callback = lambda _text: None
        agent._create_request_openai_client = lambda **_kw: _PluginClient(server.base_url)
        response = agent._interruptible_streaming_api_call(
            {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]})
        assert server.bodies == [{}] * requests
        assert response.choices[0].message.content.startswith(content)
        assert response.choices[0].finish_reason == finish
