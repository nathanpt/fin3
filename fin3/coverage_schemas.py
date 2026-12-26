"""Immutable schema models for the daily bar coverage contract (v1).

Defines the closed coverage status/reason/flag enums, the manifest
(``CoverageReport``), per-symbol summary (``SymbolCoverageSummary``), and
per-session record (``SessionCoverageRecord``) models, plus canonical JSON
hashing for the content-addressed report identity.

The contract is read-only and derived: none of these models touch storage.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Annotated, Any, Literal

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from fin3.schemas import AssetType, Resolution

COVERAGE_GENERATOR = "fin3-coverage/1"
"""Generator identifier written into every coverage report manifest."""

SESSION_INDEX_NAMES: tuple[str, ...] = ("library", "symbol", "session")
"""Sorted MultiIndex names of the coverage session DataFrame."""

SESSION_VALUE_COLUMNS: tuple[str, ...] = (
    "status",
    "reason",
    "stored_rows",
    "observed_rows",
    "padding_rows",
    "flags",
)
"""Ordered value columns of the coverage session DataFrame."""

_HASH_EXCLUDED_FIELDS: set[str] = {
    "report_id",
    "generated_at",
    "totals",
    "summaries",
    "session_records",
}
"""Derived metadata and hashed payload fields excluded from ``manifest_core``."""


class CoverageStatus(str, Enum):
    """Closed classification of one symbol/session coverage record."""

    OBSERVED = "observed"
    MISSING = "missing"
    PRE_LISTING = "pre_listing"
    POST_DELISTING = "post_delisting"
    UNKNOWN_LIFECYCLE = "unknown_lifecycle"
    OFF_CALENDAR = "off_calendar"


class CoverageReason(str, Enum):
    """Closed reason paired with :class:`CoverageStatus`."""

    COMPLETE = "complete"
    ABSENT_ROW = "absent_row"
    PADDING_ONLY = "padding_only"
    BEFORE_IPO = "before_ipo"
    AFTER_DELIST = "after_delist"
    IPO_UNKNOWN = "ipo_unknown"
    DELIST_UNKNOWN = "delist_unknown"
    NO_OBSERVATIONS = "no_observations"
    STORED_OFF_CALENDAR = "stored_off_calendar"


class CoverageFlag(str, Enum):
    """Closed anomaly flags (sorted, unique per record and summary)."""

    OBSERVED_BEFORE_IPO = "observed_before_ipo"
    OBSERVED_AFTER_DELIST = "observed_after_delist"
    EXCESS_ROWS = "excess_rows"


StrictNonNegInt = Annotated[int, Field(strict=True, ge=0)]
StrictPositiveInt = Annotated[int, Field(strict=True, ge=1)]
StrictBool = Annotated[bool, Field(strict=True)]


def canonical_json(payload: object) -> str:
    """Return canonical JSON: sorted keys, compact separators, UTF-8 text."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def canonical_sha256(payload: object) -> str:
    """Return the SHA-256 hex digest of the canonical JSON *payload*."""
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def compute_report_id(
    manifest_core: Mapping[str, Any],
    summaries: tuple[SymbolCoverageSummary, ...],
    session_records: tuple[SessionCoverageRecord, ...],
) -> str:
    """Return the content-addressed report ID for the canonical inputs."""
    payload = {
        "manifest": dict(manifest_core),
        "summaries": [s.model_dump(mode="json") for s in summaries],
        "session_records": [r.model_dump(mode="json") for r in session_records],
    }
    return "cov1-" + canonical_sha256(payload)


def _validate_strict_date(value: object) -> date:
    """Accept exact ISO ``YYYY-MM-DD`` strings or ``date`` objects (not datetimes)."""
    if isinstance(value, datetime):
        raise ValueError("expected a date, not a datetime")
    if isinstance(value, str):
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError(f"date {value!r} is not exact ISO YYYY-MM-DD")
        return parsed
    if not isinstance(value, date):
        raise ValueError("expected an ISO YYYY-MM-DD date or date object")
    return value


