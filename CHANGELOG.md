# Changelog

All notable changes to fin3 are documented here. Versions follow 0.x minor
bumps for new features; dates are UTC.

## 0.7.0 — 2027-01-02

> **Verification note:** Verified offline on 2027-01-02 with the full unit
> suite (1,391 passed, 2 skipped, 39 integration tests deselected), `ruff`,
> strict `mypy`, offline `scripts/verify.py all` (3 passed), and strict MkDocs
> build. Live NAS AIStor checks/migration, paid provider/O5 probes, and the
> live `dev2` benchmark are **owner-gated / unverified** and were not run for
> this release. The zero-ArcticDB CI job is covered by CI and was not rerun
> locally.

### Added

- **Range-chunked options history streaming (H1–H6)**:
  - Added `OptionsDataFetcher.iter_chains(root, start, end, *, chunk="month",
    columns=None)` yielding observed per-day `ChainResult` objects in ascending
    XNYS session order. Preflight is metadata-only; reads are pinned to one
    stored version and manifest; each bounded calendar chunk is decoded and
    validated once. Missing/un-ingested dates, incomplete extraction, version
    drift, and corrupt state raise typed `ChainHistoryError` with `status`,
    `reason`, and `manifest`.
  - Added closed column projection for streaming: only Greeks
    (`delta`/`gamma`/`theta`/`vega`/`rho`/`theoretical`) and raw timestamp
    strings (`bid_timestamp_raw`/`ask_timestamp_raw`/`tradetime`) may be
    omitted; every mandatory identity, quote, volume/OI/IV, UTC timestamp, and
    hygiene-flag column is retained and validated in canonical order.
  - Added additive `StorageBackend.read_metadata()` and
    `StorageBackend.read_snapshot()` primitives with `StorageMetadata` /
    `StorageSnapshot` and `SnapshotVersionChangedError` across ArcticDB,
    Parquet, and Memory backends. Existing `read`, `read_with_metadata`,
    `list_symbols`, `OptionsDataFetcher.read_chain`, and stored
    `ChainCoverageManifest` v1 payloads remain backward-compatible.
- **Options metadata v2, provider generalization, and depth probing (D8)**:
  - Added forward-only `ChainCoverageManifestV2` (`schema_version: 2`,
    `extra="forbid"`) with the closed `conventions_provenance` map
    (`{value, verification_status, evidence_ref}`), closed enums for
    `snapshot_clock`, `naive_quote_timezone`, `multiplier_source`,
    `standard_contract_flag`, `strike_adjustment_basis`, `oi_clearing_date`,
    `volume_convention`, `zero_quote_meaning`, `survivorship_status`, and
    `occ_adjustments_in_window`; v1 `ChainCoverageManifest` and
    `CHAIN_CONVENTIONS` are untouched.
  - Added verified-provenance checks (`evidence_ref` required when status is
    not `unverified`, `near_eod_1546_et` requires `underlying_snapshot_price`,
    `occ_adjustments_in_window` is null unless verified, empty tuple requires
    verified provenance) and tightened standard-contract classification
    against non-100 multipliers/adjusted roots.
  - Added closed options provider registry (`eodhd_options` ->
    `options-eod-eodhd`, `orats_eod` -> `options-eod-orats`) with
    `OptionsDataFetcher(..., provider=...)`; reads remain provider-free and
    unimplemented ORATS backfill fails explicitly.
  - Added read-only multi-root `OptionsLibraryManifest` /
    `read_options_library_manifest()` and bounded O5 contract-sample
    `OptionsDataFetcher.probe_depth()` with hard `max_requests` enforcement;
    EODHD exposes `get_instrument_bounds_with_usage()`. Existing backfills
    default to v1 compatibility; `backfill(..., manifest_version=2, ...)`
    emits v2 explicitly and preserves v2 on merge.
