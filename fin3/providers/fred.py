"""FRED CSV provider for the free daily risk-free rate series.

Serves daily **annualized percent rates** for ``DTB3`` (3-month Treasury bill
secondary market rate, discount basis) and ``SOFR`` (secured overnight
financing rate) from FRED's public ``fredgraph.csv`` endpoint. The endpoint is
keyless, unpaginated, and unversioned: one document per symbol, downloaded
whole and cached in memory for ``cache_ttl_seconds``.

Rows whose value is empty or FRED's ``.`` missing marker are omitted, never
coerced to zero. Rates may be negative (DTB3 was negative around 2015 and
2020), so negative values are preserved. Observed rate values are encoded in
the canonical close-only OHLCV shape (all four price fields carry the rate,
volume is real zero), matching the index close-only storage contract; direct
fetches keep source dates on their original UTC-midnight labels. The stored
library is aligned to the XNYS session grid by the standard fetch path, so
source dates on non-XNYS days are not stored in the aligned library.
"""

from __future__ import annotations

import io
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

import numpy as np
import pandas as pd
import structlog

from fin3.config.settings import FredConfig
from fin3.exceptions import (
    ProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
)
from fin3.providers import ProviderRegistry
from fin3.providers.base import DataProvider
from fin3.schemas import OHLCV_COLUMNS, AssetType, Resolution, empty_ohlcv
from fin3.utils.date_utils import ensure_utc

logger = structlog.get_logger(__name__)

_SUPPORTED_SYMBOLS = ("DTB3", "SOFR")
_DATE_FORMAT = "%Y-%m-%d"
_MISSING_MARKERS = frozenset({"", "."})


def _normalise(payload: bytes, symbol: str) -> pd.DataFrame:
    """Convert one FRED ``fredgraph.csv`` document into close-only OHLCV.

    The two-column CSV must be headed ``observation_date,<symbol>``. Dates
    parse exactly as ``%Y-%m-%d`` into UTC-midnight stamps; FRED missing
    markers (empty cell or ``.``) are omitted because they are not
    observations. Remaining values become float64 rates and may be negative or
    zero; malformed numbers, nonfinite values, duplicate dates, or
    out-of-order dates raise ``ProviderError``. A correctly headed zero-row
    CSV or one carrying only missing markers returns ``empty_ohlcv()``; a
    zero-byte, HTML, or otherwise non-CSV payload is malformed.
    """
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ProviderError(f"FRED payload is not valid UTF-8: {exc}") from exc
    if not text.strip():
        raise ProviderError(
            "FRED returned an empty payload (expected a CSV document)"
        )

    try:
        raw = pd.read_csv(
            io.StringIO(text),
            dtype=str,
            keep_default_na=False,
        )
    except (
        ValueError,
        TypeError,
        pd.errors.ParserError,
        pd.errors.EmptyDataError,
    ) as exc:
        raise ProviderError(
            f"FRED CSV is malformed (missing observation_date/{symbol} "
            f"headers or unparsable rows): {exc}"
        ) from exc

    expected_columns = ["observation_date", symbol]
    if list(raw.columns) != expected_columns:
        raise ProviderError(
            f"FRED CSV columns {list(raw.columns)} do not match expected "
            f"{expected_columns}"
        )
    if raw.empty:
        return empty_ohlcv()

    try:
        stamps = pd.DatetimeIndex(
            pd.to_datetime(raw["observation_date"], format=_DATE_FORMAT, utc=True)
        )
    except (ValueError, TypeError) as exc:
        raise ProviderError(
            f"FRED observation_date column has values outside {_DATE_FORMAT}: {exc}"
        ) from exc

    if stamps.has_duplicates:
        first_dup = stamps[stamps.duplicated()][0]
        raise ProviderError(
            f"FRED history contains duplicate dates (first: {first_dup.date()})"
        )
    if not stamps.is_monotonic_increasing:
        raise ProviderError("FRED history is not in ascending date order")

    raw_values = raw[symbol].astype(str).str.strip()
    missing_mask = raw_values.isin(_MISSING_MARKERS)
    if bool(missing_mask.all()):
        return empty_ohlcv()

    observed_raw = raw_values[~missing_mask]
    try:
        values = pd.to_numeric(observed_raw, errors="raise").to_numpy(dtype=float)
    except (ValueError, TypeError) as exc:
        raise ProviderError(
            f"FRED {symbol} column contains malformed numbers: {exc}"
        ) from exc
    if not np.isfinite(values).all():
        raise ProviderError(f"FRED {symbol} column contains nonfinite values")

    observed_stamps = stamps[~missing_mask.to_numpy()]
    frame = pd.DataFrame(
        {
            "open": values,
            "high": values,
            "low": values,
            "close": values,
            "volume": np.zeros(len(values), dtype="float64"),
        },
        index=pd.DatetimeIndex(observed_stamps),
    )
    frame.index.name = None
    return frame[list(OHLCV_COLUMNS)]


