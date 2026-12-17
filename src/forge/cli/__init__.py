"""FORGE command line interface (``forge`` / ``python -m forge``)."""
from __future__ import annotations

from ._main import EXIT_CODES, build_parser, exit_code_for, main

__all__ = ["main", "build_parser", "EXIT_CODES", "exit_code_for"]
