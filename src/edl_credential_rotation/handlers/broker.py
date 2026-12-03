"""Earthdata S3 credentials broker

This Lambda function returns the cached S3 credentials for one DAAC. Invoke it
with a payload of `{"daac": "<DAAC short name or cloud provider code>"}`; it
responds with `{"daac": "<DAAC short name>", "credentials": {...}}`.

Credentials are read from SSM Parameter Store and kept in memory for the life
of the execution environment until they are close to expiring.
"""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

import boto3

from .daacs import UnknownDaacError, resolve_daac

__all__ = [
    "REFRESH_MARGIN",
    "CredentialsUnavailableError",
    "MissingDaacError",
    "UnknownDaacError",
    "clear_cache",
    "get_credentials",
    "handler",
]

REFRESH_MARGIN = timedelta(minutes=5)

_cache: dict[str, tuple[dict[str, str], datetime]] = {}
_ssm: Any = None


class MissingDaacError(ValueError):
    """The request payload does not name a DAAC"""


class CredentialsUnavailableError(Exception):
    """No unexpired credentials are stored for the DAAC"""


def _ssm_client() -> Any:
    global _ssm
    if _ssm is None:
        _ssm = boto3.client("ssm")
    return _ssm


def clear_cache() -> None:
    """Drop cached credentials and the SSM client"""
    global _ssm
    _cache.clear()
    _ssm = None


def _read_parameter(daac: str, parameter_prefix: str) -> dict[str, str]:
    ssm = _ssm_client()
    try:
        param = ssm.get_parameter(
            Name=f"{parameter_prefix}/{daac}", WithDecryption=True
        )
    except ssm.exceptions.ParameterNotFound as err:
        raise CredentialsUnavailableError(
            f"No S3 credentials are stored for {daac}"
        ) from err
    return json.loads(param["Parameter"]["Value"])


def get_credentials(
    daac: str,
    configured: Sequence[str],
    parameter_prefix: str,
    now: datetime | None = None,
) -> dict[str, str]:
    """Return S3 credentials for a DAAC, from memory or SSM Parameter Store"""
    name = resolve_daac(daac)
    if name not in configured:
        raise UnknownDaacError(f"DAAC {name} is not configured for this broker")

    now = now or datetime.now(timezone.utc)

    cached = _cache.get(name)
    if cached is not None and now < cached[1] - REFRESH_MARGIN:
        return cached[0]

    credentials = _read_parameter(name, parameter_prefix)
    expiration = datetime.fromisoformat(credentials["EXPIRATION"])
    if expiration <= now:
        _cache.pop(name, None)
        raise CredentialsUnavailableError(
            f"Stored S3 credentials for {name} expired at {expiration.isoformat()}"
        )
    if now < expiration - REFRESH_MARGIN:
        _cache[name] = (credentials, expiration)
    return credentials


def handler(event: Any, context: Any) -> dict[str, Any]:
    daac = event.get("daac") if isinstance(event, dict) else None
    if not isinstance(daac, str) or not daac:
        raise MissingDaacError('Request payload must be {"daac": "<DAAC name>"}')

    credentials = get_credentials(
        daac,
        configured=os.environ["DAACS"].split(","),
        parameter_prefix=os.environ["S3_CREDENTIALS_PARAMETER_PREFIX"],
    )
    return {"daac": resolve_daac(daac), "credentials": credentials}