@ProviderRegistry.register("fred")
class FredProvider(DataProvider):
    """Fetches daily FRED rate series as close-only OHLCV frames.

    Accepts only the exact symbols ``DTB3``/``SOFR`` at
    ``Resolution.ONE_DAY`` with asset type ``AssetType.RATES_US`` (or
    ``None`` — MetadataStore discovery omits the asset type). Validation
    happens before any HTTP call. Full-history snapshots are shared between
    bounds and range fetches and reloaded once stale; failed reloads raise
    and never serve expired data as a fallback, and ``fetch`` returns copies
    so consumers cannot mutate the cached snapshot.
    """

    def __init__(self, config: FredConfig) -> None:
        """Initialise the provider from its source settings."""
        self._base_url = config.base_url.rstrip("/")
        self._timeout = config.timeout
        self._cache_ttl = config.cache_ttl_seconds
        self._cache: dict[str, tuple[float, pd.DataFrame]] = {}

    def _validate_symbol(self, symbol: str) -> None:
        if symbol not in _SUPPORTED_SYMBOLS:
            raise ProviderError(
                f"Unsupported symbol {symbol!r} for FRED; expected one of "
                f"{_SUPPORTED_SYMBOLS}"
            )

    def _validate_target(
        self,
        symbol: str,
        resolution: Resolution,
        asset_type: AssetType | None,
        start: datetime,
        end: datetime,
    ) -> None:
        self._validate_symbol(symbol)
        if resolution != Resolution.ONE_DAY:
            raise ProviderError(
                f"Unsupported resolution {resolution} for FRED; only 1d is supported"
            )
        if asset_type is not None and asset_type is not AssetType.RATES_US:
            raise ProviderError(
                f"Unsupported asset type {asset_type} for FRED; expected rates_us"
            )
        if ensure_utc(start) > ensure_utc(end):
            raise ProviderError("FRED start must not be after end")

    def _request(self, symbol: str) -> bytes:
        """Download one symbol's full-history CSV.

        Typed exception classification without retry or fallback policy;
        failures are never cached.
        """
        query = urllib.parse.urlencode({"id": symbol})
        separator = "&" if "?" in self._base_url else "?"
        url = f"{self._base_url}{separator}{query}"
        request = urllib.request.Request(url)
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as resp:
                payload = resp.read()
                return bytes(payload)
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise ProviderRateLimitError(
                    f"FRED rate limit (429) for {symbol}"
                ) from exc
            raise ProviderError(
                f"FRED HTTP {exc.code} for {symbol}: {exc.reason}"
            ) from exc
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, socket.timeout):
                raise ProviderTimeoutError(f"FRED timeout for {symbol}") from exc
            raise ProviderError(
                f"FRED network error for {symbol}: {exc.reason}"
            ) from exc
        except TimeoutError as exc:
            raise ProviderTimeoutError(f"FRED timeout for {symbol}") from exc

    def _history(self, symbol: str) -> pd.DataFrame:
        """Return the symbol's full normalized history snapshot."""
        entry = self._cache.get(symbol)
        if entry is not None and time.monotonic() < entry[0]:
            return entry[1]
        frame = _normalise(self._request(symbol), symbol)
        self._cache[symbol] = (time.monotonic() + self._cache_ttl, frame)
        return frame

    def fetch(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        resolution: Resolution,
        *,
        asset_type: AssetType | None = None,
        **kwargs: object,
    ) -> pd.DataFrame:
        """Fetch daily rate values for one symbol over ``[start, end]``."""
        self._validate_target(symbol, resolution, asset_type, start, end)
        history = self._history(symbol)
        if history.empty:
            logger.info("provider.empty", provider="fred", symbol=symbol)
            return empty_ohlcv()

        start_ts = ensure_utc(start).normalize()
        end_ts = ensure_utc(end).normalize()
        mask = (history.index >= start_ts) & (history.index <= end_ts)
        selected = history.loc[mask]
        if selected.empty:
            logger.info("provider.empty", provider="fred", symbol=symbol)
            return empty_ohlcv()

        logger.info("provider.fetched", provider="fred", symbol=symbol, rows=len(selected))
        return selected.copy()

    def estimate_cost(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        resolution: Resolution,
        *,
        asset_type: AssetType | None = None,
    ) -> float:
        """Return ``0.0`` after the same target validation as ``fetch``."""
        self._validate_target(symbol, resolution, asset_type, start, end)
        return 0.0

    def get_instrument_bounds(self, symbol: str) -> dict[str, datetime | None]:
        """Resolve lifecycle bounds from the full source history."""
        self._validate_symbol(symbol)
        history = self._history(symbol)
        if history.empty:
            return {"ipo_date": None, "delist_date": None}
        return {
            "ipo_date": history.index[0].to_pydatetime(),
            "delist_date": None,
        }
