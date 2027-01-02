"""Tests for bitemporal library ingest manifests (M1–M3)."""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from typing import Any

import pandas as pd
import pytest
from pydantic import ValidationError

from fin3.config.settings import ClientConfig, MinioConfig
from fin3.exceptions import (
    ConfigurationError,
    IngestManifestError,
    StorageError,
)
from fin3.ingest_manifest import (
    LIBRARY_INGEST_DEFAULTS,
    IngestManifest,
    build_ingest_manifest,
    compute_ingest_manifest_digest,
    ingest_manifest_symbol,
    read_library_manifest,
    read_symbol_revision_summary,
    update_library_manifest,
)
from fin3.options import OptionsDataFetcher
from fin3.schemas import METADATA_LIBRARY
from fin3.storage.arctic import ArcticStorage
from tests.conftest import make_ohlcv
from tests.test_options import C91, DAY, install_stub, make_frame

NOW = datetime(2027, 1, 2, 12, 0, 0, 123456, tzinfo=timezone.utc)
LATER = NOW + timedelta(hours=1)


@pytest.fixture
def config() -> ClientConfig:
    return ClientConfig(
        minio=MinioConfig(endpoint="localhost:9000", access_key="a", secret_key="b"),
        providers={},
        EODHD_API_KEY=None,
        _env_file=None,
    )


def _manifest_kwargs(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "library": "equities-1d-databento",
        "provider": "databento",
        "venue": "ARCX.PILLAR",
        "price_basis": "unknown",
        "knowledge_time_utc": NOW,
        "last_success_utc": NOW,
        "vendor_snapshot_date": None,
        "coverage_start": date(2024, 1, 2),
        "coverage_end": date(2024, 1, 6),
        "symbol_count": 1,
        "total_row_count": 5,
        "adjustment_policy_note": "raw unadjusted OHLCV; no dividend reinvestment",
        "restatement_detected": False,
        "previous_manifest_digest": None,
    }
    payload.update(overrides)
    return payload


class TestIngestManifestSchema:
    def test_build_digest_parity_and_canonical_timestamps(self) -> None:
        manifest = build_ingest_manifest(**_manifest_kwargs())
        assert len(manifest.manifest_digest) == 64
        stored = manifest.to_dict()
        assert stored["knowledge_time_utc"] == "2027-01-02T12:00:00.123456+00:00"
        assert stored["last_success_utc"] == "2027-01-02T12:00:00.123456+00:00"
        payload = {k: v for k, v in stored.items() if k != "manifest_digest"}
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        assert hashlib.sha256(canonical.encode("utf-8")).hexdigest() == (
            manifest.manifest_digest
        )
        assert compute_ingest_manifest_digest(stored) == manifest.manifest_digest
        assert manifest.model_dump(mode="json")["knowledge_time_utc"] == (
            "2027-01-02T12:00:00.123456+00:00"
        )
        assert IngestManifest.model_validate(stored) == manifest

    def test_required_fields_and_strict_types(self) -> None:
        with pytest.raises(ValidationError, match="schema_version"):
            IngestManifest.model_validate(
                {**build_ingest_manifest(**_manifest_kwargs()).to_dict(), "schema_version": True}
            )
        with pytest.raises(ValidationError, match="price_basis"):
            build_ingest_manifest(**_manifest_kwargs(price_basis="adjusted"))
        with pytest.raises(ValueError, match="timezone-aware"):
            build_ingest_manifest(
                **_manifest_kwargs(knowledge_time_utc=datetime(2027, 1, 2, 12, 0))
            )
        with pytest.raises(ValidationError, match="symbol_count"):
            build_ingest_manifest(**_manifest_kwargs(symbol_count=True))
        with pytest.raises(ValidationError, match="total_row_count"):
            build_ingest_manifest(**_manifest_kwargs(total_row_count=-1))
        with pytest.raises(ValidationError, match="restatement_detected"):
            build_ingest_manifest(**_manifest_kwargs(restatement_detected=1))
        with pytest.raises(ValidationError, match="both be null or both dates"):
            build_ingest_manifest(**_manifest_kwargs(coverage_end=None))
        with pytest.raises(ValidationError, match="coverage_start"):
            build_ingest_manifest(
                **_manifest_kwargs(
                    coverage_start=date(2024, 1, 7),
                    coverage_end=date(2024, 1, 6),
                )
            )
        with pytest.raises(ValidationError, match="previous_manifest_digest"):
            build_ingest_manifest(**_manifest_kwargs(restatement_detected=True))

    def test_unknown_keys_and_tampered_digest_rejected(self) -> None:
        manifest = build_ingest_manifest(**_manifest_kwargs())
        stored = manifest.to_dict()
        with pytest.raises(ValidationError, match="Extra inputs"):
            IngestManifest.model_validate({**stored, "unknown": 1})
        tampered = dict(stored)
        tampered["total_row_count"] = 6
        with pytest.raises(ValidationError, match="manifest_digest"):
            IngestManifest.model_validate(tampered)
        tampered_digest = dict(stored)
        tampered_digest["manifest_digest"] = "0" * 64
        with pytest.raises(ValidationError, match="manifest_digest"):
            IngestManifest.model_validate(tampered_digest)

    def test_initial_production_library_defaults(self) -> None:
        expected = {
            "equities-1d-databento": ("databento", "ARCX.PILLAR", "unknown"),
            "equities-1d-equs-mini": ("databento", "EQUS.MINI", "unknown"),
            "equities-1m-databento": ("databento", "ARCX.PILLAR", "price_only"),
            "equities-nbbo-1m-databento": ("databento", "EQUS.MINI", "price_only"),
            "indices-1d-cboe": ("cboe", "CBOE_INDEX", "not_applicable"),
            "rates-1d-fred": ("fred", "FRED_CSV", "not_applicable"),
            "options-eod-eodhd": ("eodhd", "EODHD_US_OPTIONS", "unknown"),
        }
        assert set(LIBRARY_INGEST_DEFAULTS) == set(expected)
        for library, (provider, venue, price_basis) in expected.items():
            entry = LIBRARY_INGEST_DEFAULTS[library]
            assert entry["provider"] == provider
            assert entry["venue"] == venue
            assert entry["price_basis"] == price_basis
            assert entry["price_basis"] != "total_return"
            assert entry["adjustment_policy_note"].strip()


