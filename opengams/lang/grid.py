"""Asynchronous solves: the workers behind solveLink 3, 4, 6 and 7, and the functions that take a handle.

Return codes follow the table "Grid Handle Functions" of the GAMS documentation:
https://www.gams.com/latest/docs/UG_GridComputing.html
"""

from __future__ import annotations

import math
import threading
import time
from concurrent.futures import ALL_COMPLETED, FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Callable, Collection, Optional, Sequence

from opengams.errors import EvaluationError
from opengams.ir import OptimizationProblem, SolveResult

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
    future: Optional[Future[SolveResult]] = None
    collected: bool = False
    reported: bool = False  # its failure has been counted as an execution error

    @property
    def done(self) -> bool:
        return self.future is not None and self.future.done()


class SolveGrid:
    """The submitted solves of a program. All methods run in the thread of the program."""

    def __init__(self, load: Callable[[SolveJob, SolveResult], None], fail: Callable[[str], None]) -> None:
        self._load, self._fail = load, fail  # store a solution in the program; count an execution error
        self.jobs: dict[float, SolveJob] = {}
        self._handles = 0
        self._pool: Optional[ThreadPoolExecutor] = None
        self._workers = 0
        self._running: set[Future[SolveResult]] = set()
        self._solving: set[int] = set()  # threads
        self._interrupted: list[bool] = []  # not empty: this pool ends. A runtime can be copied, an Event cannot

    def submit(self, job: SolveJob, workers: int) -> None:
        if self._pool is not None and workers != self._workers:
            self._end(cancel=False)  # what was submitted before ends first, so that never more than the limit run
        if self._pool is None:
            self._pool, self._workers = ThreadPoolExecutor(workers, "opengams-solve"), workers
        self._handles += 1
        job.handle = float(self._handles)
        self._start(self._pool, job)
        self.jobs[job.handle] = job

    def _start(self, pool: ThreadPoolExecutor, job: SolveJob) -> None:
        job.future = pool.submit(self._run, job, self._interrupted)
        self._running.add(job.future)
        job.future.add_done_callback(self._running.discard)

    def _run(self, job: SolveJob, interrupted: list[bool]) -> SolveResult:
        thread = threading.get_ident()
        self._solving.add(thread)
        try:
            if interrupted:
                raise KeyboardInterrupt
            return job.run()
        finally:
            self._solving.discard(thread)

    def interrupt(self) -> None:
        """On Ctrl-C: raise KeyboardInterrupt in the running solves too."""
        import ctypes

        self._interrupted.append(True)
        for thread in list(self._solving):
            ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(thread), ctypes.py_object(KeyboardInterrupt))

    def _end(self, cancel: bool) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=cancel)
            _wait(self._running, math.inf, ALL_COMPLETED)
            self._pool.shutdown()
            self._pool = None

    def close(self) -> list[str]:
        """End all workers and describe the jobs whose solution was never collected."""
        jobs, self.jobs = self.jobs, {}
        try:
            self._end(cancel=True)  # running solves may work on until their resLim
        except BaseException:  # Ctrl-C
            self.interrupt()
            self._end(cancel=True)
            raise
        finally:
            self._pool, self._interrupted = None, []  # the next program starts anew
        left = []
        for job in jobs.values():
            if not (job.collected or job.reported) and job.future is not None:
                error = None if job.future.cancelled() else job.future.exception()
                left.append(f"{job.model} (handle {job.handle:g}{f': {error}' if error else ''})")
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
        if job is None or job.future is None:
            return 0.0
        return 1.0 if not job.done else 2.0 if job.future.exception() is None else 3.0

    def collect(self, handle: float) -> float:
        """1 if the solution was loaded; 0, without waiting, if there is none (yet)."""
        status = self.status(handle)
        if status < 2.0:
            return 0.0
        job = self.jobs[handle]
        assert job.future is not None
        if status == 3.0:
            if not job.reported:
                job.reported = True
                self._fail(f"handleCollect: the solve of {job.model} (line {job.line}) failed: {job.future.exception()}")
            return 0.0
        self._load(job, job.future.result())
        return 1.0

    def delete(self, handle: float) -> float:
        """0: deleted, 1: not a handle, 2: unknown."""
        if not _is_handle(handle):
            self._fail(f"handleDelete({handle:g}): not a handle")
            return 1.0
        job = self.jobs.pop(handle, None)
        if job is None or job.future is None:
            return 2.0
        job.future.cancel()  # a solve that has started runs on, but nothing refers to it any more
        return 0.0

    def resubmit(self, handle: float) -> float:
        """0: started again, 1: not a handle, 2: unknown, 3: still running."""
        job = self.jobs.get(handle)
        code = 1.0 if not _is_handle(handle) else 2.0 if job is None else 0.0 if job.done and self._pool else 3.0
        if code or job is None or self._pool is None:
            self._fail(f"handleSubmit({handle:g}): " + {1.0: "not a handle", 2.0: "unknown handle"}.get(code, "still running"))
            return code
        self._start(self._pool, job)
        job.collected, job.reported = False, False
        return 0.0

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
        done = _wait([job.future for job in jobs if job.future], max_wait, FIRST_COMPLETED)
        return 0.0 if done else 4.0 if jobs[0].link == THREADS else 5.0


def _is_handle(value: float) -> bool:
    return math.isfinite(value) and value > 0.0 and value == int(value)


def _wait(futures: Collection[Future[SolveResult]], seconds: float, until: str) -> bool:
    """Whether one of the futures is done when the wait ends."""
    end = time.monotonic() + seconds
    while True:
        left = end - time.monotonic()
        done, running = wait(list(futures), max(0.0, min(left, 0.2)), until)  # on Windows, Ctrl-C has to wait for the timeout
        if not running or left <= 0.0 or (done and until == FIRST_COMPLETED):
            return bool(done)
