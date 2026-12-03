"""Resolve DAAC names against the earthaccess-auth DAAC registry.

A DAAC name is either a DAAC short name (e.g. "LPDAAC") or one of its cloud
provider codes (e.g. "LPCLOUD"), matched case-insensitively. Names resolve to
the canonical DAAC short name. Only DAACs with an /s3credentials endpoint are
considered.

This module is imported both by the CDK construct and inside the Lambda
functions, so it depends only on earthaccess-auth and the standard library.
"""

from __future__ import annotations

from collections.abc import Sequence

from earthaccess_auth import DAACS


class UnknownDaacError(ValueError):
    """The name does not identify a DAAC with an /s3credentials endpoint"""


def s3_credentials_daacs() -> list[str]:
    """Return short names of every DAAC with an /s3credentials endpoint"""
    return [daac["short-name"] for daac in DAACS if daac["s3-credentials"]]


def resolve_daac(name: str) -> str:
    """Resolve a DAAC short name or cloud provider code to the DAAC short name"""
    key = name.upper()
    for daac in DAACS:
        if not daac["s3-credentials"]:
            continue
        aliases = [daac["short-name"], *daac["cloud-providers"]]
        if key in (alias.upper() for alias in aliases):
            return daac["short-name"]
    raise UnknownDaacError(
        f"Unknown DAAC {name!r}; expected one of {', '.join(s3_credentials_daacs())} "
        "or one of their cloud provider codes"
    )


def resolve_daacs(names: Sequence[str]) -> list[str]:
    """Resolve DAAC names, dropping duplicates and keeping first-seen order"""
    resolved: list[str] = []
    for name in names:
        daac = resolve_daac(name)
        if daac not in resolved:
            resolved.append(daac)
    return resolved
