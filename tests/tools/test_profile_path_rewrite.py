"""Multiplex-profile OpenClaw paths are rewritten to the Hermes profile home when that is safe."""

import json
from pathlib import Path

import pytest

from tools import profile_path_guard as guard


@pytest.fixture
def homes(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".openclaw" / "agents").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    profiles_root = guard.hermes_profiles_root()
    (profiles_root / "nova2" / "sessions").mkdir(parents=True, exist_ok=True)
    (profiles_root / "nova2" / "config.yaml").write_text("model: test\n")
    return home, profiles_root


@pytest.mark.parametrize("prefix", ["~", "$HOME", "${HOME}", "HOME_ABS"])
def test_rewrite_command_maps_every_home_spelling(homes, prefix):
    home, profiles_root = homes
    prefix = str(home) if prefix == "HOME_ABS" else prefix
    new, note = guard.rewrite_command(f"ls -la {prefix}/.openclaw/agents/nova2/sessions/ | head")
    assert new == f"ls -la {profiles_root / 'nova2'}/sessions/ | head"
    assert note and "sessions" in note and str(profiles_root / "nova2") in note
    assert guard.check_command(new) is None


def test_rewrite_command_handles_quotes_and_several_references(homes):
    _, profiles_root = homes
    command = 'cat "$HOME/.openclaw/agents/nova2/config.yaml" && ls ~/.openclaw/agents/nova2/sessions'
    new, note = guard.rewrite_command(command)
    nova2 = profiles_root / "nova2"
    assert new == f'cat "{nova2}/config.yaml" && ls {nova2}/sessions'
    assert note


def test_existing_openclaw_path_is_not_rewritten(homes):
    home, _ = homes
    agent = home / ".openclaw" / "agents" / "nova2"
    agent.mkdir()
    (agent / "constitution.json").write_text("{}")
    for command in ("ls ~/.openclaw/agents/nova2/", "cat ~/.openclaw/agents/nova2/constitution.json",
                    "ls ~/.openclaw/agents/nova2/*.json"):
        assert guard.rewrite_command(command) == (command, None)
        assert guard.check_command(command) is not None  # the refusal stays
    # A missing child of an existing agent dir is still unambiguous.
    new, note = guard.rewrite_command("ls ~/.openclaw/agents/nova2/sessions")
    assert note and new.endswith("profiles/nova2/sessions")


def test_profile_without_hermes_home_keeps_the_refusal(homes):
    command = "ls ~/.openclaw/agents/cedar/sessions"
    assert guard.rewrite_command(command) == (command, None)
    assert guard.check_command(command) is not None


@pytest.mark.parametrize("command", [
    "ls ~/.openclaw/agents/main/sessions",            # not a multiplex profile
    "ls /other/home/.openclaw/agents/nova2/sessions",  # foreign home
    "ls .openclaw/agents/nova2/sessions",             # relative
    "ls ~/.openclaw/agents/nova2/../../secret",       # parent hop
    "ls ~/.openclaw/agents/nova2x/sessions",
])
def test_unsafe_spellings_are_left_alone(homes, command):
    assert guard.rewrite_command(command) == (command, None)


def test_glob_rest_rewrites_only_when_agent_dir_is_absent(homes):
    _, profiles_root = homes
    new, note = guard.rewrite_command("ls ~/.openclaw/agents/nova2/sessions/*.jsonl")
    assert new == f"ls {profiles_root / 'nova2'}/sessions/*.jsonl" and note


@pytest.mark.parametrize("spelling", ["~/.openclaw/agents/nova2/config.yaml",
                                      "$HOME/.openclaw/agents/nova2/config.yaml",
                                      "${HOME}/.openclaw/agents/nova2/config.yaml"])
def test_rewrite_path(homes, spelling):
    _, profiles_root = homes
    new, note = guard.rewrite_path(spelling)
    assert new == f"{profiles_root / 'nova2'}/config.yaml" and note
    assert guard.check_path(new) is None


