"""Signal-driven stops under launchd must fit the live ``ExitTimeOut``.

launchd's per-user (gui) domain clamps ``ExitTimeOut`` (measured 60s on
macOS 26: plist 215 -> live 60). A gateway configured with a longer
``restart_drain_timeout`` drains past that budget and is SIGKILLed mid
SQLite teardown — the unclean-exit half of the state.db corruption class.
The gateway therefore reads the live value at boot and caps only the
signal-driven stop drain (in-band SIGUSR1 restarts and --replace
takeovers are not launchd-timed and keep the configured drain).
"""

from __future__ import annotations

import asyncio
import signal
from types import SimpleNamespace

import pytest


@pytest.fixture(autouse=True)
def _isolate_checkout_bootstrap(monkeypatch):
    """Keep bootstrap's unrelated recovery and PM probes out of the real home.

    These tests exercise gateway shutdown, not interrupted-update recovery. A linked
    worktree resolves its .git pointer back into the production checkout, which the
    real-home I/O guard correctly rejects before any shutdown assertion can run.
    The test interpreter already provides the dependencies; PM activation is likewise
    outside the behavior under test.
    """
    from hermes_cli import _early_recovery as recovery
    from pm import environments

    monkeypatch.setattr(recovery, "restore_interrupted_pull", lambda _root: False)
    monkeypatch.setattr(environments, "activate_dependencies", lambda _root: None)


from gateway.restart import (
    LAUNCHD_LABEL_ENV,
    LAUNCHD_STOP_CLEANUP_RESERVE_S,
    effective_stop_drain_timeout,
    effective_stop_watchdog_delay,
    is_gateway_supervisor_process,
    launchd_service_label,
    read_launchd_exit_timeout_s,
    resolve_launchd_capped_drain,
)
from gateway.shutdown_watchdog import resolve_shutdown_watchdog_delay

_CAPPED = 60.0 - LAUNCHD_STOP_CLEANUP_RESERVE_S


def test_capped_drain_fits_inside_launchd_budget_minus_reserve():
    # The incident shape: configured 180s, launchd clamps to 60s.
    assert resolve_launchd_capped_drain(180.0, 60.0) == _CAPPED
    # Never extends a short drain; no launchd budget leaves the configured drain alone.
    assert resolve_launchd_capped_drain(20.0, 60.0) == 20.0
    assert resolve_launchd_capped_drain(180.0, None) == 180.0


def _direct(label):
    """launchd's own job process: the label sits in XPC_SERVICE_NAME."""
    return {"XPC_SERVICE_NAME": label}


def _grandchild(label):
    """Under the generated plist the gateway is a grandchild of the stderr-timestamp wrapper: launchd
    stamps XPC_SERVICE_NAME only on the wrapper, the grandchild reads "0" and finds the job label only
    in the wrapper's HERMES_LAUNCHD_LABEL re-export."""
    return {"XPC_SERVICE_NAME": "0", LAUNCHD_LABEL_ENV: label}


@pytest.mark.parametrize(
    "platform, environ, expected",
    [
        ("darwin", _direct("ai.hermes.gateway"), _CAPPED),
        ("darwin", _grandchild("ai.hermes.gateway"), _CAPPED),
        # App-coalition label (IDE integrated terminal) is not our job: no budget, drain unchanged —
        # whichever variable carries it.
        ("darwin", _direct("application.com.example.ide.123"), 180.0),
        ("darwin", _grandchild("application.com.example.ide.123"), 180.0),
        # No label at all (foreground start, or a wrapper older than the forward) is not launchd-owned.
        ("darwin", {"XPC_SERVICE_NAME": "0"}, 180.0),
        # launchd is darwin-only (same predicate as control_socket): a leaked label elsewhere is ignored.
        ("linux", _direct("ai.hermes.gateway"), 180.0),
        ("linux", _grandchild("ai.hermes.gateway"), 180.0),
    ],
    ids=["darwin-direct", "darwin-grandchild", "darwin-direct-app", "darwin-grandchild-app",
         "darwin-unlabelled", "linux-direct", "linux-grandchild"],
)
def test_launchd_reader_yields_a_budget_only_for_hermes_jobs(platform, environ, expected):
    """End to end from the process environment to the stop drain: the reader sizes the drain to the
    live ExitTimeOut only for an ``ai.hermes`` job on darwin, seen directly or through the wrapper's
    re-export. Platform is data, not the host (the launchctl call is faked)."""
    fake_run = lambda *a, **k: SimpleNamespace(returncode=0, stdout="exit timeout = 60\n")
    budget = read_launchd_exit_timeout_s(environ=environ, uid=501, run=fake_run, platform=platform)
    assert resolve_launchd_capped_drain(180.0, budget) == expected


def test_forwarded_label_marks_grandchild_supervised_for_every_reader():
    """One seam: the restart route and the control-socket declaration see the same launchd identity
    the drain cap does, so a grandchild is not 'manual' to one reader and 'launchd' to another."""
    grandchild_env = _grandchild("ai.hermes.gateway")
    assert launchd_service_label(grandchild_env, platform="darwin") == "ai.hermes.gateway"
    assert is_gateway_supervisor_process(grandchild_env) is True
    assert is_gateway_supervisor_process({"XPC_SERVICE_NAME": "0"}) is False
    assert is_gateway_supervisor_process(_grandchild("application.com.x.1")) is False


