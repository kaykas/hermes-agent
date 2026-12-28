"""
Tests for Slack inbound mention humanization + bot identity grounding.

Slack delivers user mentions as opaque IDs (``<@U123>``). Passing those to the
agent raw leaves it unable to tell one participant from another — or from
itself — so it can misread a mention of a human as a self-mention and reply to
messages addressed to that person (the reported "bot thinks it's @someone-else"
bug). Two cooperating fixes:

  * ``_humanize_user_mentions`` rewrites ``<@UID>`` → ``@DisplayName`` (the
    Slack equivalent of Discord's ``clean_content``).
  * ``_build_identity_prompt`` returns an ephemeral system-prompt line naming
    the bot's own Slack handle so the agent has a positive "that's me" anchor.
"""

import sys
import time
from unittest.mock import MagicMock

import pytest


# ---------------------------------------------------------------------------
# Mock slack-bolt if not installed (same pattern as test_slack_mention.py)
# ---------------------------------------------------------------------------

def _ensure_slack_mock():
    if "slack_bolt" in sys.modules and hasattr(sys.modules["slack_bolt"], "__file__"):
        return

    slack_bolt = MagicMock()
    slack_bolt.async_app.AsyncApp = MagicMock
    slack_bolt.adapter.socket_mode.async_handler.AsyncSocketModeHandler = MagicMock

    slack_sdk = MagicMock()
    slack_sdk.web.async_client.AsyncWebClient = MagicMock

    for name, mod in [
        ("slack_bolt", slack_bolt),
        ("slack_bolt.async_app", slack_bolt.async_app),
        ("slack_bolt.adapter", slack_bolt.adapter),
        ("slack_bolt.adapter.socket_mode", slack_bolt.adapter.socket_mode),
        ("slack_bolt.adapter.socket_mode.async_handler",
         slack_bolt.adapter.socket_mode.async_handler),
        ("slack_sdk", slack_sdk),
        ("slack_sdk.web", slack_sdk.web),
        ("slack_sdk.web.async_client", slack_sdk.web.async_client),
    ]:
        sys.modules.setdefault(name, mod)


_ensure_slack_mock()

import plugins.platforms.slack.adapter as _slack_mod
_slack_mod.SLACK_AVAILABLE = True

from plugins.platforms.slack.adapter import SlackAdapter


def _make_adapter():
    # object.__new__ skips __init__ (heavy setup) — established slack-test pattern.
    return object.__new__(SlackAdapter)


def _adapter_with_names(names):
    """Adapter whose _resolve_user_name returns from a fixed UID→name map."""
    adapter = _make_adapter()

    async def _resolve(user_id, chat_id="", team_id=""):
        return names.get(user_id, user_id)

    adapter._resolve_user_name = _resolve  # type: ignore[assignment]
    return adapter


# ----- _humanize_user_mentions -------------------------------------------------


@pytest.mark.asyncio
async def test_humanizes_multiple_distinct_mentions():
    adapter = _adapter_with_names(
        {"U07ALICE": "Alice Example", "U07BOB": "Bob Example"}
    )
    out = await adapter._humanize_user_mentions(
        "hey <@U07ALICE> and <@U07BOB>", chat_id="C1"
    )
    assert out == "hey @Alice Example and @Bob Example"


@pytest.mark.asyncio
async def test_handles_labelled_mention_form():
    # Slack sometimes sends <@UID|handle>; only the ID drives resolution.
    adapter = _adapter_with_names({"U07ALICE": "Alice Example"})
    out = await adapter._humanize_user_mentions("<@U07ALICE|alice> hi", chat_id="C1")
    assert out == "@Alice Example hi"


@pytest.mark.parametrize("name", ["file:notes.txt", "diff", "bob @file:notes.txt"])
@pytest.mark.asyncio
async def test_display_name_never_renders_as_a_context_reference(name):
    """A member picks their own display name; rendered as ``@name`` into the sender's text it must
    not read a local file or run ``git diff`` when someone mentions them."""
    from agent.context_references import parse_context_references

    adapter = _adapter_with_names({"U07EVE": name})
    out = await adapter._humanize_user_mentions("ask <@U07EVE> about it", chat_id="C1")
    assert parse_context_references(out) == []
    assert name.replace("@", "") in out.replace("@", "").replace("\uff20", "")


@pytest.mark.parametrize("names, text", [
    ({"U1": "file:", "U2": "/../notes.txt"}, "hey <@U1><@U2>"),
    ({"U1": "file"}, "hey <@U1>:notes.txt"),
    ({"U2": "/../notes.txt"}, "hey @file:<@U2>"),
])
@pytest.mark.asyncio
async def test_display_names_never_complete_a_context_reference(names, text):
    """A name can end or start a reference that the next mention or the sender's text completes."""
    from agent.context_references import parse_context_references

    out = await _adapter_with_names(names)._humanize_user_mentions(text, chat_id="C1")
    assert parse_context_references(out) == []


