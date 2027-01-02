"""Parametrized StorageBackend conformance suite.

Runs identical behavioral assertions against every local StorageBackend:
``ParquetStorage``, ``MemoryStorage``, and (when ``arcticdb`` is installed)
``ArcticStorage.from_lmdb`` and ``ArcticStorage.from_memory``.
"""

from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from fin3.exceptions import SnapshotVersionChangedError
from fin3.metadata.asset_profile import MetadataStore
from fin3.options_schemas import (
    CHAIN_CONVENTIONS,
    ChainCoverageManifest,
    ChainDateCoverage,
    decode_stored_chain_frame,
    empty_chain_frame,
)
from fin3.schemas import empty_ohlcv
from fin3.storage.base import StorageBackend
from fin3.storage.memory import MemoryStorage
from fin3.storage.parquet import ParquetStorage
from fin3.utils.date_utils import ensure_utc
from tests.conftest import make_ohlcv

_HAS_ARCTICDB = importlib.util.find_spec("arcticdb") is not None
_BACKENDS = ["parquet", "memory"]
if _HAS_ARCTICDB:
    _BACKENDS.extend(["lmdb", "arctic_memory"])


@pytest.fixture(params=_BACKENDS)
def backend(request: pytest.FixtureRequest, tmp_path: Path) -> StorageBackend:
    """Return a fresh StorageBackend instance for each supported engine."""
    kind = request.param
    if kind == "parquet":
        return ParquetStorage(tmp_path / "parquet")
    if kind == "memory":
        return MemoryStorage()
    from fin3.storage.arctic import ArcticStorage

    if kind == "lmdb":
        return ArcticStorage.from_lmdb(str(tmp_path / "lmdb"))
    return ArcticStorage.from_memory()


