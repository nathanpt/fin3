# fin3 Usage Guide

## Installation

Requires Python 3.11+. Install `fin3` from PyPI:

```bash
pip install fin3
# or with uv:
uv pip install fin3
```

Install optional storage or provider extras as needed:

```bash
pip install "fin3[arcticdb]"    # ArcticDB storage (MinIO/S3 and local LMDB)
pip install "fin3[databento]"   # Databento SDK
pip install "fin3[yfinance]"    # Yahoo Finance via yfinance
pip install "fin3[all]"         # All optional storage + provider extras
```

Binance, Massive, Cboe, FRED, and EODHD options use stdlib HTTP and require no
provider-specific extra.

### As a dependency in `pyproject.toml`

```toml
[project]
dependencies = [
    "fin3[databento]",
]
```

### From git or local source (development)

```bash
# Editable install from a local checkout:
uv pip install -e /path/to/fin3
uv pip install -e "/path/to/fin3[databento]"

# Directly from GitHub:
uv pip install "git+https://github.com/nathanpt/fin3.git"
uv pip install "fin3[databento] @ git+https://github.com/nathanpt/fin3.git"
```

---

## Prerequisites

- **Storage backend** — choose either:
    - **Local Parquet or in-memory storage** (zero infrastructure, no ArcticDB
      required): use `ClientConfig.from_parquet("./fin3-data", ...)`,
      `ClientConfig.from_memory(...)`, or
      `FIN3_STORAGE_URI=parquet://./fin3-data` / `FIN3_STORAGE_URI=mem://`.
      Parquet files live at `<root>/<library>/<symbol>.parquet` and can be
      queried directly by DuckDB, Polars, or pandas.
    - **ArcticDB on MinIO / S3 or local LMDB** (requires `pip install "fin3[arcticdb]"`):
      use `FIN3_MINIO__*` or `ClientConfig.from_lmdb("./fin3-data", ...)`.
- A **data provider** — pick one or more:
    - **Databento** for institutional-grade equities/futures (paid; requires
      `fin3[databento]`)
    - **Massive** (formerly Polygon.io) for paid US-equity OHLCV with a free
      tier (consolidated across all NMS exchanges + dark pools + FINRA + OTC)
    - **Binance** for crypto (free, keyless public klines)
    - **Yahoo Finance** (`yfinance`) as a free, keyless alternative for US
      equities and ETFs (unofficial scraper; requires `fin3[yfinance]`)
    - **Cboe** for free, keyless daily volatility index closes (`VIX`, `VIX3M`)
    - **FRED** for free, keyless daily risk-free rate series (`DTB3`, `SOFR`)
    - **EODHD options** for historical US equity/ETF EOD option chains via
      `OptionsDataFetcher` (keyed for `backfill()`, keyless for reads; see
      [Options EOD chains](options-eodhd.md))

Provider configuration is only needed for gap-filling: `get_data()` over a
range already fully covered in storage works with storage configuration alone
(and without any provider extra installed). When a fetch would be required
and no provider is configured, it raises `ConfigurationError` naming the
provider and the variable to set. A configured provider whose SDK extra is
missing fails at first use, not at construction.

## Setup

### Local zero-infrastructure setup (no MinIO or ArcticDB required)

For local scripts, notebooks, or quick experiments, store bars in local Parquet
files (`ParquetStorage`) or an ephemeral in-memory store (`MemoryStorage`):

```python
from fin3 import BinanceConfig, ClientConfig, MarketDataFetcher

# Persistent local Parquet store (directly readable by DuckDB / Polars / pandas)
config = ClientConfig.from_parquet(
    "./fin3-data",
    providers={"binance": BinanceConfig()},
)
fetcher = MarketDataFetcher(config)

# Or volatile in-memory store (great for tests / scratch work)
mem_config = ClientConfig.from_memory(providers={"binance": BinanceConfig()})
mem_fetcher = MarketDataFetcher(mem_config)
```

