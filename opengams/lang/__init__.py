"""GAMS language front-end: lexer, parser, AST, and algebraic evaluator."""

from opengams._lazy import submodules

__getattr__ = submodules(__name__)
