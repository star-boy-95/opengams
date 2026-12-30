"""Data exchange: binary GDX, OGDX (open JSON and CSV) and Excel workbooks."""

from opengams._lazy import submodules

__getattr__ = submodules(__name__)
