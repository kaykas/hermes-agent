"""target='files' patterns with a simple regex alternation are searched as glob braces."""

import pytest

from tools.builtin.files import search as file_operations
from tools.builtin.files.operations import ShellFileOperations
from tools.builtin.files.search import alternation_to_brace_glob
from terminal_backends.local import LocalEnvironment


@pytest.mark.parametrize("pattern, expected", [
    ("*(test_gold|off_voice)*", "*{test_gold,off_voice}*"),
    ("(a|b).py", "{a,b}.py"),
    ("*(jobs|config)*.json", "*{jobs,config}*.json"),
    ("(*.yml|*.yaml)", "{*.yml,*.yaml}"),
    ("(a|b)_(x|y|z).md", "{a,b}_{x,y,z}.md"),
])
def test_simple_alternation_becomes_braces(pattern, expected):
    braced, note = alternation_to_brace_glob(pattern)
    assert braced == expected
    assert note and expected in note and pattern in note


@pytest.mark.parametrize("pattern", [
    "settings.yaml|settings.yml",   # bare alternation, no group
    "(a|b).*",                      # .* left over
    r"(a|b)\d.txt",                 # \d left over
    "^(a|b).py",                    # anchor
    "(a|b).py$",                    # anchor
    "(a|b)+.py",                    # quantifier
    "(?:a|b).py",                   # non-capturing group syntax
    "(a b|c).py",                   # alternative with a space
    "(a,b|c).py",                   # a comma would split a brace alternative
    "*.py",                         # nothing to convert
    "*.{yml,yaml}",                 # already braces
])
def test_anything_else_is_left_for_the_preflight(pattern):
    assert alternation_to_brace_glob(pattern) == (pattern, None)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    # Same PM isolation as tests/tools/conftest.py::_isolate_search_pm_discovery: real shells
    # and ripgrep run here, and PM discovery would otherwise probe the live checkout.
    monkeypatch.setenv("HERMES_RUNTIME_DIR", str(tmp_path / "pm-store"))
    monkeypatch.setattr("terminal_backends.local._resolve_hermes_bin_dir", lambda: None)
    home = tmp_path / "home"
    project = home / "work" / "proj"
    project.mkdir(parents=True)
    for name in ("jobs.json", "config.json", "other.json", "test_gold_a.py", "off_voice_b.py", "c.py"):
        (project / name).write_text("x\n")
    monkeypatch.setattr(file_operations, "_HOME", str(home))
    return home


def _ops(cwd):
    return ShellFileOperations(LocalEnvironment(cwd=str(cwd)))


def test_files_search_runs_converted_pattern_and_reports_it(home):
    result = _ops(home).search("*(jobs|config)*.json", path=str(home / "work"), target="files")
    assert result.error is None
    assert sorted(p.rsplit("/", 1)[-1] for p in result.files) == ["config.json", "jobs.json"]
    assert "*{jobs,config}*.json" in (result.warning or "")
    assert "warning" in result.to_dict()


def test_extglob_style_pattern(home):
    result = _ops(home).search("*(test_gold|off_voice)*", path=str(home / "work"), target="files")
    assert result.error is None
    assert sorted(p.rsplit("/", 1)[-1] for p in result.files) == ["off_voice_b.py", "test_gold_a.py"]


@pytest.mark.parametrize("pattern", ["(jobs|config).*", "jobs.json|config.json", r"(a|b)\d"])
def test_unconvertible_regex_is_still_refused(home, pattern):
    result = _ops(home).search(pattern, path=str(home / "work"), target="files")
    assert result.error and "glob, not a regex" in result.error


def test_broad_root_rejection_is_unchanged(home):
    result = _ops(home).search("*(jobs|config)*.json", path=str(home), target="files")
    assert result.error and "unbounded" in result.error


def test_content_search_keeps_regex_alternation(home):
    result = _ops(home).search("(jobs|config)", path=str(home / "work"), target="content")
    assert result.error is None
    assert "converted" not in (result.warning or "")
