"""Tests for ingest DQ checks and the append-only quarantine ledger."""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

import pandas as pd
import pytest
from pydantic import ValidationError

from fin3.config.settings import ClientConfig, MinioConfig
from fin3.exceptions import (
    DQQuarantineError,
    QuarantineLedgerError,
)
from fin3.ingest_manifest import update_library_manifest
from fin3.options import OptionsDataFetcher
from fin3.options_schemas import empty_chain_frame
from fin3.quarantine import (
    CorporateActionEvent,
    append_quarantine_record,
    append_quarantine_records,
    build_quarantine_record,
    check_ingest_dq,
    compute_ledger_digest,
    evaluate_frame_dq,
    freshness_drift_summary,
    read_quarantine_ledger,
    scan_library_dq,
    scan_provider_seam_conflicts,
)
from fin3.schemas import METADATA_LIBRARY
from fin3.storage.arctic import ArcticStorage
from tests.conftest import make_ohlcv
from tests.test_options import C91, C92, DAY, install_stub, make_frame

NOW = datetime(2027, 1, 2, 12, 0, 0, tzinfo=timezone.utc)
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64


@pytest.fixture
def config() -> ClientConfig:
    return ClientConfig(
        minio=MinioConfig(endpoint="localhost:9000", access_key="a", secret_key="b"),
        providers={},
        EODHD_API_KEY=None,
        _env_file=None,
    )


def _bar_frame(dates: list[date], closes: list[float]) -> pd.DataFrame:
    index = pd.DatetimeIndex(
        [pd.Timestamp(day, tz="UTC") + pd.Timedelta(hours=9, minutes=30) for day in dates]
    )
    return pd.DataFrame(
        {
            "open": closes,
            "high": [price * 1.01 for price in closes],
            "low": [price * 0.99 for price in closes],
            "close": closes,
            "volume": [1000.0] * len(closes),
        },
        index=index,
    )


def _record(**overrides: Any) -> Any:
    payload: dict[str, Any] = {
        "library": "equities-1d-databento",
        "symbol": "AAPL",
        "window_start": date(2024, 1, 2),
        "window_end": date(2024, 1, 3),
        "anomaly_class": "bad_tick",
        "severity": "high",
        "detected_at_utc": NOW,
        "detection_rule": "ohlc_envelope_v1",
        "reason": "1 bad tick row",
        "readmission_rule": "re-ingest clean data",
    }
    payload.update(overrides)
    return build_quarantine_record(**payload)


