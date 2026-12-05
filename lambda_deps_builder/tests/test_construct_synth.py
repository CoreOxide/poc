import re
from pathlib import Path

import pytest
from aws_cdk import Stack
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_s3 as s3
from aws_cdk.assertions import Match, Template

import aws_cdk as cdk

from lambda_deps_builder import LambdaDepsBuilder, compute_cache_hash


def _synth_stack(builder_factory) -> Template:
    app = cdk.App()
    stack = Stack(app, "TestStack")
    builder_factory(stack)
    return Template.from_stack(stack)


def test_default_synthesizes_bucket_trigger_and_layer(tmp_requirements_file: Path) -> None:
    def factory(stack: Stack) -> None:
        b = LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_requirements_file,
        )
        b.as_layer_version(stack, "Layer")

    template = _synth_stack(factory)

    template.resource_count_is("AWS::S3::Bucket", 1)
    template.has_resource_properties(
        "AWS::Lambda::Function",
        Match.object_like({"Runtime": "python3.12", "Architectures": ["x86_64"]}),
    )
    template.has_resource_properties(
        "AWS::Lambda::LayerVersion",
        Match.object_like(
            {
                "CompatibleRuntimes": ["python3.12"],
                "CompatibleArchitectures": ["x86_64"],
                "Content": Match.object_like(
                    {"S3Key": Match.string_like_regexp(r"^cache/python3\.12-x86_64-[0-9a-f]{16}\.zip$")}
                ),
            }
        ),
    )


def test_arm64_propagates_to_function_and_layer(tmp_requirements_file: Path) -> None:
    def factory(stack: Stack) -> None:
        b = LambdaDepsBuilder(
            stack,
            "DepsArm",
            requirements_txt_file=tmp_requirements_file,
            target_architecture=lambda_.Architecture.ARM_64,
        )
        b.as_layer_version(stack, "LayerArm")

    template = _synth_stack(factory)

    template.has_resource_properties(
        "AWS::Lambda::Function",
        Match.object_like({"Architectures": ["arm64"]}),
    )
    template.has_resource_properties(
        "AWS::Lambda::LayerVersion",
        Match.object_like(
            {
                "CompatibleArchitectures": ["arm64"],
                "Content": Match.object_like(
                    {"S3Key": Match.string_like_regexp(r"^cache/python3\.12-arm64-[0-9a-f]{16}\.zip$")}
                ),
            }
        ),
    )


def test_layer_depends_on_trigger_custom_resource(tmp_requirements_file: Path) -> None:
    def factory(stack: Stack) -> None:
        b = LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_requirements_file,
        )
        b.as_layer_version(stack, "Layer")

    template = _synth_stack(factory)

    layer_resources = template.find_resources("AWS::Lambda::LayerVersion")
    assert len(layer_resources) == 1
    layer = next(iter(layer_resources.values()))
    depends_on = layer.get("DependsOn", [])
    trigger_custom_resources = template.find_resources("Custom::Trigger")
    assert trigger_custom_resources, "expected a Custom::Trigger custom resource"
    trigger_logical_ids = set(trigger_custom_resources.keys())
    assert trigger_logical_ids.intersection(depends_on), (
        f"layer DependsOn {depends_on} should include the trigger custom resource "
        f"{trigger_logical_ids}"
    )


def test_trigger_role_can_put_object_on_bucket(tmp_requirements_file: Path) -> None:
    def factory(stack: Stack) -> None:
        LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_requirements_file,
        )

    template = _synth_stack(factory)

    template.has_resource_properties(
        "AWS::IAM::Policy",
        Match.object_like(
            {
                "PolicyDocument": Match.object_like(
                    {
                        "Statement": Match.array_with(
                            [
                                Match.object_like(
                                    {
                                        "Action": Match.array_with(["s3:PutObject"]),
                                        "Effect": "Allow",
                                    }
                                )
                            ]
                        )
                    }
                )
            }
        ),
    )


def test_external_bucket_is_reused(tmp_requirements_file: Path) -> None:
    def factory(stack: Stack) -> None:
        bucket = s3.Bucket(stack, "External")
        LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_requirements_file,
            deps_bucket=bucket,
        )

    template = _synth_stack(factory)

    template.resource_count_is("AWS::S3::Bucket", 1)


