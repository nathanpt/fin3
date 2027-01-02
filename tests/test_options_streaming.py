"""Tests for range-chunked options history streaming (H1–H6)."""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

import exchange_calendars
import numpy as np
import pandas as pd
import pytest

from fin3.config.settings import ClientConfig, MinioConfig
from fin3.exceptions import ChainHistoryError
from fin3.options import OptionsDataFetcher
from fin3.options_schemas import (
    CHAIN_COLUMNS,
    CHAIN_CONVENTIONS,
    CHAIN_INDEX_NAMES,
    MANDATORY_CHAIN_COLUMNS,
    OPTIONS_EOD_LIBRARY,
    PROJECTABLE_CHAIN_COLUMNS,
    ChainCoverageManifest,
    ChainDateCoverage,
    empty_chain_frame,
)
from fin3.storage.arctic import ArcticStorage
from fin3.utils.options_validation import validate_chain_frame
from tests.test_options import C91, C92, DAY, install_stub, make_frame

STREAM_DATES = [
    date(2026, 10, 29),
    date(2026, 10, 30),
    date(2026, 11, 2),
    date(2026, 11, 3),
    date(2026, 11, 4),
    date(2026, 11, 5),
    date(2026, 11, 6),
]


@pytest.fixture
def config() -> ClientConfig:
    return ClientConfig(
        minio=MinioConfig(endpoint="localhost:9000", access_key="a", secret_key="b"),
        providers={},
        EODHD_API_KEY=None,
        _env_file=None,
    )


def _coverage(
    day: date,
    count: int,
    *,
    complete: bool = True,
    reason: str | None = None,
) -> ChainDateCoverage:
    return ChainDateCoverage(
        as_of=day,
        contract_count=count,
        scope="root",
        selected_contracts=None,
        reference_contract_count=max(count, 1),
        extraction_complete=complete,
        reason=reason,
    )


def _manifest(
    *,
    first: date | None,
    last: date | None,
    days: tuple[ChainDateCoverage, ...],
) -> ChainCoverageManifest:
    return ChainCoverageManifest(
        schema_version=1,
        provider="eodhd_options",
        root="SHY",
        first_observation=first,
        last_observation=last,
        days=days,
        retrieved_at=datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc),
        requests_used=1,
        conventions=dict(CHAIN_CONVENTIONS),
    )


def _multi_day_frame(
    dates: list[date], *, root: str = "SHY"
) -> pd.DataFrame:
    rows: list[tuple[str, str, dict[str, Any]]] = []
    for day in dates:
        rows.append((C91, day.isoformat(), {}))
        rows.append((C92, day.isoformat(), {}))
    return make_frame(
        rows,
        root=root,
        start=min(dates),
        end=max(dates),
    )


