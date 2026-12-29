"""One deadline for every wait of a launchd-timed stop.

launchd SIGKILLs a job ``ExitTimeOut`` seconds after SIGTERM and the shutdown watchdog fires
``LAUNCHD_WATCHDOG_DUMP_MARGIN_S`` before that. Capping the drain and the unwind grace is not
enough: the waits after them are each bounded only by their own timeouts, which add up past the
leash (measured in gateway.log: 6.2-22s of sequential adapter disconnects, a 30.8s final tool-kill
sweep, a flat 5s post-stop MCP shutdown). A fixed reserve can only move that overflow. Instead
``_stop_impl`` records the stop's deadline on the runner and each of those waits is clamped to
what is left of it: once it is spent the remaining waits get zero and the stop runs only its
non-blocking steps. Stops launchd does not time (in-band restarts, takeovers, systemd, foreground)
record no deadline, and every helper here returns their own timeout unchanged.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import threading
import time
from typing import Any, Awaitable, Callable, Optional, TypeVar, overload

from gateway.restart import LAUNCHD_STOP_TAIL_RESERVE_S, LAUNCHD_WATCHDOG_DUMP_MARGIN_S

logger = logging.getLogger("gateway.run")

T = TypeVar("T")


def _monotonic_stamp(value: object) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def stop_clock_start(runner: object) -> float:
    """When the stop's clock started: the SIGTERM the handler stamped (``_stop_signal_at``), so the
    handler's synchronous diagnostics count against launchd's budget; otherwise now."""
    now = time.monotonic()
    signalled = _monotonic_stamp(getattr(runner, "_stop_signal_at", None))
    return now if signalled is None else min(now, signalled)


def launchd_stop_deadline(runner: object, started_at: float) -> Optional[float]:
    """Monotonic instant by which a launchd-timed stop that began at ``started_at`` (SIGTERM)
    must be done: ``ExitTimeOut - LAUNCHD_WATCHDOG_DUMP_MARGIN_S`` later, the watchdog leash.
    ``None`` when launchd does not time this stop."""
    if not getattr(runner, "_stop_requested_by_signal", False):
        return None
    budget = getattr(runner, "_launchd_exit_timeout_s", None)
    if not isinstance(budget, (int, float)) or isinstance(budget, bool) or budget <= 0:
        return None
    return started_at + float(budget) - LAUNCHD_WATCHDOG_DUMP_MARGIN_S


@overload
def stop_wait_budget(runner: object, timeout: float, *, reserve: float = ...) -> float: ...
@overload
def stop_wait_budget(runner: object, timeout: None, *, reserve: float = ...) -> Optional[float]: ...
def stop_wait_budget(runner: object, timeout: Optional[float], *,
                     reserve: float = LAUNCHD_STOP_TAIL_RESERVE_S) -> Optional[float]:
    """``timeout`` clamped to the stop deadline minus ``reserve`` (never negative).

    In-stop waits keep ``LAUNCHD_STOP_TAIL_RESERVE_S`` for the stop's non-blocking tail (SessionDB
    close, exit markers, the 2s-bounded status flush); post-stop waits pass ``reserve=0``. Without
    a recorded deadline ``timeout`` is returned unchanged (``None`` = unbounded)."""
    deadline = _monotonic_stamp(getattr(runner, "_launchd_stop_deadline", None))
    if deadline is None:
        return timeout
    left = max(0.0, deadline - reserve - time.monotonic())
    return left if timeout is None else max(0.0, min(timeout, left))


async def await_within_stop_budget(runner: object, awaitable: Awaitable[T], phase: str, *,
                                   default: Any = None) -> Any:
    """Await ``awaitable`` within the stop budget; past it, cancel-and-detach it and return ``default``.

    The phase always gets its first step (a kill sweep still starts its daemon thread with no budget
    left). Not ``asyncio.wait_for``: that waits for the cancelled child, so a phase that swallows
    ``CancelledError`` would hold the stop past the budget anyway."""
    budget = stop_wait_budget(runner, None)
    if budget is None:
        return await awaitable
    from agent.async_utils import consume_detached_task_result
    task = asyncio.ensure_future(awaitable)
    try:
        done, _pending = await asyncio.wait({task}, timeout=budget)
        if task in done:
            return task.result()
        task.cancel()
        logger.warning("Shutdown phase: %s cut after %.1fs to end inside launchd's exit timeout", phase, budget)
        return default
    finally:
        if not task.done():
            task.cancel()
        task.add_done_callback(consume_detached_task_result)


async def run_in_daemon_thread(fn: Callable[..., T], *args: Any) -> T:
    """``asyncio.to_thread`` on a daemon thread: an await cut by the stop budget leaves a worker
    that can never hold the process exit (the loop's default executor is joined at exit)."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future = loop.create_future()
    context = contextvars.copy_context()

    def _settle(result: Any, error: Optional[BaseException]) -> None:
        if future.done():
            return
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)

    def _run() -> None:
        try:
            result, error = context.run(fn, *args), None
        except BaseException as exc:  # health: allow BLE001 -- re-raised on the awaiting loop
            result, error = None, exc
        try:
            loop.call_soon_threadsafe(_settle, result, error)
        except RuntimeError:  # loop already closed: nobody is waiting any more
            pass

    # health: allow HX012 -- shutdown sweep runs in the caller's copied context, no profile I/O of its own
    threading.Thread(target=_run, daemon=True, name="gateway-stop-sweep").start()
    return await future
