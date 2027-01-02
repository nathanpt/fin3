"""Tests for options metadata v2, provider registry, library manifest, and O5 probe."""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

import exchange_calendars
import pandas as pd
import pytest
from pydantic import ValidationError

from fin3.config.settings import ClientConfig, MinioConfig
from fin3.exceptions import (
    ConfigurationError,
    RequestLimitExceededError,
)
from fin3.options import (
    OptionsDataFetcher,
    read_options_library_manifest,
)
from fin3.options_schemas import (
    CHAIN_CONVENTIONS,
    CONVENTION_KEYS,
    ChainCoverageManifest,
    ChainCoverageManifestV2,
    ChainDateCoverage,
    ConventionProvenance,
    OptionsDepthProbeReport,
    OptionsLibraryManifest,
    options_manifest_digest,
)
from fin3.schemas import AssetType, Resolution, library_name
from fin3.storage.arctic import ArcticStorage
from fin3.utils.options_validation import standard_contract_heuristic
from tests.test_options import C91, DAY, install_stub, make_frame

SPY_CONTRACT = "SPY261120C00091000"


@pytest.fixture
def config() -> ClientConfig:
    return ClientConfig(
        minio=MinioConfig(endpoint="localhost:9000", access_key="a", secret_key="b"),
        providers={},
        EODHD_API_KEY=None,
        _env_file=None,
    )


def _v2_provenance(
    **overrides: tuple[str, str, str | None]
) -> dict[str, ConventionProvenance]:
    base: dict[str, tuple[str, str, str | None]] = {
        "snapshot_clock": (
            "provider_eod_as_published_clock_unverified",
            "unverified",
            None,
        ),
        "naive_quote_timezone": ("unverified", "unverified", None),
        "multiplier_source": ("unavailable", "unverified", None),
        "standard_contract_flag": (
            "heuristic_not_deliverable_confirmation",
            "unverified",
            None,
        ),
        "strike_adjustment_basis": ("unverified", "unverified", None),
        "oi_clearing_date": ("unverified", "unverified", None),
        "volume_convention": ("unverified", "unverified", None),
        "zero_quote_meaning": ("unverified", "unverified", None),
        "survivorship_status": ("unverified", "unverified", None),
        "occ_adjustments_in_window": ("unverified", "unverified", None),
    }
    base.update(overrides)
    assert set(base) == set(CONVENTION_KEYS)
    return {
        key: ConventionProvenance(
            value=value,
            verification_status=status,  # type: ignore[arg-type]
            evidence_ref=evidence,
        )
        for key, (value, status, evidence) in base.items()
    }


def _coverage(
    day: date,
    count: int = 1,
    *,
    complete: bool = True,
    reason: str | None = None,
) -> ChainDateCoverage:
    return ChainDateCoverage(
        as_of=day,
        contract_count=count,
        scope="root",
        selected_contracts=None,
        reference_contract_count=max(count, 1),
        extraction_complete=complete,
        reason=reason,
    )


def _v2_manifest(
    *,
    root: str = "SHY",
    provider: str = "eodhd_options",
    days: tuple[ChainDateCoverage, ...],
    first: date | None,
    last: date | None,
    provenance: dict[str, ConventionProvenance] | None = None,
    occ_adjustments: tuple[str, ...] | None = None,
    underlying_snapshot_price: float | None = None,
) -> ChainCoverageManifestV2:
    return ChainCoverageManifestV2(
        schema_version=2,
        provider=provider,  # type: ignore[arg-type]
        root=root,
        first_observation=first,
        last_observation=last,
        days=days,
        retrieved_at=datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc),
        requests_used=1,
        conventions_provenance=provenance or _v2_provenance(),
        occ_adjustments_in_window=occ_adjustments,
        underlying_snapshot_price=underlying_snapshot_price,
    )


