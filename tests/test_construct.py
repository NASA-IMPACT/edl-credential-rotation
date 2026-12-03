"""Tests for the EarthdataCredentialCache construct"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from aws_cdk import App, Stack
from aws_cdk.assertions import Template
from aws_cdk.aws_iam import AccountRootPrincipal, Role
from aws_cdk.aws_lambda import Code, Function, Runtime

from edl_credential_rotation import EarthdataCredentialCache
from edl_credential_rotation.handlers.daacs import s3_credentials_daacs

HANDLERS_DIR = (
    Path(__file__).parents[1] / "src" / "edl_credential_rotation" / "handlers"
)


@pytest.fixture(autouse=True)
def _no_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    def from_docker_build(*args: Any, **kwargs: Any) -> Code:
        return Code.from_asset(str(HANDLERS_DIR))

    monkeypatch.setattr(Code, "from_docker_build", staticmethod(from_docker_build))


def make(
    daacs: Sequence[str] | None = ("LPDAAC", "PODAAC"), **kwargs: Any
) -> tuple[Stack, EarthdataCredentialCache]:
    stack = Stack(App(), "TestStack")
    cache = EarthdataCredentialCache(
        stack, "Cache", daacs=daacs, parameter_prefix="/p/", **kwargs
    )
    return stack, cache


def function_props(stack: Stack, function: Function) -> dict[str, Any]:
    logical_id = stack.get_logical_id(function.node.default_child)  # type: ignore[arg-type]
    return Template.from_stack(stack).to_json()["Resources"][logical_id]["Properties"]


def role_policy_json(stack: Stack, role: Any) -> str:
    """Serialized policy documents attached to a role"""
    role_id = stack.get_logical_id(role.node.default_child)
    policies = Template.from_stack(stack).find_resources("AWS::IAM::Policy")
    attached = [
        p["Properties"]["PolicyDocument"]
        for p in policies.values()
        if {"Ref": role_id} in p["Properties"]["Roles"]
    ]
    return json.dumps(attached)


def test_default_daacs() -> None:
    _, cache = make(daacs=None)
    assert cache.daacs == s3_credentials_daacs()


def test_aliases_deduped() -> None:
    _, cache = make(daacs=["LPDAAC", "lpcloud"])
    assert cache.daacs == ["LPDAAC"]
    assert list(cache.s3_credentials_parameters) == ["LPDAAC"]


def test_unknown_daac() -> None:
    with pytest.raises(ValueError):
        make(daacs=["SEDAC"])


def test_empty_daacs() -> None:
    with pytest.raises(ValueError):
        make(daacs=[])


def test_old_runtime() -> None:
    with pytest.raises(ValueError):
        make(runtime=Runtime.PYTHON_3_11)


def test_non_python_runtime() -> None:
    with pytest.raises(ValueError):
        make(runtime=Runtime.NODEJS_22_X)


def test_newer_runtime_ok() -> None:
    make(runtime=Runtime.PYTHON_3_13)


def test_parameter_names() -> None:
    _, cache = make()
    assert cache.parameter_name("lpcloud") == "/p/s3-credentials/LPDAAC"
    assert (
        cache.edl_user_account_credentials.parameter_name
        == "/p/edl-user-account-credentials"
    )


def test_parameter_name_unconfigured() -> None:
    _, cache = make(daacs=["LPDAAC"])
    with pytest.raises(ValueError):
        cache.parameter_name("PODAAC")


def test_env_vars() -> None:
    stack, cache = make()
    rotator = function_props(stack, cache.s3_credentials_rotator)
    broker = function_props(stack, cache.s3_credentials_broker)

    assert rotator["Handler"] == "app.s3credentials.handler"
    assert rotator["Environment"]["Variables"] == {
        "DAACS": "LPDAAC,PODAAC",
        "S3_CREDENTIALS_PARAMETER_PREFIX": "/p/s3-credentials",
        "USER_PASS_PARAMETER_NAME": "/p/edl-user-account-credentials",
    }
    assert broker["Handler"] == "app.broker.handler"
    assert broker["Environment"]["Variables"] == {
        "DAACS": "LPDAAC,PODAAC",
        "S3_CREDENTIALS_PARAMETER_PREFIX": "/p/s3-credentials",
    }
    assert broker["MemorySize"] == 128
    assert broker["Timeout"] == 10


def test_rotator_timeout() -> None:
    stack, cache = make()
    assert function_props(stack, cache.s3_credentials_rotator)["Timeout"] == 90


def test_rotator_iam() -> None:
    stack, cache = make()
    policy = role_policy_json(stack, cache.s3_credentials_rotator.role)
    assert "parameter/p/edl-user-account-credentials" in policy
    assert "parameter/p/s3-credentials/LPDAAC" in policy
    assert "parameter/p/s3-credentials/PODAAC" in policy
    assert "ssm:PutParameter" in policy


def test_broker_iam() -> None:
    stack, cache = make()
    policy = role_policy_json(stack, cache.s3_credentials_broker.role)
    assert "parameter/p/s3-credentials/LPDAAC" in policy
    assert "parameter/p/s3-credentials/PODAAC" in policy
    assert "edl-user-account-credentials" not in policy
    assert "ssm:PutParameter" not in policy
    assert "parameter/p/s3-credentials/*" not in policy


def test_grant_invoke() -> None:
    stack, cache = make()
    role = Role(stack, "Consumer", assumed_by=AccountRootPrincipal())
    cache.grant_invoke(role)
    policy = role_policy_json(stack, role)
    assert "lambda:InvokeFunction" in policy
    assert (
        stack.get_logical_id(
            cache.s3_credentials_broker.node.default_child  # type: ignore[arg-type]
        )
        in policy
    )


def test_grant_read_subset() -> None:
    stack, cache = make()
    role = Role(stack, "Consumer", assumed_by=AccountRootPrincipal())
    cache.grant_read(role, daacs=["lpcloud"])
    policy = role_policy_json(stack, role)
    assert "parameter/p/s3-credentials/LPDAAC" in policy
    assert "PODAAC" not in policy


def test_grant_read_all() -> None:
    stack, cache = make()
    role = Role(stack, "Consumer", assumed_by=AccountRootPrincipal())
    cache.grant_read(role)
    policy = role_policy_json(stack, role)
    assert "parameter/p/s3-credentials/LPDAAC" in policy
    assert "parameter/p/s3-credentials/PODAAC" in policy


def test_grant_read_unconfigured() -> None:
    stack, cache = make(daacs=["LPDAAC"])
    role = Role(stack, "Consumer", assumed_by=AccountRootPrincipal())
    with pytest.raises(ValueError):
        cache.grant_read(role, daacs=["ASF"])


def test_schedule_optional() -> None:
    stack, _ = make(rotation_frequency_minutes=None)
    Template.from_stack(stack).resource_count_is("AWS::Events::Rule", 0)
    stack, _ = make()
    Template.from_stack(stack).resource_count_is("AWS::Events::Rule", 1)


def test_architecture_applied() -> None:
    from aws_cdk.aws_lambda import Architecture

    stack, cache = make(architecture=Architecture.ARM_64)
    for function in (cache.s3_credentials_rotator, cache.s3_credentials_broker):
        assert function_props(stack, function)["Architectures"] == ["arm64"]


def test_default_prefix_synths() -> None:
    stack = Stack(App(), "TestStack")
    cache = EarthdataCredentialCache(stack, "Cache", daacs=["LPDAAC"])
    Template.from_stack(stack)
    assert cache.parameter_name("LPDAAC") == "/TestStack/Cache/s3-credentials/LPDAAC"


def test_nested_stack_synths() -> None:
    from aws_cdk import NestedStack

    parent = Stack(App(), "Parent")
    nested = NestedStack(parent, "Nested")
    EarthdataCredentialCache(nested, "Cache", daacs=["LPDAAC"])
    Template.from_stack(nested)


def test_token_parameter_prefix_synths() -> None:
    from aws_cdk import CfnParameter

    stack = Stack(App(), "TestStack")
    prefix = CfnParameter(stack, "Prefix", default="/edl").value_as_string
    EarthdataCredentialCache(stack, "Cache", daacs=["LPDAAC"], parameter_prefix=prefix)
    Template.from_stack(stack)