- **Bitemporal library ingest manifests (M1–M3)**:
  - Added `IngestManifest` (`schema_version: 1`) with canonical
    `manifest_digest`, `previous_manifest_digest`, `restatement_detected`,
    `total_row_count`, canonical `+00:00` timestamps, and strict closed
    provider/price-basis validation.
  - Manifests are stored under `fin3-metadata` reserved keys
    `__ingest_manifest__<library>`, leaving data-library `list_symbols()`
    unchanged; `read_library_manifest()` is strictly read-only and returns
    `None` for unmigrated libraries; write paths in `MarketDataFetcher`,
    `ManifestRunner`, and `OptionsDataFetcher` advance manifests only after
    verified data writes.
  - Added `read_symbol_revision_summary()` and initial production defaults for
    the seven locked libraries.
- **Ingest DQ checks and append-only quarantine ledger (Q1–Q3)**:
  - Added read-only `scan_library_dq()` / `evaluate_frame_dq()` covering
    bad ticks, split-adjustment glitches, missing sessions, naive/non-UTC
    timestamps, stale/crossed quotes, trailing delisted padding, provider-seam
    conflicts, and incomplete extractions; high-severity ingest findings block
    publication.
  - Added `QuarantineRecord` (`schema_version: 1`, including
    `supersedes_record_id`), append-only ledger under `fin3-metadata`
    `__dq_quarantine_ledger__`, canonical `(library, symbol, detected_at_utc,
    record_id)` ordering, `ledger_digest`, `read_quarantine_ledger()`, and
    `freshness_drift_summary()`.
- **Pluggable storage backends with local Parquet and pure in-memory defaults**:
  - Added `StorageBackend` (`Protocol`) and `create_storage(config)` router in
    `fin3.storage.base` (re-exported from `fin3` and `fin3.storage`).
  - Added `ParquetStorage` (`parquet://<path>` and
    `ClientConfig.from_parquet(path, ...)`) backed by PyArrow: one atomically
    replaced `.parquet` file per symbol with Snappy compression, sorted row
    groups (`row_group_size=100_000`), and embedded `fin3:metadata` schema
    key-value metadata for torn-read-proof `read_with_metadata()`. Files are
    directly queryable by DuckDB, Polars, pandas, and Spark.
  - Added pure-pandas `MemoryStorage` (`mem://`) so `ClientConfig.from_memory()`
    works without ArcticDB installed.
  - Added `fin3[arcticdb]` optional extra (also included in `fin3[all]`) and a
    `base-no-arcticdb` CI job verifying zero-ArcticDB operation.

### Changed

- **Breaking packaging change — `arcticdb` is now optional (`fin3[arcticdb]`)**:
  moved `arcticdb>=5.0` from core `dependencies` to `[project.optional-dependencies]`
  (`arcticdb` and `all`) and added `pyarrow>=14.0` to core `dependencies`.
  Existing users connecting to MinIO/S3 (`MinioConfig`) or local LMDB
  (`lmdb://`) should install `pip install "fin3[arcticdb]"` (or `fin3[all]`);
  attempting to use ArcticDB storage without the extra raises an actionable
  `ConfigurationError`.

### Fixed

- **PyPI and repository presentation**: README and MkDocs links now use absolute
  URLs so the PyPI project page renders correctly, stale internal-doc and agent
  references were removed from public docs, and provider/monitoring docs were
  updated to match current behavior.
- **Public tree hygiene**: removed agent-only `.omp/` files and the private
  Gitea mirror workflow from the published tree; `.github/workflows` actions are
  pinned to commit SHAs with consistent setup across test, docs, and release.

## 0.6.0 — 2026-12-28

### Added

- **Zero-infrastructure local storage configuration and explicit constructors**:
  `ClientConfig` now supports `storage_uri` (`lmdb://<path>` and `mem://`) as
  an alternative to `minio`, plus explicit `ClientConfig.from_env()`,
  `ClientConfig.from_lmdb()`, and `ClientConfig.from_memory()` constructors.
  `ArcticStorage.from_config(config)` dispatches across MinIO/S3, LMDB, and
  in-memory stores, and `MarketDataFetcher` now accepts an explicit
  `storage: ArcticStorage | None = None` parameter alongside
  `ManifestRunner` and `OptionsDataFetcher`.
