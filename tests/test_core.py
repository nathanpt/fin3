"""End-to-end tests for MarketDataFetcher."""

import logging
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest
import structlog

from fin3.config.settings import (
    CboeConfig,
    ClientConfig,
    DatabentoConfig,
    FredConfig,
    LockConfig,
    MinioConfig,
)
from fin3.core import MarketDataFetcher
from fin3.exceptions import (
    ConfigurationError,
    CostLimitExceededError,
    DataValidationError,
    ProviderError,
)
from fin3.metadata.asset_profile import MetadataStore
from fin3.monitoring.tracker import ResourceTracker
from fin3.providers import ProviderRegistry
from fin3.schemas import OHLCV_COLUMNS, AssetType, Resolution, library_name
from fin3.storage.arctic import ArcticStorage
from tests.conftest import make_ohlcv


def _make_fetcher(storage: ArcticStorage) -> MarketDataFetcher:
    """Build a MarketDataFetcher without connecting to real MinIO or providers."""
    fetcher = MarketDataFetcher.__new__(MarketDataFetcher)
    fetcher._config = ClientConfig(
        minio=MinioConfig(endpoint="unused", access_key="t", secret_key="t"),
        providers={
            "databento": DatabentoConfig(api_key="test_key"),
            "cboe": CboeConfig(),
        },
    )
    fetcher._storage = storage
    fetcher._providers = ProviderRegistry.__new__(ProviderRegistry)
    fetcher._providers._providers = {}
    fetcher._providers._configs = {}
    fetcher._metadata = MetadataStore(storage)
    fetcher._monitor = False
    return fetcher


@pytest.fixture
def lmdb_storage(tmp_path: pytest.TempPathFactory) -> ArcticStorage:
    return ArcticStorage.from_lmdb(str(tmp_path / "e2e_lmdb"))