def _runner(*, drain: float, launchd: float | None, by_signal: bool):
    return SimpleNamespace(
        _restart_drain_timeout=drain, _launchd_exit_timeout_s=launchd, _stop_requested_by_signal=by_signal,
    )


def test_effective_drain_capped_only_for_signal_stops_under_launchd():
    signal_stop = _runner(drain=180.0, launchd=60.0, by_signal=True)
    assert effective_stop_drain_timeout(signal_stop) == 50.0
    # In-band restart (SIGUSR1 → after-turn → stop()) is not launchd-timed.
    assert effective_stop_drain_timeout(_runner(drain=180.0, launchd=60.0, by_signal=False)) == 180.0
    # Not launchd-owned (systemd, s6, foreground): configured drain stands.
    assert effective_stop_drain_timeout(_runner(drain=180.0, launchd=None, by_signal=True)) == 180.0
    # The thread watchdog (drain + grace) must also fire before launchd's SIGKILL.
    leash = resolve_shutdown_watchdog_delay(effective_stop_drain_timeout(signal_stop))
    assert effective_stop_watchdog_delay(signal_stop, leash) < 60.0 < leash


def test_boolean_launchd_budget_is_not_a_one_second_deadline():
    signal_stop = _runner(drain=180.0, launchd=True, by_signal=True)
    leash = resolve_shutdown_watchdog_delay(effective_stop_drain_timeout(signal_stop))
    assert effective_stop_drain_timeout(signal_stop) == 180.0
    assert effective_stop_watchdog_delay(signal_stop, leash) == leash


@pytest.mark.parametrize("takeover", [False, True])
def test_sigterm_handler_marks_stop_as_signal_driven_unless_planned_takeover(monkeypatch, takeover):
    import gateway.run as run_mod
    import gateway.shutdown_forensics as forensics
    from gateway import status

    monkeypatch.setattr(status, "consume_takeover_marker_for_self", lambda: takeover)
    monkeypatch.setattr(status, "consume_planned_stop_marker_for_self", lambda: False)
    monkeypatch.setattr(forensics, "snapshot_shutdown_context", lambda *a, **k: None)
    monkeypatch.setattr(run_mod.asyncio, "create_task", lambda coro: coro.close())
    runner = _runner(drain=180.0, launchd=60.0, by_signal=False)
    runner.stop = lambda: asyncio.sleep(0)
    run_mod._start_gateway_make_shutdown_signal_handler(runner, [False])(signal.SIGTERM)
    assert runner._stop_requested_by_signal is (not takeover)
    assert effective_stop_drain_timeout(runner) == (180.0 if takeover else 50.0)


async def _drain_budget_through_stop_impl(monkeypatch, runner, *, pre_drain_s: float) -> float:
    """Run ``_stop_impl`` with ``pre_drain_s`` spent in the pre-drain teardown; return the drain budget
    it hands ``_stop_drain_active_work``."""
    import time
    from gateway import run_runtime
    from gateway.run import GatewayRunner

    seen = {}

    async def _begin(self, ctx):
        ctx.started_at = time.monotonic() - pre_drain_s

    async def _drain(self, timeout, ctx):
        seen["drain"] = timeout

    async def _noop_async(*_a, **_k):
        return None

    monkeypatch.setattr(GatewayRunner, "_stop_begin_teardown", _begin)
    monkeypatch.setattr(GatewayRunner, "_stop_drain_active_work", _drain)
    for name in ("_stop_interrupt_remaining_work", "_stop_finalize_agents_and_adapters",
                 "_stop_release_runtime_state", "_stop_persist_exit_state"):
        monkeypatch.setattr(GatewayRunner, name, _noop_async)
    monkeypatch.setattr(GatewayRunner, "_stop_quiesce_and_close_session_dbs", lambda *_a, **_k: None)
    monkeypatch.setattr(GatewayRunner, "_shutdown_interrupt_reason", lambda self: "shutdown")
    monkeypatch.setattr(run_runtime, "settle_gateway_runtime", _noop_async)
    runner._shutdown_event = None
    await GatewayRunner._stop_impl(runner)
    return seen["drain"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "by_signal, launchd, pre_drain_s, expected",
    [
        # Production 2026-12-11 10:03: pre-drain took 4.75s, the 50s drain ended at +54.8s.
        (True, 60.0, 4.0, 46.0),
        (True, 60.0, 55.0, 0.0),
        # Controls: stops launchd does not time keep the configured drain.
        (False, 60.0, 4.0, 180.0),
        (True, None, 4.0, 180.0),
    ],
    ids=["launchd-4s-spent", "launchd-budget-gone", "in-band-control", "no-launchd-control"],
)
async def test_stop_drain_gives_back_time_spent_before_the_drain(monkeypatch, by_signal, launchd,
                                                                 pre_drain_s, expected):
    """launchd's clock starts at SIGTERM, not at the drain: the drain must still end
    ``LAUNCHD_STOP_CLEANUP_RESERVE_S`` before ``ExitTimeOut`` after the pre-drain teardown."""
    runner = _runner(drain=180.0, launchd=launchd, by_signal=by_signal)
    drain = await _drain_budget_through_stop_impl(monkeypatch, runner, pre_drain_s=pre_drain_s)
    assert drain == pytest.approx(expected, abs=0.5)