You can also configure local storage via `.env` or environment variables using
`FIN3_STORAGE_URI`:

```bash
FIN3_STORAGE_URI=parquet://./fin3-data   # or: mem:// (or lmdb:// with fin3[arcticdb])
FIN3_PROVIDERS__BINANCE__PROVIDER_TYPE=binance
```

Then load it with `ClientConfig.from_env()`:

```python
from fin3 import ClientConfig, MarketDataFetcher

fetcher = MarketDataFetcher(ClientConfig.from_env())
```

### Configure MinIO / S3 via `.env` (requires `fin3[arcticdb]`)

Create a `.env` file in your project root:

```bash
# MinIO / S3 connection (or set FIN3_STORAGE_URI=lmdb://./fin3-data instead)
FIN3_MINIO__ENDPOINT=localhost:9000
FIN3_MINIO__ACCESS_KEY=minioadmin
FIN3_MINIO__SECRET_KEY=minioadmin

# Provider credentials (nested delimiter is __)
FIN3_PROVIDERS__DATABENTO__PROVIDER_TYPE=databento
FIN3_PROVIDERS__DATABENTO__API_KEY=db-your-key-here

# Binance is optional and keyless by default (klines is a public endpoint).
# Set base_url to a public mirror if api.binance.com is geo-blocked.
FIN3_PROVIDERS__BINANCE__PROVIDER_TYPE=binance
# FIN3_PROVIDERS__BINANCE__BASE_URL=https://data-api.binance.vision

# Massive (formerly Polygon.io) — paid US-equity OHLCV (limited free tier).
# api.massive.com is the rebrand host; api.polygon.io runs in parallel.
FIN3_PROVIDERS__MASSIVE__PROVIDER_TYPE=massive
FIN3_PROVIDERS__MASSIVE__API_KEY=your-massive-key-here

# Yahoo Finance is keyless. Install with: pip install "fin3[yfinance]"
FIN3_PROVIDERS__YAHOO__PROVIDER_TYPE=yahoo
# FIN3_PROVIDERS__YAHOO__AUTO_ADJUST=false  # raw OHLC by default

# Cboe (VIX/VIX3M) and FRED (DTB3/SOFR) are keyless HTTP CSV sources.
# FIN3_PROVIDERS__CBOE__PROVIDER_TYPE=cboe
# FIN3_PROVIDERS__FRED__PROVIDER_TYPE=fred
```

All settings use the `FIN3_` prefix with `__` as the nested delimiter, following
Pydantic Settings conventions. Load with `ClientConfig.from_env(env_file=".env")`
(defaulting to `".env"`).

### Or configure in code

```python
from fin3 import ClientConfig, MarketDataFetcher
from fin3.config.settings import (
    MinioConfig,
    DatabentoConfig,
    BinanceConfig,
    YahooConfig,
)

config = ClientConfig(
    minio=MinioConfig(
        endpoint="localhost:9000",
        access_key="minioadmin",
        secret_key="minioadmin",
    ),
    providers={
        "databento": DatabentoConfig(api_key="db-your-key-here"),
        "binance": BinanceConfig(),  # keyless public klines
        "yahoo": YahooConfig(),  # keyless; needs `pip install "fin3[yfinance]"`
    },
)

fetcher = MarketDataFetcher(config)
```

You can also pass an explicit storage backend directly with
`MarketDataFetcher(config, storage=...)` (for example, an `ArcticStorage`
instance created with `ArcticStorage.from_memory()` or `ArcticStorage.from_lmdb(...)`).

### Logging

Constructing `MarketDataFetcher` does **not** mutate Python's global logging or
structlog configuration. If you want fin3's structured logging setup in library
code, call it explicitly at application startup:

```python
from fin3.utils.logging import configure_logging

configure_logging(level="INFO", format_="console")  # or format_="json"
```

The `fin3` CLI configures logging automatically.

## Fetching Data