class TestMarketDataFetcherE2E:
    def test_get_data_empty_symbols_rejected(self, lmdb_storage: ArcticStorage) -> None:
        fetcher = _make_fetcher(lmdb_storage)

        with pytest.raises(ValueError, match="non-empty"):
            fetcher.get_data(
                asset_type=AssetType.CRYPTO,
                provider="databento",
                resolution=Resolution.ONE_HOUR,
                symbols=[],
                start=datetime(2024, 1, 1, tzinfo=timezone.utc),
                end=datetime(2024, 1, 2, tzinfo=timezone.utc),
            )

    def test_get_data_start_after_end_rejected(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        fetcher = _make_fetcher(lmdb_storage)

        with pytest.raises(ValueError, match="must be before"):
            fetcher.get_data(
                asset_type=AssetType.CRYPTO,
                provider="databento",
                resolution=Resolution.ONE_HOUR,
                symbols=["BTC-USD"],
                start=datetime(2024, 1, 2, tzinfo=timezone.utc),
                end=datetime(2024, 1, 1, tzinfo=timezone.utc),
            )

    @pytest.mark.parametrize(
        "bad",
        ["...", "???", "---", "   ", "@#$"],
    )
    def test_get_data_invalid_symbol_rejected(
        self, lmdb_storage: ArcticStorage, bad: str
    ) -> None:
        """Symbols with no alphanumeric chars are rejected up front."""
        fetcher = _make_fetcher(lmdb_storage)

        with pytest.raises(ValueError, match="invalid symbol"):
            fetcher.get_data(
                asset_type=AssetType.EQUITY_US,
                provider="databento",
                resolution=Resolution.ONE_DAY,
                symbols=[bad],
                start=datetime(2024, 1, 1, tzinfo=timezone.utc),
                end=datetime(2024, 1, 2, tzinfo=timezone.utc),
            )

    def test_get_data_valid_symbol_formats_accepted(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        """Realistic ticker formats pass the alphanumeric check (no ValueError).

        The fetcher registry is empty, so every valid symbol must fail with
        ConfigurationError (unknown provider) — failing with anything else,
        especially ValueError, means the symbol was wrongly rejected.
        """
        for sym in ["AAPL", "BRK.B", "BRK B", "BTC-USD", "ES.n.0", "123"]:
            with pytest.raises(ConfigurationError):
                _make_fetcher(lmdb_storage).get_data(
                    asset_type=AssetType.EQUITY_US,
                    provider="databento",
                    resolution=Resolution.ONE_DAY,
                    symbols=[sym],
                    start=datetime(2024, 1, 1, tzinfo=timezone.utc),
                    end=datetime(2024, 1, 2, tzinfo=timezone.utc),
                )

    def test_get_data_accepts_date_objects_with_tz_aware_metadata(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        """Regression: GitHub issue #7 — a tz-aware cached ipo_date crashed
        ``get_data`` called with ``datetime.date`` arguments
        (TypeError: can't compare datetime.datetime to datetime.date).

        Dates must normalize to aware UTC datetimes at the boundary so the
        IPO/delist clamp compares like with like."""
        fetcher = _make_fetcher(lmdb_storage)
        mock_provider = MagicMock()
        mock_provider.get_instrument_bounds = MagicMock(
            return_value={"ipo_date": None, "delist_date": None}
        )
        mock_provider.fetch.return_value = make_ohlcv(
            "2025-06-10", periods=8, freq="1D"
        )
        fetcher._providers._providers = {"databento": mock_provider}
        fetcher._metadata.set_lifecycle_bounds(
            "SHY", datetime(2025, 6, 10, tzinfo=timezone.utc), None
        )

        result = fetcher.get_data(
            AssetType.EQUITY_US,
            "databento",
            Resolution.ONE_DAY,
            ["SHY"],
            date(2025, 6, 9),
            date(2025, 6, 23),
        )
        assert not result.empty
        # The tz-aware cached IPO clamped the effective start: the first
        # gap fetch begins at 2025-06-10T00:00Z, not the raw date midnight
        # interpreted as something else.
        fetched_start = mock_provider.fetch.call_args.kwargs["start"]
        assert fetched_start == datetime(2025, 6, 10, tzinfo=timezone.utc)

    def test_get_data_normalizes_naive_datetimes_to_utc(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        """Naive datetimes are treated as UTC (same path as the docs'
        aligned UTC DatetimeIndex promise) instead of crashing against
        aware metadata values."""
        fetcher = _make_fetcher(lmdb_storage)
        mock_provider = MagicMock()
        mock_provider.get_instrument_bounds = MagicMock(
            return_value={
                "ipo_date": datetime(2020, 1, 1, tzinfo=timezone.utc),
                "delist_date": None,
            }
        )
        mock_provider.fetch.return_value = make_ohlcv(
            "2024-01-02", periods=24, freq="1h"
        )
        fetcher._providers._providers = {"databento": mock_provider}

        result = fetcher.get_data(
            AssetType.EQUITY_US,
            "databento",
            Resolution.ONE_DAY,
            ["AAPL"],
            datetime(2024, 1, 2),
            datetime(2024, 1, 3),
        )
        assert not result.empty
        fetched_start = mock_provider.fetch.call_args.kwargs["start"]
        assert fetched_start == datetime(2024, 1, 2, tzinfo=timezone.utc)

    def test_get_data_rejects_string_range(self, lmdb_storage: ArcticStorage) -> None:
        """ISO strings stay rejected (documented convention: date objects,
        not strings) — with a clear TypeError naming the argument."""
        fetcher = _make_fetcher(lmdb_storage)
        with pytest.raises(TypeError, match="start must be"):
            fetcher.get_data(
                AssetType.EQUITY_US,
                "databento",
                Resolution.ONE_DAY,
                ["AAPL"],
                "2025-06-09",
                "2025-06-23",
            )


class TestCostGate:
    """Tests for the max_cost pre-download cost check."""

    def test_get_data_raises_cost_limit_exceeded(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        fetcher = _make_fetcher(lmdb_storage)

        mock_provider = MagicMock()
        mock_provider.get_instrument_bounds = MagicMock(
            return_value={"ipo_date": None, "delist_date": None}
        )
        mock_provider.estimate_cost.return_value = 5.00
        fetcher._providers._providers = {"databento": mock_provider}

        with pytest.raises(CostLimitExceededError) as exc_info:
            fetcher.get_data(
                asset_type=AssetType.CRYPTO,
                provider="databento",
                resolution=Resolution.ONE_HOUR,
                symbols=["BTC-USD"],
                start=datetime(2024, 1, 1, tzinfo=timezone.utc),
                end=datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
                max_cost=1.00,
            )

        assert exc_info.value.estimated_cost == 5.00
        assert exc_info.value.max_cost == 1.00
        # estimate_cost should have been called during the cost check pass
        mock_provider.estimate_cost.assert_called()

    def test_get_data_proceeds_under_cost_limit(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        fetcher = _make_fetcher(lmdb_storage)

        mock_provider = MagicMock()
        mock_provider.fetch.return_value = make_ohlcv(
            "2024-01-01 00:00", periods=24, freq="1h"
        )
        mock_provider.get_instrument_bounds = MagicMock(
            return_value={"ipo_date": None, "delist_date": None}
        )
        mock_provider.estimate_cost.return_value = 0.50
        fetcher._providers._providers = {"databento": mock_provider}

        result = fetcher.get_data(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=["BTC-USD"],
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
            max_cost=10.00,
        )

        # Proceeding means real provider data came back verbatim, not just a
        # non-empty shape.
        assert isinstance(result, pd.DataFrame)
        close = result[("BTC-USD", "close")]
        assert close.nunique() == 24
        assert close.iloc[0] == 100.2
        assert close.iloc[-1] == pytest.approx(102.5)
        stored = lmdb_storage.read("crypto-1h-databento", "BTC-USD")
        assert stored is not None
        pd.testing.assert_frame_equal(
            stored, mock_provider.fetch.return_value, check_freq=False
        )
        mock_provider.fetch.assert_called()
        mock_provider.estimate_cost.assert_called_once()

    def test_get_data_no_cost_check_when_max_cost_none(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        fetcher = _make_fetcher(lmdb_storage)

        mock_provider = MagicMock()
        mock_provider.fetch.return_value = make_ohlcv(
            "2024-01-01 00:00", periods=24, freq="1h"
        )
        mock_provider.get_instrument_bounds = MagicMock(
            return_value={"ipo_date": None, "delist_date": None}
        )
        mock_provider.estimate_cost.return_value = 999.00
        fetcher._providers._providers = {"databento": mock_provider}

        result = fetcher.get_data(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=["BTC-USD"],
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
        )

        assert isinstance(result, pd.DataFrame)
        mock_provider.estimate_cost.assert_not_called()

    def test_get_data_skips_cost_check_when_provider_lacks_estimate_cost(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        """The silent hasattr gate (core.py): ``max_cost`` set plus a provider
        WITHOUT ``estimate_cost`` means no cost check runs — get_data proceeds
        and fetches normally instead of raising."""

        class NoCostProvider:
            def fetch(self, **kwargs: object) -> pd.DataFrame:
                return make_ohlcv("2024-01-01 00:00", periods=24, freq="1h")

            def get_instrument_bounds(self, symbol: str) -> dict[str, datetime | None]:
                return {"ipo_date": None, "delist_date": None}

        fetcher = _make_fetcher(lmdb_storage)
        provider = NoCostProvider()
        assert not hasattr(provider, "estimate_cost")  # branch precondition
        fetcher._providers._providers = {"databento": provider}

        # max_cost low enough that any real estimate would exceed it — the
        # point is that the check never runs at all.
        result = fetcher.get_data(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=["BTC-USD"],
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
            max_cost=0.01,
        )

        assert isinstance(result, pd.DataFrame)
        assert len(result) == 24


class TestMonitoringWiring:
    """get_data wraps provider.fetch via ResourceTracker/ByteCounter; after a
    mocked fetch the tracker must have recorded real byte/fetch values."""

    def test_get_data_records_bytes_and_fetch_count(
        self, lmdb_storage: ArcticStorage, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fetcher = _make_fetcher(lmdb_storage)
        bars = make_ohlcv("2024-01-01 00:00", periods=24, freq="1h")
        mock_provider = _mock_provider()
        mock_provider.fetch.return_value = bars
        fetcher._providers._providers = {"databento": mock_provider}

        # Capture the tracker instance get_data creates (it is a local of
        # get_data, so the only observable surface is the instance itself).
        created: list[ResourceTracker] = []
        real_init = ResourceTracker.__init__

        class CapturingTracker(ResourceTracker):
            def __init__(self, *args: object, **kwargs: object) -> None:
                real_init(self, *args, **kwargs)
                created.append(self)

        monkeypatch.setattr("fin3.core.ResourceTracker", CapturingTracker)
        # Hermetic regardless of the invoking environment: never open a
        # tmux monitor pane from a test.
        monkeypatch.delenv("TMUX", raising=False)

        # Deep-memory measurement is only stable on a freshly built frame
        # (pandas materialises caches as the pipeline touches it), so capture
        # the per-fetch expectation before get_data runs.
        per_fetch_bytes = int(bars.memory_usage(deep=True).sum())

        result = fetcher.get_data(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=["BTC-USD"],
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
            monitor=True,
        )

        assert isinstance(result, pd.DataFrame)
        assert len(created) == 1
        counter = created[0]._byte_counter
        # One counted fetch per provider call (discovery + gap fill), and the
        # exact deep-memory size of the returned frame per fetch.
        assert counter.fetch_count == mock_provider.fetch.call_count
        assert counter.fetch_count >= 1
        assert counter.total_bytes == per_fetch_bytes * counter.fetch_count
        assert counter.total_bytes > 0
        # The summary surface (SampledMetrics) reports the same counters.
        metrics = created[0]._build_metrics()
        assert metrics.fetch_count == counter.fetch_count
        assert metrics.network_bytes == counter.total_bytes

    def test_monitoring_off_by_default(
        self,
        lmdb_storage: ArcticStorage,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Default get_data never instantiates ResourceTracker, never
        monkey-patches provider.fetch, and writes nothing to stderr — even
        when TMUX is set."""
        bars = make_ohlcv("2024-01-01 00:00", periods=24, freq="1h")
        fetch_identity_during_call: list[bool] = []

        class _StubProvider:
            def __init__(self) -> None:
                self.original_fetch = self.fetch

            def get_instrument_bounds(
                self, symbol: str
            ) -> dict[str, datetime | None]:
                return {"ipo_date": None, "delist_date": None}

            def fetch(self, **kwargs: object) -> pd.DataFrame:
                # If ResourceTracker had monkey-patched self.fetch on the
                # instance, self.fetch would no longer equal the original
                # bound method.
                fetch_identity_during_call.append(self.fetch == self.original_fetch)
                return bars

        provider = _StubProvider()
        fetcher = _make_fetcher(lmdb_storage)
        fetcher._providers._providers = {"databento": provider}

        def _forbid_tracker(*args: object, **kwargs: object) -> object:
            pytest.fail("ResourceTracker must not be instantiated by default")

        monkeypatch.setattr("fin3.core.ResourceTracker", _forbid_tracker)
        monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,1234,0")
        # Drain any prior stderr before the call under test.
        capsys.readouterr()

        result = fetcher.get_data(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=["BTC-USD"],
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
        )

        captured = capsys.readouterr()
        assert captured.err == ""
        assert fetch_identity_during_call and all(fetch_identity_during_call)
        assert provider.fetch == provider.original_fetch
        pd.testing.assert_series_equal(
            result[("BTC-USD", "close")],
            bars["close"],
            check_freq=False,
            check_names=False,
        )

    def test_monitoring_opt_in_via_init_and_per_call_override(
        self, lmdb_storage: ArcticStorage, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """monitor=True on MarketDataFetcher enables ResourceTracker by
        default; per-call monitor=False overrides it."""
        bars = make_ohlcv("2024-01-01 00:00", periods=24, freq="1h")
        lmdb_storage.write("crypto-1h-databento", "BTC-USD", bars)

        created: list[ResourceTracker] = []
        real_init = ResourceTracker.__init__

        class CapturingTracker(ResourceTracker):
            def __init__(self, *args: object, **kwargs: object) -> None:
                real_init(self, *args, **kwargs)
                created.append(self)

        monkeypatch.setattr("fin3.core.ResourceTracker", CapturingTracker)
        monkeypatch.delenv("TMUX", raising=False)

        fetcher = MarketDataFetcher(
            ClientConfig.from_memory(),
            storage=lmdb_storage,
            monitor=True,
        )
        args = dict(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=["BTC-USD"],
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
        )

        # Inherits monitor=True from fetcher.__init__
        first = fetcher.get_data(**args)  # type: ignore[arg-type]
        assert len(created) == 1
        assert len(first) == 24

        # Per-call monitor=False suppresses ResourceTracker instantiation
        second = fetcher.get_data(**args, monitor=False)  # type: ignore[arg-type]
        assert len(created) == 1
        pd.testing.assert_frame_equal(first, second)


class TestLibraryHygiene:
    """Library-first hygiene: no global logging takeover, local storage
    configs, and clean storage= injection without private attributes."""

    def test_init_does_not_take_over_global_logging(self) -> None:
        """Constructing MarketDataFetcher must leave the root logger level,
        handlers, and structlog configuration untouched."""
        root = logging.getLogger()
        orig_level = root.level
        orig_handlers = list(root.handlers)
        sentinel = logging.NullHandler()
        try:
            root.setLevel(logging.CRITICAL)
            root.addHandler(sentinel)
            before_level = root.level
            before_handlers = list(root.handlers)
            before_structlog = structlog.get_config()

            MarketDataFetcher(
                ClientConfig.from_memory(log_level="DEBUG", log_format="console")
            )

            assert root.level == before_level
            assert list(root.handlers) == before_handlers
            assert sentinel in root.handlers
            assert structlog.get_config() == before_structlog
        finally:
            if sentinel in root.handlers:
                root.removeHandler(sentinel)
            root.setLevel(orig_level)
            root.handlers[:] = orig_handlers

    def test_local_lmdb_config_reads_and_writes_without_minio(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """MarketDataFetcher(ClientConfig.from_lmdb(...)) constructs and
        persists data through get_data() with no private attribute hacks."""
        bars = make_ohlcv("2024-01-01 00:00", periods=24, freq="1h")
        fetch_calls = 0

        class _LocalStubProvider:
            def __init__(self, config: object) -> None:
                self.config = config

            def get_instrument_bounds(
                self, symbol: str
            ) -> dict[str, datetime | None]:
                return {"ipo_date": None, "delist_date": None}

            def fetch(self, **kwargs: object) -> pd.DataFrame:
                nonlocal fetch_calls
                fetch_calls += 1
                return bars

        monkeypatch.setitem(
            ProviderRegistry._PROVIDER_MAP, "databento", _LocalStubProvider
        )
        lmdb_path = tmp_path / "lmdb"
        start = datetime(2024, 1, 1, tzinfo=timezone.utc)
        end = datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc)

        writer = MarketDataFetcher(
            ClientConfig.from_lmdb(
                lmdb_path,
                providers={"databento": DatabentoConfig(api_key="test_key")},
            )
        )
        written = writer.get_data(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=["BTC-USD"],
            start=start,
            end=end,
        )
        assert fetch_calls >= 1
        pd.testing.assert_series_equal(
            written[("BTC-USD", "close")],
            bars["close"],
            check_freq=False,
            check_names=False,
        )

        # Fresh fetcher on the same LMDB path with no providers configured
        # reads the persisted bars directly from storage.
        reader = MarketDataFetcher(ClientConfig.from_lmdb(lmdb_path))
        read_back = reader.get_data(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=["BTC-USD"],
            start=start,
            end=end,
        )
        pd.testing.assert_frame_equal(written, read_back)

    def test_local_memory_config_reads_and_writes_without_minio(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """MarketDataFetcher(ClientConfig.from_memory()) constructs cleanly
        and serves repeat get_data() calls from in-memory storage."""
        bars = make_ohlcv("2024-01-01 00:00", periods=24, freq="1h")
        fetch_calls = 0

        class _MemoryStubProvider:
            def __init__(self, config: object) -> None:
                self.config = config

            def get_instrument_bounds(
                self, symbol: str
            ) -> dict[str, datetime | None]:
                return {"ipo_date": None, "delist_date": None}

            def fetch(self, **kwargs: object) -> pd.DataFrame:
                nonlocal fetch_calls
                fetch_calls += 1
                return bars

        monkeypatch.setitem(
            ProviderRegistry._PROVIDER_MAP, "databento", _MemoryStubProvider
        )
        start = datetime(2024, 1, 1, tzinfo=timezone.utc)
        end = datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc)

        # Also verify bare ClientConfig.from_memory() constructs cleanly.
        bare = MarketDataFetcher(ClientConfig.from_memory())
        assert bare is not None

        fetcher = MarketDataFetcher(
            ClientConfig.from_memory(
                providers={"databento": DatabentoConfig(api_key="test_key")},
            )
        )
        first = fetcher.get_data(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=["BTC-USD"],
            start=start,
            end=end,
        )
        calls_after_first = fetch_calls
        assert calls_after_first >= 1

        second = fetcher.get_data(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=["BTC-USD"],
            start=start,
            end=end,
        )
        assert fetch_calls == calls_after_first
        pd.testing.assert_frame_equal(first, second)

    def test_storage_injection_uses_passed_backend_without_minio(
        self, lmdb_storage: ArcticStorage, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """MarketDataFetcher(config, storage=lmdb_storage) reads and writes
        through the injected backend instead of connecting to config.minio."""
        bars = make_ohlcv("2024-01-01 00:00", periods=24, freq="1h")
        fetch_calls = 0

        class _InjectedStubProvider:
            def __init__(self, config: object) -> None:
                self.config = config

            def get_instrument_bounds(
                self, symbol: str
            ) -> dict[str, datetime | None]:
                return {"ipo_date": None, "delist_date": None}

            def fetch(self, **kwargs: object) -> pd.DataFrame:
                nonlocal fetch_calls
                fetch_calls += 1
                return bars

        monkeypatch.setitem(
            ProviderRegistry._PROVIDER_MAP, "databento", _InjectedStubProvider
        )
        config = ClientConfig(
            minio=MinioConfig(
                endpoint="unreachable.invalid:0",
                access_key="unused",
                secret_key="unused",
            ),
            providers={"databento": DatabentoConfig(api_key="test_key")},
            _env_file=None,
        )
        fetcher = MarketDataFetcher(config, storage=lmdb_storage)
        start = datetime(2024, 1, 1, tzinfo=timezone.utc)
        end = datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc)

        first = fetcher.get_data(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=["BTC-USD"],
            start=start,
            end=end,
        )
        calls_after_first = fetch_calls
        stored = lmdb_storage.read("crypto-1h-databento", "BTC-USD")
        assert stored is not None
        pd.testing.assert_frame_equal(stored, bars, check_freq=False)

        second = fetcher.get_data(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=["BTC-USD"],
            start=start,
            end=end,
        )
        assert fetch_calls == calls_after_first
        pd.testing.assert_frame_equal(first, second)


class TestEmptyDataGuard:
    """Tests for Bug 2: non-existent symbols should not persist null grids."""

    def test_empty_data_new_symbol_not_stored(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        """Provider returns empty data for a new symbol — nothing stored."""
        fetcher = _make_fetcher(lmdb_storage)

        mock_provider = MagicMock()
        mock_provider.fetch.return_value = pd.DataFrame(
            columns=["open", "high", "low", "close", "volume"],
            index=pd.DatetimeIndex([], tz="UTC"),
        )
        mock_provider.get_instrument_bounds = MagicMock(
            return_value={"ipo_date": None, "delist_date": None}
        )
        fetcher._providers._providers = {"databento": mock_provider}

        result = fetcher.get_data(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=["FAKESYMBOL"],
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 1, 2, tzinfo=timezone.utc),
        )

        assert isinstance(result, pd.DataFrame)
        # Should NOT have stored anything for this symbol
        assert not lmdb_storage.has_symbol("crypto-1h-databento", "FAKESYMBOL")

    def test_empty_data_existing_symbol_still_updated(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        """Provider returns empty data for an existing symbol — null grid stored."""
        fetcher = _make_fetcher(lmdb_storage)

        # Phase 1: write real data for day 1
        real_data = make_ohlcv("2024-01-01 00:00", periods=24, freq="1h")
        empty_df = pd.DataFrame(
            columns=["open", "high", "low", "close", "volume"],
            index=pd.DatetimeIndex([], tz="UTC"),
        )
        mock_provider = MagicMock()
        # bootstrap discovery fetch + gap fill
        mock_provider.fetch.side_effect = [real_data, real_data]
        mock_provider.get_instrument_bounds = MagicMock(
            return_value={"ipo_date": None, "delist_date": None}
        )
        fetcher._providers._providers = {"databento": mock_provider}

        fetcher.get_data(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=["BTC-USD"],
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
        )

        assert lmdb_storage.has_symbol("crypto-1h-databento", "BTC-USD")

        # Phase 2: request day 2 — bootstrap returns cached metadata (no fetch),
        # gap fill returns empty data, but symbol already exists so null grid is stored
        mock_provider.fetch.side_effect = [empty_df]

        result = fetcher.get_data(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=["BTC-USD"],
            start=datetime(2024, 1, 2, tzinfo=timezone.utc),
            end=datetime(2024, 1, 2, 23, 0, tzinfo=timezone.utc),
        )

        assert isinstance(result, pd.DataFrame)
        # Symbol should still exist in storage (not removed)
        assert lmdb_storage.has_symbol("crypto-1h-databento", "BTC-USD")

        # The null grid is actually persisted: day 2 holds 24 calendar-padded
        # rows (volume=0, OHLC=NaN) and day 1's real values are untouched.
        stored = lmdb_storage.read("crypto-1h-databento", "BTC-USD")
        assert stored is not None
        assert len(stored) == 48
        day1 = stored.loc[: pd.Timestamp("2024-01-01 23:00", tz="UTC")]
        assert len(day1) == 24
        assert day1["close"].iloc[0] == 100.2
        assert day1["close"].iloc[-1] == pytest.approx(102.5)
        assert (day1["volume"] == 1000.0).all()
        day2 = stored.loc[pd.Timestamp("2024-01-02", tz="UTC") :]
        assert len(day2) == 24
        assert (day2["volume"] == 0.0).all()
        assert day2[["open", "high", "low", "close"]].isna().all().all()


class TestSymbolLocking:
    """The check-then-act span in _ensure_symbol is guarded by a per-symbol lock."""

    def test_ensure_symbol_acquires_lock_per_symbol(self, tmp_path) -> None:
        """get_data acquires one lock per symbol; distinct symbols → distinct keys."""
        storage = ArcticStorage.from_lmdb(
            str(tmp_path / "lmdb"),
            lock=LockConfig(enabled=True, lock_dir=str(tmp_path / "locks")),
        )
        fetcher = _make_fetcher(storage)

        # Provider returns data covering the requested hourly range so a gap is
        # detected and _ensure_symbol runs fully (gap detection → fetch → write).
        mock_provider = MagicMock()
        mock_provider.fetch.return_value = make_ohlcv(
            "2024-01-01 00:00", periods=24, freq="1h"
        )
        mock_provider.get_instrument_bounds = MagicMock(
            return_value={"ipo_date": None, "delist_date": None}
        )
        fetcher._providers._providers = {"databento": mock_provider}

        # Wrap the real lock_symbol so calls are recorded yet still performed.
        spy = MagicMock(wraps=storage.lock_symbol)
        storage.lock_symbol = spy  # type: ignore[method-assign]

        fetcher.get_data(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=["BTC-USD", "ETH-USD"],
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
        )

        lib_name = "crypto-1h-databento"
        # One acquisition per symbol, each keyed by its (library, symbol) pair.
        assert spy.call_count == 2
        spy.assert_any_call(lib_name, "BTC-USD")
        spy.assert_any_call(lib_name, "ETH-USD")
        # Sanity: the two recorded keys are distinct symbols.
        called_symbols = {call.args[1] for call in spy.call_args_list}
        assert called_symbols == {"BTC-USD", "ETH-USD"}


def _mock_provider() -> MagicMock:
    """MagicMock provider whose lifecycle bounds resolve to (None, None)."""
    mock_provider = MagicMock()
    mock_provider.get_instrument_bounds = MagicMock(
        return_value={"ipo_date": None, "delist_date": None}
    )
    return mock_provider


class TestGetDataSemantics:
    """Value-level semantics of get_data: read-back, idempotency, gap and
    cost behaviour, IPO clamping, calendar padding, and multi-symbol align."""

    @staticmethod
    def _get(
        fetcher: MarketDataFetcher,
        start: datetime,
        end: datetime,
        symbols: list[str] | None = None,
        max_cost: float | None = None,
    ) -> pd.DataFrame:
        return fetcher.get_data(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=symbols if symbols is not None else ["BTC-USD"],
            start=start,
            end=end,
            max_cost=max_cost,
        )

    @staticmethod
    def _lib() -> str:
        return library_name(AssetType.CRYPTO, Resolution.ONE_HOUR, "databento")

    def test_read_back_exact_values(self, lmdb_storage: ArcticStorage) -> None:
        """get_data returns the provider closes verbatim and stores the same."""
        fetcher = _make_fetcher(lmdb_storage)
        bars = make_ohlcv("2024-01-01 00:00", periods=24, freq="1h")
        mock_provider = _mock_provider()
        mock_provider.fetch.return_value = bars
        fetcher._providers._providers = {"databento": mock_provider}

        result = self._get(
            fetcher,
            datetime(2024, 1, 1, tzinfo=timezone.utc),
            datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
        )

        close = result[("BTC-USD", "close")]
        # 24 distinct closes, byte-for-byte the provider's series.
        pd.testing.assert_series_equal(
            close, bars["close"], check_freq=False, check_names=False
        )
        assert close.nunique() == 24
        assert close.iloc[0] == 100.2
        assert close.iloc[-1] == pytest.approx(102.5)
        assert result.index.tz is not None
        assert str(result.index.tz) == "UTC"
        assert result.index.name is None

        stored = lmdb_storage.read(self._lib(), "BTC-USD")
        assert stored is not None
        pd.testing.assert_frame_equal(stored, bars, check_freq=False)

    def test_get_data_idempotent_by_value(self, lmdb_storage: ArcticStorage) -> None:
        """A second identical get_data neither fetches nor changes any value."""
        fetcher = _make_fetcher(lmdb_storage)
        bars = make_ohlcv("2024-01-01 00:00", periods=24, freq="1h")
        mock_provider = _mock_provider()
        mock_provider.fetch.return_value = bars
        fetcher._providers._providers = {"databento": mock_provider}

        args = (
            datetime(2024, 1, 1, tzinfo=timezone.utc),
            datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
        )
        first = self._get(fetcher, *args)
        calls_after_first = mock_provider.fetch.call_count
        stored_first = lmdb_storage.read(self._lib(), "BTC-USD")

        second = self._get(fetcher, *args)

        pd.testing.assert_frame_equal(first, second)
        stored_second = lmdb_storage.read(self._lib(), "BTC-USD")
        assert stored_second is not None and stored_first is not None
        assert len(stored_second) == len(stored_first)
        pd.testing.assert_frame_equal(stored_second, stored_first, check_freq=False)
        assert mock_provider.fetch.call_count == calls_after_first

    def test_mid_gap_failure_keeps_first_gap_committed(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        """When the second gap's fetch blows up, the first gap's bars are
        already committed and readable (per-gap durability)."""
        fetcher = _make_fetcher(lmdb_storage)
        lib = self._lib()
        # Interior chunk at 10:00-11:00 inside an 08:00-16:00 request:
        # hourly gap chunks merge to exactly two gaps [08:00,10:00) and [12:00,16:00).
        interior = make_ohlcv("2024-01-01 10:00", periods=2, freq="1h")
        lmdb_storage.write(lib, "BTC-USD", interior)

        mock_provider = _mock_provider()
        # Fetch #1 is the metadata discovery fetch; it must start at the
        # request start so the discovered ipo does not clamp eff_start
        # (otherwise the interior chunk would not yield two gaps).
        discovery = make_ohlcv("2024-01-01 08:00", periods=8, freq="1h")
        first_gap_bars = make_ohlcv("2024-01-01 08:00", periods=2, freq="1h")
        mock_provider.fetch.side_effect = [
            discovery,
            first_gap_bars,
            RuntimeError("boom"),
        ]
        fetcher._providers._providers = {"databento": mock_provider}

        with pytest.raises(RuntimeError, match="boom"):
            self._get(
                fetcher,
                datetime(2024, 1, 1, 8, 0, tzinfo=timezone.utc),
                datetime(2024, 1, 1, 16, 0, tzinfo=timezone.utc),
            )

        # 3 calls total: discovery + gap-1 fill + gap-2 fill (which raised).
        assert mock_provider.fetch.call_count == 3
        stored = lmdb_storage.read(lib, "BTC-USD")
        assert stored is not None
        assert stored.loc[pd.Timestamp("2024-01-01 08:00", tz="UTC"), "close"] == 100.2
        assert stored.loc[pd.Timestamp("2024-01-01 09:00", tz="UTC"), "close"] == 100.3
        assert (
            stored.loc[pd.Timestamp("2024-01-01 08:00", tz="UTC"), "volume"] == 1000.0
        )
        assert (
            stored.loc[pd.Timestamp("2024-01-01 09:00", tz="UTC"), "volume"] == 1000.0
        )

    def test_incremental_window_fetches_only_new_day(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        """Extending the window by one day issues exactly one fetch for day 2."""
        fetcher = _make_fetcher(lmdb_storage)
        day1 = make_ohlcv("2024-01-01 00:00", periods=24, freq="1h")
        day2 = make_ohlcv("2024-01-02 00:00", periods=24, freq="1h")
        mock_provider = _mock_provider()
        # discovery, day-1 gap fill, then day-2 gap fill.
        mock_provider.fetch.side_effect = [day1, day1, day2]
        fetcher._providers._providers = {"databento": mock_provider}

        self._get(
            fetcher,
            datetime(2024, 1, 1, tzinfo=timezone.utc),
            datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
        )
        calls_after_day1 = mock_provider.fetch.call_count

        self._get(
            fetcher,
            datetime(2024, 1, 1, tzinfo=timezone.utc),
            datetime(2024, 1, 2, 23, 0, tzinfo=timezone.utc),
        )

        assert mock_provider.fetch.call_count == calls_after_day1 + 1
        last_call = mock_provider.fetch.call_args
        assert last_call.kwargs["start"] == datetime(2024, 1, 2, tzinfo=timezone.utc)
        assert last_call.kwargs["end"] == datetime(
            2024, 1, 2, 23, 0, tzinfo=timezone.utc
        )

    def test_cost_called_once_over_union_gap_span(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        """Interior gaps collapse to one estimate_cost call over the union
        span: start=min(gap starts), end=max(gap ends) — the documented
        _check_cost contract."""
        fetcher = _make_fetcher(lmdb_storage)
        lib = self._lib()
        interior = make_ohlcv("2024-01-01 10:00", periods=2, freq="1h")
        lmdb_storage.write(lib, "BTC-USD", interior)

        mock_provider = _mock_provider()
        mock_provider.fetch.side_effect = [
            make_ohlcv("2024-01-01 08:00", periods=8, freq="1h"),  # discovery
            make_ohlcv("2024-01-01 08:00", periods=2, freq="1h"),  # gap 1
            make_ohlcv("2024-01-01 12:00", periods=4, freq="1h"),  # gap 2
        ]
        mock_provider.estimate_cost.return_value = 0.5
        fetcher._providers._providers = {"databento": mock_provider}

        result = self._get(
            fetcher,
            datetime(2024, 1, 1, 8, 0, tzinfo=timezone.utc),
            datetime(2024, 1, 1, 16, 0, tzinfo=timezone.utc),
            max_cost=100.0,
        )

        assert isinstance(result, pd.DataFrame)
        mock_provider.estimate_cost.assert_called_once()
        cost_call = mock_provider.estimate_cost.call_args
        assert cost_call.kwargs["start"] == datetime(
            2024, 1, 1, 8, 0, tzinfo=timezone.utc
        )
        assert cost_call.kwargs["end"] == datetime(
            2024, 1, 1, 16, 0, tzinfo=timezone.utc
        )

    def test_cost_exactly_at_limit_passes(self, lmdb_storage: ArcticStorage) -> None:
        """The cost gate is strict >: estimate == max_cost must not raise."""
        fetcher = _make_fetcher(lmdb_storage)
        mock_provider = _mock_provider()
        mock_provider.fetch.return_value = make_ohlcv(
            "2024-01-01 00:00", periods=24, freq="1h"
        )
        mock_provider.estimate_cost.return_value = 5.0
        fetcher._providers._providers = {"databento": mock_provider}

        result = self._get(
            fetcher,
            datetime(2024, 1, 1, tzinfo=timezone.utc),
            datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
            max_cost=5.0,
        )

        assert isinstance(result, pd.DataFrame)
        assert len(result) > 0
        mock_provider.fetch.assert_called()

    def test_ipo_inside_range_clamps_fetch_start(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        """With an ipo inside the window, the provider is asked for nothing
        before the ipo and the result starts at the ipo."""
        fetcher = _make_fetcher(lmdb_storage)
        ipo = datetime(2024, 1, 1, 5, 0, tzinfo=timezone.utc)
        mock_provider = _mock_provider()
        mock_provider.get_instrument_bounds = MagicMock(
            return_value={"ipo_date": ipo, "delist_date": None}
        )
        mock_provider.fetch.return_value = make_ohlcv(
            "2024-01-01 05:00", periods=19, freq="1h"
        )
        fetcher._providers._providers = {"databento": mock_provider}

        result = self._get(
            fetcher,
            datetime(2024, 1, 1, tzinfo=timezone.utc),
            datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
        )

        # Known bounds short-circuit the discovery fetch: exactly one call.
        mock_provider.fetch.assert_called_once()
        assert mock_provider.fetch.call_args.kwargs["start"] == ipo
        assert result.index[0] == pd.Timestamp("2024-01-01 05:00", tz="UTC")
        assert len(result) == 19
        assert (result.index < pd.Timestamp("2024-01-01 05:00", tz="UTC")).sum() == 0

    def test_range_entirely_before_ipo_fetches_nothing(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        """A window ending before the ipo fetches nothing and returns an
        empty frame that keeps the (symbol, field) column contract."""
        fetcher = _make_fetcher(lmdb_storage)
        ipo = datetime(2024, 2, 1, tzinfo=timezone.utc)
        mock_provider = _mock_provider()
        mock_provider.get_instrument_bounds = MagicMock(
            return_value={"ipo_date": ipo, "delist_date": None}
        )
        fetcher._providers._providers = {"databento": mock_provider}

        result = self._get(
            fetcher,
            datetime(2024, 1, 1, tzinfo=timezone.utc),
            datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
        )

        mock_provider.fetch.assert_not_called()
        assert result.empty
        assert isinstance(result.columns, pd.MultiIndex)
        assert list(result.columns) == list(
            pd.MultiIndex.from_product([["BTC-USD"], list(OHLCV_COLUMNS)])
        )

    def test_partial_gap_fill_pads_calendar_and_skips_refetch(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        """A provider returning only half the gap leaves calendar-padded
        volume=0/NaN rows for the rest, and a repeat request finds no
        residual gap to fetch."""
        fetcher = _make_fetcher(lmdb_storage)
        half = make_ohlcv("2024-01-01 00:00", periods=12, freq="1h")  # 00:00-11:00
        mock_provider = _mock_provider()
        mock_provider.fetch.return_value = half
        fetcher._providers._providers = {"databento": mock_provider}

        args = (
            datetime(2024, 1, 1, tzinfo=timezone.utc),
            datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
        )
        first = self._get(fetcher, *args)
        calls_after_first = mock_provider.fetch.call_count

        stored = lmdb_storage.read(self._lib(), "BTC-USD")
        assert stored is not None
        assert len(stored) == 24
        tail = stored.loc[pd.Timestamp("2024-01-01 12:00", tz="UTC") :]
        assert len(tail) == 12
        assert (tail["volume"] == 0.0).all()
        assert tail[["open", "high", "low", "close"]].isna().all().all()

        second = self._get(fetcher, *args)

        assert mock_provider.fetch.call_count == calls_after_first
        pd.testing.assert_frame_equal(first, second)

    def test_multi_symbol_alignment_union_index_and_sorted_columns(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        """Two symbols covering different sub-ranges align onto the union
        hourly index with NaN padding outside each symbol's range and
        lexicographically sorted (symbol, field) columns."""
        fetcher = _make_fetcher(lmdb_storage)
        btc = make_ohlcv("2024-01-01 00:00", periods=12, freq="1h")  # 00:00-11:00
        eth = make_ohlcv("2024-01-01 08:00", periods=16, freq="1h")  # 08:00-23:00

        def fake_fetch(**kwargs: object) -> pd.DataFrame:
            return btc if kwargs["symbol"] == "BTC-USD" else eth

        mock_provider = _mock_provider()
        mock_provider.fetch.side_effect = fake_fetch
        fetcher._providers._providers = {"databento": mock_provider}

        result = self._get(
            fetcher,
            datetime(2024, 1, 1, tzinfo=timezone.utc),
            datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
            symbols=["BTC-USD", "ETH-USD"],
        )

        expected_index = pd.date_range(
            "2024-01-01 00:00", "2024-01-01 23:00", freq="h", tz="UTC"
        )
        assert result.index.equals(expected_index)

        # _align_symbols contract: pd.concat(axis=1).sort_index(axis=1),
        # i.e. symbols sorted, fields alphabetical within each symbol.
        assert list(result.columns) == list(
            pd.MultiIndex.from_product(
                [["BTC-USD", "ETH-USD"], ["close", "high", "low", "open", "volume"]]
            )
        )

        eth_cutoff = pd.Timestamp("2024-01-01 07:00", tz="UTC")
        eth_head = result.loc[:eth_cutoff, ("ETH-USD", "close")]
        assert len(eth_head) == 8
        assert eth_head.isna().all()
        assert result.loc[:eth_cutoff, ("ETH-USD", "volume")].isna().all()

        btc_tail = result.loc[pd.Timestamp("2024-01-01 12:00", tz="UTC") :]
        assert btc_tail[("BTC-USD", "close")].isna().all()

        # Real values survive inside each symbol's own range.
        assert (
            result.loc[pd.Timestamp("2024-01-01 00:00", tz="UTC"), ("BTC-USD", "close")]
            == 100.2
        )
        assert result.loc[
            pd.Timestamp("2024-01-01 23:00", tz="UTC"), ("ETH-USD", "close")
        ] == pytest.approx(101.7)


class TestStorageOnlyReads:
    """GitHub issue #12: storage-only reads must not require provider config.

    A fully covered range is served with an empty provider registry; the
    provider is demanded only when a gap would actually be fetched, and a
    configured provider whose SDK extra is missing fails at fetch time, not
    at construction.
    """

    def test_full_coverage_without_provider_config_returns_stored_frame(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        """Acceptance criterion 2: fully covered range + providers={} returns
        the stored frame; no provider is ever resolved."""
        fetcher = _make_fetcher(lmdb_storage)
        bars = make_ohlcv("2024-01-01 00:00", periods=24, freq="1h")
        lmdb_storage.write("crypto-1h-databento", "BTC-USD", bars)

        result = fetcher.get_data(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=["BTC-USD"],
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
        )

        # Wide (symbol, field) frame in the stored (canonical) field order —
        # single-symbol alignment preserves it (only multi-symbol sorts).
        expected = bars.copy()
        expected.columns = pd.MultiIndex.from_product(
            [["BTC-USD"], list(OHLCV_COLUMNS)]
        )
        pd.testing.assert_frame_equal(result, expected, check_freq=False)
        # Empty registry stayed empty: no provider was instantiated, so no
        # provider network call was even possible.
        assert fetcher._providers._providers == {}

    def test_full_coverage_with_max_cost_without_provider_config(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        """max_cost does not pull in the provider when nothing will be
        fetched: covered range + providers={} + max_cost returns the frame."""
        fetcher = _make_fetcher(lmdb_storage)
        bars = make_ohlcv("2024-01-01 00:00", periods=24, freq="1h")
        lmdb_storage.write("crypto-1h-databento", "BTC-USD", bars)

        result = fetcher.get_data(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=["BTC-USD"],
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
            max_cost=0.01,
        )

        assert isinstance(result, pd.DataFrame)
        assert len(result) == 24
        assert fetcher._providers._providers == {}

    def test_partial_coverage_without_provider_config_raises_config_error(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        """Acceptance criterion 3: partially covered range with no provider
        configured raises ConfigurationError naming the provider and the fix,
        raised at fetch time (after the covered prefix is checked)."""
        fetcher = _make_fetcher(lmdb_storage)
        half = make_ohlcv("2024-01-01 00:00", periods=12, freq="1h")
        lmdb_storage.write("crypto-1h-databento", "BTC-USD", half)

        with pytest.raises(
            ConfigurationError, match="Provider 'databento' not configured"
        ) as excinfo:
            fetcher.get_data(
                asset_type=AssetType.CRYPTO,
                provider="databento",
                resolution=Resolution.ONE_HOUR,
                symbols=["BTC-USD"],
                start=datetime(2024, 1, 1, tzinfo=timezone.utc),
                end=datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
            )

        assert "FIN3_PROVIDERS__DATABENTO__API_KEY" in str(excinfo.value)
        # The unmet gap was real: storage still holds only the first half.
        stored = lmdb_storage.read("crypto-1h-databento", "BTC-USD")
        assert stored is not None and len(stored) == 12

    def test_new_symbol_without_provider_config_raises_config_error(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        """A symbol with no stored data needs a fetch by definition, so an
        unconfigured provider must raise ConfigurationError."""
        fetcher = _make_fetcher(lmdb_storage)

        with pytest.raises(ConfigurationError, match="not configured"):
            fetcher.get_data(
                asset_type=AssetType.CRYPTO,
                provider="databento",
                resolution=Resolution.ONE_HOUR,
                symbols=["NEWCOIN"],
                start=datetime(2024, 1, 1, tzinfo=timezone.utc),
                end=datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
            )

    def test_uncached_bounds_still_clamp_before_fetch(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        """Provider-backed re-detection clamps the window before fetching:
        a request reaching before the IPO with bounds available only from the
        provider ref API fetches nothing instead of filling pre-IPO gaps with
        calendar padding."""
        fetcher = _make_fetcher(lmdb_storage)
        ipo = datetime(2024, 6, 3, tzinfo=timezone.utc)
        bars = make_ohlcv("2024-06-03 00:00", periods=24, freq="1h")
        lmdb_storage.write("crypto-1h-databento", "BTC-USD", bars)

        mock_provider = _mock_provider()
        mock_provider.get_instrument_bounds = MagicMock(
            return_value={"ipo_date": ipo, "delist_date": None}
        )
        fetcher._providers._providers = {"databento": mock_provider}

        result = fetcher.get_data(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=["BTC-USD"],
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 6, 3, 23, 0, tzinfo=timezone.utc),
        )

        # Clamped to the IPO: the covered post-IPO range needed no fetch.
        mock_provider.fetch.assert_not_called()
        assert len(result) == 24
        # Storage untouched: no pre-IPO null grid was written.
        stored = lmdb_storage.read("crypto-1h-databento", "BTC-USD")
        assert stored is not None and len(stored) == 24

    def test_configured_provider_missing_extra_defers_failure_to_fetch(
        self, tmp_path: Path
    ) -> None:
        """Acceptance criterion 1 + issue facet 2: with databento configured
        but its SDK import impossible, MarketDataFetcher constructs; the
        ProviderError surfaces only when a fetch needs the provider."""

        class _BlockDatabento:
            """Meta-path finder making `import databento` fail like a
            missing optional extra."""

            def find_spec(self, name: str, *args: object) -> object | None:
                if name == "databento" or name.startswith("databento."):
                    raise ModuleNotFoundError(f"No module named {name!r}", name=name)
                    # Returning None would let other finders run; raising
                    # reproduces the exact ImportError the SDK-absent env
                    # produces.
                return None

        sys.modules.pop("databento", None)
        finder = _BlockDatabento()
        sys.meta_path.insert(0, finder)  # type: ignore[arg-type]
        try:
            config = ClientConfig(
                minio=MinioConfig(
                    endpoint="lmdb.invalid:0", access_key="x", secret_key="y"
                ),
                providers={"databento": DatabentoConfig(api_key="test_key")},
                _env_file=None,
            )
            # The fix's headline: construction succeeds without the extra.
            fetcher = MarketDataFetcher(config)
            storage = ArcticStorage.from_lmdb(str(tmp_path / "lmdb"))
            fetcher._storage = storage
            fetcher._metadata._storage = storage

            with pytest.raises(ProviderError, match="No module named 'databento'"):
                fetcher.get_data(
                    asset_type=AssetType.CRYPTO,
                    provider="databento",
                    resolution=Resolution.ONE_HOUR,
                    symbols=["BTC-USD"],
                    start=datetime(2024, 1, 1, tzinfo=timezone.utc),
                    end=datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
                )
        finally:
            sys.meta_path.remove(finder)  # type: ignore[arg-type]

        # A storage-only read through the same fetcher still works: the
        # failed provider stays unconstructed and never blocks covered reads.
        bars = make_ohlcv("2024-01-01 00:00", periods=24, freq="1h")
        lmdb_storage = ArcticStorage.from_lmdb(str(tmp_path / "lmdb"))
        lmdb_storage.write("crypto-1h-databento", "BTC-USD", bars)
        config2 = ClientConfig(
            minio=MinioConfig(
                endpoint="lmdb.invalid:0", access_key="x", secret_key="y"
            ),
            providers={"databento": DatabentoConfig(api_key="test_key")},
            _env_file=None,
        )
        fetcher2 = MarketDataFetcher(config2)
        fetcher2._storage = lmdb_storage
        fetcher2._metadata._storage = lmdb_storage
        result = fetcher2.get_data(
            asset_type=AssetType.CRYPTO,
            provider="databento",
            resolution=Resolution.ONE_HOUR,
            symbols=["BTC-USD"],
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
        )
        pd.testing.assert_series_equal(
            result[("BTC-USD", "close")],
            bars["close"],
            check_freq=False,
            check_names=False,
        )


class TestRegistryLazyInstantiation:
    """ProviderRegistry defers provider construction to first resolution."""

    def test_unknown_provider_name_still_rejected_at_construction(self) -> None:
        """Name validation stays eager: a typo'd provider name fails at
        registry construction, before any SDK import could matter."""
        with pytest.raises(ConfigurationError, match="Unknown provider 'nope'"):
            ProviderRegistry({"nope": object()})

    def test_construction_never_instantiates_and_get_does_once(self) -> None:
        """A provider whose constructor would fail is not constructed at
        registry construction; first get() constructs exactly once and
        repeat get() reuses the instance."""

        constructions: list[int] = []

        @ProviderRegistry.register("lazy-test")
        class _CountingProvider:
            def __init__(self, config: object) -> None:
                constructions.append(1)

        monkey_registry_map = ProviderRegistry._PROVIDER_MAP
        assert "lazy-test" in monkey_registry_map

        registry = ProviderRegistry({"lazy-test": object()})
        # Construction registered the class but built no instance.
        assert constructions == []

        first = registry.get("lazy-test")
        second = registry.get("lazy-test")
        assert constructions == [1]
        assert first is second

    def test_get_unconfigured_lists_configured_names(self) -> None:
        """'Available' names the configured set, not the instantiated set."""
        registry = ProviderRegistry({"databento": object()})
        with pytest.raises(ConfigurationError, match=r"Available: \['databento'\]"):
            registry.get("cboe")


class TestValueLevelRejection:
    """A rule-invalid update must fail loudly and leave stored data intact."""

    def test_corrupt_update_rejected_and_storage_untouched(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        fetcher = _make_fetcher(lmdb_storage)
        lib = library_name(AssetType.CRYPTO, Resolution.ONE_HOUR, "databento")
        good = make_ohlcv("2024-01-01 00:00", periods=24, freq="1h")
        mock_provider = _mock_provider()
        # discovery fetch + day-1 gap fill
        mock_provider.fetch.side_effect = [good, good]
        fetcher._providers._providers = {"databento": mock_provider}

        TestGetDataSemantics._get(
            fetcher,
            datetime(2024, 1, 1, tzinfo=timezone.utc),
            datetime(2024, 1, 1, 23, 0, tzinfo=timezone.utc),
        )
        stored_before = lmdb_storage.read(lib, "BTC-USD")
        versions_before = lmdb_storage.arctic[lib].list_versions("BTC-USD")
        assert stored_before is not None and len(stored_before) == 24

        corrupt_update = make_ohlcv("2024-01-02 00:00", periods=24, freq="1h")
        corrupt_update.iloc[0, corrupt_update.columns.get_loc("low")] = -1.0
        # Only the day-2 gap fill is fetched on the extended window.
        mock_provider.fetch.side_effect = [corrupt_update]
        with pytest.raises(DataValidationError) as excinfo:
            TestGetDataSemantics._get(
                fetcher,
                datetime(2024, 1, 1, tzinfo=timezone.utc),
                datetime(2024, 1, 2, 23, 0, tzinfo=timezone.utc),
            )
        assert type(excinfo.value) is DataValidationError
        assert excinfo.value.rule == "negative_price"

        stored_after = lmdb_storage.read(lib, "BTC-USD")
        assert stored_after is not None
        pd.testing.assert_frame_equal(stored_after, stored_before)
        assert lmdb_storage.arctic[lib].list_versions("BTC-USD") == versions_before


def _index_bars(dates: list[str], closes: list[float]) -> pd.DataFrame:
    """Source-shaped index rows: UTC-midnight labels, close-only encoding."""
    index = pd.DatetimeIndex([pd.Timestamp(d, tz="UTC") for d in dates])
    return pd.DataFrame(
        {
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [0.0] * len(closes),
        },
        index=index,
    )


class TestIndexDataSemantics:
    """Real get_data path for INDEX_US/1d through LMDB: XNYS session-open
    labels, close-only encoding preserved, and idempotent reads."""

    JAN_SESSIONS = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]
    JAN_CLOSES = [14.91, 14.89, 14.81, 15.02]

    @staticmethod
    def _get(
        fetcher: MarketDataFetcher,
        start: datetime,
        end: datetime,
        symbols: list[str] | None = None,
    ) -> pd.DataFrame:
        return fetcher.get_data(
            asset_type=AssetType.INDEX_US,
            provider="cboe",
            resolution=Resolution.ONE_DAY,
            symbols=symbols if symbols is not None else ["VIX"],
            start=start,
            end=end,
        )

    @staticmethod
    def _lib() -> str:
        return library_name(AssetType.INDEX_US, Resolution.ONE_DAY, "cboe")

    def _fetcher(self, storage: ArcticStorage) -> MarketDataFetcher:
        fetcher = _make_fetcher(storage)
        mock_provider = _mock_provider()
        calls: list[tuple[str, datetime, datetime]] = []

        def fetch(symbol, start, end, resolution, *, asset_type=None, **kw):
            calls.append((symbol, pd.Timestamp(start), pd.Timestamp(end)))
            wanted = [
                d
                for d in self.JAN_SESSIONS
                if pd.Timestamp(start) <= pd.Timestamp(d, tz="UTC") <= pd.Timestamp(end)
            ]
            closes = [self.JAN_CLOSES[self.JAN_SESSIONS.index(d)] for d in wanted]
            return _index_bars(wanted, closes)

        mock_provider.fetch = fetch
        mock_provider.calls = calls
        fetcher._providers._providers = {"cboe": mock_provider}
        return fetcher

    def test_readback_preserves_closes_and_zero_volume(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        """Closes and zero volume survive the store round-trip; rows land on
        XNYS session-open labels (14:30 UTC)."""
        fetcher = self._fetcher(lmdb_storage)
        result = self._get(
            fetcher,
            datetime(2024, 1, 2, tzinfo=timezone.utc),
            datetime(2024, 1, 5, 23, 59, 59, 999999, tzinfo=timezone.utc),
        )
        assert list(result.columns) == [("VIX", c) for c in OHLCV_COLUMNS]
        assert [t.isoformat() for t in result.index] == [
            "2024-01-02T14:30:00+00:00",
            "2024-01-03T14:30:00+00:00",
            "2024-01-04T14:30:00+00:00",
            "2024-01-05T14:30:00+00:00",
        ]
        assert result[("VIX", "close")].tolist() == self.JAN_CLOSES
        assert result[("VIX", "volume")].eq(0.0).all()

        stored = lmdb_storage.read(self._lib(), "VIX")
        assert stored is not None
        assert list(stored.columns) == list(OHLCV_COLUMNS)
        assert stored["close"].tolist() == self.JAN_CLOSES
        assert stored["volume"].eq(0.0).all()
        assert (stored["open"] == stored["close"]).all()

    def test_repeated_call_neither_fetches_nor_writes_a_version(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        args = (
            datetime(2024, 1, 2, tzinfo=timezone.utc),
            datetime(2024, 1, 5, 23, 59, 59, 999999, tzinfo=timezone.utc),
        )
        fetcher = self._fetcher(lmdb_storage)
        first = self._get(fetcher, *args)
        calls_after_first = len(fetcher._providers._providers["cboe"].calls)
        versions_after_first = len(
            lmdb_storage.arctic[self._lib()].list_versions("VIX")
        )

        second = self._get(fetcher, *args)

        pd.testing.assert_frame_equal(first, second)
        assert len(fetcher._providers._providers["cboe"].calls) == calls_after_first
        assert (
            len(lmdb_storage.arctic[self._lib()].list_versions("VIX"))
            == versions_after_first
        )

    def test_later_date_extends_coverage_with_one_new_fetch(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        fetcher = self._fetcher(lmdb_storage)
        self._get(
            fetcher,
            datetime(2024, 1, 2, tzinfo=timezone.utc),
            datetime(2024, 1, 3, 23, 59, 59, 999999, tzinfo=timezone.utc),
        )
        calls_after_first = len(fetcher._providers._providers["cboe"].calls)

        self._get(
            fetcher,
            datetime(2024, 1, 2, tzinfo=timezone.utc),
            datetime(2024, 1, 5, 23, 59, 59, 999999, tzinfo=timezone.utc),
        )

        provider = fetcher._providers._providers["cboe"]
        assert len(provider.calls) == calls_after_first + 1
        fetched_start, fetched_end = provider.calls[-1][1], provider.calls[-1][2]
        assert fetched_start == pd.Timestamp("2024-01-04", tz="UTC")
        assert fetched_end == pd.Timestamp("2024-01-05T23:59:59.999999", tz="UTC")
        stored = lmdb_storage.read(self._lib(), "VIX")
        assert len(stored) == 4
        assert stored["close"].tolist() == self.JAN_CLOSES

    def test_non_daily_index_rejected_before_any_fetch(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        fetcher = self._fetcher(lmdb_storage)
        with pytest.raises(ValueError, match="index_us supports only resolution 1d"):
            fetcher.get_data(
                asset_type=AssetType.INDEX_US,
                provider="cboe",
                resolution=Resolution.ONE_HOUR,
                symbols=["VIX"],
                start=datetime(2024, 1, 2, tzinfo=timezone.utc),
                end=datetime(2024, 1, 3, tzinfo=timezone.utc),
            )


class TestRatesDataSemantics:
    """Real get_data path for RATES_US/1d through LMDB: close-only negative
    and zero rates survive, XNYS labels align, and non-session source rows
    do not enter the aligned store."""

    JAN_SESSIONS = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]
    JAN_RATES = [-0.05, 0.0, 0.10, 0.25]

    @staticmethod
    def _lib() -> str:
        return library_name(AssetType.RATES_US, Resolution.ONE_DAY, "fred")

    def _fetcher(self, storage: ArcticStorage) -> MarketDataFetcher:
        fetcher = _make_fetcher(storage)
        fetcher._config = ClientConfig(
            minio=MinioConfig(endpoint="unused", access_key="t", secret_key="t"),
            providers={"fred": FredConfig()},
        )
        mock_provider = _mock_provider()
        mock_provider.fetch.return_value = _index_bars(
            ["2024-01-01", *self.JAN_SESSIONS, "2024-01-06"],
            [0.5, *self.JAN_RATES, 0.5],
        )
        fetcher._providers._providers = {"fred": mock_provider}
        return fetcher

    def test_rates_readback_preserves_negative_close_only_rows(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        fetcher = self._fetcher(lmdb_storage)
        result = fetcher.get_data(
            asset_type=AssetType.RATES_US,
            provider="fred",
            resolution=Resolution.ONE_DAY,
            symbols=["DTB3"],
            start=datetime(2024, 1, 2, tzinfo=timezone.utc),
            end=datetime(2024, 1, 5, 23, 59, 59, 999999, tzinfo=timezone.utc),
        )
        assert [t.isoformat() for t in result.index] == [
            "2024-01-02T14:30:00+00:00",
            "2024-01-03T14:30:00+00:00",
            "2024-01-04T14:30:00+00:00",
            "2024-01-05T14:30:00+00:00",
        ]
        assert result[("DTB3", "close")].tolist() == self.JAN_RATES
        assert result[("DTB3", "volume")].eq(0.0).all()
        stored = lmdb_storage.read(self._lib(), "DTB3")
        assert stored is not None
        assert stored["close"].tolist() == self.JAN_RATES
        assert stored["volume"].eq(0.0).all()
        frames = lmdb_storage.arctic[self._lib()].list_versions("DTB3")
        assert len(frames) >= 1

    def test_non_daily_rates_rejected_before_any_fetch(
        self, lmdb_storage: ArcticStorage
    ) -> None:
        fetcher = self._fetcher(lmdb_storage)
        with pytest.raises(ValueError, match="rates_us supports only resolution 1d"):
            fetcher.get_data(
                asset_type=AssetType.RATES_US,
                provider="fred",
                resolution=Resolution.ONE_HOUR,
                symbols=["DTB3"],
                start=datetime(2024, 1, 2, tzinfo=timezone.utc),
                end=datetime(2024, 1, 3, tzinfo=timezone.utc),
            )