class TestQuarantineSchemaAndLedger:
    def test_record_schema_and_digest(self) -> None:
        record = _record()
        assert record.schema_version == 1
        assert record.symbol == "AAPL"
        assert record.supersedes_record_id is None
        assert len(record.record_id) > 8
        stored = record.to_dict()
        assert stored["detected_at_utc"] == "2027-01-02T12:00:00+00:00"
        assert read_quarantine_ledger.__name__ == "read_quarantine_ledger"

        with pytest.raises(ValidationError, match="schema_version"):
            type(record).model_validate({**stored, "schema_version": True})
        with pytest.raises(ValidationError, match="Extra inputs"):
            type(record).model_validate({**stored, "extra": 1})
        with pytest.raises(ValidationError, match="window"):
            _record(window_start=None)
        with pytest.raises(ValidationError, match="window_start"):
            _record(
                window_start=date(2024, 1, 4), window_end=date(2024, 1, 3)
            )
        with pytest.raises(ValidationError, match="resolved_at_utc"):
            _record(disposition="resolved_readmitted")
        with pytest.raises(ValidationError, match="must be null"):
            _record(resolved_at_utc=NOW)
        with pytest.raises(ValidationError, match="cannot supersede itself"):
            _record(record_id="same", supersedes_record_id="same")

    def test_empty_ledger_is_clean_and_read_only(
        self, storage: ArcticStorage
    ) -> None:
        ledger = read_quarantine_ledger(storage)
        assert ledger.records == ()
        assert ledger.ledger_digest == compute_ledger_digest(())
        assert storage.has_library(METADATA_LIBRARY) is False

    def test_append_history_filter_and_digest(
        self, storage: ArcticStorage
    ) -> None:
        first = _record(record_id="rec-1")
        second = _record(
            record_id="rec-2",
            library="equities-1m-databento",
            symbol="MSFT",
            detected_at_utc=NOW,
        )
        append_quarantine_records(storage, (first, second))
        full = read_quarantine_ledger(storage)
        assert [record.record_id for record in full.records] == ["rec-1", "rec-2"]
        assert full.ledger_digest == compute_ledger_digest((first, second))

        # active_only filters returned records without changing digest.
        active = read_quarantine_ledger(storage, active_only=True)
        assert active.ledger_digest == full.ledger_digest
        assert active.records == full.records

        # Per-library digest hashes the full per-library ledger.
        only_shy = read_quarantine_ledger(
            storage, library="equities-1d-databento"
        )
        assert only_shy.records == (first,)
        assert only_shy.ledger_digest == compute_ledger_digest((first,))

        # Resolution is appended, never overwrites the original.
        resolution = _record(
            record_id="rec-1-resolved",
            disposition="resolved_readmitted",
            detected_at_utc=datetime(2027, 1, 2, 13, 0, tzinfo=timezone.utc),
            resolved_at_utc=datetime(2027, 1, 2, 13, 0, tzinfo=timezone.utc),
            resolved_by_manifest_digest=DIGEST_B,
            supersedes_record_id="rec-1",
            reason="clean replacement",
        )
        append_quarantine_record(storage, resolution)
        after = read_quarantine_ledger(storage)
        assert len(after.records) == 3
        assert after.records[0] == first
        active_after = read_quarantine_ledger(storage, active_only=True)
        assert [r.record_id for r in active_after.records] == ["rec-1", "rec-2"]
        assert active_after.ledger_digest == after.ledger_digest

        # Read-only invariance: repeated reads do not advance metadata version.
        before = storage.read_metadata(
            METADATA_LIBRARY, "__dq_quarantine_ledger__"
        )
        assert before is not None
        assert read_quarantine_ledger(storage) == after
        after_meta = storage.read_metadata(
            METADATA_LIBRARY, "__dq_quarantine_ledger__"
        )
        assert after_meta is not None and after_meta.version == before.version

    def test_duplicate_and_unknown_supersedes_rejected(
        self, storage: ArcticStorage
    ) -> None:
        first = _record(record_id="rec-1")
        append_quarantine_record(storage, first)
        with pytest.raises(QuarantineLedgerError, match="immutable"):
            append_quarantine_record(storage, first)
        bad_resolution = _record(
            record_id="res-unknown",
            disposition="resolved_readmitted",
            resolved_at_utc=NOW,
            resolved_by_manifest_digest=DIGEST_B,
            supersedes_record_id="missing",
        )
        with pytest.raises(QuarantineLedgerError, match="unknown"):
            append_quarantine_record(storage, bad_resolution)

    def test_corrupt_ledger_fails_closed(self, storage: ArcticStorage) -> None:
        append_quarantine_record(storage, _record(record_id="rec-1"))
        stored = storage.read_metadata(
            METADATA_LIBRARY, "__dq_quarantine_ledger__"
        )
        assert stored is not None and isinstance(stored.metadata, dict)
        corrupt = dict(stored.metadata)
        corrupt["ledger_digest"] = "0" * 64
        storage.write(
            METADATA_LIBRARY,
            "__dq_quarantine_ledger__",
            pd.DataFrame(),
            metadata=corrupt,
        )
        with pytest.raises(QuarantineLedgerError):
            read_quarantine_ledger(storage)

        unknown = dict(stored.metadata)
        unknown["extra"] = 1
        storage.write(
            METADATA_LIBRARY,
            "__dq_quarantine_ledger__",
            pd.DataFrame(),
            metadata=unknown,
        )
        with pytest.raises(QuarantineLedgerError):
            read_quarantine_ledger(storage)


