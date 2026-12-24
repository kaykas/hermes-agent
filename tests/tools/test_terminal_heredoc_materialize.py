"""Python stdin heredocs are materialized into a compiled scratch file instead of refused."""

import hashlib
import json
from pathlib import Path

import pytest

from tools.terminal_heredoc_scratch_guard import materialize_python_heredocs, reject_python_heredoc

BODY = "a = 1\nb = 2\nc = 3\nd = 4\ntotal = a + b + c + d\nprint('total', total)\n"


def _heredoc(opener: str = "python3 - <<'EOF'", body: str = BODY, close: str = "EOF") -> str:
    return f"{opener}\n{body}{close}"


def _expected_path(scratch: Path, body: str = BODY) -> Path:
    return scratch / f"heredoc-{hashlib.sha256(body.encode()).hexdigest()[:12]}.py"


@pytest.mark.parametrize("opener", ["python3 - <<'EOF'", 'python3 - <<"EOF"', "python3 <<'EOF'",
                                    "/usr/bin/python3.12 -u - <<'EOF'", "python - 2>&1 <<'EOF'"])
def test_quoted_long_heredoc_becomes_stdin_redirect(tmp_path, opener):
    new, note, error = materialize_python_heredocs(_heredoc(opener), scratch_dir=tmp_path)
    path = _expected_path(tmp_path)
    assert error is None
    assert new == opener.replace(opener[opener.index("<<"):], f"< {path}")
    assert path.read_text() == BODY
    assert str(path) in note and "py_compile" in note
    assert reject_python_heredoc(new) is None


def test_exact_shape_of_the_rewrite(tmp_path):
    new, _, _ = materialize_python_heredocs(_heredoc(), scratch_dir=tmp_path)
    assert new == f"python3 - < {_expected_path(tmp_path)}"


def test_unquoted_body_without_expansion_is_materialized(tmp_path):
    new, note, error = materialize_python_heredocs(_heredoc("python3 - <<EOF"), scratch_dir=tmp_path)
    assert error is None and note
    assert new == f"python3 - < {_expected_path(tmp_path)}"


@pytest.mark.parametrize("marker", ["$HOME", "`date`", "'\\n'"])
def test_unquoted_body_the_shell_could_change_is_left_to_the_block(tmp_path, marker):
    body = BODY + f"x = {marker!r}\n"
    command = _heredoc("python3 - <<EOF", body)
    scratch = tmp_path / "scratch"
    assert materialize_python_heredocs(command, scratch_dir=scratch) == (command, None, None)
    assert reject_python_heredoc(command) is not None
    assert not scratch.exists()


def test_quoted_body_with_dollar_and_backslash_is_materialized(tmp_path):
    body = BODY + "import os\nprint(os.environ.get('HOME', '$HOME'), '\\n')\n"
    _, note, error = materialize_python_heredocs(_heredoc(body=body), scratch_dir=tmp_path)
    assert error is None and note
    assert _expected_path(tmp_path, body).read_text() == body


def test_compile_error_names_the_line_and_does_not_rewrite(tmp_path):
    body = "a = 1\nb = 2\ndef broken(:\n    pass\nprint(a)\n"
    command = _heredoc(body=body)
    new, note, error = materialize_python_heredocs(command, scratch_dir=tmp_path)
    assert new == command and note is None
    assert "line 3" in error and "def broken(:" in error and "not run" in error


def test_short_heredoc_is_left_alone(tmp_path):
    command = "python3 - <<'EOF'\nprint('ok')\nEOF"
    assert materialize_python_heredocs(command, scratch_dir=tmp_path) == (command, None, None)


@pytest.mark.parametrize("opener", ["python3 script.py <<'EOF'", "python3 -c 'import sys' <<'EOF'",
                                    "python3 -m json.tool <<'EOF'", "bash <<'EOF'", "cat <<'EOF'"])
def test_heredoc_that_is_data_or_not_python_is_left_alone(tmp_path, opener):
    command = _heredoc(opener)
    assert materialize_python_heredocs(command, scratch_dir=tmp_path) == (command, None, None)


def test_unterminated_heredoc_is_left_to_the_block(tmp_path):
    command = "python3 - <<'EOF'\n" + BODY
    assert materialize_python_heredocs(command, scratch_dir=tmp_path) == (command, None, None)
    assert reject_python_heredoc(command) is not None


