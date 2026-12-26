"""Tests for FredProvider with a stubbed urllib transport."""

from __future__ import annotations

import io
import socket
import urllib.error
from datetime import datetime, timezone
from typing import Callable
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from fin3.config.settings import FredConfig
from fin3.exceptions import (
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)
from fin3.providers.fred import FredProvider, _normalise
from fin3.schemas import OHLCV_COLUMNS, AssetType, Resolution, empty_ohlcv


def _csv(symbol: str, rows: list[tuple[str, str]]) -> bytes:
    body = "\n".join(f"{day},{value}" for day, value in rows)
    return f"observation_date,{symbol}\n{body}\n".encode()


DTB3_CSV = _csv(
    "DTB3",
    [
        ("2020-03-23", "0.30"),
        ("2020-03-24", "0.27"),
        ("2020-03-25", "-0.04"),
        ("2020-03-26", "-0.05"),
        ("2020-03-27", ""),
        ("2020-03-30", "0.10"),
    ],
)

SOFR_CSV = _csv(
    "SOFR",
    [
        ("2024-01-02", "5.31"),
        ("2024-01-03", "5.31"),
        ("2024-01-04", "."),
        ("2024-01-05", "5.30"),
    ],
)


class _Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def _transport(
    payload: bytes | Exception, calls: list[str] | None = None
) -> Callable[..., io.BytesIO]:
    def handler(request: object, timeout: object) -> io.BytesIO:
        if calls is not None:
            calls.append(request.full_url)  # type: ignore[attr-defined]
        if isinstance(payload, Exception):
            raise payload
        return io.BytesIO(payload)

    return handler


def _fetch(
    provider: FredProvider,
    start: str = "2020-03-23",
    end: str = "2020-03-30",
    symbol: str = "DTB3",
    resolution: Resolution = Resolution.ONE_DAY,
    asset_type: AssetType | None = AssetType.RATES_US,
) -> pd.DataFrame:
    return provider.fetch(
        symbol,
        datetime.fromisoformat(start).replace(tzinfo=timezone.utc),
        datetime.fromisoformat(end).replace(tzinfo=timezone.utc),
        resolution,
        asset_type=asset_type,
    )


class TestFetchEncoding:
    def test_close_only_encoding_preserves_negative_and_zero_rates(self) -> None:
        provider = FredProvider(FredConfig())
        with patch(
            "fin3.providers.fred.urllib.request.urlopen",
            side_effect=_transport(DTB3_CSV),
        ):
            df = _fetch(provider)
        assert list(df.columns) == list(OHLCV_COLUMNS)
        assert isinstance(df.index, pd.DatetimeIndex)
        assert str(df.index.tz) == "UTC"
        assert df.index.name is None
        assert df["close"].tolist() == [0.30, 0.27, -0.04, -0.05, 0.10]
        assert df["open"].tolist() == [0.30, 0.27, -0.04, -0.05, 0.10]
        assert df["high"].tolist() == [0.30, 0.27, -0.04, -0.05, 0.10]
        assert df["low"].tolist() == [0.30, 0.27, -0.04, -0.05, 0.10]
        assert (df["volume"] == 0.0).all()
        assert df["close"].dtype == np.dtype("float64")
        assert df.index[0] == pd.Timestamp("2020-03-23", tz="UTC")

    def test_missing_markers_are_omitted_not_zero_filled(self) -> None:
        provider = FredProvider(FredConfig())
        with patch(
            "fin3.providers.fred.urllib.request.urlopen",
            side_effect=_transport(SOFR_CSV),
        ):
            df = _fetch(provider, start="2024-01-02", end="2024-01-05", symbol="SOFR")
        assert [t.date().isoformat() for t in df.index] == [
            "2024-01-02",
            "2024-01-03",
            "2024-01-05",
        ]
        assert df["close"].tolist() == [5.31, 5.31, 5.30]

    def test_date_slice_is_inclusive_and_keeps_midnight_labels(self) -> None:
        provider = FredProvider(FredConfig())
        with patch(
            "fin3.providers.fred.urllib.request.urlopen",
            side_effect=_transport(DTB3_CSV),
        ):
            df = _fetch(provider, start="2020-03-24", end="2020-03-25")
        assert [t.date().isoformat() for t in df.index] == ["2020-03-24", "2020-03-25"]
        assert df["close"].tolist() == [0.27, -0.04]

    def test_range_outside_history_returns_empty(self) -> None:
        provider = FredProvider(FredConfig())
        with patch(
            "fin3.providers.fred.urllib.request.urlopen",
            side_effect=_transport(DTB3_CSV),
        ):
            df = _fetch(provider, start="1990-01-01", end="1990-12-31")
        pd.testing.assert_frame_equal(df, empty_ohlcv())

    def test_none_asset_type_is_accepted(self) -> None:
        provider = FredProvider(FredConfig())
        with patch(
            "fin3.providers.fred.urllib.request.urlopen",
            side_effect=_transport(DTB3_CSV),
        ):
            df = _fetch(provider, asset_type=None)
        assert len(df) == 5

    def test_extra_kwargs_are_tolerated(self) -> None:
        provider = FredProvider(FredConfig())
        with patch(
            "fin3.providers.fred.urllib.request.urlopen",
            side_effect=_transport(DTB3_CSV),
        ):
            df = provider.fetch(
                "DTB3",
                datetime(2020, 3, 23, tzinfo=timezone.utc),
                datetime(2020, 3, 24, tzinfo=timezone.utc),
                Resolution.ONE_DAY,
                asset_type=AssetType.RATES_US,
                some_future_kwarg="ignored",
            )
        assert len(df) == 2


