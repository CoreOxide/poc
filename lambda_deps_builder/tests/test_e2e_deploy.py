"""End-to-end test against real AWS.

Deploys the example stack, invokes both consumer Lambdas, and asserts each one
successfully imports `requests` (built on Linux Lambda, not the dev machine) and
hits https://example.com.

Run via `poetry run pytest -m e2e`. Requires:
    - AWS credentials with permission to create the stack's resources
    - `cdk` CLI on PATH
    - The target account/region bootstrapped (`cdk bootstrap` once)

The stack uses a unique name per run so concurrent runs don't collide, and is
destroyed in a finally block so a failed deploy or assertion still cleans up.
"""

import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Iterator

import boto3
import pytest

pytestmark = pytest.mark.e2e

_PROJECT_DIR = Path(__file__).resolve().parent.parent


def _resolve_region() -> str:
    """Resolve the deploy region the same way CDK does, with a sensible fallback."""
    return (
        os.environ.get("CDK_DEFAULT_REGION")
        or os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
        or boto3.session.Session().region_name
        or "us-east-1"
    )


def _resolve_cdk_cmd() -> list[str] | None:
    """Locate the CDK CLI command, checking PATH for cdk or npx."""
    cdk_bin = shutil.which("cdk")
    if cdk_bin is not None:
        return [cdk_bin]
    npx_bin = shutil.which("npx")
    if npx_bin is not None:
        return [npx_bin, "cdk"]
    return None


@pytest.fixture(scope="module")
def deployed_stack() -> Iterator[dict]:
    cdk_cmd = _resolve_cdk_cmd()
    if cdk_cmd is None:
        pytest.skip("Neither cdk nor npx CLI on PATH")

    region = _resolve_region()
    stack_name = f"LambdaDepsBuilderE2E-{uuid.uuid4().hex[:8]}"
    env = {
        **os.environ,
        "STACK_NAME": stack_name,
        "CDK_DEFAULT_REGION": region,
        "AWS_REGION": region,
    }

    deployed = False
    try:
        print(f"\n[E2E] deploying stack {stack_name} in {region} using {' '.join(cdk_cmd)} ...")
        deploy_start = time.monotonic()
        subprocess.run(
            [*cdk_cmd, "deploy", "--require-approval", "never", "--ci"],
            cwd=_PROJECT_DIR,
            env=env,
            check=True,
        )
        print(f"[E2E] deploy took {time.monotonic() - deploy_start:.0f}s")
        deployed = True

        cfn = boto3.client("cloudformation", region_name=region)
        outputs = {
            o["OutputKey"]: o["OutputValue"]
            for o in cfn.describe_stacks(StackName=stack_name)["Stacks"][0].get(
                "Outputs", []
            )
        }
        yield {"stack_name": stack_name, "outputs": outputs, "region": region}
    finally:
        if deployed or cdk_cmd is not None:
            print(f"\n[E2E] destroying stack {stack_name} ...")
            subprocess.run(
                [*cdk_cmd, "destroy", "--force", "--ci"],
                cwd=_PROJECT_DIR,
                env=env,
                check=False,
            )


@pytest.mark.parametrize("output_key", ["ConsumerX86FunctionName", "ConsumerArmFunctionName"])
def test_consumer_can_import_built_dependency(deployed_stack: dict, output_key: str) -> None:
    function_name = deployed_stack["outputs"][output_key]

    response = boto3.client("lambda", region_name=deployed_stack["region"]).invoke(
        FunctionName=function_name,
        InvocationType="RequestResponse",
        Payload=b"{}",
    )
    payload_bytes = response["Payload"].read()

    assert response.get("FunctionError") is None, (
        f"{output_key} returned FunctionError: {payload_bytes.decode(errors='replace')}"
    )
    payload = json.loads(payload_bytes)
    assert payload["status"] == 200, payload
    assert payload["len"] > 0, payload


@pytest.mark.parametrize(
    ("report_key_output", "expected_arch"),
    [("ReportKeyX86", "x86_64"), ("ReportKeyArm", "arm64")],
)
def test_size_report_html_uploaded_to_s3(
    deployed_stack: dict, report_key_output: str, expected_arch: str
) -> None:
    bucket = deployed_stack["outputs"]["DepsBucketName"]
    report_key = deployed_stack["outputs"][report_key_output]

    obj = boto3.client("s3", region_name=deployed_stack["region"]).get_object(
        Bucket=bucket, Key=report_key
    )
    assert obj["ContentType"] == "text/html; charset=utf-8"
    html_body = obj["Body"].read().decode("utf-8")
    assert html_body.startswith("<!DOCTYPE html>")
    assert "requests" in html_body
    assert expected_arch in html_body