def _validate_optional_date(value: object) -> date | None:
    """Accept ``None`` or a strict date value."""
    if value is None:
        return None
    return _validate_strict_date(value)


def _validate_flags(value: tuple[CoverageFlag, ...]) -> tuple[CoverageFlag, ...]:
    """Require flags to be unique and sorted by enum value (never auto-fixed)."""
    if len(set(value)) != len(value):
        raise ValueError("flags must be unique")
    if list(value) != sorted(value, key=lambda flag: flag.value):
        raise ValueError("flags must be sorted by value")
    return value


def _validate_trimmed_str(value: str) -> str:
    """Require a nonempty string with no leading or trailing whitespace."""
    if value == "" or value != value.strip():
        raise ValueError("must be a nonempty trimmed string")
    return value


class CoverageTotals(BaseModel):
    """Aggregate counts derived from the report summaries and session records."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_records: StrictNonNegInt
    observed_sessions: StrictNonNegInt
    missing_sessions: StrictNonNegInt
    pre_listing_sessions: StrictNonNegInt
    post_delisting_sessions: StrictNonNegInt
    unknown_lifecycle_sessions: StrictNonNegInt
    off_calendar_sessions: StrictNonNegInt
    stored_rows: StrictNonNegInt
    observed_rows: StrictNonNegInt
    padding_rows: StrictNonNegInt
    symbols_with_missing: StrictNonNegInt
    symbols_with_unknown_lifecycle: StrictNonNegInt
    symbols_with_off_calendar: StrictNonNegInt


class SessionCoverageRecord(BaseModel):
    """Per-(library, symbol, session) coverage classification record."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    library: str
    symbol: str
    session: date
    status: CoverageStatus
    reason: CoverageReason
    stored_rows: StrictNonNegInt
    observed_rows: StrictNonNegInt
    padding_rows: StrictNonNegInt
    flags: tuple[CoverageFlag, ...]

    @field_validator("library", "symbol")
    @classmethod
    def _trimmed_str(cls, value: str) -> str:
        return _validate_trimmed_str(value)

    @field_validator("session", mode="before")
    @classmethod
    def _strict_date(cls, value: object) -> date:
        return _validate_strict_date(value)

    @field_validator("flags")
    @classmethod
    def _flags(cls, value: tuple[CoverageFlag, ...]) -> tuple[CoverageFlag, ...]:
        return _validate_flags(value)

    @model_validator(mode="after")
    def _validate_contract(self) -> "SessionCoverageRecord":
        if self.stored_rows < self.observed_rows:
            raise ValueError("stored_rows must be >= observed_rows")
        if self.padding_rows != self.stored_rows - self.observed_rows:
            raise ValueError("padding_rows must equal stored_rows - observed_rows")

        expected_flags: set[CoverageFlag]
        if self.status is CoverageStatus.OBSERVED:
            if self.reason is not CoverageReason.COMPLETE:
                raise ValueError("observed status requires reason complete")
            if self.observed_rows <= 0:
                raise ValueError("observed status requires observed_rows > 0")
            expected_flags = (
                {CoverageFlag.EXCESS_ROWS}
                if self.stored_rows > 1 or self.observed_rows > 1
                else set()
            )
        elif self.status is CoverageStatus.MISSING:
            if self.observed_rows != 0:
                raise ValueError("missing status requires observed_rows == 0")
            expected_reason = (
                CoverageReason.ABSENT_ROW
                if self.stored_rows == 0
                else CoverageReason.PADDING_ONLY
            )
            if self.reason is not expected_reason:
                raise ValueError(
                    f"missing status requires reason {expected_reason.value}"
                )
            expected_flags = (
                {CoverageFlag.EXCESS_ROWS}
                if self.stored_rows > 1 or self.observed_rows > 1
                else set()
            )
        elif self.status is CoverageStatus.PRE_LISTING:
            if self.reason is not CoverageReason.BEFORE_IPO:
                raise ValueError("pre_listing status requires reason before_ipo")
            expected_flags = (
                {CoverageFlag.OBSERVED_BEFORE_IPO}
                if self.observed_rows > 0
                else set()
            )
        elif self.status is CoverageStatus.POST_DELISTING:
            if self.reason is not CoverageReason.AFTER_DELIST:
                raise ValueError("post_delisting status requires reason after_delist")
            expected_flags = (
                {CoverageFlag.OBSERVED_AFTER_DELIST}
                if self.observed_rows > 0
                else set()
            )
        elif self.status is CoverageStatus.UNKNOWN_LIFECYCLE:
            if self.reason not in {
                CoverageReason.IPO_UNKNOWN,
                CoverageReason.DELIST_UNKNOWN,
                CoverageReason.NO_OBSERVATIONS,
            }:
                raise ValueError("unknown_lifecycle status requires a lifecycle reason")
            if self.observed_rows != 0:
                raise ValueError(
                    "unknown_lifecycle status requires observed_rows == 0"
                )
            expected_flags = set()
        else:
            if self.reason is not CoverageReason.STORED_OFF_CALENDAR:
                raise ValueError("off_calendar status requires reason stored_off_calendar")
            if self.stored_rows <= 0:
                raise ValueError("off_calendar status requires stored_rows > 0")
            expected_flags = set()

        if set(self.flags) != expected_flags:
            raise ValueError("flags do not match the status/count contract")
        return self


