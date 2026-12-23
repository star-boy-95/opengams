"""Custom exception hierarchy for OpenGAMS."""

from __future__ import annotations


class OpenGAMSError(Exception):
    """Base exception for all OpenGAMS errors."""


class LexError(OpenGAMSError):
    """Raised when the GAMS lexer encounters invalid syntax."""

    def __init__(self, message: str, line: int = 0, col: int = 0) -> None:
        self.line = line
        self.col = col
        loc = f" (line {line}, col {col})" if line else ""
        super().__init__(f"LexError{loc}: {message}")


class ParseError(OpenGAMSError):
    """Raised when the GAMS parser encounters unexpected tokens."""

    def __init__(self, message: str, line: int = 0, col: int = 0) -> None:
        self.line = line
        self.col = col
        loc = f" (line {line}, col {col})" if line else ""
        super().__init__(f"ParseError{loc}: {message}")


class EvaluationError(OpenGAMSError):
    """Raised during algebraic model instantiation or statement execution."""

    def __init__(self, message: str, line: int = 0) -> None:
        self.line = line
        loc = f" (line {line})" if line else ""
        super().__init__(f"EvaluationError{loc}: {message}")


class ModelError(OpenGAMSError):
    """Raised when a model definition is malformed or incompatible with problem type."""


class SolverError(OpenGAMSError):
    """Raised when a solver encounters an internal or configuration error."""