def _interrupt_phase_runner(monkeypatch, *, launchd, by_signal):
    from unittest.mock import MagicMock
    from tests.gateway.restart_test_helpers import make_restart_runner
    import terminal_backends.process_registry as _pr

    monkeypatch.setattr(_pr.process_registry, "kill_all", lambda *a, **k: 0)
    monkeypatch.setattr("cron.scheduler.mark_running_jobs_interrupted", lambda *a, **k: [])
    monkeypatch.setattr("agent.subagents.background.interrupt_all", lambda *a, **k: 0)
    monkeypatch.setattr("terminal_backends.lifecycle.cleanup_all_environments", lambda: None)
    monkeypatch.setattr("browser.session_lifecycle.cleanup_all_browsers", lambda: None)
    runner, _adapter = make_restart_runner()
    runner._launchd_exit_timeout_s = launchd
    runner._stop_requested_by_signal = by_signal
    runner._interrupt_running_agents = MagicMock()
    return runner


def _stop_ctx(elapsed_s: float):
    import time
    from gateway.run_shutdown import GatewayShutdownMixin
    ctx = GatewayShutdownMixin._StopContext(deferred_count=lambda: 0)
    ctx.started_at = time.monotonic() - elapsed_s
    return ctx


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "by_signal, launchd, elapsed_s, expected",
    [
        # Leash = 60 - 2s dump margin; 3s kept for the teardown tail -> the wait ends by +55s.
        (True, 60.0, 54.0, 1.0),
        (True, 60.0, 59.0, 0.0),
        # Controls: early enough, not launchd-timed, or not launchd-owned -> the fixed 5s grace.
        (True, 60.0, 40.0, 5.0),
        (False, 60.0, 59.0, 5.0),
        (True, None, 59.0, 5.0),
    ],
    ids=["launchd-late", "launchd-past-leash", "launchd-early-control", "in-band-control",
         "no-launchd-control"],
)
async def test_post_interrupt_unwind_wait_fits_the_remaining_launchd_leash(
        monkeypatch, caplog, by_signal, launchd, elapsed_s, expected):
    """Production 2026-12-11 10:04: the drain timed out at +54.8s, then 'allowing 5.0s for interrupted
    agents to unwind' ran into the 58s watchdog, which fired and os._exit(1)'d mid-teardown."""
    import logging
    import re
    runner = _interrupt_phase_runner(monkeypatch, launchd=launchd, by_signal=by_signal)
    with caplog.at_level(logging.INFO):
        await runner._stop_interrupt_remaining_work(_stop_ctx(elapsed_s))
    allowed = [float(m.group(1)) for r in caplog.records
               if (m := re.search(r"allowing ([0-9.]+)s for interrupted agents", r.getMessage()))]
    assert allowed and allowed[0] == pytest.approx(expected, abs=0.1)


@pytest.mark.asyncio
async def test_post_interrupt_unwind_wait_stops_at_the_launchd_leash(monkeypatch):
    """A drain that timed out late under launchd must not spend the fixed 5s unwind grace on an agent
    that never unwinds: with 56s gone the wait is skipped and the teardown tail proceeds."""
    import time
    from unittest.mock import MagicMock
    runner = _interrupt_phase_runner(monkeypatch, launchd=60.0, by_signal=True)
    runner._running_agents["agent:main:telegram:dm:1"] = MagicMock()  # never unwinds

    t0 = time.monotonic()
    await runner._stop_interrupt_remaining_work(_stop_ctx(56.0))
    assert time.monotonic() - t0 < 2.0


# --- Review residual: the whole signal-driven stop must end inside the launchd leash -------------
# The drain and unwind-grace caps alone leave the post-grace teardown unbounded. Measured tails
# (~/.hermes/logs/gateway.log.1): 2026-10-19 15:23 notices +50.87s -> adapters disconnected +57.02s
# (11 sequential disconnects, 6.15s); 2026-11-18 17:01 adapters +21.93s -> final-cleanup tool kill
# +52.74s (30.8s); every logged stop then spends a flat 5.0s in the post-stop MCP shutdown.
_LEASH_S = 58.0  # ExitTimeOut 60 - LAUNCHD_WATCHDOG_DUMP_MARGIN_S: the shutdown watchdog fires here
_MEASURED_ADAPTER_TEARDOWN = (  # (profile, platform, seconds) in teardown order, 2026-10-19 15:23
    (None, "telegram", 0.55), ("cedar", "slack", 0.00), ("cedar", "telegram", 0.52),
    ("heath", "slack", 0.00), ("heath", "telegram", 3.52), ("icculus", "slack", 0.00),
    ("icculus", "telegram", 0.51), ("nova2", "telegram", 0.54), ("nova2", "slack", 0.00),
    ("pippin", "slack", 0.00), ("pippin", "telegram", 0.51),
)