class TestIngestManifestReadWrite:
    def test_absent_manifest_returns_none_without_creating_library(
        self, storage: ArcticStorage
    ) -> None:
        assert read_library_manifest(storage, "equities-1d-databento") is None
        assert storage.has_library(METADATA_LIBRARY) is False

    def test_update_append_rewrite_and_read_only_invariance(
        self, storage: ArcticStorage
    ) -> None:
        library = "equities-1d-databento"
        first = make_ohlcv("2024-01-02 09:30", periods=5, freq="1D")
        storage.write(library, "AAPL", first)
        manifest1 = update_library_manifest(
            storage, library, now=NOW, event_start=date(2024, 1, 2)
        )
        assert manifest1.provider == "databento"
        assert manifest1.venue == "ARCX.PILLAR"
        assert manifest1.price_basis == "unknown"
        assert manifest1.symbol_count == 1
        assert manifest1.total_row_count == 5
        assert manifest1.coverage_start == date(2024, 1, 2)
        assert manifest1.coverage_end == date(2024, 1, 6)
        assert manifest1.previous_manifest_digest is None
        assert manifest1.restatement_detected is False

        # Read-only invariance: repeated reads return identical payload and
        # do not advance the metadata version.
        meta_before = storage.read_metadata(
            METADATA_LIBRARY, ingest_manifest_symbol(library)
        )
        assert meta_before is not None
        read1 = read_library_manifest(storage, library)
        read2 = read_library_manifest(storage, library)
        meta_after = storage.read_metadata(
            METADATA_LIBRARY, ingest_manifest_symbol(library)
        )
        assert read1 == read2 == manifest1
        assert meta_after is not None
        assert meta_after.version == meta_before.version

        # Append a later symbol: advances timestamps/digest, no restatement.
        later = make_ohlcv("2024-01-08 09:30", periods=5, freq="1D")
        storage.write(library, "MSFT", later)
        manifest2 = update_library_manifest(
            storage, library, now=LATER, event_start=date(2024, 1, 8)
        )
        assert manifest2.previous_manifest_digest == manifest1.manifest_digest
        assert manifest2.restatement_detected is False
        assert manifest2.knowledge_time_utc == LATER
        assert manifest2.last_success_utc == LATER
        assert manifest2.manifest_digest != manifest1.manifest_digest
        assert manifest2.symbol_count == 2
        assert manifest2.total_row_count == 10
        assert manifest2.coverage_start == date(2024, 1, 2)
        assert manifest2.coverage_end == date(2024, 1, 12)

        # Rewrite rows predating the previous coverage end: restatement true.
        patch = make_ohlcv(
            "2024-01-03 09:30", periods=2, freq="1D", base_price=200.0
        )
        storage.update(
            library,
            "AAPL",
            patch,
            date_range=(patch.index[0].to_pydatetime(), patch.index[-1].to_pydatetime()),
        )
        manifest3 = update_library_manifest(
            storage,
            library,
            now=LATER + timedelta(hours=1),
            event_start=date(2024, 1, 3),
        )
        assert manifest3.previous_manifest_digest == manifest2.manifest_digest
        assert manifest3.restatement_detected is True
        assert manifest3.manifest_digest != manifest2.manifest_digest
        assert manifest3.total_row_count == 10

    def test_scratch_library_requires_explicit_metadata(
        self, storage: ArcticStorage
    ) -> None:
        storage.write("scratch-lib", "X", make_ohlcv("2024-01-02 09:30", periods=2, freq="1D"))
        with pytest.raises(ConfigurationError, match="no ingest manifest defaults"):
            update_library_manifest(storage, "scratch-lib")
        manifest = update_library_manifest(
            storage,
            "scratch-lib",
            provider="databento",
            venue="TEST.VENUE",
            price_basis="price_only",
            adjustment_policy_note="scratch data",
        )
        assert read_library_manifest(storage, "scratch-lib") == manifest

    def test_corruption_fails_closed(self, storage: ArcticStorage) -> None:
        library = "equities-1d-databento"
        storage.write(library, "AAPL", make_ohlcv("2024-01-02 09:30", periods=2, freq="1D"))
        manifest = update_library_manifest(storage, library)
        symbol = ingest_manifest_symbol(library)

        bad_digest = manifest.to_dict()
        bad_digest["total_row_count"] = 999
        storage.write(
            METADATA_LIBRARY, symbol, pd.DataFrame(), metadata=bad_digest
        )
        with pytest.raises(IngestManifestError):
            read_library_manifest(storage, library)

        naive = manifest.to_dict()
        naive["knowledge_time_utc"] = "2027-01-02T12:00:00"
        naive["manifest_digest"] = compute_ingest_manifest_digest(naive)
        storage.write(METADATA_LIBRARY, symbol, pd.DataFrame(), metadata=naive)
        with pytest.raises(IngestManifestError):
            read_library_manifest(storage, library)

        unknown = manifest.to_dict()
        unknown["extra"] = 1
        storage.write(METADATA_LIBRARY, symbol, pd.DataFrame(), metadata=unknown)
        with pytest.raises(IngestManifestError):
            read_library_manifest(storage, library)

    def test_manifest_write_failure_is_loud(
        self, storage: ArcticStorage, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        library = "equities-1d-databento"
        storage.write(library, "AAPL", make_ohlcv("2024-01-02 09:30", periods=2, freq="1D"))
        original = storage.write

        def failing_write(lib: str, symbol: str, data: pd.DataFrame, metadata: Any = None) -> None:
            if lib == METADATA_LIBRARY:
                raise StorageError("manifest write failed")
            original(lib, symbol, data, metadata=metadata)

        monkeypatch.setattr(storage, "write", failing_write)
        with pytest.raises(StorageError, match="manifest write failed"):
            update_library_manifest(storage, library)
        assert read_library_manifest(storage, library) is None

    def test_symbol_revision_summary(self, storage: ArcticStorage) -> None:
        library = "equities-1d-databento"
        storage.write(
            library,
            "AAPL",
            make_ohlcv("2024-01-02 09:30", periods=5, freq="1D"),
            metadata={"downloaded_at": NOW.isoformat()},
        )
        summary = read_symbol_revision_summary(storage, library, "AAPL")
        assert summary is not None
        assert summary.symbol == "AAPL"
        assert summary.first_observed == date(2024, 1, 2)
        assert summary.last_observed == date(2024, 1, 6)
        assert summary.knowledge_time_utc == NOW
        assert isinstance(summary.arctic_version, int)
        assert read_symbol_revision_summary(storage, library, "MISSING") is None


class TestOptionsIngestManifest:
    def test_options_backfill_updates_library_manifest(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        frame = make_frame(
            [(C91, DAY.isoformat(), {})],
            root="SHY",
            start=DAY,
            end=DAY,
        )
        install_stub(monkeypatch, lambda *args, **kwargs: frame)
        fetcher = OptionsDataFetcher(config, storage=storage)
        fetcher.backfill("SHY", DAY, DAY)
        manifest = read_library_manifest(storage, "options-eod-eodhd")
        assert manifest is not None
        assert manifest.provider == "eodhd"
        assert manifest.venue == "EODHD_US_OPTIONS"
        assert manifest.price_basis == "unknown"
        assert manifest.symbol_count == 1
        assert manifest.total_row_count == 1
        assert manifest.coverage_start == DAY
        assert manifest.coverage_end == DAY
        summary = read_symbol_revision_summary(
            storage, "options-eod-eodhd", "SHY"
        )
        assert summary is not None
        assert summary.first_observed == DAY
        assert summary.last_observed == DAY
        assert summary.knowledge_time_utc is not None