def test_two_architectures_share_bucket_with_distinct_keys(
    tmp_requirements_file: Path,
) -> None:
    def factory(stack: Stack) -> None:
        bucket = s3.Bucket(stack, "Shared")
        LambdaDepsBuilder(
            stack,
            "DepsX86",
            requirements_txt_file=tmp_requirements_file,
            target_architecture=lambda_.Architecture.X86_64,
            deps_bucket=bucket,
        )
        LambdaDepsBuilder(
            stack,
            "DepsArm",
            requirements_txt_file=tmp_requirements_file,
            target_architecture=lambda_.Architecture.ARM_64,
            deps_bucket=bucket,
        )

    template = _synth_stack(factory)

    template.resource_count_is("AWS::S3::Bucket", 1)
    s3_keys: set = set()
    for policy in template.find_resources("AWS::IAM::Policy").values():
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]:
            actions = statement.get("Action")
            actions = actions if isinstance(actions, list) else [actions]
            if "s3:PutObject" not in actions:
                continue
            for resource_entry in _iter_resource_entries(statement.get("Resource")):
                key = _extract_object_key(resource_entry)
                if key is not None:
                    s3_keys.add(key)
    assert any(re.match(r"^cache/python3\.12-x86_64-[0-9a-f]{16}\.zip$", k) for k in s3_keys), (
        f"expected x86_64 content-addressed key in PutObject grants, got {s3_keys}"
    )
    assert any(re.match(r"^cache/python3\.12-arm64-[0-9a-f]{16}\.zip$", k) for k in s3_keys), (
        f"expected arm64 content-addressed key in PutObject grants, got {s3_keys}"
    )


def test_custom_output_key_overrides_default(tmp_requirements_file: Path) -> None:
    def factory(stack: Stack) -> None:
        b = LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_requirements_file,
            output_key="custom/path.zip",
        )
        b.as_layer_version(stack, "Layer")

    template = _synth_stack(factory)

    template.has_resource_properties(
        "AWS::Lambda::LayerVersion",
        Match.object_like({"Content": Match.object_like({"S3Key": "custom/path.zip"})}),
    )


def test_build_settings_propagate(tmp_requirements_file: Path) -> None:
    def factory(stack: Stack) -> None:
        LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_requirements_file,
            build_timeout=cdk.Duration.minutes(7),
            build_memory_mb=2048,
            ephemeral_storage_gib=6,
        )

    template = _synth_stack(factory)

    template.has_resource_properties(
        "AWS::Lambda::Function",
        Match.object_like(
            {
                "Timeout": 420,
                "MemorySize": 2048,
                "EphemeralStorage": {"Size": 6 * 1024},
            }
        ),
    )


def test_same_arch_different_reqs_get_distinct_keys(
    tmp_path: Path,
) -> None:
    req_a = tmp_path / "req_a.txt"
    req_b = tmp_path / "req_b.txt"
    req_a.write_text("requests==2.32.3\n")
    req_b.write_text("httpx==0.27.0\n")

    captured: dict = {}

    def factory(stack: Stack) -> None:
        bucket = s3.Bucket(stack, "Shared")
        captured["b1"] = LambdaDepsBuilder(
            stack,
            "ApiDeps",
            requirements_txt_file=req_a,
            deps_bucket=bucket,
        )
        captured["b2"] = LambdaDepsBuilder(
            stack,
            "WorkerDeps",
            requirements_txt_file=req_b,
            deps_bucket=bucket,
        )

    _synth_stack(factory)
    assert captured["b1"].deps_key != captured["b2"].deps_key


def test_identical_inputs_deduplicate_to_same_cache_key(
    tmp_requirements_file: Path,
) -> None:
    app = cdk.App()
    stack = Stack(app, "Dedup")
    bucket = s3.Bucket(stack, "Shared")
    b1 = LambdaDepsBuilder(
        stack,
        "ApiDeps",
        requirements_txt_file=tmp_requirements_file,
        deps_bucket=bucket,
    )
    b2 = LambdaDepsBuilder(
        stack,
        "WorkerDeps",
        requirements_txt_file=tmp_requirements_file,
        deps_bucket=bucket,
    )
    assert b1.deps_key == b2.deps_key
    assert b1.cache_hash == b2.cache_hash


def test_disable_cache_uses_legacy_per_id_keys(tmp_requirements_file: Path) -> None:
    def factory(stack: Stack) -> None:
        bucket = s3.Bucket(stack, "Shared")
        b1 = LambdaDepsBuilder(
            stack,
            "ApiDeps",
            requirements_txt_file=tmp_requirements_file,
            deps_bucket=bucket,
            enable_cache=False,
        )
        b2 = LambdaDepsBuilder(
            stack,
            "WorkerDeps",
            requirements_txt_file=tmp_requirements_file,
            deps_bucket=bucket,
            enable_cache=False,
        )
        assert b1.enable_cache is False
        assert b1.cache_bucket is None
        assert b1.cache_key is None
        assert b1.deps_key == "deps-x86_64-ApiDeps.zip"
        assert b2.deps_key == "deps-x86_64-WorkerDeps.zip"
        assert b1.report_key == "layer-analysis-x86_64-ApiDeps.html"

    template = _synth_stack(factory)
    template.has_resource_properties(
        "AWS::Lambda::Function",
        Match.object_like(
            {
                "Environment": {
                    "Variables": Match.object_like({"ENABLE_CACHE": "0"})
                }
            }
        ),
    )


def test_empty_compatible_runtimes_is_forwarded_to_cdk(tmp_requirements_file: Path) -> None:
    """An explicit [] must not collapse to the default — it should reach CDK as []
    (which CDK itself rejects with a clear message). Previously a falsy `or`
    silently substituted [target_runtime] and the user's intent was lost."""

    app = cdk.App()
    stack = Stack(app, "S")
    b = LambdaDepsBuilder(stack, "Deps", requirements_txt_file=tmp_requirements_file)
    with pytest.raises(Exception, match="supports no runtime"):
        b.as_layer_version(stack, "Layer", compatible_runtimes=[])


