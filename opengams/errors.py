"""Custom exception hierarchy for OpenGAMS."""

from __future__ import annotations

import os
import sys
import threading
from contextlib import contextmanager
from typing import Callable, Iterator, NamedTuple, Optional


class SourceOrigin(NamedTuple):
    """Where a preprocessed line came from: file, 1-based line, and the include stack (outermost first)."""

    file: Optional[str]
    line: int
    include_chain: tuple[tuple[Optional[str], int], ...] = ()


class OpenGAMSError(Exception):
    """Base exception for all OpenGAMS errors."""


class CallOptionError(OpenGAMSError):
    """An invalid command-line option found after reading the program."""


class SourceError(OpenGAMSError):
    """An error tied to a source position; ``locate`` pins it to the original file and line."""

    _has_col = True

    def __init__(self, message: str, line: int = 0, col: int = 0) -> None:
        self.message = message
        self.line = line
        self.col = col
        self.file: Optional[str] = None
        self.include_chain: tuple[tuple[Optional[str], int], ...] = ()
        self.located = False
        super().__init__(self._render())

    def _render(self) -> str:
        loc = ""
        if self.line:
            where = f"{self.file}, " if self.file else ""
            col = f", col {self.col}" if self._has_col and self.col else ""
            loc = f" ({where}line {self.line}{col})"
        chain = "".join(
            f"\n    included from {name or '<source>'}, line {line}"
            for name, line in reversed(self.include_chain)
        )
        return f"{type(self).__name__}{loc}: {self.message}{chain}"

    def locate(self, origin: Optional[SourceOrigin]) -> SourceError:
        """Replace the preprocessed line number by the original (file, line, include chain)."""
        if origin is not None and not self.located:
            self.file, self.line, self.include_chain = origin
            self.located = True
            self.args = (self._render(),)
        return self


@contextmanager
def naming(*files: str) -> Iterator[None]:
    """Errors about data files name them, unless they already do."""
    try:
        yield
    except OpenGAMSError as exc:
        if files and not any(os.path.basename(file) in str(exc) for file in files):
            if isinstance(exc, SourceError):
                exc.message += f" ({', '.join(files)})"
                exc.args = (exc._render(),)
            else:
                exc.args = (f"{exc} ({', '.join(files)})",)
        raise


class NotSupportedError(SourceError):
    """Raised for documented GAMS features that OpenGAMS does not offer yet."""

    _has_col = False


class LexError(SourceError):
    """Raised when the GAMS preprocessor or lexer encounters invalid syntax."""


class ParseError(SourceError):
    """Raised when the GAMS parser encounters unexpected tokens."""


class EvaluationError(SourceError):
    """Raised during algebraic model instantiation or statement execution."""

    _has_col = False

    def __init__(self, message: str, line: int = 0) -> None:
        super().__init__(message, line)


class ModelError(SourceError):
    """Raised when a model definition is malformed or incompatible with problem type."""

    _has_col = False


@contextmanager
def nesting(line: Callable[[], int]) -> Iterator[None]:
    """Room for deeply nested expressions; what is nested deeper still is an error of the program, at ``line()``."""
    limit = sys.getrecursionlimit()
    if threading.current_thread() is threading.main_thread():  # other threads may have a small stack
        # Since Python 3.11 a call does not use the stack of the C program, which must not overflow
        sys.setrecursionlimit(max(limit, 10_000 if sys.version_info >= (3, 11) else 3_000))
    try:
        yield
    except RecursionError as exc:
        raise ParseError("This statement is nested too deeply. Split it into several statements", line()) from exc
    finally:
        sys.setrecursionlimit(limit)


class SolverError(OpenGAMSError):
    """Raised when a solver encounters an internal or configuration error."""


class Terminated(KeyboardInterrupt):
    """The system asked this process to end; the text is the name of the signal."""
