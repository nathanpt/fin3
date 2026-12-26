"""Tests for the daily coverage report builder and query helpers."""

from __future__ import annotations

import math
import re
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import exchange_calendars
import pandas as pd
import pytest

from fin3.coverage import build_coverage_report, missing_sessions, symbol_summary
from fin3.coverage_schemas import (
    CoverageFlag,
    CoverageReason,
    CoverageReport,
    CoverageStatus,
    CoverageTotals,
    SessionCoverageRecord,
)
from fin3.exceptions import CoverageError
from fin3.metadata.asset_profile import MetadataStore
from fin3.schemas import OHLCV_COLUMNS, AssetType
from fin3.storage.arctic import ArcticStorage

LIB = "equities-1d-fixture"
W0 = date(2024, 7, 1)
W1 = date(2024, 7, 12)

XNYS_SESSIONS = (
    "2024-07-01",
    "2024-07-02",
    "2024-07-03",
    "2024-07-05",
    "2024-07-08",
    "2024-07-09",
    "2024-07-10",
    "2024-07-11",
    "2024-07-12",
)
JUL_1 = date(2024, 7, 1)
JUL_2 = date(2024, 7, 2)
JUL_3 = date(2024, 7, 3)
JUL_4 = date(2024, 7, 4)
JUL_5 = date(2024, 7, 5)
JUL_6 = date(2024, 7, 6)
JUL_8 = date(2024, 7, 8)
JUL_9 = date(2024, 7, 9)
JUL_10 = date(2024, 7, 10)
JUL_11 = date(2024, 7, 11)
JUL_12 = date(2024, 7, 12)


def _daily_frame(points: list[tuple[str, float, float]]) -> pd.DataFrame:
    rows = sorted(points, key=lambda point: pd.Timestamp(point[0]))
    idx = pd.DatetimeIndex(
        [pd.Timestamp(point[0]) for point in rows], tz="UTC"
    )
    closes = [float(point[1]) for point in rows]
    volumes = [float(point[2]) for point in rows]
    return pd.DataFrame(
        {
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": volumes,
        },
        index=idx,
        dtype="float64",
    )


def _xnys_point(
    day: str, close: float = 100.0, volume: float = 1000.0
) -> tuple[str, float, float]:
    return (f"{day} 13:30:00+00:00", close, volume)


def _seed_core(storage: ArcticStorage) -> None:
    storage.write(
        LIB,
        "FULL",
        _daily_frame([_xnys_point(day) for day in XNYS_SESSIONS]),
    )
    storage.write(
        LIB,
        "GAPS",
        _daily_frame(
            [
                _xnys_point("2024-07-01"),
                _xnys_point("2024-07-02"),
                _xnys_point("2024-07-03"),
                _xnys_point("2024-07-04", close=math.nan, volume=0.0),
                _xnys_point("2024-07-06"),
                _xnys_point("2024-07-08"),
                _xnys_point("2024-07-09", close=100.0, volume=1000.0),
                ("2024-07-09 14:30:00+00:00", 100.0, 1000.0),
                _xnys_point("2024-07-10"),
                _xnys_point("2024-07-11"),
                _xnys_point("2024-07-12"),
            ]
        ),
    )
    storage.write(
        LIB,
        "UNKNOWN_LIFE",
        _daily_frame(
            [
                _xnys_point("2024-07-01", close=math.nan, volume=0.0),
                _xnys_point("2024-07-05"),
                _xnys_point("2024-07-09", close=math.nan, volume=0.0),
                _xnys_point("2024-07-10"),
                _xnys_point("2024-07-11", close=math.nan, volume=0.0),
            ]
        ),
    )
    storage.write(
        LIB,
        "ALL_PAD",
        _daily_frame(
            [
                _xnys_point("2024-07-01", close=math.nan, volume=0.0),
                _xnys_point("2024-07-02", close=math.nan, volume=0.0),
                _xnys_point("2024-07-03", close=math.nan, volume=0.0),
            ]
        ),
    )
    storage.write(
        LIB,
        "PRE_POST",
        _daily_frame(
            [
                _xnys_point("2024-07-03"),
                _xnys_point("2024-07-05"),
                _xnys_point("2024-07-08"),
                _xnys_point("2024-07-09"),
                _xnys_point("2024-07-10"),
                _xnys_point("2024-07-11", close=math.nan, volume=0.0),
                _xnys_point("2024-07-12"),
            ]
        ),
    )
    storage.write(
        LIB,
        "SUB",
        _daily_frame(
            [
                _xnys_point("2024-06-28"),
                _xnys_point("2024-06-29"),
                _xnys_point("2024-07-05"),
                _xnys_point("2024-07-10"),
                _xnys_point("2024-07-15"),
            ]
        ),
    )
    storage.write(
        LIB,
        "KNOWN_IPO_ALL_PAD",
        _daily_frame(
            [
                _xnys_point("2024-07-01", close=math.nan, volume=0.0),
                _xnys_point("2024-07-08", close=math.nan, volume=0.0),
            ]
        ),
    )
    metadata = MetadataStore(storage)
    metadata.set_lifecycle_bounds(
        "PRE_POST",
        ipo_date=datetime(2024, 7, 5, tzinfo=timezone.utc),
        delist_date=datetime(2024, 7, 10, tzinfo=timezone.utc),
    )
    metadata.set_lifecycle_bounds(
        "KNOWN_IPO_ALL_PAD",
        ipo_date=datetime(2024, 7, 5, tzinfo=timezone.utc),
    )


