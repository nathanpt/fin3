"""MarketDataFetcher — main orchestrator for the fin3 library."""

from __future__ import annotations

import contextlib
from datetime import date, datetime, timezone

import pandas as pd
import structlog

from fin3.calendar.exchange import CalendarStrategy
from fin3.config.settings import ClientConfig
from fin3.exceptions import (
    BoundaryMismatchError,
    CostLimitExceededError,
    DQQuarantineError,
)
from fin3.ingest_manifest import LIBRARY_INGEST_DEFAULTS, update_library_manifest
from fin3.metadata.asset_profile import MetadataStore
from fin3.providers import ProviderRegistry
from fin3.quarantine import check_ingest_dq
from fin3.providers.base import DataProvider
from fin3.inspect import LibraryOverview, inspect_library
from fin3.schemas import OHLCV_COLUMNS, AssetType, Resolution, empty_ohlcv, library_name
from fin3.storage.base import StorageBackend, create_storage
from fin3.storage.defrag import DefragReport, defragment_library
from fin3.utils.date_utils import detect_gaps, ensure_utc
from fin3.monitoring.tracker import ResourceTracker
from fin3.utils.validation import validate_raw_provider_data, validate_storage_artifact

logger = structlog.get_logger(__name__)


class MarketDataFetcher:
    """Orchestrates data fetching, storage, validation, and retrieval."""

    _monitor: bool = False

    def __init__(
        self,
        config: ClientConfig,
        *,
        storage: StorageBackend | None = None,
        monitor: bool = False,
    ) -> None:
        """Initialise the fetcher with a client configuration.

        Sets up storage, the provider registry, and the metadata store.
        Logging is not configured automatically — host applications own their
        logging setup (the ``fin3`` CLI calls
        :func:`fin3.utils.logging.configure_logging` explicitly).

        Parameters
        ----------
        config : ClientConfig
            Top-level configuration including storage (Parquet, in-memory,
            LMDB, or MinIO), providers, and lock settings.
        storage : StorageBackend or None
            Optional pre-built storage backend to use instead of constructing
            one via :func:`fin3.storage.create_storage`.
        monitor : bool
            If True, enable ``ResourceTracker`` terminal/tmux monitoring by
            default on :meth:`get_data` calls. Defaults to ``False``.
        """
        self._config = config
        self._storage: StorageBackend = (
            storage if storage is not None else create_storage(config)
        )
        self._providers = ProviderRegistry(config.providers)
        self._metadata = MetadataStore(self._storage)
        self._monitor = monitor

    def get_data(
        self,
        asset_type: AssetType,
        provider: str,
        resolution: Resolution,
        symbols: list[str],
        start: datetime | date,
        end: datetime | date,
        *,
        max_cost: float | None = None,
        defrag: bool = False,
        monitor: bool | None = None,
        **kwargs: object,
    ) -> pd.DataFrame:
        """Fetch OHLCV data, filling gaps from the provider as needed.

        Returns a wide-format DataFrame with ``(symbol, field)`` MultiIndex
        columns and a single aligned UTC DatetimeIndex.

        ``start``/``end`` accept ``datetime.date`` (normalized to UTC
        midnight) or ``datetime.datetime`` (naive treated as UTC, aware
        converted to UTC); every downstream comparison, storage read, and
        provider call sees the normalized aware UTC values.

        Parameters
        ----------
        max_cost : float or None
            If set, estimate total download cost before fetching and raise
            ``CostLimitExceededError`` when the estimate exceeds this limit.
        defrag : bool
            If True, defragment all symbols in the library after gap-filling.
            Useful after bulk operations that create many small segments.
        monitor : bool or None
            Override whether ``ResourceTracker`` monitoring is active for
            this call. When ``None`` (default), uses the fetcher's ``monitor``
            setting (which defaults to ``False``).
        """
        start = _as_utc_datetime(start, "start")
        end = _as_utc_datetime(end, "end")
        _validate_inputs(asset_type, provider, resolution, symbols, start, end)

        lib_name = library_name(asset_type, resolution, provider)
        strategy = asset_type.calendar_strategy

        # Provider-free gap discovery: storage, calendar, and cached lifecycle
        # metadata only. A fully covered range is served without any provider
        # configuration (GitHub issue #12); the provider is resolved only when
        # a gap would actually be fetched.
        candidate_gaps: dict[str, list[tuple[datetime, datetime]]] = {
            symbol: self._symbol_gaps(
                lib_name, symbol, None, asset_type, resolution, start, end
            )
            for symbol in symbols
        }
        prov: DataProvider | None = None
        if any(candidate_gaps.values()):
            # Raises ConfigurationError naming the provider and the fix when a
            # fetch is required but the provider is not configured.
            prov = self._providers.get(provider)

        use_monitor = self._monitor if monitor is None else monitor
        tracker_cm: contextlib.AbstractContextManager[ResourceTracker | None] = (
            ResourceTracker(
                self._storage,
                prov,
                lib_name,
                symbols,
                resolution,
            )
            if use_monitor
            else contextlib.nullcontext()
        )

        with tracker_cm as tracker:
            if (
                max_cost is not None
                and prov is not None
                and hasattr(prov, "estimate_cost")
            ):
                self._check_cost(
                    lib_name,
                    symbols,
                    prov,
                    strategy,
                    asset_type,
                    resolution,
                    start,
                    end,
                    max_cost,
                    tracker,
                )

            for symbol in symbols:
                if tracker is not None:
                    tracker.set_phase(f"fetching {symbol}...")
                if prov is None:
                    # No symbol has candidate gaps: pure storage read.
                    logger.info("core.full_coverage", symbol=symbol)
                    continue
                self._ensure_symbol(
                    lib_name,
                    symbol,
                    prov,
                    candidate_gaps[symbol],
                    strategy,
                    asset_type,
                    resolution,
                    start,
                    end,
                )

            if defrag:
                if tracker is not None:
                    tracker.set_phase("defragmenting...")
                self.defragment(asset_type, provider, resolution, symbols=symbols)

            if tracker is not None:
                tracker.set_phase("reading from storage...")
            per_symbol: dict[str, pd.DataFrame] = {}
            for symbol in symbols:
                df = self._storage.read(lib_name, symbol, date_range=(start, end))
                if df is not None:
                    per_symbol[symbol] = df
                else:
                    per_symbol[symbol] = empty_ohlcv()

            result = _align_symbols(per_symbol)
            if tracker is not None:
                tracker.set_rows(len(result))

        return result

    def inspect(
        self,
        asset_type: AssetType,
        provider: str,
        resolution: Resolution,
        *,
        include_integrity: bool = False,
    ) -> LibraryOverview:
        """Inspect a library and return per-symbol data profiles.

        Provides visibility into what data is stored: date ranges, row counts,
        null bars, and optionally integrity issue counts.

        Parameters
        ----------
        asset_type : AssetType
            Asset type (determines calendar for integrity checks).
        provider : str
            Provider name (e.g. ``"databento"``).
        resolution : Resolution
            Bar resolution.
        include_integrity : bool
            If True, run bar-level integrity checks per symbol.

        Returns
        -------
        LibraryOverview
            Per-symbol profiles and aggregated stats.
        """
        lib_name = library_name(asset_type, resolution, provider)
        strategy = asset_type.calendar_strategy
        return inspect_library(
            self._storage,
            lib_name,
            resolution,
            include_integrity=include_integrity,
            calendar_strategy=strategy,
            asset_type=asset_type,
        )

    def defragment(
        self,
        asset_type: AssetType,
        provider: str,
        resolution: Resolution,
        *,
        symbols: list[str] | None = None,
        dry_run: bool = False,
    ) -> DefragReport:
        """Defragment symbols in a library to compact data segments.

        Parameters
        ----------
        asset_type : AssetType
        provider : str
        resolution : Resolution
        symbols : list[str] or None
            Symbols to defragment. None defragments all symbols in the library.
        dry_run : bool
            If True, only report fragmentation without performing compaction.

        Returns
        -------
        DefragReport
        """
        lib_name = library_name(asset_type, resolution, provider)
        return defragment_library(
            self._storage,
            lib_name,
            symbols=symbols,
            dry_run=dry_run,
        )

    def _symbol_gaps(
        self,
        lib_name: str,
        symbol: str,
        provider: DataProvider | None,
        asset_type: AssetType,
        resolution: Resolution,
        start: datetime,
        end: datetime,
    ) -> list[tuple[datetime, datetime]]:
        """Compute gaps for *symbol* after IPO/delist clamping.

        ``provider=None`` restricts the computation to storage and cached
        lifecycle metadata (no ref API / discovery bootstrap).
        """
        strategy = asset_type.calendar_strategy
        ipo_date, delist_date = self._metadata.bootstrap_metadata(
            symbol,
            provider,
            start,
            end,
            resolution=resolution,
            calendar=strategy,
        )

        eff_start, eff_end = start, end
        if ipo_date is not None:
            ipo_ts = ensure_utc(ipo_date).to_pydatetime()
            if ipo_ts > start:
                eff_start = ipo_ts
        if delist_date is not None:
            delist_ts = ensure_utc(delist_date).to_pydatetime()
            if delist_ts < end:
                eff_end = delist_ts

        if eff_start >= eff_end:
            return []

        existing = self._storage.read(lib_name, symbol, date_range=(eff_start, eff_end))
        return detect_gaps(existing, eff_start, eff_end, asset_type, resolution)

    def _check_cost(
        self,
        lib_name: str,
        symbols: list[str],
        provider: DataProvider,
        strategy: CalendarStrategy,
        asset_type: AssetType,
        resolution: Resolution,
        start: datetime,
        end: datetime,
        max_cost: float,
        tracker: ResourceTracker | None = None,
    ) -> None:
        """Estimate total download cost and raise if it exceeds *max_cost*.

        ``detect_gaps`` chunks large ranges into many small gaps (to bound
        per-fetch memory), so a single symbol's forward range can produce
        dozens of chunks. Calling the provider cost API once per chunk means
        thousands of sequential HTTP calls for a multi-symbol backfill, which
        is pathologically slow (Databento throttles the metadata endpoint
        under rapid repeated calls).

        Cost is billed over the requested range, so we collapse each symbol's
        gaps to their union span and make a single cost call per symbol. This
        is a conservative ceiling: if a symbol has interior holes (ranges we
        already have), the union span slightly over-counts them — the safe
        direction for an upper-limit check.
        """
        total_cost = 0.0
        n = len(symbols)
        for i, symbol in enumerate(symbols, 1):
            if tracker is not None:
                tracker.set_phase(f"estimating cost {i}/{n}: {symbol}")
            gaps = self._symbol_gaps(
                lib_name, symbol, provider, asset_type, resolution, start, end
            )
            if not gaps:
                continue
            # One cost call over the union span of this symbol's gaps.
            gap_start = min(gs for gs, _ in gaps)
            gap_end = max(ge for _, ge in gaps)
            total_cost += provider.estimate_cost(  # type: ignore[attr-defined]
                symbol=symbol,
                start=gap_start,
                end=gap_end,
                resolution=resolution,
                asset_type=asset_type,
            )

        if tracker is not None:
            tracker.set_phase("cost estimate complete")

        logger.info(
            "core.cost_estimate",
            total_cost=total_cost,
            max_cost=max_cost,
        )
        if total_cost > max_cost:
            raise CostLimitExceededError(
                f"Estimated cost ${total_cost:.2f} exceeds max_cost ${max_cost:.2f}",
                estimated_cost=total_cost,
                max_cost=max_cost,
            )

    def _ensure_symbol(
        self,
        lib_name: str,
        symbol: str,
        provider: DataProvider,
        candidate_gaps: list[tuple[datetime, datetime]],
        strategy: CalendarStrategy,
        asset_type: AssetType,
        resolution: Resolution,
        start: datetime,
        end: datetime,
    ) -> None:
        """Ensure *symbol* has full coverage for [start, end] in the library.

        *candidate_gaps* is the provider-free gap discovery from ``get_data``;
        it is non-empty only when *provider* was resolved. Gaps are re-detected
        under the per-symbol lock with the provider so the lifecycle-bound
        bootstrap (ref API / discovery) can clamp the window to the symbol's
        listed lifetime — dropping candidate gaps that precede the IPO or
        follow delisting — before anything is fetched.
        """
        if not candidate_gaps:
            logger.info("core.full_coverage", symbol=symbol)
            return

        with self._storage.lock_symbol(lib_name, symbol):
            gaps = self._symbol_gaps(
                lib_name, symbol, provider, asset_type, resolution, start, end
            )

            if not gaps:
                logger.info("core.full_coverage", symbol=symbol)
                return

            logger.info("core.gaps_found", symbol=symbol, gap_count=len(gaps))

            for gap_start, gap_end in gaps:
                self._fill_gap(
                    lib_name,
                    symbol,
                    provider,
                    strategy,
                    resolution,
                    gap_start,
                    gap_end,
                    asset_type=asset_type,
                )

    def _fill_gap(
        self,
        lib_name: str,
        symbol: str,
        provider: DataProvider,
        strategy: CalendarStrategy,
        resolution: Resolution,
        gap_start: datetime,
        gap_end: datetime,
        asset_type: AssetType | None = None,
    ) -> None:
        """Fetch, validate, reindex, and store data for a single gap."""
        raw_df = provider.fetch(
            symbol=symbol,
            start=gap_start,
            end=gap_end,
            resolution=resolution,
            asset_type=asset_type,
        )

        is_new = not self._storage.has_symbol(lib_name, symbol)

        if raw_df.empty and is_new:
            logger.info(
                "core.no_data_new_symbol",
                symbol=symbol,
                gap_start=gap_start.isoformat(),
                gap_end=gap_end.isoformat(),
            )
            return

        grid = strategy.generate_grid(
            ensure_utc(gap_start),
            ensure_utc(gap_end),
            resolution,
        )

        dq_high = check_ingest_dq(
            self._storage,
            raw_df,
            library=lib_name,
            symbol=symbol,
        )
        reindexed = _prepare_ohlcv(raw_df, grid, resolution, asset_type=asset_type)
        if dq_high:
            raise DQQuarantineError(
                f"ingest DQ blocked publication for {lib_name}/{symbol}: "
                + ", ".join(record.record_id for record in dq_high),
                records=dq_high,
            )

        metadata = _write_metadata(symbol, provider, gap_start, gap_end)

        if is_new:
            self._storage.write(lib_name, symbol, reindexed, metadata=metadata)
        else:
            self._storage.update(
                lib_name,
                symbol,
                reindexed,
                date_range=(gap_start, gap_end),
                metadata=metadata,
            )
        if lib_name in LIBRARY_INGEST_DEFAULTS:
            update_library_manifest(
                self._storage, lib_name, event_start=gap_start
            )

        logger.info(
            "core.gap_filled",
            symbol=symbol,
            gap_start=gap_start.isoformat(),
            gap_end=gap_end.isoformat(),
            rows=len(reindexed),
            operation="write" if is_new else "update",
        )


