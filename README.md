# fin3

[![PyPI version](https://img.shields.io/pypi/v/fin3.svg)](https://pypi.org/project/fin3/)
[![Python versions](https://img.shields.io/pypi/pyversions/fin3.svg)](https://pypi.org/project/fin3/)
[![CI](https://github.com/nathanpt/fin3/actions/workflows/test.yml/badge.svg)](https://github.com/nathanpt/fin3/actions/workflows/test.yml)
[![Docs](https://github.com/nathanpt/fin3/actions/workflows/docs.yml/badge.svg)](https://nathanpt.github.io/fin3/)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](https://github.com/nathanpt/fin3/blob/main/LICENSE)

Financial time-series data library for downloading, normalizing, validating,
storing, and retrieving OHLCV bars as pandas DataFrames. Ships with
zero-infrastructure local Parquet (`pyarrow`, directly queryable by DuckDB and
Polars) and in-memory storage out of the box, plus optional
[ArcticDB](https://arcticdb.io/) (`fin3[arcticdb]`) for
[MinIO](https://min.io/)/S3 and LMDB deployments, with Databento, Binance,
Yahoo Finance, Massive (formerly Polygon.io), Cboe, FRED, and EODHD options
provider implementations.

Maintained by [Nathan Peet](https://github.com/nathanpt). fin3 is a
data-preparation library, not a live trading or investment-performance system.

## Implemented functionality

- Canonical OHLCV columns (`open`, `high`, `low`, `close`, `volume`) with UTC timestamps.
- Exchange-session and continuous calendars, gap detection, incremental fetching,
  and calendar alignment.
- Pluggable storage backends (`StorageBackend`): local Parquet (`parquet://`,
  directly readable by DuckDB/Polars/pandas) and pure in-memory (`mem://`) out
  of the box, plus optional ArcticDB (`fin3[arcticdb]`) for MinIO/S3 and local
  LMDB (`lmdb://`).
- Raw-provider and post-alignment validation, metadata bootstrap, and per-symbol
  cross-process file locking.
- Integrity auditing, HTML inspection reports, defragmentation, and resource monitoring.
- Declarative YAML/JSON dataset manifests with an installed `fin3` command
  (`ensure`, `sync`, and read-only `status`), including dry-run previews and
  drift detection.
- Standalone download, audit, inspection, and Databento normalization scripts.

These are implemented capabilities, not a guarantee of error-free data or universal
provider/asset coverage. Data availability, licensing, entitlements, and rate limits
remain subject to each source.

### Provider status

The providers below are implemented and registered. Verification notes link to
recorded live checks where available; data availability, licensing, entitlements,
and rate limits remain subject to each source.

| Provider key | Implemented scope | Verification and limitations |
|---|---|---|
| `databento` | Historical OHLCV via the Databento SDK; dataset selection, normalization, retry/backoff, and cost estimates | Requires the `databento` extra, an API key, and applicable data entitlements. Historical documentation audits did not run a paid download. |
| `binance` | Public spot klines, pagination, retry/backoff, listing-bound probe; `BTC-USD` maps to `BTCUSDT` | [PR #1](https://github.com/nathanpt/fin3/pull/1) records live daily/hourly/minute downloads, including pagination. Some regions block the default host; `BinanceConfig.base_url` is configurable. USDT quotes are not USD quotes. |
| `yahoo` | Yahoo Finance OHLCV through optional `yfinance`; raw prices by default, retry/backoff, lifecycle probe | [PR #3](https://github.com/nathanpt/fin3/pull/3) records live equity and crypto downloads. Unofficial, rate-limited research source with restricted intraday history; not a sole production data source. `4h` uses hourly data and core aggregation, not native Yahoo 4h bars. |
| `massive` | Massive/Polygon REST aggregates; US-equity-focused configuration, native 4h bars, cursor pagination, raw prices by default | [PR #4](https://github.com/nathanpt/fin3/pull/4) added the implementation; [PR #5](https://github.com/nathanpt/fin3/pull/5) records live daily/minute data, pagination, and rate-limit handling. Requires an API key; history and access depend on plan. Lifecycle bounds can reflect the plan's history boundary rather than the true listing date. |
| `cboe` | Daily close levels (`AssetType.INDEX_US`, `Resolution.ONE_DAY`) for `VIX` and `VIX3M` from Cboe full-history CSVs, aligned to the NYSE (`XNYS`) calendar | Free, keyless stdlib HTTP source; observed closes fill all four OHLC fields with `volume=0.0`. Personal, non-commercial research use under Cboe website terms; do not redistribute. |
| `fred` | Daily annualized percent rates (`AssetType.INDEX_US`, `Resolution.ONE_DAY`) for `DTB3` and `SOFR` from FRED `fredgraph.csv`, aligned to `XNYS` | Free, keyless stdlib HTTP source; observed rates fill all four OHLC fields with `volume=0.0`, preserving negative rates and omitting `.` missing markers. |
| `eodhd_options` | Historical US equity/ETF EOD option chains via `OptionsDataFetcher` (`options-eod-eodhd`, separate from OHLCV `MarketDataFetcher`) | Requires an EODHD API key for `backfill()` (reads are keyless); enforces `per_run_max_requests`. See [options-eodhd.md](https://nathanpt.github.io/fin3/options-eodhd/) for schema and caveats (e.g. `multiplier` is always NaN). |

`max_cost` checks provider-reported estimates before fetching. Databento queries
its cost API; keyless providers (`binance`, `yahoo`, `cboe`, `fred`) and
subscription-based `massive` report zero, while `eodhd_options` uses a per-run
request cap (`per_run_max_requests`) via `OptionsDataFetcher`. **A zero estimate
does not make subscriptions or entitlements free, and `max_cost` does not cap
Massive subscription charges.**

## Quick start

Requires Python 3.11+. Install from PyPI:

```bash
pip install fin3
# or with uv:
uv add fin3
```

Add optional storage or provider extras as needed:

```bash
pip install "fin3[arcticdb]"    # ArcticDB storage (MinIO/S3 and local LMDB)
pip install "fin3[databento]"   # Databento SDK
pip install "fin3[yfinance]"    # Yahoo Finance via yfinance
pip install "fin3[all]"         # All optional storage + provider extras
```

Binance, Massive, Cboe, FRED, and EODHD options use stdlib HTTP and need no
provider-specific extra.

**From source (contributors):**

```bash
git clone https://github.com/nathanpt/fin3.git
cd fin3
uv sync --all-extras
```

### Local quick start (no MinIO, ArcticDB, or API key required)

Start with local Parquet storage (`ClientConfig.from_parquet`) or ephemeral
in-memory storage (`ClientConfig.from_memory`) and a keyless provider such as
`binance`, `cboe`, or `fred`:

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
btc = df["BTC-USD"]
closes = df[("BTC-USD", "close")]
```

Stored files live at `./fin3-data/<library>/<symbol>.parquet` and can be
queried directly with pandas, Polars, or DuckDB (for example,
`SELECT * FROM read_parquet('./fin3-data/crypto-1d-binance/BTC-USD.parquet')`).
Local storage can also be configured through
`FIN3_STORAGE_URI=parquet://./fin3-data` or `FIN3_STORAGE_URI=mem://` (or
`lmdb://./fin3-data` with `fin3[arcticdb]`) without running MinIO.

### Production setup (MinIO + `.env`, requires `fin3[arcticdb]`)

For shared S3-compatible storage, point an uncommitted `.env` file at your MinIO
instance and supply provider credentials (the storage credentials below are
development placeholders — do not use placeholders in production):

```dotenv
FIN3_MINIO__ENDPOINT=localhost:9000
FIN3_MINIO__ACCESS_KEY=minioadmin
FIN3_MINIO__SECRET_KEY=minioadmin
FIN3_PROVIDERS__DATABENTO__PROVIDER_TYPE=databento
FIN3_PROVIDERS__DATABENTO__API_KEY=db-your-key-here
```

Then load settings with `ClientConfig.from_env()` (the call below performs
network requests and may incur Databento charges — verify symbols, dates,
dataset, and entitlements for your account first):

```python
from datetime import datetime, timezone

from fin3 import AssetType, ClientConfig, MarketDataFetcher, Resolution

fetcher = MarketDataFetcher(ClientConfig.from_env())
df = fetcher.get_data(
    asset_type=AssetType.EQUITY_US,
    provider="databento",
    resolution=Resolution.ONE_MINUTE,
    symbols=["AAPL"],
    start=datetime(2024, 1, 2, tzinfo=timezone.utc),
    end=datetime(2024, 1, 2, 23, 59, tzinfo=timezone.utc),
)
aapl = df["AAPL"]
closes = df[("AAPL", "close")]
```

Library usage (`MarketDataFetcher(...)`) does **not** mutate global logging;
call `fin3.utils.logging.configure_logging()` explicitly if you want fin3's
structlog setup (the `fin3` CLI still configures logging automatically).
`ResourceTracker` terminal/tmux monitoring is **opt-in** (`monitor=False` by
default); pass `monitor=True` to `MarketDataFetcher(..., monitor=True)` or
`get_data(..., monitor=True)` to enable live panels and summary output.

See the [usage guide](https://nathanpt.github.io/fin3/USAGE/) for storage configuration, logging,
monitoring, and all supported providers.

`get_data()` checks existing coverage, fetches missing ranges, validates raw data,
aligns bars to a calendar, validates again, and writes to ArcticDB before returning
a symbol/field MultiIndex DataFrame. Library names follow
`{asset_prefix}-{resolution}-{provider}`, for example `equities-1m-databento` or
`crypto-1h-binance`. Missing in-session bars are represented by NaN OHLC and zero
volume. Trading sessions depend on the asset calendar and daylight-saving time;
NYSE hours are not a fixed UTC interval year-round.

A request whose range is already fully covered is served from storage alone:
no provider configuration or provider extra is needed, and no provider calls
are made. The provider is required only when a gap would actually be fetched —
without one, `get_data()` raises `ConfigurationError` naming the provider and
the environment variable to set. A configured provider whose SDK extra is not
installed does not break construction; it fails only if a fetch needs it.

## Standalone tools

The installed `fin3` command drives the declarative manifest workflow
(`fin3 ensure`, `fin3 sync`, and read-only `fin3 status`; see the
[usage guide](https://nathanpt.github.io/fin3/USAGE/)).
The scripts below remain standalone: run them from the checkout with
`uv run python scripts/<name>.py --help` before using them.
Some commands download paid data or modify storage; review their options first.

| Script | Purpose |
|---|---|
| [download_symbols.py](https://github.com/nathanpt/fin3/blob/main/scripts/download_symbols.py) | Download data for multiple symbols with cost estimation |
| [audit_library.py](https://github.com/nathanpt/fin3/blob/main/scripts/audit_library.py) | Integrity checks and HTML dashboard |
| [inspect_library.py](https://github.com/nathanpt/fin3/blob/main/scripts/inspect_library.py) | Per-symbol library overview and HTML reports |
| [defragment_library.py](https://github.com/nathanpt/fin3/blob/main/scripts/defragment_library.py) | Compact ArcticDB segments, with dry-run support |
| [normalize_databento.py](https://github.com/nathanpt/fin3/blob/main/scripts/normalize_databento.py) | Convert raw Databento parquet to canonical schema |
| [fix_meta_rename.py](https://github.com/nathanpt/fin3/blob/main/scripts/fix_meta_rename.py) | Handle the FB-to-META symbol rename gap |

## Planned

- High-level `DataManager` retrieval, alignment, and multi-format output API.
- Additional providers (for example ThetaData) beyond the seven currently implemented.

## Documentation and development

- [Usage guide](https://nathanpt.github.io/fin3/USAGE/): installation,
  configuration, fetching, concurrency, logging, monitoring, exceptions, and
  adding providers.
- [Options EOD chains](https://nathanpt.github.io/fin3/options-eodhd/): EODHD
  historical option chains via `OptionsDataFetcher`.
- [Provider comparison](https://nathanpt.github.io/fin3/dataset-comparison/).
- [API reference](https://nathanpt.github.io/fin3/api/).
- [Resource monitoring notes](https://nathanpt.github.io/fin3/resource-monitoring-notes/).
- [Source code and issue tracker](https://github.com/nathanpt/fin3).

```bash
uv sync --all-extras
uv run pytest tests/ -m "not integration"
uv run ruff check .
uv run mypy fin3/
uv run python scripts/verify.py all
```

`scripts/verify.py all` runs the offline end-to-end checks for the CLI,
manifest planning, and idempotent covered-range reads. Live integration tests
require explicit opt-in (`-m integration`) and relevant API keys or
infrastructure; mocked tests alone do not establish live provider compatibility.
Do not point validation runs at production stores.

## License

Copyright 2026 Nathan Peet.

Licensed under the [Apache License, Version 2.0](https://github.com/nathanpt/fin3/blob/main/LICENSE).
The license covers this repository's code; it does not grant rights to
redistribute third-party market data or replace provider agreements.
