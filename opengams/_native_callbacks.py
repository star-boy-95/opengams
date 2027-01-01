"""The caller's own functions during a run in the Rust engine: ``solve_callback`` and ``record_solve``."""

from __future__ import annotations

import sys
from dataclasses import fields

from opengams import _native_results as results
from opengams.errors import NotSupportedError, OpenGAMSError, SourceError, SourceOrigin
from opengams.gdx.model import fold_label
from opengams.lang.context import ExecutionContext, SolveRecord
from opengams.lang.grid import THREADS, SolveGrid, SolveJob


class LiveContext(ExecutionContext):
    """The state of the running program, read from the engine once somebody looks at it."""

    def __init__(self, load):
        self._load = load

    @property
    def loaded(self):
        return "_load" not in vars(self)

    def __getattribute__(self, name):
        state = object.__getattribute__(self, "__dict__")
        if "_load" in state and name in _FIELDS:
            loaded = vars(state["_load"]())
            del state["_load"]
            state.update(loaded)
        return object.__getattribute__(self, name)


_FIELDS = {f.name for f in fields(ExecutionContext)}


def _same(ctx, other):
    if results.encode(ctx) == results.encode(other):
        return True
    for state in (ctx, other):  # writing a file lists the records of a default, which changes nothing
        for sym in (*state.vars.values(), *state.eqs.values()):
            sym.expand(state.members)
    return results.encode(ctx) == results.encode(other)


def _refuse():
    raise NotSupportedError(
        "A solve_callback cannot read rt.ctx during a solve in the background with the Rust engine. "
        "Set OPENGAMS_BACKEND=python")