def _prepare_ohlcv(
    raw_df: pd.DataFrame,
    grid: pd.DatetimeIndex,
    resolution: Resolution,
    *,
    asset_type: AssetType | None = None,
) -> pd.DataFrame:
    """Prepare raw provider data for storage against *grid*.

    Shared by ``_fill_gap`` and the manifest runner. Retains the exact
    ``_fill_gap`` pipeline order: finer-resolution aggregation (skipped for a
    single raw bar, which has no meaningful median spacing), Stage-1 raw
    validation, timestamp snapping to the grid, reindex padding, Stage-2
    artifact validation, and the boundary check. ``asset_type`` selects the
    volume interpretation for both validation stages.
    """
    # Aggregate if provider returns finer-grained bars than requested
    # (e.g. 1m bars for a 5m/15m resolution, or 1h bars for 4h).
    if not raw_df.empty and len(raw_df) > 1:
        raw_df = _aggregate_bars(raw_df, resolution)

    validate_raw_provider_data(raw_df, resolution, asset_type=asset_type)

    # Providers may return bars at timestamps that don't align with the
    # calendar grid (e.g. daily bars at midnight UTC vs market-open,
    # or hourly bars at whole-hour UTC vs market-open offsets).
    # Snap the raw data to the grid's timestamps so reindexing aligns.
    if not raw_df.empty and len(grid) > 0:
        raw_df = _snap_to_grid(raw_df, grid, resolution)

    reindexed = _reindex(raw_df, grid)

    validate_storage_artifact(reindexed, resolution, asset_type=asset_type)

    _assert_boundary(reindexed, grid)

    return reindexed