class _TimedAdapter:
    """Adapter double whose disconnect takes a measured production duration."""

    def __init__(self, seconds: float, disconnected: list, name: str):
        self.seconds, self.disconnected, self.name = seconds, disconnected, name

    async def cancel_background_tasks(self):
        return None

    async def disconnect(self):
        await asyncio.sleep(self.seconds)  # health: allow HX013 -- the measured disconnect time IS the behaviour
        self.disconnected.append(self.name)


def _install_adapters(runner, teardown) -> list:
    from gateway.config import Platform
    disconnected: list = []
    runner.adapters, runner._profile_adapters = {}, {}
    for profile, platform, seconds in teardown:
        adapter = _TimedAdapter(seconds, disconnected, f"{profile or 'default'}:{platform}")
        target = runner.adapters if profile is None else runner._profile_adapters.setdefault(profile, {})
        target[Platform(platform)] = adapter
    return disconnected


def _full_stop_runner(monkeypatch, *, launchd, by_signal, live_agent: bool):
    from unittest.mock import MagicMock
    from gateway.run import GatewayRunner
    runner = _interrupt_phase_runner(monkeypatch, launchd=launchd, by_signal=by_signal)
    runner._restart_drain_timeout = 0.01
    runner._update_runtime_status = MagicMock()
    # The restart-path unwind grace (5s): an interrupted agent that never unwinds spends all of it.
    monkeypatch.setattr(GatewayRunner, "_post_interrupt_grace_timeout", lambda self: 5.0)
    if live_agent:
        runner._running_agents["agent:main:telegram:dm:1"] = MagicMock()
    return runner


async def _run_stop_already_spent(monkeypatch, runner, *, spent_s: float):
    """``runner.stop()`` as if ``spent_s`` of launchd's budget had gone before the drain ended;
    returns the stop context (its clock includes ``spent_s``)."""
    from unittest.mock import patch
    from gateway.run import GatewayRunner
    seen = {}
    original = GatewayRunner._stop_begin_teardown

    async def _begin(self, ctx):
        await original(self, ctx)
        ctx.started_at -= spent_s
        seen["ctx"] = ctx

    monkeypatch.setattr(GatewayRunner, "_stop_begin_teardown", _begin)
    with patch("gateway.status.remove_pid_file"), patch("gateway.status.publish_runtime_status"):
        await runner.stop()
    return seen["ctx"]


def _terminal_state_persisted(runner) -> bool:
    calls = runner._update_runtime_status.call_args_list
    return bool(calls) and calls[-1].args[:1] in (("stopped",), ("running",))


@pytest.mark.asyncio
async def test_signal_stop_with_measured_adapter_teardown_ends_inside_the_launchd_leash(monkeypatch):
    """Review residual: drain timed out late, the unwind grace ran to its cap, then the measured 6.15s
    of sequential adapter disconnects ran past the 58s watchdog. The stop must end inside the leash
    with its exit state persisted, whatever the adapters cost."""
    runner = _full_stop_runner(monkeypatch, launchd=60.0, by_signal=True, live_agent=True)
    _install_adapters(runner, _MEASURED_ADAPTER_TEARDOWN)

    ctx = await _run_stop_already_spent(monkeypatch, runner, spent_s=54.0)

    assert ctx.timed_out
    assert ctx.elapsed() < _LEASH_S, f"stop ended at +{ctx.elapsed():.1f}s, past the {_LEASH_S:.0f}s watchdog"
    assert _terminal_state_persisted(runner)


@pytest.mark.asyncio
@pytest.mark.parametrize("live_agent", [False, True], ids=["final-cleanup-sweep", "post-interrupt-sweep"])
async def test_signal_stop_with_a_slow_tool_kill_ends_inside_the_launchd_leash(monkeypatch, live_agent):
    """Review residual, 2026-11-18 shape: the final-cleanup tool-kill sweep took 30.8s. A blocking
    sweep late in a launchd-timed stop (either sweep) must not carry the stop past the leash."""
    import threading
    import terminal_backends.process_registry as _pr
    runner = _full_stop_runner(monkeypatch, launchd=60.0, by_signal=True, live_agent=live_agent)
    release = threading.Event()
    monkeypatch.setattr(_pr.process_registry, "kill_all", lambda *a, **k: release.wait(8.0) and 0)
    try:
        ctx = await _run_stop_already_spent(monkeypatch, runner, spent_s=54.0)
    finally:
        release.set()

    assert ctx.elapsed() < _LEASH_S, f"stop ended at +{ctx.elapsed():.1f}s, past the {_LEASH_S:.0f}s watchdog"
    assert _terminal_state_persisted(runner)