- **PEP 561 inline typing support**: added `fin3/py.typed` (included via
  `[tool.setuptools.package-data]`) so downstream `mypy`/`pyright` consumers
  receive type information from `fin3`.
- **Curated top-level and subpackage exports**: exported `ArcticStorage`,
  `MinioConfig`, `LockConfig`, all provider config models, `ProviderConfig`,
  `ProviderRegistry`, `DataProvider`, `ChainProvider`, and
  `CostLimitExceededError` from `fin3` (and populated `fin3.config` and
  `fin3.storage` package exports). Daily coverage v1 remains scoped to
  `fin3.coverage` / `fin3.coverage_schemas` / `fin3.exceptions` per ADR 0009.
- **PyPI package metadata, `all` extra, and Python 3.11–3.13 CI matrix**:
  added `license`, `authors`, `keywords`, `classifiers`, `[project.urls]`, and
  `fin3[all]` (`databento` + `yfinance`) to `pyproject.toml`; expanded
  `.github/workflows/test.yml` to run `ruff`, `mypy`, `pytest`, and
  `scripts/verify.py all` across Python 3.11, 3.12, and 3.13.
- **Daily bar coverage contract v1 (`feat-025`, ADR 0009)**:
  `fin3.coverage.build_coverage_report(storage, library, window_start,
  window_end, *, lifecycle_source="fin3-metadata")` computes an immutable,
  content-addressed (`cov1-<sha256>`) `CoverageReport` on demand from stored
  canonical daily OHLCV bars, the exchange/continuous calendar, and optional
  `fin3-metadata` lifecycle rows. Read-only (`list_symbols`/`read` only; never
  writes), supports `equities-1d-*`, `indices-1d-*` and `rates-1d-*`
  (close-only observation rule), `crypto-1d-*` (continuous calendar), and
  `futures-1d-*` (CME sessions), and fails closed on options, raw-schema,
  intraday, and non-canonical frames/windows. `fin3.coverage_schemas` defines
  frozen `CoverageReport`, `CoverageTotals`, `SymbolCoverageSummary`, and
  `SessionCoverageRecord` models with `to_json()` and `to_dataframe()`
  methods; `fin3.coverage` exposes `symbol_summary()` and `missing_sessions()`
  query helpers. Policy/quarantine, cross-venue reconciliation, CLI commands,
  and package-level `fin3/__init__.py` exports are deliberately out of v1;
  import from `fin3.coverage` / `fin3.coverage_schemas`.
- **`CoverageError`** in `fin3.exceptions` (subclass of `Fin3Error`) for
  unsupported coverage inputs and failed daily coverage contract checks.
- **Keyless FRED risk-free rate provider (`AssetType.RATES_US`)**: added
  `FredConfig` and `fin3/providers/fred.py` serving daily rate levels in
  percent per annum (`DTB3`, `SOFR`) from FRED's public `fredgraph.csv`
  endpoint into `rates-1d-fred`.

### Changed

- **Library-safe logging and opt-in resource monitoring**:
  `MarketDataFetcher.__init__` no longer calls `configure_logging()` (host
  applications keep control of global `logging` and `structlog` state; the
  `fin3` CLI still configures logging automatically, and apps can opt in via
  `fin3.utils.logging.configure_logging()`). `ResourceTracker` terminal/tmux
  monitoring in `MarketDataFetcher.get_data()` is now opt-in
  (`monitor=False` by default; enable via `MarketDataFetcher(..., monitor=True)`
  or `get_data(..., monitor=True)`).
- **Package metadata and public onboarding docs**: updated `pyproject.toml`
  description to be pandas-focused rather than VectorBT Pro-specific; updated
  `README.md`, `mkdocs/index.md`, and `mkdocs/USAGE.md` for PyPI installation,
  zero-infrastructure local quickstart, and accurate provider/version status.
- **Docs layout**: public MkDocs source now lives in `mkdocs/` with
  `mkdocs.yml` configured via `docs_dir: mkdocs`; internal working docs live in
  the gitignored `docs/` directory.