@pytest.fixture
def core_storage(storage: ArcticStorage) -> ArcticStorage:
    _seed_core(storage)
    return storage


def _records_for(report: CoverageReport, symbol: str):
    return [r for r in report.session_records if r.symbol == symbol]


def _records_by_session(report: CoverageReport, symbol: str):
    return {r.session: r for r in _records_for(report, symbol)}


class TestBuilderSymbols:
    def test_full_symbol_observed(self, core_storage: ArcticStorage) -> None:
        report = build_coverage_report(core_storage, LIB, W0, W1)
        summary = symbol_summary(report, "FULL")
        assert summary is not None
        assert summary.lifecycle_present is False
        assert summary.ipo_date is None
        assert summary.delist_date is None
        assert summary.first_observed_session == JUL_1
        assert summary.last_observed_session == JUL_12
        assert summary.sessions_total == 9
        assert summary.observed_sessions == 9
        assert summary.missing_sessions == 0
        assert summary.pre_listing_sessions == 0
        assert summary.post_delisting_sessions == 0
        assert summary.unknown_lifecycle_sessions == 0
        assert summary.off_calendar_sessions == 0
        assert summary.stored_rows == 9
        assert summary.observed_rows == 9
        assert summary.padding_rows == 0
        assert summary.flags == ()
        records = _records_for(report, "FULL")
        assert [r.session for r in records] == [
            date.fromisoformat(day) for day in XNYS_SESSIONS
        ]
        assert all(
            r.status is CoverageStatus.OBSERVED
            and r.reason is CoverageReason.COMPLETE
            and r.stored_rows == 1
            and r.observed_rows == 1
            and r.padding_rows == 0
            and r.flags == ()
            for r in records
        )

    def test_gaps_and_off_calendar_and_excess(
        self, core_storage: ArcticStorage
    ) -> None:
        report = build_coverage_report(core_storage, LIB, W0, W1)
        summary = symbol_summary(report, "GAPS")
        assert summary is not None
        assert summary.sessions_total == 11
        assert summary.observed_sessions == 8
        assert summary.missing_sessions == 1
        assert summary.off_calendar_sessions == 2
        assert summary.pre_listing_sessions == 0
        assert summary.post_delisting_sessions == 0
        assert summary.unknown_lifecycle_sessions == 0
        assert summary.stored_rows == 11
        assert summary.observed_rows == 10
        assert summary.padding_rows == 1
        assert summary.first_observed_session == JUL_1
        assert summary.last_observed_session == JUL_12
        assert summary.flags == (CoverageFlag.EXCESS_ROWS,)

        records = _records_for(report, "GAPS")
        assert [r.session for r in records] == sorted(
            r.session for r in records
        )
        sessions = [r.session for r in records]
        assert sessions.index(JUL_4) < sessions.index(JUL_5)
        assert sessions.index(JUL_5) < sessions.index(JUL_6)
        assert sessions.index(JUL_6) < sessions.index(JUL_8)

        by_session = _records_by_session(report, "GAPS")
        jul5 = by_session[JUL_5]
        assert jul5.status is CoverageStatus.MISSING
        assert jul5.reason is CoverageReason.ABSENT_ROW
        assert (jul5.stored_rows, jul5.observed_rows, jul5.padding_rows) == (
            0,
            0,
            0,
        )
        assert jul5.flags == ()

        jul4 = by_session[JUL_4]
        assert jul4.status is CoverageStatus.OFF_CALENDAR
        assert jul4.reason is CoverageReason.STORED_OFF_CALENDAR
        assert (jul4.stored_rows, jul4.observed_rows, jul4.padding_rows) == (
            1,
            0,
            1,
        )
        assert jul4.flags == ()

        jul6 = by_session[JUL_6]
        assert jul6.status is CoverageStatus.OFF_CALENDAR
        assert jul6.reason is CoverageReason.STORED_OFF_CALENDAR
        assert (jul6.stored_rows, jul6.observed_rows, jul6.padding_rows) == (
            1,
            1,
            0,
        )
        assert jul6.flags == ()

        jul9 = by_session[JUL_9]
        assert jul9.status is CoverageStatus.OBSERVED
        assert jul9.reason is CoverageReason.COMPLETE
        assert (jul9.stored_rows, jul9.observed_rows, jul9.padding_rows) == (
            2,
            2,
            0,
        )
        assert jul9.flags == (CoverageFlag.EXCESS_ROWS,)

        assert missing_sessions(report, "GAPS") == (JUL_5,)

    def test_unknown_lifecycle_leading_trailing_and_interior(
        self, core_storage: ArcticStorage
    ) -> None:
        report = build_coverage_report(core_storage, LIB, W0, W1)
        summary = symbol_summary(report, "UNKNOWN_LIFE")
        assert summary is not None
        assert summary.lifecycle_present is False
        assert summary.ipo_date is None
        assert summary.delist_date is None
        assert summary.first_observed_session == JUL_5
        assert summary.last_observed_session == JUL_10
        assert summary.sessions_total == 9
        assert summary.observed_sessions == 2
        assert summary.missing_sessions == 2
        assert summary.unknown_lifecycle_sessions == 5
        assert summary.pre_listing_sessions == 0
        assert summary.post_delisting_sessions == 0
        assert summary.off_calendar_sessions == 0
        assert summary.stored_rows == 5
        assert summary.observed_rows == 2
        assert summary.padding_rows == 3
        assert summary.flags == ()

        by_session = _records_by_session(report, "UNKNOWN_LIFE")
        for session in (JUL_1, JUL_2, JUL_3):
            rec = by_session[session]
            assert rec.status is CoverageStatus.UNKNOWN_LIFECYCLE
            assert rec.reason is CoverageReason.IPO_UNKNOWN
            assert rec.flags == ()
        jul8 = by_session[JUL_8]
        assert jul8.status is CoverageStatus.MISSING
        assert jul8.reason is CoverageReason.ABSENT_ROW
        assert (jul8.stored_rows, jul8.observed_rows, jul8.padding_rows) == (
            0,
            0,
            0,
        )
        jul9 = by_session[JUL_9]
        assert jul9.status is CoverageStatus.MISSING
        assert jul9.reason is CoverageReason.PADDING_ONLY
        assert (jul9.stored_rows, jul9.observed_rows, jul9.padding_rows) == (
            1,
            0,
            1,
        )
        for session in (JUL_11, JUL_12):
            rec = by_session[session]
            assert rec.status is CoverageStatus.UNKNOWN_LIFECYCLE
            assert rec.reason is CoverageReason.DELIST_UNKNOWN
            assert rec.flags == ()
        for session in (JUL_5, JUL_10):
            rec = by_session[session]
            assert rec.status is CoverageStatus.OBSERVED
            assert rec.reason is CoverageReason.COMPLETE
        jul1 = by_session[JUL_1]
        assert (jul1.stored_rows, jul1.observed_rows, jul1.padding_rows) == (
            1,
            0,
            1,
        )

    def test_all_padding_unknown_lifecycle_not_missing(
        self, core_storage: ArcticStorage
    ) -> None:
        report = build_coverage_report(core_storage, LIB, W0, W1)
        summary = symbol_summary(report, "ALL_PAD")
        assert summary is not None
        assert summary.lifecycle_present is False
        assert summary.first_observed_session is None
        assert summary.last_observed_session is None
        assert summary.sessions_total == 9
        assert summary.observed_sessions == 0
        assert summary.missing_sessions == 0
        assert summary.unknown_lifecycle_sessions == 9
        assert summary.pre_listing_sessions == 0
        assert summary.post_delisting_sessions == 0
        assert summary.off_calendar_sessions == 0
        assert summary.stored_rows == 3
        assert summary.observed_rows == 0
        assert summary.padding_rows == 3
        assert summary.flags == ()

        records = _records_for(report, "ALL_PAD")
        assert len(records) == 9
        assert all(
            r.status is CoverageStatus.UNKNOWN_LIFECYCLE
            and r.reason is CoverageReason.NO_OBSERVATIONS
            and r.flags == ()
            for r in records
        )
        padding_sessions = {JUL_1, JUL_2, JUL_3}
        for rec in records:
            if rec.session in padding_sessions:
                assert (rec.stored_rows, rec.observed_rows, rec.padding_rows) == (
                    1,
                    0,
                    1,
                )
            else:
                assert (rec.stored_rows, rec.observed_rows, rec.padding_rows) == (
                    0,
                    0,
                    0,
                )

    def test_pre_and_post_listing_flags(
        self, core_storage: ArcticStorage
    ) -> None:
        report = build_coverage_report(core_storage, LIB, W0, W1)
        summary = symbol_summary(report, "PRE_POST")
        assert summary is not None
        assert summary.lifecycle_present is True
        assert summary.ipo_date == JUL_5
        assert summary.delist_date == JUL_10
        assert summary.first_observed_session == JUL_3
        assert summary.last_observed_session == JUL_12
        assert summary.sessions_total == 9
        assert summary.observed_sessions == 4
        assert summary.missing_sessions == 0
        assert summary.pre_listing_sessions == 3
        assert summary.post_delisting_sessions == 2
        assert summary.unknown_lifecycle_sessions == 0
        assert summary.off_calendar_sessions == 0
        assert summary.stored_rows == 7
        assert summary.observed_rows == 6
        assert summary.padding_rows == 1
        assert summary.flags == (
            CoverageFlag.OBSERVED_AFTER_DELIST,
            CoverageFlag.OBSERVED_BEFORE_IPO,
        )

        by_session = _records_by_session(report, "PRE_POST")
        for session in (JUL_1, JUL_2):
            rec = by_session[session]
            assert rec.status is CoverageStatus.PRE_LISTING
            assert rec.reason is CoverageReason.BEFORE_IPO
            assert rec.flags == ()
            assert (rec.stored_rows, rec.observed_rows, rec.padding_rows) == (
                0,
                0,
                0,
            )
        jul3 = by_session[JUL_3]
        assert jul3.status is CoverageStatus.PRE_LISTING
        assert jul3.reason is CoverageReason.BEFORE_IPO
        assert jul3.flags == (CoverageFlag.OBSERVED_BEFORE_IPO,)
        assert (jul3.stored_rows, jul3.observed_rows, jul3.padding_rows) == (
            1,
            1,
            0,
        )
        for session in (JUL_5, JUL_8, JUL_9, JUL_10):
            rec = by_session[session]
            assert rec.status is CoverageStatus.OBSERVED
            assert rec.reason is CoverageReason.COMPLETE
        jul11 = by_session[JUL_11]
        assert jul11.status is CoverageStatus.POST_DELISTING
        assert jul11.reason is CoverageReason.AFTER_DELIST
        assert jul11.flags == ()
        assert (jul11.stored_rows, jul11.observed_rows, jul11.padding_rows) == (
            1,
            0,
            1,
        )
        jul12 = by_session[JUL_12]
        assert jul12.status is CoverageStatus.POST_DELISTING
        assert jul12.reason is CoverageReason.AFTER_DELIST
        assert jul12.flags == (CoverageFlag.OBSERVED_AFTER_DELIST,)
        assert (jul12.stored_rows, jul12.observed_rows, jul12.padding_rows) == (
            1,
            1,
            0,
        )

    def test_sub_window_bounds_and_out_of_window_exclusion(
        self, core_storage: ArcticStorage
    ) -> None:
        report = build_coverage_report(core_storage, LIB, W0, W1)
        summary = symbol_summary(report, "SUB")
        assert summary is not None
        assert summary.first_observed_session == date(2024, 6, 28)
        assert summary.last_observed_session == date(2024, 7, 15)
        assert summary.sessions_total == 9
        assert summary.observed_sessions == 2
        assert summary.missing_sessions == 7
        assert summary.unknown_lifecycle_sessions == 0
        assert summary.off_calendar_sessions == 0
        assert summary.pre_listing_sessions == 0
        assert summary.post_delisting_sessions == 0
        assert summary.stored_rows == 2
        assert summary.observed_rows == 2
        assert summary.padding_rows == 0
        assert summary.flags == ()

        records = _records_for(report, "SUB")
        window_start, window_end = W0, W1
        assert all(
            window_start <= rec.session <= window_end for rec in records
        )
        assert {rec.session for rec in records} == {
            date.fromisoformat(day) for day in XNYS_SESSIONS
        }
        missing = [rec for rec in records if rec.status is CoverageStatus.MISSING]
        assert len(missing) == 7
        assert all(
            rec.reason is CoverageReason.ABSENT_ROW
            and (rec.stored_rows, rec.observed_rows, rec.padding_rows)
            == (0, 0, 0)
            for rec in missing
        )
        observed = {
            rec.session
            for rec in records
            if rec.status is CoverageStatus.OBSERVED
        }
        assert observed == {JUL_5, JUL_10}

    def test_known_ipo_with_no_observed_rows(
        self, core_storage: ArcticStorage
    ) -> None:
        report = build_coverage_report(core_storage, LIB, W0, W1)
        summary = symbol_summary(report, "KNOWN_IPO_ALL_PAD")
        assert summary is not None
        assert summary.lifecycle_present is True
        assert summary.ipo_date == JUL_5
        assert summary.delist_date is None
        assert summary.first_observed_session is None
        assert summary.last_observed_session is None
        assert summary.sessions_total == 9
        assert summary.observed_sessions == 0
        assert summary.missing_sessions == 6
        assert summary.pre_listing_sessions == 3
        assert summary.post_delisting_sessions == 0
        assert summary.unknown_lifecycle_sessions == 0
        assert summary.off_calendar_sessions == 0
        assert summary.stored_rows == 2
        assert summary.observed_rows == 0
        assert summary.padding_rows == 2
        assert summary.flags == ()

        by_session = _records_by_session(report, "KNOWN_IPO_ALL_PAD")
        for session in (JUL_1, JUL_2, JUL_3):
            rec = by_session[session]
            assert rec.status is CoverageStatus.PRE_LISTING
            assert rec.reason is CoverageReason.BEFORE_IPO
            expected = (1, 0, 1) if session == JUL_1 else (0, 0, 0)
            assert (
                rec.stored_rows,
                rec.observed_rows,
                rec.padding_rows,
            ) == expected
        for session in (JUL_5, JUL_9, JUL_10, JUL_11, JUL_12):
            rec = by_session[session]
            assert rec.status is CoverageStatus.MISSING
            assert rec.reason is CoverageReason.ABSENT_ROW
            assert (rec.stored_rows, rec.observed_rows, rec.padding_rows) == (
                0,
                0,
                0,
            )
        jul8 = by_session[JUL_8]
        assert jul8.status is CoverageStatus.MISSING
        assert jul8.reason is CoverageReason.PADDING_ONLY
        assert (jul8.stored_rows, jul8.observed_rows, jul8.padding_rows) == (
            1,
            0,
            1,
        )

    def test_lifecycle_source_none_never_reads_metadata(
        self, core_storage: ArcticStorage
    ) -> None:
        spy = MagicMock(spec=ArcticStorage)
        spy.list_symbols.side_effect = core_storage.list_symbols
        spy.read.side_effect = core_storage.read
        report = build_coverage_report(
            spy, LIB, W0, W1, lifecycle_source="none"
        )
        assert report.lifecycle_source == "none"
        assert report.lifecycle_digest is None
        assert report.summaries
        assert all(
            summary.lifecycle_present is False
            and summary.ipo_date is None
            and summary.delist_date is None
            for summary in report.summaries
        )
        assert all(
            call.args[0] != "fin3-metadata"
            for call in spy.read.call_args_list
        )
        assert spy.list_symbols.call_count == 1
        assert spy.read.call_count == len(report.summaries)