@pytest.mark.asyncio
async def test_tool_kill_sweeps_still_start_when_the_launchd_budget_is_spent(monkeypatch):
    """Cutting the WAIT must not cancel the SWEEP: past the budget both tool-kill sweeps still run
    (unkilled tool subprocesses outlive the gateway as PPID=1 orphans, #41225/#46778)."""
    import threading
    import terminal_backends.process_registry as _pr
    runner = _full_stop_runner(monkeypatch, launchd=60.0, by_signal=True, live_agent=True)
    sweeps: list = []
    both = threading.Event()

    def _kill_all(*_a, **kwargs):
        sweeps.append(kwargs.get("source"))
        if len(sweeps) == 2:
            both.set()
        return 0

    monkeypatch.setattr(_pr.process_registry, "kill_all", _kill_all)
    await _run_stop_already_spent(monkeypatch, runner, spent_s=56.0)

    assert await asyncio.to_thread(both.wait, 5.0), f"tool-kill sweeps run: {sweeps}"
    assert sweeps == ["gateway_shutdown", "gateway_shutdown"]


@pytest.mark.asyncio
@pytest.mark.parametrize("wedged", ["idle-agent-cleanup", "active-agent-finalize-hooks"])
async def test_signal_stop_with_a_wedged_agent_teardown_ends_inside_the_launchd_leash(monkeypatch, wedged):
    """Agent teardown is bounded per agent, one after another (memory-provider cleanup 30s, plugin
    on_session_finalize hooks 10s): a wedged one late in a launchd-timed stop must not carry the stop
    past the leash."""
    import threading
    from hermes_cli import lifecycle
    from gateway.run import GatewayRunner
    release = threading.Event()
    if wedged == "idle-agent-cleanup":
        runner = _full_stop_runner(monkeypatch, launchd=60.0, by_signal=True, live_agent=False)
        runner._agent_cache_lock = threading.Lock()
        runner._agent_cache = {"agent:main:telegram:dm:2": object()}
        monkeypatch.setattr(GatewayRunner, "_cleanup_agent_resources", lambda self, agent: release.wait(8.0))
    else:
        runner = _full_stop_runner(monkeypatch, launchd=60.0, by_signal=True, live_agent=True)
        monkeypatch.setattr(GatewayRunner, "_cleanup_agent_resources", lambda self, agent: None)
        monkeypatch.setattr(lifecycle, "finalize_session", lambda **_k: release.wait(8.0))
    try:
        ctx = await _run_stop_already_spent(monkeypatch, runner, spent_s=54.0)
    finally:
        release.set()

    assert ctx.elapsed() < _LEASH_S, f"stop ended at +{ctx.elapsed():.1f}s, past the {_LEASH_S:.0f}s watchdog"
    assert _terminal_state_persisted(runner)


@pytest.mark.asyncio
@pytest.mark.parametrize("by_signal, launchd", [(False, 60.0), (True, None)], ids=["in-band", "no-launchd"])
async def test_stop_not_timed_by_launchd_still_disconnects_every_adapter(monkeypatch, by_signal, launchd):
    """Control: only launchd-timed stops are bounded; elsewhere every adapter is still torn down."""
    runner = _full_stop_runner(monkeypatch, launchd=launchd, by_signal=by_signal, live_agent=False)
    teardown = ((None, "telegram", 0.2), ("cedar", "telegram", 0.2), ("heath", "slack", 0.2))
    disconnected = _install_adapters(runner, teardown)

    await _run_stop_already_spent(monkeypatch, runner, spent_s=57.5)

    assert sorted(disconnected) == ["cedar:telegram", "default:telegram", "heath:slack"]


@pytest.mark.asyncio
async def test_post_stop_tail_ends_before_launchd_sigkill(monkeypatch):
    """Every logged stop spends a flat 5.0s in the post-stop MCP shutdown ('did not finish within 5.0s').
    After a stop that ended at +55s that alone reaches launchd's SIGKILL at +60s; the post-stop tail
    must also end inside the leash."""
    import threading
    import gateway.run as run_mod
    from gateway.run_bootstrap import _start_gateway_shutdown_tail

    async def _mcp_hits_its_bound(timeout: float = 5.0, config=None):
        await asyncio.sleep(timeout)  # health: allow HX013 -- MCP shutdown measured to always spend its bound
        return False

    monkeypatch.setattr(run_mod, "_shutdown_mcp_servers_nonblocking", _mcp_hits_its_bound)
    runner = _full_stop_runner(monkeypatch, launchd=60.0, by_signal=True, live_agent=False)
    runner._exit_with_failure, runner._exit_code, runner._exit_reason = False, None, None
    ctx = await _run_stop_already_spent(monkeypatch, runner, spent_s=55.0)
    finished = threading.Thread(target=lambda: None)
    finished.start()
    finished.join()

    await _start_gateway_shutdown_tail(runner, None, threading.Event(), None, None, None,
                                       threading.Event(), finished, [True])

    assert ctx.elapsed() < _LEASH_S + 0.5, f"post-stop tail ended at +{ctx.elapsed():.1f}s (SIGKILL at +60s)"


