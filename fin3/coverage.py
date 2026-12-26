"""Read-only daily bar coverage report builder and query helpers.

Computes a deterministic :class:`~fin3.coverage_schemas.CoverageReport` on
demand from stored canonical daily OHLCV bars, the exchange/continuous
calendar, and optional ``fin3-metadata`` lifecycle rows. Never writes,
updates, deletes, or defragments storage.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal

import exchange_calendars
import pandas as pd

from fin3.coverage_schemas import (
    COVERAGE_GENERATOR,
    CoverageFlag,
    CoverageReason,
    CoverageReport,
    CoverageStatus,
    CoverageTotals,
    SessionCoverageRecord,
    SymbolCoverageSummary,
    canonical_sha256,
    compute_report_id,
)
from fin3.exceptions import CoverageError
from fin3.metadata.asset_profile import MetadataStore
from fin3.schemas import OHLCV_COLUMNS, AssetType, Resolution, observation_mask
from fin3.storage.arctic import ArcticStorage

_DAILY_LIBRARY_RE = re.compile(
    r"^([a-z]+)-1d-([A-Za-z0-9][A-Za-z0-9_.-]*)$"
)
_DAILY_LIBRARY_PREFIXES: dict[str, AssetType] = {
    "equities": AssetType.EQUITY_US,
    "indices": AssetType.INDEX_US,
    "rates": AssetType.RATES_US,
    "crypto": AssetType.CRYPTO,
    "futures": AssetType.FUTURES,
}


def _meta_date(value: Any) -> date | None:
    if value is None or bool(pd.isna(value)):
        return None
    ts = pd.Timestamp(value)
    if ts.tz is not None:
        ts = ts.tz_convert("UTC")
    return ts.date()


def _meta_utc_iso(value: Any) -> str | None:
    if value is None or bool(pd.isna(value)):
        return None
    ts = pd.Timestamp(value)
    if ts.tz is None:
        ts = ts.tz_localize("UTC")
    else:
        ts = ts.tz_convert("UTC")
    return ts.isoformat().replace("+00:00", "Z")


def _validate_daily_frame(
    df: pd.DataFrame | None, *, library: str, symbol: str
) -> pd.DataFrame:
    if df is None:
        raise CoverageError(
            f"listed symbol {symbol!r} in {library!r} returned no frame"
        )
    if not isinstance(df.index, pd.DatetimeIndex):
        raise CoverageError(
            f"symbol {symbol!r} in {library!r} must have a DatetimeIndex"
        )
    if len(df.index) > 0:
        if df.index.tz is None or str(df.index.tz) != "UTC":
            raise CoverageError(
                f"symbol {symbol!r} in {library!r} index must be UTC-aware"
            )
    elif df.index.tz is not None and str(df.index.tz) != "UTC":
        # ArcticDB strips tz from an empty DatetimeIndex on readback; an
        # empty frame has no timestamps to timezone, but reject non-UTC tz.
        raise CoverageError(
            f"symbol {symbol!r} in {library!r} index must be UTC-aware"
        )
    if not df.index.is_monotonic_increasing:
        raise CoverageError(
            f"symbol {symbol!r} in {library!r} index must be sorted"
        )
    if not df.index.is_unique:
        raise CoverageError(
            f"symbol {symbol!r} in {library!r} index must be unique"
        )
    if tuple(df.columns) != OHLCV_COLUMNS:
        raise CoverageError(
            f"symbol {symbol!r} in {library!r} must have exact ordered columns "
            f"{OHLCV_COLUMNS!r}"
        )
    return df


def _expected_session(
    stored: int, observed: int
) -> tuple[CoverageStatus, CoverageReason, tuple[CoverageFlag, ...]]:
    if observed > 0:
        status = CoverageStatus.OBSERVED
        reason = CoverageReason.COMPLETE
    elif stored == 0:
        status = CoverageStatus.MISSING
        reason = CoverageReason.ABSENT_ROW
    else:
        status = CoverageStatus.MISSING
        reason = CoverageReason.PADDING_ONLY
    flags: tuple[CoverageFlag, ...] = (
        (CoverageFlag.EXCESS_ROWS,) if stored > 1 or observed > 1 else ()
    )
    return status, reason, flags


def _classify_session(
    session: date,
    *,
    is_calendar_session: bool,
    stored: int,
    observed: int,
    ipo: date | None,
    delist: date | None,
    first_obs: date | None,
    last_obs: date | None,
) -> tuple[CoverageStatus, CoverageReason, tuple[CoverageFlag, ...]]:
    if not is_calendar_session:
        return CoverageStatus.OFF_CALENDAR, CoverageReason.STORED_OFF_CALENDAR, ()
    if ipo is not None and session < ipo:
        return (
            CoverageStatus.PRE_LISTING,
            CoverageReason.BEFORE_IPO,
            (CoverageFlag.OBSERVED_BEFORE_IPO,) if observed > 0 else (),
        )
    if delist is not None and session > delist:
        return (
            CoverageStatus.POST_DELISTING,
            CoverageReason.AFTER_DELIST,
            (CoverageFlag.OBSERVED_AFTER_DELIST,) if observed > 0 else (),
        )
    if first_obs is None:
        if ipo is not None or delist is not None:
            return _expected_session(stored, observed)
        return CoverageStatus.UNKNOWN_LIFECYCLE, CoverageReason.NO_OBSERVATIONS, ()
    if session < first_obs:
        if ipo is not None and session >= ipo:
            return _expected_session(stored, observed)
        return CoverageStatus.UNKNOWN_LIFECYCLE, CoverageReason.IPO_UNKNOWN, ()
    if last_obs is not None and session > last_obs:
        if delist is not None and session <= delist:
            return _expected_session(stored, observed)
        return CoverageStatus.UNKNOWN_LIFECYCLE, CoverageReason.DELIST_UNKNOWN, ()
    return _expected_session(stored, observed)


def build_coverage_report(
    storage: ArcticStorage,
    library: str,
    window_start: date,
    window_end: date,
    *,
    lifecycle_source: Literal["fin3-metadata", "none"] = "fin3-metadata",
) -> CoverageReport:
    """Build an immutable read-only coverage report for a daily bar library."""
    if (
        not isinstance(window_start, date)
        or isinstance(window_start, datetime)
        or not isinstance(window_end, date)
        or isinstance(window_end, datetime)
    ):
        raise CoverageError(
            "window_start and window_end must be datetime.date (not datetime)"
        )
    if window_start > window_end:
        raise CoverageError("window_start must be <= window_end")

    match = _DAILY_LIBRARY_RE.fullmatch(library)
    if match is None:
        raise CoverageError(
            f"library {library!r} is not a supported canonical daily bar library"
        )
    asset_type = _DAILY_LIBRARY_PREFIXES.get(match.group(1))
    if asset_type is None:
        raise CoverageError(
            f"library {library!r} is not a supported canonical daily bar library"
        )

    resolution = Resolution.ONE_DAY
    calendar_obj: Any = None
    calendar_version: str | None
    observation_rule: Literal["volume_positive", "close_non_null"]
    window_sessions: list[date]
    if asset_type is AssetType.CRYPTO:
        calendar_id = "continuous"
        calendar_version = None
        observation_rule = "volume_positive"
        window_sessions = [
            pd.Timestamp(ts).date()
            for ts in pd.date_range(
                pd.Timestamp(window_start, tz="UTC"),
                pd.Timestamp(window_end, tz="UTC"),
                freq="1D",
                tz="UTC",
            )
        ]
    else:
        mic = asset_type.mic_code
        if mic is None:
            raise CoverageError(
                f"library {library!r} is not a supported canonical daily bar library"
            )
        calendar_id = mic
        calendar_obj = exchange_calendars.get_calendar(mic)
        calendar_version = exchange_calendars.__version__
        observation_rule = (
            "close_non_null"
            if asset_type in (AssetType.INDEX_US, AssetType.RATES_US)
            else "volume_positive"
        )
        window_sessions = [
            pd.Timestamp(session).date()
            for session in calendar_obj.sessions_in_range(
                pd.Timestamp(window_start), pd.Timestamp(window_end)
            )
        ]
    if not window_sessions:
        raise CoverageError(
            f"window [{window_start.isoformat()}, {window_end.isoformat()}] "
            f"contains no {calendar_id} sessions"
        )

    symbols = sorted(storage.list_symbols(library))
    symbol_count = len(symbols)
    metadata_store: MetadataStore | None = (
        MetadataStore(storage) if lifecycle_source == "fin3-metadata" else None
    )
    source_symbol_rows: list[dict[str, Any]] = []
    lifecycle_digest_rows: list[dict[str, Any]] = []
    summaries_list: list[SymbolCoverageSummary] = []
    all_records: list[SessionCoverageRecord] = []
    w_session_set = set(window_sessions)

    for symbol in symbols:
        frame = _validate_daily_frame(
            storage.read(library, symbol), library=library, symbol=symbol
        )

        lifecycle_present = False
        ipo: date | None = None
        delist: date | None = None
        discovered_iso: str | None = None
        if metadata_store is not None:
            bounds = metadata_store.get_lifecycle_bounds(symbol)
            if bounds is not None:
                lifecycle_present = True
                ipo = _meta_date(bounds.get("ipo_date"))
                delist = _meta_date(bounds.get("delist_date"))
                if ipo is not None and delist is not None and ipo > delist:
                    raise CoverageError(
                        f"symbol {symbol!r} has ipo_date after delist_date"
                    )
                discovered_iso = _meta_utc_iso(bounds.get("discovered_at"))
        lifecycle_digest_rows.append(
            {
                "symbol": symbol,
                "present": lifecycle_present,
                "ipo_date": ipo.isoformat() if ipo is not None else None,
                "delist_date": delist.isoformat() if delist is not None else None,
                "discovered_at": discovered_iso,
            }
        )

        obs = observation_mask(frame, asset_type=asset_type).to_numpy(dtype=bool)
        groups: dict[date, list[int]] = {}
        if asset_type is not AssetType.CRYPTO:
            if len(frame) > 0:
                lo = min(window_start, pd.Timestamp(frame.index[0]).date()) - timedelta(
                    days=10
                )
                hi = max(window_end, pd.Timestamp(frame.index[-1]).date()) + timedelta(
                    days=10
                )
            else:
                lo = window_start - timedelta(days=10)
                hi = window_end + timedelta(days=10)
            interval_sessions = calendar_obj.sessions_in_range(
                pd.Timestamp(lo), pd.Timestamp(hi)
            )
            labels = [pd.Timestamp(s).date() for s in interval_sessions]
            opens = [
                pd.Timestamp(calendar_obj.session_open(s)) for s in interval_sessions
            ]
            closes = [
                pd.Timestamp(calendar_obj.session_close(s)) for s in interval_sessions
            ]
            for ts, is_obs in zip(frame.index, obs):
                idx = bisect_right(opens, ts) - 1
                label = (
                    labels[idx]
                    if idx >= 0 and ts < closes[idx]
                    else pd.Timestamp(ts).date()
                )
                bucket = groups.setdefault(label, [0, 0])
                bucket[0] += 1
                bucket[1] += int(is_obs)
        else:
            for ts, is_obs in zip(frame.index, obs):
                label = pd.Timestamp(ts).date()
                bucket = groups.setdefault(label, [0, 0])
                bucket[0] += 1
                bucket[1] += int(is_obs)

        obs_labels = [
            label for label, counts in groups.items() if counts[1] > 0
        ]
        first_obs: date | None = min(obs_labels) if obs_labels else None
        last_obs: date | None = max(obs_labels) if obs_labels else None

        candidate_dates = sorted(
            w_session_set
            | {label for label in groups if window_start <= label <= window_end}
        )
        symbol_records: list[SessionCoverageRecord] = []
        for session in candidate_dates:
            stored, observed = groups.get(session, [0, 0])
            status, reason, flags = _classify_session(
                session,
                is_calendar_session=session in w_session_set,
                stored=stored,
                observed=observed,
                ipo=ipo,
                delist=delist,
                first_obs=first_obs,
                last_obs=last_obs,
            )
            symbol_records.append(
                SessionCoverageRecord(
                    library=library,
                    symbol=symbol,
                    session=session,
                    status=status,
                    reason=reason,
                    stored_rows=stored,
                    observed_rows=observed,
                    padding_rows=stored - observed,
                    flags=flags,
                )
            )

        summary = SymbolCoverageSummary(
            library=library,
            symbol=symbol,
            lifecycle_present=lifecycle_present,
            ipo_date=ipo,
            delist_date=delist,
            first_observed_session=first_obs,
            last_observed_session=last_obs,
            sessions_total=len(symbol_records),
            observed_sessions=sum(
                1
                for rec in symbol_records
                if rec.status is CoverageStatus.OBSERVED
            ),
            missing_sessions=sum(
                1
                for rec in symbol_records
                if rec.status is CoverageStatus.MISSING
            ),
            pre_listing_sessions=sum(
                1
                for rec in symbol_records
                if rec.status is CoverageStatus.PRE_LISTING
            ),
            post_delisting_sessions=sum(
                1
                for rec in symbol_records
                if rec.status is CoverageStatus.POST_DELISTING
            ),
            unknown_lifecycle_sessions=sum(
                1
                for rec in symbol_records
                if rec.status is CoverageStatus.UNKNOWN_LIFECYCLE
            ),
            off_calendar_sessions=sum(
                1
                for rec in symbol_records
                if rec.status is CoverageStatus.OFF_CALENDAR
            ),
            stored_rows=sum(rec.stored_rows for rec in symbol_records),
            observed_rows=sum(rec.observed_rows for rec in symbol_records),
            padding_rows=sum(rec.padding_rows for rec in symbol_records),
            flags=tuple(
                sorted(
                    {flag for rec in symbol_records for flag in rec.flags},
                    key=lambda flag: flag.value,
                )
            ),
        )
        all_records.extend(symbol_records)
        summaries_list.append(summary)
        source_symbol_rows.append(
            {
                "symbol": symbol,
                "first_observed_session": (
                    first_obs.isoformat() if first_obs is not None else None
                ),
                "last_observed_session": (
                    last_obs.isoformat() if last_obs is not None else None
                ),
                "sessions": [
                    {
                        "session": rec.session.isoformat(),
                        "stored_rows": rec.stored_rows,
                        "observed_rows": rec.observed_rows,
                    }
                    for rec in symbol_records
                ],
            }
        )

    source_digest = canonical_sha256(
        {
            "schema_version": 1,
            "library": library,
            "asset_type": asset_type.value,
            "resolution": resolution.value,
            "calendar": calendar_id,
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "observation_rule": observation_rule,
            "symbols": source_symbol_rows,
        }
    )
    lifecycle_digest: str | None = (
        None
        if lifecycle_source == "none"
        else canonical_sha256({"symbols": lifecycle_digest_rows})
    )
    summaries_t = tuple(summaries_list)
    records_t = tuple(all_records)
    totals = CoverageTotals(
        session_records=sum(s.sessions_total for s in summaries_t),
        observed_sessions=sum(s.observed_sessions for s in summaries_t),
        missing_sessions=sum(s.missing_sessions for s in summaries_t),
        pre_listing_sessions=sum(s.pre_listing_sessions for s in summaries_t),
        post_delisting_sessions=sum(
            s.post_delisting_sessions for s in summaries_t
        ),
        unknown_lifecycle_sessions=sum(
            s.unknown_lifecycle_sessions for s in summaries_t
        ),
        off_calendar_sessions=sum(s.off_calendar_sessions for s in summaries_t),
        stored_rows=sum(s.stored_rows for s in summaries_t),
        observed_rows=sum(s.observed_rows for s in summaries_t),
        padding_rows=sum(s.padding_rows for s in summaries_t),
        symbols_with_missing=sum(
            1 for s in summaries_t if s.missing_sessions > 0
        ),
        symbols_with_unknown_lifecycle=sum(
            1 for s in summaries_t if s.unknown_lifecycle_sessions > 0
        ),
        symbols_with_off_calendar=sum(
            1 for s in summaries_t if s.off_calendar_sessions > 0
        ),
    )
    manifest_core: dict[str, Any] = {
        "schema_version": 1,
        "generator": COVERAGE_GENERATOR,
        "library": library,
        "asset_type": asset_type.value,
        "resolution": resolution.value,
        "calendar": calendar_id,
        "calendar_version": calendar_version,
        "observation_rule": observation_rule,
        "window_start": window_start.isoformat(),
        "window_end": window_end.isoformat(),
        "calendar_sessions": len(window_sessions),
        "symbol_count": symbol_count,
        "source_digest": source_digest,
        "lifecycle_source": lifecycle_source,
        "lifecycle_scope": "symbol_global",
        "lifecycle_digest": lifecycle_digest,
    }
    report_id = compute_report_id(manifest_core, summaries_t, records_t)
    return CoverageReport(
        **manifest_core,
        report_id=report_id,
        generated_at=datetime.now(timezone.utc),
        totals=totals,
        summaries=summaries_t,
        session_records=records_t,
    )


def symbol_summary(
    report: CoverageReport, symbol: str
) -> SymbolCoverageSummary | None:
    """Return the symbol's summary from *report*, or None when absent."""
    return next((s for s in report.summaries if s.symbol == symbol), None)


def missing_sessions(report: CoverageReport, symbol: str) -> tuple[date, ...]:
    """Return the symbol's sorted `missing` session dates from *report*."""
    return tuple(
        record.session
        for record in report.session_records
        if record.symbol == symbol and record.status is CoverageStatus.MISSING
    )