def _as_utc_datetime(value: object, name: str) -> datetime:
    """Normalize a caller-supplied range endpoint to an aware UTC datetime.

    Accepts ``datetime.date`` (→ UTC midnight) and ``datetime.datetime``
    (naive → UTC, aware → converted to UTC). Anything else — including ISO
    strings, which ``get_data`` deliberately does not parse — raises
    ``TypeError`` naming the argument.
    """
    if isinstance(value, datetime):
        return ensure_utc(value).to_pydatetime()
    if isinstance(value, date):
        return ensure_utc(pd.Timestamp(value)).to_pydatetime()
    raise TypeError(
        f"{name} must be a datetime.date or datetime.datetime, "
        f"got {type(value).__name__}"
    )


def _validate_inputs(
    asset_type: AssetType,
    provider: str,
    resolution: Resolution,
    symbols: list[str],
    start: datetime,
    end: datetime,
) -> None:
    if asset_type in (AssetType.INDEX_US, AssetType.RATES_US) and resolution is not Resolution.ONE_DAY:
        raise ValueError(f"{asset_type.value} supports only resolution 1d")
    if asset_type is AssetType.OPTIONS:
        raise ValueError("options datasets use OptionsDataFetcher")
    if not symbols:
        raise ValueError("symbols must be a non-empty list")
    # Reject obviously-invalid symbols (e.g. "...", "???", "---") early with a
    # clear message rather than letting them flow to the provider as a cryptic
    # API error. Every legitimate ticker / instrument id contains at least one
    # alphanumeric character across all supported conventions (AAPL, BRK.B,
    # "BRK B" for ARCX.PILLAR CMS, BTC-USD, ES.n.0, ...).
    invalid = [s for s in symbols if not any(c.isalnum() for c in s)]
    if invalid:
        raise ValueError(
            f"invalid symbol(s): {invalid} "
            "(symbols must contain at least one letter or digit)"
        )
    if start >= end:
        raise ValueError(f"start ({start}) must be before end ({end})")


