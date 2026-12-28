"""Tests for ParquetStorage, MemoryStorage, factory routing, and optional ArcticDB."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pyarrow.parquet as pq
import pytest

import fin3.storage.arctic as arctic_mod
from fin3.config.settings import (
    BinanceConfig,
    ClientConfig,
    LockConfig,
    MinioConfig,
    YahooConfig,
)
from fin3.core import MarketDataFetcher
from fin3.coverage import build_coverage_report
from fin3.exceptions import ConfigurationError, StorageError
from fin3.inspect import inspect_library
from fin3.manifest import load_manifest
from fin3.options import OptionsDataFetcher
from fin3.options_schemas import (
    CHAIN_COLUMNS,
    CHAIN_INDEX_NAMES,
    CHAIN_REPORT_ATTR,
    ChainFetchReport,
)
from fin3.schemas import AssetType, Resolution
from fin3.storage.arctic import ArcticStorage
from fin3.storage.base import create_storage
from fin3.storage.memory import MemoryStorage
from fin3.storage.parquet import ParquetStorage
from fin3.sync import ManifestRunner
from tests.conftest import make_ohlcv


class TestCreateStorageFactory:
    def test_parquet_uri_builds_parquet_storage(self, tmp_path: Path) -> None:
        root = tmp_path / "parquet-store"
        config = ClientConfig.from_parquet(root)
        storage = create_storage(config)
        assert isinstance(storage, ParquetStorage)
        assert storage.root == root

    def test_memory_uri_builds_pure_memory_storage(self) -> None:
        config = ClientConfig.from_memory()
        storage = create_storage(config)
        assert isinstance(storage, MemoryStorage)

    def test_missing_arcticdb_raises_actionable_configuration_error(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(arctic_mod, "adb", None)
        monkeypatch.setattr(arctic_mod, "sum_sizes", None)

        minio_cfg = ClientConfig(
            minio=MinioConfig(endpoint="localhost:9000", access_key="a", secret_key="b")
        )
        with pytest.raises(ConfigurationError, match=r"fin3\[arcticdb\]"):
            create_storage(minio_cfg)

        lmdb_cfg = ClientConfig.from_lmdb(tmp_path / "lmdb")
        with pytest.raises(ConfigurationError, match=r"fin3\[arcticdb\]"):
            create_storage(lmdb_cfg)

        with pytest.raises(ConfigurationError, match=r"fin3\[arcticdb\]"):
            ArcticStorage.from_lmdb(str(tmp_path / "lmdb"))

        with pytest.raises(ConfigurationError, match=r"fin3\[arcticdb\]"):
            ArcticStorage.from_config(minio_cfg)


class TestParquetStorageInvariants:
    def test_stored_files_are_directly_readable_by_pyarrow_and_pandas(
        self, tmp_path: Path
    ) -> None:
        storage = ParquetStorage(tmp_path / "store", row_group_size=4)
        df = make_ohlcv("2024-01-02 09:30", periods=10, freq="1min")
        storage.write("equities-1m-yahoo", "AAPL", df, metadata={"source": "yahoo"})

        parquet_file = tmp_path / "store" / "equities-1m-yahoo" / "AAPL.parquet"
        assert parquet_file.is_file()

        pf = pq.ParquetFile(parquet_file)
        assert pf.num_row_groups == 3  # 4 + 4 + 2 rows
        assert b"fin3:metadata" in (pf.schema_arrow.metadata or {})

        direct = pd.read_parquet(parquet_file)
        pd.testing.assert_frame_equal(direct, df, check_exact=True, check_freq=False)

    def test_atomic_write_failure_preserves_prior_file_and_leaves_no_tmp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage = ParquetStorage(tmp_path / "store")
        original = make_ohlcv("2024-01-02 09:30", periods=5, freq="1min", base_price=100.0)
        storage.write("test-lib", "AAPL", original, metadata={"rev": 1})

        def boom(*args: object, **kwargs: object) -> None:
            raise OSError("simulated disk full")

        monkeypatch.setattr(pq, "write_table", boom)

        replacement = make_ohlcv(
            "2024-01-02 09:30", periods=5, freq="1min", base_price=999.0
        )
        with pytest.raises(StorageError, match="Failed to write Parquet file"):
            storage.write("test-lib", "AAPL", replacement, metadata={"rev": 2})

        lib_dir = tmp_path / "store" / "test-lib"
        assert [p.name for p in lib_dir.iterdir()] == ["AAPL.parquet"]

        pair = storage.read_with_metadata("test-lib", "AAPL")
        assert pair is not None
        loaded, meta = pair
        pd.testing.assert_frame_equal(loaded, original, check_exact=True, check_freq=False)
        assert meta == {"rev": 1}

    def test_hidden_tmp_files_ignored_by_list_symbols_and_library_size(
        self, tmp_path: Path
    ) -> None:
        storage = ParquetStorage(tmp_path / "store")
        df = make_ohlcv("2024-01-02 09:30", periods=5, freq="1min")
        storage.write("test-lib", "AAPL", df)

        lib_dir = tmp_path / "store" / "test-lib"
        (lib_dir / ".AAPL.abc.tmp").write_bytes(b"in-flight")
        (lib_dir / ".hidden.parquet").write_bytes(b"ignored")

        assert storage.list_symbols("test-lib") == ["AAPL"]
        assert storage.get_library_size("test-lib") == storage.get_symbol_size(
            "test-lib", "AAPL"
        )

    @pytest.mark.parametrize("bad_lib", ["", ".", "..", "../escape", "a/b", "a\\b"])
    def test_invalid_library_name_rejected(self, tmp_path: Path, bad_lib: str) -> None:
        storage = ParquetStorage(tmp_path / "store")
        with pytest.raises(StorageError, match="Invalid library name"):
            storage.has_library(bad_lib)

    def test_dot_prefixed_symbol_round_trips_without_becoming_hidden(
        self, tmp_path: Path
    ) -> None:
        storage = ParquetStorage(tmp_path / "store")
        df = make_ohlcv("2024-01-02 09:30", periods=2, freq="1min")
        storage.write("test-lib", ".DJI", df)
        assert storage.list_symbols("test-lib") == [".DJI"]
        loaded = storage.read("test-lib", ".DJI")
        assert loaded is not None
        assert len(loaded) == 2

    def test_parquet_and_memory_reject_unknown_projected_columns(
        self, tmp_path: Path
    ) -> None:
        df = make_ohlcv("2024-01-02 09:30", periods=3, freq="1min")
        for backend in (ParquetStorage(tmp_path / "store"), MemoryStorage()):
            backend.write("test-lib", "AAPL", df)
            with pytest.raises(StorageError, match="not found"):
                backend.read("test-lib", "AAPL", columns=["does_not_exist"])

    def test_memory_storage_isolates_caller_mutations(self) -> None:
        storage = MemoryStorage()
        df = make_ohlcv("2024-01-02 09:30", periods=3, freq="1min")
        meta = {"nested": [1, 2]}
        storage.write("test-lib", "AAPL", df, metadata=meta)

        df.iloc[0, 0] = -999.0
        meta["nested"].append(3)

        pair = storage.read_with_metadata("test-lib", "AAPL")
        assert pair is not None
        loaded, loaded_meta = pair
        assert loaded.iloc[0, 0] == 100.0
        assert loaded_meta == {"nested": [1, 2]}


class TestZeroArcticDBEndToEndPipelines:
    """Verify core fin3 pipelines run end-to-end on Parquet and Memory backends."""

    @pytest.mark.parametrize("mode", ["parquet", "memory"])
    def test_market_data_fetcher_inspect_and_coverage_end_to_end(
        self, tmp_path: Path, mode: str
    ) -> None:
        if mode == "parquet":
            config = ClientConfig.from_parquet(
                tmp_path / "parquet",
                providers={"yahoo": YahooConfig()},
                lock=LockConfig(lock_dir=str(tmp_path / "locks")),
            )
        else:
            config = ClientConfig.from_memory(providers={"yahoo": YahooConfig()})

        fetcher = MarketDataFetcher(config)

        # Seed 3 consecutive trading days directly via a mocked provider fetch
        sessions = pd.DatetimeIndex(
            [
                pd.Timestamp("2024-01-02 00:00:00", tz="UTC"),
                pd.Timestamp("2024-01-03 00:00:00", tz="UTC"),
                pd.Timestamp("2024-01-04 00:00:00", tz="UTC"),
            ]
        )
        raw = pd.DataFrame(
            {
                "open": [100.0, 101.0, 102.0],
                "high": [101.0, 102.0, 103.0],
                "low": [99.0, 100.0, 101.0],
                "close": [100.5, 101.5, 102.5],
                "volume": [1_000.0, 1_100.0, 1_200.0],
            },
            index=sessions,
        )
        fake_provider = MagicMock()
        fake_provider.fetch.return_value = raw
        fake_provider.get_instrument_bounds.return_value = {
            "ipo_date": datetime(2020, 1, 1, tzinfo=timezone.utc),
            "delist_date": None,
        }
        fetcher._providers.get = MagicMock(return_value=fake_provider)  # type: ignore[method-assign]

        result = fetcher.get_data(
            AssetType.EQUITY_US,
            "yahoo",
            Resolution.ONE_DAY,
            ["AAPL"],
            start=datetime(2024, 1, 2, 0, 0, tzinfo=timezone.utc),
            end=datetime(2024, 1, 4, 23, 59, tzinfo=timezone.utc),
        )
        assert len(result) == 3
        assert result[("AAPL", "close")].tolist() == [100.5, 101.5, 102.5]

        # Second call is an idempotent read-only hit
        calls_before = fake_provider.fetch.call_count
        repeat = fetcher.get_data(
            AssetType.EQUITY_US,
            "yahoo",
            Resolution.ONE_DAY,
            ["AAPL"],
            start=datetime(2024, 1, 2, 0, 0, tzinfo=timezone.utc),
            end=datetime(2024, 1, 4, 23, 59, tzinfo=timezone.utc),
        )
        assert fake_provider.fetch.call_count == calls_before
        pd.testing.assert_frame_equal(result, repeat)

        # inspect_library and build_coverage_report both work on the backend
        overview = inspect_library(
            fetcher._storage, "equities-1d-yahoo", Resolution.ONE_DAY
        )
        assert overview.symbol_count == 1
        assert overview.total_rows == 3
        assert overview.symbols[0].size_bytes > 0

        report = build_coverage_report(
            fetcher._storage,
            "equities-1d-yahoo",
            date(2024, 1, 2),
            date(2024, 1, 4),
        )
        assert report.totals.observed_sessions == 3
        assert report.totals.missing_sessions == 0

    def test_options_fetcher_backfill_and_read_chain_on_parquet(
        self, tmp_path: Path
    ) -> None:
        config = ClientConfig.from_parquet(
            tmp_path / "parquet",
            lock=LockConfig(lock_dir=str(tmp_path / "locks")),
        )
        fetcher = OptionsDataFetcher(config)

        as_of = date(2024, 1, 2)
        idx = pd.MultiIndex.from_tuples(
            [(pd.Timestamp("2024-01-02", tz="UTC"), "AAPL240119C00180000")],
            names=CHAIN_INDEX_NAMES,
        )
        row = {
            "root": "AAPL",
            "osi_root": "AAPL",
            "expiry": "2024-01-19",
            "right": "C",
            "expiration_type": "monthly",
            "currency": "USD",
            "strike": 180.0,
            "multiplier": float("nan"),
            "is_standard_contract": True,
            "open": 5.0,
            "high": 5.5,
            "low": 4.8,
            "last": 5.2,
            "bid": 5.1,
            "ask": 5.3,
            "bid_size": 10.0,
            "ask_size": 12.0,
            "volume": 100.0,
            "open_interest": 500.0,
            "implied_volatility": 0.25,
            "midpoint": 5.2,
            "theoretical": 5.2,
            "delta": 0.55,
            "gamma": 0.04,
            "theta": -0.05,
            "vega": 0.12,
            "rho": 0.03,
            "bid_timestamp_raw": "2024-01-02 15:59:59",
            "ask_timestamp_raw": "2024-01-02 15:59:59",
            "tradetime": "2024-01-02",
            "bid_timestamp_utc": pd.NaT,
            "ask_timestamp_utc": pd.NaT,
            "has_zero_bid": False,
            "has_zero_ask": False,
            "has_crossed_quote": False,
            "has_unresolved_quote_time": True,
            "has_non_session_label": False,
        }
        chain_df = pd.DataFrame([row], index=idx)[list(CHAIN_COLUMNS)]
        chain_df["bid_timestamp_utc"] = pd.to_datetime(
            chain_df["bid_timestamp_utc"], utc=True
        )
        chain_df["ask_timestamp_utc"] = pd.to_datetime(
            chain_df["ask_timestamp_utc"], utc=True
        )
        fetch_report = ChainFetchReport(
            root="AAPL",
            start=as_of,
            end=as_of,
            scope="root",
            selected_contracts=None,
            reference_contract_count=1,
            extraction_complete=True,
            requests_used=2,
            retrieved_at=datetime(2024, 1, 3, 12, 0, tzinfo=timezone.utc),
            reason=None,
        )
        chain_df.attrs[CHAIN_REPORT_ATTR] = fetch_report.model_dump(mode="json")

        fake_chain_provider = MagicMock()
        fake_chain_provider.fetch_history.return_value = chain_df
        fetcher._provider = fake_chain_provider

        manifest = fetcher.backfill("AAPL", as_of, as_of)
        assert manifest.root == "AAPL"
        assert manifest.first_observation == as_of

        # Read back from a brand-new read-only OptionsDataFetcher instance
        reader = OptionsDataFetcher(config)
        chain_result = reader.read_chain("AAPL", as_of)
        assert len(chain_result.data) == 1
        assert chain_result.reason is None
        assert chain_result.manifest is not None
        assert chain_result.manifest.root == "AAPL"

    def test_manifest_runner_status_on_parquet(self, tmp_path: Path) -> None:
        parquet_dir = tmp_path / "parquet"
        storage = ParquetStorage(parquet_dir)
        idx = pd.date_range("2024-01-01", periods=5, freq="1D", tz="UTC")
        df = pd.DataFrame(
            {
                "open": [100.0] * 5,
                "high": [101.0] * 5,
                "low": [99.0] * 5,
                "close": [100.5] * 5,
                "volume": [1000.0] * 5,
            },
            index=idx,
        )
        storage.write("crypto-1d-binance", "BTCUSDT", df)

        manifest_file = tmp_path / "manifest.yaml"
        manifest_file.write_text(
            "version: 1\n"
            "id: parquet-status-test\n"
            "libraries:\n"
            "  crypto-1d-binance:\n"
            "    asset_type: crypto\n"
            "    provider: binance\n"
            "    resolution: 1d\n"
            "    start: '2024-01-01'\n"
            "    end: '2024-01-05'\n"
            "    symbols: [BTCUSDT]\n",
            encoding="utf-8",
        )
        manifest = load_manifest(manifest_file)
        config = ClientConfig.from_parquet(
            parquet_dir,
            providers={"binance": BinanceConfig()},
        )
        runner = ManifestRunner(config)
        report = runner.status(manifest)
        assert report.results[0].action == "skip"
        assert report.results[0].status == "planned"
