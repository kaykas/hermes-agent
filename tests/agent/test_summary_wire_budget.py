from copy import deepcopy
import pytest
from agent.context_compressor import (
    ContextCompressor as CC,
    _SUMMARY_END_MARKER,
    _build_recovery_footer,
    _skill_pruned_marker,
)
from agent.context_compressor_tail import _SKILL_SAFETY_SUFFIX
from agent.turn_context import build_api_messages
from tests.agent.test_image_replay import _Agent
from tools.results import archive_list_for_summary, pruned_archive_refs


@pytest.mark.parametrize(
    "cap,marked,count,prose",
    [
        (16000, True, 207, 10000),
        (16000, True, 207, 15300),
        (0, True, 207, 10000),
        (16000, False, 207, 10000),
        (16000, True, 1, 100),
        (16000, True, 0, 16700),
    ],
)
def test_replay(cap, marked, count, prose):
    agent = _Agent()
    cc = CC.__new__(CC)
    cc.telegram_dm_summary_chars = cap
    agent.context_compressor = cc
    names = {
        f"cache/pruned/fixture_20260101_{i}_tool_result_data.json" for i in range(count)
    }
    marker = _skill_pruned_marker("important")
    body = (
        "## Constraints\nNo send.\n## Blocked\nOpen issue.\n"
        + ("x" * prose)
        + "\n"
        + marker
        + _build_recovery_footer("s", 42)
    )
    text = (
        cc._with_summary_prefix(body)
        + archive_list_for_summary(names, [])
        + _SKILL_SAFETY_SUFFIX
        + "\n\n"
        + _SUMMARY_END_MARKER
        + ("\n\nLatest request. Preserve it exactly." if prose == 10000 else "")
    )
    row = dict(role="user", content=text, _compressed_summary=marked)
    messages = [
        row,
        dict(role="assistant", content="ack"),
        dict(role="user", content=text, _compressed_summary=True),
    ]
    saved = deepcopy(messages)

    def request():
        return build_api_messages(
            agent,
            messages,
            current_turn_user_idx=2,
            ext_prefetch_cache="",
            plugin_user_context="",
            active_system_prompt="",
        )[0]

    wire = request()
    assert wire == request() and wire[-1]["content"] == text and messages == saved
    assert pruned_archive_refs(messages[:1]) == names
    result = wire[0]["content"]
    assert (
        result.partition(_SUMMARY_END_MARKER)[2]
        == text.partition(_SUMMARY_END_MARKER)[2]
    )
    if cap and marked and count > 1:
        assert result == text.replace(archive_list_for_summary(names, []), "")
        if prose == 10000:
            assert len(cc._strip_summary_prefix(result)) <= cap
        assert (
            marker in result
            and _SKILL_SAFETY_SUFFIX in result
            and "session_search(" in result
        )
        assert (
            "No send." in result
            and "Open issue." in result
            and not pruned_archive_refs(wire[:1])
        )
    else:
        assert result == text

@pytest.mark.parametrize("prior", ["", "Retain the earlier reply exactly.", "ambiguous", "pasted", "short", "bad_end", "codex_message_items", "anthropic_content_blocks", "bedrock_content_blocks"])
def test_merged_summary_replay(prior):
    from agent.context_compressor import _MERGED_PRIOR_CONTEXT_HEADER, _MERGED_SUMMARY_DELIMITER
    agent = _Agent()
    cc = CC.__new__(CC)
    cc.telegram_dm_summary_chars = 16000
    agent.context_compressor = cc
    header = _MERGED_PRIOR_CONTEXT_HEADER + "\n" + prior + "\n\n" + _MERGED_SUMMARY_DELIMITER + "\n\n"
    if prior == "ambiguous":
        header += header
    if prior == "pasted":
        header = "foreign preamble\n" + header
    refs = {f"cache/pruned/fixture_{i:04}_tool_result_data.json" for i in range(200)}
    appendix = archive_list_for_summary(refs, [])
    text = (header + cc._with_summary_prefix("x" * 12000 + _build_recovery_footer("s", 42))
            + appendix + _SKILL_SAFETY_SUFFIX + "\n\n" + _SUMMARY_END_MARKER + "\n\nKeep the tail.")
    if prior == "short":
        text = text.replace("\nshort\n\n", "\n\n", 1)
    if prior == "bad_end":
        text = text.partition("\n\n" + _SUMMARY_END_MARKER)[0].replace("bad_end", "\n\n" + _SUMMARY_END_MARKER)
    history = [dict(role="assistant",content=text,_compressed_summary=True),dict(role="user",content="Live request.")]
    if prior.endswith(("_items", "_blocks")):
        history[0][prior] = [{"type": "text", "text": text}]
    saved = deepcopy(history)
    wire = build_api_messages(agent, history, current_turn_user_idx=1, ext_prefetch_cache="",
                              plugin_user_context="", active_system_prompt="")[0]
    assert history == saved and wire[-1]["content"] == "Live request."
    assert len(cc._strip_summary_prefix(text)) > 16000
    expected = text if prior not in ("", "Retain the earlier reply exactly.") else text.replace(appendix, "")
    assert wire[0]["content"] == expected