# fin3

[![PyPI version](https://img.shields.io/pypi/v/fin3.svg)](https://pypi.org/project/fin3/)
[![Python versions](https://img.shields.io/pypi/pyversions/fin3.svg)](https://pypi.org/project/fin3/)
[![CI](https://github.com/nathanpt/fin3/actions/workflows/test.yml/badge.svg)](https://github.com/nathanpt/fin3/actions/workflows/test.yml)
[![Docs](https://github.com/nathanpt/fin3/actions/workflows/docs.yml/badge.svg)](https://github.com/nathanpt/fin3/actions/workflows/docs.yml)

**Declarative financial time-series data** — fetch, store, validate, and retrieve
OHLCV bars with production-grade integrity guarantees.

Ships with local Parquet (directly queryable by DuckDB and Polars) and
in-memory storage out of the box, plus optional [ArcticDB](https://arcticdb.io/)
(`fin3[arcticdb]`) for [MinIO](https://min.io/)/S3 and LMDB deployments, and
pluggable data providers.

<div class="grid" markdown>

[Get started :material-rocket-launch:](#quick-start){ .md-button .md-button--primary }
[API reference :material-api:](api/index.md){ .md-button }
[Usage guide :material-book-open:](USAGE.md){ .md-button }

</div>

---

## Why fin3

<div class="grid cards" markdown>

- :material-database-check: **Durable, canonical storage**

    ---

    OHLCV bars in local Parquet (`parquet://`, DuckDB/Polars-readable),
    in-memory (`mem://`), or optional ArcticDB (`fin3[arcticdb]`) on MinIO/S3
    or LMDB (`lmdb://`) with a single canonical schema and UTC-aligned
    timestamps. One file or symbol per ticker — no accidental clobbered writes.

- :material-calendar-clock: **Calendar-aligned by design**

    ---

    NYSE, CME, and 24/7 continuous calendars. Intraday bars snap to trading
    sessions; no-trade minutes become explicit null bars instead of gaps.

- :material-sync: **Incremental & idempotent**

    ---

    `get_data()` checks existing coverage and fetches only the gaps. Calling it
    twice for the same range is a no-op — no wasted API credits.

- :material-shield-check: **Two-stage validation**

    ---

    Structural checks on raw provider data, then strict NaN-semantics after
    calendar reindex. Bad data never lands in storage.

- :material-lock: **Concurrency-safe**

    ---

    `flock`-based per-symbol locking serializes concurrent fetches across
    processes — no double-fetch, no clobbered writes, auto-release on crash.

- :material-chart-box: **Auditable & observable**

    ---

    10+ vectorized integrity checks with HTML dashboards, plus opt-in resource
    monitoring (`monitor=True` for tmux pane, rich info bar, or CI summary).

- :material-swap-horizontal: **Multi-provider**

    ---

    Pluggable providers behind one registry: Databento for equities/futures,
    Massive (formerly Polygon.io) for paid US equities, Binance for crypto
    (free, keyless public klines), Yahoo Finance for free US equity/ETF data,
    Cboe (`VIX`/`VIX3M`) and FRED (`DTB3`/`SOFR`) for keyless daily series, plus
    EODHD historical EOD option chains via `OptionsDataFetcher`.

</div>

## Quick start

=== "1 · Install"

    ```bash
    # with pip
    pip install fin3

    # or with uv
    uv add fin3

    # optional storage & provider extras
    pip install "fin3[arcticdb]" "fin3[databento]" "fin3[yfinance]"
    pip install "fin3[all]"
    ```

    Binance, Massive, Cboe, FRED, and EODHD options use stdlib HTTP and need no
    provider-specific extra.

=== "2 · Try locally (zero infra)"

    No MinIO server, ArcticDB extra, or API key required — use local Parquet
    (`ClientConfig.from_parquet`) or in-memory (`ClientConfig.from_memory`)
    storage with a keyless provider:

    ```python
    from datetime import datetime, timezone
    from fin3 import AssetType, BinanceConfig, ClientConfig, MarketDataFetcher, Resolution

    config = ClientConfig.from_parquet(
        "./fin3-data",
        providers={"binance": BinanceConfig()},
    )
    fetcher = MarketDataFetcher(config)

    df = fetcher.get_data(
        asset_type=AssetType.CRYPTO,
        provider="binance",
        resolution=Resolution.ONE_DAY,
        symbols=["BTC-USD"],
        start=datetime(2024, 1, 1, tzinfo=timezone.utc),
        end=datetime(2024, 1, 31, tzinfo=timezone.utc),
    )
    ```

    Pass `monitor=True` to `MarketDataFetcher(...)` or `get_data(...)` to enable
    live resource monitoring panels.

=== "3 · Production (MinIO + `.env`)"

    Create a `.env` (or set environment variables):

    ```bash
    FIN3_MINIO__ENDPOINT=localhost:9000
    FIN3_MINIO__ACCESS_KEY=minioadmin
    FIN3_MINIO__SECRET_KEY=minioadmin
    FIN3_PROVIDERS__DATABENTO__PROVIDER_TYPE=databento
    FIN3_PROVIDERS__DATABENTO__API_KEY=db-your-key-here
    ```

    All settings use the `FIN3_` prefix with `__` as the nested delimiter (or
    set `FIN3_STORAGE_URI=lmdb://./fin3-data` / `mem://` to skip MinIO).

    ```python
    from datetime import datetime, timezone
    from fin3 import AssetType, ClientConfig, MarketDataFetcher, Resolution

    fetcher = MarketDataFetcher(ClientConfig.from_env())

    df = fetcher.get_data(
        asset_type=AssetType.EQUITY_US,
        provider="databento",
        resolution=Resolution.ONE_HOUR,
        symbols=["AAPL", "MSFT", "GOOG"],
        start=datetime(2024, 1, 1, tzinfo=timezone.utc),
        end=datetime(2024, 3, 31, tzinfo=timezone.utc),
        monitor=True,  # opt-in live/summary resource monitoring
    )
    ```

    Returns a clean, calendar-aligned `MultiIndex` DataFrame — ready to feed
    into any backtesting framework. Library usage does not mutate global logging
    (call `fin3.utils.logging.configure_logging()` explicitly if desired).

!!! tip "What you get back"
    A pandas DataFrame with a UTC `DatetimeIndex` and `MultiIndex` columns of
    `(symbol, field)` where fields are `open`, `high`, `low`, `close`, `volume`.
    Extract one symbol with `df["AAPL"]`, or a single series with
    `df[("AAPL", "close")]`.

---

## Explore

<div class="grid cards" markdown>

- :material-book-open: **Usage Guide**

    ---

    Installation, configuration, fetching data, crypto, futures, concurrency,
    monitoring, exception handling, and adding new providers.

    [:octicons-arrow-right-24: Open](USAGE.md)

- :material-api: **API Reference**

    ---

    Auto-generated reference for every public class and function across all
    modules.

    [:octicons-arrow-right-24: Open](api/index.md)

- :material-chart-line: **Data Sources**

    ---

    Provider comparison across Databento, Massive, Yahoo Finance, Binance,
    Cboe, FRED, and EODHD options, plus the Databento dataset cost analysis:
    XNAS.ITCH vs ARCX.PILLAR vs XNAS.BASIC vs EQUS.SUMMARY.

    [:octicons-arrow-right-24: Open](dataset-comparison.md)

</div>
