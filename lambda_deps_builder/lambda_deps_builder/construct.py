import atexit
import hashlib
import json
import re
import shutil
import tempfile
from pathlib import Path
from typing import Optional, List, Literal, Union
from urllib.parse import urlsplit

from aws_cdk import (
    Arn,
    ArnComponents,
    ArnFormat,
    CfnOutput,
    Duration,
    Fn,
    RemovalPolicy,
    Size,
    Token,
)
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import triggers
from constructs import Construct

from lambda_deps_builder.requirements_resolver import resolve_requirements

_HANDLER_SOURCE_DIR = Path(__file__).parent / "builder_handler"
_CACHE_SCHEMA_VERSION = "v1"
_CACHE_HASH_KEY_LEN = 16
_CODEARTIFACT_REPO_ARN_RE = re.compile(
    r"^arn:(aws[a-z-]*):codeartifact:([a-z0-9-]+):(\d{12}):repository/([^/]+)/([^/]+)$"
)


def _derive_codeartifact_domain_arn(repo_arn: str) -> str:
    """
    Derive the CodeArtifact domain ARN from a repository ARN.

    Supports both literal ARNs (validated strictly) and unresolved CDK Tokens
    (e.g. ``CfnRepository.attr_arn``) using CloudFormation intrinsics.
    """
    if Token.is_unresolved(repo_arn):
        parts = Arn.split(repo_arn, ArnFormat.SLASH_RESOURCE_NAME)
        domain = Fn.select(0, Fn.split("/", parts.resource_name or ""))
        return Arn.format(
            ArnComponents(
                partition=parts.partition,
                service="codeartifact",
                region=parts.region,
                account=parts.account,
                resource="domain",
                resource_name=domain,
            )
        )

    match = _CODEARTIFACT_REPO_ARN_RE.match(repo_arn.strip())
    if not match:
        raise ValueError(
            "Invalid codeartifact_repository_arn "
            f"'{repo_arn}'. Expected format: "
            "arn:<partition>:codeartifact:<region>:<account>:repository/<domain>/<repository>"
        )
    partition, region, account, domain, _repository = match.groups()
    return f"arn:{partition}:codeartifact:{region}:{account}:domain/{domain}"


def _validate_index_url(url: str, param_name: str) -> None:
    """Validate that an index URL uses http/https and has no embedded credentials."""
    if Token.is_unresolved(url):
        return
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(
            f"{param_name} must be a valid http(s) URL, got '{url}'"
        )
    if parts.username is not None or parts.password is not None:
        raise ValueError(
            f"{param_name} must not contain embedded credentials; "
            "use private_index_secret (AWS Secrets Manager) instead"
        )