@pytest.mark.asyncio
async def test_watchdog_snapshot_reports_the_drain_the_stop_actually_used(monkeypatch):
    """The dump's effective_drain_timeout must be the elapsed-aware drain this stop ran (46s after a
    4s pre-drain phase under a 60s ExitTimeOut), not the static 50s cap."""
    import time
    from gateway import run_runtime
    from gateway.run import GatewayRunner
    runner = _interrupt_phase_runner(monkeypatch, launchd=60.0, by_signal=True)
    runner._restart_drain_timeout = 180.0
    seen = {}

    async def _begin(self, ctx):
        ctx.started_at = time.monotonic() - 4.0

    async def _drain(self, timeout, ctx):
        seen["drain"] = timeout
        seen["snapshot"] = GatewayRunner._shutdown_watchdog_snapshot(self, ctx)["effective_drain_timeout"]

    async def _noop_async(*_a, **_k):
        return None

    monkeypatch.setattr(GatewayRunner, "_stop_begin_teardown", _begin)
    monkeypatch.setattr(GatewayRunner, "_stop_drain_active_work", _drain)
    for name in ("_stop_finalize_agents_and_adapters", "_stop_release_runtime_state", "_stop_persist_exit_state"):
        monkeypatch.setattr(GatewayRunner, name, _noop_async)
    monkeypatch.setattr(GatewayRunner, "_stop_quiesce_and_close_session_dbs", lambda *_a, **_k: None)
    monkeypatch.setattr(run_runtime, "settle_gateway_runtime", _noop_async)
    runner._shutdown_event = None
    await GatewayRunner._stop_impl(runner)

    assert seen["snapshot"] == pytest.approx(46.0, abs=0.5)
    assert seen["snapshot"] == pytest.approx(seen["drain"], abs=0.5)


@pytest.mark.asyncio
async def test_stop_clock_starts_at_the_signal_not_after_its_diagnostics(monkeypatch):
    """launchd's ExitTimeOut runs from SIGTERM. The handler's synchronous diagnostics (marker checks,
    forensics snapshot) run before stop() starts, so the stop clock must be anchored at the signal."""
    import time
    import gateway.run as run_mod
    import gateway.shutdown_forensics as forensics
    from gateway import status
    from gateway.run import GatewayRunner

    monkeypatch.setattr(status, "consume_takeover_marker_for_self", lambda: False)
    monkeypatch.setattr(status, "consume_planned_stop_marker_for_self", lambda: False)
    monkeypatch.setattr(forensics, "snapshot_shutdown_context", lambda *a, **k: time.sleep(0.3))  # health: allow HX013 -- slow diagnostics are the behaviour
    runner = _full_stop_runner(monkeypatch, launchd=60.0, by_signal=False, live_agent=False)
    seen, stops = {}, []
    original = GatewayRunner._stop_begin_teardown

    async def _begin(self, ctx):
        await original(self, ctx)
        seen["started_at"] = ctx.started_at

    monkeypatch.setattr(GatewayRunner, "_stop_begin_teardown", _begin)
    with pytest.MonkeyPatch.context() as mp:  # capture the stop the handler schedules
        mp.setattr(run_mod.asyncio, "create_task", stops.append)
        run_mod._start_gateway_make_shutdown_signal_handler(runner, [False])(signal.SIGTERM)
    from unittest.mock import patch
    with patch("gateway.status.remove_pid_file"), patch("gateway.status.publish_runtime_status"):
        await stops[0]

    assert seen["started_at"] == runner._stop_signal_at, "stop clock started after the signal diagnostics"


@pytest.mark.asyncio
@pytest.mark.parametrize("wedged", ["executor", "runtime-status"])
async def test_signal_stop_with_a_wedged_executor_or_status_flush_ends_inside_the_launchd_leash(
        monkeypatch, wedged):
    """Independent review residual: at +56s either legacy two-second wait reaches the +58s watchdog.
    Exercise a real blocked executor worker or inspect the exact late status-flush budget; neither may
    carry a launchd-timed stop past the shared signal-anchored deadline."""
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from gateway import status

    runner = _full_stop_runner(monkeypatch, launchd=60.0, by_signal=True, live_agent=False)
    release = threading.Event()
    flush_timeouts = []
    pool = None
    if wedged == "executor":
        started = threading.Event()
        pool = ThreadPoolExecutor(max_workers=1)
        runner._executor_lock = threading.Lock()
        runner._housekeeping_executor = pool

        def _block_worker():
            started.set()
            return release.wait(8.0)

        blocked = pool.submit(_block_worker)
        assert started.wait(2.0)

        async def _flush_immediately(timeout: float = 2.0):
            return True

        monkeypatch.setattr(status, "flush_runtime_status_async", _flush_immediately)
    else:
        async def _flush_hits_its_bound(timeout: float = 2.0):
            flush_timeouts.append(timeout)
            return False

        monkeypatch.setattr(status, "flush_runtime_status_async", _flush_hits_its_bound)
    try:
        ctx = await _run_stop_already_spent(monkeypatch, runner, spent_s=56.0)
    finally:
        release.set()
        if pool is not None:
            blocked.result(timeout=2.0)
            pool.shutdown(wait=True)

    assert ctx.elapsed() < _LEASH_S, f"{wedged} wait ended at +{ctx.elapsed():.1f}s, past the watchdog"
    assert _terminal_state_persisted(runner)
    if wedged == "runtime-status":
        assert len(flush_timeouts) == 1
        assert 0.0 <= flush_timeouts[0] <= 1.0


