"""A runtime's settings and context. The selected engine is loaded when a program runs."""

from __future__ import annotations

import math
from contextlib import suppress
from typing import TYPE_CHECKING, Any, Callable, Collection, Iterable, Mapping, Optional

from opengams.ir import OptimizationProblem, SolveResult
from opengams.lang.context import ExecutionContext, SolveRecord
from opengams.lang.external import call_options, option_name

if TYPE_CHECKING:
    from opengams.lang.runtime import GAMSRuntime


# "curDir (Synonym: CDir) sets the current working directory"; workDir (WDir) is "the directory where GAMS creates and
# reads files from by default. If it is not specified, the working directory will be set to the directory curDir."
_FOLDERS = {"curdir": "curdir", "wdir": "workdir"}


def given_folders(gams_args: Mapping[str, str]) -> dict[str, tuple[str, str]]:
    """The option and its value for ``curdir`` and ``workdir``, if the call gives them; the last setting counts."""
    return {_FOLDERS[key]: (name, value) for name, value in gams_args.items()
            if (key := option_name(name)) in _FOLDERS}


class Runtime:
    """Runs programs one after the other on the same context, in the selected engine."""

    def __init__(
        self,
        solve_callback: Optional[Callable[[OptimizationProblem, Optional[str]], SolveResult]] = None,
        forced_solver: Optional[str] = None,
        base_dir: str = ".",
        param_overrides: Optional[dict[str, Any]] = None,
        check_only: bool = False,
        allow_file_io: bool = True,
        allow_exec: bool = False,
        gams_args: Optional[Mapping[str, str]] = None,
        filename: Optional[str] = None,
        record_solve: Optional[Callable[[SolveRecord], None]] = None,
        max_passes: float = math.inf,
        ctx: Optional[ExecutionContext] = None,
        cli_options: list[str] | None = None,
        first_options: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.solve_callback = solve_callback
        self.forced_solver = forced_solver
        self.base_dir = base_dir
        self.param_overrides = {k.lower(): v for k, v in (param_overrides or {}).items()}
        self.cli_options = cli_options  # None for API callers, otherwise custom %gams.name% inputs
        # The options of the command line for the Python engine, checked. The Rust engine takes them from gams_args.
        # None says that there is nothing to set, as for lp=default.
        self.first_options = first_options
        self.check_only = check_only
        self.allow_file_io = allow_file_io
        self.allow_exec = allow_exec
        self.gams_args = call_options(gams_args)
        self.max_passes = max_passes  # of all loop statements together, whatever forLim says
        self.filename = filename
        self.ctx = ExecutionContext(base_dir=base_dir) if ctx is None else ctx
        self.ran_in_rust = False
        self.keep_listing = False  # the caller wants one, also after an error, as far as there is one
        self.keep_solves = True  # in ctx.solves; False only saves memory
        self.listed: Optional[Iterable[str]] = None  # the listing, if the Rust engine has written it
        self.carry = None  # what the Rust engine needs besides ctx to go on with another program
        self.said_in_rust: list[str] = []  # messages shown by a run that Python starts again
        self.reads_in_rust: set[str] = set()  # the same as model_results_read
        self.record_solve = record_solve
        self._interpreter: Optional[GAMSRuntime] = None

    def run_source(self, source: str) -> ExecutionContext:
        from opengams._backend import run

        ctx = run(self, source)
        return self.take_over(source) if ctx is None else ctx

    def take_over(self, source: str) -> ExecutionContext:
        """Run the program in the Python engine, also after Rust has given up on it."""
        from opengams._backend import without_repeats

        with without_repeats(self):
            return self.in_python().run_in_python(source)

    def listing(self, source: str, wanted: bool = True) -> tuple[Optional[Iterable[str]], Collection[str]]:
        """Run a program only for its listing, which saves building its symbols and solves as Python objects.
        The listing is a text or, if it is long, the pieces of one.
        Also the names of its parameters, if ``param_overrides`` are given."""
        from opengams._backend import listing

        if (out := listing(self, source, wanted)) is not None:
            return out
        from opengams.reporting.listing import generate_listing

        ctx = self.take_over(source)
        return generate_listing(ctx) if wanted else None, ctx.params

    def in_python(self) -> GAMSRuntime:
        """The Python engine with the same settings and context."""
        from opengams.lang.runtime import GAMSRuntime

        if self._interpreter is None:
            self._interpreter = GAMSRuntime(
                self.solve_callback, self.forced_solver, self.base_dir, self.param_overrides, self.check_only, self.allow_file_io,
                self.allow_exec, self.gams_args, self.filename, self.record_solve, self.max_passes, self.ctx, self.cli_options,
                self.first_options,
            )
            self.ctx.options.update((k, v) for k, v in (self.first_options or {}).items() if v is not None)
        self._interpreter.ran_in_rust = self.ran_in_rust
        return self._interpreter

    def model_results_read(self) -> set[str]:
        """Models whose results the last statement read, if it failed."""
        return self.reads_in_rust if self._interpreter is None else self._interpreter.results_read

    def _call_option(self, default: float, least: float, most: float, *names: str) -> float:
        """A number given on the command line (GAMS call options); outside its range, the default counts."""
        for key, value in self.gams_args.items():
            if key in names:
                with suppress(ValueError):
                    if least <= float(value) <= most:
                        return float(value)
        return default