def _reindex(df: pd.DataFrame, grid: pd.DatetimeIndex) -> pd.DataFrame:
    """Reindex *df* against *grid*, padding missing bars with volume=0, OHLC=NaN."""
    if df.empty:
        result = pd.DataFrame(index=grid, columns=list(OHLCV_COLUMNS))
        result["volume"] = 0.0
        for col in ("open", "high", "low", "close"):
            result[col] = float("nan")
        return result

    cols = [c for c in OHLCV_COLUMNS if c in df.columns]
    df = df[cols].copy()

    reindexed = df.reindex(grid)
    reindexed["volume"] = reindexed["volume"].fillna(0).astype(float)
    for col in ("open", "high", "low", "close"):
        if col in reindexed.columns:
            reindexed[col] = reindexed[col].astype(float)

    return reindexed


def _aggregate_bars(df: pd.DataFrame, resolution: Resolution) -> pd.DataFrame:
    """Aggregate finer-grained bars up to the target resolution.

    Some providers always return a fixed schema (e.g. 1m bars) regardless of
    the requested resolution. This detects when raw data is finer than target
    and resamples using proper OHLCV aggregation:
      open=first, high=max, low=min, close=last, volume=sum
    """
    target_freq = resolution.timedelta_alias
    raw_spacing = pd.Series(df.index).diff().dropna().median()
    target_td = pd.Timedelta(target_freq)

    # Only aggregate if raw data is meaningfully finer than target
    if pd.Timedelta(raw_spacing) >= target_td:
        return df

    resampled = df.resample(target_freq).agg(
        {
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "volume": "sum",
        }
    )
    # Drop any bins that are all-NaN (gaps between sessions)
    resampled = resampled.dropna(subset=["close"])
    return resampled


