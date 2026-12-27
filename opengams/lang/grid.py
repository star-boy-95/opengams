"""Asynchronous solves: the workers behind solveLink 3, 4, 6 and 7, and the functions that take a handle.

Return codes follow the table "Grid Handle Functions" of the GAMS documentation:
https://www.gams.com/latest/docs/UG_GridComputing.html
"""

from __future__ import annotations

import _thread
import ctypes
import math
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from queue import SimpleQueue
from typing import Any, Callable, Optional, Sequence

from opengams.errors import EvaluationError
from opengams.ir import OptimizationProblem, SolveResult
from opengams.solvers.base import give_back_import_lock, interruptible, to_the_end

GRID, GRID_TEST, THREADS, THREADS_TEST = 3, 4, 6, 7
ASYNC_LINKS = (GRID, GRID_TEST, THREADS, THREADS_TEST)


@dataclass
class SolveJob:
    """One solve statement on its way: nothing in it changes when the program goes on."""

    model: str
    line: int
    problem: OptimizationProblem
    run: Callable[[], SolveResult]
    link: int
    number: int  # the how manieth solve of the model
    generated: float  # seconds
    handle: float = 0.0  # 0 unless the solve is asynchronous
    submitted: bool = False
    deleted: bool = False
    done: bool = False
    result: Optional[SolveResult] = None  # if it is done: this or
    error: Optional[BaseException] = None
    collected: bool = False
    reported: bool = False  # its failure has been counted as an execution error


