"""Tests for curated public package and subpackage exports."""

from __future__ import annotations

import fin3
import fin3.config
import fin3.storage
from fin3.config.settings import (
    BinanceConfig,
    CboeConfig,
    ClientConfig,
    DatabentoConfig,
    EodhdOptionsConfig,
    FredConfig,
    LockConfig,
    MassiveConfig,
    MinioConfig,
    ProviderConfig,
    YahooConfig,
)
from fin3.exceptions import CostLimitExceededError
from fin3.providers import ProviderRegistry
from fin3.providers.base import ChainProvider, DataProvider
from fin3.storage.arctic import ArcticStorage
from fin3.storage.base import StorageBackend, create_storage
from fin3.storage.locking import LockAcquisitionError, SymbolLock
from fin3.storage.memory import MemoryStorage
from fin3.storage.parquet import ParquetStorage


class TestPublicExports:
    def test_top_level_all_symbols_resolve_and_are_unique(self) -> None:
        assert len(fin3.__all__) == len(set(fin3.__all__))
        assert fin3.__all__ == sorted(fin3.__all__)
        for name in fin3.__all__:
            assert hasattr(fin3, name), f"fin3.__all__ exports missing symbol {name!r}"

    def test_core_dependency_types_exported_from_top_level(self) -> None:
        expected = {
            "ArcticStorage": ArcticStorage,
            "BinanceConfig": BinanceConfig,
            "CboeConfig": CboeConfig,
            "ChainProvider": ChainProvider,
            "ClientConfig": ClientConfig,
            "CostLimitExceededError": CostLimitExceededError,
            "DataProvider": DataProvider,
            "DatabentoConfig": DatabentoConfig,
            "EodhdOptionsConfig": EodhdOptionsConfig,
            "FredConfig": FredConfig,
            "LockConfig": LockConfig,
            "MassiveConfig": MassiveConfig,
            "MemoryStorage": MemoryStorage,
            "MinioConfig": MinioConfig,
            "ParquetStorage": ParquetStorage,
            "ProviderConfig": ProviderConfig,
            "ProviderRegistry": ProviderRegistry,
            "StorageBackend": StorageBackend,
            "YahooConfig": YahooConfig,
            "create_storage": create_storage,
        }
        for name, expected_obj in expected.items():
            assert name in fin3.__all__
            assert getattr(fin3, name) is expected_obj

    def test_coverage_v1_stays_scoped_to_submodules_per_adr_0009(self) -> None:
        for name in ("CoverageError", "CoverageReport", "build_coverage_report"):
            assert name not in fin3.__all__

    def test_config_and_storage_subpackage_exports(self) -> None:
        assert fin3.config.__all__ == sorted(fin3.config.__all__)
        for name in fin3.config.__all__:
            assert hasattr(fin3.config, name)
        assert fin3.config.ClientConfig is ClientConfig
        assert fin3.config.MinioConfig is MinioConfig

        assert fin3.storage.__all__ == sorted(fin3.storage.__all__)
        for name in fin3.storage.__all__:
            assert hasattr(fin3.storage, name)
        assert fin3.storage.ArcticStorage is ArcticStorage
        assert fin3.storage.MemoryStorage is MemoryStorage
        assert fin3.storage.ParquetStorage is ParquetStorage
        assert fin3.storage.StorageBackend is StorageBackend
        assert fin3.storage.create_storage is create_storage
        assert fin3.storage.SymbolLock is SymbolLock
        assert fin3.storage.LockAcquisitionError is LockAcquisitionError