class SymbolCoverageSummary(BaseModel):
    """Per-symbol aggregate coverage summary plus lifecycle facts used."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    library: str
    symbol: str
    lifecycle_present: StrictBool
    ipo_date: date | None
    delist_date: date | None
    first_observed_session: date | None
    last_observed_session: date | None
    sessions_total: StrictNonNegInt
    observed_sessions: StrictNonNegInt
    missing_sessions: StrictNonNegInt
    pre_listing_sessions: StrictNonNegInt
    post_delisting_sessions: StrictNonNegInt
    unknown_lifecycle_sessions: StrictNonNegInt
    off_calendar_sessions: StrictNonNegInt
    stored_rows: StrictNonNegInt
    observed_rows: StrictNonNegInt
    padding_rows: StrictNonNegInt
    flags: tuple[CoverageFlag, ...]

    @field_validator("library", "symbol")
    @classmethod
    def _trimmed_str(cls, value: str) -> str:
        return _validate_trimmed_str(value)

    @field_validator(
        "ipo_date",
        "delist_date",
        "first_observed_session",
        "last_observed_session",
        mode="before",
    )
    @classmethod
    def _optional_date(cls, value: object) -> date | None:
        return _validate_optional_date(value)

    @field_validator("flags")
    @classmethod
    def _flags(cls, value: tuple[CoverageFlag, ...]) -> tuple[CoverageFlag, ...]:
        return _validate_flags(value)

    @model_validator(mode="after")
    def _validate_consistency(self) -> "SymbolCoverageSummary":
        status_total = (
            self.observed_sessions
            + self.missing_sessions
            + self.pre_listing_sessions
            + self.post_delisting_sessions
            + self.unknown_lifecycle_sessions
            + self.off_calendar_sessions
        )
        if self.sessions_total != status_total:
            raise ValueError("sessions_total must equal the status session sums")
        if self.stored_rows < self.observed_rows:
            raise ValueError("stored_rows must be >= observed_rows")
        if self.padding_rows != self.stored_rows - self.observed_rows:
            raise ValueError("padding_rows must equal stored_rows - observed_rows")
        if (self.first_observed_session is None) != (
            self.last_observed_session is None
        ):
            raise ValueError(
                "first_observed_session and last_observed_session must both be set or null"
            )
        if (
            self.first_observed_session is not None
            and self.last_observed_session is not None
            and self.first_observed_session > self.last_observed_session
        ):
            raise ValueError(
                "first_observed_session must be <= last_observed_session"
            )
        if not self.lifecycle_present and (
            self.ipo_date is not None or self.delist_date is not None
        ):
            raise ValueError(
                "lifecycle bounds require lifecycle_present to be true"
            )
        if (
            self.ipo_date is not None
            and self.delist_date is not None
            and self.ipo_date > self.delist_date
        ):
            raise ValueError("ipo_date must be <= delist_date")
        return self


class CoverageReport(BaseModel):
    """Self-contained immutable daily bar coverage report."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1]
    report_id: str
    generated_at: datetime
    generator: str
    library: str
    asset_type: AssetType
    resolution: Resolution
    calendar: str
    calendar_version: str | None
    observation_rule: Literal["volume_positive", "close_non_null"]
    window_start: date
    window_end: date
    calendar_sessions: StrictPositiveInt
    symbol_count: StrictNonNegInt
    source_digest: str
    lifecycle_source: Literal["fin3-metadata", "none"]
    lifecycle_scope: Literal["symbol_global"]
    lifecycle_digest: str | None
    totals: CoverageTotals
    summaries: tuple[SymbolCoverageSummary, ...]
    session_records: tuple[SessionCoverageRecord, ...]

    @field_validator("schema_version", mode="before")
    @classmethod
    def _literal_one(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, int) or value != 1:
            raise ValueError("schema_version must be the integer 1")
        return value

    @field_validator("report_id")
    @classmethod
    def _report_id_format(cls, value: str) -> str:
        if re.fullmatch(r"cov1-[0-9a-f]{64}", value) is None:
            raise ValueError("report_id must be 'cov1-' plus 64 lowercase hex chars")
        return value

    @field_validator("generated_at")
    @classmethod
    def _generated_at_utc(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() != timedelta(0):
            raise ValueError("generated_at must be a UTC offset-aware datetime")
        return value.astimezone(timezone.utc)

    @field_validator("generator", "library", "calendar")
    @classmethod
    def _trimmed_str(cls, value: str) -> str:
        return _validate_trimmed_str(value)

    @field_validator("asset_type")
    @classmethod
    def _reject_options(cls, value: AssetType) -> AssetType:
        if value is AssetType.OPTIONS:
            raise ValueError("CoverageReport does not support options chains")
        return value

    @field_validator("resolution")
    @classmethod
    def _require_daily(cls, value: Resolution) -> Resolution:
        if value is not Resolution.ONE_DAY:
            raise ValueError("CoverageReport v1 supports only daily resolution")
        return value

    @field_validator("window_start", "window_end", mode="before")
    @classmethod
    def _strict_date(cls, value: object) -> date:
        return _validate_strict_date(value)

    @field_validator("source_digest")
    @classmethod
    def _source_digest_hex(cls, value: str) -> str:
        if re.fullmatch(r"[0-9a-f]{64}", value) is None:
            raise ValueError("source_digest must be 64 lowercase hex characters")
        return value

    @field_validator("lifecycle_digest")
    @classmethod
    def _lifecycle_digest_hex(cls, value: str | None) -> str | None:
        if value is not None and re.fullmatch(r"[0-9a-f]{64}", value) is None:
            raise ValueError(
                "lifecycle_digest must be 64 lowercase hex characters or null"
            )
        return value

    @model_validator(mode="after")
    def _validate_report(self) -> "CoverageReport":
        if self.window_start > self.window_end:
            raise ValueError("window_start must be <= window_end")

        if self.asset_type is AssetType.CRYPTO:
            expected_calendar = "continuous"
            if self.calendar != expected_calendar:
                raise ValueError("crypto report calendar must be continuous")
            if self.calendar_version is not None:
                raise ValueError("crypto report calendar_version must be null")
        else:
            mic = self.asset_type.mic_code
            if mic is None:
                raise ValueError("asset type has no exchange calendar")
            expected_calendar = mic
            if self.calendar != expected_calendar:
                raise ValueError(
                    f"calendar {self.calendar!r} does not match asset_type "
                    f"{self.asset_type.value!r} (expected {expected_calendar!r})"
                )
            if self.calendar_version is None:
                raise ValueError("exchange report calendar_version must be set")

        expected_rule: Literal["volume_positive", "close_non_null"] = (
            "close_non_null"
            if self.asset_type in (AssetType.INDEX_US, AssetType.RATES_US)
            else "volume_positive"
        )
        if self.observation_rule != expected_rule:
            raise ValueError(
                f"observation_rule {self.observation_rule!r} does not match "
                f"asset_type {self.asset_type.value!r} (expected {expected_rule!r})"
            )

        if self.lifecycle_source == "none":
            if self.lifecycle_digest is not None:
                raise ValueError(
                    "lifecycle_digest must be null when lifecycle_source is none"
                )
            if any(summary.lifecycle_present for summary in self.summaries):
                raise ValueError(
                    "lifecycle_present summaries require lifecycle_source fin3-metadata"
                )
        elif self.lifecycle_digest is None:
            raise ValueError(
                "lifecycle_digest is required when lifecycle_source is fin3-metadata"
            )

        if len(self.summaries) != self.symbol_count:
            raise ValueError("symbol_count must equal the number of summaries")
        summary_symbols = [summary.symbol for summary in self.summaries]
        if summary_symbols != sorted(set(summary_symbols)):
            raise ValueError("summaries must be sorted and unique by symbol")
        for summary in self.summaries:
            if summary.library != self.library:
                raise ValueError("summary library must match report library")

        record_keys = [
            (record.library, record.symbol, record.session)
            for record in self.session_records
        ]
        if record_keys != sorted(set(record_keys)):
            raise ValueError(
                "session_records must be sorted and unique by (library, symbol, session)"
            )
        summary_symbol_set = set(summary_symbols)
        by_symbol: dict[str, list[SessionCoverageRecord]] = {}
        for record in self.session_records:
            if record.library != self.library:
                raise ValueError("session record library must match report library")
            if record.symbol not in summary_symbol_set:
                raise ValueError("session record symbol is missing from summaries")
            by_symbol.setdefault(record.symbol, []).append(record)

        for summary in self.summaries:
            recs = by_symbol.get(summary.symbol, [])
            if summary.sessions_total != len(recs):
                raise ValueError(
                    f"{summary.symbol}: sessions_total does not match record count"
                )
            if (
                summary.sessions_total - summary.off_calendar_sessions
                != self.calendar_sessions
            ):
                raise ValueError(
                    f"{summary.symbol}: expected session count does not match "
                    "calendar_sessions"
                )
            if summary.observed_sessions != sum(
                1 for rec in recs if rec.status is CoverageStatus.OBSERVED
            ):
                raise ValueError(f"{summary.symbol}: observed_sessions mismatch")
            if summary.missing_sessions != sum(
                1 for rec in recs if rec.status is CoverageStatus.MISSING
            ):
                raise ValueError(f"{summary.symbol}: missing_sessions mismatch")
            if summary.pre_listing_sessions != sum(
                1 for rec in recs if rec.status is CoverageStatus.PRE_LISTING
            ):
                raise ValueError(f"{summary.symbol}: pre_listing_sessions mismatch")
            if summary.post_delisting_sessions != sum(
                1 for rec in recs if rec.status is CoverageStatus.POST_DELISTING
            ):
                raise ValueError(f"{summary.symbol}: post_delisting_sessions mismatch")
            if summary.unknown_lifecycle_sessions != sum(
                1 for rec in recs if rec.status is CoverageStatus.UNKNOWN_LIFECYCLE
            ):
                raise ValueError(
                    f"{summary.symbol}: unknown_lifecycle_sessions mismatch"
                )
            if summary.off_calendar_sessions != sum(
                1 for rec in recs if rec.status is CoverageStatus.OFF_CALENDAR
            ):
                raise ValueError(f"{summary.symbol}: off_calendar_sessions mismatch")
            if summary.stored_rows != sum(rec.stored_rows for rec in recs):
                raise ValueError(f"{summary.symbol}: stored_rows mismatch")
            if summary.observed_rows != sum(rec.observed_rows for rec in recs):
                raise ValueError(f"{summary.symbol}: observed_rows mismatch")
            if summary.padding_rows != sum(rec.padding_rows for rec in recs):
                raise ValueError(f"{summary.symbol}: padding_rows mismatch")
            if set(summary.flags) != {flag for rec in recs for flag in rec.flags}:
                raise ValueError(f"{summary.symbol}: flags mismatch")

        expected_totals = CoverageTotals(
            session_records=sum(s.sessions_total for s in self.summaries),
            observed_sessions=sum(s.observed_sessions for s in self.summaries),
            missing_sessions=sum(s.missing_sessions for s in self.summaries),
            pre_listing_sessions=sum(s.pre_listing_sessions for s in self.summaries),
            post_delisting_sessions=sum(
                s.post_delisting_sessions for s in self.summaries
            ),
            unknown_lifecycle_sessions=sum(
                s.unknown_lifecycle_sessions for s in self.summaries
            ),
            off_calendar_sessions=sum(s.off_calendar_sessions for s in self.summaries),
            stored_rows=sum(s.stored_rows for s in self.summaries),
            observed_rows=sum(s.observed_rows for s in self.summaries),
            padding_rows=sum(s.padding_rows for s in self.summaries),
            symbols_with_missing=sum(
                1 for s in self.summaries if s.missing_sessions > 0
            ),
            symbols_with_unknown_lifecycle=sum(
                1 for s in self.summaries if s.unknown_lifecycle_sessions > 0
            ),
            symbols_with_off_calendar=sum(
                1 for s in self.summaries if s.off_calendar_sessions > 0
            ),
        )
        if self.totals != expected_totals:
            raise ValueError("totals do not match summaries")
        if self.totals.session_records != len(self.session_records):
            raise ValueError("totals.session_records does not match session_records")

        core = self.model_dump(mode="json", exclude=_HASH_EXCLUDED_FIELDS)
        expected_report_id = compute_report_id(
            core, self.summaries, self.session_records
        )
        if self.report_id != expected_report_id:
            raise ValueError("report_id does not match the content hash")
        return self

    def to_json(self) -> str:
        """Serialize the report to canonical JSON (sorted keys, compact)."""
        return canonical_json(self.model_dump(mode="json"))

    def to_dataframe(self) -> pd.DataFrame:
        """Return the session records as a canonical MultiIndex DataFrame."""
        records = self.session_records
        index = pd.MultiIndex.from_arrays(
            [
                pd.Index([r.library for r in records], dtype=object),
                pd.Index([r.symbol for r in records], dtype=object),
                pd.DatetimeIndex(
                    [pd.Timestamp(r.session) for r in records],
                    tz=None,
                    dtype="datetime64[ns]",
                ),
            ],
            names=SESSION_INDEX_NAMES,
        )
        return pd.DataFrame(
            {
                "status": pd.Series(
                    [r.status.value for r in records],
                    dtype=object,
                    index=index,
                ),
                "reason": pd.Series(
                    [r.reason.value for r in records],
                    dtype=object,
                    index=index,
                ),
                "stored_rows": pd.Series(
                    [r.stored_rows for r in records],
                    dtype="int64",
                    index=index,
                ),
                "observed_rows": pd.Series(
                    [r.observed_rows for r in records],
                    dtype="int64",
                    index=index,
                ),
                "padding_rows": pd.Series(
                    [r.padding_rows for r in records],
                    dtype="int64",
                    index=index,
                ),
                "flags": pd.Series(
                    [tuple(flag.value for flag in r.flags) for r in records],
                    dtype=object,
                    index=index,
                ),
            },
            index=index,
        )