@pytest.mark.parametrize("builder_output_key", ["BuilderX86FunctionName", "BuilderArmFunctionName"])
def test_builder_second_invocation_hits_s3_cache(
    deployed_stack: dict, builder_output_key: str
) -> None:
    function_name = deployed_stack["outputs"][builder_output_key]

    response = boto3.client("lambda", region_name=deployed_stack["region"]).invoke(
        FunctionName=function_name,
        InvocationType="RequestResponse",
        Payload=b"{}",
    )
    payload_bytes = response["Payload"].read()

    assert response.get("FunctionError") is None, (
        f"{builder_output_key} returned FunctionError: {payload_bytes.decode(errors='replace')}"
    )
    payload = json.loads(payload_bytes)
    assert payload["cache_hit"] is True, payload
    assert payload["engine"] == "cache", payload
    assert payload["size"] > 0, payload
    assert payload["duration_ms"] < 5000, payload


def test_pyproject_toml_e2e_deploy(tmp_path: Path) -> None:
    """Deploy a standalone stack using `pyproject_file` directly and invoke its consumer."""
    cdk_cmd = _resolve_cdk_cmd()
    if cdk_cmd is None:
        pytest.skip("Neither cdk nor npx CLI on PATH")

    region = _resolve_region()
    stack_name = f"LambdaDepsBuilderPyprojectE2E-{uuid.uuid4().hex[:8]}"
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "e2e-pyproject"\nversion = "0.1.0"\ndependencies = ["requests>=2.32.0"]\n',
        encoding="utf-8",
    )
    consumer_dir = _PROJECT_DIR / "lambda_deps_builder" / "example" / "consumer_handler"
    app_file = tmp_path / "app.py"
    app_file.write_text(
        f"""
from pathlib import Path
import aws_cdk as cdk
from aws_cdk import CfnOutput, Duration, Stack
from aws_cdk import aws_lambda as lambda_
from lambda_deps_builder import LambdaDepsBuilder

app = cdk.App()
stack = Stack(app, {stack_name!r})
builder = LambdaDepsBuilder(
    stack,
    "PyprojectDeps",
    pyproject_file=Path({str(pyproject)!r}),
    target_runtime=lambda_.Runtime.PYTHON_3_12,
    target_architecture=lambda_.Architecture.X86_64,
)
layer = builder.as_layer_version(stack, "PyprojectLayer")
fn = lambda_.Function(
    stack,
    "Consumer",
    runtime=lambda_.Runtime.PYTHON_3_12,
    architecture=lambda_.Architecture.X86_64,
    handler="handler.handler",
    code=lambda_.Code.from_asset({str(consumer_dir)!r}),
    layers=[layer],
    timeout=Duration.seconds(15),
)
CfnOutput(stack, "ConsumerFunctionName", value=fn.function_name)
app.synth()
""",
        encoding="utf-8",
    )

    env = {
        **os.environ,
        "CDK_DEFAULT_REGION": region,
        "AWS_REGION": region,
    }
    import sys

    app_cmd = f"{sys.executable} {app_file}"
    try:
        subprocess.run(
            [*cdk_cmd, "--app", app_cmd, "deploy", "--require-approval", "never", "--ci"],
            cwd=tmp_path,
            env=env,
            check=True,
        )
        cfn = boto3.client("cloudformation", region_name=region)
        outputs = {
            o["OutputKey"]: o["OutputValue"]
            for o in cfn.describe_stacks(StackName=stack_name)["Stacks"][0].get("Outputs", [])
        }
        response = boto3.client("lambda", region_name=region).invoke(
            FunctionName=outputs["ConsumerFunctionName"],
            InvocationType="RequestResponse",
            Payload=b"{}",
        )
        payload_bytes = response["Payload"].read()
        assert response.get("FunctionError") is None, payload_bytes.decode(errors="replace")
        payload = json.loads(payload_bytes)
        assert payload["status"] == 200, payload
        assert payload["len"] > 0, payload
    finally:
        subprocess.run(
            [*cdk_cmd, "--app", app_cmd, "destroy", "--force", "--ci"],
            cwd=tmp_path,
            env=env,
            check=False,
        )
