"""Options EOD ingestion and read API.

``OptionsDataFetcher`` is the only sanctioned path for options chains: 
``backfill`` is the explicitly mutating operation (extract → merge →
validate → one committed data/coverage write per root symbol), while
``read_chain`` is strictly read-only — it never resolves an API key,
acquires a write lock, bootstraps metadata, or creates anything.

Chains never pass through OHLCV padding, aggregation, or lifecycle
bootstrap; coverage metadata lives in the symbol's ArcticDB metadata, not
in ``fin3-metadata``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import date, datetime, time, timedelta, timezone
from typing import Literal

import exchange_calendars
import pandas as pd
import structlog

from fin3.config.settings import ClientConfig, EodhdOptionsConfig
from fin3.exceptions import (
    ChainHistoryError,
    ChainHistoryReason,
    ConfigurationError,
    DQQuarantineError,
    DataValidationError,
    ProviderError,
    RequestLimitExceededError,
    SchemaValidationError,
    SnapshotVersionChangedError,
    StorageError,
)
from fin3.ingest_manifest import LIBRARY_INGEST_DEFAULTS, update_library_manifest
from fin3.quarantine import check_ingest_dq
from fin3.options_schemas import (
    CHAIN_CONVENTIONS,
    CHAIN_REPORT_ATTR,
    OPTIONS_EOD_LIBRARY,
    REASON_CORRUPT_STATE,
    REASON_DATE_NOT_INGESTED,
    REASON_EXPIRY_BEFORE_AS_OF,
    REASON_EXPIRY_BEFORE_WINDOW,
    REASON_INCOMPLETE_EXTRACTION,
    REASON_NO_CONTRACTS,
    REASON_NO_ROWS,
    REASON_NO_ROWS_FOR_EXPIRY,
    REASON_OUTSIDE_COVERAGE,
    REASON_ROOT_NOT_INGESTED,
    REASON_SNAPSHOT_VERSION_CHANGED,
    REASON_UNKNOWN_UNDERLYING,
    ChainCoverageManifest,
    ChainCoverageManifestV2,
    ChainDateCoverage,
    ChainFetchReport,
    ChainResult,
    ConventionKey,
    ConventionProvenance,
    OptionsDepthProbeReport,
    OptionsDepthProbeSample,
    OptionsLibraryManifest,
    OptionsProviderName,
    OptionsRootLibrarySummary,
    decode_stored_chain_frame,
    default_conventions_provenance,
    empty_chain_frame,
    options_library_for_provider,
    options_manifest_digest,
    parse_osi_contract,
    project_chain_columns,
)
from fin3.providers.base import ChainProvider
from fin3.providers.eodhd_options import EodhdOptionsProvider
from fin3.storage.base import StorageBackend, create_storage
from fin3.utils.options_validation import validate_chain_frame

logger = structlog.get_logger(__name__)

_PRECISE_REASONS = frozenset(
    {
        REASON_UNKNOWN_UNDERLYING,
        REASON_NO_CONTRACTS,
        REASON_EXPIRY_BEFORE_WINDOW,
    }
)

PROVIDER_NAME: Literal["eodhd_options"] = "eodhd_options"
ChainManifest = ChainCoverageManifest | ChainCoverageManifestV2


def _classify_session(day: date) -> bool:
    """Classify *day* against the XNYS session-label proxy.

    Raises ``ProviderError`` when the proxy's calendar coverage cannot
    classify the date — no invented booleans.
    """
    calendar = exchange_calendars.get_calendar("XNYS")
    try:
        return bool(calendar.is_session(pd.Timestamp(day)))
    except ValueError as exc:
        raise ProviderError(
            "XNYS session proxy cannot classify source observation dates"
        ) from exc


def _parse_manifest_metadata(
    metadata: object, *, require_complete: bool = True
) -> ChainManifest:
    """Parse and strictly validate stored v1 or v2 manifest metadata."""
    if not isinstance(metadata, dict):
        raise StorageError("stored options metadata is not a mapping")
    schema_version = metadata.get("schema_version")
    try:
        if schema_version == 1 and not isinstance(schema_version, bool):
            v1_manifest = ChainCoverageManifest.model_validate(metadata)
            if v1_manifest.conventions != CHAIN_CONVENTIONS:
                raise StorageError(
                    "stored options manifest conventions do not match the required "
                    "exact convention set"
                )
            manifest: ChainManifest = v1_manifest
        elif schema_version == 2 and not isinstance(schema_version, bool):
            manifest = ChainCoverageManifestV2.model_validate(metadata)
        else:
            raise StorageError(
                "stored options metadata is not a valid ChainCoverageManifest: "
                "schema_version must be integer 1 or 2"
            )
    except StorageError:
        raise
    except Exception as exc:
        raise StorageError(
            f"stored options metadata is not a valid ChainCoverageManifest: {exc}"
        ) from exc
    if require_complete:
        for day in manifest.days:
            if not day.extraction_complete:
                raise StorageError(
                    f"stored coverage for {day.as_of} is not marked extraction_complete"
                )
    return manifest


def _validate_manifest_structure(manifest: ChainManifest) -> None:
    """Validate metadata-only manifest invariants without loading chain rows."""
    coverage_days = [day.as_of for day in manifest.days]
    if len(set(coverage_days)) != len(coverage_days) or coverage_days != sorted(
        coverage_days
    ):
        raise StorageError("stored coverage days are not sorted and unique by as_of")
    for day in manifest.days:
        if day.contract_count == 0 and day.reason is None:
            raise StorageError(f"zero-count coverage day {day.as_of} lacks a reason")
        if day.contract_count > 0 and day.reason is not None:
            raise StorageError(
                f"observed coverage day {day.as_of} carries a zero-day reason"
            )
        if day.scope == "contracts":
            selected = day.selected_contracts
            if not selected or list(selected) != sorted(set(selected)):
                raise StorageError(
                    f"contract-scope coverage day {day.as_of} has invalid "
                    "selected_contracts"
                )
        elif day.selected_contracts is not None:
            raise StorageError(
                f"root-scope coverage day {day.as_of} must not carry "
                "selected_contracts"
            )
    observed = [day.as_of for day in manifest.days if day.contract_count > 0]
    first = observed[0] if observed else None
    last = observed[-1] if observed else None
    if manifest.first_observation != first or manifest.last_observation != last:
        raise StorageError(
            "manifest first/last observation do not match stored coverage days"
        )


def _validate_history_chunk_consistency(
    frame: pd.DataFrame,
    manifest: ChainManifest,
    day_by_date: dict[date, ChainDateCoverage],
    start_day: date,
    end_day: date,
) -> None:
    """Validate one chunk's rows against the metadata-only manifest view."""
    as_of_series = frame.index.get_level_values("as_of")
    observed_dates = sorted({ts.date() for ts in as_of_series}) if len(frame) else []
    outside = [day for day in observed_dates if day < start_day or day > end_day]
    if outside:
        raise StorageError(
            "stored chain chunk contains observation dates outside its requested "
            f"range: {[d.isoformat() for d in outside]}"
        )
    missing = [day for day in observed_dates if day not in day_by_date]
    if missing:
        raise StorageError(
            "observation dates missing coverage records: "
            f"{[d.isoformat() for d in missing]}"
        )
    per_day = as_of_series.value_counts() if len(frame) else pd.Series(dtype=int)
    for day in manifest.days:
        if day.as_of < start_day or day.as_of > end_day:
            continue
        actual = int(per_day.get(pd.Timestamp(day.as_of, tz="UTC"), 0))
        if actual != day.contract_count:
            raise StorageError(
                f"coverage contract_count for {day.as_of} is "
                f"{day.contract_count}, stored data holds {actual}"
            )