def test_attach_to_function_adds_dependency_on_trigger(tmp_requirements_file: Path) -> None:
    def factory(stack: Stack) -> None:
        b = LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_requirements_file,
        )
        fn = lambda_.Function(
            stack,
            "Consumer",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="handler.handler",
            code=b.as_function_code(),
        )
        b.attach_to_function(fn)

    template = _synth_stack(factory)

    triggers_in_template = template.find_resources("Custom::Trigger")
    assert triggers_in_template
    consumer_resources = {
        k: v
        for k, v in template.find_resources("AWS::Lambda::Function").items()
        if k.startswith("Consumer")
    }
    assert len(consumer_resources) == 1
    consumer = next(iter(consumer_resources.values()))
    depends_on = set(consumer.get("DependsOn", []))
    assert set(triggers_in_template.keys()) & depends_on, (
        f"Consumer DependsOn {depends_on} should include a trigger custom resource"
    )


def test_missing_requirements_file_raises(tmp_path: Path) -> None:
    app = cdk.App()
    stack = Stack(app, "Bad")
    with pytest.raises(FileNotFoundError):
        LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_path / "does-not-exist.txt",
        )


def test_default_uses_uv_engine(tmp_requirements_file: Path) -> None:
    def factory(stack: Stack) -> None:
        b = LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_requirements_file,
        )
        assert b.build_engine == "uv"
        assert b.uv_package_spec == "uv"
        assert b.fallback_to_pip is True

    template = _synth_stack(factory)
    template.has_resource_properties(
        "AWS::Lambda::Function",
        Match.object_like(
            {
                "Environment": {
                    "Variables": Match.object_like(
                        {
                            "BUILD_ENGINE": "uv",
                            "UV_PACKAGE_SPEC": "uv",
                            "FALLBACK_TO_PIP": "1",
                        }
                    )
                }
            }
        ),
    )


def test_custom_engine_configuration(tmp_requirements_file: Path) -> None:
    def factory(stack: Stack) -> None:
        b = LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_requirements_file,
            build_engine="pip",
            uv_package_spec="uv>=0.5",
            fallback_to_pip=False,
        )
        assert b.build_engine == "pip"
        assert b.uv_package_spec == "uv>=0.5"
        assert b.fallback_to_pip is False

    template = _synth_stack(factory)
    template.has_resource_properties(
        "AWS::Lambda::Function",
        Match.object_like(
            {
                "Environment": {
                    "Variables": Match.object_like(
                        {
                            "BUILD_ENGINE": "pip",
                            "UV_PACKAGE_SPEC": "uv>=0.5",
                            "FALLBACK_TO_PIP": "0",
                        }
                    )
                }
            }
        ),
    )


def test_invalid_build_engine_raises(tmp_requirements_file: Path) -> None:
    app = cdk.App()
    stack = Stack(app, "BadEngine")
    with pytest.raises(ValueError, match="build_engine must be 'uv' or 'pip'"):
        LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_requirements_file,
            build_engine="unsupported",
        )


def test_bundled_uv_binary_staged(tmp_requirements_file: Path, tmp_path: Path) -> None:
    fake_uv = tmp_path / "uv"
    fake_uv.write_text("binary content")

    app = cdk.App()
    stack = Stack(app, "Bundled")
    b = LambdaDepsBuilder(
        stack,
        "Deps",
        requirements_txt_file=tmp_requirements_file,
        uv_binary_path=fake_uv,
    )
    assert b.trigger is not None


def test_missing_uv_binary_raises(tmp_requirements_file: Path, tmp_path: Path) -> None:
    app = cdk.App()
    stack = Stack(app, "BadUv")
    with pytest.raises(FileNotFoundError, match="uv_binary_path does not exist"):
        LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_requirements_file,
            uv_binary_path=tmp_path / "does-not-exist-uv",
        )


def test_default_enables_size_report_with_iam_and_cfn_output(
    tmp_requirements_file: Path,
) -> None:
    captured: dict = {}

    def factory(stack: Stack) -> None:
        b = LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_requirements_file,
        )
        captured["builder"] = b

    template = _synth_stack(factory)
    b = captured["builder"]

    assert b.generate_size_report is True
    assert b.report_key is not None
    assert re.match(r"^cache/python3\.12-x86_64-[0-9a-f]{16}\.html$", b.report_key)
    assert b.report_s3_uri is not None and b.report_s3_uri.endswith(f"/{b.report_key}")

    template.has_resource_properties(
        "AWS::Lambda::Function",
        Match.object_like(
            {
                "Environment": {
                    "Variables": Match.object_like(
                        {
                            "GENERATE_SIZE_REPORT": "1",
                            "REPORT_OBJECT_KEY": b.report_key,
                            "TARGET_RUNTIME": "python3.12",
                            "TARGET_ARCHITECTURE": "x86_64",
                        }
                    )
                }
            }
        ),
    )

    s3_keys: set = set()
    for policy in template.find_resources("AWS::IAM::Policy").values():
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]:
            actions = statement.get("Action")
            actions = actions if isinstance(actions, list) else [actions]
            if "s3:PutObject" not in actions:
                continue
            for resource_entry in _iter_resource_entries(statement.get("Resource")):
                key = _extract_object_key(resource_entry)
                if key is not None:
                    s3_keys.add(key)
    assert {b.deps_key, b.report_key}.issubset(s3_keys)

    outputs = template.to_json().get("Outputs", {})
    assert any(k.startswith("DepsLayerAnalysisReportUri") for k in outputs)


