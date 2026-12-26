"""Abstract base class for OpenGAMS solver backends."""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import replace
from typing import Optional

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


def remaining(problem: OptimizationProblem, started: float, iterations: int) -> Optional[OptimizationProblem]:
    """The problem with what earlier attempts since ``started`` left of its reslim and iterlim. None if nothing is left."""
    seconds = float(problem.options.get("reslim", 60.0)) - (time.perf_counter() - started)  # type: ignore[arg-type]
    rest = int(problem.options.get("iterlim", 100000)) - iterations  # type: ignore[call-overload]
    if seconds <= 0.0 or rest <= 0:
        return None
    return replace(problem, options={**problem.options, "reslim": seconds, "iterlim": rest})
