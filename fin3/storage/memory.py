"""Pure-Python in-memory storage backend (zero native dependencies)."""

from __future__ import annotations

import contextlib
import copy
from datetime import datetime
from typing import Any, ContextManager, cast

import pandas as pd
import structlog

from fin3.config.settings import LockConfig
from fin3.storage.base import apply_range_update, select_columns, slice_date_range
from fin3.storage.locking import SymbolLock

logger = structlog.get_logger(__name__)


class MemoryStorage:
    """Volatile, process-local storage backed by in-memory pandas DataFrames.

    Each instance starts empty and independent. Data is defensively copied on
    write and read so caller mutations never affect stored state. Does not
    require ArcticDB or disk access.
    """

    def __init__(self, lock: LockConfig | None = None) -> None:
        self._libraries: dict[str, dict[str, tuple[pd.DataFrame, object]]] = {}
        if lock is not None and lock.enabled:
            self._lock: SymbolLock | None = SymbolLock(
                lock_dir=lock.lock_dir,
                timeout_s=lock.timeout_s,
                poll_interval_s=lock.poll_interval_s,
            )
        else:
            self._lock = None

    def lock_symbol(self, library: str, symbol: str) -> ContextManager[None]:
        """Return a per-(library, symbol) advisory lock, or nullcontext."""
        if self._lock is None:
            return contextlib.nullcontext()
        return cast("ContextManager[None]", self._lock.acquire(library, symbol))

    def has_library(self, name: str) -> bool:
        """Return True when *name* already exists (read-only check)."""
        return name in self._libraries

    def ensure_library(self, name: str) -> None:
        """Create library *name* if it does not already exist."""
        self._libraries.setdefault(name, {})

    def read_with_metadata(
        self,
        library: str,
        symbol: str,
        date_range: tuple[datetime | None, datetime | None] | None = None,
        columns: list[str] | None = None,
    ) -> tuple[pd.DataFrame, object] | None:
        """Read data and metadata for *symbol*; returns None if absent."""
        lib = self._libraries.get(library)
        if lib is None:
            return None
        entry = lib.get(symbol)
        if entry is None:
            return None
        df, meta = entry
        result = select_columns(df, columns, library=library, symbol=symbol)
        result = slice_date_range(result, date_range, library=library, symbol=symbol)
        return (result.copy(deep=True), copy.deepcopy(meta))

    def read(
        self,
        library: str,
        symbol: str,
        date_range: tuple[datetime | None, datetime | None] | None = None,
        columns: list[str] | None = None,
    ) -> pd.DataFrame | None:
        """Read data for *symbol* from *library*; returns None if absent."""
        result = self.read_with_metadata(
            library, symbol, date_range=date_range, columns=columns
        )
        if result is None:
            return None
        return result[0]

    def write(
        self,
        library: str,
        symbol: str,
        data: pd.DataFrame,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Write (create or replace) *data* and *metadata* for *symbol*."""
        lib = self._libraries.setdefault(library, {})
        lib[symbol] = (data.copy(deep=True), copy.deepcopy(metadata))
        logger.info("storage.write", library=library, symbol=symbol, rows=len(data))

    def update(
        self,
        library: str,
        symbol: str,
        data: pd.DataFrame,
        date_range: tuple[datetime, datetime],
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Replace existing rows in inclusive *date_range* with *data*."""
        lib = self._libraries.setdefault(library, {})
        entry = lib.get(symbol)
        existing_df = entry[0] if entry is not None else None
        merged = apply_range_update(
            existing_df, data, date_range, library=library, symbol=symbol
        )
        lib[symbol] = (merged.copy(deep=True), copy.deepcopy(metadata))
        logger.info("storage.update", library=library, symbol=symbol, rows=len(data))

    def delete_symbol(self, library: str, symbol: str) -> None:
        """Delete *symbol* from *library* if present."""
        with self.lock_symbol(library, symbol):
            lib = self._libraries.get(library)
            if lib is not None:
                lib.pop(symbol, None)
            logger.info("storage.delete", library=library, symbol=symbol)

    def list_symbols(self, library: str) -> list[str]:
        """Return sorted symbol names in *library* (empty if absent)."""
        lib = self._libraries.get(library)
        if lib is None:
            return []
        return sorted(lib.keys())

    def has_symbol(self, library: str, symbol: str) -> bool:
        """Return True if *symbol* exists in *library*."""
        lib = self._libraries.get(library)
        return lib is not None and symbol in lib

    def get_symbol_size(self, library: str, symbol: str) -> int:
        """Return approximate in-memory byte size for *symbol* (0 if absent)."""
        lib = self._libraries.get(library)
        if lib is None or symbol not in lib:
            return 0
        df = lib[symbol][0]
        return int(df.memory_usage(deep=True).sum())

    def get_segment_count(self, library: str, symbol: str) -> int:
        """Return 1 if *symbol* exists, else 0."""
        return 1 if self.has_symbol(library, symbol) else 0

    def get_library_size(self, library: str) -> int:
        """Return total approximate in-memory byte size for *library*."""
        lib = self._libraries.get(library)
        if lib is None:
            return 0
        return sum(int(df.memory_usage(deep=True).sum()) for df, _ in lib.values())

    def is_symbol_fragmented(self, library: str, symbol: str) -> bool:
        """In-memory DataFrames are never fragmented."""
        return False

    def defragment_symbol(
        self,
        library: str,
        symbol: str,
        *,
        prune_previous_versions: bool = True,
        segment_size: int | None = None,
    ) -> None:
        """No-op for in-memory storage."""
        return None