def test_disable_size_report_omits_env_and_output(tmp_requirements_file: Path) -> None:
    captured: dict = {}

    def factory(stack: Stack) -> None:
        b = LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_requirements_file,
            generate_size_report=False,
        )
        captured["builder"] = b

    template = _synth_stack(factory)
    b = captured["builder"]

    assert b.generate_size_report is False
    assert b.report_key is None
    assert b.report_s3_uri is None

    template.has_resource_properties(
        "AWS::Lambda::Function",
        Match.object_like(
            {
                "Environment": {
                    "Variables": Match.object_like(
                        {
                            "GENERATE_SIZE_REPORT": "0",
                        }
                    )
                }
            }
        ),
    )
    outputs = template.to_json().get("Outputs", {})
    assert not any("LayerAnalysisReportUri" in k for k in outputs)


def test_custom_report_output_key_and_suppressed_cfn_output(
    tmp_requirements_file: Path,
) -> None:
    captured: dict = {}

    def factory(stack: Stack) -> None:
        b = LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_requirements_file,
            report_output_key="reports/custom.html",
            emit_report_cfn_output=False,
        )
        captured["builder"] = b

    template = _synth_stack(factory)
    assert captured["builder"].report_key == "reports/custom.html"

    template.has_resource_properties(
        "AWS::Lambda::Function",
        Match.object_like(
            {
                "Environment": {
                    "Variables": Match.object_like(
                        {"REPORT_OBJECT_KEY": "reports/custom.html"}
                    )
                }
            }
        ),
    )
    outputs = template.to_json().get("Outputs", {})
    assert not any("LayerAnalysisReportUri" in k for k in outputs)


def test_sibling_builders_with_different_reqs_get_distinct_report_keys(
    tmp_path: Path,
) -> None:
    req_a = tmp_path / "req_a.txt"
    req_b = tmp_path / "req_b.txt"
    req_a.write_text("requests==2.32.3\n")
    req_b.write_text("httpx==0.27.0\n")

    app = cdk.App()
    stack = Stack(app, "Siblings")
    bucket = s3.Bucket(stack, "Shared")
    b1 = LambdaDepsBuilder(
        stack,
        "ApiDeps",
        requirements_txt_file=req_a,
        deps_bucket=bucket,
    )
    b2 = LambdaDepsBuilder(
        stack,
        "WorkerDeps",
        requirements_txt_file=req_b,
        deps_bucket=bucket,
    )
    assert b1.report_key != b2.report_key


def test_stage_handler_asset_includes_analyzer_and_slimmer(
    tmp_requirements_file: Path,
) -> None:
    from lambda_deps_builder.construct import _stage_handler_asset

    staged = Path(_stage_handler_asset(tmp_requirements_file))
    assert (staged / "handler.py").is_file()
    assert (staged / "analyzer.py").is_file()
    assert (staged / "slimmer.py").is_file()
    assert (staged / "requirements.txt").is_file()


def test_default_slimming_env_vars_and_properties(tmp_requirements_file: Path) -> None:
    def factory(stack: Stack) -> None:
        b = LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_requirements_file,
        )
        assert b.slim_layer is True
        assert b.strip_binaries is True
        assert b.prune_tests is True
        assert b.prune_dist_info is False
        assert b.exclude_patterns == []

    template = _synth_stack(factory)
    template.has_resource_properties(
        "AWS::Lambda::Function",
        Match.object_like(
            {
                "Environment": {
                    "Variables": Match.object_like(
                        {
                            "SLIM_LAYER": "1",
                            "STRIP_BINARIES": "1",
                            "PRUNE_TESTS": "1",
                            "PRUNE_DIST_INFO": "0",
                            "EXCLUDE_PATTERNS": "[]",
                        }
                    )
                }
            }
        ),
    )


def test_custom_slimming_configuration_propagates(tmp_requirements_file: Path) -> None:
    def factory(stack: Stack) -> None:
        b = LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_requirements_file,
            slim_layer=False,
            strip_binaries=False,
            prune_tests=False,
            prune_dist_info=True,
            exclude_patterns=["boto3*", "*.csv"],
        )
        assert b.slim_layer is False
        assert b.strip_binaries is False
        assert b.prune_tests is False
        assert b.prune_dist_info is True
        assert b.exclude_patterns == ["boto3*", "*.csv"]

    template = _synth_stack(factory)
    template.has_resource_properties(
        "AWS::Lambda::Function",
        Match.object_like(
            {
                "Environment": {
                    "Variables": Match.object_like(
                        {
                            "SLIM_LAYER": "0",
                            "STRIP_BINARIES": "0",
                            "PRUNE_TESTS": "0",
                            "PRUNE_DIST_INFO": "1",
                            "EXCLUDE_PATTERNS": '["boto3*", "*.csv"]',
                        }
                    )
                }
            }
        ),
    )