class TestObservationRulesAndCalendars:
    @pytest.mark.parametrize(
        ("library", "asset_type"),
        [
            ("indices-1d-fixture", AssetType.INDEX_US),
            ("rates-1d-fixture", AssetType.RATES_US),
        ],
    )
    def test_close_only_observation_rule(
        self,
        storage: ArcticStorage,
        library: str,
        asset_type: AssetType,
    ) -> None:
        points = [
            _xnys_point(
                day,
                close=100.0 if day in ("2024-07-01", "2024-07-08") else math.nan,
                volume=0.0,
            )
            for day in XNYS_SESSIONS
        ]
        storage.write(library, "SERIES", _daily_frame(points))
        report = build_coverage_report(storage, library, W0, W1)
        assert report.asset_type is asset_type
        assert report.observation_rule == "close_non_null"
        assert report.calendar == "XNYS"
        assert report.calendar_version == exchange_calendars.__version__
        summary = symbol_summary(report, "SERIES")
        assert summary is not None
        assert summary.observed_sessions == 2
        assert summary.stored_rows == 9
        assert summary.observed_rows == 2
        assert summary.padding_rows == 7
        assert summary.missing_sessions == 3
        assert summary.unknown_lifecycle_sessions == 4
        by_session = _records_by_session(report, "SERIES")
        jul5 = by_session[JUL_5]
        assert jul5.status is CoverageStatus.MISSING
        assert jul5.reason is CoverageReason.PADDING_ONLY
        assert jul5.stored_rows == 1
        assert jul5.observed_rows == 0
        assert jul5.padding_rows == 1

    def test_crypto_continuous_calendar(self, storage: ArcticStorage) -> None:
        storage.write(
            "crypto-1d-fixture",
            "BTC",
            _daily_frame(
                [
                    ("2024-07-06 00:00:00+00:00", 100.0, 10.0),
                    ("2024-07-07 00:00:00+00:00", 100.0, 10.0),
                ]
            ),
        )
        report = build_coverage_report(
            storage,
            "crypto-1d-fixture",
            date(2024, 7, 6),
            date(2024, 7, 7),
        )
        assert report.asset_type is AssetType.CRYPTO
        assert report.calendar == "continuous"
        assert report.calendar_version is None
        assert report.calendar_sessions == 2
        summary = symbol_summary(report, "BTC")
        assert summary is not None
        assert summary.observed_sessions == 2
        assert summary.off_calendar_sessions == 0
        assert summary.missing_sessions == 0
        assert report.totals.observed_sessions == 2

    def test_futures_cme_session_label_mapping(
        self, storage: ArcticStorage
    ) -> None:
        storage.write(
            "futures-1d-fixture",
            "ES",
            _daily_frame(
                [
                    ("2024-06-30 22:00:00+00:00", 100.0, 1000.0),
                    ("2024-07-01 22:00:00+00:00", 100.0, 1000.0),
                ]
            ),
        )
        report = build_coverage_report(
            storage,
            "futures-1d-fixture",
            date(2024, 7, 1),
            date(2024, 7, 2),
        )
        assert report.asset_type is AssetType.FUTURES
        assert report.calendar == "CME"
        assert report.calendar_version == exchange_calendars.__version__
        records = _records_for(report, "ES")
        assert [rec.session for rec in records] == [JUL_1, JUL_2]
        assert all(
            rec.status is CoverageStatus.OBSERVED
            and rec.reason is CoverageReason.COMPLETE
            and rec.stored_rows == 1
            and rec.observed_rows == 1
            and rec.padding_rows == 0
            and rec.flags == ()
            for rec in records
        )
        summary = symbol_summary(report, "ES")
        assert summary is not None
        assert summary.first_observed_session == JUL_1
        assert summary.observed_sessions == 2