`start`/`end` accept `datetime.date` (normalized to UTC midnight) or
`datetime.datetime` (naive treated as UTC, aware converted to UTC). ISO
strings are deliberately not parsed — pass real date/datetime objects.

### Single symbol, single day

```python
from datetime import datetime, timezone
from fin3 import MarketDataFetcher, AssetType, Resolution

df = fetcher.get_data(
    asset_type=AssetType.EQUITY_US,
    provider="databento",
    resolution=Resolution.ONE_MINUTE,
    symbols=["AAPL"],
    start=datetime(2024, 1, 2, tzinfo=timezone.utc),
    end=datetime(2024, 1, 2, 23, 59, tzinfo=timezone.utc),
)
```

### Multiple symbols

```python
df = fetcher.get_data(
    asset_type=AssetType.EQUITY_US,
    provider="databento",
    resolution=Resolution.ONE_HOUR,
    symbols=["AAPL", "MSFT", "GOOG"],
    start=datetime(2024, 1, 1, tzinfo=timezone.utc),
    end=datetime(2024, 3, 31, tzinfo=timezone.utc),
)
```

### Free equity data via Yahoo Finance

For US equities and ETFs without a Databento subscription, swap
`provider="databento"` for `provider="yahoo"`. Yahoo data is free and
keyless (install the extra with `pip install fin3[yfinance]`), but unofficial
and rate-limited, so it suits prototyping and research rather than production.

```python
df = fetcher.get_data(
    asset_type=AssetType.EQUITY_US,
    provider="yahoo",
    resolution=Resolution.ONE_DAY,
    symbols=["AAPL", "MSFT", "GOOG"],
    start=datetime(2024, 1, 1, tzinfo=timezone.utc),
    end=datetime(2024, 3, 31, tzinfo=timezone.utc),
)
```

Prices are stored **raw** by default (split/dividend-unadjusted, matching
Databento); set `YahooConfig(auto_adjust=True)` for adjusted OHLC. Note Yahoo
limits intraday history (`1m` → 7 days, `5m`–`30m` → 60 days, `60m` → 730
days); daily data is unrestricted. Yahoo has no native `4h` interval — `4h`
requests fetch `1h` bars and aggregate up.

### Paid equity data via Massive (formerly Polygon.io)

For paid, production-grade US-equity OHLCV without Databento, use
`provider="massive"`. Polygon.io rebranded to **Massive** (massive.com) on
2025-10-30; APIs, keys, and data are unchanged, and `api.massive.com` is the
rebrand host (`api.polygon.io` runs in parallel). A limited free tier exists;
paid tiers unlock deeper history. Massive consolidates across all NMS
exchanges, dark pools, FINRA, and OTC, so its bars avoid the single-venue null
problem some Databento datasets have.

```python
from fin3.config.settings import MassiveConfig

fetcher = MarketDataFetcher(
    ClientConfig(
        minio=MinioConfig(endpoint="localhost:9000", access_key="...", secret_key="..."),
        providers={"massive": MassiveConfig(api_key="your-massive-key")},
    )
)

df = fetcher.get_data(
    asset_type=AssetType.EQUITY_US,
    provider="massive",
    resolution=Resolution.ONE_DAY,
    symbols=["AAPL", "MSFT", "GOOG"],
    start=datetime(2024, 1, 1, tzinfo=timezone.utc),
    end=datetime(2024, 3, 31, tzinfo=timezone.utc),
)
```

Prices are stored **raw** by default (`adjusted=False`, matching Databento);
set `MassiveConfig(adjusted=True)` for split/dividend-adjusted OHLC. Unlike
Yahoo, Massive supports an arbitrary bar multiplier, so `4h` maps natively to
`4×hour` (no aggregation fallback). Massive is subscription-based and exposes
no per-query cost, so `estimate_cost()` returns `0.0` and the `max_cost` ceiling
is **not** enforced for this provider.

### US volatility indexes via Cboe (VIX / VIX3M)

