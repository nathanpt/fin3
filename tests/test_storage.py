"""Tests for ArcticStorage."""

import urllib.error
import urllib.request
import warnings
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pandas as pd
import pytest

from fin3.config.settings import ClientConfig, LockConfig, MinioConfig
from fin3.exceptions import ConfigurationError, StorageError
from fin3.storage.arctic import ArcticStorage, _S3_LIB_NAME, _suppress_blockmanager_warning
from tests.conftest import make_ohlcv
from tests.test_defrag import fragment_symbol_with_updates


@pytest.fixture(params=["lmdb", "memory"])
def storage(request: pytest.FixtureRequest, lmdb_path: str) -> ArcticStorage:
    """Run this module against both real local backends.

    Overrides the shared conftest fixture for this module only: every
    ``storage``-consuming test here executes once against LMDB and once
    against the ``mem://`` adapter.
    """
    if request.param == "lmdb":
        return ArcticStorage.from_lmdb(lmdb_path)
    return ArcticStorage.from_memory()


class TestArcticStorage:
    def test_write_and_read(self, storage: ArcticStorage) -> None:
        df = make_ohlcv("2024-01-02 09:30", periods=10, freq="1min")
        storage.write("test-lib", "AAPL", df)
        result = storage.read("test-lib", "AAPL")
        assert result is not None
        assert len(result) == 10
        # MinIO-twin standard: the whole frame round-trips exactly.
        pd.testing.assert_frame_equal(result, df, check_exact=True, check_freq=False)

    def test_read_nonexistent_symbol_returns_none(self, storage: ArcticStorage) -> None:
        result = storage.read("test-lib", "NONEXISTENT")
        assert result is None

    def test_update_overwrites_range(self, storage: ArcticStorage) -> None:
        df = make_ohlcv("2024-01-02 09:30", periods=10, freq="1min")
        storage.write("test-lib", "AAPL", df)

        updated = make_ohlcv(
            "2024-01-02 09:30", periods=3, freq="1min", base_price=200.0
        )
        start = updated.index[0].to_pydatetime()
        end = updated.index[-1].to_pydatetime()
        storage.update("test-lib", "AAPL", updated, date_range=(start, end))

        result = storage.read("test-lib", "AAPL")
        assert result is not None
        # Length preserved: exactly the rows inside date_range are replaced.
        assert len(result) == 10
        # Updated rows carry the new values (exact, not merely different)...
        pd.testing.assert_frame_equal(
            result.iloc[0:3], updated, check_exact=True, check_freq=False
        )
        # ...and untouched rows keep their exact original values.
        pd.testing.assert_frame_equal(
            result.iloc[3:], df.iloc[3:], check_exact=True, check_freq=False
        )

    def test_list_symbols(self, storage: ArcticStorage) -> None:
        df = make_ohlcv("2024-01-02 09:30", periods=5, freq="1min")
        storage.write("test-lib", "AAPL", df)
        storage.write("test-lib", "TSLA", df)
        symbols = storage.list_symbols("test-lib")
        assert set(symbols) == {"AAPL", "TSLA"}

    def test_has_symbol(self, storage: ArcticStorage) -> None:
        df = make_ohlcv("2024-01-02 09:30", periods=5, freq="1min")
        storage.write("test-lib", "AAPL", df)
        assert storage.has_symbol("test-lib", "AAPL") is True
        assert storage.has_symbol("test-lib", "TSLA") is False

    def test_read_with_date_range(self, storage: ArcticStorage) -> None:
        df = make_ohlcv("2024-01-02 09:30", periods=100, freq="1min")
        storage.write("test-lib", "AAPL", df)

        start = datetime(2024, 1, 2, 9, 35, tzinfo=timezone.utc)
        end = datetime(2024, 1, 2, 9, 44, tzinfo=timezone.utc)

        # Closed range: both bounds inclusive, pinned to exact timestamps.
        result = storage.read("test-lib", "AAPL", date_range=(start, end))
        assert result is not None
        assert len(result) == 10
        assert result.index[0] == pd.Timestamp("2024-01-02 09:35", tz=timezone.utc)
        assert result.index[-1] == pd.Timestamp("2024-01-02 09:44", tz=timezone.utc)

        # Half-open: start pinned, end unbounded runs to the last stored row.
        result = storage.read("test-lib", "AAPL", date_range=(start, None))
        assert result is not None
        assert len(result) == 95
        assert result.index[0] == pd.Timestamp("2024-01-02 09:35", tz=timezone.utc)
        assert result.index[-1] == df.index[-1]

        # Half-open: start unbounded runs from the first stored row.
        result = storage.read("test-lib", "AAPL", date_range=(None, end))
        assert result is not None
        assert len(result) == 15
        assert result.index[0] == df.index[0]
        assert result.index[-1] == pd.Timestamp("2024-01-02 09:44", tz=timezone.utc)

    def test_write_metadata(self, storage: ArcticStorage) -> None:
        df = make_ohlcv("2024-01-02 09:30", periods=5, freq="1min")
        meta = {"test_key": "test_value"}
        storage.write("test-lib", "AAPL", df, metadata=meta)

        lib = storage.arctic["test-lib"]
        item = lib.read("AAPL")
        assert item.metadata == meta

    def test_read_metadata_does_not_load_symbol_data(
        self, storage: ArcticStorage, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        df = make_ohlcv("2024-01-02 09:30", periods=5, freq="1min")
        meta = {"test_key": "test_value"}
        storage.write("test-lib", "AAPL", df, metadata=meta)
        cached_lib = storage._library_cache["test-lib"]

        def forbidden_read(*args: object, **kwargs: object) -> object:
            raise AssertionError("read_metadata must not load symbol data")

        monkeypatch.setattr(cached_lib, "read", forbidden_read)
        entry = storage.read_metadata("test-lib", "AAPL")
        assert entry is not None
        assert entry.metadata == meta
        assert isinstance(entry.version, int)


class TestArcticStorageEdgeCases:
    def test_arctic_property_empty_raises(self, minio_config: MinioConfig) -> None:
        """The documented test-backdoor property raises before any connection.

        The plain constructor performs no I/O, so a fresh instance has no
        cached Arctic yet — no private-state poking required.
        """
        storage = ArcticStorage(minio_config)
        with pytest.raises(StorageError, match="No Arctic instances"):
            _ = storage.arctic

    def test_read_nonexistent_library_returns_none(self, storage: ArcticStorage) -> None:
        result = storage.read("brand-new-lib", "NOEXIST")
        assert result is None

    def test_write_and_update_cycle(self, storage: ArcticStorage) -> None:
        df = make_ohlcv("2024-01-02 09:30", periods=10, freq="1min")
        storage.write("cycle-lib", "AAPL", df)

        update = make_ohlcv("2024-01-02 09:35", periods=3, freq="1min", base_price=200.0)
        start = update.index[0].to_pydatetime()
        end = update.index[-1].to_pydatetime()
        storage.update("cycle-lib", "AAPL", update, date_range=(start, end))

        result = storage.read("cycle-lib", "AAPL")
        assert result is not None
        assert len(result) == 10
        # First 5 rows unchanged, rows 5-7 updated
        assert result.iloc[0]["close"] == pytest.approx(100.2)
        assert result.iloc[5]["close"] == pytest.approx(200.2)

    def test_update_nonexistent_symbol_raises(self, storage: ArcticStorage) -> None:
        """update() on a symbol that was never written raises StorageError.

        ArcticDB refuses with 'Cannot update non-existent symbol'; the wrapper
        must surface that instead of silently creating the symbol.
        """
        df = make_ohlcv("2024-01-02 09:30", periods=3)
        start = df.index[0].to_pydatetime()
        end = df.index[-1].to_pydatetime()

        with pytest.raises(StorageError, match="Failed to update test-lib/GHOST"):
            storage.update("test-lib", "GHOST", df, date_range=(start, end))

        # ...and it must not have been silently created by the failed update.
        assert storage.list_symbols("test-lib") == []


class TestReadColumnSelection:
    """read(columns=[...]) returns only the requested columns, index always intact."""

    def test_read_columns_returns_only_close_with_intact_index(
        self, storage: ArcticStorage
    ) -> None:
        df = make_ohlcv("2024-01-02 09:30", periods=10)
        storage.write("cols-lib", "AAPL", df)

        result = storage.read("cols-lib", "AAPL", columns=["close"])
        assert result is not None
        # Exactly the close column; the UTC index is always returned regardless.
        assert list(result.columns) == ["close"]
        assert result.index.tz is not None
        assert result.index.equals(df.index)
        pd.testing.assert_series_equal(
            result["close"], df["close"], check_exact=True, check_freq=False
        )


class TestDynamicSchema:
    """Libraries are created with LibraryOptions(dynamic_schema=True), so
    symbols with different schemas can coexist without corrupting each other."""

    def test_symbols_with_different_schemas_coexist(self, storage: ArcticStorage) -> None:
        base = make_ohlcv("2024-01-02 09:30", periods=5)
        storage.write("schema-lib", "AAPL", base)

        extended = make_ohlcv("2024-01-02 09:30", periods=4)
        extended["vwap"] = extended["close"] * 1.01
        storage.write("schema-lib", "MSFT", extended)

        # The first symbol still reads back exactly its 5 written columns.
        aapl = storage.read("schema-lib", "AAPL")
        assert aapl is not None
        assert list(aapl.columns) == ["open", "high", "low", "close", "volume"]
        pd.testing.assert_frame_equal(aapl, base, check_exact=True, check_freq=False)

        # The second symbol reads back with its extra column.
        msft = storage.read("schema-lib", "MSFT")
        assert msft is not None
        assert list(msft.columns) == ["open", "high", "low", "close", "volume", "vwap"]
        pd.testing.assert_frame_equal(msft, extended, check_exact=True, check_freq=False)


class TestWarningSuppression:
    """The BlockManagerUnconsolidated deprecation is suppressed on reads.

    A module-level global filter proved fragile (arcticdb and other libs
    re-prepend filters at import, landing ahead of ours and winning). The
    suppression is now scoped to arcticdb read calls via a context manager.
    """

    def test_context_manager_suppresses_target_only(self) -> None:
        """_suppress_blockmanager_warning hides the target message, lets others through."""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with _suppress_blockmanager_warning():
                warnings.warn(
                    "Passing a BlockManagerUnconsolidated to DataFrame is deprecated",
                    DeprecationWarning,
                )
                warnings.warn("some unrelated deprecation", DeprecationWarning)
        msgs = [str(w.message) for w in caught]
        assert any("some unrelated deprecation" in m for m in msgs)
        assert not any("BlockManagerUnconsolidated" in m for m in msgs)

    def test_context_manager_is_scoped(self) -> None:
        """After the context exits, the target warning is visible again."""
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with _suppress_blockmanager_warning():
                pass
            warnings.warn(
                "Passing a BlockManagerUnconsolidated to DataFrame is deprecated",
                DeprecationWarning,
            )
        assert any(
            "BlockManagerUnconsolidated" in str(w.message) for w in caught
        )

    def test_read_does_not_emit_blockmanager_warning(
        self, storage: ArcticStorage
    ) -> None:
        """A real arcticdb read through ArcticStorage.read suppresses the warning.

        Reproduces the original bug: arcticdb installs a global
        'always | DeprecationWarning' filter that overrides any module-level
        ignore filter. We intercept showwarning (without touching filters) to
        detect whether the warning actually reaches display during a read.
        """
        df = make_ohlcv("2024-01-02 09:30", periods=5, freq="1min")
        storage.write("warn-lib", "AAPL", df)

        real = warnings.showwarning
        hits: list[str] = []

        def _hook(*args: object, **kwargs: object) -> None:
            hits.append(str(args[0]))

        warnings.showwarning = _hook
        try:
            result = storage.read("warn-lib", "AAPL")
        finally:
            warnings.showwarning = real

        assert result is not None
        assert not any("BlockManagerUnconsolidated" in h for h in hits)


class TestSymbolLocking:
    """Per-(library, symbol) advisory locking around mutating operations."""

    def test_lock_symbol_is_noop_when_locking_disabled(self, tmp_path) -> None:
        """With LockConfig(enabled=False), lock_symbol is usable as a context
        manager around mutations but never creates a lock file on disk."""
        lock_dir = tmp_path / "locks"
        storage = ArcticStorage.from_lmdb(
            str(tmp_path / "lmdb"),
            lock=LockConfig(enabled=False, lock_dir=str(lock_dir)),
        )

        df = make_ohlcv("2024-01-02 09:30", periods=5, freq="1min")
        with storage.lock_symbol("test-lib", "AAPL"):
            storage.write("test-lib", "AAPL", df)

        assert storage.has_symbol("test-lib", "AAPL")
        assert not any(lock_dir.glob("*.lock"))

    def test_delete_symbol_acquires_lock(self, tmp_path, monkeypatch) -> None:
        storage = ArcticStorage.from_lmdb(
            str(tmp_path / "lmdb"),
            lock=LockConfig(enabled=True, lock_dir=str(tmp_path / "locks")),
        )
        df = make_ohlcv("2024-01-02 09:30", periods=5, freq="1min")
        storage.write("test-lib", "AAPL", df)

        # Wrap the real lock_symbol so the call is recorded and still performed.
        spy = MagicMock(wraps=storage.lock_symbol)
        monkeypatch.setattr(storage, "lock_symbol", spy)

        storage.delete_symbol("test-lib", "AAPL")

        spy.assert_called_once_with("test-lib", "AAPL")
        assert not storage.has_symbol("test-lib", "AAPL")

    def test_defragment_symbol_acquires_lock(self, tmp_path, monkeypatch) -> None:
        storage = ArcticStorage.from_lmdb(
            str(tmp_path / "lmdb"),
            lock=LockConfig(enabled=True, lock_dir=str(tmp_path / "locks")),
        )
        storage.write(
            "test-lib", "AAPL", make_ohlcv("2024-01-02 09:30", periods=10, freq="1min")
        )

        # Wrap the real lock_symbol so the call is recorded and still performed.
        spy = MagicMock(wraps=storage.lock_symbol)
        monkeypatch.setattr(storage, "lock_symbol", spy)

        # Genuinely fragmented fixture, so the compaction actually mutates:
        # mutation-under-lock is the contract, not the early-return path.
        fragment_symbol_with_updates(
            storage, "test-lib", "AAPL", first_minute_of_day=9 * 60 + 40
        )
        segments_before = storage.get_segment_count("test-lib", "AAPL")
        assert storage.is_symbol_fragmented("test-lib", "AAPL") is True

        storage.defragment_symbol("test-lib", "AAPL", prune_previous_versions=True)

        spy.assert_called_once_with("test-lib", "AAPL")
        assert storage.get_segment_count("test-lib", "AAPL") < segments_before

    def test_lock_symbol_is_real_lock_when_enabled(self, tmp_path) -> None:
        """When locking is enabled, lock_symbol actually creates a lock file."""
        lock_dir = tmp_path / "locks"
        storage = ArcticStorage.from_lmdb(
            str(tmp_path / "lmdb"),
            lock=LockConfig(enabled=True, lock_dir=str(lock_dir)),
        )
        with storage.lock_symbol("test-lib", "AAPL"):
            pass
        # The lock file is left in place after release (see locking.py docs).
        assert any(lock_dir.glob("*.lock"))


class TestReadOnlyLibraryLookup:
    """Read-path operations must never create buckets or libraries.

    The manifest feature requires genuinely read-only inspection: reading an
    absent library returns the documented absent results and leaves storage
    untouched (previously ``read`` lazily created the library).
    """

    @pytest.mark.parametrize(
        ("op", "expected"),
        [
            (lambda s: s.read("ghost-lib", "AAPL"), None),
            (lambda s: s.list_symbols("ghost-lib"), []),
            (lambda s: s.has_symbol("ghost-lib", "AAPL"), False),
            (lambda s: s.get_symbol_size("ghost-lib", "AAPL"), 0),
            (lambda s: s.get_segment_count("ghost-lib", "AAPL"), 0),
            (lambda s: s.get_library_size("ghost-lib"), 0),
            (lambda s: s.is_symbol_fragmented("ghost-lib", "AAPL"), False),
            (lambda s: s.has_library("ghost-lib"), False),
        ],
    )
    def test_absent_library_results_without_creation(
        self, storage: ArcticStorage, op, expected
    ) -> None:
        assert op(storage) == expected
        # No library was silently created by the inspection.
        assert storage.arctic.list_libraries() == []

    def test_read_after_ensure_and_write_roundtrip(
        self, storage: ArcticStorage
    ) -> None:
        assert storage.has_library("real-lib") is False
        storage.ensure_library("real-lib")
        assert storage.has_library("real-lib") is True
        df = make_ohlcv("2024-01-02 09:30", periods=5, freq="1min")
        storage.write("real-lib", "AAPL", df)
        result = storage.read("real-lib", "AAPL")
        assert result is not None
        pd.testing.assert_frame_equal(result, df, check_exact=True, check_freq=False)


def _http_error(code: int) -> "urllib.error.HTTPError":
    return urllib.error.HTTPError(
        url="http://minio:9000/bucket", code=code, msg="x", hdrs=None, fp=None
    )


class TestSignedBucketBoundary:
    """MinIO probes: signed HEAD is the only inspection request; 404 is
    absence, everything else is an error — never bucket/library creation."""

    @pytest.fixture
    def minio_storage(self) -> ArcticStorage:
        return ArcticStorage(
            MinioConfig(
                endpoint="minio:9000",
                access_key="ak",
                secret_key="sk",
                bucket="",
            )
        )

    def test_absent_library_probe_records_head_only_and_creates_nothing(
        self, minio_storage: ArcticStorage, monkeypatch
    ) -> None:
        calls: list[str] = []

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(req, timeout=None):
            calls.append(req.get_method() + " " + req.full_url)
            if req.get_method() == "HEAD":
                raise _http_error(404)
            raise AssertionError(f"unexpected request during probe: {calls}")

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        assert minio_storage.has_library("some-lib") is False
        assert calls == ["HEAD http://minio:9000/some-lib"]

    def test_403_on_probe_is_error_not_absence(
        self, minio_storage: ArcticStorage, monkeypatch
    ) -> None:
        def fake_urlopen(req, timeout=None):
            raise _http_error(403)

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        with pytest.raises(StorageError, match="HTTP 403"):
            minio_storage.has_library("some-lib")

    def test_transport_failure_on_probe_is_error(
        self, minio_storage: ArcticStorage, monkeypatch
    ) -> None:
        def fake_urlopen(req, timeout=None):
            raise urllib.error.URLError("connection timed out")

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        with pytest.raises(StorageError, match="timed out"):
            minio_storage.has_library("some-lib")

    def test_present_bucket_and_library_is_found(
        self, minio_storage: ArcticStorage, monkeypatch
    ) -> None:
        """HEAD 2xx + listed library returns the handle without writes."""
        requests: list[str] = []

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class FakeArctic(MagicMock):
            def list_libraries(self):
                return [_S3_LIB_NAME]

        fake_arctic = FakeArctic()
        monkeypatch.setattr(
            minio_storage, "_get_arctic", lambda bucket: fake_arctic
        )

        def fake_urlopen(req, timeout=None):
            requests.append(req.get_method())
            return FakeResponse()

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        # Per-library-bucket mode: bucket "some-lib", Arctic library "main".
        lib = minio_storage._get_existing_library("some-lib")
        assert lib is fake_arctic[_S3_LIB_NAME]
        assert requests == ["HEAD"]
        # ...and the handle is cached for subsequent reads.
        assert minio_storage._get_existing_library("some-lib") is lib
        assert requests == ["HEAD"]

    def test_ensure_bucket_409_requires_head_confirmation(
        self, minio_storage: ArcticStorage, monkeypatch
    ) -> None:
        calls: list[str] = []

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(req, timeout=None):
            method = req.get_method()
            calls.append(method)
            if method == "PUT":
                raise _http_error(409)
            return FakeResponse()

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        minio_storage._ensure_bucket("b")
        assert calls == ["PUT", "HEAD"]

    def test_ensure_bucket_409_without_access_raises(
        self, minio_storage: ArcticStorage, monkeypatch
    ) -> None:
        def fake_urlopen(req, timeout=None):
            if req.get_method() == "PUT":
                raise _http_error(409)
            raise _http_error(404)

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        with pytest.raises(StorageError, match="not accessible"):
            minio_storage._ensure_bucket("b")

    def test_ensure_bucket_hard_failure_raises(
        self, minio_storage: ArcticStorage, monkeypatch
    ) -> None:
        def fake_urlopen(req, timeout=None):
            raise _http_error(500)

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        with pytest.raises(StorageError, match="HTTP 500"):
            minio_storage._ensure_bucket("b")

    def test_concurrent_duplicate_library_create_reopens(
        self, tmp_path, monkeypatch
    ) -> None:
        """A lost create_library race reopens when a re-list confirms existence."""
        storage = ArcticStorage.from_lmdb(str(tmp_path / "lmdb"))
        arctic = storage.arctic
        original_create = arctic.create_library

        def racing_create(name, **kwargs):
            # The concurrent creator wins: the library appears, then our
            # create call reports the duplicate.
            original_create(name, **kwargs)
            raise ValueError("Library already exists: race-lib")

        monkeypatch.setattr(arctic, "create_library", racing_create)
        storage._get_or_create_library("race-lib")
        assert storage.has_library("race-lib") is True

    def test_concurrent_duplicate_library_create_failure_propagates(
        self, tmp_path, monkeypatch
    ) -> None:
        storage = ArcticStorage.from_lmdb(str(tmp_path / "lmdb"))
        arctic = storage.arctic

        def failing_create(name, **kwargs):
            raise ValueError("Library already exists: race2-lib")

        monkeypatch.setattr(arctic, "create_library", failing_create)
        with pytest.raises(StorageError, match="Failed to create library"):
            storage._get_or_create_library("race2-lib")
        assert storage.has_library("race2-lib") is False


class TestInMemoryStorage:
    """The ``mem://`` backend: store/library isolation and opt-in locking."""

    def test_memory_stores_and_libraries_are_isolated(self) -> None:
        """Two from_memory() stores share nothing, even under identical
        library and symbol names; a write in one never surfaces in the other."""
        store = ArcticStorage.from_memory()
        df_a = make_ohlcv("2024-01-02 09:30", periods=5, freq="1min")
        df_b = make_ohlcv("2024-01-02 09:30", periods=7, freq="1min", base_price=50.0)
        meta_a = {"store": "first", "library": "lib-a"}
        meta_b = {"store": "first", "library": "lib-b"}
        store.write("lib-a", "AAPL", df_a, metadata=meta_a)
        store.write("lib-b", "AAPL", df_b, metadata=meta_b)

        # Same names, freshly constructed store: nothing is visible yet.
        twin = ArcticStorage.from_memory()
        assert twin.read_with_metadata("lib-a", "AAPL") is None
        assert twin.read_with_metadata("lib-b", "AAPL") is None
        assert twin.arctic.list_libraries() == []

        twin_df_a = make_ohlcv(
            "2024-01-02 09:30", periods=3, freq="1min", base_price=9.0
        )
        twin_meta_a = {"store": "twin", "library": "lib-a"}
        twin.write("lib-a", "AAPL", twin_df_a, metadata=twin_meta_a)

        # After the twin's write, all three pairs still match their inputs.
        first_a = store.read_with_metadata("lib-a", "AAPL")
        assert first_a is not None
        pd.testing.assert_frame_equal(
            first_a[0], df_a, check_exact=True, check_freq=False
        )
        assert first_a[1] == meta_a
        first_b = store.read_with_metadata("lib-b", "AAPL")
        assert first_b is not None
        pd.testing.assert_frame_equal(
            first_b[0], df_b, check_exact=True, check_freq=False
        )
        assert first_b[1] == meta_b
        twin_a = twin.read_with_metadata("lib-a", "AAPL")
        assert twin_a is not None
        pd.testing.assert_frame_equal(
            twin_a[0], twin_df_a, check_exact=True, check_freq=False
        )
        assert twin_a[1] == twin_meta_a

    @pytest.mark.parametrize(
        ("enabled", "expect_lock_file"),
        [
            pytest.param(None, False, id="lock_omitted"),
            pytest.param(False, False, id="lock_disabled"),
            pytest.param(True, True, id="lock_enabled"),
        ],
    )
    def test_memory_locking_is_opt_in(
        self, tmp_path, enabled: bool | None, expect_lock_file: bool
    ) -> None:
        """Locking stays off unless an enabled LockConfig is passed; an
        enabled config leaves its .lock file only in the supplied directory."""
        lock_dir = tmp_path / "locks"
        lock = (
            LockConfig(enabled=enabled, lock_dir=str(lock_dir))
            if enabled is not None
            else None
        )
        storage = ArcticStorage.from_memory(lock=lock)
        df = make_ohlcv("2024-01-02 09:30", periods=5, freq="1min")
        with storage.lock_symbol("test-lib", "AAPL"):
            storage.write("test-lib", "AAPL", df)

        result = storage.read("test-lib", "AAPL")
        assert result is not None
        pd.testing.assert_frame_equal(result, df, check_exact=True, check_freq=False)
        if expect_lock_file:
            assert any(lock_dir.glob("*.lock"))
        else:
            assert not any(lock_dir.glob("*.lock"))


class TestStorageFromConfig:
    """ArcticStorage.from_config dispatches cleanly across lmdb, mem, and minio."""

    def test_from_config_lmdb_roundtrip(self, tmp_path) -> None:
        lmdb_dir = tmp_path / "lmdb-store"
        config = ClientConfig.from_lmdb(lmdb_dir)
        storage = ArcticStorage.from_config(config)
        df = make_ohlcv("2024-01-02 09:30", periods=5, freq="1min")
        storage.write("equities-1m-yahoo", "AAPL", df)

        result = storage.read("equities-1m-yahoo", "AAPL")
        assert result is not None
        pd.testing.assert_frame_equal(result, df, check_exact=True, check_freq=False)

    def test_from_config_memory_roundtrip(self) -> None:
        config = ClientConfig.from_memory()
        storage = ArcticStorage.from_config(config)
        df = make_ohlcv("2024-01-02 09:30", periods=5, freq="1min")
        storage.write("equities-1m-yahoo", "MSFT", df)

        result = storage.read("equities-1m-yahoo", "MSFT")
        assert result is not None
        pd.testing.assert_frame_equal(result, df, check_exact=True, check_freq=False)

    def test_from_config_minio_uses_minio_and_lock(self, tmp_path) -> None:
        lock_dir = tmp_path / "locks"
        config = ClientConfig(
            minio=MinioConfig(
                endpoint="minio.local:9000",
                access_key="ak",
                secret_key="sk",
                secure=True,
                bucket="shared-bucket",
            ),
            lock=LockConfig(enabled=True, lock_dir=str(lock_dir)),
        )
        storage = ArcticStorage.from_config(config)
        assert storage._scheme == "s3s"
        assert storage._host == "minio.local"
        assert storage._port == "9000"
        assert storage._single_bucket == "shared-bucket"
        with storage.lock_symbol("test-lib", "AAPL"):
            pass
        assert any(lock_dir.glob("*.lock"))

    @pytest.mark.parametrize(
        ("storage_uri", "match"),
        [
            (None, "either 'minio' or 'storage_uri'"),
            ("lmdb://", "non-empty path"),
            ("s3://bucket", "Unsupported storage_uri"),
        ],
    )
    def test_from_config_rejects_unvalidated_invalid_configs(
        self, storage_uri: str | None, match: str
    ) -> None:
        bad_config = ClientConfig.model_construct(
            minio=None,
            storage_uri=storage_uri,
            providers={},
            lock=LockConfig(),
        )
        with pytest.raises(ConfigurationError, match=match):
            ArcticStorage.from_config(bad_config)
