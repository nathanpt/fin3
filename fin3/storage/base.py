"""Storage backend protocol, factory, and shared DataFrame operations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, ContextManager, Protocol, runtime_checkable

import pandas as pd

from fin3.exceptions import ConfigurationError, StorageError

if TYPE_CHECKING:
    from fin3.config.settings import ClientConfig
    from fin3.ingest_manifest import IngestManifest


@dataclass(frozen=True)
class StorageMetadata:
    """Metadata plus storage version read without loading symbol data."""

    metadata: object
    version: int


@dataclass(frozen=True)
class StorageSnapshot:
    """One version-consistent data, metadata, and version triple."""

    data: pd.DataFrame
    metadata: object
    version: int


@runtime_checkable
class StorageBackend(Protocol):
    """Protocol implemented by all fin3 storage backends.

    Backends manage logical *libraries* (e.g. ``equities-1d-yahoo``) holding
    per-symbol pandas DataFrames with optional JSON-compatible metadata.
    Read methods are strictly read-only and never create directories, buckets,
    or libraries on absence.
    """

    def lock_symbol(self, library: str, symbol: str) -> ContextManager[None]:
        """Acquire a per-(library, symbol) advisory write lock."""
        ...

    def has_library(self, name: str) -> bool:
        """Return True when *name* already exists (strictly read-only)."""
        ...

    def ensure_library(self, name: str) -> None:
        """Create library *name* if it does not already exist."""
        ...

    def read_with_metadata(
        self,
        library: str,
        symbol: str,
        date_range: tuple[datetime | None, datetime | None] | None = None,
        columns: list[str] | None = None,
    ) -> tuple[pd.DataFrame, object] | None:
        """Read data and metadata atomically; returns None if absent."""
        ...

    def read_metadata(
        self,
        library: str,
        symbol: str,
        *,
        version: int | None = None,
    ) -> StorageMetadata | None:
        """Read metadata and version without loading data; None if absent.

        When *version* is provided, the symbol's current version must equal
        it; a different current version raises
        :class:`~fin3.exceptions.SnapshotVersionChangedError`.
        """
        ...

    def read_snapshot(
        self,
        library: str,
        symbol: str,
        date_range: tuple[datetime | None, datetime | None] | None = None,
        columns: list[str] | None = None,
        *,
        version: int | None = None,
    ) -> StorageSnapshot | None:
        """Read data, metadata, and version from one consistent snapshot.

        Returns ``None`` when the library or symbol is absent. When *version*
        is provided, the read is pinned to that version and any current
        version mismatch raises
        :class:`~fin3.exceptions.SnapshotVersionChangedError`.
        """
        ...

    def read_library_manifest(self, library: str) -> IngestManifest | None:
        """Read a library's bitemporal ingest manifest strictly read-only."""
        ...

    def read(
        self,
        library: str,
        symbol: str,
        date_range: tuple[datetime | None, datetime | None] | None = None,
        columns: list[str] | None = None,
    ) -> pd.DataFrame | None:
        """Read data for *symbol* from *library*; returns None if absent."""
        ...

    def write(
        self,
        library: str,
        symbol: str,
        data: pd.DataFrame,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Write (create or overwrite) *data* and optional *metadata* for *symbol*."""
        ...

    def update(
        self,
        library: str,
        symbol: str,
        data: pd.DataFrame,
        date_range: tuple[datetime, datetime],
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Replace existing rows in inclusive *date_range* with *data*."""
        ...

    def delete_symbol(self, library: str, symbol: str) -> None:
        """Delete *symbol* from *library*."""
        ...

    def list_symbols(self, library: str) -> list[str]:
        """Return sorted symbol names stored in *library* (empty if absent)."""
        ...

    def has_symbol(self, library: str, symbol: str) -> bool:
        """Return True if *symbol* exists in *library* (strictly read-only)."""
        ...

    def get_symbol_size(self, library: str, symbol: str) -> int:
        """Return storage size in bytes for *symbol* (0 if absent)."""
        ...

    def get_segment_count(self, library: str, symbol: str) -> int:
        """Return the segment/file count for *symbol* (0 if absent)."""
        ...

    def get_library_size(self, library: str) -> int:
        """Return total storage size in bytes for *library* (0 if absent)."""
        ...

    def is_symbol_fragmented(self, library: str, symbol: str) -> bool:
        """Return True if *symbol* warrants compaction (False if absent/unsupported)."""
        ...

    def defragment_symbol(
        self,
        library: str,
        symbol: str,
        *,
        prune_previous_versions: bool = True,
        segment_size: int | None = None,
    ) -> None:
        """Compact *symbol* segments if supported; no-op otherwise."""
        ...


def create_storage(config: ClientConfig) -> StorageBackend:
    """Create the appropriate :class:`StorageBackend` for *config*.

    Routes ``parquet://<path>`` to :class:`~fin3.storage.parquet.ParquetStorage`,
    ``mem://`` to :class:`~fin3.storage.memory.MemoryStorage`, and ``lmdb://``
    or ``minio`` to :class:`~fin3.storage.arctic.ArcticStorage` (requires the
    optional ``fin3[arcticdb]`` extra).
    """
    if config.storage_uri is not None:
        if config.storage_uri == "mem://":
            from fin3.storage.memory import MemoryStorage

            return MemoryStorage(lock=None)
        if config.storage_uri.startswith("parquet://"):
            path = config.storage_uri[len("parquet://") :]
            if not path.strip():
                raise ConfigurationError(
                    "Invalid storage_uri: 'parquet://' requires a non-empty path."
                )
            from fin3.storage.parquet import ParquetStorage

            return ParquetStorage(path, lock=config.lock)
        if config.storage_uri.startswith("lmdb://"):
            path = config.storage_uri[len("lmdb://") :]
            if not path.strip():
                raise ConfigurationError(
                    "Invalid storage_uri: 'lmdb://' requires a non-empty path."
                )
            from fin3.storage.arctic import ArcticStorage

            return ArcticStorage.from_lmdb(path, lock=None)
        raise ConfigurationError(
            f"Unsupported storage_uri {config.storage_uri!r}: "
            "expected 'parquet://<path>', 'mem://', or 'lmdb://<path>'."
        )
    if config.minio is not None:
        from fin3.storage.arctic import ArcticStorage

        return ArcticStorage(config.minio, lock=config.lock)
    raise ConfigurationError(
        "ClientConfig must specify either 'minio' or 'storage_uri'."
    )


# ---------------------------------------------------------------------------
# Shared pure-pandas frame helpers for ParquetStorage and MemoryStorage
# ---------------------------------------------------------------------------


def _normalize_timestamp(dt: datetime, tz: Any) -> pd.Timestamp:
    """Align *dt* to the timezone of a DatetimeIndex (*tz* may be None)."""
    ts = pd.Timestamp(dt)
    if tz is not None:
        if ts.tz is None:
            return ts.tz_localize("UTC").tz_convert(tz)
        return ts.tz_convert(tz)
    if ts.tz is not None:
        return ts.tz_convert("UTC").tz_localize(None)
    return ts


def slice_date_range(
    df: pd.DataFrame,
    date_range: tuple[datetime | None, datetime | None] | None,
    *,
    library: str,
    symbol: str,
) -> pd.DataFrame:
    """Filter *df* by inclusive *date_range* matching ArcticDB semantics."""
    if date_range is None:
        return df

    start, end = date_range
    if start is None and end is None:
        return df

    if isinstance(df.index, pd.DatetimeIndex):
        if df.empty:
            return df
        mask = pd.Series(True, index=df.index)
        if start is not None:
            start_ts = _normalize_timestamp(start, df.index.tz)
            mask &= df.index >= start_ts
        if end is not None:
            end_ts = _normalize_timestamp(end, df.index.tz)
            mask &= df.index <= end_ts
        return df.loc[mask]

    if isinstance(df.index, pd.MultiIndex) and isinstance(
        df.index.levels[0], pd.DatetimeIndex
    ):
        if df.empty:
            return df
        level0_raw = df.index.get_level_values(0)
        if not isinstance(level0_raw, pd.DatetimeIndex):  # pragma: no cover
            raise StorageError(
                f"date_range filtering on {library}/{symbol} requires a DatetimeIndex"
            )
        tz = level0_raw.tz
        mask_arr = pd.Series(True, index=range(len(df)))
        if start is not None:
            start_ts = _normalize_timestamp(start, tz)
            mask_arr &= level0_raw >= start_ts
        if end is not None:
            end_ts = _normalize_timestamp(end, tz)
            mask_arr &= level0_raw <= end_ts
        return df.loc[mask_arr.to_numpy()]

    raise StorageError(
        f"date_range filtering on {library}/{symbol} requires a DatetimeIndex"
    )


def select_columns(
    df: pd.DataFrame,
    columns: list[str] | None,
    *,
    library: str,
    symbol: str,
) -> pd.DataFrame:
    """Project *columns* from *df*, raising StorageError on unknown columns."""
    if columns is None:
        return df
    missing = [col for col in columns if col not in df.columns]
    if missing:
        raise StorageError(
            f"Requested column(s) {missing!r} not found in {library}/{symbol}"
        )
    return df[columns]


def apply_range_update(
    existing: pd.DataFrame | None,
    new_data: pd.DataFrame,
    date_range: tuple[datetime, datetime],
    *,
    library: str,
    symbol: str,
) -> pd.DataFrame:
    """Replace rows in inclusive *date_range* of *existing* with *new_data*."""
    if existing is None or existing.empty:
        if isinstance(new_data.index, pd.DatetimeIndex):
            return new_data.sort_index()
        return new_data.copy()

    if not isinstance(existing.index, pd.DatetimeIndex):
        raise StorageError(
            f"Range update on {library}/{symbol} requires a DatetimeIndex"
        )
    if not isinstance(new_data.index, pd.DatetimeIndex):
        raise StorageError(
            f"Range update data for {library}/{symbol} must have a DatetimeIndex"
        )

    start, end = date_range
    start_ts = _normalize_timestamp(start, existing.index.tz)
    end_ts = _normalize_timestamp(end, existing.index.tz)

    keep_mask = (existing.index < start_ts) | (existing.index > end_ts)
    kept = existing.loc[keep_mask]

    if kept.empty and new_data.empty:
        result = new_data.copy()
    elif kept.empty:
        result = new_data.sort_index().copy()
    elif new_data.empty:
        result = kept.sort_index().copy()
    else:
        aligned_new = new_data
        if existing.index.tz is not None and new_data.index.tz is None:
            aligned_new = new_data.copy()
            aligned_new.index = new_data.index.tz_localize("UTC").tz_convert(
                existing.index.tz
            )
        elif existing.index.tz is not None and new_data.index.tz != existing.index.tz:
            aligned_new = new_data.copy()
            aligned_new.index = new_data.index.tz_convert(existing.index.tz)
        elif existing.index.tz is None and new_data.index.tz is not None:
            aligned_new = new_data.copy()
            aligned_new.index = new_data.index.tz_convert("UTC").tz_localize(None)

        combined = pd.concat([kept, aligned_new])
        combined = combined[~combined.index.duplicated(keep="last")]
        result = combined.sort_index()

    result.index.name = existing.index.name
    return result