### Fixed

- **Broken `README.md` provider table and quickstart**: replaced a stale
  `1: @ours` merge artifact in the provider status table with an up-to-date
  table covering all seven providers, and implemented `ClientConfig.from_env()`
  to match the documented quickstart.

## 0.5.0 — 2026-11-23

### Added

- **CI workflow** (`.github/workflows/test.yml`): the unit suite and the
  offline `scripts/verify.py all` ladder run on every push to `main` and
  every pull request (uv-managed, all extras installed, no secrets needed).
- **`ArcticStorage.from_memory(lock=None)`**: volatile, process-local storage
  backed by ArcticDB's native `mem://` adapter, alongside `from_lmdb()`.
  Each call starts an empty, independent in-process store (two instances
  constructed with the same URI share nothing); data is not recoverable
  after process exit. Accepts the same opt-in `LockConfig` as `from_lmdb()`.
  Can be injected into `OptionsDataFetcher(config, storage=...)` for
  provider-free readback work. LMDB routing was unified under the storage
  scheme (`lmdb`/`mem`) with no change to LMDB behavior, signatures, or
  readback target summaries.
- **`.env.example`**: minimal `FIN3_MINIO__*` template so the storage
  configuration requirement is discoverable in a fresh clone.

### Fixed

- **Fresh clone's suite no longer fails its `verify.py` guard**: the `cli`
  check's unreachable-storage scenario passes dummy `FIN3_MINIO__ACCESS_KEY`/
  `SECRET_KEY`, so a checkout without `.env` reaches the operational envelope
  (exit 1) it asserts instead of failing `MinioConfig` validation
  (configuration exit 2).

## 0.4.1 — 2026-11-11

### Fixed

