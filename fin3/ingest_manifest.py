"""Bitemporal library-level ingest manifests (M1–M3).

Each production data library carries one reserved metadata record in
``fin3-metadata`` at ``__ingest_manifest__<library>``. The record is
authoritative, content-addressed by ``manifest_digest``, and readable strictly
read-only without touching data libraries or calling providers.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import date, datetime, timezone
from typing import Any, Literal

import pandas as pd
from pydantic import (
    BaseModel,
    ConfigDict,
    field_serializer,
    field_validator,
    model_validator,
)

from fin3.exceptions import ConfigurationError, IngestManifestError, StorageError
from fin3.options_schemas import ChainCoverageManifest, ChainCoverageManifestV2
from fin3.schemas import METADATA_LIBRARY
from fin3.storage.base import StorageBackend

INGEST_MANIFEST_PREFIX = "__ingest_manifest__"
"""Reserved symbol prefix in ``fin3-metadata`` for library ingest manifests."""

PriceBasis = Literal[
    "price_only",
    "split_adjusted_price_only",
    "total_return",
    "unknown",
    "not_applicable",
]
ProviderSlug = Literal["databento", "cboe", "fred", "eodhd", "orats", "sharadar"]

LIBRARY_INGEST_DEFAULTS: dict[str, dict[str, str]] = {
    "equities-1d-databento": {
        "provider": "databento",
        "venue": "ARCX.PILLAR",
        "price_basis": "unknown",
        "adjustment_policy_note": (
            "raw unadjusted Arca OHLCV; no dividend reinvestment; "
            "adjustment basis unknown"
        ),
    },
    "equities-1d-equs-mini": {
        "provider": "databento",
        "venue": "EQUS.MINI",
        "price_basis": "unknown",
        "adjustment_policy_note": (
            "raw unadjusted EQUS.MINI OHLCV; no dividend reinvestment; "
            "adjustment basis unknown"
        ),
    },
    "equities-1m-databento": {
        "provider": "databento",
        "venue": "ARCX.PILLAR",
        "price_basis": "price_only",
        "adjustment_policy_note": (
            "raw unadjusted Arca minute OHLCV; no dividend reinvestment"
        ),
    },
    "equities-nbbo-1m-databento": {
        "provider": "databento",
        "venue": "EQUS.MINI",
        "price_basis": "price_only",
        "adjustment_policy_note": (
            "raw Databento EQUS.MINI bbo-1m NBBO quotes; price-only, no adjustment"
        ),
    },
    "indices-1d-cboe": {
        "provider": "cboe",
        "venue": "CBOE_INDEX",
        "price_basis": "not_applicable",
        "adjustment_policy_note": (
            "published Cboe volatility index close levels; non-price-adjusted series"
        ),
    },
    "rates-1d-fred": {
        "provider": "fred",
        "venue": "FRED_CSV",
        "price_basis": "not_applicable",
        "adjustment_policy_note": (
            "FRED published daily rate levels; non-price-adjusted series"
        ),
    },
    "options-eod-eodhd": {
        "provider": "eodhd",
        "venue": "EODHD_US_OPTIONS",
        "price_basis": "unknown",
        "adjustment_policy_note": (
            "as-published EOD option chains; vendor adjustment convention unverified"
        ),
    },
}
"""Closed initial production library metadata registry (locked 2027-01-02)."""

_HEX64 = "0123456789abcdef"


def _is_hex64(value: str) -> bool:
    return len(value) == 64 and all(char in _HEX64 for char in value)


def _strict_nonnegative_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} must be a strict nonnegative integer")
    return value


def _canonical_utc_timestamp(value: object, field: str) -> datetime:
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


def _canonical_json_value(value: object) -> object:
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("canonical manifest timestamps must be timezone-aware")
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _canonical_json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical_json_value(item) for item in value]
    return value


def compute_ingest_manifest_digest(payload: Mapping[str, object]) -> str:
    """Compute canonical SHA-256 over manifest fields excluding digest."""
    fields = {
        key: _canonical_json_value(value)
        for key, value in payload.items()
        if key != "manifest_digest"
    }
    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class IngestManifest(BaseModel):
    """Exact schema_version 1 bitemporal library ingest manifest."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    library: str
    provider: ProviderSlug
    venue: str
    price_basis: PriceBasis
    knowledge_time_utc: datetime
    last_success_utc: datetime
    vendor_snapshot_date: date | None
    coverage_start: date | None
    coverage_end: date | None
    symbol_count: int
    total_row_count: int
    adjustment_policy_note: str
    restatement_detected: bool
    previous_manifest_digest: str | None
    manifest_digest: str

    @field_validator("schema_version", mode="before")
    @classmethod
    def _literal_one(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, int) or value != 1:
            raise ValueError("schema_version must be the integer 1")
        return value

    @field_validator("library", "venue", "adjustment_policy_note")
    @classmethod
    def _nonblank_string(cls, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("field must be a nonblank string")
        return value

    @field_validator("knowledge_time_utc", "last_success_utc", mode="before")
    @classmethod
    def _utc_timestamp(cls, value: object, info: Any) -> datetime:
        return _canonical_utc_timestamp(value, info.field_name)

    @field_serializer("knowledge_time_utc", "last_success_utc", when_used="json")
    def _serialize_utc(self, value: datetime) -> str:
        return value.astimezone(timezone.utc).isoformat()

    @field_validator(
        "vendor_snapshot_date", "coverage_start", "coverage_end", mode="before"
    )
    @classmethod
    def _iso_date_fields(cls, value: object, info: Any) -> date | None:
        return _optional_iso_date(value, info.field_name)

    @field_validator("symbol_count", "total_row_count", mode="before")
    @classmethod
    def _strict_counts(cls, value: object, info: Any) -> int:
        return _strict_nonnegative_int(value, info.field_name)

    @field_validator("restatement_detected", mode="before")
    @classmethod
    def _strict_bool(cls, value: object) -> bool:
        if not isinstance(value, bool):
            raise ValueError("restatement_detected must be an actual bool")
        return value

    @field_validator("previous_manifest_digest", mode="before")
    @classmethod
    def _optional_digest(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not _is_hex64(value):
            raise ValueError(
                "previous_manifest_digest must be 64 lowercase hex characters or null"
            )
        return value

    @field_validator("manifest_digest")
    @classmethod
    def _required_digest(cls, value: str) -> str:
        if not isinstance(value, str) or not _is_hex64(value):
            raise ValueError("manifest_digest must be 64 lowercase hex characters")
        return value

    @model_validator(mode="after")
    def _coverage_and_digest(self) -> IngestManifest:
        if (self.coverage_start is None) != (self.coverage_end is None):
            raise ValueError(
                "coverage_start and coverage_end must both be null or both dates"
            )
        if (
            self.coverage_start is not None
            and self.coverage_end is not None
            and self.coverage_start > self.coverage_end
        ):
            raise ValueError("coverage_start must not follow coverage_end")
        if self.restatement_detected and self.previous_manifest_digest is None:
            raise ValueError(
                "restatement_detected requires previous_manifest_digest"
            )
        expected = compute_ingest_manifest_digest(self.canonical_payload())
        if self.manifest_digest != expected:
            raise ValueError(
                "manifest_digest does not match canonical manifest fields"
            )
        return self

    def canonical_payload(self) -> dict[str, object]:
        """Return canonical fields excluding ``manifest_digest``."""
        return {
            "schema_version": self.schema_version,
            "library": self.library,
            "provider": self.provider,
            "venue": self.venue,
            "price_basis": self.price_basis,
            "knowledge_time_utc": self.knowledge_time_utc.astimezone(
                timezone.utc
            ).isoformat(),
            "last_success_utc": self.last_success_utc.astimezone(
                timezone.utc
            ).isoformat(),
            "vendor_snapshot_date": (
                self.vendor_snapshot_date.isoformat()
                if self.vendor_snapshot_date is not None
                else None
            ),
            "coverage_start": (
                self.coverage_start.isoformat()
                if self.coverage_start is not None
                else None
            ),
            "coverage_end": (
                self.coverage_end.isoformat()
                if self.coverage_end is not None
                else None
            ),
            "symbol_count": self.symbol_count,
            "total_row_count": self.total_row_count,
            "adjustment_policy_note": self.adjustment_policy_note,
            "restatement_detected": self.restatement_detected,
            "previous_manifest_digest": self.previous_manifest_digest,
        }

    def to_dict(self) -> dict[str, object]:
        """Return the complete canonical stored payload including digest."""
        payload = self.canonical_payload()
        payload["manifest_digest"] = self.manifest_digest
        return payload


LibraryIngestManifest = IngestManifest
"""Explicit alias for the library-level ingest manifest model."""


def build_ingest_manifest(
    *,
    library: str,
    provider: str,
    venue: str,
    price_basis: str,
    knowledge_time_utc: datetime,
    last_success_utc: datetime,
    vendor_snapshot_date: date | None,
    coverage_start: date | None,
    coverage_end: date | None,
    symbol_count: int,
    total_row_count: int,
    adjustment_policy_note: str,
    restatement_detected: bool,
    previous_manifest_digest: str | None,
) -> IngestManifest:
    """Construct a validated manifest with a computed canonical digest."""
    payload: dict[str, object] = {
        "schema_version": 1,
        "library": library,
        "provider": provider,
        "venue": venue,
        "price_basis": price_basis,
        "knowledge_time_utc": knowledge_time_utc,
        "last_success_utc": last_success_utc,
        "vendor_snapshot_date": vendor_snapshot_date,
        "coverage_start": coverage_start,
        "coverage_end": coverage_end,
        "symbol_count": symbol_count,
        "total_row_count": total_row_count,
        "adjustment_policy_note": adjustment_policy_note,
        "restatement_detected": restatement_detected,
        "previous_manifest_digest": previous_manifest_digest,
    }
    payload["manifest_digest"] = compute_ingest_manifest_digest(payload)
    return IngestManifest.model_validate(payload)


def ingest_manifest_symbol(library: str) -> str:
    """Return the reserved ``fin3-metadata`` symbol for *library*."""
    if not isinstance(library, str) or not library.strip():
        raise ValueError("library must be a nonblank string")
    return f"{INGEST_MANIFEST_PREFIX}{library}"


def _parse_options_root_manifest(
    metadata: object, symbol: str
) -> ChainCoverageManifest | ChainCoverageManifestV2:
    if not isinstance(metadata, dict):
        raise IngestManifestError(
            f"options root {symbol!r} has no coverage manifest metadata"
        )
    version = metadata.get("schema_version")
    try:
        if version == 1 and not isinstance(version, bool):
            return ChainCoverageManifest.model_validate(metadata)
        if version == 2 and not isinstance(version, bool):
            return ChainCoverageManifestV2.model_validate(metadata)
    except Exception as exc:
        raise IngestManifestError(
            f"options root {symbol!r} manifest is corrupt: {exc}"
        ) from exc
    raise IngestManifestError(
        f"options root {symbol!r} has unsupported schema_version {version!r}"
    )


def _library_stats(
    storage: StorageBackend, library: str
) -> tuple[int, int, date | None, date | None]:
    """Return (symbol_count, total_row_count, coverage_start, coverage_end)."""
    symbols = [
        symbol
        for symbol in sorted(storage.list_symbols(library))
        if not symbol.startswith("__")
    ]
    total_rows = 0
    first_dates: list[date] = []
    last_dates: list[date] = []
    if library.startswith("options-eod-"):
        for symbol in symbols:
            entry = storage.read_metadata(library, symbol)
            if entry is None:
                continue
            manifest = _parse_options_root_manifest(entry.metadata, symbol)
            total_rows += sum(day.contract_count for day in manifest.days)
            observed = [day.as_of for day in manifest.days if day.contract_count > 0]
            if observed:
                first_dates.append(observed[0])
                last_dates.append(observed[-1])
    else:
        for symbol in symbols:
            frame = storage.read(library, symbol)
            if frame is None or frame.empty:
                continue
            total_rows += len(frame)
            if not isinstance(frame.index, pd.DatetimeIndex):
                continue
            if "close" in frame.columns:
                if library.startswith("equities-") and "volume" in frame.columns:
                    mask = frame["close"].notna() & (
                        frame["volume"].fillna(0) > 0
                    )
                else:
                    mask = frame["close"].notna()
            elif {"bid_px_00", "ask_px_00"}.issubset(frame.columns):
                mask = frame["bid_px_00"].notna() & frame["ask_px_00"].notna()
            else:
                mask = frame.notna().any(axis=1)
            if bool(mask.any()):
                observed_index = frame.index[mask]
                first_dates.append(observed_index.min().date())
                last_dates.append(observed_index.max().date())
    return (
        len(symbols),
        total_rows,
        min(first_dates) if first_dates else None,
        max(last_dates) if last_dates else None,
    )


def read_library_manifest(
    storage: StorageBackend, library: str
) -> IngestManifest | None:
    """Read a library's ingest manifest strictly read-only.

    Returns ``None`` when the library has not been migrated to emit one.
    Raises :class:`IngestManifestError` on corrupt metadata, digest mismatch,
    naive timestamps, unknown keys, or a mismatched library name.
    """
    symbol = ingest_manifest_symbol(library)
    try:
        entry = storage.read_metadata(METADATA_LIBRARY, symbol)
    except StorageError as exc:
        raise IngestManifestError(
            f"failed to read ingest manifest for {library!r}: {exc}"
        ) from exc
    if entry is None:
        return None
    if not isinstance(entry.metadata, dict):
        raise IngestManifestError(
            f"stored ingest manifest for {library!r} is not a mapping"
        )
    try:
        manifest = IngestManifest.model_validate(entry.metadata)
    except Exception as exc:
        raise IngestManifestError(
            f"stored ingest manifest for {library!r} is invalid: {exc}"
        ) from exc
    if manifest.library != library:
        raise IngestManifestError(
            f"stored ingest manifest library {manifest.library!r} does not match "
            f"requested library {library!r}"
        )
    return manifest


def update_library_manifest(
    storage: StorageBackend,
    library: str,
    *,
    now: datetime | None = None,
    event_start: date | datetime | None = None,
    provider: str | None = None,
    venue: str | None = None,
    price_basis: str | None = None,
    adjustment_policy_note: str | None = None,
    vendor_snapshot_date: date | None = None,
    restatement_detected: bool | None = None,
) -> IngestManifest:
    """Recompute and atomically write one library ingest manifest.

    Must be called after a verified data write. The single manifest record is
    written to ``fin3-metadata`` after the data commit; a manifest write error
    propagates loudly. For production libraries the initial provider/venue/
    price_basis defaults are fixed in :data:`LIBRARY_INGEST_DEFAULTS`; callers
    may override them or supply all fields for a scratch library.
    """
    defaults = dict(LIBRARY_INGEST_DEFAULTS.get(library, {}))
    if provider is not None:
        defaults["provider"] = provider
    if venue is not None:
        defaults["venue"] = venue
    if price_basis is not None:
        defaults["price_basis"] = price_basis
    if adjustment_policy_note is not None:
        defaults["adjustment_policy_note"] = adjustment_policy_note
    required = ("provider", "venue", "price_basis", "adjustment_policy_note")
    missing = [key for key in required if not defaults.get(key)]
    if missing:
        raise ConfigurationError(
            f"no ingest manifest defaults for library {library!r}; provide "
            f"explicit values for {missing}"
        )

    previous = read_library_manifest(storage, library)
    previous_digest = previous.manifest_digest if previous is not None else None
    if restatement_detected is None:
        if (
            previous is not None
            and previous.coverage_end is not None
            and event_start is not None
        ):
            event_date = (
                event_start.date()
                if isinstance(event_start, datetime)
                else event_start
            )
            restatement = event_date < previous.coverage_end
        else:
            restatement = False
    else:
        if not isinstance(restatement_detected, bool):
            raise ValueError("restatement_detected must be an actual bool or None")
        restatement = restatement_detected
    if restatement and previous_digest is None:
        raise IngestManifestError(
            "cannot record a restatement without a previous ingest manifest"
        )

    if now is not None:
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware UTC")
        timestamp = now.astimezone(timezone.utc)
    else:
        timestamp = datetime.now(timezone.utc)
    symbol_count, total_rows, coverage_start, coverage_end = _library_stats(
        storage, library
    )
    manifest = build_ingest_manifest(
        library=library,
        provider=defaults["provider"],
        venue=defaults["venue"],
        price_basis=defaults["price_basis"],
        knowledge_time_utc=timestamp,
        last_success_utc=timestamp,
        vendor_snapshot_date=vendor_snapshot_date,
        coverage_start=coverage_start,
        coverage_end=coverage_end,
        symbol_count=symbol_count,
        total_row_count=total_rows,
        adjustment_policy_note=defaults["adjustment_policy_note"],
        restatement_detected=restatement,
        previous_manifest_digest=previous_digest,
    )
    record = pd.DataFrame(
        [
            {
                "library": manifest.library,
                "manifest_digest": manifest.manifest_digest,
            }
        ]
    )
    try:
        storage.write(
            METADATA_LIBRARY,
            ingest_manifest_symbol(library),
            record,
            metadata=manifest.to_dict(),
        )
    except StorageError:
        raise
    except Exception as exc:
        raise StorageError(
            f"failed to write ingest manifest for library {library!r}"
        ) from exc
    return manifest


class SymbolRevisionSummary(BaseModel):
    """Optional read-only per-symbol revision summary (M1.3)."""

    model_config = ConfigDict(extra="forbid")

    symbol: str
    first_observed: date | None
    last_observed: date | None
    knowledge_time_utc: datetime | None
    arctic_version: int


def read_symbol_revision_summary(
    storage: StorageBackend, library: str, symbol: str
) -> SymbolRevisionSummary | None:
    """Read one symbol's revision summary without mutating storage."""
    try:
        entry = storage.read_metadata(library, symbol)
    except StorageError:
        raise
    if entry is None:
        return None
    knowledge: datetime | None = None
    first_observed: date | None = None
    last_observed: date | None = None
    if library.startswith("options-eod-"):
        manifest = _parse_options_root_manifest(entry.metadata, symbol)
        observed = [day.as_of for day in manifest.days if day.contract_count > 0]
        if observed:
            first_observed = observed[0]
            last_observed = observed[-1]
        knowledge = manifest.retrieved_at.astimezone(timezone.utc)
    else:
        if isinstance(entry.metadata, dict):
            raw_downloaded = entry.metadata.get("downloaded_at")
            if isinstance(raw_downloaded, str):
                try:
                    parsed = datetime.fromisoformat(raw_downloaded)
                except ValueError:
                    parsed = None
                if parsed is not None and parsed.tzinfo is not None:
                    knowledge = parsed.astimezone(timezone.utc)
        frame = storage.read(library, symbol)
        if frame is not None and not frame.empty and isinstance(
            frame.index, pd.DatetimeIndex
        ):
            if "close" in frame.columns:
                mask = frame["close"].notna()
                if library.startswith("equities-") and "volume" in frame.columns:
                    mask = mask & (frame["volume"].fillna(0) > 0)
            else:
                mask = frame.notna().any(axis=1)
            if bool(mask.any()):
                observed_index = frame.index[mask]
                first_observed = observed_index.min().date()
                last_observed = observed_index.max().date()
    return SymbolRevisionSummary(
        symbol=symbol,
        first_observed=first_observed,
        last_observed=last_observed,
        knowledge_time_utc=knowledge,
        arctic_version=entry.version,
    )


__all__ = [
    "INGEST_MANIFEST_PREFIX",
    "LIBRARY_INGEST_DEFAULTS",
    "IngestManifest",
    "LibraryIngestManifest",
    "PriceBasis",
    "ProviderSlug",
    "SymbolRevisionSummary",
    "build_ingest_manifest",
    "compute_ingest_manifest_digest",
    "ingest_manifest_symbol",
    "read_library_manifest",
    "read_symbol_revision_summary",
    "update_library_manifest",
]
