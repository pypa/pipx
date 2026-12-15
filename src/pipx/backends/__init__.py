"""Installers that create and fill pipx-managed virtual environments."""

from __future__ import annotations

__lazy_modules__ = [f"{__spec__.parent}._base"]

from ._base import KNOWN_BACKENDS, PIP, UV, Backend, OutdatedPackage

__all__ = [
    "KNOWN_BACKENDS",
    "PIP",
    "UV",
    "Backend",
    "OutdatedPackage",
]
