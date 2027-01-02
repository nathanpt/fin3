"""Chain-shaped schemas and constants for historical EOD options.

This module defines the public contract for options EOD chain data: the
stored/read DataFrame shape (``CHAIN_COLUMNS``, ``empty_chain_frame``), the
OSI/OSI-style contract parsing helpers, and the metadata models that travel
with a stored root snapshot (``ChainCoverageManifest``) or a provider run
(``ChainFetchReport``).

Options chains never flow through the OHLCV schemas in :mod:`fin3.schemas`:
no padding, no aggregation, and no lifecycle bootstrap applies to them.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Literal

import pandas as pd
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from fin3.exceptions import SchemaValidationError

OPTIONS_EOD_LIBRARY = "options-eod-eodhd"
"""ArcticDB library (bucket) holding per-root chain snapshots."""

OPTIONS_PROVIDER_LIBRARIES: dict[str, str] = {
    "eodhd_options": OPTIONS_EOD_LIBRARY,
    "orats_eod": "options-eod-orats",
}
"""Closed registry mapping options provider names to provider-named libraries."""


def options_library_for_provider(provider: str) -> str:
    """Return the provider-named options library or raise on unknown provider."""
    try:
        return OPTIONS_PROVIDER_LIBRARIES[provider]
    except KeyError as exc:
        raise ValueError(
            f"unsupported options provider {provider!r}; expected one of "
            f"{sorted(OPTIONS_PROVIDER_LIBRARIES)}"
        ) from exc

CHAIN_REPORT_ATTR = "fin3_options"
"""DataFrame attrs key carrying the mandatory ``ChainFetchReport`` dump."""

STANDARD_COLUMNS = (
    "root",
    "osi_root",
    "expiry",
    "right",
    "expiration_type",
    "currency",
    "strike",
    "multiplier",
    "is_standard_contract",
    "open",
    "high",
    "low",
    "last",
    "bid",
    "ask",
    "bid_size",
    "ask_size",
    "volume",
    "open_interest",
    "implied_volatility",
    "midpoint",
    "theoretical",
    "delta",
    "gamma",
    "theta",
    "vega",
    "rho",
    "bid_timestamp_raw",
    "ask_timestamp_raw",
    "tradetime",
    "bid_timestamp_utc",
    "ask_timestamp_utc",
    "has_zero_bid",
    "has_zero_ask",
    "has_crossed_quote",
    "has_unresolved_quote_time",
    "has_non_session_label",
)
"""Ordered columns of the chain DataFrame (index: ``("as_of", "contract")``)."""

CHAIN_COLUMNS: tuple[str, ...] = STANDARD_COLUMNS
"""Public alias: exact column tuple of the chain DataFrame."""

PROJECTABLE_CHAIN_COLUMNS: frozenset[str] = frozenset(
    {
        "delta",
        "gamma",
        "theta",
        "vega",
        "rho",
        "theoretical",
        "bid_timestamp_raw",
        "ask_timestamp_raw",
        "tradetime",
    }
)
"""Columns that may be omitted from a projected chain read.

