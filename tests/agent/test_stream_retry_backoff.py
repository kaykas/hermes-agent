"""Stream-level reconnects back off exponentially and stay interruptible (#60029)."""
import ssl
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from agent import chat_completion_helpers as cch


class _GeminiStreamError(Exception):
    """External Google plugin error shape, without importing an optional plugin."""

    def __init__(self, message, *, code="gemini_stream_error", status_code=None):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _bare_call(agent):
    call = object.__new__(cch._StreamingCall)
    call.agent = agent
    call.api_kwargs = {}
    call.result = {}
    call.clients = SimpleNamespace(diag={}, close_once=MagicMock())
    call._request_cancelled = {"value": False}
    call.deltas_were_sent = {"yes": False}
    call.first_delta_fired = {"done": False}
    call.provider_tool_in_flight = {"yes": False}
    call._cancel_current_stream_attempt = MagicMock()
    call.last_chunk_time = {"t": 0.0}
    return call


def _agent(**kw):
    return SimpleNamespace(
        _interrupt_requested=False,
        _stream_options_unsupported=False,
        _emit_stream_drop=MagicMock(),
        _is_provider_stream_parse_error=lambda e: False,
        **kw,
    )


@pytest.mark.real_retry_backoff
def test_transient_drops_retry_with_capped_exponential_backoff():
    """Each reconnect waits 1s, 2s, 4s, 4s — including Anthropic SDK connection errors."""
    anthropic = pytest.importorskip("anthropic")

    waits = []
    call = _bare_call(_agent())
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    errors = [anthropic.APIConnectionError(request=req), httpx.ConnectError("reset"),
              httpx.ReadError("reset"), httpx.RemoteProtocolError("closed")]
    with patch.object(cch, "_wait_stream_retry_backoff", lambda agent, delay, **kw: waits.append(delay) or True):
        for attempt, err in enumerate(errors):
            assert call._handle_stream_error(err, attempt, max_retries=10) is True
    assert waits == [1.0, 2.0, 4.0, 4.0]
    assert call.last_chunk_time["t"] > 0.0  # stale clock restarted after the backoff
    assert "error" not in call.result


@pytest.mark.real_retry_backoff
@pytest.mark.parametrize("stop", ["interrupt", "request_cancelled"])
def test_backoff_wait_returns_immediately_on_interrupt(stop):
    """/stop and a cancelled request (a failed monitor aborts it) both end the backoff."""
    agent = _agent()
    call = _bare_call(agent)
    fire = ((lambda: setattr(agent, "_interrupt_requested", True)) if stop == "interrupt"
            else (lambda: call._request_cancelled.__setitem__("value", True)))
    threading.Timer(0.2, fire).start()
    start = time.monotonic()
    call._retry_after_drop(httpx.ConnectError("x"), 5, 10, mid_tool_call=False, reason="t")
    assert time.monotonic() - start < 1.0


def test_wrapped_gemini_transport_drop_retries_before_delivery():
    call = _bare_call(_agent())
    error = _GeminiStreamError("stream reset")
    error.__cause__ = httpx.ReadError("reset")
    with patch.object(cch, "_wait_stream_retry_backoff", lambda *a, **kw: True):
        assert call._handle_stream_error(error, 0, max_retries=1) is True
    assert "error" not in call.result


@pytest.mark.parametrize("message", [
    "Gemini stream ended before a terminal finishReason",
    "Gemini stream ended before interaction.completed (status unknown)",
])
def test_gemini_premature_eof_retries_before_delivery(message):
    call = _bare_call(_agent())
    error = _GeminiStreamError(message)
    with patch.object(cch, "_wait_stream_retry_backoff", lambda *a, **kw: True):
        assert call._handle_stream_error(error, 0, max_retries=1) is True
    assert "error" not in call.result


@pytest.mark.parametrize("message", [
    "Gemini stream ended before a terminal finishReason",
    "Gemini stream ended before interaction.completed (status unknown)",
])
def test_gemini_premature_eof_does_not_replay_after_delivery(message):
    call = _bare_call(_agent())
    call.deltas_were_sent["yes"] = True
    call._visible_text_delivered = lambda: True
    call._maybe_disable_streaming = MagicMock()
    call._unmask_server_error_with_nonstreaming = MagicMock(return_value=False)
    error = _GeminiStreamError(message)
    assert call._handle_stream_error(error, 0, max_retries=1) is False
    assert call.result["error"] is error


@pytest.mark.parametrize("error", [
    _GeminiStreamError("blocked", code="gemini_prompt_blocked"),
    _GeminiStreamError("bad request", status_code=400),
    _GeminiStreamError("stream failed"),
])
def test_unrelated_gemini_errors_do_not_retry(error):
    call = _bare_call(_agent())
    call._maybe_disable_streaming = MagicMock()
    call._unmask_server_error_with_nonstreaming = MagicMock(return_value=False)
    assert call._handle_stream_error(error, 0, max_retries=1) is False
    assert call.result["error"] is error


