"""Centralised Pydantic settings with .env file support."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlparse

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict


class MinioConfig(BaseModel):
    """MinIO / S3-compatible storage connection settings.

    Controls how fin3 connects to ArcticDB's storage backend. Supports
    both single-bucket and per-library-bucket layouts.
    """

    endpoint: str
    access_key: str
    secret_key: str
    secure: bool = False
    bucket: str = ""
    """When set, all libraries are stored inside this single bucket
    (library name used as ArcticDB library name). When empty, each
    library maps to its own S3 bucket."""


class DatabentoConfig(BaseModel):
    """Databento API connection settings.

    Controls dataset selection (e.g. XNAS.ITCH, ARCX.PILLAR), retry policy,
    and API authentication for the Databento provider.
    """

    provider_type: Literal["databento"] = "databento"
    api_key: str
    dataset: str = "XNAS.ITCH"
    max_retries: int = 3
    initial_backoff: float = 1.0
    max_backoff: float = 30.0


class MassiveConfig(BaseModel):
    """Massive (formerly Polygon.io) API connection settings.

    Polygon.io rebranded to **Massive** (massive.com) on 2025-10-30. APIs,
    keys, and data are unchanged; ``api.polygon.io`` and ``api.massive.com``
    run in parallel for an extended transition. The legacy names are
    deprecated — build against ``api.massive.com``.

    Configures authentication and behaviour for Massive's REST aggregates
    (``/v2/aggs``) endpoint, which serves historical OHLCV bars. The v1 scope
    is US equities (options/forex/futures/crypto are out of scope — crypto is
    served by Binance). Massive is a paid/keyed source with a limited free
    tier.
    """

    provider_type: Literal["massive"] = "massive"
    api_key: str
    base_url: str = "https://api.massive.com"
    adjusted: bool = False
    """Price basis. Stored **raw** by default (``adjusted=False``) for parity
    with Databento and fin3's store-raw-canonical philosophy; flip to ``True``
    for split/dividend-adjusted OHLC. Note Massive's API default is adjusted,
    so this is sent explicitly on every request."""
    request_limit: int = 50000
    """Max bars per request. Massive caps aggregates pages at 50,000."""
    max_retries: int = 3
    initial_backoff: float = 1.0
    max_backoff: float = 60.0
    timeout: float = 30.0


class BinanceConfig(BaseModel):
    """Binance API connection settings.

    Binance's spot klines endpoint (``/api/v3/klines``) is public and requires
    no authentication, so ``api_key``/``api_secret`` are optional — supplying
    them only grants a higher per-IP rate-limit weight allowance. The provider
    trades the fin3 ``BASE-USD`` convention against Binance's ``USDT`` quote
    (e.g. ``BTC-USD`` -> ``BTCUSDT``).
    """

    provider_type: Literal["binance"] = "binance"
    api_key: str = ""
    api_secret: str = ""
    base_url: str = "https://api.binance.com"
    max_retries: int = 3
    initial_backoff: float = 1.0
    max_backoff: float = 60.0
    timeout: float = 30.0
    request_limit: int = 1000


class YahooConfig(BaseModel):
    """Yahoo Finance (yfinance) provider settings.

    yfinance scrapes Yahoo's public endpoints unauthenticated, so no API key
    is needed. Prices are stored **raw** by default (``auto_adjust=False``) for
    parity with Databento and fin3's store-raw-canonical philosophy; flip
    ``auto_adjust`` for split/dividend-adjusted OHLC. Yahoo has no native
    ``4h`` interval — requests at that resolution fetch ``1h`` bars and rely
    on ``core._aggregate_bars`` to roll them up.
    """

    provider_type: Literal["yahoo"] = "yahoo"
    auto_adjust: bool = False
    max_retries: int = 3
    initial_backoff: float = 1.0
    max_backoff: float = 60.0
    timeout: float = 30.0


class CboeConfig(BaseModel):
    """Cboe published index-CSV provider settings.

    Serves daily **close levels** for the Cboe volatility indexes (``VIX``,
    ``VIX3M``) from Cboe's full-history CSV endpoint — keyless and free to
    retrieve. These are provider-source settings only; storage keeps using
    ``ClientConfig.minio``. The source is consumed for personal,
    non-commercial, non-redistributed research use under the published Cboe
    website terms.
    """

    provider_type: Literal["cboe"] = "cboe"
    base_url: str = "https://cdn-api.cboe.com/api/global/us_indices/daily_prices"
    timeout: float = Field(default=30.0, gt=0)
    cache_ttl_seconds: float = Field(default=300.0, gt=0)

    @field_validator("base_url")
    @classmethod
    def _base_url_nonempty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Cboe base_url must be nonempty")
        return value.strip()


class FredConfig(BaseModel):
    """FRED CSV rate-series provider settings.

    Serves daily **rate levels in percent per annum** for the risk-free series
    ``DTB3`` (3-month Treasury bill secondary market rate, discount basis) and
    ``SOFR`` (secured overnight financing rate) from FRED's public
    ``fredgraph.csv`` endpoint. The endpoint is keyless and free to retrieve;
    storage keeps using ``ClientConfig.minio``.
    """

    provider_type: Literal["fred"] = "fred"
    base_url: str = "https://fred.stlouisfed.org/graph/fredgraph.csv"
    timeout: float = Field(default=30.0, gt=0)
    cache_ttl_seconds: float = Field(default=300.0, gt=0)

    @field_validator("base_url")
    @classmethod
    def _base_url_https(cls, value: str) -> str:
        url = value.strip()
        if not url:
            raise ValueError("FRED base_url must be nonempty")
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("FRED base_url must be an absolute HTTPS URL")
        return url.rstrip("/")


class EodhdOptionsConfig(BaseModel):
    """EODHD US options EOD provider settings (marketplace UnicornBay).

    Historical per-contract chains for US equity/ETF options, extracted
    through the documented paginated ``/contracts`` and ``/eod`` endpoints.
    ``api_key`` is a ``SecretStr`` and is **never** rendered in dumps,
    errors, or reports; it may be ``None`` here, in which case options
    ingestion falls back to the raw ``EODHD_API_KEY`` secret (see
    ``ClientConfig.eodhd_api_key``). Reads never need a key. An explicit
    config key wins over the raw secret.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    provider_type: Literal["eodhd_options"] = "eodhd_options"
    api_key: SecretStr | None = Field(default=None, repr=False)

    @field_validator("api_key", mode="before")
    @classmethod
    def _api_key_nonempty(cls, value: object) -> object:
        if isinstance(value, SecretStr) and not value.get_secret_value().strip():
            raise ValueError("EodhdOptionsConfig api_key must not be empty/whitespace")
        return value

    base_url: str = "https://eodhd.com/api/mp/unicornbay/options"
    timeout: float = Field(default=30.0, gt=0)
    per_run_max_requests: int = Field(default=200, gt=0)
    request_pacing_s: float = Field(default=0.15, ge=0)
    page_size: int = Field(default=1000, ge=1, le=1000)

    @field_validator("base_url")
    @classmethod
    def _base_url_https(cls, value: str) -> str:
        url = value.strip()
        if not url:
            raise ValueError("EodhdOptionsConfig base_url must be nonempty")
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError(
                "EodhdOptionsConfig base_url must be an absolute HTTPS URL"
            )
        return url.rstrip("/")

    @field_validator("timeout", "request_pacing_s")
    @classmethod
    def _finite_float(cls, value: float, info: ValidationInfo) -> float:
        if not math.isfinite(value):
            raise ValueError(
                f"EodhdOptionsConfig {info.field_name} must be finite"
            )
        return value

    @field_validator("per_run_max_requests", "page_size", mode="before")
    @classmethod
    def _strict_int(cls, value: object, info: ValidationInfo) -> object:
        # Accept Python ints and decimal env strings ("500", " 500 " as env
        # vars arrive); reject bools and fractional strings/values. Plain
        # (non-strict) int coercion is intentionally used for the float
        # fields' env strings; here integrality is explicit.
        if isinstance(value, bool):
            raise ValueError(
                f"EodhdOptionsConfig {info.field_name} must be an integer"
            )
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            stripped = value.strip()
            try:
                as_float = float(stripped)
            except ValueError as exc:
                raise ValueError(
                    f"EodhdOptionsConfig {info.field_name} must be an integer"
                ) from exc
            if not as_float.is_integer():
                raise ValueError(
                    f"EodhdOptionsConfig {info.field_name} must be an integer, "
                    f"got {value!r}"
                )
            return int(as_float)
        raise ValueError(
            f"EodhdOptionsConfig {info.field_name} must be an integer"
        )

    def max_requests(self) -> int:
        """Configured per-run request cap (a positive real ``int``)."""
        value = self.per_run_max_requests
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError("per_run_max_requests must be a positive integer")
        return value


