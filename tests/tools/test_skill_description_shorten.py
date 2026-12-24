"""skill_manage shortens an over-width description instead of refusing the write."""

import json
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from tools.skill_manager_tool import (
    _create_skill, _fit_description_budget, _patch_skill, _replace_description, shorten_skill_description,
    skill_manage,
)

DESC_90 = "Use when rotating fleet API credentials across every agent profile and verifying each one."


@contextmanager
def _skill_dir(tmp_path):
    """Same isolation as tests/tools/test_skill_manager_tool.py: skills live only in tmp_path."""
    with patch("tools.skills_tool.SKILLS_DIR", tmp_path), \
         patch("agent.skill_utils.get_all_skills_dirs", return_value=[tmp_path]):
        yield


def _content(desc: str, name: str = "rotate-creds", extra: str = "") -> str:
    return f"---\nname: {name}\ndescription: {desc}\n{extra}---\n\n# Body\n\nStep 1.\n"


def test_ninety_char_description_is_cut_at_a_word_boundary():
    assert len(DESC_90) == 90
    short = shorten_skill_description(DESC_90, 60)
    assert short == "Use when rotating fleet API credentials across every..."
    assert len(short) <= 60
    assert DESC_90.startswith(short[:-3])


@pytest.mark.parametrize("desc, expected", [
    ("Use when the thing happens, then do the other thing; also note this, and that, too", None),
    ("x" * 90, "x" * 57 + "..."),
    ("Short and fine.", "Short and fine."),
    ("a" * 60, "a" * 60),
])
def test_shortening_rules(desc, expected):
    short = shorten_skill_description(desc, 60)
    assert len(short) <= 60
    if expected is not None:
        assert short == expected
    else:
        body = short[:-3]
        assert short.endswith("...") and body[-1] not in ".,;:!?-" and desc.startswith(body)


def test_wider_profile_limit_is_honored():
    assert shorten_skill_description(DESC_90, 160) == DESC_90


def test_replace_description_keeps_other_keys_and_body():
    content = _content(DESC_90, extra="version: 1.0.0\nmetadata:\n  hermes:\n    tags: [a, b]\n")
    new = _replace_description(content, "Use when rotating creds...")
    assert new == content.replace(DESC_90, "Use when rotating creds...")


def test_replace_description_handles_block_scalars_and_quotes():
    folded = "---\nname: x\ndescription: >\n  Use when a very long folded\n  description spans lines.\nversion: 2\n---\n\nBody.\n"
    assert _replace_description(folded, "Use when short.") == (
        "---\nname: x\ndescription: Use when short.\nversion: 2\n---\n\nBody.\n")
    quoted = _content('"Use when: quoted, with a colon"')
    new = _replace_description(quoted, "Use when: short...")
    assert "description: 'Use when: short...'" in new


def test_fit_budget_rejects_empty_written_description():
    _, shortened, err = _fit_description_budget(_content('""'))
    assert shortened is None and "cannot be empty" in err


def test_fit_budget_leaves_legacy_description_alone():
    content = _content(DESC_90)
    assert _fit_description_budget(content + "More.\n", before=content) == (content + "More.\n", None, None)


def test_create_reports_and_writes_the_shortened_description(tmp_path):
    with _skill_dir(tmp_path), patch("tools.skill_manager_tool._security_scan_skill", return_value=None):
        result = _create_skill("rotate-creds", _content(DESC_90))
    assert result["success"] is True
    assert result["description_shortened"] == {
        "from": DESC_90, "to": "Use when rotating fleet API credentials across every..."}
    assert "Use when rotating fleet API credentials across every..." in result["note"]
    text = (tmp_path / "rotate-creds" / "SKILL.md").read_text()
    assert "description: Use when rotating fleet API credentials across every...\n" in text


def test_patch_that_writes_a_long_description_succeeds(tmp_path):
    with _skill_dir(tmp_path), patch("tools.skill_manager_tool._security_scan_skill", return_value=None):
        _create_skill("rotate-creds", _content("Use when rotating creds."))
        result = _patch_skill("rotate-creds", "Use when rotating creds.", DESC_90)
    assert result["success"] is True, result
    assert result["description_shortened"]["to"].endswith("...")


def test_skill_manage_json_result_carries_the_shortened_description(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    result = json.loads(skill_manage(action="create", name="rotate-creds", content=_content(DESC_90)))
    assert result["success"] is True, result
    assert result["description_shortened"]["to"] == "Use when rotating fleet API credentials across every..."
