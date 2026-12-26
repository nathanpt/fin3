"""Live FRED source and fin3 storage proof, gated behind FIN3_FRED_LIVE=1.

Uses a fresh UUID-named bucket and removes only that bucket afterwards.
"""

from __future__ import annotations

import os
import urllib.error
import warnings
from datetime import datetime, timezone
from uuid import uuid4

import pandas as pd
import pytest

from fin3.config.settings import ClientConfig, FredConfig, LockConfig, MinioConfig
from fin3.core import MarketDataFetcher
from fin3.providers.fred import FredProvider
from fin3.schemas import AssetType, Resolution
from fin3.storage.arctic import ArcticStorage

if os.environ.get("FIN3_FRED_LIVE") != "1":
    pytest.skip(
        "FRED live proof gated: set FIN3_FRED_LIVE=1 to run",
        allow_module_level=True,
    )

pytestmark = pytest.mark.integration

START = datetime(2020, 3, 23, tzinfo=timezone.utc)
END = datetime(2020, 3, 27, 23, 59, 59, 999999, tzinfo=timezone.utc)


def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default)


def _minio_config(bucket: str) -> MinioConfig:
    return MinioConfig(
        endpoint=_env("FIN3_MINIO__ENDPOINT"),
        access_key=_env("FIN3_MINIO__ACCESS_KEY"),
        secret_key=_env("FIN3_MINIO__SECRET_KEY"),
        secure=_env("FIN3_MINIO__SECURE", "false").lower() == "true",
        bucket=bucket,
    )


@pytest.fixture()
def fred_bucket(tmp_path_factory: pytest.TempPathFactory) -> str:
    missing = [
        setting
        for setting in (
            "FIN3_MINIO__ENDPOINT",
            "FIN3_MINIO__ACCESS_KEY",
            "FIN3_MINIO__SECRET_KEY",
        )
        if not _env(setting)
    ]
    if missing:
        pytest.skip(f"MinIO integration settings absent: {', '.join(missing)}")
    bucket = f"fred-test-{uuid4().hex[:12]}"
    yield bucket
    storage = ArcticStorage(_minio_config(bucket))
    try:
        arctic = storage.arctic_for(bucket)
        for lib in list(arctic.list_libraries()):
            arctic.delete_library(lib)
        storage._bucket_request(bucket, "DELETE")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            warnings.warn(
                f"fred integration cleanup: failed to remove bucket {bucket!r}: "
                f"{exc!r}",
                RuntimeWarning,
                stacklevel=1,
            )
    except Exception as exc:
        warnings.warn(
            f"fred integration cleanup: failed to remove bucket {bucket!r}: "
            f"{exc!r}",
            RuntimeWarning,
            stacklevel=1,
        )


def test_live_fred_rate_series_include_negative_dtb3() -> None:
    provider = FredProvider(FredConfig())
    dtb3 = provider.fetch(
        "DTB3", START, END, Resolution.ONE_DAY, asset_type=AssetType.RATES_US
    )
    assert [stamp.date().isoformat() for stamp in dtb3.index] == [
        "2020-03-23",
        "2020-03-24",
        "2020-03-25",
        "2020-03-26",
        "2020-03-27",
    ]
    assert dtb3["close"].tolist() == [0.02, 0.01, -0.04, -0.05, 0.03]
    assert dtb3["volume"].eq(0.0).all()

    sofr = provider.fetch(
        "SOFR",
        datetime(2024, 1, 2, tzinfo=timezone.utc),
        datetime(2024, 1, 5, 23, 59, 59, 999999, tzinfo=timezone.utc),
        Resolution.ONE_DAY,
        asset_type=AssetType.RATES_US,
    )
    assert [stamp.date().isoformat() for stamp in sofr.index] == [
        "2024-01-02",
        "2024-01-03",
        "2024-01-04",
        "2024-01-05",
    ]
    assert sofr["close"].tolist() == [5.40, 5.39, 5.32, 5.31]


def test_live_fred_storage_roundtrip(
    fred_bucket: str, tmp_path_factory: pytest.TempPathFactory
) -> None:
    config = ClientConfig(
        _env_file=None,
        minio=_minio_config(fred_bucket),
        providers={"fred": FredConfig()},
        lock=LockConfig(
            enabled=True, lock_dir=str(tmp_path_factory.mktemp("fred_locks"))
        ),
    )
    fetcher = MarketDataFetcher(config)
    result = fetcher.get_data(
        AssetType.RATES_US,
        "fred",
        Resolution.ONE_DAY,
        ["DTB3"],
        START,
        END,
    )
    assert result[("DTB3", "close")].tolist() == [0.02, 0.01, -0.04, -0.05, 0.03]
    assert [stamp.isoformat() for stamp in result.index] == [
        "2020-03-23T13:30:00+00:00",
        "2020-03-24T13:30:00+00:00",
        "2020-03-25T13:30:00+00:00",
        "2020-03-26T13:30:00+00:00",
        "2020-03-27T13:30:00+00:00",
    ]
    stored = fetcher._storage.read("rates-1d-fred", "DTB3")
    assert stored is not None
    expected = pd.Series(
        [0.02, 0.01, -0.04, -0.05, 0.03],
        index=pd.DatetimeIndex(result.index),
        name="close",
    )
    pd.testing.assert_series_equal(stored["close"].astype(float), expected)
