"""FORGE persistent state: SQLite store implementing ``forge.contracts.protocols.Store``."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from ..contracts.config import ForgeConfig
from ._schema import SCHEMA_VERSION
from ._sqlite import SQLiteStore

__all__ = ["SQLiteStore", "open_store", "SCHEMA_VERSION", "store_path"]


def store_path(config: ForgeConfig) -> Path:
    from ..config import resolve_home
    return resolve_home(config) / config.storage.db_name


def open_store(config: Optional[ForgeConfig] = None) -> SQLiteStore:
    """Open (creating directories and schema as needed) ``<home>/<db_name>``."""
    config = config or ForgeConfig()
    path = store_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    return SQLiteStore(str(path))