class TestManifestV2Schema:
    def test_v2_valid_unverified_defaults_round_trip(self) -> None:
        manifest = _v2_manifest(
            days=(_coverage(DAY),), first=DAY, last=DAY
        )
        dumped = manifest.model_dump(mode="json")
        assert dumped["schema_version"] == 2
        assert "conventions" not in dumped
        assert dumped["conventions_provenance"]["snapshot_clock"]["value"] == (
            "provider_eod_as_published_clock_unverified"
        )
        assert ChainCoverageManifestV2.model_validate(dumped) == manifest
        assert len(options_manifest_digest(manifest)) == 64

    def test_v1_model_and_conventions_remain_unchanged(self) -> None:
        assert CHAIN_CONVENTIONS["snapshot_clock"] == "unverified"
        v1 = ChainCoverageManifest(
            schema_version=1,
            provider="eodhd_options",
            root="SHY",
            first_observation=DAY,
            last_observation=DAY,
            days=(_coverage(DAY),),
            retrieved_at=datetime(2026, 11, 10, tzinfo=timezone.utc),
            requests_used=1,
            conventions=dict(CHAIN_CONVENTIONS),
        )
        assert v1.schema_version == 1
        assert len(options_manifest_digest(v1)) == 64

    def test_v2_requires_exact_provenance_keys(self) -> None:
        provenance = _v2_provenance()
        provenance.pop("snapshot_clock")
        with pytest.raises(ValidationError, match="conventions_provenance keys"):
            _v2_manifest(
                days=(_coverage(DAY),),
                first=DAY,
                last=DAY,
                provenance=provenance,
            )
        extra = _v2_provenance()
        extra["not_a_key"] = ConventionProvenance(
            value="unverified", verification_status="unverified"
        )
        with pytest.raises(ValidationError):
            _v2_manifest(
                days=(_coverage(DAY),),
                first=DAY,
                last=DAY,
                provenance=extra,
            )

    def test_v2_rejects_bad_values_and_missing_evidence(self) -> None:
        with pytest.raises(ValidationError, match="must be one of"):
            _v2_manifest(
                days=(_coverage(DAY),),
                first=DAY,
                last=DAY,
                provenance=_v2_provenance(
                    snapshot_clock=("freeform_clock", "unverified", None)
                ),
            )
        with pytest.raises(ValidationError, match="evidence_ref"):
            _v2_manifest(
                days=(_coverage(DAY),),
                first=DAY,
                last=DAY,
                provenance=_v2_provenance(
                    snapshot_clock=(
                        "eod_close_1600_et",
                        "verified_vendor_doc",
                        None,
                    )
                ),
            )
        with pytest.raises(ValidationError, match="schema_version"):
            ChainCoverageManifestV2.model_validate(
                {
                    **_v2_manifest(
                        days=(_coverage(DAY),), first=DAY, last=DAY
                    ).model_dump(mode="json"),
                    "schema_version": True,
                }
            )

    def test_near_eod_requires_underlying_snapshot_price(self) -> None:
        provenance = _v2_provenance(
            snapshot_clock=(
                "near_eod_1546_et",
                "verified_vendor_doc",
                "vendor-doc:2027-01-02#clock",
            )
        )
        with pytest.raises(ValidationError, match="underlying_snapshot_price"):
            _v2_manifest(
                days=(_coverage(DAY),),
                first=DAY,
                last=DAY,
                provenance=provenance,
            )
        manifest = _v2_manifest(
            days=(_coverage(DAY),),
            first=DAY,
            last=DAY,
            provenance=provenance,
            underlying_snapshot_price=450.25,
        )
        assert manifest.underlying_snapshot_price == 450.25

    def test_occ_adjustments_provenance_rules(self) -> None:
        # Unverified -> None is valid (default).
        _v2_manifest(days=(_coverage(DAY),), first=DAY, last=DAY)

        # Empty tuple requires verified provenance with evidence.
        verified_empty = _v2_provenance(
            occ_adjustments_in_window=(
                "verified_no_adjustments",
                "verified_empirical_probe",
                "fin3-probe:2027-01-02",
            )
        )
        manifest = _v2_manifest(
            days=(_coverage(DAY),),
            first=DAY,
            last=DAY,
            provenance=verified_empty,
            occ_adjustments=(),  # type: ignore[arg-type]
        )
        assert manifest.occ_adjustments_in_window == ()

        with pytest.raises(ValidationError, match="empty occ_adjustments"):
            _v2_manifest(
                days=(_coverage(DAY),),
                first=DAY,
                last=DAY,
                provenance=_v2_provenance(),
                occ_adjustments=(),
            )

        verified_present = _v2_provenance(
            occ_adjustments_in_window=(
                "verified_adjustments_present",
                "verified_vendor_doc",
                "OCC-memo:2024-01-01",
            )
        )
        manifest = _v2_manifest(
            days=(_coverage(DAY),),
            first=DAY,
            last=DAY,
            provenance=verified_present,
            occ_adjustments=("OCC-2024-001",),
        )
        assert manifest.occ_adjustments_in_window == ("OCC-2024-001",)

        with pytest.raises(ValidationError, match="unverified occ_adjustments"):
            _v2_manifest(
                days=(_coverage(DAY),),
                first=DAY,
                last=DAY,
                provenance=_v2_provenance(
                    occ_adjustments_in_window=(
                        "verified_no_adjustments",
                        "verified_vendor_doc",
                        "evidence",
                    )
                ),
                occ_adjustments=None,
            )


