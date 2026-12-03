"""Tests for DAAC name resolution"""

import pytest

from edl_credential_rotation.handlers.daacs import (
    UnknownDaacError,
    resolve_daac,
    resolve_daacs,
    s3_credentials_daacs,
)


def test_s3_credentials_daacs_has_endpoints_only() -> None:
    daacs = s3_credentials_daacs()
    assert "LPDAAC" in daacs
    assert "PODAAC" in daacs
    assert "SEDAC" not in daacs


@pytest.mark.parametrize("name", ["LPDAAC", "lpdaac", "LPCLOUD", "lpcloud"])
def test_resolve_daac_aliases(name: str) -> None:
    assert resolve_daac(name) == "LPDAAC"


@pytest.mark.parametrize("name", ["SEDAC", "NOPE", ""])
def test_resolve_daac_unknown(name: str) -> None:
    with pytest.raises(UnknownDaacError):
        resolve_daac(name)


def test_unknown_daac_error_is_value_error() -> None:
    assert issubclass(UnknownDaacError, ValueError)


def test_resolve_daacs_dedupes() -> None:
    assert resolve_daacs(["LPDAAC", "lpcloud", "POCLOUD"]) == ["LPDAAC", "PODAAC"]
