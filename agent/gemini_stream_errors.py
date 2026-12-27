"""Gemini terminal-stream error shapes shared by classification and recovery."""


def _interaction_eof_status(error: BaseException) -> str | None:
    """Return the exact status in a Gemini Interactions premature-EOF message."""
    if getattr(error, "code", None) != "gemini_stream_error" or getattr(error, "status_code", None) is not None:
        return None
    message = str(error).strip().lower()
    prefix = "gemini stream ended before interaction.completed (status "
    return message[len(prefix):-1] if message.startswith(prefix) and message.endswith(")") else None


def _is_gemini_terminal_interaction_eof(error: BaseException) -> bool:
    return _interaction_eof_status(error) in {"failed", "cancelled"}


def _is_gemini_stream_truncation(error: BaseException) -> bool:
    """Gemini generateContent or Interactions ended before its terminal event."""
    message = str(error).strip().lower()
    return (
        getattr(error, "code", None) == "gemini_stream_error" and getattr(error, "status_code", None) is None
        and (message == "gemini stream ended before a terminal finishreason"
             or _interaction_eof_status(error) in {"unknown", "in_progress"})
    )