class SolveGrid:
    """The submitted solves of a program. All methods run in the thread of the program, except ``_work``.

    No futures and conditions here: an interrupt can leave their locks locked, and then the program never ends.
    """

    def __init__(self, load: Callable[[SolveJob, SolveResult], None], fail: Callable[[str], None]) -> None:
        self._load, self._fail = load, fail  # store a solution in the program; count an execution error
        self.jobs: dict[float, SolveJob] = {}
        self._handles = 0
        self._workers = 0
        # For each thread a lock that it holds until its end, and whether it has begun. After an interrupt,
        # Thread.join and is_alive of Python 3.10-3.12 take a thread that goes on for ended
        self._threads: list[tuple[Any, list[bool]]] = []
        self._queue: Any = None  # of jobs, and None for each thread that shall end. Only there while threads are
        self._ended: Any = None  # a lock that is released when a job ends
        self._given_up: list[bool] = []  # not empty: start no more jobs
        self._interrupted = False
        self._solving: set[int] = set()  # threads

    def submit(self, job: SolveJob, workers: int) -> None:
        if workers != self._workers:
            self._end()  # what was submitted before ends first, so that never more than the limit run
            self._workers = workers
        self._handles += 1
        job.handle = float(self._handles)
        self._start(job)
        self.jobs[job.handle] = job

    def _start(self, job: SolveJob) -> None:
        if self._queue is None:
            self._queue, self._ended = SimpleQueue(), _thread.allocate_lock()
        job.submitted, job.done, job.result, job.error = True, False, None, None
        self._queue.put(job)
        if len(self._threads) < self._workers:
            self._threads.append((threading.RLock(), []))
            args = self._queue, self._ended, self._given_up, *self._threads[-1]
            thread = threading.Thread(target=self._work, args=args, name="opengams-solve", daemon=True)
            try:
                interruptible(thread.start, bool)  # it has locks that an interrupt can leave in the wrong state
            except Exception:  # no more threads
                self._threads.pop()
                raise

    def _work(self, queue: Any, ended: Any, given_up: list[bool], alive: Any, begun: list[bool]) -> None:
        thread = threading.get_ident()
        with alive, suppress(KeyboardInterrupt):  # of ``interrupt``, if it arrives after the solve
            begun.append(True)
            while (job := queue.get()) is not None:
                try:
                    self._solving.add(thread)
                    if not (given_up or job.deleted):
                        job.result = job.run()
                except BaseException as exc:
                    job.error = exc
                finally:
                    self._solving.discard(thread)
                    give_back_import_lock()
                job.done = True
                with suppress(RuntimeError):  # released already
                    ended.release()

    def interrupt(self) -> None:
        """On Ctrl-C: ``close`` shall raise KeyboardInterrupt in the running solves too."""
        self._interrupted = True
        self._given_up.append(True)
        give_back_import_lock()

    def _end(self) -> None:
        for _ in self._threads:
            self._queue.put(None)
        for alive, begun in self._threads:
            while True:
                if self._interrupted:  # before the wait, which more interrupts can cut short each time
                    # Repeated, as Python drops an exception that arrives in a __del__ or the like
                    for solving in list(self._solving):
                        ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(solving), ctypes.py_object(KeyboardInterrupt))
                # One that has not begun by an interrupt will find that it is given up. On Windows, Ctrl-C has to wait for the timeout
                if alive.acquire(timeout=0.2) if begun else self._interrupted:
                    break
                if not begun:
                    time.sleep(0.001)
        self._threads, self._queue = [], None

    def close(self) -> list[str]:
        """End all workers and describe the jobs whose solution was never collected."""
        jobs, self.jobs = self.jobs, {}
        self._given_up.append(True)
        interrupts: list[BaseException] = []

        def end() -> None:
            if interrupts:
                self.interrupt()
            self._end()  # running solves may work on until their resLim

        to_the_end(end, interrupts)
        self._given_up, self._interrupted, self._solving = [], False, set()  # the next program starts anew
        if interrupts:
            raise interrupts[0]
        left = []
        for job in jobs.values():
            if not (job.collected or job.reported) and job.submitted:
                left.append(f"{job.model} (handle {job.handle:g}{f': {job.error}' if job.error else ''})")
        return left

    def function(self, name: str) -> Optional[tuple[Callable[..., float], int]]:
        """(function, number of arguments), or None. ``readyCollect`` takes a symbol, see ``ready``."""
        return {
            "handlestatus": (self.status, 1), "handlecollect": (self.collect, 1), "handledelete": (self.delete, 1),
            "handlesubmit": (self.resubmit, 1),
        }.get(name)

    def status(self, handle: float) -> float:
        """0: unknown, 1: not finished, 2: ready, 3: failed."""
        job = self.jobs.get(handle)
        if job is None or not job.submitted:
            return 0.0
        return 1.0 if not job.done else 2.0 if job.error is None else 3.0

    def collect(self, handle: float) -> float:
        """1 if the solution was loaded; 0, without waiting, if there is none (yet)."""
        status = self.status(handle)
        if status < 2.0:
            return 0.0
        job = self.jobs[handle]
        if status == 3.0:
            if not job.reported:
                job.reported = True
                self._fail(f"handleCollect: the solve of {job.model} (line {job.line}) failed: {job.error}")
            return 0.0
        assert job.result is not None
        self._load(job, job.result)
        return 1.0

    def delete(self, handle: float) -> float:
        """0: deleted, 1: not a handle, 2: unknown."""
        if not _is_handle(handle):
            self._fail(f"handleDelete({handle:g}): not a handle")
            return 1.0
        job = self.jobs.pop(handle, None)
        if job is None or not job.submitted:
            return 2.0
        job.deleted = True  # a solve that has started runs on, but nothing refers to it any more
        return 0.0

    def resubmit(self, handle: float) -> float:
        """0: started again, 1: not a handle, 2: unknown, 3: still running."""
        job = self.jobs.get(handle)
        code = 1.0 if not _is_handle(handle) else 2.0 if job is None else 0.0 if job.done and self._queue else 3.0
        if code or job is None:
            self._fail(f"handleSubmit({handle:g}): " + {1.0: "not a handle", 2.0: "unknown handle"}.get(code, "still running"))
            return code
        self._start(job)
        job.collected, job.reported = False, False
        return 0.0

    def wait(self, job: SolveJob) -> SolveResult:
        self.ready([job.handle], math.inf)
        if job.error is not None:
            raise job.error
        assert job.result is not None
        return job.result

    def ready(self, handles: Sequence[float], max_wait: float) -> float:
        """Wait for one of the handles. 0: one is ready, 1: none is known, 2: no handles, 3: not a handle, 4, 5: time is up."""
        if not max_wait >= 0.0:
            raise EvaluationError(f"readyCollect() cannot wait {max_wait:g} seconds")
        if not handles:
            return 2.0
        if not all(map(_is_handle, handles)):
            return 3.0
        jobs = [self.jobs[handle] for handle in handles if handle in self.jobs]
        if not jobs:
            return 1.0
        end = time.monotonic() + max_wait
        while not any(job.done for job in jobs):
            left = end - time.monotonic()
            if left <= 0.0:
                return 4.0 if jobs[0].link == THREADS else 5.0
            self._ended.acquire(timeout=min(left, 0.2))
        return 0.0


def _is_handle(value: float) -> bool:
    return math.isfinite(value) and value > 0.0 and value == int(value)