- **Storage-only reads no longer require provider configuration** (issue #12):
  `MarketDataFetcher.get_data` over a fully covered range now returns the
  stored frame with an empty provider registry — no provider configured, no
  provider extra installed, zero provider network calls. Provider resolution
  moved to gap-fill time: a partially covered range without a configured
  provider raises the same `ConfigurationError` (naming the provider and the
  fix) only when a fetch would actually occur. `ProviderRegistry` validates
  configured names eagerly but instantiates providers lazily on first
  `get`/`get_chain`, so constructing a `MarketDataFetcher` never imports an
  optional provider SDK — a configured provider whose extra is missing
  (e.g. `databento`) now fails at first use instead of at construction.
  Regression tests in `tests/test_core.py` (`TestStorageOnlyReads`,
  `TestRegistryLazyInstantiation`).
- **EODHD options readback suite now fails closed at its named storage
  resolution** (issue #10): the entry gate announces the physical target
  (`resolution=explicit-test-bucket`, `consumer_defaults_verified=false`,
  backend/endpoint/bucket/arctic library) before any check and hard-fails
  — as a setup error, never a skip — on an absent, invalid, or mismatched
  artifact (root, coverage endpoints, coverage length, request
  accounting). The finlab boundary check is relabeled an **owned-bucket
  override** (consumer defaults are not verified anywhere in the suite)
  and hard-fails on a nonzero child exit, malformed payloads, no-data,
  target mismatch, or digest/day-count mismatch without echoing raw child
  output. Offline regressions in `tests/test_eodhd_readback.py`.

### Changed

- **Root-scope options extraction now walks the underlying-filtered `/eod`
  grid** (issue #9): `contracts=None` extracts the chain-level grid with
  expiration → right → strike partitioning and a two-request ceiling probe
  per query, instead of one history request per enumerated contract;
  explicit `contracts` selections keep per-contract histories and reference
  verification. Whole-root cost now follows grid row density under the
  page size: SHY's full multi-year root (2023-12-29…2026-11-06) published
  in 753 requests, where the retired per-contract algorithm's own floor
  for the same root was ≥ 2,649 requests (2,646-contract inventory).
  Budget failures carry proven lower bounds sized by sibling and child
  re-read arithmetic (`requests_used` reports the proven total; the
  report/manifest carries actual spend).

### Fixed

- Chain session labels: a stale parsed id made every row of a multi-date
  normalization call inherit the last row's non-session flag.

### Performance

- `OptionsDataFetcher` merge computes per-as-of counts once per run
  (`value_counts`) instead of one full-frame scan per requested date
  (required for multi-year root publications).

## 0.4.0 — 2026-11-07

### Added

- **Historical options EOD chains** (owner-selected slice of feat-020):
  US equity/ETF option chains from EODHD's UnicornBay marketplace through a
  dedicated chain pipeline that never touches `get_data()` padding,
  aggregation, or lifecycle bootstrap.
  - `OptionsDataFetcher.backfill(root, start, end, *, contracts=None,
    max_requests=None)` — the explicitly mutating operation: extracts under a
    per-run request budget, merges with prior observations (conflicting
    overlaps raise and leave the prior version intact), and publishes one
    versioned snapshot whose metadata is the coverage manifest.
  - `OptionsDataFetcher.read_chain(root, as_of, *, expiry=None)` — strictly
    read-only (never resolves keys, locks, creates, fetches, writes, or
    defrags) returning a `ChainResult` with frame + manifest and reasoned
    no-data cases (`root_not_ingested`, `outside_ingested_coverage`,
    `date_not_ingested`, `expiry_before_as_of`, `no_rows_for_expiry`, stored
    zero-day reasons).
  - `EodhdOptionsProvider` (`eodhd_options` registry name): exhaust-paging
    with continuation validation, documented offset-ceiling partitioning
    (expiration → right → strike thousandths), per-contract histories,
    `get_instrument_bounds`, quote-quality flags (zero/crossed/unresolved/
    non-session), typed credential-free errors.
  - Chain schema contract (`fin3/options_schemas.py`,
    `fin3/utils/options_validation.py`): sorted unique `("as_of", "contract")`
    MultiIndex, exact columns/dtypes, strict wire validation, coverage
    manifest conventions recording what is unverified (multiplier is
    **unavailable from the source and stays null**; clock/timezone/OI/volume/
    survivorship/adjustment conventions are recorded, not guessed).
  - Routing guards: `AssetType.OPTIONS` with loud fan-out (silent enum-value
    library-name fallback removed), options rejected by every bar-pipeline
    entry point, registry `get()`/`get_chain()` mutually exclusive.
  - `ArcticStorage.read_with_metadata()` — data + metadata from one
    `lib.read()`, so snapshots and their coverage can never tear apart.
- **Daily volatility-index close levels** (feat-022): Cboe `VIX`/`VIX3M`
  daily closes via a keyless provider (`cboe`), stored raw with
  `AssetType.INDEX_US` (XNYS session-alignment proxy, `indices-1d-cboe`,
  volume-0 observation semantics in the shared quality rules).

### Changed

- Unit-test environment isolation now also removes the raw `EODHD_API_KEY`
  variable, keeping offline runs credential-free.

### Limits

- Options: no forward scheduler, no intraday capture, no options-exchange
  calendar (XCBO), no put-call parity — feat-020 remains open. Live-verified
  against the real API (SHY root snapshot digest-equal to source; SPY bounds
  2023-12-29…2026-11-06 across real pages); the contract in
  `docs/options-eodhd.md` states the private non-commercial use terms.

## 0.3.0 — 2026-11-01

### Added

- Shared data-quality rule registry (feat-021) powering both validation
  stages and the integrity audit with write/audit error parity; provider
  golden fixtures with mutation coverage; deterministic statistical outlier
  detection (audit-only warning); `numpy` as a direct runtime dependency.

## 0.2.0 — 2026-10-31

### Added

- Declarative dataset manifests (feat-017): `fin3 ensure` / `fin3 sync` /
  `fin3 status` reconcile stored data with a YAML declaration, with drift
  state, cost ceilings, and per-symbol results.
- Test-suite remediation: real provider gating, signed-value gates,
  value-level assertions.