class TestRequestRejection:
    def _rejects(
        self,
        symbol: str = "DTB3",
        resolution: Resolution = Resolution.ONE_DAY,
        asset_type: AssetType | None = AssetType.RATES_US,
        start: str = "2020-03-23",
        end: str = "2020-03-30",
        match: str = "",
    ) -> None:
        provider = FredProvider(FredConfig())

        def explode(request: object, timeout: object) -> None:
            raise AssertionError("HTTP must not be attempted for invalid targets")

        with patch(
            "fin3.providers.fred.urllib.request.urlopen", side_effect=explode
        ), pytest.raises(ProviderError, match=match):
            _fetch(
                provider,
                start=start,
                end=end,
                symbol=symbol,
                resolution=resolution,
                asset_type=asset_type,
            )

    def test_unsupported_symbol_rejected(self) -> None:
        self._rejects(symbol="DFF", match="Unsupported symbol")
        self._rejects(symbol="dtb3", match="Unsupported symbol")

    def test_non_daily_resolution_rejected(self) -> None:
        self._rejects(resolution=Resolution.ONE_HOUR, match="only 1d is supported")

    def test_wrong_asset_type_rejected(self) -> None:
        self._rejects(asset_type=AssetType.INDEX_US, match="expected rates_us")
        self._rejects(asset_type=AssetType.EQUITY_US, match="expected rates_us")

    def test_inverted_range_rejected(self) -> None:
        self._rejects(start="2020-03-30", end="2020-03-23", match="must not be after")


class TestTransportErrors:
    def test_http_429_is_rate_limit(self) -> None:
        provider = FredProvider(FredConfig())
        error = urllib.error.HTTPError(
            "url", 429, "Too Many Requests", None, io.BytesIO(b"")
        )
        with patch(
            "fin3.providers.fred.urllib.request.urlopen",
            side_effect=_transport(error),
        ), pytest.raises(ProviderRateLimitError):
            _fetch(provider)

    def test_http_404_carries_status_and_symbol(self) -> None:
        provider = FredProvider(FredConfig())
        error = urllib.error.HTTPError(
            "url", 404, "Not Found", None, io.BytesIO(b"gone")
        )
        with patch(
            "fin3.providers.fred.urllib.request.urlopen",
            side_effect=_transport(error),
        ), pytest.raises(ProviderError, match=r"HTTP 404 for DTB3: Not Found"):
            _fetch(provider)

    def test_url_wrapped_socket_timeout_is_timeout_error(self) -> None:
        provider = FredProvider(FredConfig())
        error = urllib.error.URLError(socket.timeout("timed out"))
        with patch(
            "fin3.providers.fred.urllib.request.urlopen",
            side_effect=_transport(error),
        ), pytest.raises(ProviderTimeoutError):
            _fetch(provider)

    def test_direct_socket_timeout_is_timeout_error(self) -> None:
        provider = FredProvider(FredConfig())
        with patch(
            "fin3.providers.fred.urllib.request.urlopen",
            side_effect=_transport(TimeoutError("read timed out")),
        ), pytest.raises(ProviderTimeoutError):
            _fetch(provider)

    def test_other_url_error_is_provider_error(self) -> None:
        provider = FredProvider(FredConfig())
        with patch(
            "fin3.providers.fred.urllib.request.urlopen",
            side_effect=_transport(urllib.error.URLError("connection refused")),
        ), pytest.raises(ProviderError, match="connection refused"):
            _fetch(provider)