def _snap_to_grid(
    df: pd.DataFrame, grid: pd.DatetimeIndex, resolution: Resolution
) -> pd.DataFrame:
    """Snap provider timestamps to the calendar grid.

    Providers return bars at timestamps that may not match the grid convention:
    - Daily: midnight UTC -> market-open (e.g. 14:30 UTC for NYSE)
    - Intraday: whole-hour UTC -> market-open offsets (e.g. 14:30, 15:30, ...)
    """
    if grid.empty or df.empty:
        return df.copy()

    df = df.copy()

    if resolution == Resolution.ONE_DAY:
        # Exact date-based mapping for daily bars
        grid_dates = {ts.normalize(): ts for ts in grid}
        new_index = []
        for ts in df.index:
            normalized = (
                ts.tz_convert("UTC").normalize()
                if ts.tz is not None
                else pd.Timestamp(ts).tz_localize("UTC").normalize()
            )
            grid_ts = grid_dates.get(normalized)
            new_index.append(grid_ts if grid_ts is not None else ts)
        df.index = pd.DatetimeIndex(new_index)
        return df

    # Intraday: nearest-neighbor alignment with tolerance
    if len(grid) < 2:
        # Single grid point: snap everything within tolerance = resolution
        tolerance = pd.Timedelta(resolution.timedelta_alias) / 2
    else:
        median_spacing = pd.Series(grid).diff().dropna().median()
        tolerance = median_spacing / 2

    grid_idx = grid.get_indexer(df.index, method="nearest", tolerance=tolerance)
    new_index = []
    used_grid_positions: set[int] = set()
    for i, pos in enumerate(grid_idx):
        pos_int = int(pos)
        if pos_int == -1 or pos_int in used_grid_positions:
            # No nearby grid point, or collision — keep original timestamp
            # (will become a null row after reindex)
            new_index.append(df.index[i])
        else:
            new_index.append(grid[pos_int])
            used_grid_positions.add(pos_int)

    df.index = pd.DatetimeIndex(new_index)
    # Drop duplicate index entries (keep first) to avoid reindex issues
    df = df[~df.index.duplicated(keep="first")]
    return df


