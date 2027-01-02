"""Shared data schemas, enums, and constants."""

from __future__ import annotations

from enum import Enum
from functools import lru_cache
from typing import TYPE_CHECKING

import pandas as pd

if TYPE_CHECKING:
    from fin3.calendar.exchange import CalendarStrategy

from fin3.options_schemas import options_library_for_provider

OHLCV_COLUMNS = ("open", "high", "low", "close", "volume")
"""Tuple of canonical OHLCV column names used throughout fin3."""


def empty_ohlcv() -> pd.DataFrame:
    """Return an empty OHLCV DataFrame with the canonical schema."""
    return pd.DataFrame(
        columns=list(OHLCV_COLUMNS),
        index=pd.DatetimeIndex([], tz="UTC"),
    )


class AssetType(str, Enum):
    """Financial asset type used for calendar selection and schema routing.

    Each asset type maps to a calendar strategy (NYSE, CME, or 24/7 continuous)
    and a MIC code used for exchange-calendar alignment.
    """

    EQUITY_US = "equity_us"
    CRYPTO = "crypto"
    FUTURES = "futures"
    INDEX_US = "index_us"
    RATES_US = "rates_us"
    OPTIONS = "options"

    @property
    def calendar_strategy(self) -> CalendarStrategy:
        """Return the appropriate calendar strategy for this asset type.

        Returns an ``ExchangeCalendarStrategy`` for exchange-traded assets
        (NYSE for equities, CME for futures) or a
        ``ContinuousCalendarStrategy`` for crypto (24/7 trading).
        """
        return _calendar_strategy(self)

    @property
    def mic_code(self) -> str | None:
        """Return the MIC code for exchange-based assets, or None for continuous."""
        mapping: dict[AssetType, str | None] = {
            AssetType.EQUITY_US: "XNYS",
            AssetType.CRYPTO: None,
            AssetType.FUTURES: "CME",
            # XNYS is an explicit equity-session alignment proxy for US index
            # levels: it provides holiday/session labels so close levels land
            # on equity-session stamps. It is NOT a claim that the index
            # trades on NYSE.
            AssetType.INDEX_US: "XNYS",
            # XNYS is an explicit equity-session alignment proxy for US rate
            # series; it is NOT a claim that the rate publishes only on
            # sessions or that its source calendar is NYSE.
            AssetType.RATES_US: "XNYS",
            # XNYS for options is ONLY a session-label proxy used to classify
            # whether an observation date looks like an equity session. It is
            # NOT an options closing-time claim and never reindexes chains
            # onto its grid; non-session source dates are retained and flagged.
            AssetType.OPTIONS: "XNYS",
        }
        return mapping[self]


@lru_cache(maxsize=None)
def _calendar_strategy(asset_type: AssetType) -> CalendarStrategy:
    from fin3.calendar.exchange import (
        ContinuousCalendarStrategy,
        ExchangeCalendarStrategy,
    )

    mic = asset_type.mic_code
    if mic is None:
        return ContinuousCalendarStrategy()
    return ExchangeCalendarStrategy(mic)


class Resolution(str, Enum):
    """OHLCV bar resolution / aggregation interval.

    Maps to timedelta aliases accepted by ``pandas.date_range``.
    Used throughout fin3 for calendar grid generation and library naming.
    """

    ONE_MINUTE = "1m"
    FIVE_MINUTE = "5m"
    FIFTEEN_MINUTE = "15m"
    ONE_HOUR = "1h"
    FOUR_HOUR = "4h"
    ONE_DAY = "1d"

    @property
    def timedelta_alias(self) -> str:
        """Return the pandas-compatible timedelta alias (e.g. ``1min``, ``1h``, ``1D``)."""
        mapping: dict[Resolution, str] = {
            Resolution.ONE_MINUTE: "1min",
            Resolution.FIVE_MINUTE: "5min",
            Resolution.FIFTEEN_MINUTE: "15min",
            Resolution.ONE_HOUR: "1h",
            Resolution.FOUR_HOUR: "4h",
            Resolution.ONE_DAY: "1D",
        }
        return mapping[self]


def library_name(asset_type: AssetType, resolution: Resolution, provider: str) -> str:
    """Build the ArcticDB library/bucket name: ``{asset_type}-{resolution}-{provider}``.

    Convention matches existing MinIO buckets: ``equities-1m-databento``,
    ``crypto-1m-binance``, etc. Options EOD is fixed:
    ``(ONE_DAY, "eodhd_options")`` maps to ``options-eod-eodhd``; every other
    options combination is an error. Unmapped asset types raise — no silent
    enum-value fallback.
    """
    if asset_type is AssetType.OPTIONS:
        if resolution is Resolution.ONE_DAY:
            try:
                return options_library_for_provider(provider)
            except ValueError:
                pass
        raise ValueError(
            "options EOD uses provider eodhd_options or orats_eod and "
            "OptionsDataFetcher"
        )
    _ASSET_PREFIX: dict[AssetType, str] = {
        AssetType.EQUITY_US: "equities",
        AssetType.CRYPTO: "crypto",
        AssetType.FUTURES: "futures",
        AssetType.INDEX_US: "indices",
        AssetType.RATES_US: "rates",
    }
    if asset_type not in _ASSET_PREFIX:
        raise ValueError(f"unsupported asset type {asset_type.value!r} for bar libraries")
    prefix = _ASSET_PREFIX[asset_type]
    return f"{prefix}-{resolution.value}-{provider}"


def observation_mask(
    df: pd.DataFrame, *, asset_type: AssetType | None = None
) -> pd.Series:
    """Return the boolean mask of observed (non-padding) bars in *df*.

    Close-only observations (US indexes and US rate series) are identified by
    a populated ``close``: published index levels and rate values legitimately
    carry volume 0, so volume cannot distinguish an observation from
    synthesized padding there. Every other — and the default — context keeps
    the traded-volume convention: ``volume > 0``.

    Call only after the required columns (``close``/``volume``) are
    established on *df*.

    Options chains are never padded, so an observation mask does not exist
    for them: :func:`AssetType.OPTIONS` raises.
    """
    if asset_type is AssetType.OPTIONS:
        raise ValueError("options data requires validate_chain_frame")
    if asset_type in (AssetType.INDEX_US, AssetType.RATES_US):
        return df["close"].notna()
    return df["volume"] > 0


METADATA_LIBRARY = "fin3-metadata"
"""Name of the ArcticDB library used for per-symbol lifecycle metadata."""