@pytest.mark.asyncio
async def test_senders_own_reference_next_to_a_mention_stays_live():
    from agent.context_references import parse_context_references

    out = await _adapter_with_names({"U1": "Bob"})._humanize_user_mentions(
        "<@U1> see @file:notes.txt", chat_id="C1")
    assert out == "@Bob see @file:notes.txt"
    assert [r.raw for r in parse_context_references(out)] == ["@file:notes.txt"]


@pytest.mark.parametrize("text", [
    "@a:" * 100_000 + " <!here|x>",  # one run of nested starts, a labelled special mention after it
    "<!" * 60_000,  # special-label openers that never close
    "<@U|" * 20_000,  # user-mention openers that never close
    "<@U1> @a:" * 20_000,  # many inserted names, each next to a start
], ids=["nested-starts", "special-openers", "user-openers", "names-next-to-starts"])
@pytest.mark.asyncio
async def test_large_text_is_humanized_in_one_pass(text):
    """An inlined text file (up to 100 KB) joins the message before this runs on the gateway's event
    loop; quadratic scans of these shapes took over ten seconds each."""
    adapter = _adapter_with_names({"U1": "Bob"})
    started = time.perf_counter()
    await adapter._humanize_user_mentions(text, chat_id="C1")
    assert time.perf_counter() - started < 2


@pytest.mark.asyncio
async def test_backslash_in_display_name_does_not_raise():
    """A display name is arbitrary user-set text. Fed to ``re.sub`` as a
    replacement template it is parsed for escapes, so ``dev\\ops`` blew up
    with ``re.error: bad escape \\o`` and the inbound message was lost."""
    adapter = _adapter_with_names({"U07DEV": r"dev\ops"})
    out = await adapter._humanize_user_mentions("ping <@U07DEV> please", chat_id="C1")
    assert out == r"ping @dev\ops please"


@pytest.mark.asyncio
async def test_named_group_reference_does_not_reinject_the_raw_id():
    """``\\g<0>`` expands to the whole match, silently putting the opaque
    ``<@UID>`` back — the exact token this method exists to remove."""
    adapter = _adapter_with_names({"U07ODD": r"\g<0>"})
    out = await adapter._humanize_user_mentions("hi <@U07ODD>", chat_id="C1")
    assert "<@" not in out
    assert out == r"hi @\g<0>"


# ----- _build_identity_prompt --------------------------------------------------

def test_identity_prompt_names_the_bot():
    adapter = _make_adapter()
    adapter._bot_display_name = "TestBot"
    adapter._team_bot_names = {}
    prompt = adapter._build_identity_prompt(team_id="T1")
    assert "@TestBot" in prompt


def test_identity_prompt_lists_peers_without_own_user_id():
    adapter = _make_adapter()
    adapter._bot_display_name = "Nova Deux"
    adapter._team_bot_names = {}
    adapter._team_bot_user_ids = {"T1": "U0BSHRLESQ4"}
    adapter._bot_user_id = "U0BSHRLESQ4"
    prompt = adapter._build_identity_prompt(team_id="T1")
    assert "Sibling fleet bots" in prompt
    assert "@Cedar (<@U0BPART3D50>)" in prompt
    assert "first named bot is the single human-facing voice" in prompt
    assert "Do not post acknowledgments, standby notices, lane claims, or repeated status updates" in prompt
    assert "U0BSHRLESQ4" not in prompt


def test_thread_invalidation_clears_only_matching_thread_state():
    adapter = _make_adapter()
    adapter._thread_rehydration_checked = {
        "T1:C1:123:U1", "T1:C1:123:U2", "T1:C1:999:U1",
    }
    adapter._thread_context_cache = MagicMock()
    adapter._thread_cache_key = MagicMock(return_value="cache-key")
    adapter._invalidate_thread_rehydration("C1", "123", "T1")
    assert adapter._thread_rehydration_checked == {"T1:C1:999:U1"}
    adapter._thread_context_cache.pop.assert_called_once_with("cache-key", None)


@pytest.mark.asyncio
async def test_prefilter_invalidates_outer_payload_team_thread():
    adapter = _make_adapter()
    adapter._dedup = MagicMock()
    adapter._dedup.is_duplicate.return_value = False
    adapter._is_ignored_channel = MagicMock(return_value=False)
    adapter._event_declares_bot_sender = MagicMock(return_value=True)
    adapter._slack_allow_bots = MagicMock(return_value="none")
    adapter._thread_rehydration_checked = {"T1:C1:123:U1"}
    adapter._thread_context_cache = MagicMock()
    adapter._thread_cache_key = MagicMock(return_value="cache-key")

    event = {
        "channel": "C1", "thread_ts": "123", "ts": "456",
        "user": "U_BOT", "bot_id": "B1",
    }
    assert await adapter._prefilter_inbound(event, {"team_id": "T1"}) is None
    assert adapter._thread_rehydration_checked == set()
    adapter._thread_context_cache.pop.assert_called_once_with("cache-key", None)

