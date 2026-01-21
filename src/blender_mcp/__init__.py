"""Blender integration through the Model Context Protocol."""

from __future__ import annotations

try:
    from importlib.metadata import version as _pkg_version
except Exception:  # pragma: no cover
    _pkg_version = None  # type: ignore[assignment]


def _get_version() -> str:
    if _pkg_version is None:
        return "unknown"
    try:
        return _pkg_version("blender-mcp")
    except Exception:
        return "unknown"


__version__ = _get_version()

# Expose key classes and functions for easier imports
try:
    from .server import BlenderConnection, get_blender_connection  # type: ignore
except Exception:  # pragma: no cover
    BlenderConnection = None  # type: ignore
    get_blender_connection = None  # type: ignore