def _backfill_multi_day(
    storage: ArcticStorage,
    config: ClientConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[OptionsDataFetcher, ChainCoverageManifest]:
    frame = _multi_day_frame(STREAM_DATES)
    install_stub(monkeypatch, lambda *args, **kwargs: frame)
    fetcher = OptionsDataFetcher(config, storage=storage)
    manifest = fetcher.backfill("SHY", min(STREAM_DATES), max(STREAM_DATES))
    return fetcher, manifest


class TestStreamingSuccess:
    def test_streams_observed_days_in_order_across_month_chunks(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fetcher, manifest = _backfill_multi_day(storage, config, monkeypatch)
        calls: list[dict[str, Any]] = []
        original = storage.read_snapshot

        def tracking(*args: Any, **kwargs: Any) -> Any:
            calls.append(dict(kwargs))
            return original(*args, **kwargs)

        monkeypatch.setattr(storage, "read_snapshot", tracking)

        results = list(
            fetcher.iter_chains(
                "SHY", min(STREAM_DATES), max(STREAM_DATES)
            )
        )
        assert len(results) == len(STREAM_DATES)
        assert [
            result.data.index.get_level_values("as_of")[0].date()
            for result in results
        ] == STREAM_DATES
        assert all(result.status == "observed" for result in results)
        assert all(result.reason is None for result in results)
        assert all(result.manifest == manifest for result in results)
        assert len(calls) == 2
        assert all(call["date_range"] is not None for call in calls)
        assert all(call["version"] is not None for call in calls)
        assert all(call["columns"] is None for call in calls)

        for result, day in zip(results, STREAM_DATES, strict=True):
            single = fetcher.read_chain("SHY", day)
            assert single.status == "observed"
            pd.testing.assert_frame_equal(result.data, single.data)
            validate_chain_frame(result.data)

    @pytest.mark.parametrize(
        ("chunk", "expected_calls"),
        [("day", 7), ("month", 2), ("quarter", 1)],
    )
    def test_chunk_sizes_bound_storage_reads(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
        chunk: str,
        expected_calls: int,
    ) -> None:
        fetcher, _ = _backfill_multi_day(storage, config, monkeypatch)
        calls: list[Any] = []
        original = storage.read_snapshot

        def tracking(*args: Any, **kwargs: Any) -> Any:
            calls.append(kwargs["date_range"])
            return original(*args, **kwargs)

        monkeypatch.setattr(storage, "read_snapshot", tracking)
        results = list(
            fetcher.iter_chains(
                "SHY",
                min(STREAM_DATES),
                max(STREAM_DATES),
                chunk=chunk,
            )
        )
        assert len(results) == len(STREAM_DATES)
        assert len(calls) == expected_calls


class TestStreamingReadOnly:
    def test_streaming_is_strictly_read_only(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fetcher, _ = _backfill_multi_day(storage, config, monkeypatch)

        def forbidden(name: str) -> Any:
            def fail(*args: Any, **kwargs: Any) -> Any:
                raise AssertionError(f"streaming mutated storage via {name}")

            return fail

        for name in (
            "write",
            "update",
            "ensure_library",
            "_get_or_create_library",
            "delete_symbol",
            "defragment_symbol",
        ):
            monkeypatch.setattr(storage, name, forbidden(f"ArcticStorage.{name}"))
        monkeypatch.setattr(
            OptionsDataFetcher,
            "_resolve_provider",
            forbidden("provider resolution"),
        )
        results = list(
            fetcher.iter_chains(
                "SHY", min(STREAM_DATES), max(STREAM_DATES)
            )
        )
        assert len(results) == len(STREAM_DATES)


class TestStreamingFailures:
    def test_root_not_ingested_raises_preflight(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
    ) -> None:
        fetcher = OptionsDataFetcher(config, storage=storage)
        with pytest.raises(ChainHistoryError) as excinfo:
            fetcher.iter_chains("NOPE", min(STREAM_DATES), max(STREAM_DATES))
        error = excinfo.value
        assert error.status == "no_data"
        assert error.reason == "root_not_ingested"
        assert error.manifest is None

    def test_outside_coverage_raises_no_data(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        frame = make_frame(
            [(C91, DAY.isoformat(), {})],
            root="SHY",
            start=DAY,
            end=DAY,
        )
        install_stub(monkeypatch, lambda *args, **kwargs: frame)
        fetcher = OptionsDataFetcher(config, storage=storage)
        fetcher.backfill("SHY", DAY, DAY)
        before = date(2026, 11, 5)
        with pytest.raises(ChainHistoryError) as excinfo:
            fetcher.iter_chains("SHY", before, before)
        error = excinfo.value
        assert error.status == "no_data"
        assert error.reason == "outside_ingested_coverage"
        assert isinstance(error.manifest, ChainCoverageManifest)

    def test_missing_middle_session_is_date_not_ingested(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
    ) -> None:
        first = date(2026, 11, 6)
        last = date(2026, 11, 10)
        frame = make_frame(
            [(C91, first.isoformat(), {}), (C91, last.isoformat(), {})],
            root="SHY",
            start=first,
            end=last,
        )
        manifest = _manifest(
            first=first,
            last=last,
            days=(
                _coverage(first, 1),
                _coverage(last, 1),
            ),
        )
        storage.write(
            OPTIONS_EOD_LIBRARY,
            "SHY",
            frame,
            metadata=manifest.model_dump(mode="json"),
        )
        fetcher = OptionsDataFetcher(config, storage=storage)
        with pytest.raises(ChainHistoryError) as excinfo:
            fetcher.iter_chains("SHY", first, last)
        error = excinfo.value
        assert error.status == "no_data"
        assert error.reason == "date_not_ingested"
        assert error.manifest == manifest

    def test_incomplete_extraction_is_rejected(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
    ) -> None:
        first = date(2026, 11, 6)
        missing = date(2026, 11, 9)
        frame = make_frame(
            [(C91, first.isoformat(), {})],
            root="SHY",
            start=first,
            end=first,
        )
        manifest = _manifest(
            first=first,
            last=first,
            days=(
                _coverage(first, 1),
                _coverage(
                    missing,
                    0,
                    complete=False,
                    reason="source_returned_no_rows",
                ),
            ),
        )
        storage.write(
            OPTIONS_EOD_LIBRARY,
            "SHY",
            frame,
            metadata=manifest.model_dump(mode="json"),
        )
        fetcher = OptionsDataFetcher(config, storage=storage)
        with pytest.raises(ChainHistoryError) as excinfo:
            fetcher.iter_chains("SHY", first, missing)
        error = excinfo.value
        assert error.status == "error"
        assert error.reason == "incomplete_extraction"
        assert error.manifest == manifest

    def test_zero_count_requested_session_is_no_data(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
    ) -> None:
        frame = empty_chain_frame()
        manifest = _manifest(
            first=None,
            last=None,
            days=(
                _coverage(DAY, 0, reason="source_returned_no_rows"),
            ),
        )
        storage.write(
            OPTIONS_EOD_LIBRARY,
            "SHY",
            frame,
            metadata=manifest.model_dump(mode="json"),
        )
        fetcher = OptionsDataFetcher(config, storage=storage)
        with pytest.raises(ChainHistoryError) as excinfo:
            fetcher.iter_chains("SHY", DAY, DAY)
        error = excinfo.value
        assert error.status == "no_data"
        assert error.reason == "date_not_ingested"
        assert error.manifest == manifest

    def test_duplicate_contract_row_is_corrupt_state(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
    ) -> None:
        frame = make_frame(
            [(C91, DAY.isoformat(), {})],
            root="SHY",
            start=DAY,
            end=DAY,
        )
        duplicate = pd.concat([frame, frame])
        manifest = _manifest(
            first=DAY,
            last=DAY,
            days=(_coverage(DAY, 2),),
        )
        storage.write(
            OPTIONS_EOD_LIBRARY,
            "SHY",
            duplicate,
            metadata=manifest.model_dump(mode="json"),
        )
        fetcher = OptionsDataFetcher(config, storage=storage)
        with pytest.raises(ChainHistoryError) as excinfo:
            list(fetcher.iter_chains("SHY", DAY, DAY))
        error = excinfo.value
        assert error.status == "error"
        assert error.reason == "corrupt_state"
        assert error.manifest == manifest

    def test_version_change_between_chunks_fails_loud(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fetcher, manifest = _backfill_multi_day(storage, config, monkeypatch)
        frame = _multi_day_frame(STREAM_DATES)
        stream = fetcher.iter_chains(
            "SHY", min(STREAM_DATES), max(STREAM_DATES)
        )
        first = next(stream)
        second = next(stream)
        assert first.data.index.get_level_values("as_of")[0].date() == STREAM_DATES[0]
        assert second.data.index.get_level_values("as_of")[0].date() == STREAM_DATES[1]

        storage.write(
            OPTIONS_EOD_LIBRARY,
            "SHY",
            frame,
            metadata=manifest.model_dump(mode="json"),
        )
        with pytest.raises(ChainHistoryError) as excinfo:
            next(stream)
        error = excinfo.value
        assert error.status == "error"
        assert error.reason == "snapshot_version_changed"
        assert error.manifest == manifest


class TestStreamingProjection:
    def test_projection_drops_only_closed_optional_columns(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fetcher, _ = _backfill_multi_day(storage, config, monkeypatch)
        calls: list[dict[str, Any]] = []
        original = storage.read_snapshot

        def tracking(*args: Any, **kwargs: Any) -> Any:
            calls.append(dict(kwargs))
            return original(*args, **kwargs)

        monkeypatch.setattr(storage, "read_snapshot", tracking)
        projected = list(MANDATORY_CHAIN_COLUMNS)
        results = list(
            fetcher.iter_chains(
                "SHY",
                min(STREAM_DATES),
                max(STREAM_DATES),
                columns=projected,
            )
        )
        assert len(results) == len(STREAM_DATES)
        assert list(results[0].data.columns) == list(MANDATORY_CHAIN_COLUMNS)
        assert all(call["columns"] == list(MANDATORY_CHAIN_COLUMNS) for call in calls)
        validate_chain_frame(results[0].data, columns=MANDATORY_CHAIN_COLUMNS)
        full = fetcher.read_chain("SHY", STREAM_DATES[0]).data
        pd.testing.assert_frame_equal(
            results[0].data, full[list(MANDATORY_CHAIN_COLUMNS)]
        )

    def test_partial_projection_keeps_canonical_order(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fetcher, _ = _backfill_multi_day(storage, config, monkeypatch)
        requested = [
            column
            for column in CHAIN_COLUMNS
            if column not in PROJECTABLE_CHAIN_COLUMNS
            or column in {"delta", "bid_timestamp_raw"}
        ]
        result = next(
            fetcher.iter_chains(
                "SHY", min(STREAM_DATES), max(STREAM_DATES), columns=requested
            )
        )
        assert list(result.data.columns) == requested
        assert "delta" in result.data.columns
        assert "bid_timestamp_raw" in result.data.columns
        assert "gamma" not in result.data.columns
        assert "tradetime" not in result.data.columns
        validate_chain_frame(result.data, columns=requested)

    def test_projected_empty_frame_validates(
        self,
    ) -> None:
        projected = list(MANDATORY_CHAIN_COLUMNS)
        frame = empty_chain_frame(projected)
        assert list(frame.columns) == projected
        validate_chain_frame(frame, columns=projected)

    @pytest.mark.parametrize(
        "bad_columns",
        [
            ["bid", "ask"],
            "bid",
            [*MANDATORY_CHAIN_COLUMNS, "not_a_column"],
            [*MANDATORY_CHAIN_COLUMNS, MANDATORY_CHAIN_COLUMNS[0]],
            list(CHAIN_COLUMNS[:-1]),
            [],
        ],
    )
    def test_invalid_projection_rejected(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
        bad_columns: Any,
    ) -> None:
        fetcher = OptionsDataFetcher(config, storage=storage)
        with pytest.raises(ValueError):
            fetcher.iter_chains(
                "SHY",
                min(STREAM_DATES),
                max(STREAM_DATES),
                columns=bad_columns,
            )


def _synthetic_spy_root(
    start: date, end: date, *, contracts_per_day: int = 50
) -> tuple[pd.DataFrame, ChainCoverageManifest]:
    calendar = exchange_calendars.get_calendar("XNYS")
    sessions = calendar.sessions_in_range(
        pd.Timestamp(start), pd.Timestamp(end)
    )
    session_dates = [stamp.date() for stamp in sessions]
    strikes = np.arange(
        100.0, 100.0 + contracts_per_day, dtype="float64"
    )
    contracts = [
        f"SPY261218C{int(strike * 1000):08d}" for strike in strikes
    ]
    n_days = len(session_dates)
    n = n_days * contracts_per_day
    day_stamps = pd.DatetimeIndex(
        [pd.Timestamp(day, tz="UTC") for day in session_dates]
    )
    as_of = day_stamps.repeat(contracts_per_day)
    index = pd.MultiIndex.from_arrays(
        [
            as_of,
            pd.Index(np.tile(contracts, n_days), dtype=object),
        ],
        names=CHAIN_INDEX_NAMES,
    )
    frame = pd.DataFrame(index=index)
    frame["root"] = np.full(n, "SPY", dtype=object)
    frame["osi_root"] = np.full(n, "SPY", dtype=object)
    frame["expiry"] = np.full(n, "2026-12-18", dtype=object)
    frame["right"] = np.full(n, "C", dtype=object)
    frame["expiration_type"] = np.full(n, "monthly", dtype=object)
    frame["currency"] = np.full(n, "USD", dtype=object)
    frame["strike"] = np.tile(strikes, n_days)
    frame["multiplier"] = np.full(n, np.nan, dtype="float64")
    frame["is_standard_contract"] = np.ones(n, dtype=bool)
    for column in (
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
    ):
        frame[column] = np.full(n, 1.0, dtype="float64")
    frame["bid_timestamp_raw"] = np.full(
        n, "2024-01-02T21:00:00Z", dtype=object
    )
    frame["ask_timestamp_raw"] = np.full(
        n, "2024-01-02T21:00:00Z", dtype=object
    )
    frame["tradetime"] = np.full(n, "2024-01-02", dtype=object)
    ts_ns = np.full(
        n,
        np.datetime64("2024-01-02T21:00:00"),
        dtype="datetime64[ns]",
    )
    frame["bid_timestamp_utc"] = pd.DatetimeIndex(ts_ns, tz="UTC")
    frame["ask_timestamp_utc"] = pd.DatetimeIndex(ts_ns, tz="UTC")
    for flag in (
        "has_zero_bid",
        "has_zero_ask",
        "has_crossed_quote",
        "has_unresolved_quote_time",
        "has_non_session_label",
    ):
        frame[flag] = np.zeros(n, dtype=bool)
    frame = frame[list(CHAIN_COLUMNS)]
    validate_chain_frame(frame)
    manifest = ChainCoverageManifest(
        schema_version=1,
        provider="eodhd_options",
        root="SPY",
        first_observation=session_dates[0],
        last_observation=session_dates[-1],
        days=tuple(
            ChainDateCoverage(
                as_of=day,
                contract_count=contracts_per_day,
                scope="root",
                selected_contracts=None,
                reference_contract_count=contracts_per_day,
                extraction_complete=True,
                reason=None,
            )
            for day in session_dates
        ),
        retrieved_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        requests_used=0,
        conventions=dict(CHAIN_CONVENTIONS),
    )
    return frame, manifest


class TestStreamingMemoryBound:
    def test_multi_year_root_streams_monthly_chunks_without_full_read(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        start = date(2024, 1, 2)
        end = date(2025, 12, 31)
        frame, manifest = _synthetic_spy_root(start, end)
        full_rows = len(frame)
        full_bytes = int(frame.memory_usage(deep=True).sum())
        storage.write(
            OPTIONS_EOD_LIBRARY,
            "SPY",
            frame,
            metadata=manifest.model_dump(mode="json"),
        )
        calls: list[tuple[int, int, Any]] = []
        original = storage.read_snapshot

        def tracking(*args: Any, **kwargs: Any) -> Any:
            snapshot = original(*args, **kwargs)
            if snapshot is not None:
                calls.append(
                    (
                        len(snapshot.data),
                        int(snapshot.data.memory_usage(deep=True).sum()),
                        kwargs.get("date_range"),
                    )
                )
            return snapshot

        def forbidden_full_read(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("streaming must not use read_with_metadata")

        monkeypatch.setattr(storage, "read_snapshot", tracking)
        monkeypatch.setattr(storage, "read_with_metadata", forbidden_full_read)
        fetcher = OptionsDataFetcher(config, storage=storage)
        observed_days = 0
        for result in fetcher.iter_chains(
            "SPY", start, end, chunk="month"
        ):
            assert result.status == "observed"
            observed_days += 1
        assert observed_days == len(manifest.days)
        assert len(calls) >= 12
        assert all(date_range is not None for _, _, date_range in calls)
        assert max(rows for rows, _, _ in calls) < full_rows // 10
        assert max(size for _, size, _ in calls) < full_bytes // 5