def _assert_boundary(df: pd.DataFrame, grid: pd.DatetimeIndex) -> None:
    """Assert that reindexed data exactly covers the grid."""
    if df.empty or grid.empty:
        return
    actual_start = df.index[0]
    actual_end = df.index[-1]
    expected_start = grid[0]
    expected_end = grid[-1]
    if actual_start != expected_start or actual_end != expected_end:
        raise BoundaryMismatchError(
            f"Boundary mismatch: expected [{expected_start}, {expected_end}], "
            f"got [{actual_start}, {actual_end}]",
            expected_start=expected_start,
            expected_end=expected_end,
            actual_start=actual_start,
            actual_end=actual_end,
        )


def _align_symbols(per_symbol: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Align all symbol DataFrames to a union DatetimeIndex with MultiIndex columns."""
    if not per_symbol:
        return pd.DataFrame()

    union_index = pd.DatetimeIndex([], tz="UTC")
    for df in per_symbol.values():
        union_index = union_index.union(df.index)  # type: ignore[arg-type]

    if len(union_index) == 0:
        # No bars anywhere: keep the (symbol, field) column contract instead of
        # returning a bare, column-less frame (e.g. weekend-only requests).
        return pd.DataFrame(
            index=pd.DatetimeIndex([], tz="UTC"),
            columns=pd.MultiIndex.from_product([list(per_symbol), list(OHLCV_COLUMNS)]),
        )

    aligned: dict[str, pd.DataFrame] = {}
    for symbol, df in per_symbol.items():
        reindexed = df.reindex(union_index)
        reindexed.columns = pd.MultiIndex.from_product(
            [[symbol], list(reindexed.columns)]
        )
        aligned[symbol] = reindexed

    if len(aligned) == 1:
        return list(aligned.values())[0]

    return pd.concat(list(aligned.values()), axis=1).sort_index(axis=1)


def _write_metadata(
    symbol: str, provider: object, gap_start: datetime, gap_end: datetime
) -> dict[str, str]:
    return {
        "downloaded_at": datetime.now(timezone.utc).isoformat(),
        "provider": type(provider).__name__,
        "symbol": symbol,
        "date_range": f"{gap_start.isoformat()}/{gap_end.isoformat()}",
    }