class TestDQScanner:
    def test_delisted_padding_medium_historical_high_ingest(
        self, storage: ArcticStorage
    ) -> None:
        library = "equities-1d-databento"
        observed = make_ohlcv("2024-01-02 09:30", periods=3, freq="1D")
        padding = pd.DataFrame(
            {
                "open": [float("nan")] * 2,
                "high": [float("nan")] * 2,
                "low": [float("nan")] * 2,
                "close": [float("nan")] * 2,
                "volume": [0.0, 0.0],
            },
            index=pd.DatetimeIndex(
                [
                    pd.Timestamp("2024-01-05 09:30", tz="UTC"),
                    pd.Timestamp("2024-01-08 09:30", tz="UTC"),
                ]
            ),
        )
        storage.write(library, "TWTR", pd.concat([observed, padding]))
        historical = scan_library_dq(storage, library, mode="historical", now=NOW)
        padding_records = [
            r for r in historical.records if r.anomaly_class == "delisted_padding"
        ]
        assert len(padding_records) == 1
        assert padding_records[0].severity == "medium"
        assert padding_records[0].symbol == "TWTR"
        ingest = scan_library_dq(storage, library, mode="ingest", now=NOW)
        assert any(
            r.anomaly_class == "delisted_padding" and r.severity == "high"
            for r in ingest.records
        )

    def test_bad_tick_and_naive_timestamp_are_high_and_persisted(
        self, storage: ArcticStorage
    ) -> None:
        bad = make_ohlcv("2024-01-02 09:30", periods=3, freq="1D")
        bad.iloc[1, bad.columns.get_loc("high")] = 1.0
        bad.iloc[1, bad.columns.get_loc("close")] = 200.0
        records = evaluate_frame_dq(
            bad,
            library="equities-1d-databento",
            symbol="AAPL",
            mode="ingest",
            now=NOW,
        )
        bad_ticks = [r for r in records if r.anomaly_class == "bad_tick"]
        assert len(bad_ticks) == 1 and bad_ticks[0].severity == "high"
        high = check_ingest_dq(
            storage,
            bad,
            library="equities-1d-databento",
            symbol="AAPL",
            now=NOW,
        )
        assert len(high) == 1
        ledger = read_quarantine_ledger(storage, library="equities-1d-databento")
        assert [r.anomaly_class for r in ledger.records] == ["bad_tick"]

        naive = make_ohlcv("2024-01-02 09:30", periods=3, freq="1D")
        naive.index = naive.index.tz_localize(None)
        naive_records = evaluate_frame_dq(
            naive,
            library="equities-1d-databento",
            symbol="MSFT",
            mode="ingest",
            now=NOW,
        )
        assert any(
            r.anomaly_class == "dst_or_tz_shift" and r.severity == "high"
            for r in naive_records
        )

    def test_split_glitch_heuristic_is_medium_and_event_check_is_high(
        self, storage: ArcticStorage
    ) -> None:
        jump = _bar_frame([date(2024, 1, 2), date(2024, 1, 3)], [100.0, 50.0])
        heuristic = evaluate_frame_dq(
            jump,
            library="equities-1d-databento",
            symbol="AAPL",
            mode="ingest",
            now=NOW,
        )
        split_records = [
            r for r in heuristic if r.anomaly_class == "split_adjustment_glitch"
        ]
        assert len(split_records) == 1
        assert split_records[0].severity == "medium"
        assert check_ingest_dq(
            storage,
            jump,
            library="equities-1d-databento",
            symbol="AAPL",
            now=NOW,
        ) == ()
        assert read_quarantine_ledger(storage).records == ()

        mismatch = _bar_frame([date(2024, 1, 2), date(2024, 1, 3)], [100.0, 75.0])
        events = [CorporateActionEvent(date(2024, 1, 3), 2.0, symbol="AAPL")]
        event_records = evaluate_frame_dq(
            mismatch,
            library="equities-1d-databento",
            symbol="AAPL",
            mode="ingest",
            now=NOW,
            corporate_actions=events,
        )
        assert any(
            r.anomaly_class == "split_adjustment_glitch" and r.severity == "high"
            for r in event_records
        )

    def test_missing_session_is_reported(self) -> None:
        frame = _bar_frame([date(2024, 1, 2), date(2024, 1, 4)], [100.0, 101.0])
        records = evaluate_frame_dq(
            frame,
            library="equities-1d-databento",
            symbol="AAPL",
            mode="historical",
            now=NOW,
        )
        missing = [
            r for r in records if r.anomaly_class == "missing_bars_or_half_day"
        ]
        assert len(missing) == 1
        assert missing[0].window_start == date(2024, 1, 3)

    def test_options_crossed_quotes_and_expected_naive_timestamps(
        self, storage: ArcticStorage
    ) -> None:
        crossed = make_frame(
            [
                (C91, DAY.isoformat(), {"bid": 2.0, "ask": 1.0}),
                (C92, DAY.isoformat(), {"bid": 2.0, "ask": 1.0}),
            ],
            root="SHY",
            start=DAY,
            end=DAY,
        )
        records = evaluate_frame_dq(
            crossed,
            library="options-eod-eodhd",
            symbol="SHY",
            mode="ingest",
            now=NOW,
        )
        stale = [r for r in records if r.anomaly_class == "stale_quote"]
        assert len(stale) == 1 and stale[0].severity == "high"

        # Naive quote timestamps and zero bids are expected EODHD behavior.
        expected = make_frame(
            [
                (
                    C91,
                    DAY.isoformat(),
                    {
                        "bid": 0.0,
                        "ask": 0.01,
                        "bid_date": "2025-03-20 20:14:59",
                        "ask_date": "2025-03-20 20:14:59",
                    },
                )
            ],
            root="SHY",
            start=DAY,
            end=DAY,
        )
        assert evaluate_frame_dq(
            expected,
            library="options-eod-eodhd",
            symbol="SHY",
            mode="ingest",
            now=NOW,
        ) == ()

    def test_incomplete_extraction_and_provider_seam(
        self, storage: ArcticStorage
    ) -> None:
        manifest = {
            "schema_version": 1,
            "provider": "eodhd_options",
            "root": "SHY",
            "first_observation": None,
            "last_observation": None,
            "days": [
                {
                    "as_of": DAY.isoformat(),
                    "contract_count": 0,
                    "scope": "root",
                    "selected_contracts": None,
                    "reference_contract_count": 1,
                    "extraction_complete": False,
                    "reason": "source_returned_no_rows",
                }
            ],
            "retrieved_at": "2027-01-02T00:00:00+00:00",
            "requests_used": 1,
            "conventions": {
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
            },
        }
        storage.write(
            "options-eod-eodhd",
            "SHY",
            empty_chain_frame(),
            metadata=manifest,
        )
        report = scan_library_dq(
            storage, "options-eod-eodhd", mode="historical", now=NOW
        )
        assert any(
            r.anomaly_class == "incomplete_extraction" and r.severity == "high"
            for r in report.records
        )

        left = make_ohlcv("2024-01-02 09:30", periods=5, freq="1min")
        right = left.copy()
        right["close"] = right["close"] + 1.0
        storage.write("equities-1m-databento", "AAPL", left)
        storage.write("equities-1m-massive", "AAPL", right)
        conflicts = scan_provider_seam_conflicts(
            storage,
            ["equities-1m-databento", "equities-1m-massive"],
            now=NOW,
        )
        assert conflicts
        assert all(r.anomaly_class == "provider_seam_conflict" for r in conflicts)

        # Registered separate venue snapshots are not conflicts.
        storage.write("equities-1d-databento", "AAPL", _bar_frame([date(2024, 1, 2)], [100.0]))
        storage.write("equities-1d-equs-mini", "AAPL", _bar_frame([date(2024, 1, 2)], [101.0]))
        assert scan_provider_seam_conflicts(
            storage,
            ["equities-1d-databento", "equities-1d-equs-mini"],
            now=NOW,
        ) == ()