def test_bundled_strip_binary_staged(tmp_requirements_file: Path, tmp_path: Path) -> None:
    fake_strip = tmp_path / "strip"
    fake_strip.write_text("binary content")

    app = cdk.App()
    stack = Stack(app, "BundledStrip")
    b = LambdaDepsBuilder(
        stack,
        "Deps",
        requirements_txt_file=tmp_requirements_file,
        strip_binary_path=fake_strip,
    )
    assert b.trigger is not None


def test_missing_strip_binary_raises(tmp_requirements_file: Path, tmp_path: Path) -> None:
    app = cdk.App()
    stack = Stack(app, "BadStrip")
    with pytest.raises(FileNotFoundError, match="strip_binary_path does not exist"):
        LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_requirements_file,
            strip_binary_path=tmp_path / "does-not-exist-strip",
        )


def test_compute_cache_hash_determinism_and_normalization() -> None:
    base_kwargs = dict(
        requirements_content=b"requests==2.32.3\npackaging==24.0\n",
        target_runtime="python3.12",
        target_architecture="x86_64",
        slim_layer=True,
        strip_binaries=True,
        prune_tests=True,
        prune_dist_info=False,
        exclude_patterns=["*.csv", "boto3*"],
    )
    h1 = compute_cache_hash(**base_kwargs)
    assert len(h1) == 64

    # CRLF vs LF parity
    crlf_kwargs = {
        **base_kwargs,
        "requirements_content": b"requests==2.32.3\r\npackaging==24.0\r\n",
    }
    assert compute_cache_hash(**crlf_kwargs) == h1

    # exclude_patterns order independence
    reordered = {**base_kwargs, "exclude_patterns": ["boto3*", "*.csv"]}
    assert compute_cache_hash(**reordered) == h1

    # Changing runtime, architecture, requirements, or slimming changes hash
    assert compute_cache_hash(**{**base_kwargs, "target_runtime": "python3.13"}) != h1
    assert compute_cache_hash(**{**base_kwargs, "target_architecture": "arm64"}) != h1
    assert compute_cache_hash(**{**base_kwargs, "requirements_content": b"httpx==0.27.0\n"}) != h1
    assert compute_cache_hash(**{**base_kwargs, "prune_dist_info": True}) != h1
    assert compute_cache_hash(**{**base_kwargs, "strip_binary_content": b"strip-elf"}) != h1

    # When slim_layer=False, slimming sub-flags are normalized so they don't bust cache
    no_slim_a = compute_cache_hash(**{**base_kwargs, "slim_layer": False, "strip_binaries": True, "exclude_patterns": ["a"]})
    no_slim_b = compute_cache_hash(**{**base_kwargs, "slim_layer": False, "strip_binaries": False, "exclude_patterns": ["b"]})
    assert no_slim_a == no_slim_b


def test_cache_hash_is_engine_agnostic(tmp_requirements_file: Path) -> None:
    app = cdk.App()
    stack = Stack(app, "EngineAgnostic")
    b_uv = LambdaDepsBuilder(
        stack,
        "UvDeps",
        requirements_txt_file=tmp_requirements_file,
        build_engine="uv",
    )
    b_pip = LambdaDepsBuilder(
        stack,
        "PipDeps",
        requirements_txt_file=tmp_requirements_file,
        build_engine="pip",
    )
    assert b_uv.cache_hash == b_pip.cache_hash
    assert b_uv.cache_key == b_pip.cache_key


def test_standalone_cache_bucket_is_reused_zero_copy(tmp_requirements_file: Path) -> None:
    captured: dict = {}

    def factory(stack: Stack) -> None:
        shared_cache = s3.Bucket(stack, "GlobalCache")
        b = LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_requirements_file,
            cache_bucket=shared_cache,
        )
        b.as_layer_version(stack, "Layer")
        captured["builder"] = b

    template = _synth_stack(factory)
    b = captured["builder"]

    # Zero extra per-stack bucket created
    template.resource_count_is("AWS::S3::Bucket", 1)
    assert b.deps_bucket is b.cache_bucket
    assert b.deps_key == b.cache_key

    # Grant put and read (for head_object -> 404 on miss)
    template.has_resource_properties(
        "AWS::IAM::Policy",
        Match.object_like(
            {
                "PolicyDocument": Match.object_like(
                    {
                        "Statement": Match.array_with(
                            [
                                Match.object_like(
                                    {
                                        "Action": Match.array_with(["s3:PutObject"]),
                                        "Effect": "Allow",
                                    }
                                ),
                                Match.object_like(
                                    {
                                        "Action": Match.array_with(["s3:GetObject*"]),
                                        "Effect": "Allow",
                                    }
                                ),
                            ]
                        )
                    }
                )
            }
        ),
    )