ProviderConfig = Annotated[
    DatabentoConfig | MassiveConfig | BinanceConfig | YahooConfig | CboeConfig
    | FredConfig | EodhdOptionsConfig,
    Field(discriminator="provider_type"),
]
"""Discriminated union of all supported provider config models.

``provider_type`` field determines which model is used at deserialisation.
"""


class LockConfig(BaseModel):
    """Configuration for per-symbol cross-process file locking.

    Locks guard writes in ``get_data()`` so that two processes cannot
    simultaneously fetch and store the same symbol, which would otherwise
    corrupt the underlying ArcticDB library. Set ``enabled`` to ``False`` to
    disable locking entirely (no lock files are written).
    """

    enabled: bool = True
    lock_dir: str = "/tmp/fin3/locks"
    timeout_s: float = 600.0
    poll_interval_s: float = 0.5


class ClientConfig(BaseSettings):
    """Top-level client configuration.

    Loaded from ``.env`` or environment variables with ``FIN3_`` prefix.
    Nested fields use ``__`` delimiter (e.g. ``FIN3_MINIO__ENDPOINT``).
    Configure either ``minio`` (S3/MinIO, requires ``fin3[arcticdb]``) or
    ``storage_uri`` (``"parquet://<path>"``, ``"mem://"``, or
    ``"lmdb://<path>"``), or construct directly via :meth:`from_parquet`,
    :meth:`from_memory`, :meth:`from_lmdb`, or :meth:`from_env`.

    Parameters
    ----------
    minio : MinioConfig or None
        MinIO / S3 connection settings. Mutually exclusive with ``storage_uri``.
    storage_uri : str or None
        Local storage URI (``"parquet://<path>"``, ``"mem://"``, or
        ``"lmdb://<path>"``). Mutually exclusive with ``minio``.
    providers : dict[str, ProviderConfig]
        Mapping of provider name to its config model.
    log_level : str
        Logging level (``INFO``, ``DEBUG``, etc.).
    log_format : str
        ``"json"`` for structured JSON or ``"console"`` for human-readable.
    lock : LockConfig
        Cross-process locking configuration.
    """

    minio: MinioConfig | None = None
    storage_uri: str | None = None
    providers: dict[str, ProviderConfig] = {}
    log_level: str = "INFO"
    log_format: str = "json"
    lock: LockConfig = Field(default_factory=LockConfig)
    eodhd_api_key: SecretStr | None = Field(
        default=None,
        validation_alias="EODHD_API_KEY",
        exclude=True,
        repr=False,
    )
    """Raw ``EODHD_API_KEY`` secret used by options ingestion when the
    ``eodhd_options`` provider config carries no key of its own. Hidden from
    dumps and reprs; collected by ``fin3.cli._collect_secrets``. Missing or
    blank is harmless for bar operations and options reads — it is rejected
    only when ingestion resolves an ingestion key."""

    model_config = SettingsConfigDict(
        env_prefix="FIN3_",
        env_file=".env",
        env_nested_delimiter="__",
        populate_by_name=True,
        hide_input_in_errors=True,
    )

    @field_validator("storage_uri")
    @classmethod
    def _validate_storage_uri(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if stripped == "mem://":
            return "mem://"
        for scheme in ("parquet://", "lmdb://"):
            if stripped.startswith(scheme):
                path = stripped[len(scheme) :]
                if not path.strip():
                    raise ValueError(
                        "Invalid storage_uri: supported schemes are "
                        "'parquet://<path>', 'lmdb://<path>' (with a non-empty path), "
                        "and 'mem://'."
                    )
                return stripped
        raise ValueError(
            "Invalid storage_uri: supported schemes are "
            "'parquet://<path>', 'lmdb://<path>', and 'mem://'."
        )

    @model_validator(mode="after")
    def _validate_storage_backend(self) -> ClientConfig:
        if self.minio is None and self.storage_uri is None:
            raise ValueError(
                "Configure either 'minio' or 'storage_uri' "
                "(e.g. 'parquet://./fin3-data', 'mem://', or 'lmdb://./fin3-data')."
            )
        if self.minio is not None and self.storage_uri is not None:
            raise ValueError(
                "Specify either 'minio' or 'storage_uri', not both."
            )
        return self

    @classmethod
    def from_env(cls, env_file: str | Path | None = ".env") -> ClientConfig:
        """Load configuration from environment variables and an optional ``.env`` file."""
        return cls(_env_file=env_file)  # type: ignore[call-arg]  # BaseSettings kwarg

    @classmethod
    def _from_local(
        cls,
        *,
        storage_uri: str,
        providers: dict[str, ProviderConfig] | None,
        lock: LockConfig | None,
        log_level: str,
        log_format: str,
    ) -> ClientConfig:
        """Construct a validated local-storage config without reading env or ``.env``.

        Calling ``BaseModel.__init__`` directly bypasses ``BaseSettings`` source
        loading (which would otherwise deep-merge ``FIN3_PROVIDERS__*`` or load
        ``.env``) while still running every Pydantic field and model validator.
        """
        config = cls.__new__(cls)
        BaseModel.__init__(
            config,
            minio=None,
            storage_uri=storage_uri,
            providers=dict(providers) if providers is not None else {},
            lock=lock if lock is not None else LockConfig(),
            log_level=log_level,
            log_format=log_format,
        )
        return config

    @classmethod
    def from_parquet(
        cls,
        path: str | Path,
        *,
        providers: dict[str, ProviderConfig] | None = None,
        lock: LockConfig | None = None,
        log_level: str = "INFO",
        log_format: str = "json",
    ) -> ClientConfig:
        """Construct a local Parquet-backed configuration without reading env or ``.env``."""
        path_str = str(path).strip()
        if not path_str:
            raise ValueError("Parquet storage path must not be empty.")
        return cls._from_local(
            storage_uri=f"parquet://{path_str}",
            providers=providers,
            lock=lock,
            log_level=log_level,
            log_format=log_format,
        )

    @classmethod
    def from_lmdb(
        cls,
        path: str | Path,
        *,
        providers: dict[str, ProviderConfig] | None = None,
        lock: LockConfig | None = None,
        log_level: str = "INFO",
        log_format: str = "json",
    ) -> ClientConfig:
        """Construct an LMDB-backed configuration without reading ``.env`` or env vars."""
        path_str = str(path).strip()
        if not path_str:
            raise ValueError("LMDB storage path must not be empty.")
        return cls._from_local(
            storage_uri=f"lmdb://{path_str}",
            providers=providers,
            lock=lock,
            log_level=log_level,
            log_format=log_format,
        )

    @classmethod
    def from_memory(
        cls,
        *,
        providers: dict[str, ProviderConfig] | None = None,
        lock: LockConfig | None = None,
        log_level: str = "INFO",
        log_format: str = "json",
    ) -> ClientConfig:
        """Construct an in-memory configuration without reading ``.env`` or env vars."""
        return cls._from_local(
            storage_uri="mem://",
            providers=providers,
            lock=lock,
            log_level=log_level,
            log_format=log_format,
        )