Daily **close levels** (not returns) for the Cboe volatility indexes come from
Cboe's published full-history CSVs — keyless and free to retrieve. The `cboe`
provider serves `AssetType.INDEX_US` at `Resolution.ONE_DAY` only, for the
exact symbols `VIX` and `VIX3M`. An observed index row stores the published
close in all four OHLC fields with volume `0.0`; missing sessions remain
all-NaN, zero-volume padding rows. Source dates align onto the NYSE (XNYS)
session calendar, so a source row dated on a non-session day (e.g. July 4) is
deliberately excluded from the standard path rather than shifted to a
neighboring session. Direct provider `fetch()` calls still return such rows
with their original UTC-midnight date labels.

```python
from fin3.config.settings import CboeConfig

fetcher = MarketDataFetcher(
    ClientConfig(
        minio=MinioConfig(endpoint="localhost:9000", access_key="...", secret_key="..."),
        providers={"cboe": CboeConfig()},
    )
)

df = fetcher.get_data(
    asset_type=AssetType.INDEX_US,
    provider="cboe",
    resolution=Resolution.ONE_DAY,
    symbols=["VIX", "VIX3M"],
    start=datetime(2016, 1, 4, tzinfo=timezone.utc),
    end=datetime(2026, 11, 4, tzinfo=timezone.utc),
)
```

