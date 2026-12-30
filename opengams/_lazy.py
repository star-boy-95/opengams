"""Submodules that load when somebody asks for them, as in ``opengams.lang.runtime`` after ``import opengams``."""

from importlib import import_module
from importlib.util import find_spec


def submodules(package):
    def load(name):
        if name.startswith("__") or find_spec(f"{package}.{name}") is None:
            raise AttributeError(f"module {package!r} has no attribute {name!r}")
        return import_module(f"{package}.{name}")

    return load
