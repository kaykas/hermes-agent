"""Stored DM checkpoint accounting: prose + markers + recovery pointer + safety rule fit the cap.

The generated archive path appendix is retention metadata. It stays on the durable row (the sweep
reads it there) and only the request copy omits it, so it is measured separately from the cap.
"""
from copy import deepcopy

from agent.context_compressor import (
    COMPRESSED_SUMMARY_METADATA_KEY,
    ContextCompressor,
    _SUMMARY_END_MARKER,
    _skill_pruned_marker,
)
from agent.context_compressor_tail import SKILL_SAFETY_RULE
from agent.turn_context import build_api_messages
from tests.agent.test_image_replay import _Agent
from tests.fakes.fake_llm_provider import Text
from tools.results import ARCHIVE_LIST_HEADING, pruned_archive_refs, strip_archive_list

CAP = 16000


def _engine():
    cc = ContextCompressor(
        model="test/model", quiet_mode=True, config_context_length=1_050_000,
        protect_first_n=1, protect_last_n=4, tail_mode="lean",
    )
    cc._session_id = "dm-cap-fixture"
    cc.telegram_dm_summary_chars = CAP
    return cc


def _history(tools: int):
    marker = _skill_pruned_marker("fixture-skill")
    msgs = [{"role": "system", "content": "system prompt"},
            {"role": "user", "content": "start " + marker}]
    for i in range(tools):
        call = f"call_{i}"
        msgs.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": call, "type": "function", "function": {"name": "terminal", "arguments": '{"command": "ls"}'}}]})
        msgs.append({"role": "tool", "tool_call_id": call, "content": f"output {i} " + "y" * 3000})
    msgs += [
        {"role": "user", "content": "recent request A, keep exactly"},
        {"role": "assistant", "content": "recent answer A"},
        {"role": "user", "content": "recent request B, keep exactly"},
        {"role": "assistant", "content": "recent answer B"},
    ]
    return msgs


def test_stored_checkpoint_fits_cap_with_safety_rule_and_archive_kept(fake_llm):
    cc = _engine()
    oversized = ("## Constraints & Preferences\nNo restart.\n## Active State\nOpen task.\n"
                 "## Completed Actions\n" + "historical work " * 3000 + "\n" + _skill_pruned_marker("fixture-skill"))
    fake_llm.push_aux(Text(oversized))
    msgs = _history(60)
    recent = deepcopy(msgs[-4:])
    out = cc.compress(msgs, force=True)

    rows = [m for m in out if m.get(COMPRESSED_SUMMARY_METADATA_KEY)]
    assert len(rows) == 1
    stored = rows[0]["content"]
    rolling = ContextCompressor._strip_summary_prefix(stored)
    capped = strip_archive_list(rolling)
    # The durable row keeps every archive path for retention and direct recovery.
    refs = pruned_archive_refs([rows[0]])
    assert ARCHIVE_LIST_HEADING in rolling and len(refs) >= 20
    from hermes_constants import get_hermes_home
    assert all((get_hermes_home() / ref).is_file() for ref in refs)
    # Stored prose + skill markers + recovery pointer + safety rule respect the cap.
    assert len(capped) <= CAP, len(capped)
    assert capped.count(SKILL_SAFETY_RULE) == 1
    assert _skill_pruned_marker("fixture-skill") in capped
    assert "session_search(" in capped and "dm-cap-fixture" in capped
    assert "No restart." in capped and "Open task." in capped
    # Live tail survives verbatim.
    assert [(m["role"], m["content"]) for m in out[-4:]] == [(m["role"], m["content"]) for m in recent]

    # Wire copy: only the generated appendix is omitted; everything else is byte-identical.
    agent = _Agent()
    agent.context_compressor = cc  # type: ignore[attr-defined]
    req = [{"role": rows[0]["role"], "content": stored, COMPRESSED_SUMMARY_METADATA_KEY: True},
           {"role": "assistant" if rows[0]["role"] == "user" else "user", "content": "ack"},
           {"role": "user", "content": "current"}]
    saved = deepcopy(req)
    wire, _ = build_api_messages(agent, req, current_turn_user_idx=2, ext_prefetch_cache="",
                                 plugin_user_context="", active_system_prompt="")
    brief = ContextCompressor._strip_summary_prefix(wire[0]["content"])
    assert brief == capped and len(brief) <= CAP
    assert wire[0]["content"].count(_SUMMARY_END_MARKER) == 1
    assert req == saved  # stored copy untouched


def test_bound_reserves_safety_rule_for_full_budget():
    cc = _engine()
    text = ("## Constraints\nKeep.\n## Completed Actions\n" + "z" * 40000 + "\n"
            + _skill_pruned_marker("fixture-skill"))
    from agent.context_compressor import _build_recovery_footer
    from agent.context_compressor_tail import with_skill_safety_rule

    bounded = cc._bounded_chat_history(text, footer=_build_recovery_footer("dm-cap-fixture", 9))
    ruled, _, _ = with_skill_safety_rule(bounded, [], [])
    assert SKILL_SAFETY_RULE in ruled
    assert len(ruled) <= CAP, len(ruled)