class TestIngestBlockingAndReadmission:
    def test_options_backfill_blocks_crossed_quotes_and_records(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        frame = make_frame(
            [
                (C91, DAY.isoformat(), {"bid": 2.0, "ask": 1.0}),
                (C92, DAY.isoformat(), {"bid": 2.0, "ask": 1.0}),
            ],
            root="SHY",
            start=DAY,
            end=DAY,
        )
        install_stub(monkeypatch, lambda *args, **kwargs: frame)
        fetcher = OptionsDataFetcher(config, storage=storage)
        with pytest.raises(DQQuarantineError) as excinfo:
            fetcher.backfill("SHY", DAY, DAY)
        assert excinfo.value.records
        assert storage.has_library("options-eod-eodhd") is False
        ledger = read_quarantine_ledger(storage)
        assert any(
            r.anomaly_class == "stale_quote" and r.severity == "high"
            for r in ledger.records
        )

    def test_versioned_readmission_preserves_history(
        self, storage: ArcticStorage
    ) -> None:
        library = "equities-1d-databento"
        bad = _bar_frame([date(2024, 1, 2), date(2024, 1, 3)], [100.0, 50.0])
        bad.iloc[0, bad.columns.get_loc("high")] = 1.0
        records = check_ingest_dq(
            storage,
            bad,
            library=library,
            symbol="AAPL",
            now=NOW,
        )
        assert records
        original = records[0]
        clean = _bar_frame([date(2024, 1, 2), date(2024, 1, 3)], [100.0, 101.0])
        storage.write(library, "AAPL", clean)
        manifest = update_library_manifest(storage, library, now=NOW)
        later = NOW + pd.Timedelta(hours=1).to_pytimedelta()
        resolution = build_quarantine_record(
            library=library,
            symbol="AAPL",
            window_start=date(2024, 1, 2),
            window_end=date(2024, 1, 3),
            anomaly_class="bad_tick",
            severity="high",
            detected_at_utc=later,
            detection_rule="ohlc_envelope_v1",
            reason="clean replacement passed DQ",
            readmission_rule="re-ingest clean data",
            disposition="resolved_readmitted",
            resolved_at_utc=later,
            resolved_by_manifest_digest=manifest.manifest_digest,
            supersedes_record_id=original.record_id,
        )
        append_quarantine_record(storage, resolution)
        full = read_quarantine_ledger(storage, library=library)
        assert [r.record_id for r in full.records] == [
            original.record_id,
            resolution.record_id,
        ]
        active = read_quarantine_ledger(storage, library=library, active_only=True)
        assert active.records == (original,)
        assert active.ledger_digest == full.ledger_digest

    def test_freshness_and_manifest_drift_summary(
        self, storage: ArcticStorage
    ) -> None:
        library = "equities-1d-databento"
        storage.write(
            library,
            "AAPL",
            _bar_frame([date(2024, 1, 2), date(2024, 1, 3)], [100.0, 101.0]),
        )
        update_library_manifest(storage, library, now=NOW)
        summary = freshness_drift_summary(
            storage, library, as_of_date=date(2024, 1, 10)
        )
        assert summary.latest_observed_session == date(2024, 1, 3)
        assert summary.row_count == 2
        assert summary.row_count_delta == 0
        assert summary.symbol_count_delta == 0
        storage.write(
            library,
            "MSFT",
            _bar_frame([date(2024, 1, 2)], [200.0]),
        )
        drift = freshness_drift_summary(
            storage, library, as_of_date=date(2024, 1, 10)
        )
        assert drift.row_count_delta == 1
        assert drift.symbol_count_delta == 1
