"""Abstract base class for OpenGAMS solver backends."""

from __future__ import annotations

import _thread
import atexit
import os
import time
from abc import ABC, abstractmethod
from contextlib import suppress
from dataclasses import replace
from queue import Empty, SimpleQueue
from typing import Any, Callable, Optional

from opengams.ir import OptimizationProblem, ProblemType, SolveResult


class SolverBackend(ABC):
    name: str = "base"
    description: str = ""
    supported_types: tuple[ProblemType, ...] = ()
    # Types whose solutions this backend already accepts by ``complementarity_failures`` alone
    certifies: tuple[ProblemType, ...] = ()
    is_builtin: bool = True

    def is_available(self) -> bool:
        return True

    def supports(self, ptype: ProblemType) -> bool:
        return ptype in self.supported_types

    @abstractmethod
    def solve(self, problem: OptimizationProblem) -> SolveResult:
        """Solve an OptimizationProblem and return a SolveResult."""


# What stops each compiled solver that works now
running: set[Callable[[], Any]] = set()


@atexit.register
def _stop_running() -> None:
    """A thread that the program does not wait for, as in Studio, must not come back from a solver after the end of Python."""
    for stop in list(running):
        with suppress(Exception):
            stop()
    end = time.monotonic() + 5
    while running and time.monotonic() < end:
        time.sleep(0.01)


# The threads that wait for work, by the queue they read. They stay, as HiGHS keeps workers of its own for each.
_idle: list[SimpleQueue[Any]] = []
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_idle.clear)


def _work(calls: SimpleQueue[Any]) -> None:
    while True:
        call, stop, result = calls.get()
        if stop is not None:
            running.add(stop)
        try:
            outcome: tuple[Any, Optional[BaseException]] = call(), None
        except BaseException as exc:
            outcome = None, exc
        running.discard(stop)
        _idle.append(calls)
        result.put(outcome)
        del call, stop, result, outcome


def interruptible(call: Callable[[], Any], stop: Optional[Callable[[], Any]] = None) -> Any:
    """Run a compiled solver in another thread, so that Ctrl-C does not have to wait for its end.

    Python handles signals only between its own instructions in the main thread. ``stop`` makes the solver give up;
    without it, the solver is left behind and works on until its time limit or the end of the process.
    """
    try:
        calls = _idle.pop()
    except IndexError:
        calls = SimpleQueue()
        _thread.start_new_thread(_work, (calls,))
    result: SimpleQueue[Any] = SimpleQueue()
    try:
        calls.put((call, stop, result))
        while True:
            with suppress(Empty):
                value, error = result.get(timeout=0.2)  # on Windows, Ctrl-C has to wait for the timeout
                break
    except BaseException:
        if stop is not None:
            with suppress(Exception):  # the solver may have ended
                stop()
                result.get(timeout=5)
        raise
    if error is not None:
        raise error
    return value


def remaining(problem: OptimizationProblem, started: float, iterations: int) -> Optional[OptimizationProblem]:
    """The problem with what earlier attempts since ``started`` left of its reslim and iterlim. None if nothing is left."""
    seconds = float(problem.options.get("reslim", 60.0)) - (time.perf_counter() - started)  # type: ignore[arg-type]
    rest = int(problem.options.get("iterlim", 100000)) - iterations  # type: ignore[call-overload]
    if seconds <= 0.0 or rest <= 0:
        return None
    return replace(problem, options={**problem.options, "reslim": seconds, "iterlim": rest})