@pytest.mark.asyncio
async def test_watchdog_leash_starts_at_the_signal_before_slow_diagnostics(monkeypatch):
    """Independent review residual: synchronous signal diagnostics count against launchd's ExitTimeOut.
    The thread watchdog must receive the leash remaining from _stop_signal_at, not a fresh full leash."""
    import time
    import gateway.run as run_mod
    import gateway.run_shutdown as shutdown_mod
    import gateway.shutdown_forensics as forensics
    from gateway import status

    monkeypatch.setattr(status, "consume_takeover_marker_for_self", lambda: False)
    monkeypatch.setattr(status, "consume_planned_stop_marker_for_self", lambda: False)
    monkeypatch.setattr(forensics, "snapshot_shutdown_context", lambda *a, **k: time.sleep(0.3))  # health: allow HX013 -- slow diagnostics are the behaviour
    runner = _full_stop_runner(monkeypatch, launchd=60.0, by_signal=False, live_agent=False)
    seen, stops = {}, []

    def _capture_watchdog(delay_s, **kwargs):
        seen["delay"] = delay_s
        return kwargs["done_event"]

    monkeypatch.setattr(shutdown_mod, "arm_shutdown_watchdog", _capture_watchdog)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(run_mod.asyncio, "create_task", stops.append)
        run_mod._start_gateway_make_shutdown_signal_handler(runner, [False])(signal.SIGTERM)
    from unittest.mock import patch
    with patch("gateway.status.remove_pid_file"), patch("gateway.status.publish_runtime_status"):
        await stops[0]

    assert 0.0 < seen["delay"] <= _LEASH_S - 0.3


@pytest.mark.asyncio
async def test_watchdog_still_arms_when_the_launchd_leash_is_already_spent(monkeypatch):
    """A spent leash must produce an immediate forensic exit, not disable the watchdog (zero disarms it)."""
    import time
    import gateway.run_shutdown as shutdown_mod

    runner = _full_stop_runner(monkeypatch, launchd=60.0, by_signal=True, live_agent=False)
    runner._stop_signal_at = time.monotonic() - _LEASH_S - 1.0
    seen = {}

    def _capture_watchdog(delay_s, **kwargs):
        seen["delay"] = delay_s
        return kwargs["done_event"]

    monkeypatch.setattr(shutdown_mod, "arm_shutdown_watchdog", _capture_watchdog)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    from unittest.mock import patch
    with patch("gateway.status.remove_pid_file"), patch("gateway.status.publish_runtime_status"):
        await runner.stop()

    assert seen["delay"] == 0.001


@pytest.mark.asyncio
@pytest.mark.parametrize("by_signal, launchd", [(False, 60.0), (True, None)], ids=["takeover", "no-launchd"])
async def test_non_launchd_stop_keeps_its_full_watchdog_leash(monkeypatch, by_signal, launchd):
    """Signal timestamps do not shorten a watchdog for stops whose teardown has no launchd deadline."""
    import time
    import gateway.run_shutdown as shutdown_mod

    runner = _full_stop_runner(monkeypatch, launchd=launchd, by_signal=by_signal, live_agent=False)
    runner._stop_signal_at = time.monotonic() - _LEASH_S - 1.0
    seen = {}

    def _capture_watchdog(delay_s, **kwargs):
        seen["delay"] = delay_s
        return kwargs["done_event"]

    monkeypatch.setattr(shutdown_mod, "arm_shutdown_watchdog", _capture_watchdog)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    from unittest.mock import patch
    with patch("gateway.status.remove_pid_file"), patch("gateway.status.publish_runtime_status"):
        await runner.stop()

    assert seen["delay"] == resolve_shutdown_watchdog_delay(runner._restart_drain_timeout)


def test_late_executor_and_ledger_waits_keep_only_their_explicit_tail_reserves(monkeypatch):
    """The teardown tail is already inside the 3s reserve; do not subtract that reserve a second time."""
    import time
    from gateway.run import GatewayRunner

    runner = _full_stop_runner(monkeypatch, launchd=60.0, by_signal=True, live_agent=False)
    runner._launchd_stop_deadline = time.monotonic() + 1.75
    seen = {}

    def _executor_quiesced(self, drain_timeout):
        seen["executor"] = drain_timeout
        return 0

    def _ledger_quiesced(budget):
        seen["ledger"] = budget
        return 0

    monkeypatch.setattr(GatewayRunner, "_shutdown_executor", _executor_quiesced)
    monkeypatch.setattr(GatewayRunner, "_delegation_ledger_ops_live", _ledger_quiesced)

    GatewayRunner._stop_quiesce_and_close_session_dbs(runner, 0.01, _stop_ctx(56.25))

    assert 0.0 < seen["executor"] <= 0.8
    assert 0.0 < seen["ledger"] <= 1.3