_CHUNK_KEYS: dict[str, Callable[[date], tuple[int, ...]]] = {
    "day": lambda day: (day.year, day.month, day.day),
    "week": lambda day: (day.isocalendar().year, day.isocalendar().week),
    "month": lambda day: (day.year, day.month),
    "quarter": lambda day: (day.year, (day.month - 1) // 3),
}


def _group_sessions(sessions: list[date], chunk: str) -> list[list[date]]:
    key_fn = _CHUNK_KEYS[chunk]
    groups: dict[tuple[int, ...], list[date]] = {}
    for session in sessions:
        groups.setdefault(key_fn(session), []).append(session)
    return list(groups.values())


def _xnys_sessions(start: date, end: date) -> list[date]:
    calendar = exchange_calendars.get_calendar("XNYS")
    try:
        stamps = calendar.sessions_in_range(pd.Timestamp(start), pd.Timestamp(end))
    except ValueError as exc:
        raise ProviderError(
            "XNYS session proxy cannot classify the history window"
        ) from exc
    return [stamp.date() for stamp in stamps]


def _validate_manifest_consistency(
    frame: pd.DataFrame, manifest: ChainManifest
) -> None:
    """Check stored manifest/frame agreement; corrupt state raises StorageError."""
    as_of_series = frame.index.get_level_values("as_of")
    observed = sorted({ts.date() for ts in as_of_series}) if len(frame) else []
    coverage_days = [day.as_of for day in manifest.days]
    if len(set(coverage_days)) != len(coverage_days) or coverage_days != sorted(
        coverage_days
    ):
        raise StorageError(
            "stored coverage days are not sorted and unique by as_of"
        )
    missing = [day for day in observed if day not in set(coverage_days)]
    if missing:
        raise StorageError(
            "observation dates missing coverage records: "
            f"{[d.isoformat() for d in missing]}"
        )
    per_day = (
        frame.index.get_level_values("as_of").value_counts()
        if len(frame)
        else pd.Series(dtype=int)
    )
    for day in manifest.days:
        actual = int(per_day.get(pd.Timestamp(day.as_of, tz="UTC"), 0))
        if actual != day.contract_count:
            raise StorageError(
                f"coverage contract_count for {day.as_of} is "
                f"{day.contract_count}, stored data holds {actual}"
            )
        if day.contract_count == 0 and day.reason is None:
            raise StorageError(
                f"zero-count coverage day {day.as_of} lacks a reason"
            )
        if day.contract_count > 0 and day.reason is not None:
            raise StorageError(
                f"observed coverage day {day.as_of} carries a zero-day reason"
            )
        if day.scope == "contracts":
            selected = day.selected_contracts
            if not selected or list(selected) != sorted(set(selected)):
                raise StorageError(
                    f"contract-scope coverage day {day.as_of} has invalid "
                    "selected_contracts"
                )
        elif day.selected_contracts is not None:
            raise StorageError(
                f"root-scope coverage day {day.as_of} must not carry "
                "selected_contracts"
            )
    first = min(observed) if observed else None
    last = max(observed) if observed else None
    if manifest.first_observation != first or manifest.last_observation != last:
        raise StorageError(
            "manifest first/last observation do not match stored chain data"
        )


class _OptionChainStream:
    """Single-version, range-chunked iterator of observed per-day chains."""

    def __init__(
        self,
        *,
        storage: StorageBackend,
        library: str,
        root: str,
        chunk_groups: list[list[date]],
        manifest: ChainManifest,
        day_by_date: dict[date, ChainDateCoverage],
        version: int,
        read_columns: tuple[str, ...] | None,
        validation_columns: tuple[str, ...],
    ) -> None:
        self._storage = storage
        self._library = library
        self._root = root
        self._chunk_groups = chunk_groups
        self._manifest = manifest
        self._day_by_date = day_by_date
        self._version = version
        self._read_columns = read_columns
        self._validation_columns = validation_columns
        self._expected_metadata = manifest.model_dump(mode="json")

    def _snapshot_error(
        self, message: str, *, reason: ChainHistoryReason
    ) -> ChainHistoryError:
        return ChainHistoryError(
            message,
            status="error",
            reason=reason,
            manifest=self._manifest,
        )

    def __iter__(self) -> Iterator[ChainResult]:
        for group in self._chunk_groups:
            start_day = group[0]
            end_day = group[-1]
            chunk_start = datetime.combine(
                start_day, time.min, tzinfo=timezone.utc
            )
            chunk_end = datetime.combine(end_day, time.max, tzinfo=timezone.utc)
            try:
                snapshot = self._storage.read_snapshot(
                    self._library,
                    self._root,
                    date_range=(chunk_start, chunk_end),
                    columns=(
                        list(self._read_columns)
                        if self._read_columns is not None
                        else None
                    ),
                    version=self._version,
                )
            except SnapshotVersionChangedError as exc:
                raise self._snapshot_error(
                    f"stored snapshot for root {self._root} changed while "
                    f"streaming chunk {start_day.isoformat()}..{end_day.isoformat()}: "
                    f"{exc}",
                    reason=REASON_SNAPSHOT_VERSION_CHANGED,
                ) from exc
            except StorageError as exc:
                raise self._snapshot_error(
                    f"failed to read stored chain chunk for root {self._root} "
                    f"over {start_day.isoformat()}..{end_day.isoformat()}: {exc}",
                    reason=REASON_CORRUPT_STATE,
                ) from exc
            if snapshot is None:
                raise self._snapshot_error(
                    f"stored snapshot for root {self._root} disappeared while "
                    f"streaming chunk {start_day.isoformat()}..{end_day.isoformat()}",
                    reason=REASON_SNAPSHOT_VERSION_CHANGED,
                )
            if snapshot.version != self._version:
                raise self._snapshot_error(
                    f"stored snapshot for root {self._root} changed from version "
                    f"{self._version} to {snapshot.version} while streaming",
                    reason=REASON_SNAPSHOT_VERSION_CHANGED,
                )
            if snapshot.metadata != self._expected_metadata:
                try:
                    chunk_manifest = _parse_manifest_metadata(
                        snapshot.metadata, require_complete=False
                    )
                except StorageError as exc:
                    raise self._snapshot_error(
                        f"stored manifest for root {self._root} became corrupt "
                        f"while streaming: {exc}",
                        reason=REASON_CORRUPT_STATE,
                    ) from exc
                if chunk_manifest != self._manifest:
                    raise self._snapshot_error(
                        f"stored manifest for root {self._root} changed while "
                        "streaming",
                        reason=REASON_SNAPSHOT_VERSION_CHANGED,
                    )
            try:
                frame = decode_stored_chain_frame(
                    snapshot.data, self._validation_columns
                )
                validate_chain_frame(frame, columns=self._validation_columns)
                _validate_history_chunk_consistency(
                    frame,
                    self._manifest,
                    self._day_by_date,
                    start_day,
                    end_day,
                )
            except SchemaValidationError as exc:
                raise self._snapshot_error(
                    f"stored chain chunk for root {self._root} over "
                    f"{start_day.isoformat()}..{end_day.isoformat()} is corrupt: "
                    f"{exc}",
                    reason=REASON_CORRUPT_STATE,
                ) from exc
            except StorageError as exc:
                raise self._snapshot_error(
                    f"stored chain chunk for root {self._root} over "
                    f"{start_day.isoformat()}..{end_day.isoformat()} disagrees "
                    f"with its manifest: {exc}",
                    reason=REASON_CORRUPT_STATE,
                ) from exc

            as_of_level = frame.index.get_level_values("as_of")
            for session in group:
                day_ts = pd.Timestamp(session, tz="UTC")
                day_frame = frame.loc[as_of_level == day_ts].copy()
                if day_frame.empty:
                    raise self._snapshot_error(
                        f"stored chain chunk for root {self._root} lacks rows for "
                        f"requested session {session.isoformat()}",
                        reason=REASON_CORRUPT_STATE,
                    )
                yield ChainResult(
                    data=day_frame,
                    manifest=self._manifest,
                    status="observed",
                    reason=None,
                )


def _read_options_library_manifest(
    storage: StorageBackend,
    library: str,
    provider_name: OptionsProviderName,
) -> OptionsLibraryManifest:
    """Build a read-only multi-root summary from stored metadata only."""
    summaries: list[OptionsRootLibrarySummary] = []
    for symbol in sorted(storage.list_symbols(library)):
        metadata_entry = storage.read_metadata(library, symbol)
        if metadata_entry is None:
            raise StorageError(
                f"options root {symbol!r} disappeared while reading library manifest"
            )
        try:
            manifest = _parse_manifest_metadata(
                metadata_entry.metadata, require_complete=False
            )
        except StorageError as exc:
            raise StorageError(
                f"stored options metadata for root {symbol!r} is corrupt: {exc}"
            ) from exc
        if manifest.root != symbol:
            raise StorageError(
                f"stored options manifest root {manifest.root!r} does not match "
                f"symbol {symbol!r}"
            )
        if manifest.provider != provider_name:
            raise StorageError(
                f"stored options manifest provider {manifest.provider!r} does not "
                f"match library provider {provider_name!r}"
            )
        observed_days = {
            day.as_of for day in manifest.days if day.contract_count > 0
        }
        if (
            manifest.first_observation is not None
            and manifest.last_observation is not None
        ):
            sessions = _xnys_sessions(
                manifest.first_observation, manifest.last_observation
            )
            missing_xnys = sum(1 for session in sessions if session not in observed_days)
        else:
            missing_xnys = 0
        incomplete = sum(
            1 for day in manifest.days if not day.extraction_complete
        )
        summaries.append(
            OptionsRootLibrarySummary(
                root=symbol,
                first_observation=manifest.first_observation,
                last_observation=manifest.last_observation,
                observed_sessions=len(observed_days),
                missing_xnys_sessions=missing_xnys,
                incomplete_sessions=incomplete,
                root_manifest_digest=options_manifest_digest(manifest),
            )
        )
    return OptionsLibraryManifest(
        schema_version=1,
        library=library,
        provider=provider_name,
        roots=tuple(summaries),
    )


def read_options_library_manifest(
    storage: StorageBackend,
    *,
    library: str = OPTIONS_EOD_LIBRARY,
    provider: OptionsProviderName | None = None,
) -> OptionsLibraryManifest:
    """Read one options library's multi-root manifest; strictly read-only."""
    reverse: dict[str, OptionsProviderName] = {
        "options-eod-eodhd": "eodhd_options",
        "options-eod-orats": "orats_eod",
    }
    if provider is None:
        try:
            provider_name = reverse[library]
        except KeyError as exc:
            raise ValueError(
                f"unknown options library {library!r}; expected one of "
                f"{sorted(reverse)}"
            ) from exc
    else:
        try:
            expected_library = options_library_for_provider(provider)
        except ValueError as exc:
            raise ConfigurationError(str(exc)) from exc
        if expected_library != library:
            raise ValueError(
                f"provider {provider!r} maps to library {expected_library!r}, "
                f"not {library!r}"
            )
        provider_name = provider
    return _read_options_library_manifest(storage, library, provider_name)


class OptionsDataFetcher:
    """Root-snapshot publisher and read-only accessor for options EOD chains."""

    def __init__(
        self,
        config: ClientConfig,
        *,
        storage: StorageBackend | None = None,
        provider: OptionsProviderName = "eodhd_options",
    ) -> None:
        """Store config, provider identity, and storage; no I/O work.

        Parameters
        ----------
        config : ClientConfig
            Top-level client configuration (storage/lock plus optional raw
            ``EODHD_API_KEY`` and options provider config).
        storage : StorageBackend or None
            Storage override; default builds via
            :func:`fin3.storage.create_storage`.
        provider : OptionsProviderName
            Closed options-provider registry key; selects the provider-named
            library (``eodhd_options`` -> ``options-eod-eodhd``,
            ``orats_eod`` -> ``options-eod-orats``). Read-only paths are
            provider-free; unimplemented providers fail on ``backfill``.
        """
        self._config = config
        if not isinstance(provider, str):
            raise ConfigurationError("options provider must be a string")
        try:
            self._library = options_library_for_provider(provider)
        except ValueError as exc:
            raise ConfigurationError(str(exc)) from exc
        self._provider_name: OptionsProviderName = provider
        self._storage: StorageBackend = (
            storage if storage is not None else create_storage(config)
        )
        self._provider: ChainProvider | None = None

    # -- provider resolution ---------------------------------------------

    def _resolve_provider(self) -> ChainProvider:
        """Lazily resolve the options provider with credentials applied.

        A configured ``EodhdOptionsConfig`` under ``eodhd_options`` is used
        as-is when it carries a key; otherwise it is copied with the raw
        secret. With no provider config, the default config is constructed
        with the raw secret. Wrong config types are configuration errors,
        never fallbacks. Missing keys raise at fetch time (reads unaffected).
        """
        if self._provider is not None:
            return self._provider
        if self._provider_name != PROVIDER_NAME:
            raise ConfigurationError(
                f"options provider {self._provider_name!r} is not implemented "
                "for backfill; read-only paths remain available"
            )
        raw_key = self._config.eodhd_api_key
        if raw_key is not None and not raw_key.get_secret_value().strip():
            # Blank raw values are harmless for reads; when ingestion
            # resolves the key they behave as missing (the provider raises
            # ConfigurationError at fetch time).
            raw_key = None
        configured = self._config.providers.get(PROVIDER_NAME)
        if configured is not None:
            if not isinstance(configured, EodhdOptionsConfig):
                raise ConfigurationError(
                    "provider 'eodhd_options' must be configured with "
                    "EodhdOptionsConfig"
                )
            config = configured
            if config.api_key is None or not config.api_key.get_secret_value().strip():
                config = config.model_copy(update={"api_key": raw_key})
        else:
            config = EodhdOptionsConfig(api_key=raw_key)
        self._provider = EodhdOptionsProvider(config)
        return self._provider

    def _effective_cap(self, max_requests: int | None) -> int:
        if max_requests is not None:
            return max_requests
        configured = self._config.providers.get(PROVIDER_NAME)
        if isinstance(configured, EodhdOptionsConfig):
            return configured.max_requests()
        return EodhdOptionsConfig().max_requests()

    # -- input validation ---------------------------------------------------

    @staticmethod
    def _normalize_root(root: str) -> str:
        if not isinstance(root, str):
            raise ValueError("root must be a string")
        normalized = root.strip().upper()
        if not normalized:
            raise ValueError("root must be nonempty")
        return normalized

    @staticmethod
    def _validate_dates(start: date, end: date) -> None:
        if isinstance(start, datetime) or isinstance(end, datetime):
            raise ValueError("start/end must be datetime.date, not datetime")
        if not isinstance(start, date) or not isinstance(end, date):
            raise ValueError("start/end must be datetime.date")
        if start > end:
            raise ValueError(f"start {start} is after end {end}")

    @staticmethod
    def _validate_as_of(as_of: date) -> date:
        if isinstance(as_of, datetime) or not isinstance(as_of, date):
            raise ValueError("as_of must be a datetime.date")
        return as_of

    # -- backfill -----------------------------------------------------------

    def backfill(
        self,
        root: str,
        start: date,
        end: date,
        *,
        contracts: Sequence[str] | None = None,
        max_requests: int | None = None,
        manifest_version: Literal[1, 2] | None = None,
        conventions_provenance: Mapping[ConventionKey, ConventionProvenance] | None = None,
        occ_adjustments_in_window: tuple[str, ...] | None = None,
        underlying_snapshot_price: float | None = None,
    ) -> ChainManifest:
        """Extract, merge, and publish one root snapshot version.

        Holds the per-symbol lock through extraction, old-state read,
        validation, and the single-symbol publication. A failure before
        ``write()`` leaves existing data/coverage intact.
        """
        symbol = self._normalize_root(root)
        self._validate_dates(start, end)
        if isinstance(manifest_version, bool) or manifest_version not in (None, 1, 2):
            raise ValueError("manifest_version must be 1, 2, or None")
        if contracts is not None:
            if isinstance(contracts, str) or not isinstance(contracts, Sequence):
                raise ValueError("contracts must be a sequence of strings or None")
            if not contracts:
                raise ValueError("contracts selection must be nonempty when provided")
        cap = self._effective_cap(max_requests)
        provider = self._resolve_provider()

        with self._storage.lock_symbol(self._library, symbol):
            frame = provider.fetch_history(
                symbol,
                start,
                end,
                contracts=contracts,
                max_requests=max_requests,
            )
            report = self._consume_report(frame, symbol, start, end, contracts, cap)
            existing = self._read_stored_state(symbol)
            merged_frame, merged_days = self._merge(
                existing, frame, report, start, end
            )
            dq_high = check_ingest_dq(
                self._storage,
                merged_frame,
                library=self._library,
                symbol=symbol,
            )
            validate_chain_frame(merged_frame)
            if dq_high:
                raise DQQuarantineError(
                    f"ingest DQ blocked publication for {self._library}/{symbol}: "
                    + ", ".join(record.record_id for record in dq_high),
                    records=dq_high,
                )
            manifest = self._build_manifest(
                symbol,
                merged_frame,
                merged_days,
                report,
                existing_manifest=existing[1] if existing is not None else None,
                manifest_version=manifest_version,
                conventions_provenance=conventions_provenance,
                occ_adjustments_in_window=occ_adjustments_in_window,
                underlying_snapshot_price=underlying_snapshot_price,
            )
            _validate_manifest_consistency(merged_frame, manifest)
            self._storage.write(
                self._library,
                symbol,
                merged_frame,
                metadata=manifest.model_dump(mode="json"),
            )
            if self._library in LIBRARY_INGEST_DEFAULTS:
                update_library_manifest(
                    self._storage, self._library, event_start=start
                )
        logger.info(
            "options.backfilled",
            root=symbol,
            start=start.isoformat(),
            end=end.isoformat(),
            rows=len(merged_frame),
            requests_used=report.requests_used,
        )
        return manifest

    def _consume_report(
        self,
        frame: pd.DataFrame,
        symbol: str,
        start: date,
        end: date,
        contracts: Sequence[str] | None,
        cap: int,
    ) -> ChainFetchReport:
        """Validate the mandatory provider report against the actual call."""
        raw = frame.attrs.get(CHAIN_REPORT_ATTR)
        if raw is None:
            raise ProviderError(
                "provider returned no chain fetch report in frame attrs"
            )
        try:
            report = ChainFetchReport.model_validate(raw)
        except Exception as exc:
            raise ProviderError(
                f"provider chain fetch report is invalid: {exc}"
            ) from exc
        if report.root != symbol or report.start != start or report.end != end:
            raise ProviderError(
                "provider chain fetch report does not match the requested "
                "root/window"
            )
        expected_scope: Literal["root", "contracts"] = (
            "contracts" if contracts is not None else "root"
        )
        if report.scope != expected_scope:
            raise ProviderError(
                f"provider chain fetch report scope {report.scope!r} does not "
                f"match the call ({expected_scope!r})"
            )
        if contracts is None:
            if report.selected_contracts is not None:
                raise ProviderError(
                    "root-scope report must not carry selected_contracts"
                )
        else:
            if report.selected_contracts is None:
                raise ProviderError(
                    "contract-scope report must carry selected_contracts"
                )
            if tuple(report.selected_contracts) != tuple(
                sorted({c.strip().upper() for c in contracts})
            ):
                raise ProviderError(
                    "contract-scope report selection does not match the call"
                )
        if not report.extraction_complete:
            raise ProviderError("provider report is not extraction_complete")
        if report.retrieved_at.tzinfo is None:
            raise ProviderError("provider report retrieved_at must be UTC-aware")
        if report.requests_used > cap:
            raise ProviderError(
                f"provider report requests_used {report.requests_used} exceeds "
                f"the run cap {cap}"
            )
        return report

    def _read_stored_state(
        self, symbol: str
    ) -> tuple[pd.DataFrame, ChainManifest] | None:
        """Read and fully validate the existing root snapshot, or None."""
        result = self._storage.read_with_metadata(self._library, symbol)
        if result is None:
            return None
        stored_frame, metadata = result
        if not metadata:
            raise StorageError(
                f"stored options root {symbol!r} has no coverage manifest"
            )
        manifest = _parse_manifest_metadata(metadata)
        if manifest.root != symbol:
            raise StorageError(
                f"stored options manifest root {manifest.root!r} does not "
                f"match symbol {symbol!r}"
            )
        frame = decode_stored_chain_frame(stored_frame)
        validate_chain_frame(frame)
        _validate_manifest_consistency(frame, manifest)
        return frame, manifest

    def _merge(
        self,
        existing: tuple[pd.DataFrame, ChainManifest] | None,
        new_frame: pd.DataFrame,
        report: ChainFetchReport,
        start: date,
        end: date,
    ) -> tuple[pd.DataFrame, dict[date, ChainDateCoverage]]:
        """Merge the new extract under prior observations and coverage.

        Equal overlapping rows are harmless; conflicting overlapping rows
        raise ``DataValidationError`` naming the key and leave storage
        unchanged. DataFrame attrs are ignored for row comparison (the
        report is consumed explicitly).
        """
        if existing is None:
            base = empty_chain_frame()
            days: dict[date, ChainDateCoverage] = {}
        else:
            base, base_manifest = existing
            days = {day.as_of: day for day in base_manifest.days}

        if base.empty:
            merged = new_frame.copy()
        elif new_frame.empty:
            merged = base.copy()
        else:
            self._check_overlaps(base, new_frame)
            combined = pd.concat([base, new_frame])
            merged = combined[~combined.index.duplicated(keep="first")].sort_index()
            for column in merged.columns:
                merged[column] = merged[column].astype(base[column].dtype)

        # Coverage: requested calendar dates only are recomputed; coverage
        # for prior days outside the request is preserved as-is. Per-as-of
        # counts are computed once from the unique merged index (same
        # pattern as _validate_manifest_consistency) instead of one
        # full-frame scan per requested day.
        per_day = (
            merged.index.get_level_values("as_of").value_counts()
            if not merged.empty
            else pd.Series(dtype=int)
        )
        day = start
        new_days: dict[date, ChainDateCoverage] = dict(days)
        while day <= end:
            as_of_ts = pd.Timestamp(day, tz="UTC")
            actual = int(per_day.get(as_of_ts, 0))
            previous = days.get(day)
            new_days[day] = self._merge_coverage_day(day, actual, previous, report)
            day += timedelta(days=1)
        return merged, new_days

    def _merge_coverage_day(
        self,
        day: date,
        actual: int,
        previous: ChainDateCoverage | None,
        report: ChainFetchReport,
    ) -> ChainDateCoverage:
        """Fold one requested date's coverage record per the merge rules."""
        scope: Literal["root", "contracts"]
        if previous is None:
            scope = report.scope
            selected = report.selected_contracts
            reference = report.reference_contract_count
        elif previous.scope == "root":
            if report.scope == "root":
                scope = "root"
                selected = None
                reference = report.reference_contract_count
            else:
                # An existing successful root-scope record dominates a new
                # contract-scope extract.
                scope = "root"
                selected = None
                reference = previous.reference_contract_count
        else:
            if report.scope == "root":
                scope = "root"
                selected = None
                reference = report.reference_contract_count
            else:
                previous_selected = previous.selected_contracts or ()
                new_selected = report.selected_contracts or ()
                union = tuple(sorted(set(previous_selected) | set(new_selected)))
                scope = "contracts"
                selected = union
                reference = len(union)

        reason: str | None = None
        if actual == 0:
            if report.reason is not None and report.reason in _PRECISE_REASONS:
                reason = report.reason
            elif previous is not None and previous.reason in _PRECISE_REASONS:
                # Preserve old precise zero-day reasons when a narrower
                # contract selection is added to an existing day.
                reason = previous.reason
            else:
                try:
                    reason = (
                        "non_session" if not _classify_session(day) else REASON_NO_ROWS
                    )
                except ProviderError:
                    reason = REASON_NO_ROWS
        return ChainDateCoverage(
            as_of=day,
            contract_count=actual,
            scope=scope,
            selected_contracts=selected,
            reference_contract_count=reference,
            extraction_complete=True,
            reason=reason,
        )

    @staticmethod
    def _check_overlaps(base: pd.DataFrame, new_frame: pd.DataFrame) -> None:
        """Raise DataValidationError on conflicting overlapping rows."""
        shared_keys = base.index.intersection(new_frame.index)
        if len(shared_keys) == 0:
            return
        base_shared = base.loc[shared_keys]
        new_shared = new_frame.loc[shared_keys]
        for column in base.columns:
            left = base_shared[column]
            right = new_shared[column]
            if column in ("bid_timestamp_utc", "ask_timestamp_utc"):
                equal = (left == right) | (left.isna() & right.isna())
            elif left.dtype == bool:
                equal = left == right
            else:
                left_num = pd.to_numeric(left, errors="coerce")
                right_num = pd.to_numeric(right, errors="coerce")
                equal = (left_num == right_num) | (
                    left_num.isna() & right_num.isna()
                )
            if not bool(equal.all()):
                mismatched = shared_keys[~equal]
                key = mismatched[0]
                raise DataValidationError(
                    f"conflicting overlapping chain rows at "
                    f"({key[0].date().isoformat()}, {key[1]}) in column "
                    f"{column!r}; storage left unchanged"
                )

    def _build_manifest(
        self,
        symbol: str,
        merged_frame: pd.DataFrame,
        days: dict[date, ChainDateCoverage],
        report: ChainFetchReport,
        *,
        existing_manifest: ChainManifest | None = None,
        manifest_version: Literal[1, 2] | None = None,
        conventions_provenance: Mapping[ConventionKey, ConventionProvenance] | None = None,
        occ_adjustments_in_window: tuple[str, ...] | None = None,
        underlying_snapshot_price: float | None = None,
    ) -> ChainManifest:
        observed = sorted({ts.date() for ts in merged_frame.index.get_level_values("as_of")})
        first = observed[0] if observed else None
        last = observed[-1] if observed else None
        day_tuple = tuple(sorted(days.values(), key=lambda d: d.as_of))
        use_v2 = (
            manifest_version == 2
            or (
                manifest_version is None
                and isinstance(existing_manifest, ChainCoverageManifestV2)
            )
        )
        if use_v2:
            if isinstance(existing_manifest, ChainCoverageManifestV2):
                provider_name = existing_manifest.provider
                default_provenance = dict(existing_manifest.conventions_provenance)
                default_occ = existing_manifest.occ_adjustments_in_window
                default_price = existing_manifest.underlying_snapshot_price
            else:
                provider_name = self._provider_name
                default_provenance = default_conventions_provenance()
                default_occ = None
                default_price = None
            return ChainCoverageManifestV2(
                schema_version=2,
                provider=provider_name,
                root=symbol,
                first_observation=first,
                last_observation=last,
                days=day_tuple,
                retrieved_at=report.retrieved_at,
                requests_used=report.requests_used,
                conventions_provenance=dict(
                    conventions_provenance
                    if conventions_provenance is not None
                    else default_provenance
                ),
                occ_adjustments_in_window=(
                    occ_adjustments_in_window
                    if occ_adjustments_in_window is not None
                    else default_occ
                ),
                underlying_snapshot_price=(
                    underlying_snapshot_price
                    if underlying_snapshot_price is not None
                    else default_price
                ),
            )
        return ChainCoverageManifest(
            schema_version=1,
            provider=PROVIDER_NAME,
            root=symbol,
            first_observation=first,
            last_observation=last,
            days=day_tuple,
            retrieved_at=report.retrieved_at,
            requests_used=report.requests_used,
            conventions=dict(CHAIN_CONVENTIONS),
        )

    # -- reads --------------------------------------------------------------

    def read_chain(
        self, root: str, as_of: date, *, expiry: date | None = None
    ) -> ChainResult:
        """Read one root/date chain from storage; strictly read-only.

        No API key resolution, provider construction, write lock, library
        creation, metadata bootstrap, fetch, update, write, or defrag happens
        here. No-data precedence: expired-expiry filter, then the stored
        root snapshot, then coverage lookup before any min/max check.
        """
        symbol = self._normalize_root(root)
        as_of = self._validate_as_of(as_of)
        if expiry is not None:
            if isinstance(expiry, datetime) or not isinstance(expiry, date):
                raise ValueError("expiry must be a datetime.date or None")
            if expiry < as_of:
                return ChainResult(
                    data=empty_chain_frame(),
                    manifest=None,
                    status="no_data",
                    reason=REASON_EXPIRY_BEFORE_AS_OF,
                )
        result = self._storage.read_with_metadata(self._library, symbol)
        if result is None:
            return ChainResult(
                data=empty_chain_frame(),
                manifest=None,
                status="no_data",
                reason=REASON_ROOT_NOT_INGESTED,
            )
        stored_frame, metadata = result
        if not metadata:
            raise StorageError(
                f"stored options root {symbol!r} has no coverage manifest"
            )
        manifest = _parse_manifest_metadata(metadata)
        frame = decode_stored_chain_frame(stored_frame)
        validate_chain_frame(frame)
        _validate_manifest_consistency(frame, manifest)

        as_of_ts = pd.Timestamp(as_of, tz="UTC")
        day_record: ChainDateCoverage | None = None
        for day in manifest.days:
            if day.as_of == as_of:
                day_record = day
                break
        if day_record is not None:
            level = frame.index.get_level_values("as_of")
            day_frame = frame[level == as_of_ts]
            if expiry is not None:
                day_frame = day_frame[day_frame["expiry"] == expiry.isoformat()]
                if day_frame.empty:
                    return ChainResult(
                        data=empty_chain_frame(),
                        manifest=manifest,
                        status="no_data",
                        reason=REASON_NO_ROWS_FOR_EXPIRY,
                    )
            if day_frame.empty and day_record.reason is not None:
                return ChainResult(
                    data=empty_chain_frame(),
                    manifest=manifest,
                    status="no_data",
                    reason=day_record.reason,
                )
            return ChainResult(
                data=day_frame.copy(),
                manifest=manifest,
                status="observed",
                reason=None,
            )
        # Absent from coverage: range check spans the union of coverage and
        # observation dates (observations always carry coverage records).
        reason: str
        if manifest.days:
            span_low = min(day.as_of for day in manifest.days)
            span_high = max(day.as_of for day in manifest.days)
            if as_of < span_low or as_of > span_high:
                reason = REASON_OUTSIDE_COVERAGE
            else:
                reason = REASON_DATE_NOT_INGESTED
        else:
            reason = REASON_OUTSIDE_COVERAGE
        return ChainResult(
            data=empty_chain_frame(),
            manifest=manifest,
            status="no_data",
            reason=reason,
        )

    def read_library_manifest(self) -> OptionsLibraryManifest:
        """Read a metadata-only summary of every root in this options library."""
        return _read_options_library_manifest(
            self._storage, self._library, self._provider_name
        )

    def probe_depth(
        self,
        root: str,
        contracts: Sequence[str],
        *,
        max_requests: int = 10,
        projected_requests_per_root_day: int | None = None,
        projected_root_days: int | None = None,
        cost_per_request: float | None = None,
    ) -> OptionsDepthProbeReport:
        """Run a bounded contract-sample depth probe for one root (O5).

        This probe never pulls a full root-day chain. It asks the provider for
        source observation bounds on a small caller-supplied sample of expired
        contracts (for example a few 2020-03 and 2022 contracts), enforces the
        hard ``max_requests`` cap across all sample calls, and reports the
        observed date span, 2020-03/2022 availability, pre-expiry witness
        candidates, and optional request/cost extrapolation. Live calls remain
        owner-gated; tests use offline stubs.
        """
        symbol = self._normalize_root(root)
        if isinstance(contracts, str) or not isinstance(contracts, Sequence):
            raise ValueError("contracts must be a nonempty sequence of OSI contracts")
        if not contracts:
            raise ValueError("contracts must be a nonempty sequence of OSI contracts")
        if isinstance(max_requests, bool) or not isinstance(max_requests, int) or max_requests <= 0:
            raise ValueError("max_requests must be a positive integer")
        for label, value in (
            ("projected_requests_per_root_day", projected_requests_per_root_day),
            ("projected_root_days", projected_root_days),
        ):
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 0
            ):
                raise ValueError(f"{label} must be a nonnegative integer or None")
        if cost_per_request is not None:
            if isinstance(cost_per_request, bool) or not isinstance(
                cost_per_request, (int, float)
            ):
                raise ValueError("cost_per_request must be a nonnegative number or None")
            cost_value = float(cost_per_request)
            if not (cost_value >= 0 and cost_value == cost_value and cost_value != float("inf")):
                raise ValueError("cost_per_request must be finite and nonnegative")
        else:
            cost_value = None

        normalized_contracts: list[str] = []
        for contract in contracts:
            if not isinstance(contract, str) or not contract.strip():
                raise ValueError("contracts must contain nonblank OSI strings")
            normalized = contract.strip().upper()
            parse_osi_contract(normalized)
            normalized_contracts.append(normalized)
        if len(set(normalized_contracts)) != len(normalized_contracts):
            raise ValueError("contracts must not contain duplicates")

        provider = self._resolve_provider()
        usage_fn = getattr(provider, "get_instrument_bounds_with_usage", None)
        bounds_fn = getattr(provider, "get_instrument_bounds", None)
        if usage_fn is None and bounds_fn is None:
            raise ProviderError(
                f"options provider {self._provider_name!r} does not support depth probing"
            )

        requests_used = 0
        samples: list[OptionsDepthProbeSample] = []
        for contract in normalized_contracts:
            remaining = max_requests - requests_used
            if remaining <= 0:
                raise RequestLimitExceededError(
                    f"options depth probe for {symbol} needs more than "
                    f"{max_requests} requests",
                    requests_used=requests_used + 1,
                    max_requests=max_requests,
                )
            if usage_fn is not None:
                bounds, used = usage_fn(contract, max_requests=remaining)
            elif bounds_fn is not None:
                bounds = bounds_fn(contract, max_requests=remaining)
                used = 2 if remaining >= 2 else 1
            else:  # pragma: no cover - guarded above
                raise ProviderError(
                    f"options provider {self._provider_name!r} does not support "
                    "depth probing"
                )
            if isinstance(used, bool) or not isinstance(used, int) or used < 0:
                raise ProviderError("provider returned an invalid probe request count")
            requests_used += used
            if requests_used > max_requests:
                raise RequestLimitExceededError(
                    f"options depth probe for {symbol} exceeded its "
                    f"{max_requests}-request cap",
                    requests_used=requests_used,
                    max_requests=max_requests,
                )
            if not isinstance(bounds, dict):
                raise ProviderError("provider returned invalid contract bounds")
            first = bounds.get("first_observation")
            last = bounds.get("last_observation")
            if isinstance(first, str):
                first = date.fromisoformat(first)
            if isinstance(last, str):
                last = date.fromisoformat(last)
            if first is not None and not isinstance(first, date):
                raise ProviderError("first_observation must be a date or null")
            if last is not None and not isinstance(last, date):
                raise ProviderError("last_observation must be a date or null")
            if first is not None and last is not None and first > last:
                raise ProviderError("first_observation must not follow last_observation")
            samples.append(
                OptionsDepthProbeSample(
                    contract=contract,
                    first_observation=first,
                    last_observation=last,
                )
            )

        firsts = [s.first_observation for s in samples if s.first_observation is not None]
        lasts = [s.last_observation for s in samples if s.last_observation is not None]
        earliest = min(firsts) if firsts else None
        latest = max(lasts) if lasts else None

        def _overlaps(start: date, end: date) -> bool:
            return any(
                sample.first_observation is not None
                and sample.last_observation is not None
                and sample.first_observation <= end
                and sample.last_observation >= start
                for sample in samples
            )

        witnesses: list[str] = []
        for sample in samples:
            expiry = parse_osi_contract(sample.contract).expiry
            if (
                expiry.year in (2020, 2022)
                and sample.first_observation is not None
                and sample.last_observation is not None
                and sample.first_observation < expiry
                and sample.last_observation <= expiry
            ):
                witnesses.append(sample.contract)

        projected_total: int | None = None
        projected_cost: float | None = None
        if (
            projected_requests_per_root_day is not None
            and projected_root_days is not None
        ):
            projected_total = projected_requests_per_root_day * projected_root_days
            if cost_value is not None:
                projected_cost = projected_total * cost_value

        return OptionsDepthProbeReport(
            schema_version=1,
            root=symbol,
            provider=self._provider_name,
            samples=tuple(samples),
            earliest_available_date=earliest,
            latest_available_date=latest,
            covid_2020_03_available=_overlaps(date(2020, 3, 1), date(2020, 3, 31)),
            bear_2022_available=_overlaps(date(2022, 1, 1), date(2022, 12, 31)),
            expired_worthless_witnesses=tuple(witnesses),
            requests_used=requests_used,
            max_requests=max_requests,
            projected_requests_per_root_day=projected_requests_per_root_day,
            projected_root_days=projected_root_days,
            projected_total_requests=projected_total,
            cost_per_request=cost_value,
            projected_cost=projected_cost,
        )

    def iter_chains(
        self,
        root: str,
        start: date,
        end: date,
        *,
        chunk: str = "month",
        columns: Sequence[str] | None = None,
    ) -> Iterator[ChainResult]:
        """Stream observed per-day chains over one consistent stored snapshot.

        Reads metadata-only for preflight, pins the root's current storage
        version, then reads and validates one bounded calendar chunk at a
        time. Only XNYS sessions in inclusive ``[start, end]`` are yielded;
        every requested session must be present, complete, and observed.
        Strictly read-only: no provider resolution, locks, writes, or library
        creation.
        """
        symbol = self._normalize_root(root)
        self._validate_dates(start, end)
        if not isinstance(chunk, str) or chunk not in _CHUNK_KEYS:
            raise ValueError(
                f"chunk must be one of {sorted(_CHUNK_KEYS)}, got {chunk!r}"
            )
        validation_columns = project_chain_columns(columns)
        read_columns = None if columns is None else validation_columns
        sessions = _xnys_sessions(start, end)

        try:
            metadata_entry = self._storage.read_metadata(
                self._library, symbol
            )
        except StorageError as exc:
            raise ChainHistoryError(
                f"failed to read stored options metadata for root {symbol}: {exc}",
                status="error",
                reason=REASON_CORRUPT_STATE,
                manifest=None,
            ) from exc
        if metadata_entry is None:
            raise ChainHistoryError(
                f"no observed stored chain for root {symbol}: "
                f"fin3 status=no_data reason={REASON_ROOT_NOT_INGESTED}; "
                "no stored manifest",
                status="no_data",
                reason=REASON_ROOT_NOT_INGESTED,
                manifest=None,
            )
        try:
            manifest = _parse_manifest_metadata(
                metadata_entry.metadata, require_complete=False
            )
        except StorageError as exc:
            raise ChainHistoryError(
                f"stored options metadata for root {symbol} is corrupt: {exc}",
                status="error",
                reason=REASON_CORRUPT_STATE,
                manifest=None,
            ) from exc
        try:
            if manifest.root != symbol:
                raise StorageError(
                    f"stored options manifest root {manifest.root!r} does not "
                    f"match requested root {symbol!r}"
                )
            _validate_manifest_structure(manifest)
        except StorageError as exc:
            raise ChainHistoryError(
                f"stored options manifest for root {symbol} is corrupt: {exc}",
                status="error",
                reason=REASON_CORRUPT_STATE,
                manifest=manifest,
            ) from exc

        day_by_date = {day.as_of: day for day in manifest.days}
        span_low = min(day_by_date) if day_by_date else None
        span_high = max(day_by_date) if day_by_date else None
        for session in sessions:
            day_record = day_by_date.get(session)
            if day_record is None:
                reason: ChainHistoryReason
                if (
                    span_low is None
                    or span_high is None
                    or session < span_low
                    or session > span_high
                ):
                    reason = REASON_OUTSIDE_COVERAGE
                else:
                    reason = REASON_DATE_NOT_INGESTED
                raise ChainHistoryError(
                    f"no observed stored chain for root {symbol} on "
                    f"{session.isoformat()}: fin3 status=no_data "
                    f"reason={reason}",
                    status="no_data",
                    reason=reason,
                    manifest=manifest,
                )
            if not day_record.extraction_complete:
                raise ChainHistoryError(
                    f"stored chain for root {symbol} on {session.isoformat()} "
                    "reports incomplete extraction; refusing to stream partial books",
                    status="error",
                    reason=REASON_INCOMPLETE_EXTRACTION,
                    manifest=manifest,
                )
            if day_record.contract_count == 0:
                raise ChainHistoryError(
                    f"no observed stored chain for root {symbol} on "
                    f"{session.isoformat()}: fin3 status=no_data "
                    f"reason={REASON_DATE_NOT_INGESTED} "
                    f"(stored day reason={day_record.reason!r})",
                    status="no_data",
                    reason=REASON_DATE_NOT_INGESTED,
                    manifest=manifest,
                )

        return iter(
            _OptionChainStream(
                storage=self._storage,
                library=self._library,
                root=symbol,
                chunk_groups=_group_sessions(sessions, chunk),
                manifest=manifest,
                day_by_date=day_by_date,
                version=metadata_entry.version,
                read_columns=read_columns,
                validation_columns=validation_columns,
            )
        )


__all__ = [
    "OptionsDataFetcher",
    "ChainHistoryError",
    "ChainResult",
    "ChainCoverageManifest",
    "ChainCoverageManifestV2",
    "OptionsDepthProbeReport",
    "OptionsLibraryManifest",
    "read_options_library_manifest",
]
