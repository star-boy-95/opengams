"""GAMS-compatible listing (.lst) and structured report generators."""

from opengams._lazy import submodules

__getattr__ = submodules(__name__)