class TestHistoryCache:
    def test_one_download_shared_across_bounds_and_ranges(self) -> None:
        calls: list[str] = []
        provider = FredProvider(FredConfig())
        with patch(
            "fin3.providers.fred.urllib.request.urlopen",
            side_effect=_transport(DTB3_CSV, calls),
        ):
            bounds = provider.get_instrument_bounds("DTB3")
            first = _fetch(provider, start="2020-03-24", end="2020-03-25")
            second = _fetch(provider, start="2020-03-26", end="2020-03-27")
        assert bounds == {
            "ipo_date": datetime(2020, 3, 23, tzinfo=timezone.utc),
            "delist_date": None,
        }
        assert len(first) == 2 and len(second) == 1
        assert len(calls) == 1
        assert calls[0].endswith("?id=DTB3")

    def test_request_uses_library_default_user_agent(self) -> None:
        seen: dict[str, object] = {}

        def handler(request: object, timeout: object) -> io.BytesIO:
            seen.update(dict(request.headers))  # type: ignore[attr-defined]
            return io.BytesIO(DTB3_CSV)

        provider = FredProvider(FredConfig())
        with patch(
            "fin3.providers.fred.urllib.request.urlopen", side_effect=handler
        ):
            _fetch(provider)
        assert not seen.get("User-agent") or str(seen.get("User-agent")).startswith(
            "Python-urllib/"
        )

    def test_ttl_expiry_triggers_reload(self) -> None:
        calls: list[str] = []
        clock = _Clock()
        provider = FredProvider(FredConfig(cache_ttl_seconds=300.0))
        with patch(
            "fin3.providers.fred.urllib.request.urlopen",
            side_effect=_transport(DTB3_CSV, calls),
        ), patch("fin3.providers.fred.time.monotonic", clock):
            _fetch(provider)
            assert len(calls) == 1
            clock.now += 299.0
            _fetch(provider)
            assert len(calls) == 1
            clock.now += 2.0
            _fetch(provider)
            assert len(calls) == 2

    def test_failed_reload_never_serves_stale_data(self) -> None:
        calls: list[str] = []
        clock = _Clock()
        provider = FredProvider(FredConfig(cache_ttl_seconds=300.0))
        with patch(
            "fin3.providers.fred.urllib.request.urlopen",
            side_effect=_transport(DTB3_CSV, calls),
        ), patch("fin3.providers.fred.time.monotonic", clock):
            _fetch(provider)
            clock.now += 301.0
            with patch(
                "fin3.providers.fred.urllib.request.urlopen",
                side_effect=_transport(urllib.error.URLError("source down")),
            ), pytest.raises(ProviderError, match="source down"):
                _fetch(provider)
            with patch(
                "fin3.providers.fred.urllib.request.urlopen",
                side_effect=_transport(DTB3_CSV, calls),
            ):
                df = _fetch(provider)
            assert len(df) == 5

    def test_returned_slices_are_mutation_isolated(self) -> None:
        provider = FredProvider(FredConfig())
        with patch(
            "fin3.providers.fred.urllib.request.urlopen",
            side_effect=_transport(DTB3_CSV),
        ):
            df = _fetch(provider)
            df.iloc[0, df.columns.get_loc("close")] = 999.0
            again = _fetch(provider)
        assert again["close"].iloc[0] == 0.30

    def test_empty_history_is_cached_not_refetched(self) -> None:
        calls: list[str] = []
        provider = FredProvider(FredConfig())
        with patch(
            "fin3.providers.fred.urllib.request.urlopen",
            side_effect=_transport(b"observation_date,DTB3\n", calls),
        ):
            first = _fetch(provider)
            second = _fetch(provider)
        pd.testing.assert_frame_equal(first, empty_ohlcv())
        pd.testing.assert_frame_equal(second, empty_ohlcv())
        assert len(calls) == 1


