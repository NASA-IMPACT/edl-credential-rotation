"""Tests for the S3 credentials rotator"""

from __future__ import annotations

import base64
import json
import logging
import os
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
import responses
from earthaccess_auth import LoginAttemptFailure, S3CredentialsRequestFailure
from moto import mock_aws

from edl_credential_rotation.handlers import s3credentials
from edl_credential_rotation.handlers.s3credentials import (
    RotationError,
    login_edl,
    normalize_expiration,
    rotate,
)

CREDS = {
    "accessKeyId": "a",
    "secretAccessKey": "s",
    "sessionToken": "t",
    "expiration": "2021-01-27 00:50:09+00:00",
}
STORED = {
    "ACCESS_KEY_ID": "a",
    "SECRET_ACCESS_KEY": "s",
    "SESSION_TOKEN": "t",
    "EXPIRATION": "2021-01-27T00:50:09+00:00",
}
USER_PASS = "/t/user-pass"
PREFIX = "/t/s3-credentials"


class FakeAuth:
    def __init__(self, responses_by_daac: dict[str, Any]) -> None:
        self.responses_by_daac = responses_by_daac
        self.requested: list[str] = []

    def get_s3_credentials(self, daac: str | None = None, **kwargs: Any) -> Any:
        assert daac is not None
        self.requested.append(daac)
        result = self.responses_by_daac[daac]
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def ssm(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    with mock_aws():
        client = boto3.client("ssm")
        client.put_parameter(
            Name=USER_PASS,
            Value=json.dumps({"USERNAME": "user", "PASSWORD": "password"}),
            Type="SecureString",
        )
        yield client


def install_fake_auth(
    monkeypatch: pytest.MonkeyPatch, responses_by_daac: dict[str, Any]
) -> list[tuple[str, str]]:
    logins: list[tuple[str, str]] = []
    fake = FakeAuth(responses_by_daac)

    def fake_login(username: str, password: str) -> FakeAuth:
        logins.append((username, password))
        return fake

    monkeypatch.setattr(s3credentials, "login_edl", fake_login)
    return logins


def stored_value(ssm: Any, daac: str) -> dict[str, str]:
    param = ssm.get_parameter(Name=f"{PREFIX}/{daac}", WithDecryption=True)
    assert param["Parameter"]["Type"] == "SecureString"
    return json.loads(param["Parameter"]["Value"])


def parameter_exists(ssm: Any, daac: str) -> bool:
    try:
        ssm.get_parameter(Name=f"{PREFIX}/{daac}")
    except ssm.exceptions.ParameterNotFound:
        return False
    return True


def test_normalize_expiration_space_and_naive() -> None:
    assert (
        normalize_expiration("2021-01-27 00:50:09+00:00") == "2021-01-27T00:50:09+00:00"
    )
    assert normalize_expiration("2021-01-27 00:50:09") == "2021-01-27T00:50:09+00:00"


def test_rotate_writes_each_daac(ssm: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    logins = install_fake_auth(monkeypatch, {"LPDAAC": CREDS, "PODAAC": CREDS})

    rotate(["LPDAAC", "PODAAC"], USER_PASS, PREFIX)

    assert logins == [("user", "password")]
    assert stored_value(ssm, "LPDAAC") == STORED
    assert stored_value(ssm, "PODAAC") == STORED


def test_rotate_overwrites(ssm: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_auth(monkeypatch, {"LPDAAC": CREDS})

    rotate(["LPDAAC"], USER_PASS, PREFIX)
    rotate(["LPDAAC"], USER_PASS, PREFIX)

    param = ssm.get_parameter(Name=f"{PREFIX}/LPDAAC")
    assert param["Parameter"]["Version"] == 2


def test_rotate_auth_failure_warns_and_succeeds(
    ssm: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    install_fake_auth(
        monkeypatch,
        {
            "LPDAAC": CREDS,
            "PODAAC": S3CredentialsRequestFailure("rejected", status_code=403),
        },
    )

    with caplog.at_level(logging.WARNING):
        rotate(["LPDAAC", "PODAAC"], USER_PASS, PREFIX)

    assert stored_value(ssm, "LPDAAC") == STORED
    assert not parameter_exists(ssm, "PODAAC")
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "PODAAC" in r.getMessage() and "EULA" in r.getMessage() for r in warnings
    )


def test_rotate_other_failure_raises_after_all(
    ssm: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_auth(
        monkeypatch,
        {
            "LPDAAC": S3CredentialsRequestFailure("boom", status_code=500),
            "PODAAC": CREDS,
        },
    )

    with pytest.raises(RotationError, match="LPDAAC"):
        rotate(["LPDAAC", "PODAAC"], USER_PASS, PREFIX)

    assert stored_value(ssm, "PODAAC") == STORED


def test_rotate_login_failure_propagates(
    ssm: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_login(username: str, password: str) -> None:
        raise LoginAttemptFailure("bad password")

    monkeypatch.setattr(s3credentials, "login_edl", failing_login)

    with pytest.raises(LoginAttemptFailure):
        rotate(["LPDAAC"], USER_PASS, PREFIX)


def test_handler_reads_env(ssm: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_auth(monkeypatch, {"LPDAAC": CREDS, "PODAAC": CREDS})
    monkeypatch.setenv("USER_PASS_PARAMETER_NAME", USER_PASS)
    monkeypatch.setenv("S3_CREDENTIALS_PARAMETER_PREFIX", PREFIX)
    monkeypatch.setenv("DAACS", "LPDAAC,PODAAC")

    s3credentials.handler({}, None)  # type: ignore[arg-type]

    assert stored_value(ssm, "LPDAAC") == STORED
    assert stored_value(ssm, "PODAAC") == STORED


@responses.activate
def test_login_edl_ignores_token_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EARTHDATA_TOKEN", "stale")
    monkeypatch.delenv("EARTHDATA_USERNAME", raising=False)
    monkeypatch.delenv("EARTHDATA_PASSWORD", raising=False)
    rsp = responses.post(
        "https://urs.earthdata.nasa.gov/api/users/find_or_create_token",
        json={"access_token": "tok", "expiration_date": "12/31/2026"},
    )

    auth = login_edl("user", "password")

    token = auth.token
    assert token is not None
    assert token["access_token"] == "tok"
    expected = "Basic " + base64.b64encode(b"user:password").decode()
    assert rsp.calls[-1].request.headers["Authorization"] == expected
    assert os.environ["EARTHDATA_TOKEN"] == "stale"
    assert "EARTHDATA_USERNAME" not in os.environ
    assert "EARTHDATA_PASSWORD" not in os.environ


def test_rotate_401_is_error(ssm: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_auth(
        monkeypatch,
        {
            "LPDAAC": S3CredentialsRequestFailure("invalid", status_code=401),
            "PODAAC": CREDS,
        },
    )

    with pytest.raises(RotationError, match="LPDAAC"):
        rotate(["LPDAAC", "PODAAC"], USER_PASS, PREFIX)

    assert stored_value(ssm, "PODAAC") == STORED
