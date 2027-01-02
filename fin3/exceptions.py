"""fin3 exception hierarchy.

All domain exceptions inherit from Fin3Error so consumers can catch
all fin3 errors with a single ``except Fin3Error`` handler.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from fin3.options_schemas import ChainCoverageManifest, ChainCoverageManifestV2

ChainHistoryStatus = Literal["no_data", "error"]
ChainHistoryReason = Literal[
    "root_not_ingested",
    "outside_ingested_coverage",
    "date_not_ingested",
    "incomplete_extraction",
    "snapshot_version_changed",
    "corrupt_state",
]


class Fin3Error(Exception):
    """Base exception for all fin3 errors."""


class ConfigurationError(Fin3Error):
    """Missing or invalid configuration (API key, unknown provider, etc.)."""


class ProviderError(Fin3Error):
    """Generic provider failure (network error, unexpected response)."""


class ProviderTimeoutError(ProviderError):
    """Provider request exceeded timeout."""


class ProviderRateLimitError(ProviderError):
    """Provider returned 429 or equivalent rate-limit response."""


class StorageError(Fin3Error):
    """ArcticDB / MinIO connectivity or write failure."""


class IngestManifestError(StorageError):
    """Stored library ingest manifest is corrupt, tampered, or inconsistent."""


class QuarantineLedgerError(StorageError):
    """Stored quarantine ledger is corrupt, tampered, or inconsistent."""


class SnapshotVersionChangedError(StorageError):
    """A pinned storage snapshot no longer matches the symbol's current version.

    Raised by version-aware storage reads when a symbol was overwritten or
    deleted after the caller pinned a version. Callers that need a consistent
    multi-read snapshot must fail rather than silently mixing versions.
    """

    def __init__(
        self,
        message: str,
        *,
        expected_version: int,
        actual_version: int | None = None,
    ) -> None:
        super().__init__(message)
        self.expected_version = expected_version
        self.actual_version = actual_version


class ChainHistoryError(Fin3Error):
    """A multi-session options history stream failed preflight or mid-stream.

    ``status`` is ``"no_data"`` for absent/out-of-coverage/un-ingested dates
    and ``"error"`` for incomplete extraction, snapshot-version drift, or
    corrupt stored state. ``reason`` is the machine-readable code from the
    closed options-history vocabulary; ``manifest`` carries the parsed
    coverage manifest whenever one was readable.
    """

    def __init__(
        self,
        message: str,
        *,
        status: ChainHistoryStatus,
        reason: ChainHistoryReason,
        manifest: ChainCoverageManifest | ChainCoverageManifestV2 | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.manifest = manifest


class DataValidationError(Fin3Error):
    """Data failed validation rules.

    ``rule`` carries the registry name of the failing rule when the error
    was raised by a rule-driven validator; policy guards that raise this
    class directly leave it ``None``.
    """

    rule: str | None = None


class DQQuarantineError(DataValidationError):
    """Ingest DQ checks detected high-severity anomalies and blocked publication."""

    def __init__(self, message: str, *, records: object = ()) -> None:
        super().__init__(message)
        self.rule = "dq_quarantine"
        self.records = records


class SchemaValidationError(DataValidationError):
    """Structural validation failure (duplicates, wrong columns, bad types)."""


class BoundaryMismatchError(DataValidationError):
    """Reindexed data index does not match expected gap range."""

    def __init__(
        self,
        message: str,
        expected_start: object | None = None,
        expected_end: object | None = None,
        actual_start: object | None = None,
        actual_end: object | None = None,
    ) -> None:
        """Initialise a boundary mismatch error with debugging context.

        Parameters
        ----------
        message : str
            Human-readable error description.
        expected_start : object or None
            Expected start of the reindexed range.
        expected_end : object or None
            Expected end of the reindexed range.
        actual_start : object or None
            Actual start of the reindexed data index.
        actual_end : object or None
            Actual end of the reindexed data index.
        """
        self.expected_start = expected_start
        self.expected_end = expected_end
        self.actual_start = actual_start
        self.actual_end = actual_end


class CoverageError(Fin3Error):
    """Unsupported coverage input or failed daily coverage contract check."""


class CostLimitExceededError(Fin3Error):
    """Estimated download cost exceeds the configured max_cost limit."""

    def __init__(
        self,
        message: str,
        estimated_cost: float = 0.0,
        max_cost: float = 0.0,
    ) -> None:
        """Initialise a cost limit error with cost details.

        Parameters
        ----------
        message : str
            Human-readable error description.
        estimated_cost : float
            The estimated download cost that exceeded the limit.
        max_cost : float
            The configured maximum cost threshold.
        """
        self.estimated_cost = estimated_cost
        self.max_cost = max_cost


class RequestLimitExceededError(Fin3Error):
    """A per-run provider request budget would be exceeded.

    Raised *before* performing work that would breach the cap (e.g. an
    EODHD options run whose known lower-bound request count already exceeds
    ``max_requests``). Carries the integer counters so callers can report
    the bound without parsing the message.
    """

    def __init__(self, message: str, *, requests_used: int, max_requests: int) -> None:
        """Initialise the error with the budget counters.

        Parameters
        ----------
        message : str
            Human-readable error description.
        requests_used : int
            Requests already issued (or the known lower bound) in this run.
        max_requests : int
            The configured per-run cap.
        """
        super().__init__(message)
        self.requests_used = requests_used
        self.max_requests = max_requests
