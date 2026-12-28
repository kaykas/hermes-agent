"""Compound shell strings: each simple command is preflighted on its own."""
import types

from tools import cli_mutation_guard as g


def _fake(monkeypatch, seen, bad_flag=None):
    def check_command(argv, cwd=None):
        seen.append(list(argv))
        if bad_flag and bad_flag in argv:
            return types.SimpleNamespace(code=2, status="blocked", reason=f"unknown flag {bad_flag}")
        return types.SimpleNamespace(code=0, status="ok", reason="")
    monkeypatch.setattr(g, "_load_preflight", lambda: types.SimpleNamespace(check_command=check_command))


def test_split_drops_redirects_and_later_commands():
    cmds = g._simple_commands("hermes cron list --json > /tmp/x.json 2>&1; python3 -c 'print(1)' | grep -o x")
    assert cmds[0] == ["hermes", "cron", "list", "--json"]
    assert cmds[1][:2] == ["python3", "-c"]
    assert cmds[2] == ["grep", "-o", "x"]


def test_later_command_flags_do_not_reach_hermes(monkeypatch):
    seen = []
    _fake(monkeypatch, seen, bad_flag="-c")
    assert g.cli_mutation_block("hermes cron list --all --json > f.json 2>&1; python3 -c 'x'") is None
    assert seen == [["hermes", "cron", "list", "--all", "--json"]]


def test_every_mutation_segment_is_checked(monkeypatch):
    seen = []
    _fake(monkeypatch, seen, bad_flag="--json")
    msg = g.cli_mutation_block("cd /tmp && hermes cron edit abc --json && hermes cron run abc")
    assert msg and "--json" in msg
    assert seen[0][:3] == ["hermes", "cron", "edit"]


def test_non_mutation_command_skips_preflight(monkeypatch):
    seen = []
    _fake(monkeypatch, seen)
    assert g.cli_mutation_block("ls -la | grep git") is None
    assert seen == []
