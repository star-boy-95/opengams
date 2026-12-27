"""Abstract base class for OpenGAMS solver backends."""

from __future__ import annotations

import _imp
import _thread
import atexit
import contextvars
import importlib
import os
import sys
import threading
import time
from abc import ABC, abstractmethod
from contextlib import suppress
from dataclasses import replace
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


# For each call of ``interruptible`` that works now: what stops it, and the thread that waits for it
running: dict[Any, tuple[Callable[[], Any], threading.Thread]] = {}
_ended: dict[Any, threading.Thread] = {}  # those that the end of the program has stopped
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=lambda: running.clear())  # only the thread that forks goes on in the child


@atexit.register
def _stop_running() -> None:
    """A thread that the program does not wait for, as in Studio, must not come back from a solver after the end of Python."""
    end = time.monotonic() + 5
    while running and time.monotonic() < end:
        for key, (stop, thread) in list(running.items()):
            _ended[key] = thread
            with suppress(Exception):
                stop()
        time.sleep(0.01)
    for thread in _ended.values():  # it still gives back what belongs to the solver
        with suppress(RuntimeError):
            thread.join(max(0.0, end - time.monotonic()))


def interruptible(call: Callable[[], Any], stop: Callable[[], Any]) -> Any:
    """Run a compiled solver in a thread of its own, so that Ctrl-C does not have to wait for its end.

    Python handles signals only between its own instructions in the main thread. ``stop`` makes the solver give up.
    """
    outcome: list[tuple[Any, Optional[BaseException]]] = []
    given_up = False
    caller = threading.current_thread()
    done = _thread.allocate_lock()  # a threading.Event could stay locked if an interrupt hits it
    done.acquire()

    def work() -> None:
        running[done] = stop, caller
        try:
            if not given_up:
                outcome.append((call(), None))
        except BaseException as exc:
            outcome.append((None, exc))
        finally:
            running.pop(done, None)
            done.release()

    try:
        _thread.start_new_thread(contextvars.copy_context().run, (work,))
        while not done.acquire(timeout=0.2):  # on Windows, Ctrl-C has to wait for the timeout
            pass
    except BaseException:
        given_up = True
        while done in running:
            with suppress(BaseException):  # another Ctrl-C ends it no sooner, and it must not go on unattended
                time.sleep(0.005)
                stop()
        raise
    if done in _ended:
        raise SystemExit  # ends the thread silently: a traceback on stderr can abort Python while it ends
    value, error = outcome.pop()
    if error is not None:
        raise error
    return value


def give_back_import_lock() -> None:
    """Python keeps the lock of its import system if an interrupt arrives in there, and other threads wait for it for ever."""
    with suppress(RuntimeError):  # this thread does not have it
        while True:
            _imp.release_lock()


def import_in_thread(name: str) -> Any:
    """Import a module so that no Ctrl-C arrives in it.

    Compiled modules can turn that into an ImportError, as if they were not installed, and NumPy cannot be loaded twice.
    """
    module = sys.modules.get(name)
    if module is None or getattr(module.__spec__, "_initializing", False):  # another thread is at it
        give_back_import_lock()
        module = interruptible(lambda: importlib.import_module(name), bool)
    return module


class InterruptibleLock(_thread.RLock):  # type: ignore[misc]
    """A lock for solves. Ctrl-C ends the wait for it, also on Windows, and does not leave it locked.

    ``__exit__`` is that of RLock, in C: no interrupt can get in before it releases.
    """

    def __enter__(self) -> bool:  # type: ignore[override]
        nested = self._is_owned()  # type: ignore[attr-defined]
        try:
            while not self.acquire(timeout=0.2):
                pass
        except BaseException:  # Python 3.14 can raise it when the lock has just been acquired
            if self._is_owned() and not nested:  # type: ignore[attr-defined]
                self.release()
            raise
        return True


def remaining(problem: OptimizationProblem, started: float, iterations: int) -> Optional[OptimizationProblem]:
    """The problem with what earlier attempts since ``started`` left of its reslim and iterlim. None if nothing is left."""
    seconds = float(problem.options.get("reslim", 60.0)) - (time.perf_counter() - started)  # type: ignore[arg-type]
    rest = int(problem.options.get("iterlim", 100000)) - iterations  # type: ignore[call-overload]
    if seconds <= 0.0 or rest <= 0:
        return None
    return replace(problem, options={**problem.options, "reslim": seconds, "iterlim": rest})