Everything else is mandatory: identity/OSI/strike/expiry/right/multiplier/
standard-contract fields, quotes/sizes/midpoint/last, volume, open interest,
implied volatility, UTC timestamps, and all quote-hygiene flags.
"""

MANDATORY_CHAIN_COLUMNS: tuple[str, ...] = tuple(
    column for column in CHAIN_COLUMNS if column not in PROJECTABLE_CHAIN_COLUMNS
)
"""Canonical columns that every projected chain frame must retain."""


def project_chain_columns(columns: Sequence[str] | None) -> tuple[str, ...]:
    """Validate a requested chain projection and return canonical order.

    ``None`` selects the full canonical ``CHAIN_COLUMNS`` tuple. Otherwise
    the request must contain every mandatory column and may omit only the
    closed :data:`PROJECTABLE_CHAIN_COLUMNS` set. The returned tuple is always
    in canonical column order.
    """
    if columns is None:
        return CHAIN_COLUMNS
    if isinstance(columns, (str, bytes)) or not isinstance(columns, Sequence):
        raise ValueError("columns must be a sequence of column names or None")
    requested: list[str] = []
    for column in columns:
        if not isinstance(column, str):
            raise ValueError("columns must contain only strings")
        requested.append(column)
    if len(set(requested)) != len(requested):
        raise ValueError("columns must not contain duplicates")
    unknown = [column for column in requested if column not in CHAIN_COLUMNS]
    if unknown:
        raise ValueError(f"unknown chain column(s): {unknown!r}")
    missing_mandatory = [
        column for column in MANDATORY_CHAIN_COLUMNS if column not in requested
    ]
    if missing_mandatory:
        raise ValueError(
            "projected chain read must retain mandatory column(s): "
            f"{missing_mandatory!r}"
        )
    requested_set = set(requested)
    return tuple(column for column in CHAIN_COLUMNS if column in requested_set)

_STRING_COLUMNS = frozenset(
    {
        "root",
        "osi_root",
        "expiry",
        "right",
        "expiration_type",
        "currency",
        "bid_timestamp_raw",
        "ask_timestamp_raw",
        "tradetime",
    }
)
_FLOAT_COLUMNS = frozenset(
    {
        "strike",
        "multiplier",
        "open",
        "high",
        "low",
        "last",
        "bid",
        "ask",
        "bid_size",
        "ask_size",
        "volume",
        "open_interest",
        "implied_volatility",
        "midpoint",
        "theoretical",
        "delta",
        "gamma",
        "theta",
        "vega",
        "rho",
    }
)
_BOOL_COLUMNS = frozenset(
    {
        "is_standard_contract",
        "has_zero_bid",
        "has_zero_ask",
        "has_crossed_quote",
        "has_unresolved_quote_time",
        "has_non_session_label",
    }
)
_UTC_TIMESTAMP_COLUMNS = ("bid_timestamp_utc", "ask_timestamp_utc")

CHAIN_INDEX_NAMES = ("as_of", "contract")
"""Sorted, unique MultiIndex names of the chain DataFrame."""

_OSI_PATTERN = re.compile(r"^([A-Z0-9.]{1,6})([0-9]{6})([CP])([0-9]{8})$")
_EOD_ID_PATTERN = re.compile(r"^(.+)-([0-9]{4}-[0-9]{2}-[0-9]{2})$")

# Sentinel reasons used by provider/orchestrator classification.
REASON_UNKNOWN_UNDERLYING: Literal["unknown_underlying"] = "unknown_underlying"
REASON_NO_CONTRACTS: Literal["source_returned_no_contracts"] = (
    "source_returned_no_contracts"
)
REASON_NO_ROWS: Literal["source_returned_no_rows"] = "source_returned_no_rows"
REASON_EXPIRY_BEFORE_WINDOW: Literal["expiry_before_window"] = "expiry_before_window"
REASON_EXPIRY_BEFORE_AS_OF: Literal["expiry_before_as_of"] = "expiry_before_as_of"
REASON_ROOT_NOT_INGESTED: Literal["root_not_ingested"] = "root_not_ingested"
REASON_OUTSIDE_COVERAGE: Literal["outside_ingested_coverage"] = (
    "outside_ingested_coverage"
)
REASON_DATE_NOT_INGESTED: Literal["date_not_ingested"] = "date_not_ingested"
REASON_NO_ROWS_FOR_EXPIRY: Literal["no_rows_for_expiry"] = "no_rows_for_expiry"
REASON_INCOMPLETE_EXTRACTION: Literal["incomplete_extraction"] = (
    "incomplete_extraction"
)
REASON_SNAPSHOT_VERSION_CHANGED: Literal["snapshot_version_changed"] = (
    "snapshot_version_changed"
)
REASON_CORRUPT_STATE: Literal["corrupt_state"] = "corrupt_state"


@dataclass(frozen=True)
class OSIComponents:
    """Parsed identity of a compact OSI/OSI-style option contract id."""

    root: str
    """OSI root (may be adjusted, e.g. an issue-suffixed symbol)."""
    expiry: date
    right: str
    """``"C"`` or ``"P"``."""
    strike: float
    """Strike as the 6-digit integer / 1,000 (exact thousandths)."""


def parse_osi_contract(contract: str) -> OSIComponents:
    """Parse a compact OCC/OSI option identifier.

    Raises
    ------
    ValueError
        If *contract* does not match the 1–6 character root, YYMMDD, C/P,
        8-digit strike pattern (strike interpreted as thousandths).
    """
    match = _OSI_PATTERN.match(contract)
    if match is None:
        raise ValueError(
            f"contract {contract!r} is not a compact OSI identifier "
            "(expected ROOT + YYMMDD + C/P + 8-digit thousandths strike)"
        )
    root, yymmdd, right, strike_digits = match.groups()
    expiry = date(2000 + int(yymmdd[:2]), int(yymmdd[2:4]), int(yymmdd[4:6]))
    strike = int(strike_digits) / 1000.0
    return OSIComponents(root=root, expiry=expiry, right=right, strike=strike)


@dataclass(frozen=True)
class EODIdComponents:
    """Parsed identity of a vendor per-contract EOD row id."""

    contract: str
    as_of: date


def parse_eod_id(eod_id: str) -> EODIdComponents:
    """Parse an ``CONTRACT-YYYY-MM-DD`` EOD observation id.

    Raises
    ------
    ValueError
        If the id does not end in an ISO date, or its contract prefix is not
        a compact OSI identifier.
    """
    match = _EOD_ID_PATTERN.match(eod_id)
    if match is None:
        raise ValueError(
            f"EOD id {eod_id!r} does not match CONTRACT-YYYY-MM-DD"
        )
    contract, iso = match.group(1), match.group(2)
    parse_osi_contract(contract)  # require an OSI-valid contract prefix
    as_of = date.fromisoformat(iso)
    return EODIdComponents(contract=contract, as_of=as_of)


def empty_chain_frame(columns: Sequence[str] | None = None) -> pd.DataFrame:
    """Return an empty chain DataFrame with the canonical or projected schema.

    Empty and nonempty frames share identical dtypes so storage round-trips
    and validation need no special cases beyond ArcticDB's own empty-frame
    dtype recast (handled by the options decoder). ``columns=None`` preserves
    the full canonical ``CHAIN_COLUMNS`` schema.
    """
    projected = project_chain_columns(columns)
    index = pd.MultiIndex.from_arrays(
        [
            pd.DatetimeIndex([], tz="UTC"),
            pd.Index([], dtype=object),
        ],
        names=CHAIN_INDEX_NAMES,
    )
    data: dict[str, Any] = {}
    for column in projected:
        if column in _STRING_COLUMNS:
            data[column] = pd.Series([], dtype=object)
        elif column in _FLOAT_COLUMNS:
            data[column] = pd.Series([], dtype="float64")
        elif column in _BOOL_COLUMNS:
            data[column] = pd.Series([], dtype=bool)
        elif column in _UTC_TIMESTAMP_COLUMNS:
            data[column] = pd.Series([], dtype="datetime64[ns, UTC]")
        else:  # pragma: no cover - column sets above are exhaustive
            raise AssertionError(f"unhandled column {column}")
    frame = pd.DataFrame(data, index=index)
    return frame


# ---------------------------------------------------------------------------
# Metadata models
# ---------------------------------------------------------------------------

CHAIN_CONVENTIONS: dict[str, str] = {
    "coverage_basis": "ingested_observations",
    "iv_source": "vendor",
    "iv_units": "decimal",
    "price_basis": "as_published_unverified_adjustments",
    "quote_units": "as_published_currency_units",
    "multiplier_source": "unavailable",
    "snapshot_clock": "unverified",
    "oi_clearing_date": "unverified",
    "volume_convention": "unverified",
    "zero_quote_meaning": "unverified",
    "survivorship_status": "unverified",
    "canonical_timezone": "UTC",
    "naive_quote_timezone": "unverified",
    "standard_contract_flag": "heuristic_not_deliverable_confirmation",
}
"""Exact convention key/value set required in every published manifest."""


class ChainDateCoverage(BaseModel):
    """Per-observation-date coverage record (metadata, never contract rows)."""

    model_config = ConfigDict(extra="forbid")

    as_of: date
    contract_count: int
    scope: Literal["root", "contracts"]
    selected_contracts: tuple[str, ...] | None
    reference_contract_count: int
    extraction_complete: bool
    reason: str | None

    @field_validator("contract_count", "reference_contract_count", mode="before")
    @classmethod
    def _strict_nonnegative_int(cls, value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("coverage counts must be strict integers")
        if value < 0:
            raise ValueError("coverage counts must be nonnegative")
        return value

    @field_validator("extraction_complete", mode="before")
    @classmethod
    def _strict_bool(cls, value: object) -> object:
        if not isinstance(value, bool):
            raise ValueError("extraction_complete must be an actual bool")
        return value

    @field_validator("as_of", mode="before")
    @classmethod
    def _iso_date(cls, value: object) -> object:
        if isinstance(value, str):
            # Accept only exact ISO YYYY-MM-DD (metadata serialization shape).
            parsed = date.fromisoformat(value)
            if parsed.isoformat() != value:
                raise ValueError(f"as_of {value!r} is not exact ISO YYYY-MM-DD")
            return parsed
        return value


class ChainCoverageManifest(BaseModel):
    """Coverage metadata stored alongside a root chain snapshot."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    provider: Literal["eodhd_options"]
    root: str
    first_observation: date | None
    last_observation: date | None
    days: tuple[ChainDateCoverage, ...]
    retrieved_at: datetime
    requests_used: int
    conventions: dict[str, str]

    @field_validator("schema_version", mode="before")
    @classmethod
    def _literal_one(cls, value: object) -> object:
        # Reject True/1.0/"1": wire validation must not turn True into 1.
        if isinstance(value, bool) or not isinstance(value, int) or value != 1:
            raise ValueError("schema_version must be the integer 1")
        return value

    @field_validator("first_observation", "last_observation", mode="before")
    @classmethod
    def _optional_iso_date(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str):
            parsed = date.fromisoformat(value)
            if parsed.isoformat() != value:
                raise ValueError(
                    f"observation bound {value!r} is not exact ISO YYYY-MM-DD"
                )
            return parsed
        return value

    @field_validator("requests_used", mode="before")
    @classmethod
    def _strict_nonneg_requests(cls, value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("requests_used must be a strict nonnegative integer")
        return value

    @field_validator("retrieved_at", mode="before")
    @classmethod
    def _utc_timestamp(cls, value: object) -> object:
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                raise ValueError("retrieved_at must be offset-aware UTC")
            return parsed.astimezone(timezone.utc)
        if isinstance(value, datetime):
            if value.tzinfo is None:
                raise ValueError("retrieved_at must be offset-aware UTC")
            return value.astimezone(timezone.utc)
        raise ValueError("retrieved_at must be an ISO datetime")

    @field_validator("days")
    @classmethod
    def _sorted_unique_days(
        cls, value: tuple[ChainDateCoverage, ...]
    ) -> tuple[ChainDateCoverage, ...]:
        as_ofs = [entry.as_of for entry in value]
        if as_ofs != sorted(as_ofs):
            raise ValueError("coverage days must be sorted by as_of")
        if len(set(as_ofs)) != len(as_ofs):
            raise ValueError("coverage days must be unique by as_of")
        return value

    @field_validator("root")
    @classmethod
    def _root_nonempty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("root must be nonempty")
        return value


VerificationStatus = Literal[
    "verified_vendor_doc",
    "verified_empirical_probe",
    "bounded_assumption",
    "unverified",
]
SnapshotClock = Literal[
    "eod_close_1600_et",
    "near_eod_1546_et",
    "provider_eod_as_published_clock_unverified",
]
NaiveQuoteTimezone = Literal["America/New_York", "UTC", "unverified"]
MultiplierSource = Literal[
    "occ_confirmed",
    "vendor_contract_field",
    "osi_root_heuristic",
    "unavailable",
]
StandardContractFlag = Literal[
    "occ_confirmed",
    "heuristic_not_deliverable_confirmation",
    "unavailable",
]
StrikeAdjustmentBasis = Literal[
    "unadjusted_as_listed",
    "split_adjusted",
    "unverified",
]
OiClearingDate = Literal[
    "prior_session_t_minus_1",
    "same_session_t",
    "unverified",
]
VolumeConvention = Literal["vendor_reported_contract_volume", "unverified"]
ZeroQuoteMeaning = Literal[
    "observed_zero_bid_no_bidder",
    "missing_quote_sentinel",
    "unverified",
]
SurvivorshipStatus = Literal["as_of_complete_for_ingested_dates", "unverified"]
OccAdjustmentsValue = Literal[
    "verified_no_adjustments",
    "verified_adjustments_present",
    "unverified",
]
OptionsProviderName = Literal["eodhd_options", "orats_eod"]
ConventionKey = Literal[
    "snapshot_clock",
    "naive_quote_timezone",
    "multiplier_source",
    "standard_contract_flag",
    "strike_adjustment_basis",
    "oi_clearing_date",
    "volume_convention",
    "zero_quote_meaning",
    "survivorship_status",
    "occ_adjustments_in_window",
]

CONVENTION_KEYS: tuple[ConventionKey, ...] = (
    "snapshot_clock",
    "naive_quote_timezone",
    "multiplier_source",
    "standard_contract_flag",
    "strike_adjustment_basis",
    "oi_clearing_date",
    "volume_convention",
    "zero_quote_meaning",
    "survivorship_status",
    "occ_adjustments_in_window",
)

_CONVENTION_ALLOWED_VALUES: dict[str, frozenset[str]] = {
    "snapshot_clock": frozenset(
        {
            "eod_close_1600_et",
            "near_eod_1546_et",
            "provider_eod_as_published_clock_unverified",
        }
    ),
    "naive_quote_timezone": frozenset({"America/New_York", "UTC", "unverified"}),
    "multiplier_source": frozenset(
        {
            "occ_confirmed",
            "vendor_contract_field",
            "osi_root_heuristic",
            "unavailable",
        }
    ),
    "standard_contract_flag": frozenset(
        {
            "occ_confirmed",
            "heuristic_not_deliverable_confirmation",
            "unavailable",
        }
    ),
    "strike_adjustment_basis": frozenset(
        {"unadjusted_as_listed", "split_adjusted", "unverified"}
    ),
    "oi_clearing_date": frozenset(
        {"prior_session_t_minus_1", "same_session_t", "unverified"}
    ),
    "volume_convention": frozenset(
        {"vendor_reported_contract_volume", "unverified"}
    ),
    "zero_quote_meaning": frozenset(
        {"observed_zero_bid_no_bidder", "missing_quote_sentinel", "unverified"}
    ),
    "survivorship_status": frozenset(
        {"as_of_complete_for_ingested_dates", "unverified"}
    ),
    "occ_adjustments_in_window": frozenset(
        {
            "verified_no_adjustments",
            "verified_adjustments_present",
            "unverified",
        }
    ),
}


class ConventionProvenance(BaseModel):
    """Evidence-backed value for one options convention key."""

    model_config = ConfigDict(extra="forbid")

    value: str
    verification_status: VerificationStatus
    evidence_ref: str | None = None

    @field_validator("value", mode="before")
    @classmethod
    def _value_nonblank_string(cls, value: object) -> object:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("convention provenance value must be a nonblank string")
        return value

    @field_validator("evidence_ref", mode="before")
    @classmethod
    def _evidence_ref_type(cls, value: object) -> object:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("evidence_ref must be a string or null")
        return value

    @model_validator(mode="after")
    def _evidence_required_when_verified(self) -> ConventionProvenance:
        if self.verification_status != "unverified" and (
            self.evidence_ref is None or not self.evidence_ref.strip()
        ):
            raise ValueError(
                "evidence_ref must be nonblank when verification_status is "
                "not 'unverified'"
            )
        return self


_DEFAULT_CONVENTION_VALUES: dict[str, str] = {
    "snapshot_clock": "provider_eod_as_published_clock_unverified",
    "naive_quote_timezone": "unverified",
    "multiplier_source": "unavailable",
    "standard_contract_flag": "heuristic_not_deliverable_confirmation",
    "strike_adjustment_basis": "unverified",
    "oi_clearing_date": "unverified",
    "volume_convention": "unverified",
    "zero_quote_meaning": "unverified",
    "survivorship_status": "unverified",
    "occ_adjustments_in_window": "unverified",
}


def default_conventions_provenance() -> dict[ConventionKey, ConventionProvenance]:
    """Return the all-unverified provenance map for a new v2 manifest."""
    return {
        key: ConventionProvenance(
            value=_DEFAULT_CONVENTION_VALUES[key],
            verification_status="unverified",
            evidence_ref=None,
        )
        for key in CONVENTION_KEYS
    }


class ChainCoverageManifestV2(BaseModel):
    """Forward-only options coverage manifest with evidence-backed provenance.

    ``conventions_provenance`` is the single authoritative convention map;
    v1's mutable ``conventions`` dict is intentionally absent. Existing v1
    manifests remain validated by :class:`ChainCoverageManifest` unchanged.
    """

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2]
    provider: OptionsProviderName
    root: str
    first_observation: date | None
    last_observation: date | None
    days: tuple[ChainDateCoverage, ...]
    retrieved_at: datetime
    requests_used: int
    conventions_provenance: dict[ConventionKey, ConventionProvenance]
    occ_adjustments_in_window: tuple[str, ...] | None = None
    underlying_snapshot_price: float | None = None

    @field_validator("schema_version", mode="before")
    @classmethod
    def _literal_two(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, int) or value != 2:
            raise ValueError("schema_version must be the integer 2")
        return value

    @field_validator("first_observation", "last_observation", mode="before")
    @classmethod
    def _optional_iso_date(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str):
            parsed = date.fromisoformat(value)
            if parsed.isoformat() != value:
                raise ValueError(
                    f"observation bound {value!r} is not exact ISO YYYY-MM-DD"
                )
            return parsed
        return value

    @field_validator("requests_used", mode="before")
    @classmethod
    def _strict_nonneg_requests(cls, value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("requests_used must be a strict nonnegative integer")
        return value

    @field_validator("retrieved_at", mode="before")
    @classmethod
    def _utc_timestamp(cls, value: object) -> object:
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                raise ValueError("retrieved_at must be offset-aware UTC")
            return parsed.astimezone(timezone.utc)
        if isinstance(value, datetime):
            if value.tzinfo is None:
                raise ValueError("retrieved_at must be offset-aware UTC")
            return value.astimezone(timezone.utc)
        raise ValueError("retrieved_at must be an ISO datetime")

    @field_validator("days")
    @classmethod
    def _sorted_unique_days(
        cls, value: tuple[ChainDateCoverage, ...]
    ) -> tuple[ChainDateCoverage, ...]:
        as_ofs = [entry.as_of for entry in value]
        if as_ofs != sorted(as_ofs):
            raise ValueError("coverage days must be sorted by as_of")
        if len(set(as_ofs)) != len(as_ofs):
            raise ValueError("coverage days must be unique by as_of")
        return value

    @field_validator("root")
    @classmethod
    def _root_nonempty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("root must be nonempty")
        return value

    @field_validator("occ_adjustments_in_window", mode="before")
    @classmethod
    def _occ_adjustments(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
            raise ValueError("occ_adjustments_in_window must be a sequence or null")
        entries: list[str] = []
        for entry in value:
            if not isinstance(entry, str) or not entry.strip():
                raise ValueError("occ adjustment entries must be nonblank strings")
            entries.append(entry)
        if len(set(entries)) != len(entries):
            raise ValueError("occ_adjustments_in_window must not contain duplicates")
        return tuple(entries)

    @field_validator("underlying_snapshot_price", mode="before")
    @classmethod
    def _underlying_price(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("underlying_snapshot_price must be a number or null")
        price = float(value)
        if not (price > 0 and price == price and price != float("inf")):
            raise ValueError("underlying_snapshot_price must be finite and positive")
        return price

    @field_validator("conventions_provenance")
    @classmethod
    def _provenance_map(
        cls, value: dict[ConventionKey, ConventionProvenance]
    ) -> dict[ConventionKey, ConventionProvenance]:
        keys = set(value)
        expected = set(CONVENTION_KEYS)
        missing = sorted(expected - keys)
        extra = sorted(keys - expected)
        if missing or extra:
            raise ValueError(
                f"conventions_provenance keys must be exact: missing={missing}, "
                f"extra={extra}"
            )
        for key, entry in value.items():
            allowed = _CONVENTION_ALLOWED_VALUES[key]
            if entry.value not in allowed:
                raise ValueError(
                    f"conventions_provenance[{key!r}].value {entry.value!r} "
                    f"must be one of {sorted(allowed)}"
                )
        return value

    @model_validator(mode="after")
    def _cross_field_rules(self) -> ChainCoverageManifestV2:
        snapshot = self.conventions_provenance["snapshot_clock"]
        if snapshot.value == "near_eod_1546_et" and (
            self.underlying_snapshot_price is None
        ):
            raise ValueError(
                "underlying_snapshot_price is required when snapshot_clock is "
                "'near_eod_1546_et'"
            )
        occ = self.conventions_provenance["occ_adjustments_in_window"]
        if self.occ_adjustments_in_window is None:
            if occ.value != "unverified" or occ.verification_status != "unverified":
                raise ValueError(
                    "unverified occ_adjustments_in_window must be null with "
                    "unverified provenance"
                )
        elif self.occ_adjustments_in_window == ():
            if occ.value != "verified_no_adjustments" or (
                occ.verification_status == "unverified"
            ):
                raise ValueError(
                    "empty occ_adjustments_in_window requires verified "
                    "no-adjustments provenance"
                )
        else:
            if occ.value != "verified_adjustments_present" or (
                occ.verification_status == "unverified"
            ):
                raise ValueError(
                    "non-empty occ_adjustments_in_window requires verified "
                    "adjustments-present provenance"
                )
        return self


def options_manifest_digest(
    manifest: ChainCoverageManifest | ChainCoverageManifestV2,
) -> str:
    """Return canonical SHA-256 hex digest of a v1 or v2 root manifest."""
    payload = manifest.model_dump(mode="json")
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class OptionsRootLibrarySummary(BaseModel):
    """Read-only library-level summary of one ingested options root."""

    model_config = ConfigDict(extra="forbid")

    root: str
    first_observation: date | None
    last_observation: date | None
    observed_sessions: int
    missing_xnys_sessions: int
    incomplete_sessions: int
    root_manifest_digest: str

    @field_validator("root")
    @classmethod
    def _root_nonempty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("root must be nonempty")
        return value

    @field_validator("observed_sessions", "missing_xnys_sessions", "incomplete_sessions", mode="before")
    @classmethod
    def _nonnegative_int(cls, value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("session counts must be strict nonnegative integers")
        return value

    @field_validator("root_manifest_digest")
    @classmethod
    def _digest_hex(cls, value: str) -> str:
        if len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
            raise ValueError("root_manifest_digest must be 64 lowercase hex characters")
        return value


class OptionsLibraryManifest(BaseModel):
    """Read-only summary of every ingested root in one options library."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    library: str
    provider: OptionsProviderName
    roots: tuple[OptionsRootLibrarySummary, ...]

    @field_validator("schema_version", mode="before")
    @classmethod
    def _literal_one(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, int) or value != 1:
            raise ValueError("schema_version must be the integer 1")
        return value

    @field_validator("roots")
    @classmethod
    def _roots_sorted_unique(
        cls, value: tuple[OptionsRootLibrarySummary, ...]
    ) -> tuple[OptionsRootLibrarySummary, ...]:
        roots = [entry.root for entry in value]
        if roots != sorted(roots):
            raise ValueError("roots must be sorted by root")
        if len(set(roots)) != len(roots):
            raise ValueError("roots must be unique")
        return value


class OptionsDepthProbeSample(BaseModel):
    """Observed source bounds for one probed options contract."""

    model_config = ConfigDict(extra="forbid")

    contract: str
    first_observation: date | None
    last_observation: date | None


class OptionsDepthProbeReport(BaseModel):
    """Bounded pre-backfill depth/cost probe report (O5)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    root: str
    provider: OptionsProviderName
    samples: tuple[OptionsDepthProbeSample, ...]
    earliest_available_date: date | None
    latest_available_date: date | None
    covid_2020_03_available: bool
    bear_2022_available: bool
    expired_worthless_witnesses: tuple[str, ...]
    requests_used: int
    max_requests: int
    projected_requests_per_root_day: int | None = None
    projected_root_days: int | None = None
    projected_total_requests: int | None = None
    cost_per_request: float | None = None
    projected_cost: float | None = None

    @field_validator("schema_version", mode="before")
    @classmethod
    def _literal_one(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, int) or value != 1:
            raise ValueError("schema_version must be the integer 1")
        return value

    @field_validator("root")
    @classmethod
    def _root_nonempty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("root must be nonempty")
        return value

    @field_validator("requests_used", "max_requests", mode="before")
    @classmethod
    def _strict_int(cls, value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("request counters must be strict nonnegative integers")
        return value

    @field_validator("projected_requests_per_root_day", "projected_root_days", "projected_total_requests", mode="before")
    @classmethod
    def _optional_nonnegative_int(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("projected request values must be nonnegative integers")
        return value

    @field_validator("cost_per_request", "projected_cost", mode="before")
    @classmethod
    def _optional_nonnegative_float(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("cost values must be numbers or null")
        number = float(value)
        if not (number >= 0 and number == number and number != float("inf")):
            raise ValueError("cost values must be finite and nonnegative")
        return number

    @model_validator(mode="after")
    def _request_cap(self) -> OptionsDepthProbeReport:
        if self.requests_used > self.max_requests:
            raise ValueError("requests_used must not exceed max_requests")
        return self


class ChainFetchReport(BaseModel):
    """Report of one provider extraction run; mandatory in frame attrs."""

    model_config = ConfigDict(extra="forbid")

    root: str
    start: date
    end: date
    scope: Literal["root", "contracts"]
    selected_contracts: tuple[str, ...] | None
    reference_contract_count: int
    extraction_complete: bool
    requests_used: int
    retrieved_at: datetime
    reason: str | None

    @field_validator("requests_used", mode="before")
    @classmethod
    def _strict_nonneg_requests(cls, value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("requests_used must be a strict nonnegative integer")
        return value

    @field_validator("retrieved_at", mode="before")
    @classmethod
    def _utc_timestamp(cls, value: object) -> object:
        if isinstance(value, datetime):
            if value.tzinfo is None:
                raise ValueError("retrieved_at must be offset-aware UTC")
            return value.astimezone(timezone.utc)
        if isinstance(value, str):
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                raise ValueError("retrieved_at must be offset-aware UTC")
            return parsed.astimezone(timezone.utc)
        raise ValueError("retrieved_at must be an ISO datetime")


@dataclass(frozen=True)
class ChainResult:
    """Read result for one root/date; any nonempty data is ``observed``."""

    data: pd.DataFrame
    manifest: ChainCoverageManifest | ChainCoverageManifestV2 | None
    status: Literal["observed", "no_data"]
    reason: str | None


def decode_stored_chain_frame(
    frame: pd.DataFrame, columns: Sequence[str] | None = None
) -> pd.DataFrame:
    """Restore a stored chain frame to canonical schema before validation.

    ArcticDB's native writer preserves the UTC MultiIndex but strips the
    timezone from *value* columns: a stored ``datetime64[ns, UTC]`` column
    round-trips as naive ``datetime64[ns]`` retaining its UTC clock value.
    For ``bid_timestamp_utc``/``ask_timestamp_utc`` only, a naive native
    datetime column therefore represents **already-normalized UTC** and is
    re-localized to UTC here; an existing UTC dtype is retained. This is a
    storage-fidelity fix, never a vendor-timezone inference.

    Other nonempty dtype deviations are left untouched —
    :func:`fin3.utils.options_validation.validate_chain_frame` rejects them
    as schema errors. Genuinely empty frames are recast onto the declared
    empty schema (ArcticDB recasts empty-frame dtypes on round-trip) without
    inventing rows/columns or coercing nonempty values.
    """
    if not isinstance(frame.index, pd.MultiIndex) or tuple(
        frame.index.names
    ) != CHAIN_INDEX_NAMES:
        raise SchemaValidationError(
            "stored chain frame index must be a MultiIndex named "
            f"{CHAIN_INDEX_NAMES}"
        )
    if len(frame) == 0:
        return _recast_empty(frame, project_chain_columns(columns))

    out = frame.copy()
    for column in _UTC_TIMESTAMP_COLUMNS:
        dtype = out[column].dtype
        if str(dtype) == "datetime64[ns, UTC]":
            continue
        if str(dtype) == "datetime64[ns]":
            out[column] = out[column].dt.tz_localize("UTC")
            continue
        raise SchemaValidationError(
            f"stored column {column!r} has non-datetime dtype {dtype}"
        )
    return out


def _recast_empty(
    frame: pd.DataFrame, columns: tuple[str, ...] | None = None
) -> pd.DataFrame:
    """Rebuild an empty stored frame onto the declared empty schema."""
    index = frame.index
    try:
        as_of = pd.DatetimeIndex(
            pd.to_datetime(index.get_level_values("as_of"), utc=True)
        ).normalize()
        contracts = pd.Index(index.get_level_values("contract")).astype(object)
    except (TypeError, ValueError) as exc:
        raise SchemaValidationError(
            "stored empty chain frame index is not (datetime, str)-shaped"
        ) from exc
    out = empty_chain_frame(columns)
    out.index = pd.MultiIndex.from_arrays(
        [as_of, contracts], names=CHAIN_INDEX_NAMES
    )
    return out