class Callbacks:
    REQUESTS = {"solve", "solved", "answers", "again", "forget"}

    def __init__(self, rt):
        self.rt = rt
        self.before = rt.ctx  # what earlier programs left
        self.grid = None  # the solves in the background, as in the Python engine
        self.jobs = {}  # these solves by the numbers of the engine
        self.waiting = set()  # those without an answer to the engine yet
        self.known = ExecutionContext()  # names and labels, for the names of variables
        self.solved = {}  # what the callback returned for each request, until it is recorded
        self.asked = 0
        self.latest = {}  # problem and result of each model
        self.received = []  # records of the finished solves, if the engine sends them here
        self.error = None
        self.failed = {}  # errors of solves in the background by their text

    def handle(self, message, ask):
        if "answers" in message:
            return {"answers": self._answers(message["answers"])}
        if "again" in message:
            self.waiting.add(message["again"])
            self.grid.resubmit(self.jobs[message["again"]].handle)
            return {}
        if "forget" in message:
            self.waiting.discard(message["forget"])
            self.grid.delete(self.jobs.pop(message["forget"]).handle)
            return {}
        self.known.names = message.get("names", self.known.names)
        self.known.labels.update((fold_label(label), label) for label in message["labels"])
        if "background" in message:
            return self._submit(message)
        outside = self.rt.ctx

        def load():
            self.rt.ctx = self.before
            reply = ask({"get": "*"})
            state = results.context(reply | {"solves": self.received + reply["solves"]}, self.rt)
            self.rt.ctx = live
            return state

        self.rt.ctx = live = LiveContext(load)
        try:
            reply = self._solve(message) if "solve" in message else self._record(message["solved"])
            if live.loaded and not _same(live, load()):
                raise NotSupportedError(
                    "A function called during a solve changed the symbols of the program. The Rust engine cannot take "
                    "over such a change. Change them between two programs, or set OPENGAMS_BACKEND=python")
            return reply
        except Exception as exc:  # it reaches the caller after the engine has ended the run
            self.error = exc
            return {"error": str(exc) or type(exc).__name__}
        finally:
            self.rt.ctx = outside

    def _submit(self, message):
        item, solve = message["solve"], self.rt.solve_callback
        problem = results.problem(self.known, item)
        if self.grid is None:
            self.grid = SolveGrid(lambda job, result: None, lambda text: None)
            self.rt.ctx = LiveContext(_refuse)
        self.jobs[message["background"]] = job = SolveJob(
            item["model"], item["line"], problem, lambda: solve(problem, message["solver"]), THREADS, 0, 0.0)
        self.waiting.add(message["background"])
        self.grid.submit(job, message["limit"])
        return {}

    def _answers(self, seconds):
        """What has ended since the last time; after ``seconds`` at the latest. None: the program ends."""
        jobs = {number: self.jobs[number] for number in self.waiting}
        if seconds is None:
            self.grid.close()
        elif seconds:
            self.grid.ready([job.handle for job in jobs.values()], seconds)
        answers = []
        for number, job in sorted(jobs.items()):
            if job.done and (job.error or job.result):
                self.waiting.discard(number)
                answers.append((number, self._answer(job)))
        return answers

    def _answer(self, job):
        try:
            if job.error:
                raise job.error
            return self._reply(job.problem, job.result)
        except Exception as exc:
            message = str(exc) or type(exc).__name__
            self.failed[message] = exc
            return {"error": message}

    def close(self):
        """The run has ended, perhaps by an interrupt. No solve may go on."""
        if self.grid is not None:
            if isinstance(sys.exc_info()[1], KeyboardInterrupt):
                self.grid.interrupt()
            self.grid.close()
        self.rt.ctx = self.before

    def _solve(self, message):
        item = message["solve"]
        problem = results.problem(self.known, item)
        return self._reply(problem, self.rt.solve_callback(problem, message["solver"]))

    def _reply(self, problem, result):
        self.asked += 1
        self.solved[self.asked] = problem, result
        sizes = {"primal": problem.num_vars, "reduced_costs": problem.num_vars,
                 "equation_levels": problem.num_eqs, "duals": problem.num_eqs}
        for name, size in sizes.items():
            if len(getattr(result, name)) not in (0, size):
                raise OpenGAMSError(f"solve_callback returned {len(getattr(result, name))} {name} for {size} rows or columns")
        optional = {
            name: None if value is None else results.pack(value)
            for name, value in (("objective", result.objective_value), ("best_bound", result.best_bound), ("mip_gap", result.mip_gap))
        }
        return {
            "asked": self.asked, "solver": result.solver_name, "message": result.message or "",
            "model_status": result.model_status.value, "solve_status": result.solve_status.value,
            "iterations": int(result.iterations), "nodes": int(result.nodes), "solve_time": float(result.solve_time),
            **optional, **{name: list(map(results.pack, getattr(result, name))) for name in sizes},
        }

    def _record(self, item):
        if "asked" in item:  # with solves in the background, not always the latest answer
            self.latest[item["model"]] = self.solved.pop(item["asked"])
        else:
            self.latest[item["model"]] = results.problem(self.known, item), results.result(item)
        self.rt.record_solve(SolveRecord(item["line"], item["model"], *self.latest[item["model"]]))
        return {}

    def finish(self, ctx, solves, diagnostic):
        """Leave the caller's own objects in the context, and pass on its error."""
        for record, item in zip(ctx.solves[len(ctx.solves) - len(solves):], map(results.read, solves)):
            if "asked" in item:
                self.latest[item["model"]] = record.problem, record.result = self.solved[item["asked"]]
        for name, (problem, result) in self.latest.items():
            ctx.models[name].last_problem, ctx.models[name].last_result = problem, result
        if diagnostic and self.error is None:  # a solve in the background for which the program waited
            self.error = self.failed.get(diagnostic["message"])
        if self.error is not None:
            if isinstance(self.error, SourceError) and diagnostic:
                chain = tuple(map(tuple, diagnostic["chain"]))
                self.error.locate(SourceOrigin(diagnostic["file"], diagnostic["line"], chain))
            raise self.error