def test_cache_bucket_paired_with_deps_bucket_grants_both(
    tmp_requirements_file: Path,
) -> None:
    captured: dict = {}

    def factory(stack: Stack) -> None:
        cache_bkt = s3.Bucket(stack, "GlobalCache")
        deps_bkt = s3.Bucket(stack, "StackDeps")
        b = LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_requirements_file,
            deps_bucket=deps_bkt,
            cache_bucket=cache_bkt,
            output_key="custom/layer.zip",
        )
        captured["builder"] = b

    template = _synth_stack(factory)
    b = captured["builder"]

    template.resource_count_is("AWS::S3::Bucket", 2)
    assert b.deps_bucket is not b.cache_bucket
    assert b.deps_key == "custom/layer.zip"
    assert b.cache_key is not None and b.cache_key.startswith("cache/")

    template.has_resource_properties(
        "AWS::Lambda::Function",
        Match.object_like(
            {
                "Environment": {
                    "Variables": Match.object_like(
                        {
                            "OBJECT_KEY": "custom/layer.zip",
                            "CACHE_OBJECT_KEY": b.cache_key,
                            "ENABLE_CACHE": "1",
                        }
                    )
                }
            }
        ),
    )


def test_cache_key_prefix_normalization_and_force_rebuild(
    tmp_requirements_file: Path,
) -> None:
    def factory(stack: Stack) -> None:
        b1 = LambdaDepsBuilder(
            stack,
            "NoSlash",
            requirements_txt_file=tmp_requirements_file,
            cache_key_prefix="/shared/layers",
            force_rebuild=True,
        )
        b2 = LambdaDepsBuilder(
            stack,
            "EmptyPrefix",
            requirements_txt_file=tmp_requirements_file,
            cache_key_prefix="",
        )
        assert b1.cache_key is not None and b1.cache_key.startswith("shared/layers/python3.12-")
        assert b2.cache_key is not None and b2.cache_key.startswith("python3.12-")
        assert b1.force_rebuild is True
        assert b2.force_rebuild is False

    template = _synth_stack(factory)
    template.has_resource_properties(
        "AWS::Lambda::Function",
        Match.object_like(
            {
                "Environment": {
                    "Variables": Match.object_like({"FORCE_REBUILD": "1"})
                }
            }
        ),
    )


def test_cache_bucket_with_enable_cache_false_raises(
    tmp_requirements_file: Path,
) -> None:
    app = cdk.App()
    stack = Stack(app, "InvalidCache")
    bucket = s3.Bucket(stack, "Cache")
    with pytest.raises(ValueError, match="cache_bucket cannot be specified"):
        LambdaDepsBuilder(
            stack,
            "Deps",
            requirements_txt_file=tmp_requirements_file,
            enable_cache=False,
            cache_bucket=bucket,
        )


def test_synth_from_pyproject_toml_and_cache_stability(tmp_path: Path) -> None:
    pyp1 = tmp_path / "p1.toml"
    pyp1.write_text(
        """
[project]
name = "svc"
version = "0.1.0"
dependencies = ["requests>=2.32.3"]

[project.optional-dependencies]
s3 = ["boto3>=1.34"]

[dependency-groups]
dev = ["pytest>=8.0"]

[tool.ruff]
line-length = 88
""",
        encoding="utf-8",
    )
    pyp2 = tmp_path / "p2.toml"
    pyp2.write_text(
        """
[project]
name = "svc"
version = "0.2.0"
dependencies = ["requests>=2.32.3"]

[project.optional-dependencies]
s3 = ["boto3>=1.34"]

[dependency-groups]
dev = ["pytest>=8.0"]

[tool.ruff]
line-length = 120
""",
        encoding="utf-8",
    )

    app = cdk.App()
    s1 = Stack(app, "S1")
    b1 = LambdaDepsBuilder(s1, "Deps", pyproject_file=pyp1)
    b1.as_layer_version(s1, "Layer")

    s2 = Stack(app, "S2")
    b2 = LambdaDepsBuilder(s2, "Deps", pyproject_file=pyp2)

    s3_stack = Stack(app, "S3Stack")
    b3 = LambdaDepsBuilder(
        s3_stack, "Deps", pyproject_file=pyp1, extras=["s3"], dependency_groups=["dev"]
    )

    assert b1.dependency_source == "pyproject.toml"
    assert b1.resolved_requirements == "requests>=2.32.3\n"
    assert b1.cache_hash == b2.cache_hash
    assert b1.cache_key == b2.cache_key
    assert b3.cache_hash != b1.cache_hash
    assert "boto3>=1.34" in b3.resolved_requirements
    assert "pytest>=8.0" in b3.resolved_requirements

    template = Template.from_stack(s1)
    template.has_resource_properties(
        "AWS::Lambda::LayerVersion",
        Match.object_like({"CompatibleRuntimes": ["python3.12"]}),
    )