def test_non_launchd_executor_quiesce_timeout_is_never_negative(monkeypatch):
    from gateway.run import GatewayRunner

    runner = _full_stop_runner(monkeypatch, launchd=None, by_signal=False, live_agent=False)
    seen = {}

    def _executor_quiesced(self, drain_timeout):
        seen["executor"] = drain_timeout
        return 0

    monkeypatch.setattr(GatewayRunner, "_shutdown_executor", _executor_quiesced)
    monkeypatch.setattr(GatewayRunner, "_delegation_ledger_ops_live", lambda _budget: 0)

    GatewayRunner._stop_quiesce_and_close_session_dbs(runner, 0.01, _stop_ctx(120.0))

    assert seen["executor"] == 0.0


@pytest.mark.asyncio
async def test_outer_cancellation_cancels_and_detaches_budgeted_awaitable(monkeypatch):
    """Cancelling the bounded outer wait must not leave its inner task running without a result observer."""
    import time
    from agent import async_utils
    from gateway.stop_budget import await_within_stop_budget

    runner = SimpleNamespace(_launchd_stop_deadline=time.monotonic() + 60.0)
    started = asyncio.Event()
    detached = []
    inner_task = None

    async def _inner():
        nonlocal inner_task
        inner_task = asyncio.current_task()
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(async_utils, "consume_detached_task_result", detached.append)
    outer = asyncio.create_task(await_within_stop_budget(runner, _inner(), "outer-cancellation"))
    await asyncio.wait_for(started.wait(), timeout=1.0)
    outer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await outer

    try:
        for _ in range(3):
            await asyncio.sleep(0)
        assert inner_task is not None
        assert inner_task.cancelled()
        assert detached == [inner_task]
    finally:
        if inner_task is not None and not inner_task.done():
            inner_task.cancel()
            await asyncio.gather(inner_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_cleanup_timeout_warning_uses_clamped_budget(caplog):
    import logging
    import time
    from gateway.run import GatewayRunner

    async def _wedged(*_args):
        await asyncio.Event().wait()

    runner = SimpleNamespace(
        _CLEANUP_TIMEOUT_S=30.0,
        _launchd_stop_deadline=time.monotonic() - 1.0,
        _run_housekeeping_in_executor=_wedged,
        _run_release_in_profile_scope=lambda *_args: None,
        _cleanup_agent_resources=lambda _agent: None,
    )
    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        await GatewayRunner._cleanup_agent_resources_off_loop(runner, object(), context="shutdown")

    assert any("Agent resource cleanup (shutdown) exceeded 0.0s" in record.getMessage()
               for record in caplog.records)


@pytest.mark.asyncio
async def test_finalize_timeout_warning_uses_clamped_budget(caplog):
    import logging
    import time
    from gateway.run import GatewayRunner

    async def _wedged(*_args):
        await asyncio.Event().wait()

    runner = SimpleNamespace(
        _FINALIZE_TIMEOUT_S=10.0,
        _launchd_stop_deadline=time.monotonic() - 1.0,
        _run_housekeeping_in_executor=_wedged,
        _run_release_in_profile_scope=lambda *_args: None,
    )
    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        messages = await GatewayRunner._finalize_session_off_loop(
            runner, session_id="s-clamped", platform="gateway", reason="shutdown",
        )

    assert messages == []
    assert any("Session finalize hooks (s-clamped, reason=shutdown) exceeded 0.0s" in record.getMessage()
               for record in caplog.records)


@pytest.mark.asyncio
async def test_cron_timeout_warning_uses_clamped_budget(monkeypatch, caplog):
    import logging
    import threading
    import time
    import gateway.restart as restart_mod
    import gateway.run as run_mod
    from gateway.run_bootstrap import _start_gateway_shutdown_tail

    timeouts = []

    async def _await_exit(_thread, timeout):
        timeouts.append(timeout)
        return len(timeouts) > 1

    async def _noop_async(*_args, **_kwargs):
        return False

    monkeypatch.setattr(run_mod, "_await_thread_exit", _await_exit)
    monkeypatch.setattr(run_mod, "_shutdown_mcp_servers_nonblocking", _noop_async)
    monkeypatch.setattr(run_mod, "_best_effort", lambda _fn: None)
    monkeypatch.setattr(run_mod, "_stop_cron_provider", lambda _provider: None)
    monkeypatch.setattr(restart_mod, "_resolve_gateway_exit_verdict", lambda _runner, _signalled: True)
    runner = SimpleNamespace(_launchd_stop_deadline=time.monotonic() - 1.0)
    finished = threading.Thread(target=lambda: None)
    finished.start()
    finished.join()

    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        result = await _start_gateway_shutdown_tail(
            runner, None, threading.Event(), None, None, None,
            threading.Event(), finished, [True],
        )

    assert result is True
    assert timeouts[0] == 0.0
    assert any("Cron ticker did not exit within 0s of shutdown" in record.getMessage()
               for record in caplog.records)