def _hash_safe_str(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    if Token.is_unresolved(value):
        return "<token>"
    return value


def compute_cache_hash(
    *,
    requirements_content: bytes,
    target_runtime: str,
    target_architecture: str,
    slim_layer: bool,
    strip_binaries: bool,
    prune_tests: bool,
    prune_dist_info: bool,
    exclude_patterns: List[str],
    strip_binary_content: Optional[bytes] = None,
    codeartifact_repository_arn: Optional[str] = None,
    codeartifact_as_extra_index: bool = False,
    private_index_url: Optional[str] = None,
    extra_index_urls: Optional[List[str]] = None,
    wheelhouse_bucket_name: Optional[str] = None,
    wheelhouse_prefix: str = "",
    no_index: bool = False,
) -> str:
    """
    Compute a deterministic SHA-256 cache key for a Lambda dependency layer build.

    Normalizes line endings in `requirements_content` so Windows (CRLF) and Linux (LF)
    developer machines produce identical hashes. Engine-agnostic (`uv` vs `pip`).
    """
    normalized_req = requirements_content.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    payload: dict = {
        "schema": _CACHE_SCHEMA_VERSION,
        "requirements_sha256": hashlib.sha256(normalized_req).hexdigest(),
        "runtime": target_runtime,
        "architecture": target_architecture,
        "slim_layer": slim_layer,
        "strip_binaries": strip_binaries if slim_layer else False,
        "prune_tests": prune_tests if slim_layer else False,
        "prune_dist_info": prune_dist_info if slim_layer else False,
        "exclude_patterns": sorted(exclude_patterns) if slim_layer else [],
        "strip_binary_sha256": (
            hashlib.sha256(strip_binary_content).hexdigest()
            if (slim_layer and strip_binaries and strip_binary_content is not None)
            else None
        ),
    }
    if codeartifact_repository_arn is not None:
        payload["codeartifact_repository_arn"] = _hash_safe_str(codeartifact_repository_arn)
    if codeartifact_as_extra_index:
        payload["codeartifact_as_extra_index"] = True
    if private_index_url is not None:
        payload["private_index_url"] = _hash_safe_str(private_index_url)
    if extra_index_urls:
        payload["extra_index_urls"] = [_hash_safe_str(u) for u in extra_index_urls]
    if wheelhouse_bucket_name is not None:
        payload["wheelhouse_bucket_name"] = _hash_safe_str(wheelhouse_bucket_name)
    if wheelhouse_prefix:
        payload["wheelhouse_prefix"] = _normalize_cache_key_prefix(wheelhouse_prefix)
    if no_index:
        payload["no_index"] = True
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _normalize_cache_key_prefix(prefix: str) -> str:
    cleaned = prefix.lstrip("/")
    if cleaned and not cleaned.endswith("/"):
        cleaned += "/"
    return cleaned


class LambdaDepsBuilder(Construct):
    """
    Builds Python Lambda dependencies inside an AWS Lambda matching the target runtime
    and architecture, uploads the resulting layer-shaped zip to S3, and exposes it as
    `aws_lambda.Code` / `aws_lambda.LayerVersion` for use in the same stack — no local
    Docker required.

    :param scope: parent construct.
    :param construct_id: construct id.
    :param requirements_txt_file: path on the developer machine to a requirements.txt
        whose dependencies should be installed inside Lambda. Mutually exclusive with
        ``pyproject_file`` and ``lockfile``.
    :param pyproject_file: path on the developer machine to a ``pyproject.toml``
        (PEP 621, PEP 735, or Poetry). Resolved to canonical requirements at CDK synth time.
        Mutually exclusive with ``requirements_txt_file`` and ``lockfile``.
    :param lockfile: path on the developer machine to a ``poetry.lock`` or ``uv.lock``
        file. Resolved to pinned requirements at CDK synth time. Mutually exclusive
        with ``requirements_txt_file`` and ``pyproject_file``.
    :param dependency_groups: optional list of dependency groups (e.g. ``["dev"]``) to
        include when resolving ``pyproject_file`` or ``lockfile``. Defaults to main
        dependencies only.
    :param extras: optional list of optional dependency extras (e.g. ``["s3", "crypto"]``)
        to include when resolving ``pyproject_file`` or ``lockfile``.
    :param target_runtime: the Lambda runtime to build for. Pip resolves wheels matching
        this runtime's Python version.
    :param target_architecture: the Lambda architecture to build for. The build runs on
        a Lambda of this architecture so pip selects matching wheels (x86_64 vs arm64).
    :param deps_bucket: optional pre-existing bucket to upload into. A bucket is
        auto-created when omitted. NOTE: a caller-supplied bucket without
        ``auto_delete_objects=True`` will fail to destroy because the trigger leaves
        the zip behind; ensure the bucket can be emptied.
    :param output_key: S3 key for the produced zip. Defaults to
        ``deps-{ARCH}-{construct_id}.zip`` so sibling builders sharing a bucket never
        collide regardless of architecture or requirements.
    :param build_timeout: timeout for the build Lambda. Increase for large requirement
        sets that take long to install.
    :param build_memory_mb: memory for the build Lambda.
    :param ephemeral_storage_gib: size of `/tmp` inside the build Lambda. Lambda's
        default is 0.5 GiB; raise for large dep trees.
    :param build_engine: package installation engine to run inside Lambda ("uv" or "pip").
        Defaults to "uv" for 10x faster builds.
    :param uv_package_spec: package specification used to install uv when not bundled or
        cached (e.g. "uv", "uv>=0.5"). Defaults to "uv".
    :param uv_binary_path: optional local path to a pre-compiled Linux uv binary. When
        provided, the binary is bundled directly into the Lambda asset, skipping runtime
        installation.
    :param fallback_to_pip: whether to fall back to standard pip install if uv installation
        or execution fails inside Lambda. Defaults to True.
    :param generate_size_report: whether to analyze installed package sizes inside Lambda
        and upload a self-contained interactive HTML treemap report to S3. Defaults to True.
    :param report_output_key: S3 key for the HTML treemap report. Defaults to
        ``layer-analysis-{ARCH}-{construct_id}.html``.
    :param emit_report_cfn_output: whether to emit a CloudFormation Output containing the
        S3 URI of the generated HTML treemap report. Defaults to True.
    :param slim_layer: whether to automatically prune non-runtime bloat (bytecode caches,
        tests, docs, stubs) before zipping. Defaults to True.
    :param strip_binaries: whether to run ``strip --strip-unneeded`` on ``.so`` shared
        libraries when a ``strip`` binary is available. Defaults to True.
    :param strip_binary_path: optional local path to a Linux ``strip`` binary to bundle
        into the Lambda asset at ``bin/strip``.
    :param prune_tests: whether to remove ``tests/`` and ``test/`` directories during
        slimming (preserves ``testing/``). Defaults to True.
    :param prune_dist_info: whether to remove ``*.dist-info`` and ``*.egg-info``
        metadata directories during slimming. Defaults to False to preserve
        ``importlib.metadata``.
    :param exclude_patterns: optional list of glob patterns (matched against relative
        POSIX paths or basenames) to remove during slimming.
    :param enable_cache: whether to enable content-addressed S3 build caching. When True,
        identical builds (requirements + runtime + architecture + slimming config) skip
        installation and return in <100 ms via S3 ``head_object``. Defaults to True.
    :param cache_bucket: optional persistent S3 bucket used to store and look up cached
        layer zips. When provided without ``deps_bucket``, the ``LayerVersion`` is served
        directly from ``cache_bucket`` (zero-copy). When paired with ``deps_bucket``,
        cache hits use server-side S3 ``copy_object``.
    :param cache_key_prefix: S3 key prefix for content-addressed cache artifacts.
        Defaults to ``"cache/"``.
    :param force_rebuild: when True, bypasses the S3 cache lookup and forces a fresh
        build, overwriting the cached artifact. Defaults to False.
    :param codeartifact_repository_arn: optional AWS CodeArtifact repository ARN
        (``arn:<partition>:codeartifact:<region>:<account>:repository/<domain>/<repo>``).
        Automatically grants least-privilege IAM permissions and authenticates pip/uv
        inside Lambda using a short-lived CodeArtifact token.
    :param codeartifact_as_extra_index: when True, configures CodeArtifact as an
        ``--extra-index-url`` instead of the primary ``--index-url``. Defaults to False.
    :param private_index_url: optional custom PEP 503 PyPI simple index URL (e.g.
        Artifactory, Nexus, devpi). Must not contain embedded credentials.
    :param private_index_secret: optional AWS Secrets Manager secret containing
        credentials for ``private_index_url`` (fetched in-memory at deploy time).
    :param extra_index_urls: optional list of additional PEP 503 index URLs.
    :param wheelhouse_bucket: optional S3 bucket containing pre-built ``*.whl`` files.
        Downloaded to ``/tmp/wheelhouse`` and passed via ``--find-links``.
    :param wheelhouse_prefix: optional S3 key prefix within ``wheelhouse_bucket``.
    :param no_index: when True, passes ``--no-index`` so dependencies resolve strictly
        from ``wheelhouse_bucket`` (air-gapped build). Defaults to False.
    :param vpc: optional VPC in which to run the builder trigger Lambda (e.g. to reach
        private in-VPC package registries or VPC endpoints).
    :param vpc_subnets: optional subnet selection when ``vpc`` is specified.
    :param security_groups: optional security groups when ``vpc`` is specified.
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        requirements_txt_file: Optional[Path] = None,
        pyproject_file: Optional[Path] = None,
        lockfile: Optional[Path] = None,
        dependency_groups: Optional[List[str]] = None,
        extras: Optional[List[str]] = None,
        target_runtime: lambda_.Runtime = lambda_.Runtime.PYTHON_3_12,
        target_architecture: lambda_.Architecture = lambda_.Architecture.X86_64,
        deps_bucket: Optional[s3.IBucket] = None,
        output_key: Optional[str] = None,
        build_timeout: Duration = Duration.minutes(5),
        build_memory_mb: int = 1024,
        ephemeral_storage_gib: int = 4,
        build_engine: Literal["uv", "pip"] = "uv",
        uv_package_spec: str = "uv",
        uv_binary_path: Optional[Path] = None,
        fallback_to_pip: bool = True,
        generate_size_report: bool = True,
        report_output_key: Optional[str] = None,
        emit_report_cfn_output: bool = True,
        slim_layer: bool = True,
        strip_binaries: bool = True,
        strip_binary_path: Optional[Path] = None,
        prune_tests: bool = True,
        prune_dist_info: bool = False,
        exclude_patterns: Optional[List[str]] = None,
        enable_cache: bool = True,
        cache_bucket: Optional[s3.IBucket] = None,
        cache_key_prefix: str = "cache/",
        force_rebuild: bool = False,
        codeartifact_repository_arn: Optional[str] = None,
        codeartifact_as_extra_index: bool = False,
        private_index_url: Optional[str] = None,
        private_index_secret: Optional[secretsmanager.ISecret] = None,
        extra_index_urls: Optional[List[str]] = None,
        wheelhouse_bucket: Optional[s3.IBucket] = None,
        wheelhouse_prefix: str = "",
        no_index: bool = False,
        vpc: Optional[ec2.IVpc] = None,
        vpc_subnets: Optional[ec2.SubnetSelection] = None,
        security_groups: Optional[List[ec2.ISecurityGroup]] = None,
    ) -> None:
        super().__init__(scope, construct_id)

        resolved = resolve_requirements(
            requirements_txt_file=requirements_txt_file,
            pyproject_file=pyproject_file,
            lockfile=lockfile,
            dependency_groups=dependency_groups,
            extras=extras,
        )
        self._dependency_source = resolved.source_type
        self._resolved_requirements = resolved.content
        resolved_bytes = resolved.content.encode("utf-8")

        if build_engine not in ("uv", "pip"):
            raise ValueError(f"build_engine must be 'uv' or 'pip', got '{build_engine}'")

        if uv_binary_path is not None and not uv_binary_path.is_file():
            raise FileNotFoundError(
                f"uv_binary_path does not exist: {uv_binary_path}"
            )

        if strip_binary_path is not None and not strip_binary_path.is_file():
            raise FileNotFoundError(
                f"strip_binary_path does not exist: {strip_binary_path}"
            )

        if cache_bucket is not None and not enable_cache:
            raise ValueError(
                "cache_bucket cannot be specified when enable_cache=False"
            )

        if codeartifact_as_extra_index and codeartifact_repository_arn is None:
            raise ValueError(
                "codeartifact_as_extra_index=True requires codeartifact_repository_arn"
            )

        if (
            codeartifact_repository_arn is not None
            and not codeartifact_as_extra_index
            and private_index_url is not None
        ):
            raise ValueError(
                "codeartifact_repository_arn and private_index_url cannot both be the "
                "primary index; set codeartifact_as_extra_index=True or pass secondary "
                "indexes via extra_index_urls"
            )

        if private_index_secret is not None and private_index_url is None:
            raise ValueError(
                "private_index_secret requires private_index_url"
            )

        if wheelhouse_prefix and wheelhouse_bucket is None:
            raise ValueError(
                "wheelhouse_prefix requires wheelhouse_bucket"
            )

        if no_index and wheelhouse_bucket is None:
            raise ValueError(
                "no_index=True requires wheelhouse_bucket"
            )

        if no_index and (
            codeartifact_repository_arn is not None
            or private_index_url is not None
            or bool(extra_index_urls)
        ):
            raise ValueError(
                "no_index=True cannot be combined with codeartifact_repository_arn, "
                "private_index_url, or extra_index_urls"
            )

        if (vpc_subnets is not None or security_groups is not None) and vpc is None:
            raise ValueError(
                "vpc_subnets and security_groups require vpc to be specified"
            )

        if private_index_url is not None:
            _validate_index_url(private_index_url, "private_index_url")

        resolved_extra_index_urls = list(extra_index_urls) if extra_index_urls is not None else []
        for idx, extra_url in enumerate(resolved_extra_index_urls):
            _validate_index_url(extra_url, f"extra_index_urls[{idx}]")

        codeartifact_domain_arn: Optional[str] = None
        if codeartifact_repository_arn is not None:
            codeartifact_domain_arn = _derive_codeartifact_domain_arn(
                codeartifact_repository_arn
            )

        norm_wheelhouse_prefix = (
            _normalize_cache_key_prefix(wheelhouse_prefix) if wheelhouse_prefix else ""
        )

        self._target_architecture = target_architecture
        self._target_runtime = target_runtime
        self._build_engine = build_engine
        self._uv_package_spec = uv_package_spec
        self._fallback_to_pip = fallback_to_pip
        self._generate_size_report = generate_size_report
        self._slim_layer = slim_layer
        self._strip_binaries = strip_binaries
        self._prune_tests = prune_tests
        self._prune_dist_info = prune_dist_info
        self._exclude_patterns = (
            list(exclude_patterns) if exclude_patterns is not None else []
        )
        self._enable_cache = enable_cache
        self._force_rebuild = force_rebuild
        self._codeartifact_repository_arn = codeartifact_repository_arn
        self._codeartifact_as_extra_index = codeartifact_as_extra_index
        self._private_index_url = private_index_url
        self._extra_index_urls = resolved_extra_index_urls
        self._wheelhouse_bucket = wheelhouse_bucket
        self._wheelhouse_prefix = norm_wheelhouse_prefix
        self._no_index = no_index

        self._cache_hash = compute_cache_hash(
            requirements_content=resolved_bytes,
            target_runtime=target_runtime.name,
            target_architecture=target_architecture.name,
            slim_layer=slim_layer,
            strip_binaries=strip_binaries,
            prune_tests=prune_tests,
            prune_dist_info=prune_dist_info,
            exclude_patterns=self._exclude_patterns,
            strip_binary_content=(
                strip_binary_path.read_bytes()
                if strip_binary_path is not None
                else None
            ),
            codeartifact_repository_arn=codeartifact_repository_arn,
            codeartifact_as_extra_index=codeartifact_as_extra_index,
            private_index_url=private_index_url,
            extra_index_urls=resolved_extra_index_urls or None,
            wheelhouse_bucket_name=(
                wheelhouse_bucket.bucket_name if wheelhouse_bucket is not None else None
            ),
            wheelhouse_prefix=norm_wheelhouse_prefix,
            no_index=no_index,
        )
        short_hash = self._cache_hash[:_CACHE_HASH_KEY_LEN]
        norm_prefix = _normalize_cache_key_prefix(cache_key_prefix)
        content_zip_key = (
            f"{norm_prefix}{target_runtime.name}-{target_architecture.name}-{short_hash}.zip"
        )
        content_report_key = (
            f"{norm_prefix}{target_runtime.name}-{target_architecture.name}-{short_hash}.html"
        )

        self._deps_key = (
            output_key
            if output_key is not None
            else (
                content_zip_key
                if enable_cache
                else f"deps-{target_architecture.name}-{construct_id}.zip"
            )
        )
        self._report_key: Optional[str] = (
            (
                report_output_key
                if report_output_key is not None
                else (
                    content_report_key
                    if enable_cache
                    else f"layer-analysis-{target_architecture.name}-{construct_id}.html"
                )
            )
            if generate_size_report
            else None
        )
        self._cache_key: Optional[str] = content_zip_key if enable_cache else None
        self._cache_report_key: Optional[str] = (
            content_report_key if (enable_cache and generate_size_report) else None
        )

        if deps_bucket is None and cache_bucket is not None:
            deps_bucket = cache_bucket
        elif deps_bucket is None:
            deps_bucket = s3.Bucket(
                self,
                "DepsBucket",
                auto_delete_objects=True,
                removal_policy=RemovalPolicy.DESTROY,
                block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
                enforce_ssl=True,
            )
        self._deps_bucket = deps_bucket
        self._cache_bucket: Optional[s3.IBucket] = (
            (cache_bucket if cache_bucket is not None else deps_bucket)
            if enable_cache
            else None
        )

        staged_asset_dir = _stage_handler_asset(
            resolved_bytes,
            uv_binary_path=uv_binary_path,
            strip_binary_path=strip_binary_path,
        )

        trigger_env = {
            "BUCKET_NAME": deps_bucket.bucket_name,
            "OBJECT_KEY": self._deps_key,
            "BUILD_ENGINE": self._build_engine,
            "UV_PACKAGE_SPEC": self._uv_package_spec,
            "FALLBACK_TO_PIP": "1" if self._fallback_to_pip else "0",
            "GENERATE_SIZE_REPORT": "1" if self._generate_size_report else "0",
            "TARGET_RUNTIME": target_runtime.name,
            "TARGET_ARCHITECTURE": target_architecture.name,
            "SLIM_LAYER": "1" if self._slim_layer else "0",
            "STRIP_BINARIES": "1" if self._strip_binaries else "0",
            "PRUNE_TESTS": "1" if self._prune_tests else "0",
            "PRUNE_DIST_INFO": "1" if self._prune_dist_info else "0",
            "EXCLUDE_PATTERNS": json.dumps(self._exclude_patterns),
            "ENABLE_CACHE": "1" if self._enable_cache else "0",
            "FORCE_REBUILD": "1" if self._force_rebuild else "0",
            "CACHE_HASH": self._cache_hash,
        }
        if self._report_key is not None:
            trigger_env["REPORT_OBJECT_KEY"] = self._report_key
        if (
            self._enable_cache
            and self._cache_bucket is not None
            and self._cache_key is not None
        ):
            trigger_env["CACHE_BUCKET_NAME"] = self._cache_bucket.bucket_name
            trigger_env["CACHE_OBJECT_KEY"] = self._cache_key
            if self._cache_report_key is not None:
                trigger_env["CACHE_REPORT_OBJECT_KEY"] = self._cache_report_key

        if codeartifact_repository_arn is not None:
            trigger_env["CODEARTIFACT_REPOSITORY_ARN"] = codeartifact_repository_arn
            trigger_env["CODEARTIFACT_AS_EXTRA_INDEX"] = (
                "1" if codeartifact_as_extra_index else "0"
            )
        if private_index_url is not None:
            trigger_env["PRIVATE_INDEX_URL"] = private_index_url
        if private_index_secret is not None:
            trigger_env["PRIVATE_INDEX_SECRET_ARN"] = private_index_secret.secret_arn
        if resolved_extra_index_urls:
            trigger_env["EXTRA_INDEX_URLS"] = json.dumps(resolved_extra_index_urls)
        if wheelhouse_bucket is not None:
            trigger_env["WHEELHOUSE_BUCKET"] = wheelhouse_bucket.bucket_name
            trigger_env["WHEELHOUSE_PREFIX"] = norm_wheelhouse_prefix
        if no_index:
            trigger_env["NO_INDEX"] = "1"

        trigger_kwargs: dict = {
            "runtime": target_runtime,
            "architecture": target_architecture,
            "handler": "handler.handler",
            "code": lambda_.Code.from_asset(staged_asset_dir),
            "timeout": build_timeout,
            "memory_size": build_memory_mb,
            "ephemeral_storage_size": Size.gibibytes(ephemeral_storage_gib),
            "environment": trigger_env,
        }
        if vpc is not None:
            trigger_kwargs["vpc"] = vpc
            if vpc_subnets is not None:
                trigger_kwargs["vpc_subnets"] = vpc_subnets
            if security_groups is not None:
                trigger_kwargs["security_groups"] = security_groups

        self._trigger = triggers.TriggerFunction(
            self,
            "Builder",
            **trigger_kwargs,
        )
        deps_bucket.grant_put(self._trigger, objects_key_pattern=self._deps_key)
        if self._report_key is not None:
            deps_bucket.grant_put(self._trigger, objects_key_pattern=self._report_key)

        if codeartifact_repository_arn is not None and codeartifact_domain_arn is not None:
            self._trigger.add_to_role_policy(
                iam.PolicyStatement(
                    actions=["codeartifact:GetAuthorizationToken"],
                    resources=[codeartifact_domain_arn],
                )
            )
            self._trigger.add_to_role_policy(
                iam.PolicyStatement(
                    actions=[
                        "codeartifact:GetRepositoryEndpoint",
                        "codeartifact:ReadFromRepository",
                    ],
                    resources=[codeartifact_repository_arn],
                )
            )
            self._trigger.add_to_role_policy(
                iam.PolicyStatement(
                    actions=["sts:GetServiceBearerToken"],
                    resources=["*"],
                    conditions={
                        "StringEquals": {
                            "sts:AWSServiceName": "codeartifact.amazonaws.com"
                        }
                    },
                )
            )

        if private_index_secret is not None:
            private_index_secret.grant_read(self._trigger)

        if wheelhouse_bucket is not None:
            wh_pattern = f"{norm_wheelhouse_prefix}*" if norm_wheelhouse_prefix else "*"
            wheelhouse_bucket.grant_read(self._trigger, objects_key_pattern=wh_pattern)

        if (
            self._enable_cache
            and self._cache_bucket is not None
            and self._cache_key is not None
        ):
            self._cache_bucket.grant_read(
                self._trigger, objects_key_pattern=self._cache_key
            )
            if (
                self._cache_bucket is not self._deps_bucket
                or self._cache_key != self._deps_key
            ):
                self._cache_bucket.grant_put(
                    self._trigger, objects_key_pattern=self._cache_key
                )
            if self._cache_report_key is not None:
                self._cache_bucket.grant_read(
                    self._trigger, objects_key_pattern=self._cache_report_key
                )
                if (
                    self._cache_bucket is not self._deps_bucket
                    or self._cache_report_key != self._report_key
                ):
                    self._cache_bucket.grant_put(
                        self._trigger, objects_key_pattern=self._cache_report_key
                    )

        if (
            self._generate_size_report
            and emit_report_cfn_output
            and self._report_key is not None
        ):
            CfnOutput(
                self,
                "LayerAnalysisReportUri",
                value=f"s3://{deps_bucket.bucket_name}/{self._report_key}",
                description="S3 URI of the interactive HTML layer size treemap report",
            )

    @property
    def target_architecture(self) -> lambda_.Architecture:
        return self._target_architecture

    @property
    def deps_bucket(self) -> s3.IBucket:
        return self._deps_bucket

    @property
    def deps_key(self) -> str:
        return self._deps_key

    @property
    def trigger(self) -> triggers.TriggerFunction:
        return self._trigger

    @property
    def build_engine(self) -> str:
        return self._build_engine

    @property
    def uv_package_spec(self) -> str:
        return self._uv_package_spec

    @property
    def fallback_to_pip(self) -> bool:
        return self._fallback_to_pip

    @property
    def generate_size_report(self) -> bool:
        return self._generate_size_report

    @property
    def report_key(self) -> Optional[str]:
        return self._report_key

    @property
    def report_s3_uri(self) -> Optional[str]:
        if self._report_key is None:
            return None
        return f"s3://{self._deps_bucket.bucket_name}/{self._report_key}"

    @property
    def slim_layer(self) -> bool:
        return self._slim_layer

    @property
    def strip_binaries(self) -> bool:
        return self._strip_binaries

    @property
    def prune_tests(self) -> bool:
        return self._prune_tests

    @property
    def prune_dist_info(self) -> bool:
        return self._prune_dist_info

    @property
    def exclude_patterns(self) -> List[str]:
        return list(self._exclude_patterns)

    @property
    def enable_cache(self) -> bool:
        return self._enable_cache

    @property
    def cache_bucket(self) -> Optional[s3.IBucket]:
        return self._cache_bucket

    @property
    def cache_hash(self) -> str:
        return self._cache_hash

    @property
    def cache_key(self) -> Optional[str]:
        return self._cache_key

    @property
    def cache_report_key(self) -> Optional[str]:
        return self._cache_report_key

    @property
    def force_rebuild(self) -> bool:
        return self._force_rebuild

    @property
    def dependency_source(self) -> str:
        return self._dependency_source

    @property
    def resolved_requirements(self) -> str:
        return self._resolved_requirements

    @property
    def codeartifact_repository_arn(self) -> Optional[str]:
        return self._codeartifact_repository_arn

    @property
    def private_index_url(self) -> Optional[str]:
        return self._private_index_url

    @property
    def extra_index_urls(self) -> List[str]:
        return list(self._extra_index_urls)

    @property
    def wheelhouse_bucket(self) -> Optional[s3.IBucket]:
        return self._wheelhouse_bucket

    @property
    def wheelhouse_prefix(self) -> str:
        return self._wheelhouse_prefix

    @property
    def no_index(self) -> bool:
        return self._no_index

    def as_layer_version(
        self,
        scope: Construct,
        construct_id: str,
        *,
        compatible_runtimes: Optional[List[lambda_.Runtime]] = None,
    ) -> lambda_.LayerVersion:
        """
        Build a `LayerVersion` whose code is the S3 zip produced by the trigger.

        :param scope: parent construct for the LayerVersion.
        :param construct_id: construct id for the LayerVersion.
        :param compatible_runtimes: optional override; defaults to `[target_runtime]`.
            Pass an empty list to publish a layer with no runtime restriction.
        :return: a LayerVersion that depends on the trigger so CFN waits for the build.
        """
        runtimes = (
            compatible_runtimes
            if compatible_runtimes is not None
            else [self._target_runtime]
        )
        layer = lambda_.LayerVersion(
            scope,
            construct_id,
            code=lambda_.Code.from_bucket(self._deps_bucket, self._deps_key),
            compatible_runtimes=runtimes,
            compatible_architectures=[self._target_architecture],
        )
        layer.node.add_dependency(self._trigger)
        return layer

    def as_function_code(self) -> lambda_.Code:
        """
        Return a `lambda_.Code` referencing the built S3 zip. Prefer
        :meth:`attach_to_function`, which also wires the CDK dependency on the trigger.
        Use this lower-level helper only when you can't access the consuming Function
        at the call site, and remember to call ``fn.node.add_dependency(self.trigger)``
        yourself or CFN may try to create the Function before the upload exists.
        """
        return lambda_.Code.from_bucket(self._deps_bucket, self._deps_key)

    def attach_to_function(self, function: lambda_.Function) -> None:
        """
        Wire an existing Function's code to the built deps zip and add the CDK
        dependency on the trigger so CFN creates the Function only after the upload.

        :param function: the Function whose code should be the built deps zip.
        """
        function.node.add_dependency(self._trigger)


def _stage_handler_asset(
    requirements_source: Union[bytes, Path],
    uv_binary_path: Optional[Path] = None,
    strip_binary_path: Optional[Path] = None,
) -> str:
    """
    Copy the in-Lambda handler module, slimmer module, and the resolved requirements
    content into a fresh directory so they can be packaged as a single asset. The directory
    contents determine the asset hash, so changes to resolved requirements re-fire the trigger.

    If `uv_binary_path` is provided, stages the binary into `bin/uv` within the asset
    directory so it is bundled directly with the trigger function.
    If `strip_binary_path` is provided, stages the binary into `bin/strip`.

    The temp directory is registered for cleanup at process exit, since CDK only
    needs to read it during synth.

    :param requirements_source: resolved requirements.txt content as UTF-8 bytes or a Path.
    :param uv_binary_path: optional local pre-compiled Linux uv binary.
    :param strip_binary_path: optional local pre-compiled Linux strip binary.
    :return: path to the staged directory as a string for `Code.from_asset`.
    """
    staged_dir = Path(tempfile.mkdtemp(prefix="lambda-deps-builder-"))
    atexit.register(shutil.rmtree, staged_dir, ignore_errors=True)
    shutil.copy(_HANDLER_SOURCE_DIR / "handler.py", staged_dir / "handler.py")
    shutil.copy(_HANDLER_SOURCE_DIR / "analyzer.py", staged_dir / "analyzer.py")
    shutil.copy(_HANDLER_SOURCE_DIR / "slimmer.py", staged_dir / "slimmer.py")
    shutil.copy(_HANDLER_SOURCE_DIR / "package_auth.py", staged_dir / "package_auth.py")
    if isinstance(requirements_source, Path):
        shutil.copy(requirements_source, staged_dir / "requirements.txt")
    else:
        (staged_dir / "requirements.txt").write_bytes(requirements_source)
    if uv_binary_path is not None:
        bin_dir = staged_dir / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy(uv_binary_path, bin_dir / "uv")
    if strip_binary_path is not None:
        bin_dir = staged_dir / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy(strip_binary_path, bin_dir / "strip")
    return str(staged_dir)