def test_synth_from_poetry_lock_and_uv_lock_stages_requirements(tmp_path: Path) -> None:
    from lambda_deps_builder.construct import _stage_handler_asset
    from lambda_deps_builder.requirements_resolver import resolve_requirements

    poetry_lock = tmp_path / "poetry.lock"
    poetry_lock.write_text(
        """
[[package]]
name = "requests"
version = "2.32.3"
groups = ["main"]
optional = false

[metadata]
lock-version = "2.0"
content-hash = "abc"
""",
        encoding="utf-8",
    )

    uv_lock = tmp_path / "uv.lock"
    uv_lock.write_text(
        """
version = 1
requires-python = ">=3.12"

[[package]]
name = "app"
version = "0.1.0"
source = { virtual = "." }
dependencies = [{ name = "requests" }]

[[package]]
name = "requests"
version = "2.32.3"
source = { registry = "https://pypi.org/simple" }
""",
        encoding="utf-8",
    )

    app = cdk.App()
    stack = Stack(app, "LockStack")
    b_poetry = LambdaDepsBuilder(stack, "PoetryDeps", lockfile=poetry_lock)
    b_uv = LambdaDepsBuilder(stack, "UvDeps", lockfile=uv_lock)

    assert b_poetry.dependency_source == "poetry.lock"
    assert b_uv.dependency_source == "uv.lock"
    assert b_poetry.resolved_requirements == "requests==2.32.3\n"
    assert b_uv.resolved_requirements == "requests==2.32.3\n"
    assert b_poetry.cache_hash == b_uv.cache_hash

    resolved = resolve_requirements(lockfile=uv_lock)
    staged_dir = Path(_stage_handler_asset(resolved.content.encode("utf-8")))
    assert (staged_dir / "requirements.txt").read_text(encoding="utf-8") == "requests==2.32.3\n"
    assert (staged_dir / "package_auth.py").is_file()


def test_codeartifact_literal_arn_grants_least_privilege_iam(
    tmp_requirements_file: Path,
) -> None:
    repo_arn = "arn:aws:codeartifact:us-east-1:123456789012:repository/my-org/pypi-internal"

    def factory(stack: Stack) -> None:
        LambdaDepsBuilder(
            stack,
            "CADeps",
            requirements_txt_file=tmp_requirements_file,
            codeartifact_repository_arn=repo_arn,
        )

    template = _synth_stack(factory)

    template.has_resource_properties(
        "AWS::Lambda::Function",
        Match.object_like(
            {
                "Environment": {
                    "Variables": Match.object_like(
                        {
                            "CODEARTIFACT_REPOSITORY_ARN": repo_arn,
                            "CODEARTIFACT_AS_EXTRA_INDEX": "0",
                        }
                    )
                }
            }
        ),
    )

    statements = []
    for policy in template.find_resources("AWS::IAM::Policy").values():
        statements.extend(policy["Properties"]["PolicyDocument"]["Statement"])

    assert any(
        s.get("Action") == "codeartifact:GetAuthorizationToken"
        and s.get("Resource") == "arn:aws:codeartifact:us-east-1:123456789012:domain/my-org"
        for s in statements
    )
    assert any(
        s.get("Action") == ["codeartifact:GetRepositoryEndpoint", "codeartifact:ReadFromRepository"]
        and s.get("Resource") == repo_arn
        for s in statements
    )
    assert any(
        s.get("Action") == "sts:GetServiceBearerToken"
        and s.get("Resource") == "*"
        and s.get("Condition") == {"StringEquals": {"sts:AWSServiceName": "codeartifact.amazonaws.com"}}
        for s in statements
    )


def test_codeartifact_token_arn_synthesizes_domain_arn_intrinsic(
    tmp_requirements_file: Path,
) -> None:
    from aws_cdk import aws_codeartifact as codeartifact

    def factory(stack: Stack) -> None:
        domain = codeartifact.CfnDomain(stack, "Domain", domain_name="test-domain")
        repo = codeartifact.CfnRepository(
            stack, "Repo", domain_name=domain.domain_name, repository_name="test-repo"
        )
        LambdaDepsBuilder(
            stack,
            "CATokenDeps",
            requirements_txt_file=tmp_requirements_file,
            codeartifact_repository_arn=repo.attr_arn,
        )

    template = _synth_stack(factory)
    statements = []
    for policy in template.find_resources("AWS::IAM::Policy").values():
        statements.extend(policy["Properties"]["PolicyDocument"]["Statement"])

    assert any(
        s.get("Action") == "codeartifact:GetAuthorizationToken"
        and isinstance(s.get("Resource"), dict)
        for s in statements
    )