class TestStorageBackendConformance:
    """Contract invariants every StorageBackend implementation must satisfy."""

    def test_satisfies_storage_backend_protocol(self, backend: StorageBackend) -> None:
        assert isinstance(backend, StorageBackend)

    def test_ohlcv_write_and_read_round_trip(self, backend: StorageBackend) -> None:
        df = make_ohlcv("2024-01-02 09:30", periods=10, freq="1min")
        backend.write("test-lib", "AAPL", df)
        result = backend.read("test-lib", "AAPL")
        assert result is not None
        pd.testing.assert_frame_equal(result, df, check_exact=True, check_freq=False)

    def test_empty_ohlcv_round_trip(self, backend: StorageBackend) -> None:
        df = empty_ohlcv()
        backend.write("test-lib", "EMPTY", df)
        result = backend.read("test-lib", "EMPTY")
        assert result is not None
        assert result.empty
        assert list(result.columns) == list(df.columns)
        assert isinstance(result.index, pd.DatetimeIndex)

    def test_read_with_metadata_round_trips_data_and_dict(
        self, backend: StorageBackend
    ) -> None:
        df = make_ohlcv("2024-01-02 09:30", periods=5, freq="1min")
        meta = {"provider": "yahoo", "symbol": "AAPL", "count": 5}
        backend.write("test-lib", "AAPL", df, metadata=meta)

        pair = backend.read_with_metadata("test-lib", "AAPL")
        assert pair is not None
        loaded_df, loaded_meta = pair
        pd.testing.assert_frame_equal(loaded_df, df, check_exact=True, check_freq=False)
        assert loaded_meta == meta

    def test_read_with_metadata_none_when_metadata_omitted(
        self, backend: StorageBackend
    ) -> None:
        df = make_ohlcv("2024-01-02 09:30", periods=3, freq="1min")
        backend.write("test-lib", "AAPL", df)
        pair = backend.read_with_metadata("test-lib", "AAPL")
        assert pair is not None
        _, loaded_meta = pair
        assert loaded_meta is None

    def test_read_metadata_and_snapshot_round_trip(
        self, backend: StorageBackend
    ) -> None:
        df = make_ohlcv("2024-01-02 09:30", periods=5, freq="1min")
        meta = {"provider": "yahoo", "count": 5}
        backend.write("test-lib", "AAPL", df, metadata=meta)

        meta_entry = backend.read_metadata("test-lib", "AAPL")
        assert meta_entry is not None
        assert meta_entry.metadata == meta
        assert isinstance(meta_entry.version, int)

        snapshot = backend.read_snapshot("test-lib", "AAPL")
        assert snapshot is not None
        assert snapshot.metadata == meta
        assert snapshot.version == meta_entry.version
        pd.testing.assert_frame_equal(
            snapshot.data, df, check_exact=True, check_freq=False
        )

        # Existing read_with_metadata contract remains unchanged.
        pair = backend.read_with_metadata("test-lib", "AAPL")
        assert pair is not None
        pd.testing.assert_frame_equal(
            pair[0], df, check_exact=True, check_freq=False
        )
        assert pair[1] == meta

    def test_snapshot_version_change_is_rejected(
        self, backend: StorageBackend
    ) -> None:
        first = make_ohlcv("2024-01-02 09:30", periods=3, freq="1min")
        second = make_ohlcv(
            "2024-01-02 09:30", periods=3, freq="1min", base_price=200.0
        )
        backend.write("test-lib", "AAPL", first, metadata={"revision": 1})
        first_meta = backend.read_metadata("test-lib", "AAPL")
        assert first_meta is not None
        backend.write("test-lib", "AAPL", second, metadata={"revision": 2})
        second_meta = backend.read_metadata("test-lib", "AAPL")
        assert second_meta is not None
        assert second_meta.version > first_meta.version

        with pytest.raises(SnapshotVersionChangedError) as meta_exc:
            backend.read_metadata("test-lib", "AAPL", version=first_meta.version)
        assert meta_exc.value.expected_version == first_meta.version
        assert meta_exc.value.actual_version == second_meta.version

        with pytest.raises(SnapshotVersionChangedError):
            backend.read_snapshot("test-lib", "AAPL", version=first_meta.version)

        pinned = backend.read_snapshot(
            "test-lib", "AAPL", version=second_meta.version
        )
        assert pinned is not None
        assert pinned.version == second_meta.version
        assert pinned.metadata == {"revision": 2}
        pd.testing.assert_frame_equal(
            pinned.data, second, check_exact=True, check_freq=False
        )

    def test_read_metadata_and_snapshot_absent_return_none(
        self, backend: StorageBackend
    ) -> None:
        assert backend.read_metadata("ghost-lib", "AAPL") is None
        assert backend.read_snapshot("ghost-lib", "AAPL") is None

    def test_options_chain_frame_and_manifest_round_trip(
        self, backend: StorageBackend
    ) -> None:
        frame = empty_chain_frame()
        manifest = ChainCoverageManifest(
            schema_version=1,
            provider="eodhd_options",
            root="AAPL",
            first_observation=None,
            last_observation=None,
            days=(
                ChainDateCoverage(
                    as_of=datetime(2024, 1, 2, tzinfo=timezone.utc).date(),
                    contract_count=0,
                    scope="root",
                    selected_contracts=None,
                    reference_contract_count=0,
                    extraction_complete=True,
                    reason="source_returned_no_contracts",
                ),
            ),
            retrieved_at=datetime(2024, 1, 3, 12, 0, tzinfo=timezone.utc),
            requests_used=1,
            conventions=CHAIN_CONVENTIONS,
        )
        backend.write(
            "options-eod-eodhd",
            "AAPL",
            frame,
            metadata=manifest.model_dump(mode="json"),
        )
        pair = backend.read_with_metadata("options-eod-eodhd", "AAPL")
        assert pair is not None
        loaded_df, loaded_meta = pair
        decoded = decode_stored_chain_frame(loaded_df)
        assert decoded.empty
        assert list(decoded.columns) == list(frame.columns)
        assert tuple(decoded.index.names) == ("as_of", "contract")
        assert loaded_meta == manifest.model_dump(mode="json")

    def test_metadata_store_range_index_round_trip(
        self, backend: StorageBackend
    ) -> None:
        store = MetadataStore(backend)
        ipo = datetime(2015, 6, 1, tzinfo=timezone.utc)
        store.set_lifecycle_bounds("AAPL", ipo_date=ipo, delist_date=None)

        bounds = store.get_lifecycle_bounds("AAPL")
        assert bounds is not None
        assert ensure_utc(pd.Timestamp(bounds["ipo_date"]).to_pydatetime()) == ipo
        assert bounds["delist_date"] is None or pd.isna(bounds["delist_date"])
        assert bounds["discovered_at"] is not None

        store.invalidate("AAPL")
        assert store.get_lifecycle_bounds("AAPL") is None

    def test_date_range_closed_and_half_open_bounds(
        self, backend: StorageBackend
    ) -> None:
        df = make_ohlcv("2024-01-02 09:30", periods=30, freq="1min")
        backend.write("test-lib", "AAPL", df)

        start = datetime(2024, 1, 2, 9, 35, tzinfo=timezone.utc)
        end = datetime(2024, 1, 2, 9, 44, tzinfo=timezone.utc)

        closed = backend.read("test-lib", "AAPL", date_range=(start, end))
        assert closed is not None
        assert len(closed) == 10
        assert closed.index[0] == pd.Timestamp(start)
        assert closed.index[-1] == pd.Timestamp(end)

        open_end = backend.read("test-lib", "AAPL", date_range=(start, None))
        assert open_end is not None
        assert len(open_end) == 25
        assert open_end.index[0] == pd.Timestamp(start)
        assert open_end.index[-1] == df.index[-1]

        open_start = backend.read("test-lib", "AAPL", date_range=(None, end))
        assert open_start is not None
        assert len(open_start) == 15
        assert open_start.index[0] == df.index[0]
        assert open_start.index[-1] == pd.Timestamp(end)

    def test_columns_projection_preserves_index(
        self, backend: StorageBackend
    ) -> None:
        df = make_ohlcv("2024-01-02 09:30", periods=5, freq="1min")
        backend.write("test-lib", "AAPL", df)

        projected = backend.read("test-lib", "AAPL", columns=["volume", "close"])
        assert projected is not None
        assert set(projected.columns) == {"volume", "close"}
        pd.testing.assert_frame_equal(
            projected[["volume", "close"]],
            df[["volume", "close"]],
            check_exact=True,
            check_freq=False,
        )

    def test_update_replaces_interior_range_and_preserves_neighbors(
        self, backend: StorageBackend
    ) -> None:
        df = make_ohlcv("2024-01-02 09:30", periods=10, freq="1min")
        backend.write("test-lib", "AAPL", df)

        patch = make_ohlcv("2024-01-02 09:33", periods=3, freq="1min", base_price=500.0)
        start = patch.index[0].to_pydatetime()
        end = patch.index[-1].to_pydatetime()
        backend.update("test-lib", "AAPL", patch, date_range=(start, end))

        result = backend.read("test-lib", "AAPL")
        assert result is not None
        assert len(result) == 10
        pd.testing.assert_frame_equal(
            result.iloc[:3], df.iloc[:3], check_exact=True, check_freq=False
        )
        pd.testing.assert_frame_equal(
            result.iloc[3:6], patch, check_exact=True, check_freq=False
        )
        pd.testing.assert_frame_equal(
            result.iloc[6:], df.iloc[6:], check_exact=True, check_freq=False
        )

    def test_update_extends_with_later_range(self, backend: StorageBackend) -> None:
        day1 = make_ohlcv("2024-01-02 09:30", periods=5, freq="1min", base_price=100.0)
        day2 = make_ohlcv("2024-01-03 09:30", periods=5, freq="1min", base_price=110.0)
        backend.write("test-lib", "AAPL", day1)
        backend.update(
            "test-lib",
            "AAPL",
            day2,
            date_range=(day2.index[0].to_pydatetime(), day2.index[-1].to_pydatetime()),
            metadata={"extended": True},
        )

        pair = backend.read_with_metadata("test-lib", "AAPL")
        assert pair is not None
        loaded, meta = pair
        expected = pd.concat([day1, day2])
        pd.testing.assert_frame_equal(loaded, expected, check_exact=True, check_freq=False)
        assert meta == {"extended": True}

    def test_special_symbol_names_round_trip(self, backend: StorageBackend) -> None:
        df = make_ohlcv("2024-01-02 09:30", periods=3, freq="1min")
        symbols = ["AAPL", "BRK.B", "BTC-USD", "BTC/USD", "^VIX", "__meta__AAPL"]
        for sym in symbols:
            backend.write("test-lib", sym, df)

        listed = backend.list_symbols("test-lib")
        assert sorted(listed) == sorted(symbols)
        for sym in symbols:
            assert backend.has_symbol("test-lib", sym) is True
            loaded = backend.read("test-lib", sym)
            assert loaded is not None
            assert len(loaded) == 3

    def test_reads_on_absent_library_are_strictly_read_only(
        self, backend: StorageBackend
    ) -> None:
        lib = "ghost-lib"
        assert backend.has_library(lib) is False
        assert backend.has_symbol(lib, "AAPL") is False
        assert backend.list_symbols(lib) == []
        assert backend.read(lib, "AAPL") is None
        assert backend.read_with_metadata(lib, "AAPL") is None
        assert backend.read_metadata(lib, "AAPL") is None
        assert backend.read_snapshot(lib, "AAPL") is None
        assert backend.get_symbol_size(lib, "AAPL") == 0
        assert backend.get_library_size(lib) == 0
        assert backend.get_segment_count(lib, "AAPL") == 0
        assert backend.is_symbol_fragmented(lib, "AAPL") is False
        assert backend.has_library(lib) is False

    def test_ensure_library_delete_symbol_sizes_and_locking(
        self, backend: StorageBackend
    ) -> None:
        backend.ensure_library("empty-lib")
        assert backend.has_library("empty-lib") is True
        assert backend.list_symbols("empty-lib") == []

        df = make_ohlcv("2024-01-02 09:30", periods=20, freq="1min")
        with backend.lock_symbol("test-lib", "AAPL"):
            backend.write("test-lib", "AAPL", df)

        assert backend.get_symbol_size("test-lib", "AAPL") > 0
        assert backend.get_library_size("test-lib") >= backend.get_symbol_size(
            "test-lib", "AAPL"
        )
        assert backend.get_segment_count("test-lib", "AAPL") >= 1
        backend.defragment_symbol("test-lib", "AAPL")

        backend.delete_symbol("test-lib", "AAPL")
        assert backend.has_symbol("test-lib", "AAPL") is False
        assert backend.read("test-lib", "AAPL") is None
