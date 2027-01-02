"""Ingest-side data-quality checks and append-only quarantine ledger."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Literal

import exchange_calendars
import numpy as np
import pandas as pd
from pydantic import (
    BaseModel,
    ConfigDict,
    field_serializer,
    field_validator,
    model_validator,
)

from fin3.exceptions import QuarantineLedgerError, StorageError
from fin3.ingest_manifest import (
    _library_stats,
    _parse_options_root_manifest,
    read_library_manifest,
)
from fin3.schemas import METADATA_LIBRARY
from fin3.storage.base import StorageBackend

QUARANTINE_LEDGER_SYMBOL = "__dq_quarantine_ledger__"
"""Reserved ``fin3-metadata`` symbol holding the append-only ledger."""

AnomalyClass = Literal[
    "bad_tick",
    "split_adjustment_glitch",
    "missing_bars_or_half_day",
    "dst_or_tz_shift",
    "stale_quote",
    "delisted_padding",
    "provider_seam_conflict",
    "incomplete_extraction",
]
Severity = Literal["high", "medium", "low"]
Disposition = Literal[
    "active_quarantine",
    "acknowledged_frozen",
    "resolved_readmitted",
]

ANOMALY_CLASSES: frozenset[str] = frozenset(
    {
        "bad_tick",
        "split_adjustment_glitch",
        "missing_bars_or_half_day",
        "dst_or_tz_shift",
        "stale_quote",
        "delisted_padding",
        "provider_seam_conflict",
        "incomplete_extraction",
    }
)
FROZEN_QUOTE_RUN_THRESHOLD = 120
"""Consecutive identical NBBO quote rows treated as a frozen quote."""

_HEX64 = "0123456789abcdef"
_SEPARATE_VENUE_SNAPSHOTS = frozenset(
    {
        frozenset({"equities-1d-databento", "equities-1d-equs-mini"}),
    }
)


def _is_hex64(value: str) -> bool:
    return len(value) == 64 and all(char in _HEX64 for char in value)


def _utc_timestamp(value: object, field: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"{field} must be an RFC 3339 timestamp") from exc
    else:
        raise ValueError(f"{field} must be an RFC 3339 timestamp")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware UTC")
    return parsed.astimezone(timezone.utc)


def _optional_iso_date(value: object, field: str) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        raise ValueError(f"{field} must be an ISO date, not a datetime")
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            parsed = date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"{field} must be an ISO YYYY-MM-DD date") from exc
        if parsed.isoformat() != value:
            raise ValueError(f"{field} must be exact ISO YYYY-MM-DD")
        return parsed
    raise ValueError(f"{field} must be an ISO date or null")


@dataclass(frozen=True)
class CorporateActionEvent:
    """Declared split/action event used for exact split-glitch checks."""

    event_date: date
    ratio: float
    symbol: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.event_date, datetime) or not isinstance(
            self.event_date, date
        ):
            raise ValueError("event_date must be a datetime.date")
        if isinstance(self.ratio, bool) or not isinstance(self.ratio, (int, float)):
            raise ValueError("ratio must be a positive finite number")
        ratio = float(self.ratio)
        if not (ratio > 0 and math.isfinite(ratio)):
            raise ValueError("ratio must be a positive finite number")
        if self.symbol is not None:
            if not isinstance(self.symbol, str) or not self.symbol.strip():
                raise ValueError("symbol must be nonblank or None")
            object.__setattr__(self, "symbol", self.symbol.strip().upper())


class QuarantineRecord(BaseModel):
    """Exact schema_version 1 quarantine record (append-only history)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    record_id: str
    library: str
    symbol: str
    window_start: date | None
    window_end: date | None
    anomaly_class: AnomalyClass
    severity: Severity
    detected_at_utc: datetime
    detection_rule: str
    reason: str
    disposition: Disposition
    readmission_rule: str
    resolved_at_utc: datetime | None
    resolved_by_manifest_digest: str | None
    supersedes_record_id: str | None = None

    @field_validator("schema_version", mode="before")
    @classmethod
    def _literal_one(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, int) or value != 1:
            raise ValueError("schema_version must be the integer 1")
        return value

    @field_validator("record_id", "library", "detection_rule", "reason", "readmission_rule")
    @classmethod
    def _nonblank(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("field must be a nonblank string")
        return value

    @field_validator("symbol", mode="before")
    @classmethod
    def _symbol(cls, value: object) -> object:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("symbol must be a nonblank string or '*'")
        stripped = value.strip()
        return "*" if stripped == "*" else stripped.upper()

    @field_validator("window_start", "window_end", mode="before")
    @classmethod
    def _window_dates(cls, value: object, info: Any) -> date | None:
        return _optional_iso_date(value, info.field_name)

    @field_validator("detected_at_utc", mode="before")
    @classmethod
    def _detected_utc(cls, value: object) -> datetime:
        return _utc_timestamp(value, "detected_at_utc")

    @field_validator("resolved_at_utc", mode="before")
    @classmethod
    def _resolved_utc(cls, value: object) -> datetime | None:
        if value is None:
            return None
        return _utc_timestamp(value, "resolved_at_utc")

    @field_serializer("detected_at_utc", "resolved_at_utc", when_used="json")
    def _serialize_utc(self, value: datetime | None) -> str | None:
        if value is None:
            return None
        return value.astimezone(timezone.utc).isoformat()

    @field_validator("resolved_by_manifest_digest", mode="before")
    @classmethod
    def _resolved_digest(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not _is_hex64(value):
            raise ValueError(
                "resolved_by_manifest_digest must be 64 lowercase hex characters "
                "or null"
            )
        return value

    @field_validator("supersedes_record_id", mode="before")
    @classmethod
    def _supersedes_id(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip():
            raise ValueError("supersedes_record_id must be nonblank or null")
        return value

    @model_validator(mode="after")
    def _invariants(self) -> QuarantineRecord:
        if (self.window_start is None) != (self.window_end is None):
            raise ValueError(
                "window_start and window_end must both be null or both dates"
            )
        if self.symbol != "*" and self.window_start is None:
            raise ValueError("symbol-specific quarantine requires a window")
        if (
            self.window_start is not None
            and self.window_end is not None
            and self.window_start > self.window_end
        ):
            raise ValueError("window_start must not follow window_end")
        if self.disposition == "resolved_readmitted":
            if self.resolved_at_utc is None:
                raise ValueError(
                    "resolved_readmitted requires resolved_at_utc"
                )
            if self.resolved_by_manifest_digest is None:
                raise ValueError(
                    "resolved_readmitted requires resolved_by_manifest_digest"
                )
            if self.supersedes_record_id is None:
                raise ValueError(
                    "resolved_readmitted requires supersedes_record_id"
                )
        else:
            if self.resolved_at_utc is not None:
                raise ValueError(
                    "resolved_at_utc must be null unless disposition is resolved_readmitted"
                )
            if self.resolved_by_manifest_digest is not None:
                raise ValueError(
                    "resolved_by_manifest_digest must be null unless disposition is "
                    "resolved_readmitted"
                )
        if (
            self.supersedes_record_id is not None
            and self.supersedes_record_id == self.record_id
        ):
            raise ValueError("a record cannot supersede itself")
        return self

    def canonical_payload(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "record_id": self.record_id,
            "library": self.library,
            "symbol": self.symbol,
            "window_start": (
                self.window_start.isoformat()
                if self.window_start is not None
                else None
            ),
            "window_end": (
                self.window_end.isoformat() if self.window_end is not None else None
            ),
            "anomaly_class": self.anomaly_class,
            "severity": self.severity,
            "detected_at_utc": self.detected_at_utc.astimezone(
                timezone.utc
            ).isoformat(),
            "detection_rule": self.detection_rule,
            "reason": self.reason,
            "disposition": self.disposition,
            "readmission_rule": self.readmission_rule,
            "resolved_at_utc": (
                self.resolved_at_utc.astimezone(timezone.utc).isoformat()
                if self.resolved_at_utc is not None
                else None
            ),
            "resolved_by_manifest_digest": self.resolved_by_manifest_digest,
            "supersedes_record_id": self.supersedes_record_id,
        }

    def to_dict(self) -> dict[str, object]:
        return self.canonical_payload()


def _canonical_order_key(record: QuarantineRecord) -> tuple[str, str, datetime, str]:
    return (
        record.library,
        record.symbol,
        record.detected_at_utc.astimezone(timezone.utc),
        record.record_id,
    )


def canonical_order(
    records: Sequence[QuarantineRecord],
) -> tuple[QuarantineRecord, ...]:
    return tuple(sorted(records, key=_canonical_order_key))


def compute_ledger_digest(records: Sequence[QuarantineRecord]) -> str:
    """SHA-256 over canonical JSON of the canonically ordered ledger records."""
    ordered = canonical_order(records)
    payload = [record.canonical_payload() for record in ordered]
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_quarantine_record(
    *,
    library: str,
    symbol: str,
    window_start: date | None,
    window_end: date | None,
    anomaly_class: AnomalyClass,
    severity: Severity,
    detected_at_utc: datetime,
    detection_rule: str,
    reason: str,
    readmission_rule: str,
    disposition: Disposition = "active_quarantine",
    resolved_at_utc: datetime | None = None,
    resolved_by_manifest_digest: str | None = None,
    supersedes_record_id: str | None = None,
    record_id: str | None = None,
) -> QuarantineRecord:
    """Build a record with a deterministic immutable ``record_id`` if omitted."""
    if record_id is None:
        identity = {
            "library": library,
            "symbol": symbol.strip().upper() if symbol.strip() != "*" else "*",
            "window_start": (
                window_start.isoformat() if window_start is not None else None
            ),
            "window_end": window_end.isoformat() if window_end is not None else None,
            "anomaly_class": anomaly_class,
            "severity": severity,
            "detected_at_utc": detected_at_utc.astimezone(timezone.utc).isoformat(),
            "detection_rule": detection_rule,
            "reason": reason,
            "disposition": disposition,
            "readmission_rule": readmission_rule,
            "resolved_at_utc": (
                resolved_at_utc.astimezone(timezone.utc).isoformat()
                if resolved_at_utc is not None
                else None
            ),
            "resolved_by_manifest_digest": resolved_by_manifest_digest,
            "supersedes_record_id": supersedes_record_id,
        }
        digest = hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        record_id = f"dq1-{digest[:32]}"
    return QuarantineRecord(
        schema_version=1,
        record_id=record_id,
        library=library,
        symbol=symbol,
        window_start=window_start,
        window_end=window_end,
        anomaly_class=anomaly_class,
        severity=severity,
        detected_at_utc=detected_at_utc,
        detection_rule=detection_rule,
        reason=reason,
        disposition=disposition,
        readmission_rule=readmission_rule,
        resolved_at_utc=resolved_at_utc,
        resolved_by_manifest_digest=resolved_by_manifest_digest,
        supersedes_record_id=supersedes_record_id,
    )


class QuarantineLedger(BaseModel):
    """Canonical ordered quarantine ledger view."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    records: tuple[QuarantineRecord, ...]
    ledger_digest: str

    @field_validator("schema_version", mode="before")
    @classmethod
    def _literal_one(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, int) or value != 1:
            raise ValueError("schema_version must be the integer 1")
        return value

    @field_validator("ledger_digest")
    @classmethod
    def _digest(cls, value: str) -> str:
        if not isinstance(value, str) or not _is_hex64(value):
            raise ValueError("ledger_digest must be 64 lowercase hex characters")
        return value

    @model_validator(mode="after")
    def _ordered_records(self) -> QuarantineLedger:
        ids = [record.record_id for record in self.records]
        if len(set(ids)) != len(ids):
            raise ValueError("ledger record_id values must be unique")
        if self.records != canonical_order(self.records):
            raise ValueError("ledger records must be in canonical order")
        return self

    def to_payload(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "ledger_digest": self.ledger_digest,
            "records": [record.to_dict() for record in self.records],
        }


def _empty_ledger() -> QuarantineLedger:
    return QuarantineLedger(
        schema_version=1,
        records=(),
        ledger_digest=compute_ledger_digest(()),
    )


def read_quarantine_ledger(
    storage: StorageBackend,
    library: str | None = None,
    active_only: bool = False,
) -> QuarantineLedger:
    """Read the append-only quarantine ledger strictly read-only.

    ``library`` filters returned records to one library and recomputes the
    digest over that library's full ledger (all dispositions). ``active_only``
    filters returned records to ``active_quarantine`` only; it never changes
    ``ledger_digest``.
    """
    try:
        entry = storage.read_metadata(METADATA_LIBRARY, QUARANTINE_LEDGER_SYMBOL)
    except StorageError as exc:
        raise QuarantineLedgerError(
            f"failed to read quarantine ledger: {exc}"
        ) from exc
    if entry is None:
        ledger = _empty_ledger()
    else:
        if not isinstance(entry.metadata, dict):
            raise QuarantineLedgerError("stored quarantine ledger is not a mapping")
        try:
            ledger = QuarantineLedger.model_validate(entry.metadata)
        except Exception as exc:
            raise QuarantineLedgerError(
                f"stored quarantine ledger is invalid: {exc}"
            ) from exc
        if ledger.ledger_digest != compute_ledger_digest(ledger.records):
            raise QuarantineLedgerError(
                "stored quarantine ledger_digest does not match its records"
            )
    if library is None:
        base_records = ledger.records
        digest = ledger.ledger_digest
    else:
        base_records = tuple(
            record for record in ledger.records if record.library == library
        )
        digest = compute_ledger_digest(base_records)
    returned = (
        tuple(
            record
            for record in base_records
            if record.disposition == "active_quarantine"
        )
        if active_only
        else base_records
    )
    return QuarantineLedger(
        schema_version=1,
        records=returned,
        ledger_digest=digest,
    )


def append_quarantine_records(
    storage: StorageBackend, records: Sequence[QuarantineRecord]
) -> QuarantineLedger:
    """Append immutable quarantine records, preserving all prior history."""
    new_records = tuple(records)
    existing = read_quarantine_ledger(storage)
    if not new_records:
        return existing
    known_ids = {record.record_id for record in existing.records}
    new_ids = [record.record_id for record in new_records]
    if len(set(new_ids)) != len(new_ids):
        raise QuarantineLedgerError("duplicate record_id in append batch")
    if known_ids.intersection(new_ids):
        raise QuarantineLedgerError("quarantine record_id is immutable and already exists")
    all_ids = known_ids.union(new_ids)
    for record in new_records:
        if record.disposition != "resolved_readmitted":
            continue
        if record.supersedes_record_id not in all_ids:
            raise QuarantineLedgerError(
                f"resolution record {record.record_id!r} references unknown "
                f"record {record.supersedes_record_id!r}"
            )
        try:
            current_manifest = read_library_manifest(storage, record.library)
        except Exception as exc:
            raise QuarantineLedgerError(
                f"cannot verify resolution manifest for {record.library!r}: {exc}"
            ) from exc
        if (
            current_manifest is not None
            and current_manifest.manifest_digest
            != record.resolved_by_manifest_digest
        ):
            raise QuarantineLedgerError(
                f"resolution record {record.record_id!r} cites manifest digest "
                f"{record.resolved_by_manifest_digest!r}, but {record.library!r} "
                f"is at {current_manifest.manifest_digest!r}"
            )
    merged = canonical_order((*existing.records, *new_records))
    ledger = QuarantineLedger(
        schema_version=1,
        records=merged,
        ledger_digest=compute_ledger_digest(merged),
    )
    frame = pd.DataFrame(
        [
            {
                "ledger_digest": ledger.ledger_digest,
                "record_count": len(ledger.records),
            }
        ]
    )
    try:
        storage.write(
            METADATA_LIBRARY,
            QUARANTINE_LEDGER_SYMBOL,
            frame,
            metadata=ledger.to_payload(),
        )
    except StorageError:
        raise
    except Exception as exc:
        raise QuarantineLedgerError(
            "failed to write quarantine ledger"
        ) from exc
    return ledger


def append_quarantine_record(
    storage: StorageBackend, record: QuarantineRecord
) -> QuarantineLedger:
    """Append one quarantine record."""
    return append_quarantine_records(storage, (record,))


def persist_high_severity_records(
    storage: StorageBackend, records: Sequence[QuarantineRecord]
) -> tuple[QuarantineRecord, ...]:
    """Append high-severity records to the ledger; returns those records."""
    high = tuple(record for record in records if record.severity == "high")
    if high:
        append_quarantine_records(storage, high)
    return high


# ---------------------------------------------------------------------------
# Read-only DQ scanner
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _FrameDQContext:
    library: str
    symbol: str
    mode: Literal["historical", "ingest"]
    detected_at: datetime


def _make_candidate(
    ctx: _FrameDQContext,
    *,
    anomaly_class: AnomalyClass,
    severity: Severity,
    rule: str,
    reason: str,
    window_start: date | None,
    window_end: date | None,
    readmission_rule: str,
) -> QuarantineRecord:
    return build_quarantine_record(
        library=ctx.library,
        symbol=ctx.symbol,
        window_start=window_start,
        window_end=window_end,
        anomaly_class=anomaly_class,
        severity=severity,
        detected_at_utc=ctx.detected_at,
        detection_rule=rule,
        reason=reason,
        readmission_rule=readmission_rule,
    )


def _date_bounds(dates: Sequence[date]) -> tuple[date, date] | None:
    if not dates:
        return None
    return min(dates), max(dates)


def _is_rates_library(library: str) -> bool:
    return library.startswith("rates-")


def _is_options_library(library: str) -> bool:
    return library.startswith("options-eod-")


def _observed_mask(frame: pd.DataFrame, library: str) -> pd.Series:
    if "close" in frame.columns:
        if library.startswith("equities-") and "volume" in frame.columns:
            return frame["close"].notna() & (frame["volume"].fillna(0) > 0)
        return frame["close"].notna()
    if {"bid_px_00", "ask_px_00"}.issubset(frame.columns):
        return frame["bid_px_00"].notna() & frame["ask_px_00"].notna()
    return frame.notna().any(axis=1)


def _evaluate_options_frame(
    frame: pd.DataFrame, ctx: _FrameDQContext
) -> list[QuarantineRecord]:
    if frame.empty:
        return []
    records: list[QuarantineRecord] = []
    if isinstance(frame.index, pd.MultiIndex) and "as_of" in frame.index.names:
        as_of = pd.DatetimeIndex(frame.index.get_level_values("as_of"))
        tz = getattr(as_of.dtype, "tz", None)
        if tz is None or str(tz) != "UTC":
            dates = [ts.date() for ts in as_of]
            bounds = _date_bounds(dates)
            records.append(
                _make_candidate(
                    ctx,
                    anomaly_class="dst_or_tz_shift",
                    severity="high",
                    rule="utc_timestamp_v1",
                    reason="option chain as_of labels are not UTC-aware",
                    window_start=bounds[0] if bounds else None,
                    window_end=bounds[1] if bounds else None,
                    readmission_rule="store UTC-midnight as_of labels",
                )
            )
        as_of_dates = [ts.date() for ts in as_of]
    else:
        as_of_dates = [ctx.detected_at.date()] * len(frame)
    crossed = (
        frame["has_crossed_quote"].fillna(False).astype(bool)
        if "has_crossed_quote" in frame.columns
        else (
            frame["bid"].notna()
            & frame["ask"].notna()
            & (frame["bid"] > frame["ask"])
            if {"bid", "ask"}.issubset(frame.columns)
            else pd.Series(False, index=frame.index)
        )
    )
    if bool(crossed.any()):
        positions = np.flatnonzero(crossed.to_numpy())
        dates = [as_of_dates[int(pos)] for pos in positions]
        bounds = _date_bounds(dates)
        count = len(positions)
        records.append(
            _make_candidate(
                ctx,
                anomaly_class="stale_quote",
                severity="high" if count >= 2 else "medium",
                rule="option_crossed_quote_v1",
                reason=f"{count} crossed option quote row(s) (bid > ask)",
                window_start=bounds[0] if bounds else None,
                window_end=bounds[1] if bounds else None,
                readmission_rule="replace crossed quotes with valid bid <= ask data",
            )
        )
    return records


def _evaluate_bar_frame(
    frame: pd.DataFrame,
    ctx: _FrameDQContext,
    corporate_actions: Sequence[CorporateActionEvent] | None,
) -> list[QuarantineRecord]:
    if frame.empty:
        return []
    records: list[QuarantineRecord] = []
    if not isinstance(frame.index, pd.DatetimeIndex):
        records.append(
            _make_candidate(
                ctx,
                anomaly_class="dst_or_tz_shift",
                severity="high",
                rule="utc_timestamp_v1",
                reason="frame index is not a DatetimeIndex",
                window_start=ctx.detected_at.date(),
                window_end=ctx.detected_at.date(),
                readmission_rule="store a UTC-aware DatetimeIndex",
            )
        )
        return records
    index = frame.index
    dates = [ts.date() for ts in index]
    if index.tz is None or str(index.tz) != "UTC":
        bounds = _date_bounds(dates)
        records.append(
            _make_candidate(
                ctx,
                anomaly_class="dst_or_tz_shift",
                severity="high",
                rule="utc_timestamp_v1",
                reason="frame index is naive or not UTC-aware",
                window_start=bounds[0] if bounds else None,
                window_end=bounds[1] if bounds else None,
                readmission_rule="store UTC-aware timestamps",
            )
        )

    ohlc = [column for column in ("open", "high", "low", "close") if column in frame.columns]
    bad_rows = np.zeros(len(frame), dtype=bool)
    bad_reasons: list[str] = []
    numeric_columns = [column for column in (*ohlc, "volume") if column in frame.columns]
    for column in numeric_columns:
        values = pd.to_numeric(frame[column], errors="coerce").to_numpy(
            dtype="float64", na_value=np.nan
        )
        nonfinite = ~np.isnan(values) & ~np.isfinite(values)
        if bool(nonfinite.any()):
            bad_rows |= nonfinite
            bad_reasons.append(f"{column} non-finite")
    if "volume" in frame.columns:
        volume = pd.to_numeric(frame["volume"], errors="coerce").to_numpy(
            dtype="float64", na_value=np.nan
        )
        negative_volume = ~np.isnan(volume) & (volume < 0)
        if bool(negative_volume.any()):
            bad_rows |= negative_volume
            bad_reasons.append("negative volume")
    if not _is_rates_library(ctx.library):
        for column in ohlc:
            values = pd.to_numeric(frame[column], errors="coerce").to_numpy(
                dtype="float64", na_value=np.nan
            )
            nonpositive = ~np.isnan(values) & (values <= 0)
            if bool(nonpositive.any()):
                bad_rows |= nonpositive
                bad_reasons.append(f"non-positive {column}")
    if len(ohlc) == 4:
        open_ = frame["open"]
        high = frame["high"]
        low = frame["low"]
        close = frame["close"]
        complete = open_.notna() & high.notna() & low.notna() & close.notna()
        envelope = complete & (
            (high < pd.concat([open_, close], axis=1).max(axis=1))
            | (low > pd.concat([open_, close], axis=1).min(axis=1))
        )
        if bool(envelope.any()):
            bad_rows |= envelope.to_numpy(dtype=bool)
            bad_reasons.append("OHLC envelope violation")
    if bool(bad_rows.any()):
        offending_dates = [dates[pos] for pos in np.flatnonzero(bad_rows)]
        bounds = _date_bounds(offending_dates)
        records.append(
            _make_candidate(
                ctx,
                anomaly_class="bad_tick",
                severity="high",
                rule="ohlc_envelope_v1",
                reason=(
                    f"{int(bad_rows.sum())} bad tick row(s): "
                    + ", ".join(bad_reasons)
                ),
                window_start=bounds[0] if bounds else None,
                window_end=bounds[1] if bounds else None,
                readmission_rule="re-ingest finite positive OHLC bars satisfying OHLC ordering",
            )
        )

    observed = _observed_mask(frame, ctx.library)
    observed_positions = np.flatnonzero(observed.to_numpy(dtype=bool))
    if len(observed_positions) > 0:
        last_observed = int(observed_positions[-1])
        if last_observed < len(frame) - 1:
            trailing_dates = dates[last_observed + 1 :]
            bounds = _date_bounds(trailing_dates)
            records.append(
                _make_candidate(
                    ctx,
                    anomaly_class="delisted_padding",
                    severity="high" if ctx.mode == "ingest" else "medium",
                    rule="trailing_delisted_padding_v1",
                    reason=(
                        f"{len(trailing_dates)} trailing padding row(s) after "
                        "terminal observed bar"
                    ),
                    window_start=bounds[0] if bounds else None,
                    window_end=bounds[1] if bounds else None,
                    readmission_rule=(
                        "re-ingest a clean observed terminal range or store delist "
                        "bounds without trailing padding"
                    ),
                )
            )

    # Missing XNYS sessions for exchange-traded libraries.
    if (
        observed_positions.size > 0
        and ctx.library.startswith(("equities-", "indices-", "rates-"))
    ):
        observed_dates = {
            dates[int(pos)] for pos in observed_positions
        }
        first_day = min(observed_dates)
        last_day = max(observed_dates)
        try:
            calendar = exchange_calendars.get_calendar("XNYS")
            sessions = [
                stamp.date()
                for stamp in calendar.sessions_in_range(
                    pd.Timestamp(first_day), pd.Timestamp(last_day)
                )
            ]
        except ValueError:
            sessions = []
        missing = [session for session in sessions if session not in observed_dates]
        if missing:
            records.append(
                _make_candidate(
                    ctx,
                    anomaly_class="missing_bars_or_half_day",
                    severity="medium",
                    rule="xnys_session_gap_v1",
                    reason=(
                        f"{len(missing)} XNYS session(s) without observed bars "
                        f"(first missing {missing[0].isoformat()})"
                    ),
                    window_start=missing[0],
                    window_end=missing[-1],
                    readmission_rule="backfill missing sessions from the provider",
                )
            )

    # Split adjustment glitch: exact event checks when events are provided,
    # otherwise a conservative medium-severity jump heuristic.
    if {"close"}.issubset(frame.columns):
        closes = pd.to_numeric(frame["close"], errors="coerce")
        close_by_date: dict[date, float] = {}
        for ts, value in closes.items():
            if isinstance(ts, pd.Timestamp) and not pd.isna(value):
                close_by_date[ts.date()] = float(value)
        ordered_dates = sorted(close_by_date)
        if corporate_actions:
            matching = [
                event
                for event in corporate_actions
                if event.symbol is None or event.symbol == ctx.symbol
            ]
            for event in matching:
                previous_dates = [d for d in ordered_dates if d < event.event_date]
                current_dates = [d for d in ordered_dates if d >= event.event_date]
                if not previous_dates or not current_dates:
                    continue
                prev_close = close_by_date[previous_dates[-1]]
                curr_close = close_by_date[current_dates[0]]
                if prev_close <= 0 or curr_close <= 0:
                    continue
                ratio = curr_close / prev_close
                expected_split = 1.0 / event.ratio
                near_unadjusted = abs(ratio - expected_split) <= 0.15 * expected_split
                near_adjusted = abs(ratio - 1.0) <= 0.15
                if not near_unadjusted and not near_adjusted:
                    records.append(
                        _make_candidate(
                            ctx,
                            anomaly_class="split_adjustment_glitch",
                            severity="high",
                            rule="corporate_action_split_v1",
                            reason=(
                                f"close ratio {ratio:.4f} on {event.event_date.isoformat()} "
                                f"does not match split ratio {event.ratio:g}"
                            ),
                            window_start=previous_dates[-1],
                            window_end=current_dates[0],
                            readmission_rule=(
                                "re-ingest prices consistent with the declared "
                                "corporate action or declare the correct basis"
                            ),
                        )
                    )
        else:
            jumps: list[date] = []
            for prev_date, curr_date in zip(ordered_dates, ordered_dates[1:]):
                prev_close = close_by_date[prev_date]
                curr_close = close_by_date[curr_date]
                if prev_close <= 0 or curr_close <= 0:
                    continue
                ratio = curr_close / prev_close
                if ratio <= 0.5 or ratio >= 2.0:
                    jumps.append(curr_date)
            if jumps:
                bounds = _date_bounds(jumps)
                records.append(
                    _make_candidate(
                        ctx,
                        anomaly_class="split_adjustment_glitch",
                        severity="medium",
                        rule="price_jump_heuristic_v1",
                        reason=(
                            f"{len(jumps)} large close-ratio discontinuity(ies) "
                            "without declared corporate-action events"
                        ),
                        window_start=bounds[0] if bounds else None,
                        window_end=bounds[1] if bounds else None,
                        readmission_rule=(
                            "verify against corporate-action events or declare the "
                            "adjusted/unadjusted basis"
                        ),
                    )
                )

    # NBBO quote hygiene: crossed quotes and frozen repeated quotes.
    if {"bid_px_00", "ask_px_00"}.issubset(frame.columns):
        bid = pd.to_numeric(frame["bid_px_00"], errors="coerce")
        ask = pd.to_numeric(frame["ask_px_00"], errors="coerce")
        crossed = bid.notna() & ask.notna() & (bid > ask)
        if bool(crossed.any()):
            positions = np.flatnonzero(crossed.to_numpy(dtype=bool))
            offending_dates = [dates[int(pos)] for pos in positions]
            bounds = _date_bounds(offending_dates)
            count = len(positions)
            records.append(
                _make_candidate(
                    ctx,
                    anomaly_class="stale_quote",
                    severity="high" if count >= 2 else "medium",
                    rule="nbbo_crossed_quote_v1",
                    reason=f"{count} crossed NBBO quote row(s) (bid > ask)",
                    window_start=bounds[0] if bounds else None,
                    window_end=bounds[1] if bounds else None,
                    readmission_rule="replace crossed quotes with valid NBBO data",
                )
            )
        quote_pairs = pd.Series(
            list(zip(bid.tolist(), ask.tolist(), strict=True)), index=frame.index
        )
        run = 0
        max_run = 0
        run_start = 0
        best_start = 0
        for pos in range(len(quote_pairs)):
            if pos > 0 and quote_pairs.iloc[pos] == quote_pairs.iloc[pos - 1]:
                run += 1
            else:
                run = 1
                run_start = pos
            if run > max_run:
                max_run = run
                best_start = run_start
        if max_run >= FROZEN_QUOTE_RUN_THRESHOLD:
            end_pos = best_start + max_run - 1
            bounds = _date_bounds([dates[best_start], dates[end_pos]])
            records.append(
                _make_candidate(
                    ctx,
                    anomaly_class="stale_quote",
                    severity="medium",
                    rule="frozen_quote_v1",
                    reason=f"{max_run} consecutive identical NBBO quote rows",
                    window_start=bounds[0] if bounds else None,
                    window_end=bounds[1] if bounds else None,
                    readmission_rule="re-ingest fresh NBBO quote updates",
                )
            )
    return records


def evaluate_frame_dq(
    frame: pd.DataFrame,
    *,
    library: str,
    symbol: str,
    mode: Literal["historical", "ingest"] = "historical",
    now: datetime | None = None,
    corporate_actions: Sequence[CorporateActionEvent] | None = None,
) -> tuple[QuarantineRecord, ...]:
    """Evaluate one frame's DQ candidates without writing storage."""
    if not isinstance(library, str) or not library.strip():
        raise ValueError("library must be nonblank")
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol must be nonblank")
    if mode not in ("historical", "ingest"):
        raise ValueError("mode must be 'historical' or 'ingest'")
    detected_at = now if now is not None else datetime.now(timezone.utc)
    detected_at = _utc_timestamp(detected_at, "now")
    ctx = _FrameDQContext(
        library=library,
        symbol=symbol.strip().upper(),
        mode=mode,
        detected_at=detected_at,
    )
    if _is_options_library(library) or (
        isinstance(frame.index, pd.MultiIndex) and "as_of" in frame.index.names
    ):
        records = _evaluate_options_frame(frame, ctx)
    else:
        records = _evaluate_bar_frame(frame, ctx, corporate_actions)
    return canonical_order(records)


class DQScanReport(BaseModel):
    """Read-only DQ scanner report: candidate records plus canonical digest."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    library: str
    mode: Literal["historical", "ingest"]
    records: tuple[QuarantineRecord, ...]
    ledger_digest: str
    scanned_symbols: int
    scanned_rows: int


def scan_library_dq(
    storage: StorageBackend,
    library: str,
    *,
    mode: Literal["historical", "ingest"] = "historical",
    now: datetime | None = None,
    corporate_actions: Sequence[CorporateActionEvent] | None = None,
) -> DQScanReport:
    """Scan one library read-only and return candidate quarantine records."""
    if mode not in ("historical", "ingest"):
        raise ValueError("mode must be 'historical' or 'ingest'")
    detected_at = _utc_timestamp(
        now if now is not None else datetime.now(timezone.utc), "now"
    )
    symbols = [
        symbol
        for symbol in sorted(storage.list_symbols(library))
        if not symbol.startswith("__")
    ]
    records: list[QuarantineRecord] = []
    scanned_rows = 0
    for symbol in symbols:
        if _is_options_library(library):
            entry = storage.read_metadata(library, symbol)
            if entry is not None:
                manifest = _parse_options_root_manifest(entry.metadata, symbol)
                incomplete = [
                    day for day in manifest.days if not day.extraction_complete
                ]
                if incomplete:
                    incomplete_dates = [day.as_of for day in incomplete]
                    bounds = _date_bounds(incomplete_dates)
                    records.append(
                        build_quarantine_record(
                            library=library,
                            symbol=symbol,
                            window_start=bounds[0] if bounds else None,
                            window_end=bounds[1] if bounds else None,
                            anomaly_class="incomplete_extraction",
                            severity="high",
                            detected_at_utc=detected_at,
                            detection_rule="incomplete_extraction_v1",
                            reason=(
                                f"{len(incomplete)} coverage day(s) marked "
                                "extraction_complete=False"
                            ),
                            readmission_rule=(
                                "complete the vendor extraction and mark all "
                                "coverage days extraction_complete=True"
                            ),
                        )
                    )
        frame = storage.read(library, symbol)
        if frame is None:
            continue
        scanned_rows += len(frame)
        records.extend(
            evaluate_frame_dq(
                frame,
                library=library,
                symbol=symbol,
                mode=mode,
                now=detected_at,
                corporate_actions=corporate_actions,
            )
        )
    ordered = canonical_order(records)
    return DQScanReport(
        schema_version=1,
        library=library,
        mode=mode,
        records=ordered,
        ledger_digest=compute_ledger_digest(ordered),
        scanned_symbols=len(symbols),
        scanned_rows=scanned_rows,
    )


def _resolution_key(library: str) -> str | None:
    if library.startswith("equities-nbbo-1m-"):
        return "equities-nbbo-1m"
    for prefix in (
        "equities-1d-",
        "equities-1m-",
        "indices-1d-",
        "rates-1d-",
        "options-eod-",
    ):
        if library.startswith(prefix):
            return prefix.rstrip("-")
    return None


def scan_provider_seam_conflicts(
    storage: StorageBackend,
    libraries: Sequence[str],
    *,
    now: datetime | None = None,
) -> tuple[QuarantineRecord, ...]:
    """Read-only scan for conflicting overlapping symbol histories across libraries."""
    detected_at = _utc_timestamp(
        now if now is not None else datetime.now(timezone.utc), "now"
    )
    groups: dict[str, list[str]] = {}
    for library in libraries:
        key = _resolution_key(library)
        if key is not None:
            groups.setdefault(key, []).append(library)
    records: list[QuarantineRecord] = []
    for group_libraries in groups.values():
        if len(group_libraries) < 2:
            continue
        symbol_maps = {
            library: set(storage.list_symbols(library)) for library in group_libraries
        }
        common = set.intersection(*symbol_maps.values()) if symbol_maps else set()
        for symbol in sorted(common):
            frames: dict[str, pd.DataFrame] = {}
            for library in group_libraries:
                frame = storage.read(library, symbol)
                if frame is not None:
                    frames[library] = frame
            library_names = sorted(frames)
            for left_index, left_lib in enumerate(library_names):
                for right_lib in library_names[left_index + 1 :]:
                    if frozenset({left_lib, right_lib}) in _SEPARATE_VENUE_SNAPSHOTS:
                        continue
                    left = frames[left_lib]
                    right = frames[right_lib]
                    if not isinstance(left.index, pd.DatetimeIndex) or not isinstance(
                        right.index, pd.DatetimeIndex
                    ):
                        continue
                    overlap = left.index.intersection(right.index)
                    if len(overlap) == 0:
                        continue
                    left_overlap = left.loc[overlap]
                    right_overlap = right.loc[overlap]
                    common_columns = [
                        column
                        for column in left_overlap.columns
                        if column in right_overlap.columns
                    ]
                    if not common_columns:
                        continue
                    equal = left_overlap[common_columns].equals(
                        right_overlap[common_columns]
                    )
                    if not equal:
                        dates = [ts.date() for ts in overlap]
                        bounds = _date_bounds(dates)
                        for library in (left_lib, right_lib):
                            records.append(
                                build_quarantine_record(
                                    library=library,
                                    symbol=symbol,
                                    window_start=bounds[0] if bounds else None,
                                    window_end=bounds[1] if bounds else None,
                                    anomaly_class="provider_seam_conflict",
                                    severity="high",
                                    detected_at_utc=detected_at,
                                    detection_rule="provider_seam_conflict_v1",
                                    reason=(
                                        f"conflicting overlapping rows for {symbol} "
                                        f"between {left_lib} and {right_lib}"
                                    ),
                                    readmission_rule=(
                                        "reconcile to one provider/venue or register "
                                        "the separate venue snapshot explicitly"
                                    ),
                                )
                            )
    return canonical_order(records)


def check_ingest_dq(
    storage: StorageBackend,
    frame: pd.DataFrame,
    *,
    library: str,
    symbol: str,
    now: datetime | None = None,
    corporate_actions: Sequence[CorporateActionEvent] | None = None,
) -> tuple[QuarantineRecord, ...]:
    """Run ingest-mode DQ checks and persist high-severity records.

    Returns the high-severity records; callers must refuse publication when
    the returned tuple is non-empty. Medium-severity findings (e.g. the
    conservative split-jump heuristic) are reported by the scanner but do not
    block valid market crashes.
    """
    records = evaluate_frame_dq(
        frame,
        library=library,
        symbol=symbol,
        mode="ingest",
        now=now,
        corporate_actions=corporate_actions,
    )
    return persist_high_severity_records(storage, records)


class FreshnessDriftSummary(BaseModel):
    """Per-library freshness and manifest row/symbol drift summary (Q3.3)."""

    model_config = ConfigDict(extra="forbid")

    library: str
    latest_observed_session: date | None
    latest_completed_xnys_session: date
    symbol_count: int
    manifest_symbol_count: int | None
    symbol_count_delta: int | None
    row_count: int
    manifest_row_count: int | None
    row_count_delta: int | None
    manifest_digest: str | None


def freshness_drift_summary(
    storage: StorageBackend,
    library: str,
    *,
    as_of_date: date | None = None,
) -> FreshnessDriftSummary:
    """Compute freshness and row/symbol drift vs the library ingest manifest."""
    reference = as_of_date if as_of_date is not None else datetime.now(
        timezone.utc
    ).date()
    calendar = exchange_calendars.get_calendar("XNYS")
    sessions = calendar.sessions_in_range(
        pd.Timestamp(reference) - pd.Timedelta(days=14),
        pd.Timestamp(reference),
    )
    completed = [
        stamp.date() for stamp in sessions if stamp.date() <= reference
    ]
    latest_completed = completed[-1] if completed else reference
    symbol_count, row_count, _start, coverage_end = _library_stats(storage, library)
    manifest = read_library_manifest(storage, library)
    return FreshnessDriftSummary(
        library=library,
        latest_observed_session=coverage_end,
        latest_completed_xnys_session=latest_completed,
        symbol_count=symbol_count,
        manifest_symbol_count=manifest.symbol_count if manifest else None,
        symbol_count_delta=(
            symbol_count - manifest.symbol_count if manifest else None
        ),
        row_count=row_count,
        manifest_row_count=manifest.total_row_count if manifest else None,
        row_count_delta=(
            row_count - manifest.total_row_count if manifest else None
        ),
        manifest_digest=manifest.manifest_digest if manifest else None,
    )


__all__ = [
    "ANOMALY_CLASSES",
    "FROZEN_QUOTE_RUN_THRESHOLD",
    "QUARANTINE_LEDGER_SYMBOL",
    "AnomalyClass",
    "CorporateActionEvent",
    "Disposition",
    "DQScanReport",
    "FreshnessDriftSummary",
    "QuarantineLedger",
    "QuarantineRecord",
    "Severity",
    "append_quarantine_record",
    "append_quarantine_records",
    "build_quarantine_record",
    "canonical_order",
    "check_ingest_dq",
    "compute_ledger_digest",
    "evaluate_frame_dq",
    "freshness_drift_summary",
    "persist_high_severity_records",
    "read_quarantine_ledger",
    "scan_library_dq",
    "scan_provider_seam_conflicts",
]
