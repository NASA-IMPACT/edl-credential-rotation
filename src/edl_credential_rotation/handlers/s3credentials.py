"""Earthdata Login S3 credential rotator

This Lambda function logs in to Earthdata Login and stores fresh S3
credentials for each configured DAAC in SSM Parameter Store, one parameter per
DAAC, for other pipeline actors to access.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import boto3
import earthaccess_auth
from earthaccess_auth import S3CredentialsRequestFailure

if TYPE_CHECKING:
    from aws_lambda_typing.context import Context

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

EDL_ENV_VARS = ("EARTHDATA_USERNAME", "EARTHDATA_PASSWORD", "EARTHDATA_TOKEN")
AUTHORIZATION_STATUS_CODES = (401, 403)


class RotationError(Exception):
    """Credentials for one or more DAACs could not be rotated"""


@contextmanager
def _edl_environment(username: str, password: str) -> Iterator[None]:
    previous = {name: os.environ.get(name) for name in EDL_ENV_VARS}
    try:
        os.environ.pop("EARTHDATA_TOKEN", None)
        os.environ["EARTHDATA_USERNAME"] = username
        os.environ["EARTHDATA_PASSWORD"] = password
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def login_edl(username: str, password: str) -> earthaccess_auth.Auth:
    """Log in to Earthdata Login with a username and password"""
    # earthaccess-auth reads username/password only from the environment or netrc
    with _edl_environment(username, password):
        return earthaccess_auth.login(strategy="environment")


def normalize_expiration(value: str) -> str:
    """Return an ISO 8601 timestamp with UTC offset, assuming UTC if naive"""
    expiration = datetime.fromisoformat(value)
    if expiration.tzinfo is None:
        expiration = expiration.replace(tzinfo=timezone.utc)
    return expiration.isoformat()


def to_parameter_value(creds: Mapping[str, str]) -> dict[str, str]:
    """Convert DAAC /s3credentials response to the stored parameter format"""
    return {
        "ACCESS_KEY_ID": creds["accessKeyId"],
        "SECRET_ACCESS_KEY": creds["secretAccessKey"],
        "SESSION_TOKEN": creds["sessionToken"],
        "EXPIRATION": normalize_expiration(creds["expiration"]),
    }


def rotate(
    daacs: Sequence[str],
    user_pass_parameter_name: str,
    s3_credentials_parameter_prefix: str,
) -> None:
    """Log in to EDL and store fresh S3 credentials for each DAAC"""
    ssm = boto3.client("ssm")

    username_password = json.loads(
        ssm.get_parameter(
            Name=user_pass_parameter_name,
            WithDecryption=True,
        )["Parameter"]["Value"]
    )
    auth = login_edl(username_password["USERNAME"], username_password["PASSWORD"])

    failed: list[str] = []
    for daac in daacs:
        try:
            creds = auth.get_s3_credentials(daac=daac)
            ssm.put_parameter(
                Name=f"{s3_credentials_parameter_prefix}/{daac}",
                Description=(
                    f"Earthdata credentials permitting direct AWS S3 access to {daac}."
                ),
                Value=json.dumps(to_parameter_value(creds)),
                Type="SecureString",
                Overwrite=True,
                # Session tokens can push the value past the 4KB Standard tier limit
                Tier="Intelligent-Tiering",
            )
        except S3CredentialsRequestFailure as err:
            if err.status_code in AUTHORIZATION_STATUS_CODES:
                logger.warning(
                    "%s rejected the S3 credentials request (HTTP %s). Accept the "
                    "%s EULA and authorize its application for this Earthdata "
                    "Login account. %s",
                    daac,
                    err.status_code,
                    daac,
                    err,
                )
                continue
            logger.exception("Failed to rotate S3 credentials for %s", daac)
            failed.append(daac)
        except Exception:
            logger.exception("Failed to rotate S3 credentials for %s", daac)
            failed.append(daac)
        else:
            logger.info("Rotated S3 credentials for %s", daac)

    if failed:
        raise RotationError(f"Failed to rotate S3 credentials for: {', '.join(failed)}")


def handler(event: Mapping[str, Any], context: Context) -> None:
    rotate(
        daacs=os.environ["DAACS"].split(","),
        user_pass_parameter_name=os.environ["USER_PASS_PARAMETER_NAME"],
        s3_credentials_parameter_prefix=os.environ["S3_CREDENTIALS_PARAMETER_PREFIX"],
    )
