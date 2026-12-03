# edl-credential-rotation

AWS CDK construct for caching NASA Earthdata Login temporary S3 credentials
([DAAC /s3credentials](https://nasa.github.io/cumulus-distribution-api/#temporary-s3-credentials))
for any DAAC known to [earthaccess-auth](https://github.com/earthaccess-dev/earthaccess-auth).

The `EarthdataCredentialCache` construct deploys:

- a **rotator** Lambda that logs in to Earthdata Login on a schedule and stores fresh S3
  credentials for each configured DAAC in its own SSM Parameter Store parameter, and
- a **broker** Lambda that returns one DAAC's credentials per invocation, cached in memory.

Many services can share the credentials without each calling the DAAC credentials endpoint
(avoiding thundering-herd problems). The broker is the stable interface for consumers;
services that need the credentials at startup only (e.g. ECS/Batch secret injection) can read
the parameters directly.

## Usage

```python
from edl_credential_rotation import EarthdataCredentialCache

class MyStack(Stack):
    def __init__(self, scope, id, **kwargs):
        super().__init__(scope, id, **kwargs)
        self.edl_cache = EarthdataCredentialCache(
            self,
            "EdlCache",
            # Optional, defaults to every DAAC with an /s3credentials endpoint
            daacs=["LPDAAC", "PODAAC"],
        )
        # Allow a service to invoke the broker Lambda
        self.edl_cache.grant_invoke(my_function)
        # Allow a service to read a DAAC's parameter directly
        self.edl_cache.grant_read(my_batch_job_role, daacs=["LPDAAC"])
```

See `examples/app.py` for a minimal CDK application using the construct. `cdk.json` points
at it, so `STACK_NAME=<name> cdk deploy` deploys the example stack.

DAACs are named by their short name (e.g. `LPDAAC`) or a cloud provider code (e.g. `LPCLOUD`),
case-insensitively. Both resolve to the DAAC short name, which is used in parameter names and
broker responses.

### Earthdata Login account

The rotator logs in with an Earthdata Login username and password. For each configured DAAC,
that account must have accepted the DAAC's EULA and authorized its application in Earthdata
Login. Otherwise the DAAC rejects the credentials request: the rotator logs a warning naming
the DAAC (the run still succeeds and other DAACs are refreshed), and the broker raises
`CredentialsUnavailableError` for that DAAC. Any other failure, such as a rejected login or an
unreachable DAAC, fails the rotator invocation.

### SSM parameters

CloudFormation cannot create `SecureString` parameters, so the construct references
parameters by name rather than creating them (prefix defaults to `/<stack name>/<construct id>`,
configurable via `parameter_prefix`):

- `<prefix>/edl-user-account-credentials` - **create this manually** before the rotator runs:

  ```bash
  aws ssm put-parameter \
    --name "/<stack name>/<construct id>/edl-user-account-credentials" \
    --type SecureString \
    --value '{"USERNAME": "<username>", "PASSWORD": "<password>"}'
  ```

- `<prefix>/s3-credentials/<DAAC>` - written by the rotator Lambda as a `SecureString` containing
  JSON with `ACCESS_KEY_ID`, `SECRET_ACCESS_KEY`, `SESSION_TOKEN`, and `EXPIRATION` (ISO 8601
  with UTC offset) keys. It is created on the first run and is **not** deleted when the stack is
  destroyed. `EarthdataCredentialCache.parameter_name("<DAAC>")` returns its name.

All parameters are encrypted with the AWS managed `aws/ssm` KMS key. Credentials are valid for
1 hour and are refreshed every 30 minutes by default (`rotation_frequency_minutes`).

### Broker Lambda

Invoke the broker (`EarthdataCredentialCache.s3_credentials_broker`) with a payload naming one
DAAC:

```json
{"daac": "LPDAAC"}
```

It responds with that DAAC's credentials, using the same keys as the SSM parameter:

```json
{
  "daac": "LPDAAC",
  "credentials": {
    "ACCESS_KEY_ID": "...",
    "SECRET_ACCESS_KEY": "...",
    "SESSION_TOKEN": "...",
    "EXPIRATION": "2026-12-03T18:00:00+00:00"
  }
}
```

Errors are returned as Lambda function errors, with `errorType` set to one of:

- `MissingDaacError` - the payload has no `daac` string.
- `UnknownDaacError` - the DAAC is unknown or not configured for this cache.
- `CredentialsUnavailableError` - no unexpired credentials are stored for the DAAC (the rotator
  has not stored them yet, or the account is not authorized for the DAAC).

The broker keeps credentials in memory until 5 minutes before they expire, then re-reads SSM.

```python
import json

import boto3

lambda_client = boto3.client("lambda")


def fetch_credentials(daac: str) -> dict[str, str]:
    response = lambda_client.invoke(
        FunctionName="<broker function name or ARN>",
        Payload=json.dumps({"daac": daac}),
    )
    payload = json.loads(response["Payload"].read())
    if "FunctionError" in response:
        raise RuntimeError(f"{payload['errorType']}: {payload['errorMessage']}")
    return payload["credentials"]
```

Libraries that refresh credentials through a callable can call the broker directly. For example,
an [obstore](https://developmentseed.org/obstore/) credential provider:

```python
from datetime import datetime

from obstore.store import S3Store


class BrokerCredentialProvider:
    def __init__(self, daac: str) -> None:
        self.daac = daac

    def __call__(self):
        credentials = fetch_credentials(self.daac)
        return {
            "access_key_id": credentials["ACCESS_KEY_ID"],
            "secret_access_key": credentials["SECRET_ACCESS_KEY"],
            "token": credentials["SESSION_TOKEN"],
            "expires_at": datetime.fromisoformat(credentials["EXPIRATION"]),
        }


store = S3Store(
    "lp-prod-protected",
    region="us-west-2",
    credential_provider=BrokerCredentialProvider("LPDAAC"),
)
```

### Reading the parameters directly

Remember to request decryption (e.g. `WithDecryption=True`). Common patterns:

- **AWS Batch / ECS** - reference `parameter_name("<DAAC>")` as a secret in the job/task
  definition; it is injected as an environment variable when the task starts. This suits jobs
  that finish within the credential lifetime; longer jobs refresh through the broker.
- **Lambda** - retrieve the parameter during [static initialization](https://docs.aws.amazon.com/lambda/latest/dg/lambda-runtime-environment.html#static-initialization)
  so it is fetched once per container, not per invocation. AWS also provides a
  [Parameters and Secrets extension layer](https://docs.aws.amazon.com/systems-manager/latest/userguide/ps-integration-lambda-extensions.html)
  that handles caching automatically.

#### High throughput

By default Parameter Store throughput for `GetParameter` is limited to 40 TPS per account and
region, shared across all parameters. If many consumers read the parameters concurrently
(e.g., a large burst of Batch jobs or Lambda cold starts), you can enable high throughput to
raise the limit (up to 10,000 TPS). This is an **account/region wide** setting that bills every
Parameter Store API call ($0.05 per 10,000 calls), so this construct does not manage it. Using
the broker, or caching the credentials in consumers, is usually enough to stay within the
default limit. To enable it manually:

```bash
aws ssm update-service-setting \
  --setting-id "arn:aws:ssm:<region>:<account id>:servicesetting/ssm/parameter-store/high-throughput-enabled" \
  --setting-value true
```

See the [AWS documentation](https://docs.aws.amazon.com/systems-manager/latest/userguide/parameter-store-throughput.html)
for details.

### Architecture

```mermaid
sequenceDiagram
    box Grey EDL Credential Cache
    participant EDL
    participant Rotator
    participant SSM
    participant Broker
    end

    box Blue User Application
    participant App
    participant Batch as ECS/Batch
    participant Bucket as DAAC Bucket
    end

    loop Every 30 Minutes
        Rotator->>EDL: Log in, request S3 credentials per DAAC
        EDL->>Rotator: Return credentials
        Rotator->>SSM: Store credentials per DAAC
    end

    App->>Broker: Invoke with {"daac": "LPDAAC"}
    Broker->>SSM: Read parameter (when not cached)
    Broker->>App: Return credentials
    Batch->>SSM: Read parameter at task start
    App->>Bucket: Fetch data using direct S3 access
```

### Upgrading

The construct does not read or write a `<prefix>/edl-s3-credentials` parameter. If one exists in
your account, it can be deleted:

```bash
aws ssm delete-parameter --name "/<stack name>/<construct id>/edl-s3-credentials"
```

## Development

### Requirements

- Python>=3.12
- Docker
- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- aws-cli
- An IAM role with sufficient permissions for creating, destroying and modifying the relevant stack resources.

To begin, install developer and application dependencies using `uv`,

```
$ uv sync --all-groups
```

Then run the following to install the project's pre-commit hooks

```
$ pre-commit install
```

## Linting, formatting, and type checks

This project uses `ruff` for lint/formatting and `ty` for type checks,

```
$ scripts/format
$ scripts/lint
$ scripts/typecheck
```

## Tests

To run the unit tests,

```
scripts/test
```