**Warning — availability time:** stored daily close bars keep fin3's
session-open row labels (e.g. `14:30 UTC` for NYSE sessions), **not** the time
at which the close actually became available. A close for day *T* is known
only after day *T*'s close; never treat it as information known at the
session open (e.g. a strategy trading at day *T*'s open must not use day
*T*'s close).

Data source: Cboe full-history CSVs
(`https://cdn-api.cboe.com/api/global/us_indices/daily_prices/<SYMBOL>_History.csv`),
consumed under the published Cboe website terms. Intended for personal,
non-commercial, non-redistributed research use; do not redistribute
Cboe-derived data.

### Crypto (24/7 markets)

Crypto uses the continuous 24/7 calendar (no weekend/holiday gaps). Binance is
the natural provider — its public spot klines endpoint is free and needs no
API key. Symbols use the `BASE-USD` convention (`BTC-USD`), which fin3 maps to
Binance's `USDT` quote (`BTCUSDT`) automatically.

```python
df = fetcher.get_data(
    asset_type=AssetType.CRYPTO,
    provider="binance",
    resolution=Resolution.ONE_HOUR,
    symbols=["BTC-USD", "ETH-USD"],
    start=datetime(2024, 1, 1, tzinfo=timezone.utc),
    end=datetime(2024, 6, 1, tzinfo=timezone.utc),
)
```

If `api.binance.com` is geo-blocked in your region, point `BinanceConfig` at a
public market-data mirror such as `https://data-api.binance.vision`.

### Futures (CME calendar)

```python
df = fetcher.get_data(
    asset_type=AssetType.FUTURES,
    provider="databento",
    resolution=Resolution.FIVE_MINUTE,
    symbols=["ES.n.0"],  # Databento continuous front-month symbol
    start=datetime(2024, 1, 1, tzinfo=timezone.utc),
    end=datetime(2024, 3, 31, tzinfo=timezone.utc),
)
```

## What You Get Back

`get_data()` returns a pandas DataFrame with:

- **UTC DatetimeIndex** — aligned across all requested symbols
- **MultiIndex columns** — `(symbol, field)` where fields are `open`, `high`, `low`, `close`, `volume`

```
                         AAPL                                MSFT
                         open    high    low  close volume   open  ...
2024-01-02 09:30:00  185.30  185.45  185.21  185.41  1234  370.2
2024-01-02 09:31:00  185.41  185.50  185.35  185.44   876  370.3
...                     ...     ...     ...     ...   ...    ...
```

### Extracting a single symbol

```python
aapl = df["AAPL"]  # DataFrame with open/high/low/close/volume columns
closes = df[("AAPL", "close")]  # Series
```

### Converting for a backtesting framework

Most backtesters expect a flat DataFrame per symbol:

```python
# VectorBT-style: wide DataFrame with one column per field
aapl = df["AAPL"]

# Backtrader-style: feed each symbol separately
for symbol in df.columns.get_level_values(0).unique():
    panel = df[symbol]
    # panel has open, high, low, close, volume columns
```

## How It Works (Under the Hood)

```
get_data(symbols, start, end)
    │
    ├─ For each symbol:
    │   ├─ Bootstrap metadata (IPO/delist dates)
    │   ├─ Check ArcticDB for existing coverage
    │   ├─ Detect gaps via chunk-level comparison
    │   └─ For each gap:
    │       ├─ Fetch from provider
    │       ├─ Validate (Stage 1: raw data)
    │       ├─ Reindex to trading calendar grid
    │       ├─ Validate (Stage 2: padded artifact)
    │       └─ Write/update in ArcticDB
    │
    └─ Read from ArcticDB & return aligned MultiIndex DataFrame
```

Key behaviors:

- **Idempotent**: calling `get_data()` twice for the same range hits ArcticDB on the second call — no redundant provider fetches
- **Incremental**: if you already have Jan–Mar and request Jan–Jun, only Apr–Jun is fetched
- **Calendar-aware**: equity/futures gaps are detected per trading day; crypto gaps per hour
- **Validated**: two-stage validation catches structural issues (duplicates, bad OHLCV constraints, NaN where there shouldn't be)

### Lifecycle metadata (IPO/delist dates)

Per symbol, `get_data` bootstraps lifecycle bounds into the
`fin3-metadata` library: cached value → provider bounds API → discovery
fetch. A discovery-derived `ipo_date` is persisted **only** when the
provider's first observation falls strictly inside the requested window
(a genuine mid-window listing). A first observation on the window's
first expected bar proves nothing about listing — the symbol may simply
extend earlier — so no bound is persisted in that case. Bounds affect
gap detection: requests starting before the cached IPO date are clamped
forward to it.

If a cached value is wrong (e.g. written by an older fin3 version that
persisted window-aligned first observations), clear it so the next call
re-bootstraps:

```python
from fin3.metadata.asset_profile import MetadataStore

MetadataStore(storage).invalidate("SHY")
```

## Declarative Manifests (`fin3 ensure` / `fin3 sync` / `fin3 status`)

A manifest declares *what* data must exist. The installed CLI makes stored
reality match the declaration:

```bash
fin3 ensure MANIFEST [--dry-run] [--json] [--max-cost USD]
fin3 sync   MANIFEST [--dry-run] [--json] [--max-cost USD]
fin3 status MANIFEST [--json]
```

- `ensure` bootstraps missing libraries and symbols only; it never modifies
  existing symbols (even ones with holes).
- `sync` reconciles stored data per update policy; it never deletes stored
  history (removing a symbol from the manifest does not delete its data).
- `status` is a strictly read-only preview of what `sync` would do — no
  provider calls, no locks, no library or bucket creation.

### Manifest format

```yaml
version: 1
id: research-bars
libraries:
  crypto-hourly:
    asset_type: crypto          # equity_us | crypto | futures | index_us
    provider: binance
    resolution: 1h
    calendar: 24x7              # optional; derived from asset type
    symbols:
      include: [BTC-USD, ETH-USD, '@symbols/watchlist-*.txt']
      exclude: [DOGE-USD]
    start: '2024-01-01T00:00:00Z'
    end: now                    # fixed RFC3339 / YYYY-MM-DD / now
    update_policy: incremental  # incremental | full-refresh | append-only
```

- Symbols are literal tickers (case preserved: `BRK B`, `ES.n.0`) or `@`
  references to UTF-8 symbol-list files (one per line, comma-separated, `#`
  comments). References may use nonrecursive file globs (`*`, `?`, `[]`) and
  resolve relative to the manifest's directory.
- Physical libraries follow the canonical naming scheme
  (`library_name()`): the logical key `crypto-hourly` stores into
  `crypto-1h-binance`. Two datasets may not claim the same
  (library, symbol) pair.
- `sync` policies: `incremental` fills exactly the missing expected bars
  (start-stamped, finished bars only); `append-only` fills only bars newer
  than the symbol's newest stored row; `full-refresh` refetches the requested
  window while preserving everything outside it.
- Provider names must be configured (`FIN3_PROVIDERS__*`) and registered;
  credentials live only in the environment, never in the manifest.

### Drift state and exit codes

After a fully successful `sync`, the run records a single-row state record
(`fin3-metadata/__manifest__{id}`) with the declaration hash and timestamp.
`fin3 status` reports `definition_state` (`untracked` / `unchanged` /
`changed`) by comparing that hash with the current declaration; formatting
edits, comments, key order, and the passing of time under `end: now` do not
change the hash, but adding/removing a resolved symbol or changing bounds or
policy does.

Exit codes: `0` success (a valid `status` showing drift is not an error),
`1` operational/per-symbol/state-write/cost-ceiling failure, `2` invalid
arguments, manifest, or configuration. `--json` emits exactly one JSON value
on stdout; diagnostics go to stderr. Provider errors are redacted against
configured secrets before rendering.

## Storage Maintenance

### Defragmenting ArcticDB Symbols

Each `update(date_range=...)` can create additional ArcticDB data segments. Many
small updates can degrade read performance over time. fin3 exposes
non-mutating fragmentation inspection plus explicit defragmentation utilities for
manual or scheduled maintenance.

Dry-run first:

```bash
uv run python scripts/defragment_library.py equities-1m-databento --dry-run
```

Defragment selected symbols:

```bash
uv run python scripts/defragment_library.py equities-1m-databento --symbols AAPL,MSFT
```

Defragment from Python:

```python
from fin3 import AssetType, MarketDataFetcher, Resolution

report = fetcher.defragment(
    AssetType.EQUITY_US,
    "databento",
    Resolution.ONE_MINUTE,
    symbols=["AAPL", "MSFT"],
    dry_run=True,
)
print(report.would_defrag_count, report.failed_count)
```

`get_data(..., defrag=True)` also compacts the requested symbols after gap
filling. Use it after bulk ingestion or gap-filling jobs; do not enable it for
every routine read unless fragmentation is known to be a problem. Run
maintenance when no other ingestion process is writing to the same library.

## Concurrent Access Protection

Concurrent `get_data()` calls for the *same* symbol serialize automatically
via per-`(library, symbol)` file locks, so there is no double-fetch and no
risk of one process clobbering another's write. One process detects the gap,
fetches, and writes while the other waits; once it acquires the lock the second
process finds the gap already filled and skips the fetch entirely.

Locking is **on by default**. It is configured through the `FIN3_LOCK__*`
environment variables:

| Variable | Default | Purpose |
|---|---|---|
| `FIN3_LOCK__ENABLED` | `true` | Master switch; set to `false` to disable all locking. |
| `FIN3_LOCK__LOCK_DIR` | `/tmp/fin3/locks` | Directory holding the per-symbol lock files. |
| `FIN3_LOCK__TIMEOUT_S` | `600` | Seconds to wait for a contended lock before raising `LockAcquisitionError`. |
| `FIN3_LOCK__POLL_INTERVAL_S` | `0.5` | Polling interval while waiting for a lock. |

Locks are advisory `flock` locks tied to an open file description, so they
**auto-release on process exit** — including crashes and `SIGKILL` — with no
stale-lock cleanup or heartbeat required. Because the lock files live on the
local filesystem, locking coordinates processes that share a single host; it
does not mediate access across separate machines (in a multi-host deployment
the storage backend itself remains the shared state).

## Resource Monitoring

Resource monitoring (`ResourceTracker` live display and completion summary) is
**opt-in** in library code (`monitor=False` by default), so calling `get_data()`
from applications, scripts, or notebooks does not open tmux panes or emit
terminal UI unexpectedly.

Enable monitoring either for all calls on a fetcher or for an individual call:

```python
# Enable on the fetcher:
fetcher = MarketDataFetcher(config, monitor=True)

# Or opt in per call:
df = fetcher.get_data(..., monitor=True)
```

When enabled, fin3 tracks memory, disk, and network usage during `get_data()`
and prints a formatted summary panel on completion.

### Inside tmux

When running inside a tmux session, a live monitor pane opens on the right side
of the window during the operation, showing real-time resource usage:

```
┌─ fin3 monitor ─────────────────────┐
│ Symbols     AAPL, MSFT             │
│ Resolution  1m                     │
│ Duration    42.3s                  │
│ Memory      842.0 MB peak          │
│ Disk        +128.4 MB              │
│ Net         512.0 MB (5 fetches)   │
│ Phase       fetching MSFT...       │
└────────────────────────────────────┘
```

The pane closes automatically when the operation finishes, and a final summary
is printed to the main pane.

### Native terminal (no tmux)

In a regular terminal (TTY) without tmux, a **live, inline info bar** renders
on stderr and updates in place during the operation — the same panel as the
tmux mode. Structured log lines scroll above the bar without corrupting it:

```
{"event": "core.gap_filled", "symbol": "AAPL", ...}
╭─────────────────────────── fin3 monitor ───────────────────────────╮
│  Symbols     AAPL, MSFT         Duration    42.3s                   │
│  Resolution  1m                 Memory      842.0 MB peak           │
│  Disk        +128.4 MB          Net         512.0 MB (5 fetches)    │
│  Phase       fetching MSFT...                                     │
╰────────────────────────────────────────────────────────────────────╯
```

On completion the live bar is replaced by the final summary panel.

### Piped / CI output

When stderr is not a TTY (piped, redirected, or CI), no live display is
shown — only the final summary is printed to stderr, so stdout remains clean
for piping:

```
╭─ fin3 resource summary ───────────────────────────────────────╮
│  Symbols: AAPL, MSFT        Resolution: 1m   Duration: 42.3s  │
│  Rows: 1,204,800                                              │
│  Disk:   +128.4 MB  (1.2 GB total in equities-1m-databento)  │
│  Memory: 842.0 MB peak RSS                                    │
│  Net:    512.0 MB downloaded (5 fetches)                      │
╰───────────────────────────────────────────────────────────────╯
```

### Programmatic Usage

You can use `ResourceTracker` directly for custom operations:

```python
from fin3.monitoring import ResourceTracker

with ResourceTracker(
    storage=storage,
    provider=provider,
    library="equities-1m-databento",
    symbols=["AAPL"],
    resolution=Resolution.ONE_MINUTE,
) as tracker:
    tracker.set_phase("custom work")
    # ... do work ...
    tracker.set_rows(10000)
# Summary panel printed automatically on exit
```

### What's Tracked

| Metric | Source | Description |
|--------|--------|-------------|
| Memory | `psutil` RSS | Peak process RSS delta during the operation |
| Disk | ArcticDB symbol sizes | Net size change for affected symbols + library total |
| Network | `DataFrame.memory_usage()` | Payload bytes across all provider fetch calls |
| Duration | `time.monotonic()` | Wall-clock time |
| Rows | Result DataFrame | Total rows in the returned data |

## Reference

### AssetType

| Value | Calendar | Use For |
|-------|----------|---------|
| `EQUITY_US` | NYSE trading hours | US-listed stocks, ETFs |
| `CRYPTO` | Continuous 24/7 | Crypto pairs (BTC-USD, ETH-USD) |
| `FUTURES` | CME trading hours | CME futures (ES, NQ, etc.) |
| `INDEX_US` | XNYS session labels (proxy) | Daily index close levels |
| `OPTIONS` | XNYS session-label proxy only | Historical EOD option chains — **not** usable with `get_data()`; see [Options EOD chains](options-eodhd.md) |

### Resolution

| Value | Bar Size |
|-------|----------|
| `ONE_MINUTE` | 1 minute |
| `FIVE_MINUTE` | 5 minutes |
| `FIFTEEN_MINUTE` | 15 minutes |
| `ONE_HOUR` | 1 hour |
| `FOUR_HOUR` | 4 hours |
| `ONE_DAY` | 1 day |

### Exception Hierarchy

```
Fin3Error
├── ConfigurationError      # Bad config, unknown provider
├── ProviderError            # Generic provider failure
│   ├── ProviderTimeoutError
│   └── ProviderRateLimitError
├── StorageError             # ArcticDB / MinIO issues
├── CostLimitExceededError   # Provider cost estimate exceeds max_cost
├── RequestLimitExceededError # Per-run request cap reached
├── CoverageError            # Unsupported coverage input or failed check
└── DataValidationError      # Data failed validation
    ├── SchemaValidationError  # Duplicates, wrong columns
    └── BoundaryMismatchError  # Reindexed data doesn't cover expected range
```

Catch all fin3 errors with `except Fin3Error`, or be specific:

```python
from fin3 import Fin3Error, ProviderError

try:
    df = fetcher.get_data(...)
except ProviderError as e:
    print(f"Provider failed: {e}")
except Fin3Error as e:
    print(f"Something else went wrong: {e}")
```

## Library Ingest Manifests and Quarantine Ledger

Production libraries expose bitemporal library-level metadata under reserved
`fin3-metadata` keys (data-library `list_symbols()` is unchanged):

```python
from fin3 import read_library_manifest, read_quarantine_ledger, scan_library_dq

manifest = read_library_manifest(storage, "equities-1d-databento")  # None if unmigrated
ledger = read_quarantine_ledger(storage, library=None, active_only=False)
scan = scan_library_dq(storage, "equities-1d-databento", mode="historical")
```

- `IngestManifest` (`schema_version: 1`) records `provider`, `venue`,
  `price_basis`, `knowledge_time_utc`, `last_success_utc`,
  `vendor_snapshot_date`, `coverage_start`/`coverage_end`, `symbol_count`,
  `total_row_count`, `adjustment_policy_note`, `restatement_detected`,
  `previous_manifest_digest`, and canonical `manifest_digest`. Manifests
  advance after verified writes; read-only lookups validate digest/schema and
  raise `IngestManifestError` on corruption.
- `read_library_manifest()` is also available as
  `storage.read_library_manifest(library)`.
- `QuarantineRecord` (`schema_version: 1`) records closed anomaly classes,
  severity, window, disposition, re-admission rule, and resolution links.
  `read_quarantine_ledger()` validates `ledger_digest` and returns a typed
  `QuarantineLedgerError` on corruption; `active_only` filters returned records
  without changing the digest.
- `scan_library_dq()` is strictly read-only and reports candidate records plus
  a canonical digest. High-severity ingest findings block publication and are
  appended to the ledger; `freshness_drift_summary()` reports freshness and
  manifest row/symbol drift.

## Adding a New Provider

1. Create a class inheriting from `DataProvider`:

```python
from fin3.providers import ProviderRegistry
from fin3.providers.base import DataProvider

@ProviderRegistry.register("myprovider")
class MyProvider(DataProvider):
    def fetch(self, symbol, start, end, resolution, **kwargs):
        # Call your provider's API, return OHLCV DataFrame
        ...
```

2. Add a config model in `fin3/config/settings.py` following the existing pattern (see `MassiveConfig` / `BinanceConfig`).

3. Add the provider credentials to your `.env`:

```bash
FIN3_PROVIDERS__MYPROVIDER__PROVIDER_TYPE=myprovider
FIN3_PROVIDERS__MYPROVIDER__API_KEY=your-key
```

4. Use it:

```python
df = fetcher.get_data(
    asset_type=AssetType.EQUITY_US,
    provider="myprovider",
    ...
)
```
