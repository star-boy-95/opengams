"""Abstract base class for OpenGAMS solver backends."""

from __future__ import annotations

from abc import ABC, abstractmethod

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
