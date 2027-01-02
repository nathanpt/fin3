"""Local Parquet storage backend backed by PyArrow.

Stores one Parquet file per symbol under ``<root>/<library>/<symbol>.parquet``
with sorted row groups and JSON metadata embedded directly inside the Parquet
schema key-value metadata. Files are directly queryable by DuckDB, Polars,
pandas, and Spark without requiring ArcticDB.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, ContextManager, cast
from urllib.parse import quote, unquote

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import structlog

from fin3.config.settings import LockConfig
from fin3.exceptions import SnapshotVersionChangedError, StorageError
from fin3.storage.base import (
    StorageMetadata,
    StorageSnapshot,
    apply_range_update,
    slice_date_range,
)
from fin3.storage.locking import SymbolLock

logger = structlog.get_logger(__name__)

_META_KEY = b"fin3:metadata"
_SCHEMA_VERSION_KEY = b"fin3:schema_version"
_SCHEMA_VERSION = b"1"
_VERSION_KEY = b"fin3:version"
_PANDAS_META_KEY = b"pandas"
_DEFAULT_ROW_GROUP_SIZE = 100_000
_SAFE_SYMBOL_CHARS = "A-Za-z0-9._-"


def _validate_library_name(library: str) -> str:
    """Validate that *library* is a safe single directory component."""
    if (
        not library
        or library in (".", "..")
        or "/" in library
        or "\\" in library
        or "\x00" in library
    ):
        raise StorageError(f"Invalid library name: {library!r}")
    return library


def _encode_symbol(symbol: str) -> str:
    """Encode *symbol* into a bijective, filesystem-safe filename stem.

    Common tickers remain human-readable (``AAPL``, ``BRK.B``, ``BTC-USD``)
    while path-unsafe characters (``/``, ``^``, ``:``) are percent-encoded.
    Leading dots are encoded so dotfiles remain strictly reserved for atomic
    temporary files.
    """
    if not symbol or "\x00" in symbol:
        raise StorageError(f"Invalid symbol name: {symbol!r}")
    encoded = quote(symbol, safe=_SAFE_SYMBOL_CHARS)
    if encoded.startswith("."):
        encoded = "%2E" + encoded[1:]
    return encoded


def _decode_symbol(stem: str) -> str:
    """Decode a filename stem produced by :func:`_encode_symbol`."""
    return unquote(stem)


def _parse_version(raw_meta: dict[bytes, bytes]) -> int:
    """Parse the embedded storage version; pre-version files are version 0."""
    raw = raw_meta.get(_VERSION_KEY)
    if raw is None:
        return 0
    try:
        version = int(raw.decode("ascii"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise StorageError("Parquet file carries invalid fin3 version metadata") from exc
    if version < 0:
        raise StorageError("Parquet file carries negative fin3 version metadata")
    return version


class ParquetStorage:
    """File-per-symbol Parquet storage backend using PyArrow.

    Parameters
    ----------
    root : str or Path
        Root directory holding one subdirectory per library.
    lock : LockConfig or None
        Cross-process per-symbol locking configuration. Pass ``None`` or a
        config with ``enabled=False`` to disable file locking.
    row_group_size : int
        Target rows per Parquet row group (defaults to ``100_000`` so sorted
        time-series files enable footer min/max pruning in DuckDB and PyArrow).
    """

    def __init__(
        self,
        root: str | Path,
        lock: LockConfig | None = None,
        *,
        row_group_size: int = _DEFAULT_ROW_GROUP_SIZE,
    ) -> None:
        root_str = str(root).strip()
        if not root_str:
            raise StorageError("Parquet storage root path must not be empty.")
        if row_group_size <= 0:
            raise StorageError("row_group_size must be a positive integer.")
        self._root = Path(root_str)
        self._row_group_size = row_group_size
        if lock is not None and lock.enabled:
            self._lock: SymbolLock | None = SymbolLock(
                lock_dir=lock.lock_dir,
                timeout_s=lock.timeout_s,
                poll_interval_s=lock.poll_interval_s,
            )
        else:
            self._lock = None

    @property
    def root(self) -> Path:
        """Root directory for all Parquet libraries."""
        return self._root

    def _library_dir(self, library: str) -> Path:
        return self._root / _validate_library_name(library)

    def _symbol_path(self, library: str, symbol: str) -> Path:
        return self._library_dir(library) / f"{_encode_symbol(symbol)}.parquet"

    def lock_symbol(self, library: str, symbol: str) -> ContextManager[None]:
        """Return a per-(library, symbol) advisory lock, or nullcontext."""
        if self._lock is None:
            return contextlib.nullcontext()
        return cast("ContextManager[None]", self._lock.acquire(library, symbol))

    def has_library(self, name: str) -> bool:
        """Return True when library directory *name* exists (read-only)."""
        return self._library_dir(name).is_dir()

    def ensure_library(self, name: str) -> None:
        """Create library directory *name* if it does not already exist."""
        try:
            self._library_dir(name).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StorageError(f"Failed to create library {name}") from exc

    def _write_atomic(
        self,
        library: str,
        symbol: str,
        data: pd.DataFrame,
        metadata: dict[str, Any] | None,
        *,
        version: int,
    ) -> None:
        """Serialize *data*, *metadata*, and *version* atomically."""
        lib_dir = self._library_dir(library)
        target = self._symbol_path(library, symbol)
        try:
            lib_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StorageError(f"Failed to create library {library}") from exc

        try:
            table = pa.Table.from_pandas(data, preserve_index=True)
            existing_meta = dict(table.schema.metadata or {})
            existing_meta[_SCHEMA_VERSION_KEY] = _SCHEMA_VERSION
            existing_meta[_VERSION_KEY] = str(version).encode("ascii")
            if metadata is not None:
                existing_meta[_META_KEY] = json.dumps(
                    metadata, separators=(",", ":")
                ).encode("utf-8")
            else:
                existing_meta.pop(_META_KEY, None)
            table = table.replace_schema_metadata(existing_meta)
        except Exception as exc:
            raise StorageError(
                f"Failed to serialize {library}/{symbol} to Parquet"
            ) from exc

        encoded = _encode_symbol(symbol)
        tmp_path: Path | None = None
        try:
            fd, tmp_name = tempfile.mkstemp(
                dir=lib_dir, prefix=f".{encoded}.", suffix=".tmp"
            )
            os.close(fd)
            tmp_path = Path(tmp_name)
            write_kwargs: dict[str, Any] = {"compression": "snappy"}
            if len(table) > 0:
                write_kwargs["row_group_size"] = self._row_group_size
            pq.write_table(table, tmp_path, **write_kwargs)  # type: ignore[no-untyped-call]
            os.replace(tmp_path, target)
            tmp_path = None
        except Exception as exc:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
            raise StorageError(
                f"Failed to write Parquet file for {library}/{symbol}"
            ) from exc

    def _current_version(self, library: str, symbol: str) -> int:
        """Return the symbol's current version, or -1 when it is absent."""
        path = self._symbol_path(library, symbol)
        if not path.is_file():
            return -1
        try:
            parquet_file = pq.ParquetFile(path)  # type: ignore[no-untyped-call]
            raw_meta = parquet_file.schema_arrow.metadata or {}
            return _parse_version(raw_meta)
        except StorageError:
            raise
        except Exception as exc:
            raise StorageError(
                f"Failed to read Parquet metadata for {library}/{symbol}"
            ) from exc

    def _read_entry(
        self,
        library: str,
        symbol: str,
        date_range: tuple[datetime | None, datetime | None] | None,
        columns: list[str] | None,
        *,
        expected_version: int | None,
    ) -> StorageSnapshot | None:
        """Read one atomic Parquet entry with its metadata and version."""
        path = self._symbol_path(library, symbol)
        if not path.is_file():
            return None

        try:
            parquet_file = pq.ParquetFile(path)  # type: ignore[no-untyped-call]
            arrow_schema = parquet_file.schema_arrow
            raw_meta = arrow_schema.metadata or {}
            version = _parse_version(raw_meta)

            metadata: object = None
            if _META_KEY in raw_meta:
                metadata = json.loads(raw_meta[_META_KEY].decode("utf-8"))

            if expected_version is not None and version != expected_version:
                raise SnapshotVersionChangedError(
                    f"stored snapshot {library}/{symbol} is at version {version}, "
                    f"not pinned version {expected_version}",
                    expected_version=expected_version,
                    actual_version=version,
                )

            read_cols: list[str] | None = None
            if columns is not None:
                index_cols: list[str] = []
                if _PANDAS_META_KEY in raw_meta:
                    pandas_meta = json.loads(
                        raw_meta[_PANDAS_META_KEY].decode("utf-8")
                    )
                    index_cols = [
                        c
                        for c in pandas_meta.get("index_columns", [])
                        if isinstance(c, str)
                    ]
                available_data_cols = set(arrow_schema.names) - set(index_cols)
                missing = [col for col in columns if col not in available_data_cols]
                if missing:
                    raise StorageError(
                        f"Requested column(s) {missing!r} not found in {library}/{symbol}"
                    )
                read_cols = list(dict.fromkeys([*columns, *index_cols]))

            table = parquet_file.read(columns=read_cols)  # type: ignore[no-untyped-call]
            df = table.to_pandas()
        except StorageError:
            raise
        except Exception as exc:
            raise StorageError(
                f"Failed to read Parquet file for {library}/{symbol}"
            ) from exc

        if columns is not None:
            df = df[columns]
        df = slice_date_range(df, date_range, library=library, symbol=symbol)
        return StorageSnapshot(data=df, metadata=metadata, version=version)

    def read_with_metadata(
        self,
        library: str,
        symbol: str,
        date_range: tuple[datetime | None, datetime | None] | None = None,
        columns: list[str] | None = None,
    ) -> tuple[pd.DataFrame, object] | None:
        """Read data and embedded metadata from one Parquet file handle.

        Returns ``None`` if the library or symbol does not exist. Because both
        data and ``fin3:metadata`` live inside one atomically replaced Parquet
        file, callers never observe a torn read between data and metadata.
        """
        entry = self._read_entry(
            library, symbol, date_range, columns, expected_version=None
        )
        if entry is None:
            return None
        return (entry.data, entry.metadata)

    def read_metadata(
        self,
        library: str,
        symbol: str,
        *,
        version: int | None = None,
    ) -> StorageMetadata | None:
        """Read embedded metadata and version without loading symbol rows."""
        path = self._symbol_path(library, symbol)
        if not path.is_file():
            return None
        try:
            parquet_file = pq.ParquetFile(path)  # type: ignore[no-untyped-call]
            raw_meta = parquet_file.schema_arrow.metadata or {}
            current = _parse_version(raw_meta)
            metadata: object = None
            if _META_KEY in raw_meta:
                metadata = json.loads(raw_meta[_META_KEY].decode("utf-8"))
        except StorageError:
            raise
        except Exception as exc:
            raise StorageError(
                f"Failed to read Parquet metadata for {library}/{symbol}"
            ) from exc
        if version is not None and version != current:
            raise SnapshotVersionChangedError(
                f"stored snapshot {library}/{symbol} is at version {current}, "
                f"not pinned version {version}",
                expected_version=version,
                actual_version=current,
            )
        return StorageMetadata(metadata=metadata, version=current)

    def read_snapshot(
        self,
        library: str,
        symbol: str,
        date_range: tuple[datetime | None, datetime | None] | None = None,
        columns: list[str] | None = None,
        *,
        version: int | None = None,
    ) -> StorageSnapshot | None:
        """Read data, embedded metadata, and version from one Parquet file."""
        return self._read_entry(
            library, symbol, date_range, columns, expected_version=version
        )

    def read_library_manifest(self, library: str) -> Any:
        """Read a library's bitemporal ingest manifest strictly read-only."""
        from fin3.ingest_manifest import read_library_manifest

        return read_library_manifest(self, library)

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
        """Write (create or overwrite) *data* and optional *metadata*."""
        version = self._current_version(library, symbol) + 1
        self._write_atomic(library, symbol, data, metadata, version=version)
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
        existing_entry = self.read_with_metadata(library, symbol)
        existing_df = existing_entry[0] if existing_entry is not None else None
        merged = apply_range_update(
            existing_df, data, date_range, library=library, symbol=symbol
        )
        version = self._current_version(library, symbol) + 1
        self._write_atomic(library, symbol, merged, metadata, version=version)
        logger.info("storage.update", library=library, symbol=symbol, rows=len(data))

    def delete_symbol(self, library: str, symbol: str) -> None:
        """Delete *symbol* from *library* if present."""
        path = self._symbol_path(library, symbol)
        with self.lock_symbol(library, symbol):
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
            logger.info("storage.delete", library=library, symbol=symbol)

    def list_symbols(self, library: str) -> list[str]:
        """Return sorted symbol names stored in *library* (empty if absent)."""
        lib_dir = self._library_dir(library)
        if not lib_dir.is_dir():
            return []
        symbols: list[str] = []
        for entry in lib_dir.iterdir():
            if (
                entry.is_file()
                and not entry.name.startswith(".")
                and entry.suffix == ".parquet"
            ):
                symbols.append(_decode_symbol(entry.stem))
        return sorted(symbols)

    def has_symbol(self, library: str, symbol: str) -> bool:
        """Return True if *symbol* exists in *library* (read-only)."""
        return self._symbol_path(library, symbol).is_file()

    def get_symbol_size(self, library: str, symbol: str) -> int:
        """Return on-disk Parquet file size in bytes (0 if absent)."""
        path = self._symbol_path(library, symbol)
        try:
            return path.stat().st_size
        except OSError:
            return 0

    def get_segment_count(self, library: str, symbol: str) -> int:
        """Return 1 if *symbol* exists (single Parquet file), else 0."""
        return 1 if self.has_symbol(library, symbol) else 0

    def get_library_size(self, library: str) -> int:
        """Return total on-disk bytes for all Parquet files in *library*."""
        lib_dir = self._library_dir(library)
        if not lib_dir.is_dir():
            return 0
        total = 0
        for entry in lib_dir.iterdir():
            if (
                entry.is_file()
                and not entry.name.startswith(".")
                and entry.suffix == ".parquet"
            ):
                with contextlib.suppress(OSError):
                    total += entry.stat().st_size
        return total

    def is_symbol_fragmented(self, library: str, symbol: str) -> bool:
        """Single-file Parquet symbols are always compacted."""
        return False

    def defragment_symbol(
        self,
        library: str,
        symbol: str,
        *,
        prune_previous_versions: bool = True,
        segment_size: int | None = None,
    ) -> None:
        """No-op for single-file Parquet storage."""
        return None
