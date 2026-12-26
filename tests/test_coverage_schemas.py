"""Tests for the immutable daily coverage contract schemas."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any

import exchange_calendars
import pytest
from pydantic import ValidationError

from fin3.coverage_schemas import (
    COVERAGE_GENERATOR,
    SESSION_INDEX_NAMES,
    SESSION_VALUE_COLUMNS,
    CoverageFlag,
    CoverageReason,
    CoverageReport,
    CoverageStatus,
    CoverageTotals,
    SessionCoverageRecord,
    SymbolCoverageSummary,
    canonical_json,
    canonical_sha256,
    compute_report_id,
)
from fin3.schemas import AssetType, Resolution

LIBRARY = "equities-1d-local"
WINDOW_START = date(2024, 1, 2)
WINDOW_END = date(2024, 1, 3)

_MANIFEST_KEYS = (
    "schema_version",
    "generator",
    "library",
    "asset_type",
    "resolution",
    "calendar",
    "calendar_version",
    "observation_rule",
    "window_start",
    "window_end",
    "calendar_sessions",
    "symbol_count",
    "source_digest",
    "lifecycle_source",
    "lifecycle_scope",
    "lifecycle_digest",
)

_ALLOWED_PAIRS = {
    (CoverageStatus.OBSERVED, CoverageReason.COMPLETE),
    (CoverageStatus.MISSING, CoverageReason.ABSENT_ROW),
    (CoverageStatus.MISSING, CoverageReason.PADDING_ONLY),
    (CoverageStatus.PRE_LISTING, CoverageReason.BEFORE_IPO),
    (CoverageStatus.POST_DELISTING, CoverageReason.AFTER_DELIST),
    (CoverageStatus.UNKNOWN_LIFECYCLE, CoverageReason.IPO_UNKNOWN),
    (CoverageStatus.UNKNOWN_LIFECYCLE, CoverageReason.DELIST_UNKNOWN),
    (CoverageStatus.UNKNOWN_LIFECYCLE, CoverageReason.NO_OBSERVATIONS),
    (CoverageStatus.OFF_CALENDAR, CoverageReason.STORED_OFF_CALENDAR),
}


def _base_parts() -> tuple[
    tuple[SessionCoverageRecord, ...],
    tuple[SymbolCoverageSummary, ...],
    CoverageTotals,
]:
    records = (
        SessionCoverageRecord(
            library=LIBRARY,
            symbol="A",
            session=date(2024, 1, 2),
            status=CoverageStatus.OBSERVED,
            reason=CoverageReason.COMPLETE,
            stored_rows=1,
            observed_rows=1,
            padding_rows=0,
            flags=(),
        ),
        SessionCoverageRecord(
            library=LIBRARY,
            symbol="A",
            session=date(2024, 1, 3),
            status=CoverageStatus.MISSING,
            reason=CoverageReason.ABSENT_ROW,
            stored_rows=0,
            observed_rows=0,
            padding_rows=0,
            flags=(),
        ),
        SessionCoverageRecord(
            library=LIBRARY,
            symbol="B",
            session=date(2024, 1, 2),
            status=CoverageStatus.OBSERVED,
            reason=CoverageReason.COMPLETE,
            stored_rows=1,
            observed_rows=1,
            padding_rows=0,
            flags=(),
        ),
        SessionCoverageRecord(
            library=LIBRARY,
            symbol="B",
            session=date(2024, 1, 3),
            status=CoverageStatus.OBSERVED,
            reason=CoverageReason.COMPLETE,
            stored_rows=1,
            observed_rows=1,
            padding_rows=0,
            flags=(),
        ),
    )
    summaries = (
        SymbolCoverageSummary(
            library=LIBRARY,
            symbol="A",
            lifecycle_present=False,
            ipo_date=None,
            delist_date=None,
            first_observed_session=date(2024, 1, 2),
            last_observed_session=date(2024, 1, 2),
            sessions_total=2,
            observed_sessions=1,
            missing_sessions=1,
            pre_listing_sessions=0,
            post_delisting_sessions=0,
            unknown_lifecycle_sessions=0,
            off_calendar_sessions=0,
            stored_rows=1,
            observed_rows=1,
            padding_rows=0,
            flags=(),
        ),
        SymbolCoverageSummary(
            library=LIBRARY,
            symbol="B",
            lifecycle_present=False,
            ipo_date=None,
            delist_date=None,
            first_observed_session=date(2024, 1, 2),
            last_observed_session=date(2024, 1, 3),
            sessions_total=2,
            observed_sessions=2,
            missing_sessions=0,
            pre_listing_sessions=0,
            post_delisting_sessions=0,
            unknown_lifecycle_sessions=0,
            off_calendar_sessions=0,
            stored_rows=2,
            observed_rows=2,
            padding_rows=0,
            flags=(),
        ),
    )
    totals = CoverageTotals(
        session_records=4,
        observed_sessions=3,
        missing_sessions=1,
        pre_listing_sessions=0,
        post_delisting_sessions=0,
        unknown_lifecycle_sessions=0,
        off_calendar_sessions=0,
        stored_rows=3,
        observed_rows=3,
        padding_rows=0,
        symbols_with_missing=1,
        symbols_with_unknown_lifecycle=0,
        symbols_with_off_calendar=0,
    )
    return records, summaries, totals


def _empty_totals() -> CoverageTotals:
    return CoverageTotals(
        session_records=0,
        observed_sessions=0,
        missing_sessions=0,
        pre_listing_sessions=0,
        post_delisting_sessions=0,
        unknown_lifecycle_sessions=0,
        off_calendar_sessions=0,
        stored_rows=0,
        observed_rows=0,
        padding_rows=0,
        symbols_with_missing=0,
        symbols_with_unknown_lifecycle=0,
        symbols_with_off_calendar=0,
    )


def _jsonify(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, date):
        return value.isoformat()
    return value


def _report(**kw: Any) -> CoverageReport:
    session_records, summaries, totals = _base_parts()
    summaries = kw.pop("summaries", summaries)
    session_records = kw.pop("session_records", session_records)
    totals = kw.pop("totals", totals)
    data: dict[str, Any] = {
        "schema_version": 1,
        "generator": COVERAGE_GENERATOR,
        "library": LIBRARY,
        "asset_type": AssetType.EQUITY_US,
        "resolution": Resolution.ONE_DAY,
        "calendar": "XNYS",
        "calendar_version": exchange_calendars.__version__,
        "observation_rule": "volume_positive",
        "window_start": WINDOW_START,
        "window_end": WINDOW_END,
        "calendar_sessions": 2,
        "symbol_count": len(summaries),
        "source_digest": canonical_sha256({"fixture": 1}),
        "lifecycle_source": "fin3-metadata",
        "lifecycle_scope": "symbol_global",
        "lifecycle_digest": canonical_sha256({"symbols": []}),
        "generated_at": datetime(2024, 1, 4, tzinfo=timezone.utc),
        "totals": totals,
        "summaries": summaries,
        "session_records": session_records,
    }
    data.update(kw)
    if "report_id" not in kw:
        manifest_core = {key: _jsonify(data[key]) for key in _MANIFEST_KEYS}
        data["report_id"] = compute_report_id(
            manifest_core, data["summaries"], data["session_records"]
        )
    return CoverageReport(**data)


def _empty_report() -> CoverageReport:
    return _report(summaries=(), session_records=(), totals=_empty_totals())


def _record_payload(
    status: CoverageStatus, reason: CoverageReason, **overrides: Any
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "library": LIBRARY,
        "symbol": "A",
        "session": "2024-01-02",
        "status": status.value,
        "reason": reason.value,
        "stored_rows": 1,
        "observed_rows": 1,
        "padding_rows": 0,
        "flags": [],
    }
    if status is CoverageStatus.OBSERVED:
        if reason is not CoverageReason.COMPLETE:
            payload.update(stored_rows=0, observed_rows=0, padding_rows=0)
    elif status is CoverageStatus.MISSING:
        if reason is CoverageReason.ABSENT_ROW:
            payload.update(stored_rows=0, observed_rows=0, padding_rows=0)
        elif reason is CoverageReason.PADDING_ONLY:
            payload.update(stored_rows=1, observed_rows=0, padding_rows=1)
        else:
            payload.update(stored_rows=0, observed_rows=0, padding_rows=0)
    elif status in (CoverageStatus.PRE_LISTING, CoverageStatus.POST_DELISTING):
        payload.update(stored_rows=0, observed_rows=0, padding_rows=0)
    elif status is CoverageStatus.UNKNOWN_LIFECYCLE:
        payload.update(stored_rows=0, observed_rows=0, padding_rows=0)
    elif status is CoverageStatus.OFF_CALENDAR:
        payload.update(stored_rows=1, observed_rows=0, padding_rows=1)
    payload.update(overrides)
    return payload


class TestModelsFrozen:
    def test_assignment_raises_validation_error(self) -> None:
        report = _report()
        with pytest.raises(ValidationError):
            report.library = "other"  # type: ignore[misc]
        with pytest.raises(ValidationError):
            report.totals.session_records = 0  # type: ignore[misc]
        with pytest.raises(ValidationError):
            report.summaries[0].symbol = "X"  # type: ignore[misc]
        with pytest.raises(ValidationError):
            report.session_records[0].flags = ()  # type: ignore[misc]


class TestStatusReasonContract:
    def test_valid_pairs_construct_with_strings_and_enums(self) -> None:
        for status, reason in _ALLOWED_PAIRS:
            payload = _record_payload(status, reason)
            from_strings = SessionCoverageRecord.model_validate(payload)
            assert from_strings.status is status
            assert from_strings.reason is reason
            from_enums = SessionCoverageRecord.model_validate(
                {**payload, "status": status, "reason": reason}
            )
            assert from_enums.status is status
            assert from_enums.reason is reason

    def test_cross_product_only_allows_declared_pairs(self) -> None:
        accepted: set[tuple[CoverageStatus, CoverageReason]] = set()
        for status in CoverageStatus:
            for reason in CoverageReason:
                payload = _record_payload(status, reason)
                if (status, reason) in _ALLOWED_PAIRS:
                    SessionCoverageRecord.model_validate(payload)
                    accepted.add((status, reason))
                else:
                    with pytest.raises(ValidationError):
                        SessionCoverageRecord.model_validate(payload)
        assert accepted == _ALLOWED_PAIRS

    def test_at_least_one_invalid_reason_per_status(self) -> None:
        mismatches = [
            (CoverageStatus.OBSERVED, CoverageReason.ABSENT_ROW),
            (CoverageStatus.MISSING, CoverageReason.COMPLETE),
            (CoverageStatus.PRE_LISTING, CoverageReason.AFTER_DELIST),
            (CoverageStatus.POST_DELISTING, CoverageReason.BEFORE_IPO),
            (CoverageStatus.UNKNOWN_LIFECYCLE, CoverageReason.COMPLETE),
            (CoverageStatus.OFF_CALENDAR, CoverageReason.NO_OBSERVATIONS),
        ]
        for status, reason in mismatches:
            with pytest.raises(ValidationError):
                SessionCoverageRecord.model_validate(_record_payload(status, reason))


class TestStrictFields:
    @pytest.mark.parametrize("field", ["stored_rows", "observed_rows", "padding_rows"])
    @pytest.mark.parametrize("bad", [-1, True, 1.0, "1"])
    def test_record_counts_strict(self, field: str, bad: object) -> None:
        payload = _record_payload(CoverageStatus.OBSERVED, CoverageReason.COMPLETE)
        payload[field] = bad
        with pytest.raises(ValidationError):
            SessionCoverageRecord.model_validate(payload)

    @pytest.mark.parametrize(
        "field",
        [
            "session_records",
            "observed_sessions",
            "symbols_with_missing",
            "symbols_with_off_calendar",
        ],
    )
    @pytest.mark.parametrize("bad", [-1, True, 1.0, "1"])
    def test_totals_counts_strict(self, field: str, bad: object) -> None:
        payload = _empty_totals().model_dump()
        payload[field] = bad
        with pytest.raises(ValidationError):
            CoverageTotals.model_validate(payload)

    @pytest.mark.parametrize("bad", [0, 1, "true", None])
    def test_lifecycle_present_must_be_bool(self, bad: object) -> None:
        summary = _base_parts()[1][0]
        payload = summary.model_dump()
        payload["lifecycle_present"] = bad
        with pytest.raises(ValidationError):
            SymbolCoverageSummary.model_validate(payload)

    def test_lifecycle_present_true_valid_without_bounds(self) -> None:
        summary = _base_parts()[1][0]
        payload = summary.model_dump()
        payload["lifecycle_present"] = True
        validated = SymbolCoverageSummary.model_validate(payload)
        assert validated.lifecycle_present is True
        assert validated.ipo_date is None
        assert validated.delist_date is None

    def test_dates_reject_datetime_and_non_iso_strings(self) -> None:
        payload = _record_payload(CoverageStatus.OBSERVED, CoverageReason.COMPLETE)
        with pytest.raises(ValidationError):
            SessionCoverageRecord.model_validate(
                {**payload, "session": datetime(2024, 1, 2)}
            )
        with pytest.raises(ValidationError):
            SessionCoverageRecord.model_validate(
                {**payload, "session": "20240102"}
            )
        with pytest.raises(ValidationError):
            SessionCoverageRecord.model_validate(
                {**payload, "session": "2024-W01-2"}
            )
        parsed = SessionCoverageRecord.model_validate(
            {**payload, "session": "2024-01-02"}
        )
        assert parsed.session == date(2024, 1, 2)
        with pytest.raises(ValidationError):
            _report(window_start=datetime(2024, 1, 2))
        with pytest.raises(ValidationError):
            _report(window_end="20240103")

    def test_nonempty_trimmed_strings(self) -> None:
        payload = _record_payload(CoverageStatus.OBSERVED, CoverageReason.COMPLETE)
        for bad in ("", " A", "A ", "A\t"):
            with pytest.raises(ValidationError):
                SessionCoverageRecord.model_validate({**payload, "symbol": bad})
        with pytest.raises(ValidationError):
            _report(library="")
        with pytest.raises(ValidationError):
            _report(calendar=" XNYS")
        with pytest.raises(ValidationError):
            _report(generator=" ")


class TestFlags:
    def test_excess_rows_required_and_forbidden(self) -> None:
        base = _record_payload(CoverageStatus.OBSERVED, CoverageReason.COMPLETE)
        two_obs = {**base, "stored_rows": 2, "observed_rows": 2, "padding_rows": 0}
        validated = SessionCoverageRecord.model_validate(
            {**two_obs, "flags": ["excess_rows"]}
        )
        assert validated.flags == (CoverageFlag.EXCESS_ROWS,)
        with pytest.raises(ValidationError):
            SessionCoverageRecord.model_validate(two_obs)
        with pytest.raises(ValidationError):
            SessionCoverageRecord.model_validate(
                {**base, "flags": ["excess_rows"]}
            )

        padded_missing = {
            **base,
            "status": "missing",
            "reason": "padding_only",
            "stored_rows": 2,
            "observed_rows": 0,
            "padding_rows": 2,
        }
        validated_missing = SessionCoverageRecord.model_validate(
            {**padded_missing, "flags": ["excess_rows"]}
        )
        assert validated_missing.flags == (CoverageFlag.EXCESS_ROWS,)
        with pytest.raises(ValidationError):
            SessionCoverageRecord.model_validate(padded_missing)

    def test_observed_before_and_after_ipo_flags(self) -> None:
        pre_obs = _record_payload(
            CoverageStatus.PRE_LISTING, CoverageReason.BEFORE_IPO
        )
        pre_obs.update(stored_rows=1, observed_rows=1, padding_rows=0)
        rec = SessionCoverageRecord.model_validate(
            {**pre_obs, "flags": ["observed_before_ipo"]}
        )
        assert rec.flags == (CoverageFlag.OBSERVED_BEFORE_IPO,)
        with pytest.raises(ValidationError):
            SessionCoverageRecord.model_validate(pre_obs)

        pre_zero = _record_payload(
            CoverageStatus.PRE_LISTING, CoverageReason.BEFORE_IPO
        )
        with pytest.raises(ValidationError):
            SessionCoverageRecord.model_validate(
                {**pre_zero, "flags": ["observed_before_ipo"]}
            )

        post_obs = _record_payload(
            CoverageStatus.POST_DELISTING, CoverageReason.AFTER_DELIST
        )
        post_obs.update(stored_rows=1, observed_rows=1, padding_rows=0)
        rec_post = SessionCoverageRecord.model_validate(
            {**post_obs, "flags": ["observed_after_delist"]}
        )
        assert rec_post.flags == (CoverageFlag.OBSERVED_AFTER_DELIST,)
        with pytest.raises(ValidationError):
            SessionCoverageRecord.model_validate(post_obs)

        post_zero = _record_payload(
            CoverageStatus.POST_DELISTING, CoverageReason.AFTER_DELIST
        )
        with pytest.raises(ValidationError):
            SessionCoverageRecord.model_validate(
                {**post_zero, "flags": ["observed_after_delist"]}
            )

    def test_unsorted_and_duplicate_flags_rejected(self) -> None:
        summary = _base_parts()[1][1]
        payload = summary.model_dump()
        sorted_ok = {
            **payload,
            "flags": ["observed_after_delist", "observed_before_ipo"],
        }
        validated = SymbolCoverageSummary.model_validate(sorted_ok)
        assert validated.flags == (
            CoverageFlag.OBSERVED_AFTER_DELIST,
            CoverageFlag.OBSERVED_BEFORE_IPO,
        )
        with pytest.raises(ValidationError, match="sorted"):
            SymbolCoverageSummary.model_validate(
                {
                    **payload,
                    "flags": ["observed_before_ipo", "observed_after_delist"],
                }
            )
        with pytest.raises(ValidationError, match="unique"):
            SymbolCoverageSummary.model_validate(
                {
                    **payload,
                    "flags": ["observed_after_delist", "observed_after_delist"],
                }
            )
        record = _record_payload(CoverageStatus.OBSERVED, CoverageReason.COMPLETE)
        with pytest.raises(ValidationError, match="unique"):
            SessionCoverageRecord.model_validate(
                {**record, "flags": ["excess_rows", "excess_rows"]}
            )


class TestRecordAndSummaryConsistency:
    def test_padding_mismatch_rejected(self) -> None:
        payload = _record_payload(CoverageStatus.OBSERVED, CoverageReason.COMPLETE)
        with pytest.raises(ValidationError):
            SessionCoverageRecord.model_validate({**payload, "padding_rows": 1})
        with pytest.raises(ValidationError):
            SessionCoverageRecord.model_validate({**payload, "stored_rows": 0})

    def test_missing_and_unknown_and_off_calendar_count_contracts(self) -> None:
        missing_obs = _record_payload(CoverageStatus.MISSING, CoverageReason.ABSENT_ROW)
        missing_obs.update(stored_rows=1, observed_rows=1, padding_rows=0)
        with pytest.raises(ValidationError):
            SessionCoverageRecord.model_validate(missing_obs)
        unknown_obs = _record_payload(
            CoverageStatus.UNKNOWN_LIFECYCLE, CoverageReason.IPO_UNKNOWN
        )
        unknown_obs.update(stored_rows=1, observed_rows=1, padding_rows=0)
        with pytest.raises(ValidationError):
            SessionCoverageRecord.model_validate(unknown_obs)
        off_zero = _record_payload(
            CoverageStatus.OFF_CALENDAR, CoverageReason.STORED_OFF_CALENDAR
        )
        off_zero.update(stored_rows=0, observed_rows=0, padding_rows=0)
        with pytest.raises(ValidationError):
            SessionCoverageRecord.model_validate(off_zero)
        off_observed = _record_payload(
            CoverageStatus.OFF_CALENDAR, CoverageReason.STORED_OFF_CALENDAR
        )
        off_observed.update(stored_rows=1, observed_rows=1, padding_rows=0)
        validated = SessionCoverageRecord.model_validate(off_observed)
        assert validated.observed_rows == 1

    def test_summary_totals_and_observation_bounds(self) -> None:
        summary_a, summary_b = _base_parts()[1]
        with pytest.raises(ValidationError):
            SymbolCoverageSummary.model_validate(
                {**summary_b.model_dump(), "sessions_total": 3}
            )
        with pytest.raises(ValidationError):
            SymbolCoverageSummary.model_validate(
                {**summary_b.model_dump(), "padding_rows": 1}
            )
        with pytest.raises(ValidationError):
            SymbolCoverageSummary.model_validate(
                {
                    **summary_b.model_dump(),
                    "first_observed_session": date(2024, 1, 3),
                    "last_observed_session": date(2024, 1, 2),
                }
            )
        with pytest.raises(ValidationError):
            SymbolCoverageSummary.model_validate(
                {**summary_b.model_dump(), "last_observed_session": None}
            )
        with pytest.raises(ValidationError):
            SymbolCoverageSummary.model_validate(
                {**summary_b.model_dump(), "first_observed_session": None}
            )
        with pytest.raises(ValidationError):
            SymbolCoverageSummary.model_validate(
                {**summary_a.model_dump(), "ipo_date": date(2024, 1, 2)}
            )
        with pytest.raises(ValidationError):
            SymbolCoverageSummary.model_validate(
                {**summary_a.model_dump(), "delist_date": date(2024, 1, 2)}
            )
        with pytest.raises(ValidationError):
            SymbolCoverageSummary.model_validate(
                {
                    **summary_b.model_dump(),
                    "lifecycle_present": True,
                    "ipo_date": date(2024, 1, 3),
                    "delist_date": date(2024, 1, 2),
                }
            )
        valid_lifecycle = SymbolCoverageSummary.model_validate(
            {
                **summary_b.model_dump(),
                "lifecycle_present": True,
                "ipo_date": date(2024, 1, 2),
                "delist_date": date(2024, 1, 2),
            }
        )
        assert valid_lifecycle.ipo_date == date(2024, 1, 2)


class TestReportValidation:
    def test_rejects_unsorted_and_duplicate_keys(self) -> None:
        records, summaries, _totals = _base_parts()
        s_a, s_b = summaries
        with pytest.raises(ValidationError):
            _report(summaries=(s_b, s_a))
        with pytest.raises(ValidationError):
            _report(summaries=(s_a, s_a))
        with pytest.raises(ValidationError):
            _report(session_records=tuple(reversed(records)))
        with pytest.raises(ValidationError):
            _report(session_records=(records[0], records[0], records[2], records[3]))

    def test_rejects_symbol_count_and_summary_record_disagreement(self) -> None:
        records, summaries, totals = _base_parts()
        s_a, s_b = summaries
        with pytest.raises(ValidationError):
            _report(symbol_count=99)
        s_a_bad = s_a.model_copy(update={"stored_rows": 99, "padding_rows": 98})
        assert s_a_bad.stored_rows - s_a_bad.observed_rows == s_a_bad.padding_rows
        with pytest.raises(ValidationError):
            _report(summaries=(s_a_bad, s_b))
        with pytest.raises(ValidationError):
            _report(totals=totals.model_copy(update={"observed_sessions": 99}))
        # Keep the unused record tuple referenced so the fixture remains explicit.
        assert len(records) == 4

    def test_rejects_wrong_asset_resolution_calendar_rule(self) -> None:
        with pytest.raises(ValidationError):
            _report(asset_type=AssetType.OPTIONS)
        with pytest.raises(ValidationError):
            _report(resolution=Resolution.ONE_HOUR)
        with pytest.raises(ValidationError):
            _report(asset_type=AssetType.CRYPTO)
        with pytest.raises(ValidationError):
            _report(asset_type=AssetType.FUTURES)
        with pytest.raises(ValidationError):
            _report(observation_rule="close_non_null")
        with pytest.raises(ValidationError):
            _report(asset_type=AssetType.INDEX_US)

    def test_accepts_valid_asset_variants(self) -> None:
        index_report = _report(
            asset_type=AssetType.INDEX_US, observation_rule="close_non_null"
        )
        assert index_report.asset_type is AssetType.INDEX_US
        rates_report = _report(
            asset_type=AssetType.RATES_US, observation_rule="close_non_null"
        )
        assert rates_report.asset_type is AssetType.RATES_US
        crypto_report = _report(
            asset_type=AssetType.CRYPTO,
            calendar="continuous",
            calendar_version=None,
        )
        assert crypto_report.calendar == "continuous"
        assert crypto_report.calendar_version is None
        futures_report = _report(asset_type=AssetType.FUTURES, calendar="CME")
        assert futures_report.calendar == "CME"

    def test_rejects_bad_lifecycle_and_generated_at_and_ids(self) -> None:
        with pytest.raises(ValidationError):
            _report(lifecycle_source="none")
        valid_none = _report(lifecycle_source="none", lifecycle_digest=None)
        assert valid_none.lifecycle_digest is None
        with pytest.raises(ValidationError):
            _report(generated_at=datetime(2024, 1, 4))
        with pytest.raises(ValidationError):
            _report(
                generated_at=datetime(
                    2024, 1, 4, tzinfo=timezone(timedelta(hours=2))
                )
            )
        with pytest.raises(ValidationError):
            _report(report_id="cov1-xyz")
        with pytest.raises(ValidationError):
            _report(source_digest="not-a-digest")
        with pytest.raises(ValidationError):
            _report(lifecycle_digest="not-a-digest")
        with pytest.raises(ValidationError):
            _report(schema_version=True)
        with pytest.raises(ValidationError):
            _report(schema_version="1")
        with pytest.raises(ValidationError):
            _report(schema_version=2)
        with pytest.raises(ValidationError):
            _report(window_start=date(2024, 1, 3), window_end=date(2024, 1, 2))

    def test_lifecycle_source_none_rejects_lifecycle_present_summary(self) -> None:
        records, summaries, totals = _base_parts()
        s_a, s_b = summaries
        s_b_life = s_b.model_copy(update={"lifecycle_present": True})
        with pytest.raises(ValidationError):
            _report(
                summaries=(s_a, s_b_life),
                session_records=records,
                totals=totals,
                lifecycle_source="none",
                lifecycle_digest=None,
            )

    def test_tamper_without_recomputing_report_id_rejected(self) -> None:
        report = _report()
        with pytest.raises(ValidationError):
            CoverageReport.model_validate(
                {**report.model_dump(), "library": "equities-1d-tampered"}
            )
        with pytest.raises(ValidationError):
            CoverageReport.model_validate(
                {**report.model_dump(), "policy": "quarantine"}
            )

    def test_requires_symbol_count_matching_summaries(self) -> None:
        with pytest.raises(ValidationError):
            _report(symbol_count=1)


class TestSerialization:
    def test_json_roundtrip_is_idempotent(self) -> None:
        report = _report()
        serialized = report.to_json()
        assert serialized == canonical_json(report.model_dump(mode="json"))
        assert '"asset_type":"equity_us"' in serialized
        rehydrated = CoverageReport.model_validate_json(serialized)
        assert rehydrated == report
        assert rehydrated.to_json() == serialized

    def test_dataframe_shape_dtypes_and_roundtrip(self) -> None:
        report = _report()
        frame = report.to_dataframe()
        assert frame.index.names == SESSION_INDEX_NAMES
        assert str(frame.index.get_level_values("session").dtype) == "datetime64[ns]"
        assert tuple(frame.columns) == SESSION_VALUE_COLUMNS
        assert str(frame["status"].dtype) == "object"
        assert str(frame["reason"].dtype) == "object"
        assert str(frame["flags"].dtype) == "object"
        for column in ("stored_rows", "observed_rows", "padding_rows"):
            assert str(frame[column].dtype) == "int64"
        rebuilt = tuple(
            SessionCoverageRecord.model_validate(
                {
                    "library": lib,
                    "symbol": sym,
                    "session": sess.date(),
                    **row,
                }
            )
            for (lib, sym, sess), row in zip(
                frame.index, frame.to_dict("records"), strict=True
            )
        )
        assert rebuilt == report.session_records

    def test_empty_report_dataframe(self) -> None:
        report = _empty_report()
        assert report.symbol_count == 0
        assert report.summaries == ()
        assert report.session_records == ()
        frame = report.to_dataframe()
        assert frame.empty
        assert len(frame) == 0
        assert frame.index.names == SESSION_INDEX_NAMES
        assert str(frame.index.get_level_values("session").dtype) == "datetime64[ns]"
        assert tuple(frame.columns) == SESSION_VALUE_COLUMNS
        assert str(frame["status"].dtype) == "object"
        assert str(frame["reason"].dtype) == "object"
        assert str(frame["flags"].dtype) == "object"
        for column in ("stored_rows", "observed_rows", "padding_rows"):
            assert str(frame[column].dtype) == "int64"
