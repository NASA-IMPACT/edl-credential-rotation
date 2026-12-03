from collections.abc import Sequence
from importlib.metadata import version
from pathlib import Path

from aws_cdk import Duration, Stack, Token
from aws_cdk.aws_iam import IGrantable
from aws_cdk.aws_ssm import IStringParameter, StringParameter
from aws_cdk.aws_logs import RetentionDays
from aws_cdk import aws_events, aws_events_targets
from aws_cdk.aws_lambda import (
    Architecture,
    Code,
    Function,
    Runtime,
    RuntimeFamily,
)

from constructs import Construct

from .handlers.daacs import resolve_daac, resolve_daacs, s3_credentials_daacs

HERE = Path(__file__).parent
DOCKERFILE = HERE / "Dockerfile"

MIN_PYTHON_VERSION = (3, 12)
LAMBDA_MAX_TIMEOUT_SECONDS = 900


def _python_version(runtime: Runtime) -> tuple[int, ...]:
    return tuple(int(part) for part in runtime.name.removeprefix("python").split("."))


class EarthdataCredentialCache(Construct):
    """Cache DAAC S3 credentials in SSM Parameter Store for shared use.

    A rotator Lambda periodically logs in to Earthdata Login using a
    username/password stored in a SecureString SSM parameter, fetches fresh
    temporary S3 credentials for each configured DAAC, and writes them to one
    SecureString parameter per DAAC. A broker Lambda returns the credentials for
    one DAAC per invocation, caching them in memory, so consumers do not depend
    on how the credentials are stored. Consumers that cannot invoke a Lambda
    (e.g. ECS/Batch secret injection) can read the parameters directly.

    CloudFormation cannot create SecureString parameters, so no parameter is
    managed by this construct:

    * The Earthdata Login username/password parameter must be created manually
      (as a SecureString containing JSON with "USERNAME" and "PASSWORD" keys)
      before the rotator Lambda will succeed.
    * The per-DAAC S3 credentials parameters are created by the rotator Lambda on
      its first run and are not deleted when the stack is destroyed.

    All parameters are encrypted with the AWS managed `aws/ssm` KMS key.

    Parameters
    ----------
    scope
        Provide the parent of this construct (usually a CDK stack)
    id
        A unique identifier within the scope used as a namespace for the resources
    daacs
        DAAC short names (e.g. "LPDAAC") or cloud provider codes (e.g. "LPCLOUD")
        to cache credentials for. (default: every DAAC known to earthaccess-auth
        with an /s3credentials endpoint)
    architecture
        The architecture for the Lambda runtime (default: X86_64)
    runtime
        The Python runtime for the Lambdas, Python 3.12 or newer
        (default: Python 3.12)
    rotation_frequency_minutes
        Frequency for rotation schedule in minutes. If None, do not schedule the
        credentials rotation. (default: 30 minutes)
    parameter_prefix
        Prefix for the SSM parameter names. Must start with "/".
        (default: "/<stack name>/<construct id>")
    """

    def __init__(
        self,
        scope: Construct,
        id: str,
        daacs: Sequence[str] | None = None,
        architecture: Architecture = Architecture.X86_64,
        runtime: Runtime = Runtime.PYTHON_3_12,
        rotation_frequency_minutes: int | None = 30,
        parameter_prefix: str | None = None,
    ) -> None:
        super().__init__(scope, id)

        if (
            runtime.family != RuntimeFamily.PYTHON
            or _python_version(runtime) < MIN_PYTHON_VERSION
        ):
            raise ValueError(f"Runtime must be Python 3.12 or newer, got {runtime}")
        self._runtime = runtime

        self.daacs = resolve_daacs(s3_credentials_daacs() if daacs is None else daacs)
        if not self.daacs:
            raise ValueError("At least one DAAC must be configured")

        self._lambda_code = Code.from_docker_build(
            path=str(HERE.absolute()),
            file=DOCKERFILE.name,
            platform=architecture.docker_platform,
            build_args={
                "PYTHON_VERSION": runtime.name.replace("python", ""),
                "EARTHACCESS_AUTH_VERSION": version("earthaccess-auth"),
            },
        )

        stack = Stack.of(self)
        if parameter_prefix is None:
            parameter_prefix = f"/{stack.stack_name}/{id}"
        elif not Token.is_unresolved(parameter_prefix):
            if not parameter_prefix.startswith("/"):
                raise ValueError(
                    f"parameter_prefix must start with '/', got {parameter_prefix}"
                )
            parameter_prefix = parameter_prefix.rstrip("/")
        self._s3_credentials_parameter_prefix = f"{parameter_prefix}/s3-credentials"

        # NB: user must create and populate this parameter manually
        self.edl_user_account_credentials = (
            StringParameter.from_secure_string_parameter_attributes(
                self,
                "EdlUserAccountCredentials",
                parameter_name=f"{parameter_prefix}/edl-user-account-credentials",
                simple_name=False,
            )
        )

        self.s3_credentials_parameters: dict[str, IStringParameter] = {
            daac: StringParameter.from_secure_string_parameter_attributes(
                self,
                f"S3Credentials{daac}",
                parameter_name=f"{self._s3_credentials_parameter_prefix}/{daac}",
                simple_name=False,
            )
            for daac in self.daacs
        }

        lambda_environment = {
            "DAACS": ",".join(self.daacs),
            "S3_CREDENTIALS_PARAMETER_PREFIX": self._s3_credentials_parameter_prefix,
        }

        # Writes ACCESS_KEY_ID, SECRET_ACCESS_KEY, SESSION_TOKEN and EXPIRATION
        # to each DAAC's parameter
        self.s3_credentials_rotator = Function(
            self,
            "S3CredentialsRotator",
            runtime=self._runtime,
            architecture=architecture,
            code=self._lambda_code,
            handler="app.s3credentials.handler",
            memory_size=128,
            timeout=Duration.seconds(
                min(60 + 15 * len(self.daacs), LAMBDA_MAX_TIMEOUT_SECONDS)
            ),
            environment={
                **lambda_environment,
                "USER_PASS_PARAMETER_NAME": (
                    self.edl_user_account_credentials.parameter_name
                ),
            },
            log_retention=RetentionDays.ONE_WEEK,
        )
        self.edl_user_account_credentials.grant_read(self.s3_credentials_rotator)

        self.s3_credentials_broker = Function(
            self,
            "S3CredentialsBroker",
            runtime=self._runtime,
            architecture=architecture,
            code=self._lambda_code,
            handler="app.broker.handler",
            memory_size=128,
            timeout=Duration.seconds(10),
            environment=lambda_environment,
            log_retention=RetentionDays.ONE_WEEK,
        )

        for parameter in self.s3_credentials_parameters.values():
            parameter.grant_write(self.s3_credentials_rotator)
            parameter.grant_read(self.s3_credentials_broker)

        if rotation_frequency_minutes:
            self.edl_credential_rotator_schedule = aws_events.Rule(
                self,
                "EdlCredentialRotatorSchedule",
                schedule=aws_events.Schedule.rate(
                    Duration.minutes(rotation_frequency_minutes),
                ),
            )

            self.edl_credential_rotator_schedule.add_target(
                aws_events_targets.LambdaFunction(
                    handler=self.s3_credentials_rotator,
                )
            )

    def _configured_daac(self, daac: str) -> str:
        name = resolve_daac(daac)
        if name not in self.s3_credentials_parameters:
            raise ValueError(f"DAAC {name} is not configured for this cache")
        return name

    def parameter_name(self, daac: str) -> str:
        """Return the SSM parameter name holding the S3 credentials for a DAAC"""
        name = self._configured_daac(daac)
        return self.s3_credentials_parameters[name].parameter_name

    def grant_invoke(self, grantee: IGrantable) -> None:
        """Grant permission to invoke the S3 credentials broker Lambda"""
        self.s3_credentials_broker.grant_invoke(grantee)

    def grant_read(
        self, grantee: IGrantable, daacs: Sequence[str] | None = None
    ) -> None:
        """Grant permission to read cached S3 credentials parameters directly

        Grants read access for every configured DAAC unless `daacs` is given.
        """
        names = (
            self.daacs if daacs is None else [self._configured_daac(d) for d in daacs]
        )
        for name in names:
            self.s3_credentials_parameters[name].grant_read(grantee)