def test_private_index_secret_and_wheelhouse_and_vpc_synth(
    tmp_requirements_file: Path,
) -> None:
    from aws_cdk import aws_ec2 as ec2
    from aws_cdk import aws_secretsmanager as secretsmanager

    def factory(stack: Stack) -> None:
        vpc = ec2.Vpc(stack, "Vpc", max_azs=2)
        secret = secretsmanager.Secret(stack, "PyPiSecret")
        wh_bucket = s3.Bucket(stack, "Wheelhouse")
        LambdaDepsBuilder(
            stack,
            "EnterpriseDeps",
            requirements_txt_file=tmp_requirements_file,
            private_index_url="https://artifactory.internal/simple",
            private_index_secret=secret,
            extra_index_urls=["https://extra.internal/simple"],
            wheelhouse_bucket=wh_bucket,
            wheelhouse_prefix="wheels/py312",
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
        )

    template = _synth_stack(factory)

    template.has_resource_properties(
        "AWS::Lambda::Function",
        Match.object_like(
            {
                "VpcConfig": Match.object_like(
                    {
                        "SecurityGroupIds": Match.any_value(),
                        "SubnetIds": Match.any_value(),
                    }
                ),
                "Environment": {
                    "Variables": Match.object_like(
                        {
                            "PRIVATE_INDEX_URL": "https://artifactory.internal/simple",
                            "WHEELHOUSE_PREFIX": "wheels/py312/",
                        }
                    )
                },
            }
        ),
    )


def test_enterprise_parameter_validations_and_cache_hash(
    tmp_requirements_file: Path,
) -> None:
    from aws_cdk import aws_ec2 as ec2
    from aws_cdk import aws_secretsmanager as secretsmanager

    app = cdk.App()
    stack = Stack(app, "ValidationStack")
    wh_bucket = s3.Bucket(stack, "WH")
    secret = secretsmanager.Secret(stack, "Sec")

    with pytest.raises(ValueError, match="embedded credentials"):
        LambdaDepsBuilder(
            stack,
            "BadCreds",
            requirements_txt_file=tmp_requirements_file,
            private_index_url="https://user:pass@artifactory.internal/simple",
        )

    with pytest.raises(ValueError, match="no_index=True requires wheelhouse_bucket"):
        LambdaDepsBuilder(
            stack,
            "BadNoIndex",
            requirements_txt_file=tmp_requirements_file,
            no_index=True,
        )

    with pytest.raises(ValueError, match="cannot be combined"):
        LambdaDepsBuilder(
            stack,
            "BadNoIndexWithUrl",
            requirements_txt_file=tmp_requirements_file,
            wheelhouse_bucket=wh_bucket,
            no_index=True,
            private_index_url="https://artifactory.internal/simple",
        )

    with pytest.raises(ValueError, match="private_index_secret requires private_index_url"):
        LambdaDepsBuilder(
            stack,
            "BadSecret",
            requirements_txt_file=tmp_requirements_file,
            private_index_secret=secret,
        )

    with pytest.raises(ValueError, match="cannot both be the primary index"):
        LambdaDepsBuilder(
            stack,
            "BadDualPrimary",
            requirements_txt_file=tmp_requirements_file,
            codeartifact_repository_arn="arn:aws:codeartifact:us-east-1:123456789012:repository/d/r",
            private_index_url="https://artifactory.internal/simple",
        )

    with pytest.raises(ValueError, match="require vpc"):
        LambdaDepsBuilder(
            stack,
            "BadVpc",
            requirements_txt_file=tmp_requirements_file,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
        )

    base_hash = compute_cache_hash(
        requirements_content=b"requests==2.32.3\n",
        target_runtime="python3.12",
        target_architecture="x86_64",
        slim_layer=True,
        strip_binaries=True,
        prune_tests=True,
        prune_dist_info=False,
        exclude_patterns=[],
    )
    ca_hash = compute_cache_hash(
        requirements_content=b"requests==2.32.3\n",
        target_runtime="python3.12",
        target_architecture="x86_64",
        slim_layer=True,
        strip_binaries=True,
        prune_tests=True,
        prune_dist_info=False,
        exclude_patterns=[],
        codeartifact_repository_arn="arn:aws:codeartifact:us-east-1:123456789012:repository/d/r",
    )
    assert base_hash != ca_hash


def test_synth_rejects_missing_or_multiple_dependency_sources(tmp_requirements_file: Path) -> None:
    app = cdk.App()
    stack = Stack(app, "BadArgs")
    with pytest.raises(ValueError, match="Exactly one"):
        LambdaDepsBuilder(stack, "NoneProvided")
    with pytest.raises(ValueError, match="Exactly one"):
        LambdaDepsBuilder(
            stack,
            "BothProvided",
            requirements_txt_file=tmp_requirements_file,
            pyproject_file=tmp_requirements_file,
        )


def _iter_resource_entries(resource):
    if resource is None:
        return
    if isinstance(resource, list):
        for r in resource:
            yield r
    else:
        yield resource


def _extract_object_key(resource_entry):
    """Pull the trailing object key out of a CFN-intrinsic ARN expression like:
    {"Fn::Join": ["", [{"Fn::GetAtt": [...]}, "/deps-X86_64.zip"]]}."""
    if not isinstance(resource_entry, dict):
        return None
    join = resource_entry.get("Fn::Join")
    if not join or len(join) != 2:
        return None
    parts = join[1]
    for part in parts:
        if isinstance(part, str) and part.startswith("/"):
            return part.lstrip("/")
    return None
