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
from contextlib import nullcontext, suppress
from dataclasses import replace
from typing import Any, Callable, Mapping, Optional

from opengams.errors import SolverError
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


def to_the_end(step: Callable[[], Any], interrupts: list[BaseException], depth: int = 3) -> None:
    """Call ``step`` until it gets to its end, whatever else is raised, and put that in ``interrupts``.

    Python can raise an interrupt outside of the ``try`` too, as in the jump back to the start of the loop. The same
    loop around this one catches that.
    """
    while True:
        try:
            if depth:
                to_the_end(step, interrupts, depth - 1)
            else:
                step()
            return
        except BaseException as exc:
            interrupts.append(exc)


_outer: contextvars.ContextVar[Any] = contextvars.ContextVar("_outer", default=())  # interrupts of the call around this one


def interruptible(call: Callable[[], Any], stop: Callable[[], Any]) -> Any:
    """Run a compiled solver in a thread of its own, so that Ctrl-C does not have to wait for its end.

    Python handles signals only between its own instructions in the main thread. ``stop`` makes the solver give up.
    An interrupt is raised here only when the solver has ended, so that nothing goes on unattended.
    """
    outcome: list[tuple[Any, Optional[BaseException]]] = []
    interrupts: list[BaseException] = []
    outer = _outer.get()
    caller = threading.current_thread()
    numpy: Any = sys.modules.get("numpy")  # before version 2, each thread has its own error settings
    settings = numpy.errstate(call=numpy.geterrcall(), **numpy.geterr()) if hasattr(numpy, "errstate") else nullcontext()
    done = _thread.allocate_lock()  # a threading.Event could stay locked if an interrupt hits it
    done.acquire()

    def work() -> None:
        running[done] = stop, caller
        try:
            if not interrupts:
                _outer.set(interrupts)
                with settings:
                    outcome.append((call(), None))
        except BaseException as exc:
            outcome.append((None, exc))
        finally:
            running.pop(done, None)
            done.release()

    def attend() -> None:
        if not interrupts:
            with _starting:  # the size applies to all threads
                before = threading.stack_size(16 << 20)  # a program may have set too little for its own callbacks
                try:
                    _thread.start_new_thread(contextvars.copy_context().run, (work,))
                finally:
                    threading.stack_size(before)
            while not done.acquire(timeout=0.2):  # on Windows, Ctrl-C has to wait for the timeout
                if outer:
                    raise KeyboardInterrupt
        while interrupts and done in running:
            try:
                stop()
            finally:
                time.sleep(0.005)

    held = give_back_import_lock()  # the thread may need it
    try:
        to_the_end(attend, interrupts)
    finally:
        for _ in range(held):
            _imp.acquire_lock()
    if interrupts:
        try:
            raise interrupts[0]
        finally:
            interrupts[:] = [KeyboardInterrupt()]  # without a traceback, which would keep this call in memory
    if done in _ended:
        raise SystemExit  # ends the thread silently: a traceback on stderr can abort Python while it ends
    value, error = outcome.pop()
    if error is not None:
        raise error
    return value


def give_back_import_lock() -> int:
    """How often this thread had the lock of the import system. Python keeps it if an interrupt arrives in there, and
    other threads wait for it for ever."""
    held = 0
    with suppress(RuntimeError):  # this thread does not have it
        while True:
            _imp.release_lock()
            held += 1
    return held


def import_in_thread(name: str) -> Any:
    """Import a module so that no Ctrl-C arrives in it.

    Compiled modules can turn that into an ImportError, as if they were not installed, and NumPy cannot be loaded twice.
    """
    module = sys.modules.get(name)
    if module is None or getattr(module.__spec__, "_initializing", False):  # another thread is at it
        module = interruptible(lambda: importlib.import_module(name), bool)
    return module


lock_deadline: contextvars.ContextVar[float] = contextvars.ContextVar("lock_deadline", default=float("inf"))


class InterruptibleLock(_thread.RLock):  # type: ignore[misc]
    """A lock for solves. Ctrl-C ends the wait for it, also on Windows, and does not leave it locked.

    The wait ends with a TimeoutError at ``lock_deadline``, in the time of ``time.perf_counter``.

    ``__exit__`` is that of RLock, in C: no interrupt can get in before it releases.
    """

    def __enter__(self) -> bool:  # type: ignore[override]
        nested = self._is_owned()  # type: ignore[attr-defined]
        try:
            deadline = lock_deadline.get()
            limited = deadline < float("inf")
            while not self.acquire(timeout=max(0.0, min(0.2, deadline - time.perf_counter())) if limited else 0.2):
                if limited and time.perf_counter() >= deadline:
                    raise TimeoutError
        except BaseException:  # Python 3.14 can raise it when the lock has just been acquired
            if self._is_owned() and not nested:  # type: ignore[attr-defined]
                self.release()
            raise
        return True


_starting = InterruptibleLock()  # while a thread of ``interruptible`` is started
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_starting._at_fork_reinit)  # another thread may have had it


def remaining(problem: OptimizationProblem, started: float, iterations: int) -> Optional[OptimizationProblem]:
    """The problem with what earlier attempts since ``started`` left of its reslim and iterlim. None if nothing is left."""
    seconds = float(problem.options.get("reslim", 60.0)) - (time.perf_counter() - started)  # type: ignore[arg-type]
    rest = int(problem.options.get("iterlim", 100000)) - iterations  # type: ignore[call-overload]
    if seconds <= 0.0 or rest <= 0:
        return None
    return replace(problem, options={**problem.options, "reslim": seconds, "iterlim": rest})


def check_ipopt_options(given: Any) -> None:
    """Refuse what can end the whole process: IPOPT 3.14 writes outside its memory with this option."""
    for name, value in given.items() if isinstance(given, Mapping) else ():
        if str(name).lower().rpartition(".")[2] == "dependency_detector" and str(value).lower() != "none":
            raise SolverError(f"The IPOPT option {name} is not allowed, because IPOPT 3.14 can crash with it. Remove it from ipopt_options")