def test_wrapped_gemini_local_protocol_error_does_not_retry():
    call = _bare_call(_agent())
    call._maybe_disable_streaming = MagicMock()
    call._unmask_server_error_with_nonstreaming = MagicMock(return_value=False)
    error = _GeminiStreamError("bad local request")
    error.__cause__ = httpx.LocalProtocolError("bad local request")
    assert call._handle_stream_error(error, 0, max_retries=1) is False
    assert call.result["error"] is error


def test_wrapped_gemini_certificate_failure_does_not_retry():
    call = _bare_call(_agent())
    call._maybe_disable_streaming = MagicMock()
    call._unmask_server_error_with_nonstreaming = MagicMock(return_value=False)
    message = "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"
    error = _GeminiStreamError(message)
    error.__cause__ = httpx.ConnectError(message)
    assert call._handle_stream_error(error, 0, max_retries=1) is False
    assert call.result["error"] is error


def test_nested_gemini_certificate_failure_does_not_retry():
    call = _bare_call(_agent())
    call._maybe_disable_streaming = MagicMock()
    call._unmask_server_error_with_nonstreaming = MagicMock(return_value=False)
    connect = httpx.ConnectError("connection failed")
    connect.__cause__ = ssl.SSLCertVerificationError(1, "certificate verify failed")
    error = _GeminiStreamError("Gemini streaming request failed")
    error.__cause__ = connect
    assert call._handle_stream_error(error, 0, max_retries=1) is False
    assert call.result["error"] is error


@pytest.mark.parametrize("status", ["failed", "cancelled", "", "failed: region blocked"])
def test_terminal_or_ambiguous_interaction_eof_does_not_stream_retry(status):
    call = _bare_call(_agent())
    call._maybe_disable_streaming = MagicMock()
    call._unmask_server_error_with_nonstreaming = MagicMock(return_value=False)
    error = _GeminiStreamError(f"Gemini stream ended before interaction.completed (status {status})")
    assert call._handle_stream_error(error, 0, max_retries=1) is False
    assert call.result["error"] is error


class _RegionBlockedError(Exception):
    status_code = 403


def _delivered_partial_call():
    agent = _agent(
        provider="gemini", model="gemini-test", api_mode="chat_completions",
        _current_streamed_assistant_text="Already delivered",
        _warning_presentation_enabled=lambda: False,
    )
    call = _bare_call(agent)
    call.result = {"partial_tool_names": []}
    call.deltas_were_sent["yes"] = True
    return call


def test_delivered_region_block_reraises_instead_of_creating_continuation():
    call = _delivered_partial_call()
    error = _RegionBlockedError("User location is not supported for the API use.")
    with patch.object(cch, "_build_partial_stream_stub") as build:
        with pytest.raises(_RegionBlockedError):
            call._partial_stream_stub(error)
    build.assert_not_called()


def test_delivered_http_400_region_block_reraises_instead_of_creating_continuation():
    call = _delivered_partial_call()
    error = _RegionBlockedError("User location is not supported for the API use.")
    error.status_code = 400
    error.body = {"error": {"code": 400, "status": "FAILED_PRECONDITION",
                            "message": str(error)}}
    with patch.object(cch, "_build_partial_stream_stub") as build:
        with pytest.raises(_RegionBlockedError):
            call._partial_stream_stub(error)
    build.assert_not_called()


def test_delivered_http_400_native_details_region_block_reraises_without_body():
    call = _delivered_partial_call()
    error = _RegionBlockedError("User location is not supported for the API use.")
    error.status_code = 400
    error.details = {"status": "FAILED_PRECONDITION", "message": str(error)}
    with patch.object(cch, "_build_partial_stream_stub") as build:
        with pytest.raises(_RegionBlockedError):
            call._partial_stream_stub(error)
    build.assert_not_called()


def test_delivered_nested_certificate_failure_reraises_instead_of_continuation():
    call = _delivered_partial_call()
    connect = httpx.ConnectError("connection failed")
    connect.__cause__ = ssl.SSLCertVerificationError(1, "certificate verify failed")
    error = _GeminiStreamError("Gemini streaming request failed")
    error.__cause__ = connect
    with patch.object(cch, "_build_partial_stream_stub") as build:
        with pytest.raises(_GeminiStreamError):
            call._partial_stream_stub(error)
    build.assert_not_called()


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_delivered_terminal_interaction_eof_reraises_instead_of_continuation(status):
    call = _delivered_partial_call()
    error = _GeminiStreamError(f"Gemini stream ended before interaction.completed (status {status})")
    with patch.object(cch, "_build_partial_stream_stub") as build:
        with pytest.raises(_GeminiStreamError):
            call._partial_stream_stub(error)
    build.assert_not_called()
