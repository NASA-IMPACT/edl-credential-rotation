"""Tests for the S3 credentials broker"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import Any

import boto3
import pytest
from moto import mock_aws

from edl_credential_rotation.handlers import broker
from edl_credential_rotation.handlers.broker import (
    CredentialsUnavailableError,
    MissingDaacError,
    UnknownDaacError,
    clear_cache,
    get_credentials,
    handler,
)

PREFIX = "/t/s3-credentials"
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)


def stored(expiration: datetime) -> dict[str, str]:
    return {
        "ACCESS_KEY_ID": "a",
        "SECRET_ACCESS_KEY": "s",
        "SESSION_TOKEN": "t",
        "EXPIRATION": expiration.isoformat(),
    }


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    clear_cache()
    yield
    clear_cache()


@pytest.fixture
def ssm(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    monkeypatch.setenv("S3_CREDENTIALS_PARAMETER_PREFIX", PREFIX)
    monkeypatch.setenv("DAACS", "LPDAAC,PODAAC")
    with mock_aws():
        yield boto3.client("ssm")


@pytest.fixture
def ssm_reads(ssm: Any, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    client = broker._ssm_client()
    reads: list[str] = []
    original = client.get_parameter

    def counting_get_parameter(**kwargs: Any) -> Any:
        reads.append(kwargs["Name"])
        return original(**kwargs)

    monkeypatch.setattr(client, "get_parameter", counting_get_parameter)
    return reads


def put(ssm: Any, daac: str, value: dict[str, str]) -> None:
    ssm.put_parameter(
        Name=f"{PREFIX}/{daac}",
        Value=json.dumps(value),
        Type="SecureString",
        Overwrite=True,
    )


def test_handler_returns_contract(ssm: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    value = stored(datetime.now(timezone.utc) + timedelta(hours=1))
    put(ssm, "LPDAAC", value)

    out = handler({"daac": "lpcloud"}, None)

    assert out == {"daac": "LPDAAC", "credentials": value}


def test_cache_hit_skips_ssm(ssm: Any, ssm_reads: list[str]) -> None:
    value = stored(NOW + timedelta(hours=1))
    put(ssm, "LPDAAC", value)

    first = get_credentials("LPDAAC", ["LPDAAC"], PREFIX, now=NOW)
    second = get_credentials("LPCLOUD", ["LPDAAC"], PREFIX, now=NOW)

    assert first == second == value
    assert ssm_reads == [f"{PREFIX}/LPDAAC"]


def test_cache_expires_at_margin(ssm: Any, ssm_reads: list[str]) -> None:
    put(ssm, "LPDAAC", stored(NOW + timedelta(hours=1)))

    get_credentials("LPDAAC", ["LPDAAC"], PREFIX, now=NOW)
    get_credentials("LPDAAC", ["LPDAAC"], PREFIX, now=NOW + timedelta(minutes=56))

    assert len(ssm_reads) == 2


def test_within_margin_rereads_ssm(ssm: Any, ssm_reads: list[str]) -> None:
    value = stored(NOW + timedelta(minutes=2))
    put(ssm, "LPDAAC", value)

    assert get_credentials("LPDAAC", ["LPDAAC"], PREFIX, now=NOW) == value
    assert get_credentials("LPDAAC", ["LPDAAC"], PREFIX, now=NOW) == value
    assert len(ssm_reads) == 2


def test_expired_raises(ssm: Any) -> None:
    put(ssm, "LPDAAC", stored(NOW - timedelta(minutes=1)))

    with pytest.raises(CredentialsUnavailableError, match="LPDAAC"):
        get_credentials("LPDAAC", ["LPDAAC"], PREFIX, now=NOW)


def test_missing_parameter_raises(ssm: Any) -> None:
    with pytest.raises(CredentialsUnavailableError, match="PODAAC"):
        get_credentials("PODAAC", ["LPDAAC", "PODAAC"], PREFIX, now=NOW)


def test_unconfigured_daac_raises(ssm: Any) -> None:
    with pytest.raises(UnknownDaacError, match="not configured"):
        get_credentials("PODAAC", ["LPDAAC"], PREFIX, now=NOW)


def test_unknown_daac_raises(ssm: Any) -> None:
    with pytest.raises(UnknownDaacError):
        handler({"daac": "NOPE"}, None)


@pytest.mark.parametrize("event", [{}, {"daac": ""}, {"daac": 5}, "LPDAAC", None])
def test_bad_payload_raises(ssm: Any, event: Any) -> None:
    with pytest.raises(MissingDaacError):
        handler(event, None)