class TestV2ReadAndStreaming:
    def test_read_chain_and_iter_chains_dispatch_v2(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
    ) -> None:
        frame = make_frame(
            [(C91, DAY.isoformat(), {})],
            root="SHY",
            start=DAY,
            end=DAY,
        )
        manifest = _v2_manifest(
            days=(_coverage(DAY),), first=DAY, last=DAY
        )
        storage.write(
            "options-eod-eodhd",
            "SHY",
            frame,
            metadata=manifest.model_dump(mode="json"),
        )
        fetcher = OptionsDataFetcher(config, storage=storage)
        result = fetcher.read_chain("SHY", DAY)
        assert result.status == "observed"
        assert isinstance(result.manifest, ChainCoverageManifestV2)
        assert result.manifest == manifest

        streamed = list(fetcher.iter_chains("SHY", DAY, DAY))
        assert len(streamed) == 1
        assert isinstance(streamed[0].manifest, ChainCoverageManifestV2)
        assert streamed[0].manifest == manifest

    def test_backfill_can_emit_v2_explicitly(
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
        manifest = fetcher.backfill("SHY", DAY, DAY, manifest_version=2)
        assert isinstance(manifest, ChainCoverageManifestV2)
        assert manifest.schema_version == 2
        assert manifest.occ_adjustments_in_window is None
        assert (
            manifest.conventions_provenance["snapshot_clock"].verification_status
            == "unverified"
        )
        stored = storage.read_metadata("options-eod-eodhd", "SHY")
        assert stored is not None
        assert stored.metadata["schema_version"] == 2

    def test_backfill_preserves_existing_v2_manifest(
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
        manifest = _v2_manifest(
            days=(_coverage(DAY),), first=DAY, last=DAY
        )
        storage.write(
            "options-eod-eodhd",
            "SHY",
            frame,
            metadata=manifest.model_dump(mode="json"),
        )
        install_stub(monkeypatch, lambda *args, **kwargs: frame)
        fetcher = OptionsDataFetcher(config, storage=storage)
        updated = fetcher.backfill("SHY", DAY, DAY)
        assert isinstance(updated, ChainCoverageManifestV2)
        assert updated.schema_version == 2
        stored = storage.read_metadata("options-eod-eodhd", "SHY")
        assert stored is not None
        assert stored.metadata["schema_version"] == 2


class TestProviderRegistry:
    def test_library_name_registry(self) -> None:
        assert (
            library_name(AssetType.OPTIONS, Resolution.ONE_DAY, "eodhd_options")
            == "options-eod-eodhd"
        )
        assert (
            library_name(AssetType.OPTIONS, Resolution.ONE_DAY, "orats_eod")
            == "options-eod-orats"
        )
        with pytest.raises(ValueError, match="options EOD uses provider"):
            library_name(AssetType.OPTIONS, Resolution.ONE_DAY, "unknown")

    def test_orats_read_path_works_and_backfill_is_unimplemented(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
    ) -> None:
        frame = make_frame(
            [(C91, DAY.isoformat(), {})],
            root="SHY",
            start=DAY,
            end=DAY,
        )
        manifest = _v2_manifest(
            provider="orats_eod",
            days=(_coverage(DAY),),
            first=DAY,
            last=DAY,
        )
        storage.write(
            "options-eod-orats",
            "SHY",
            frame,
            metadata=manifest.model_dump(mode="json"),
        )
        fetcher = OptionsDataFetcher(
            config, storage=storage, provider="orats_eod"
        )
        result = fetcher.read_chain("SHY", DAY)
        assert result.status == "observed"
        assert result.manifest == manifest
        with pytest.raises(ConfigurationError, match="not implemented"):
            fetcher.backfill("SHY", DAY, DAY)

    def test_unknown_provider_rejected(self, config: ClientConfig) -> None:
        with pytest.raises(ConfigurationError, match="unsupported options provider"):
            OptionsDataFetcher(config, provider="bogus")  # type: ignore[arg-type]


class TestMultiRootLibraryManifest:
    def test_summarizes_roots_without_writes(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        shy_frame = make_frame(
            [(C91, DAY.isoformat(), {})],
            root="SHY",
            start=DAY,
            end=DAY,
        )
        shy_manifest = ChainCoverageManifest(
            schema_version=1,
            provider="eodhd_options",
            root="SHY",
            first_observation=DAY,
            last_observation=DAY,
            days=(
                _coverage(DAY, 1),
                _coverage(
                    date(2026, 11, 9),
                    0,
                    complete=False,
                    reason="source_returned_no_rows",
                ),
            ),
            retrieved_at=datetime(2026, 11, 10, tzinfo=timezone.utc),
            requests_used=1,
            conventions=dict(CHAIN_CONVENTIONS),
        )
        storage.write(
            "options-eod-eodhd",
            "SHY",
            shy_frame,
            metadata=shy_manifest.model_dump(mode="json"),
        )

        first = date(2026, 11, 6)
        last = date(2026, 11, 10)
        spy_frame = make_frame(
            [(SPY_CONTRACT, first.isoformat(), {}), (SPY_CONTRACT, last.isoformat(), {})],
            root="SPY",
            start=first,
            end=last,
        )
        spy_manifest = _v2_manifest(
            root="SPY",
            days=(_coverage(first, 1), _coverage(last, 1)),
            first=first,
            last=last,
        )
        storage.write(
            "options-eod-eodhd",
            "SPY",
            spy_frame,
            metadata=spy_manifest.model_dump(mode="json"),
        )

        def forbidden(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("library manifest must be read-only")

        for name in ("write", "update", "ensure_library", "delete_symbol"):
            monkeypatch.setattr(storage, name, forbidden)
        fetcher = OptionsDataFetcher(config, storage=storage)
        manifest = fetcher.read_library_manifest()
        assert isinstance(manifest, OptionsLibraryManifest)
        assert [entry.root for entry in manifest.roots] == ["SHY", "SPY"]
        assert manifest.roots[0].incomplete_sessions == 1
        assert manifest.roots[1].observed_sessions == 2
        sessions = exchange_calendars.get_calendar("XNYS").sessions_in_range(
            pd.Timestamp(first), pd.Timestamp(last)
        )
        assert manifest.roots[1].missing_xnys_sessions == len(sessions) - 2
        assert manifest.roots[0].root_manifest_digest == options_manifest_digest(
            shy_manifest
        )
        assert manifest.roots[1].root_manifest_digest == options_manifest_digest(
            spy_manifest
        )
        module_manifest = read_options_library_manifest(storage)
        assert module_manifest == manifest


class TestDepthProbe:
    def test_bounded_probe_reports_depth_and_budget(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        contracts = ["SPY200320P00150000", "SPY220617C00400000"]
        bounds = {
            contracts[0]: (
                {"first_observation": date(2020, 1, 2), "last_observation": date(2020, 3, 20)},
                2,
            ),
            contracts[1]: (
                {"first_observation": date(2021, 12, 1), "last_observation": date(2022, 6, 17)},
                3,
            ),
        }
        calls: list[tuple[str, int | None]] = []

        class StubProvider:
            def get_instrument_bounds_with_usage(
                self, contract: str, *, max_requests: int | None = None
            ) -> tuple[dict[str, date | None], int]:
                calls.append((contract, max_requests))
                return bounds[contract]

        monkeypatch.setattr(
            OptionsDataFetcher, "_resolve_provider", lambda self: StubProvider()
        )
        fetcher = OptionsDataFetcher(config, storage=storage)
        report = fetcher.probe_depth(
            "SPY",
            contracts,
            max_requests=10,
            projected_requests_per_root_day=5,
            projected_root_days=10,
            cost_per_request=0.25,
        )
        assert isinstance(report, OptionsDepthProbeReport)
        assert report.earliest_available_date == date(2020, 1, 2)
        assert report.latest_available_date == date(2022, 6, 17)
        assert report.covid_2020_03_available is True
        assert report.bear_2022_available is True
        assert report.expired_worthless_witnesses == tuple(contracts)
        assert report.requests_used == 5
        assert report.max_requests == 10
        assert report.projected_total_requests == 50
        assert report.projected_cost == pytest.approx(12.5)
        assert calls == [(contracts[0], 10), (contracts[1], 8)]

    def test_probe_cap_is_hard(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        contracts = ["SPY200320P00150000", "SPY220617C00400000"]

        class StubProvider:
            def get_instrument_bounds_with_usage(
                self, contract: str, *, max_requests: int | None = None
            ) -> tuple[dict[str, date | None], int]:
                return (
                    {
                        "first_observation": date(2020, 1, 2),
                        "last_observation": date(2020, 3, 20),
                    },
                    2,
                )

        monkeypatch.setattr(
            OptionsDataFetcher, "_resolve_provider", lambda self: StubProvider()
        )
        fetcher = OptionsDataFetcher(config, storage=storage)
        with pytest.raises(RequestLimitExceededError) as excinfo:
            fetcher.probe_depth("SPY", contracts, max_requests=3)
        assert excinfo.value.requests_used == 4
        assert excinfo.value.max_requests == 3

    def test_probe_fallback_without_usage_method(
        self,
        storage: ArcticStorage,
        config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        class StubProvider:
            def get_instrument_bounds(
                self, contract: str, *, max_requests: int | None = None
            ) -> dict[str, date | None]:
                return {
                    "first_observation": date(2020, 1, 2),
                    "last_observation": date(2020, 3, 20),
                }

        monkeypatch.setattr(
            OptionsDataFetcher, "_resolve_provider", lambda self: StubProvider()
        )
        fetcher = OptionsDataFetcher(config, storage=storage)
        report = fetcher.probe_depth(
            "SPY", ["SPY200320P00150000"], max_requests=4
        )
        assert report.requests_used == 2
        assert report.covid_2020_03_available is True


def test_standard_heuristic_rejects_non_100_multiplier() -> None:
    assert standard_contract_heuristic("SPY", "SPY", "monthly", multiplier=100)
    assert not standard_contract_heuristic("SPY", "SPY", "monthly", multiplier=10)
    assert standard_contract_heuristic(
        "SPY", "SPY", "monthly", multiplier=float("nan")
    )
    assert not standard_contract_heuristic(
        "SPY", "SPY", "monthly", adjusted_osi_roots=frozenset({"SPY"})
    )