class TestProvenanceAndDeterminism:
    def test_determinism_and_input_sensitivity(
        self, storage: ArcticStorage
    ) -> None:
        storage.write(
            LIB,
            "FULL",
            _daily_frame([_xnys_point(day) for day in XNYS_SESSIONS]),
        )
        r1 = build_coverage_report(storage, LIB, W0, W1)
        r2 = build_coverage_report(storage, LIB, W0, W1)
        assert r1.report_id == r2.report_id
        assert r1.source_digest == r2.source_digest
        assert r1.lifecycle_digest == r2.lifecycle_digest
        assert r1.summaries == r2.summaries
        assert r1.session_records == r2.session_records

        # Price-only change must not change coverage digests or report_id.
        r_before = r1
        storage.write(
            LIB,
            "FULL",
            _daily_frame(
                [_xnys_point(day, close=123.0) for day in XNYS_SESSIONS]
            ),
        )
        r_price = build_coverage_report(storage, LIB, W0, W1)
        assert r_price.source_digest == r_before.source_digest
        assert r_price.report_id == r_before.report_id
        assert r_price.summaries == r_before.summaries

        # Observation change on the interior row changes source digest/ID.
        storage.write(
            LIB,
            "FULL",
            _daily_frame(
                [
                    _xnys_point(
                        day,
                        close=123.0 if day != "2024-07-09" else math.nan,
                        volume=1000.0 if day != "2024-07-09" else 0.0,
                    )
                    for day in XNYS_SESSIONS
                ]
            ),
        )
        r_obs = build_coverage_report(storage, LIB, W0, W1)
        assert r_obs.source_digest != r_price.source_digest
        assert r_obs.report_id != r_price.report_id
        obs_summary = symbol_summary(r_obs, "FULL")
        assert obs_summary is not None
        assert obs_summary.observed_sessions == 8
        assert obs_summary.missing_sessions == 1

        # Lifecycle change leaves source_digest stable, changes summaries/ID.
        r_pre_meta = build_coverage_report(storage, LIB, W0, W1)
        MetadataStore(storage).set_lifecycle_bounds(
            "FULL",
            ipo_date=datetime(2024, 7, 3, tzinfo=timezone.utc),
        )
        r_life = build_coverage_report(storage, LIB, W0, W1)
        assert r_life.source_digest == r_pre_meta.source_digest
        assert r_life.summaries != r_pre_meta.summaries
        assert r_life.lifecycle_digest != r_pre_meta.lifecycle_digest
        assert r_life.report_id != r_pre_meta.report_id
        life_summary = symbol_summary(r_life, "FULL")
        assert life_summary is not None
        assert life_summary.ipo_date == JUL_3
        assert life_summary.pre_listing_sessions == 2
        assert CoverageFlag.OBSERVED_BEFORE_IPO in life_summary.flags

    def test_empty_library_report(self, storage: ArcticStorage) -> None:
        report = build_coverage_report(
            storage, "equities-1d-emptylib", W0, W1
        )
        assert report.symbol_count == 0
        assert report.summaries == ()
        assert report.session_records == ()
        assert report.calendar_sessions == 9
        assert report.lifecycle_digest is not None
        assert re.fullmatch(r"[0-9a-f]{64}", report.lifecycle_digest)
        assert report.totals == CoverageTotals(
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
        assert CoverageReport.model_validate(report.model_dump()) == report


class TestFailClosedGates:
    @pytest.mark.parametrize(
        "bad_library",
        [
            "options-eod-eodhd",
            "equities-nbbo-1m-databento",
            "equities-definition-databento",
            "equities-mbp-1-databento",
            "equities-1m-massive",
            "equities-1h-databento",
            "fin3-metadata",
            "unknown-1d-foo",
            "equities-1d-",
            "fin3-coverage",
        ],
    )
    def test_library_gate_rejects_before_any_storage_call(
        self, bad_library: str
    ) -> None:
        mock = MagicMock(spec=ArcticStorage)
        with pytest.raises(CoverageError):
            build_coverage_report(mock, bad_library, W0, W1)
        mock.list_symbols.assert_not_called()
        mock.read.assert_not_called()

    def test_missing_volume_column_rejected(self, storage: ArcticStorage) -> None:
        base = _daily_frame([_xnys_point("2024-07-01")])
        storage.write(
            "equities-1d-shape-missing-volume",
            "BAD",
            base.drop(columns=["volume"]),
        )
        with pytest.raises(CoverageError):
            build_coverage_report(
                storage, "equities-1d-shape-missing-volume", W0, W1
            )

    def test_extra_column_rejected(self, storage: ArcticStorage) -> None:
        base = _daily_frame([_xnys_point("2024-07-01")])
        storage.write(
            "equities-1d-shape-extra-column",
            "BAD",
            base.assign(extra=1.0),
        )
        with pytest.raises(CoverageError):
            build_coverage_report(
                storage, "equities-1d-shape-extra-column", W0, W1
            )

    def test_wrong_column_order_rejected(self, storage: ArcticStorage) -> None:
        base = _daily_frame([_xnys_point("2024-07-01")])
        storage.write(
            "equities-1d-shape-wrong-order",
            "BAD",
            base[list(reversed(OHLCV_COLUMNS))],
        )
        with pytest.raises(CoverageError):
            build_coverage_report(
                storage, "equities-1d-shape-wrong-order", W0, W1
            )

    def test_naive_index_rejected(self, storage: ArcticStorage) -> None:
        idx = pd.date_range("2024-07-01", periods=3, freq="1D")
        frame = pd.DataFrame(
            {column: [100.0] * 3 for column in OHLCV_COLUMNS}, index=idx
        )
        storage.write("equities-1d-shape-naive", "BAD", frame)
        with pytest.raises(CoverageError):
            build_coverage_report(storage, "equities-1d-shape-naive", W0, W1)

    def test_non_utc_index_rejected(self, storage: ArcticStorage) -> None:
        idx = pd.date_range(
            "2024-07-01 09:30", periods=3, freq="1D", tz="America/New_York"
        )
        frame = pd.DataFrame(
            {column: [100.0] * 3 for column in OHLCV_COLUMNS}, index=idx
        )
        storage.write("equities-1d-shape-nytz", "BAD", frame)
        with pytest.raises(CoverageError):
            build_coverage_report(storage, "equities-1d-shape-nytz", W0, W1)

    def test_non_monotonic_index_rejected(self, storage: ArcticStorage) -> None:
        idx = pd.DatetimeIndex(
            [
                "2024-07-02 13:30:00+00:00",
                "2024-07-01 13:30:00+00:00",
                "2024-07-05 13:30:00+00:00",
            ],
            tz="UTC",
        )
        frame = pd.DataFrame(
            {column: [100.0] * 3 for column in OHLCV_COLUMNS}, index=idx
        )
        library = "equities-1d-shape-nonmonotonic"
        storage._get_or_create_library(library).write(
            "BAD", frame, validate_index=False, prune_previous_versions=True
        )
        with pytest.raises(CoverageError):
            build_coverage_report(storage, library, W0, W1)

    def test_duplicate_index_rejected(self, storage: ArcticStorage) -> None:
        idx = pd.DatetimeIndex(
            [
                "2024-07-01 13:30:00+00:00",
                "2024-07-01 13:30:00+00:00",
            ],
            tz="UTC",
        )
        frame = pd.DataFrame(
            {column: [100.0, 100.0] for column in OHLCV_COLUMNS}, index=idx
        )
        storage.write("equities-1d-shape-duplicate", "BAD", frame)
        with pytest.raises(CoverageError):
            build_coverage_report(
                storage, "equities-1d-shape-duplicate", W0, W1
            )

    def test_listed_symbol_without_frame_rejected(self) -> None:
        mock = MagicMock(spec=ArcticStorage)
        mock.list_symbols.return_value = ["GHOST"]
        mock.read.return_value = None
        with pytest.raises(CoverageError):
            build_coverage_report(mock, LIB, W0, W1)
        mock.read.assert_called_once_with(LIB, "GHOST")

    def test_empty_schema_valid_frame_is_accepted(
        self, storage: ArcticStorage
    ) -> None:
        empty = pd.DataFrame(
            columns=list(OHLCV_COLUMNS),
            index=pd.DatetimeIndex([], tz="UTC"),
        )
        storage.write("equities-1d-emptyframe", "EMPTY", empty)
        report = build_coverage_report(
            storage, "equities-1d-emptyframe", W0, W1
        )
        summary = symbol_summary(report, "EMPTY")
        assert summary is not None
        assert summary.sessions_total == 9
        assert summary.unknown_lifecycle_sessions == 9
        assert summary.missing_sessions == 0
        assert summary.first_observed_session is None
        assert summary.last_observed_session is None
        records = _records_for(report, "EMPTY")
        assert len(records) == 9
        assert all(
            rec.status is CoverageStatus.UNKNOWN_LIFECYCLE
            and rec.reason is CoverageReason.NO_OBSERVATIONS
            and (
                rec.stored_rows,
                rec.observed_rows,
                rec.padding_rows,
            )
            == (0, 0, 0)
            for rec in records
        )

    def test_window_validation_errors(self, storage: ArcticStorage) -> None:
        with pytest.raises(CoverageError):
            build_coverage_report(
                storage, LIB, date(2024, 7, 12), date(2024, 7, 1)
            )
        with pytest.raises(CoverageError):
            build_coverage_report(
                storage, LIB, datetime(2024, 7, 1), date(2024, 7, 12)
            )
        with pytest.raises(CoverageError):
            build_coverage_report(
                storage, LIB, date(2024, 7, 1), datetime(2024, 7, 12)
            )

    def test_non_session_single_day_windows(
        self, core_storage: ArcticStorage
    ) -> None:
        with pytest.raises(CoverageError):
            build_coverage_report(
                core_storage, LIB, date(2024, 7, 4), date(2024, 7, 4)
            )
        with pytest.raises(CoverageError):
            build_coverage_report(
                core_storage, LIB, date(2024, 7, 6), date(2024, 7, 6)
            )
        weekend = build_coverage_report(
            core_storage,
            "crypto-1d-weekend",
            date(2024, 7, 6),
            date(2024, 7, 6),
        )
        assert weekend.calendar == "continuous"
        assert weekend.calendar_version is None
        assert weekend.calendar_sessions == 1
        assert weekend.symbol_count == 0

    def test_lifecycle_bounds_order_enforced(
        self, storage: ArcticStorage
    ) -> None:
        storage.write(
            LIB, "BADLIFE", _daily_frame([_xnys_point("2024-07-05")])
        )
        MetadataStore(storage).set_lifecycle_bounds(
            "BADLIFE",
            ipo_date=datetime(2024, 7, 10, tzinfo=timezone.utc),
            delist_date=datetime(2024, 7, 5, tzinfo=timezone.utc),
        )
        with pytest.raises(CoverageError):
            build_coverage_report(storage, LIB, W0, W1)
        report = build_coverage_report(
            storage, LIB, W0, W1, lifecycle_source="none"
        )
        summary = symbol_summary(report, "BADLIFE")
        assert summary is not None
        assert summary.lifecycle_present is False
        assert summary.ipo_date is None
        assert summary.delist_date is None


class TestReadOnlyBoundary:
    def test_only_list_symbols_and_read_called(
        self, core_storage: ArcticStorage
    ) -> None:
        guarded = MagicMock(spec=ArcticStorage)
        guarded.list_symbols.side_effect = core_storage.list_symbols
        guarded.read.side_effect = core_storage.read
        for name in (
            "write",
            "update",
            "delete_symbol",
            "ensure_library",
            "defragment_symbol",
            "has_symbol",
            "get_symbol_size",
            "read_with_metadata",
            "get_library_size",
            "get_segment_count",
            "is_symbol_fragmented",
            "has_library",
        ):
            getattr(guarded, name).side_effect = AssertionError(
                f"unexpected storage call {name}"
            )
        report = build_coverage_report(guarded, LIB, W0, W1)
        assert {call[0] for call in guarded.method_calls} == {
            "list_symbols",
            "read",
        }
        assert guarded.list_symbols.call_count == 1
        assert guarded.read.call_count == 2 * len(report.summaries)
        for call in guarded.read.call_args_list:
            assert len(call.args) == 2
            assert not call.kwargs
            assert call.args[0] in (LIB, "fin3-metadata")

    def test_lifecycle_digest_excluded_when_source_none(
        self, tmp_path: Path
    ) -> None:
        store_a = ArcticStorage.from_lmdb(str(tmp_path / "a"))
        store_b = ArcticStorage.from_lmdb(str(tmp_path / "b"))
        frame = _daily_frame([_xnys_point(day) for day in XNYS_SESSIONS])
        store_a.write("equities-1d-sens", "X", frame)
        store_b.write("equities-1d-sens", "X", frame)
        MetadataStore(store_b).set_lifecycle_bounds(
            "X", ipo_date=datetime(2024, 7, 2, tzinfo=timezone.utc)
        )
        none_a = build_coverage_report(
            store_a, "equities-1d-sens", W0, W1, lifecycle_source="none"
        )
        none_b = build_coverage_report(
            store_b, "equities-1d-sens", W0, W1, lifecycle_source="none"
        )
        assert none_a.lifecycle_digest is None
        assert none_b.lifecycle_digest is None
        assert none_a.report_id == none_b.report_id
        meta_a = build_coverage_report(store_a, "equities-1d-sens", W0, W1)
        meta_b = build_coverage_report(store_b, "equities-1d-sens", W0, W1)
        assert meta_a.lifecycle_digest != meta_b.lifecycle_digest
        assert meta_a.report_id != meta_b.report_id


class TestQueryHelpersAndRoundTrips:
    def test_query_helpers_and_json_dataframe_roundtrips(
        self, core_storage: ArcticStorage
    ) -> None:
        report = build_coverage_report(core_storage, LIB, W0, W1)
        full_summary = symbol_summary(report, "FULL")
        assert full_summary is not None
        assert full_summary.symbol == "FULL"
        assert full_summary == next(
            summary for summary in report.summaries if summary.symbol == "FULL"
        )
        assert symbol_summary(report, "NO_SUCH") is None
        assert missing_sessions(report, "GAPS") == (date(2024, 7, 5),)
        assert missing_sessions(report, "NO_SUCH") == ()

        serialized = report.to_json()
        assert CoverageReport.model_validate_json(serialized) == report
        assert (
            CoverageReport.model_validate_json(serialized).to_json()
            == serialized
        )

        frame = report.to_dataframe()
        assert frame.index.is_monotonic_increasing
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

        grouped = frame.groupby(level=["library", "symbol"], sort=False)
        for (lib, sym), group in grouped:
            summary = symbol_summary(report, sym)
            assert summary is not None
            assert summary.library == lib
            assert len(group) == summary.sessions_total
            status_counts = group["status"].value_counts().to_dict()
            assert status_counts.get("observed", 0) == summary.observed_sessions
            assert status_counts.get("missing", 0) == summary.missing_sessions
            assert (
                status_counts.get("pre_listing", 0)
                == summary.pre_listing_sessions
            )
            assert (
                status_counts.get("post_delisting", 0)
                == summary.post_delisting_sessions
            )
            assert (
                status_counts.get("unknown_lifecycle", 0)
                == summary.unknown_lifecycle_sessions
            )
            assert (
                status_counts.get("off_calendar", 0)
                == summary.off_calendar_sessions
            )
            assert int(group["stored_rows"].sum()) == summary.stored_rows
            assert int(group["observed_rows"].sum()) == summary.observed_rows
            assert int(group["padding_rows"].sum()) == summary.padding_rows

        forbidden = {
            "policy",
            "quarantine",
            "quarantined",
            "policy_status",
            "venue",
        }
        for model in (
            report,
            *report.summaries[:1],
            *report.session_records[:1],
        ):
            assert model.model_dump().keys().isdisjoint(forbidden)
