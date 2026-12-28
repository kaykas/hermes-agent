"""``hermes cron list --json/--limit`` and the valid-flags error on ``hermes cron edit``."""

import argparse
import json
from argparse import Namespace

import pytest

from cron.jobs import create_job, load_jobs, pause_job, save_jobs
from hermes_cli.cron import cron_command
from hermes_cli.subcommands.cron import build_cron_parser


@pytest.fixture()
def tmp_cron_dir(tmp_path, monkeypatch):
    monkeypatch.setattr("cron.jobs.CRON_DIR", tmp_path / "cron")
    monkeypatch.setattr("cron.jobs.JOBS_FILE", tmp_path / "cron" / "jobs.json")
    monkeypatch.setattr("cron.jobs.OUTPUT_DIR", tmp_path / "cron" / "output")
    return tmp_path


def _parser():
    parser = argparse.ArgumentParser(prog="hermes")
    build_cron_parser(parser.add_subparsers(dest="command"), cmd_cron=cron_command)
    return parser


def _seed():
    first = create_job(prompt="Nightly brief", schedule="every 1h", deliver="local", name="brief")
    second = create_job(prompt="Weekly digest", schedule="0 9 * * 1", name="digest")
    third = create_job(prompt="Paused one", schedule="every 2h", name="paused-one")
    pause_job(third["id"])
    jobs = load_jobs()
    jobs[0]["last_status"] = "ok"
    jobs[0]["last_run_at"] = "2026-12-01T07:00:00-08:00"
    save_jobs(jobs)
    return first, second, third


def test_list_parser_accepts_json_and_limit():
    ns = _parser().parse_args(["cron", "list", "--json", "--limit", "2"])
    assert ns.json is True and ns.limit == 2
    ns = _parser().parse_args(["cron", "list"])
    assert ns.json is False and ns.limit is None


@pytest.mark.parametrize("bad", ["0", "-1", "two"])
def test_list_limit_must_be_positive(bad, capsys):
    with pytest.raises(SystemExit):
        _parser().parse_args(["cron", "list", "--limit", bad])
    assert "positive integer" in capsys.readouterr().err


def test_list_json_emits_job_records(tmp_cron_dir, capsys):
    first, second, third = _seed()
    rc = cron_command(Namespace(cron_command="list", all=False, json=True, limit=None))
    out = capsys.readouterr().out
    data = json.loads(out)
    assert rc == 0
    assert [job["id"] for job in data] == [first["id"], second["id"], third["id"]]
    record = data[0]
    assert set(record) == {"id", "name", "enabled", "state", "schedule", "next_run_at", "last_run_at",
                           "last_status", "deliver", "profile"}
    assert record["name"] == "brief" and record["enabled"] is True
    assert record["last_status"] == "ok" and record["last_run_at"] == "2026-12-01T07:00:00-08:00"
    assert record["schedule"] and record["next_run_at"]
    assert data[2]["state"] == "paused" and data[2]["enabled"] is False
    assert isinstance(record["profile"], str) and record["profile"]


def test_list_limit_text_and_json(tmp_cron_dir, capsys):
    first, second, _ = _seed()
    cron_command(Namespace(cron_command="list", all=False, json=True, limit=2))
    assert [job["id"] for job in json.loads(capsys.readouterr().out)] == [first["id"], second["id"]]
    cron_command(Namespace(cron_command="list", all=False, json=False, limit=1))
    out = capsys.readouterr().out
    assert first["id"] in out and second["id"] not in out
    assert "Showing 1 of 3 jobs" in out


def test_list_json_empty_store_is_an_empty_array(tmp_cron_dir, capsys):
    cron_command(Namespace(cron_command="list", all=False, json=True, limit=None))
    assert json.loads(capsys.readouterr().out) == []


def test_list_json_through_the_parser(tmp_cron_dir, capsys):
    _seed()
    args = _parser().parse_args(["cron", "list", "--json", "--limit", "1"])
    cron_command(args)
    assert len(json.loads(capsys.readouterr().out)) == 1


def test_edit_unknown_flag_lists_the_valid_flags(capsys):
    with pytest.raises(SystemExit) as exc:
        _parser().parse_args(["cron", "edit", "abc123", "--json"])
    err = capsys.readouterr().err
    assert exc.value.code == 2
    assert "unrecognized arguments: --json" in err
    assert "Valid flags for `hermes cron edit`:" in err
    for flag in ("--schedule", "--prompt", "--deliver", "--skill", "--model"):
        assert flag in err


def test_list_unknown_flag_lists_the_valid_flags(capsys):
    with pytest.raises(SystemExit):
        _parser().parse_args(["cron", "list", "--format", "json"])
    err = capsys.readouterr().err
    assert "Valid flags for `hermes cron list`: --all, --help, --json, --limit" in err


def test_edit_still_parses_valid_flags():
    ns = _parser().parse_args(["cron", "edit", "abc123", "--schedule", "every 2h", "--no-agent"])
    assert ns.job_id == "abc123" and ns.schedule == "every 2h" and ns.no_agent is True