def test_rewrite_path_requires_a_single_path(homes):
    assert guard.rewrite_path("x ~/.openclaw/agents/nova2/config.yaml")[1] is None
    assert guard.rewrite_path("~/.openclaw/agents/halo/x")[1] is None


# --- tool wiring ------------------------------------------------------------------------------


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "local")


def test_terminal_autocorrect_rewrites_command_and_workdir(homes, local):
    import tools.terminal_tool as tt
    _, profiles_root = homes
    fix = tt._autocorrect_terminal_call("ls ~/.openclaw/agents/nova2/sessions/", "~/.openclaw/agents/nova2", False)
    nova2 = profiles_root / "nova2"
    assert fix.command == f"ls {nova2}/sessions/"
    assert fix.workdir == str(nova2)
    assert fix.audit_command is None and fix.notes and fix.error is None


def test_terminal_autocorrect_is_local_only(homes, monkeypatch):
    import tools.terminal_tool as tt
    monkeypatch.setattr(tt, "_get_env_config", lambda: {"env_type": "docker"})
    fix = tt._autocorrect_terminal_call("ls ~/.openclaw/agents/nova2/sessions/", None, False)
    assert fix.command == "ls ~/.openclaw/agents/nova2/sessions/" and not fix.notes


def test_terminal_tool_passes_rewritten_command_and_note(homes, local, monkeypatch):
    import tools.terminal_tool as tt
    seen = []
    monkeypatch.setattr(tt, "_terminal_tool_impl", lambda command, **kw: seen.append((command, kw["workdir"]))
                        or json.dumps({"output": "ok", "exit_code": 0}))
    result = json.loads(tt.terminal_tool("ls ~/.openclaw/agents/nova2/sessions/", task_id="t-profile"))
    assert seen == [(f"ls {homes[1] / 'nova2'}/sessions/", None)]
    assert "Rewrote OpenClaw agent path" in result["note"]


def test_file_tools_read_rewritten_profile_path(homes, local):
    from tools.builtin.files import tool as file_tools
    result = json.loads(file_tools._handle_read_file({"path": "~/.openclaw/agents/nova2/config.yaml"}))
    assert "model: test" in result["content"]
    assert "Rewrote OpenClaw agent path" in result["note"]


def test_file_tools_write_and_search_rewritten_profile_path(homes, local, monkeypatch):
    from tools.builtin.files import tool as file_tools
    _, profiles_root = homes
    result = json.loads(file_tools._handle_write_file(
        {"path": "~/.openclaw/agents/nova2/notes/a.md", "content": "hello\n"}))
    assert "note" in result, result
    assert (profiles_root / "nova2" / "notes" / "a.md").read_text() == "hello\n"
    # search_tool spawns the local shell, which this suite's real-home tripwire stops on macOS
    # (pre-existing); check the path it receives instead.
    seen = []
    monkeypatch.setattr(file_tools, "search_tool", lambda **kw: seen.append(kw["path"]) or json.dumps({"files": []}))
    found = json.loads(file_tools._handle_search_files(
        {"pattern": "hello", "path": "~/.openclaw/agents/nova2/notes"}))
    assert seen == [f"{profiles_root / 'nova2'}/notes"]
    assert "Rewrote OpenClaw agent path" in found["note"]


def test_file_tools_patch_rewrites_path(homes, local):
    from tools.builtin.files import tool as file_tools
    _, profiles_root = homes
    target = profiles_root / "nova2" / "config.yaml"
    file_tools._handle_read_file({"path": str(target)})
    result = json.loads(file_tools._handle_patch({"mode": "replace", "path": "~/.openclaw/agents/nova2/config.yaml",
                                                  "old_string": "model: test", "new_string": "model: other"}))
    assert "note" in result, result
    assert target.read_text() == "model: other\n"


def test_file_tools_keep_refusal_when_not_rewritable(homes, local):
    from tools.builtin.files import tool as file_tools
    result = json.loads(file_tools._handle_read_file({"path": "~/.openclaw/agents/halo/sessions/x.json"}))
    assert "profiles/halo" in result["error"]
