"""OpenGAMS solver backends and registry."""

from opengams._lazy import submodules

__getattr__ = submodules(__name__)