def test_trailing_pipeline_and_following_commands_are_preserved(tmp_path):
    command = "cd /tmp && python3 - <<'PY' | tee out.log\n" + BODY + "PY\necho done"
    new, _, _ = materialize_python_heredocs(command, scratch_dir=tmp_path)
    assert new == f"cd /tmp && python3 - < {_expected_path(tmp_path)} | tee out.log\necho done"


def test_dash_heredoc_strips_leading_tabs(tmp_path):
    tabbed = "".join(f"\t{line}\n" for line in BODY.splitlines())
    new, _, _ = materialize_python_heredocs(f"python3 - <<-'EOF'\n{tabbed}\tEOF", scratch_dir=tmp_path)
    assert new == f"python3 - < {_expected_path(tmp_path)}"


def test_python_heredoc_inside_another_heredoc_body_is_data(tmp_path):
    command = "cat > run.sh <<'OUTER'\n" + _heredoc() + "\nOUTER"
    assert materialize_python_heredocs(command, scratch_dir=tmp_path) == (command, None, None)


def test_two_python_heredocs_are_both_materialized(tmp_path):
    other = BODY.replace("total", "grand")
    command = _heredoc() + "\n" + _heredoc(body=other, close="EOF")
    new, _, _ = materialize_python_heredocs(command, scratch_dir=tmp_path)
    assert new == (f"python3 - < {_expected_path(tmp_path)}\n"
                   f"python3 - < {_expected_path(tmp_path, other)}")


def test_reuses_existing_scratch_file(tmp_path):
    materialize_python_heredocs(_heredoc(), scratch_dir=tmp_path)
    path = _expected_path(tmp_path)
    mtime = path.stat().st_mtime_ns
    materialize_python_heredocs(_heredoc(), scratch_dir=tmp_path)
    assert path.stat().st_mtime_ns == mtime


# --- terminal_tool wiring ------------------------------------------------------------------


@pytest.fixture
def local_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setenv("TERMINAL_ENV", "local")
    return tmp_path / ".hermes"


def test_terminal_tool_runs_materialized_heredoc_and_reports_it(local_home, monkeypatch):
    # The local backend's session init cannot run under this suite's real-home tripwire on macOS
    # (pre-existing: tests/tools/test_terminal_truncation_spill.py fails the same way), so stub
    # the executor and check what reaches it; the live run is covered by the smoke script.
    import tools.terminal_tool as tt
    calls = []

    def fake_impl(command, **kwargs):
        calls.append((command, kwargs["_audit_command"]))
        return json.dumps({"output": "total 10", "exit_code": 0, "error": None})

    monkeypatch.setattr(tt, "_terminal_tool_impl", fake_impl)
    result = json.loads(tt.terminal_tool(_heredoc(), task_id="t-heredoc-materialize"))
    path = _expected_path(local_home / "cache" / "scratch")
    assert calls == [(f"python3 - < {path}", _heredoc())]
    assert result["output"] == "total 10"
    assert str(path) in result["note"]


def test_existing_note_is_kept(local_home, monkeypatch):
    import tools.terminal_tool as tt
    monkeypatch.setattr(tt, "_terminal_tool_impl",
                        lambda command, **kw: json.dumps({"output": "", "exit_code": 0, "note": "first."}))
    result = json.loads(tt.terminal_tool(_heredoc(), task_id="t-heredoc-note"))
    assert result["note"].startswith("first. The 6-line Python heredoc ran from ")


def test_terminal_tool_compile_error_is_blocked_without_running(local_home):
    from tools.terminal_tool import terminal_tool
    body = "open('ran.txt', 'w').write('x')\nb = 2\ndef broken(:\n    pass\n"
    result = json.loads(terminal_tool(_heredoc(body=body), task_id="t-heredoc-bad"))
    assert result["status"] == "blocked"
    assert "line 3" in result["error"]


def test_materialized_body_stays_visible_to_the_dangerous_scan(local_home, monkeypatch):
    import tools.terminal_tool as tt
    seen = []

    def fake_guards(command, env_type, config, *, force):
        seen.append(command)
        raise tt._Rejected(tt._error_json("denied for test", status="blocked"))

    monkeypatch.setattr(tt, "_run_approval_guards", fake_guards)
    command = _heredoc()
    json.loads(tt.terminal_tool(command, task_id="t-heredoc-audit"))
    assert seen == [command]


def test_remote_backend_is_not_rewritten(monkeypatch, tmp_path):
    import tools.terminal_tool as tt
    monkeypatch.setattr(tt, "_get_env_config", lambda: {"env_type": "docker"})
    fix = tt._autocorrect_terminal_call(_heredoc(), None, False)
    assert fix.command == _heredoc() and not fix.notes
