"""Bound stored history, never active Telegram input or the searchable transcript."""
from unittest.mock import patch

from agent.context_compressor import ContextCompressor, _skill_pruned_marker


def engine():
    cc = ContextCompressor(model="test/model", quiet_mode=True, config_context_length=1050000)
    cc._session_id = "local-test"
    cc.telegram_dm_summary_chars = 16000
    return cc


def test_repeated_compression():
    cc = engine()
    marker = _skill_pruned_marker("test-driven-development")
    long = "## Goal\nStay local\n## Completed Actions\n" + "Old work. " * 15000
    long += "\n## Active State\nKeep Astra\n## Blocked\nNo restart\n" + marker
    cc._previous_summary = long
    turns = [{"role": "user", "content": "Latest request"}]
    with patch.object(cc, "_call_summary_llm", return_value=long) as call:
        for _ in range(2):
            result = cc._generate_summary(turns)
            assert len(cc._previous_summary) <= 16000
            assert all(x in result for x in (marker, "Keep Astra", "Latest request", "No restart", "session_search(", "local-test"))
            assert result.count(marker) == 1
            prompt = call.call_args.args[0]
            assert len(prompt[-1]["content"]) < 18000
            assert "Detailed Session Log" not in prompt[0]["content"]
            assert "PRESERVE all existing information" not in prompt[0]["content"]
        assert call.call_count == 2


def test_cached_gateway_policy():
    from types import SimpleNamespace

    from gateway import session_execution as se
    from gateway.config import Platform

    cc = engine()
    cc._session_db = object()
    agent = SimpleNamespace(context_compressor=cc, compression_in_place=True)
    src = SimpleNamespace(platform=Platform.TELEGRAM, chat_type="dm")
    cfg = {"compression": {"telegram_dm_summary_chars": 16000}}
    assert hasattr(se, "_apply_dm_summary_limit")
    for platform, kind, config, expected in [
        (Platform.TELEGRAM, "dm", cfg, 16000), (Platform.TELEGRAM, "dm", {}, 0),
        (Platform.TELEGRAM, "group", cfg, 0), (Platform.SLACK, "dm", cfg, 0),
        (Platform.TELEGRAM, "dm", {"compression": {"telegram_dm_summary_chars": True}}, 0),
    ]:
        src.platform, src.chat_type = platform, kind
        se._apply_dm_summary_limit(agent, src, config)
        assert cc.telegram_dm_summary_chars == expected
    cc._session_db = None
    se._apply_dm_summary_limit(agent, src, cfg)
    assert cc.telegram_dm_summary_chars == 0  # no archive bound
    cc._session_db = object()
    agent.compression_in_place = False
    se._apply_dm_summary_limit(agent, src, cfg)
    assert cc.telegram_dm_summary_chars == 0


def test_oversize_fallback_and_real_tail():
    cc = engine()
    turns = [{"role": "user", "content": "n" * 5000} for _ in range(40)]
    result = cc._build_static_fallback_summary(turns, reason="test only")
    assert "session_search(" in result
    assert len(cc._strip_summary_prefix(result)) <= 16000
    assert all(len(m["content"]) == 5000 for m in turns)


def test_replay_limits_retain_markers_and_current_request():
    cc = engine()
    markers = [_skill_pruned_marker("skill-" + str(i)) for i in range(20)]
    text = "## Completed Actions\n" + "x" * 140000 + "\n" + "\n".join(markers * 4)
    text += "\n## Constraints & Preferences\nNo changes to access."
    result = cc._bounded_chat_history(text)
    assert "No changes to access." in result
    assert len(result) <= 16000
    assert all(result.count(m) == 1 for m in markers)
    assert cc._bounded_chat_history(result).count(markers[-1]) == 1


def test_without_opt_in_preserves_original_prompt():
    cc = engine()
    cc.telegram_dm_summary_chars = 0
    cc._previous_summary = "old " * 10000
    prompt = cc._build_summary_prompt("test", 5000, None, "", True)
    assert "Detailed Session Log" in prompt[0]["content"]
    assert cc._previous_summary in prompt[-1]["content"]
