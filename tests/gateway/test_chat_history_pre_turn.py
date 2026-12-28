import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent.context_compressor import ContextCompressor
from gateway.config import Platform
from gateway.run import GatewayRunner
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session


def _history() -> list:
    return [{"role": "user", "content": f"m{i}"} for i in range(4)]


async def _drive_detached_hygiene(agent, source, db) -> None:
    async def _build_agent(*_args):
        return agent, db

    async def _wait_for_summary(attempt, *_args):
        return await attempt.future

    async def _apply_result(*_args, **_kwargs):
        return None

    async def _cleanup(*_args, **_kwargs):
        return None

    gateway = SimpleNamespace(
        _hmwa_hygiene_build_agent=_build_agent,
        _hmwa_hygiene_wait_for_summary=_wait_for_summary,
        _hmwa_hygiene_apply_result=_apply_result,
        _track_deferred_agent_worker=lambda *_a: None,
        _evict_cached_agent=lambda _key: None,
        _cleanup_agent_resources_off_loop=_cleanup,
    )
    attempt = GatewayRunner._HygieneAttempt(agent=None, meta=None)
    await GatewayRunner._hmwa_hygiene_detached_attempt(
        gateway,
        attempt,
        SimpleNamespace(
            total_ceiling_seconds=60.0,
            data={"compression": {"telegram_dm_summary_chars": 16000}},
        ),
        SimpleNamespace(approx_tokens=100_000),
        _history(),
        _history(),
        "m",
        {},
        source,
        SimpleNamespace(session_id="sess-1"),
        "tg:1",
        "qk",
        0,
    )


@pytest.mark.parametrize("surface,kind,chat", [("telegram", "dm", "11")])
def test_oversize_summary_detached_path(tmp_path, surface, kind, chat):
    db = open_persistence(profile_scope(home=tmp_path / "profile"))
    seed_session(db, "sess-1", surface)
    cc = ContextCompressor(
        model="test/model",
        quiet_mode=True,
        config_context_length=1050000,
        tail_mode="lean",
    )
    captured = []

    def run(messages, system_message, **kwargs):
        assert kwargs["trigger"] == "gateway_hygiene"
        output = (
            "## Goal\nKeep Astra\n## Completed Actions\n"
            + ("historical work " * 11000)
            + "\n## Blocked\nReview required."
        )
        with patch.object(cc, "_call_summary_llm", return_value=output):
            captured.append(cc._generate_summary(messages))
        return messages, system_message

    source = SimpleNamespace(
        platform=Platform(surface), chat_type=kind, chat_id=chat, thread_id=None
    )
    agent = SimpleNamespace(context_compressor=cc, _compress_context=run, compression_in_place=True)
    try:
        asyncio.run(_drive_detached_hygiene(agent, source, db))
    finally:
        db.close()
    assert len(captured) == 1
    assert 0 < len(cc._previous_summary) <= 16000
    assert all(
        s in captured[0] for s in ["Keep Astra", "Review required.", "session_search("]
    )