class TestBoundsAndCost:
    def test_empty_valid_source_bounds_are_none(self) -> None:
        provider = FredProvider(FredConfig())
        with patch(
            "fin3.providers.fred.urllib.request.urlopen",
            side_effect=_transport(b"observation_date,DTB3\n"),
        ):
            bounds = provider.get_instrument_bounds("DTB3")
        assert bounds == {"ipo_date": None, "delist_date": None}

    def test_bounds_reject_unknown_symbols(self) -> None:
        provider = FredProvider(FredConfig())
        with pytest.raises(ProviderError, match="Unsupported symbol"):
            provider.get_instrument_bounds("VIX")

    def test_estimate_cost_is_zero_without_http(self) -> None:
        provider = FredProvider(FredConfig())

        def explode(request: object, timeout: object) -> None:
            raise AssertionError("estimate_cost must not touch the network")

        with patch(
            "fin3.providers.fred.urllib.request.urlopen", side_effect=explode
        ):
            cost = provider.estimate_cost(
                "DTB3",
                datetime(2020, 3, 23, tzinfo=timezone.utc),
                datetime(2020, 3, 30, tzinfo=timezone.utc),
                Resolution.ONE_DAY,
                asset_type=AssetType.RATES_US,
            )
        assert cost == 0.0

    def test_estimate_cost_validates_target(self) -> None:
        provider = FredProvider(FredConfig())
        with pytest.raises(ProviderError, match="Unsupported symbol"):
            provider.estimate_cost(
                "DFF",
                datetime(2020, 3, 23, tzinfo=timezone.utc),
                datetime(2020, 3, 30, tzinfo=timezone.utc),
                Resolution.ONE_DAY,
            )


class TestNormalise:
    def test_zero_row_correctly_headed_csv_is_empty(self) -> None:
        df = _normalise(b"observation_date,DTB3\n", "DTB3")
        pd.testing.assert_frame_equal(df, empty_ohlcv())

    def test_missing_only_rows_return_empty(self) -> None:
        df = _normalise(b"observation_date,DTB3\n2020-03-25,\n2020-03-26,.\n", "DTB3")
        pd.testing.assert_frame_equal(df, empty_ohlcv())

    @pytest.mark.parametrize(
        ("label", "payload"),
        [
            ("html", b"<html><body>error</body></html>"),
            ("zero-byte", b""),
            ("whitespace", b"   \n"),
            ("wrong-symbol-header", b"observation_date,SOFR\n2020-03-25,1.0\n"),
            ("missing-column", b"observation_date\n2020-03-25\n"),
            ("bad-date-format", b"observation_date,DTB3\n03/25/2020,1.0\n"),
            ("bad-number", b"observation_date,DTB3\n2020-03-25,n/a\n"),
            ("nan-token", b"observation_date,DTB3\n2020-03-25,NaN\n"),
            ("inf-number", b"observation_date,DTB3\n2020-03-25,inf\n"),
            (
                "duplicate-dates",
                b"observation_date,DTB3\n2020-03-25,1.0\n2020-03-25,1.1\n",
            ),
            (
                "out-of-order",
                b"observation_date,DTB3\n2020-03-26,1.0\n2020-03-25,1.1\n",
            ),
        ],
    )
    def test_malformed_payloads_raise(self, label: str, payload: bytes) -> None:
        with pytest.raises(ProviderError):
            _normalise(payload, "DTB3")

    def test_config_rejects_non_https_base_url(self) -> None:
        with pytest.raises(ValueError, match="HTTPS"):
            FredConfig(base_url="http://fred.stlouisfed.org/graph/fredgraph.csv")
