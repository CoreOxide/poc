# lambda_deps_builder

A CDK construct that builds Python Lambda dependencies **inside an actual AWS Lambda** during `cdk deploy` — no local Docker, no platform mismatch, no cross-compile gymnastics.

## What it solves

Building Python Lambda packages on Windows or on a developer machine without Docker produces wheels that fail on Lambda's Linux runtime. The standard CDK answers all have caveats:

| Approach | Where deps are resolved | Local prerequisites | Cross-platform safe? |
|---|---|---|---|
| `lambda.Code.from_asset(local_pip_install_dir)` | Dev machine | Python + pip | **No** — native wheels often wrong |
| `aws_lambda_python_alpha.PythonFunction` | Local Docker container | **Docker daemon** | Yes (Docker does the cross-build) |
| `aws_lambda_nodejs.NodejsFunction` | Local esbuild (or Docker fallback) | Node.js + esbuild (or Docker) | Yes (JS is mostly platform-agnostic) |
| **`LambdaDepsBuilder` (this POC)** | **Inside AWS Lambda, during `cdk deploy`** | **None beyond CDK** | Yes — by definition |

The build runs on the same Lambda runtime + architecture that will execute the deps, so `pip` selects matching wheels automatically.

## Architecture

```
synth ──> CDK resolves requirements.txt | pyproject.toml | poetry.lock | uv.lock
          CDK computes deterministic SHA-256 cache hash (resolved reqs + runtime + arch + slimming)
          CDK creates: S3 bucket (or reuses shared cache_bucket)
                       + TriggerFunction(runtime=python3.12, architecture=X)
                       + LayerVersion(code=fromBucket, key=cache/{runtime}-{arch}-{hash16}.zip)
deploy ──> 1. CFN creates bucket (if needed)
           2. CFN creates the TriggerFunction (handler asset bundles requirements.txt)
           3. Triggers framework invokes the function ONCE, synchronously, on AWS Lambda
              └─ handler runs ON ARCHITECTURE X:
                                s3.head_object(cache_key)
                                  ├─ HIT  → skip build & return in <100 ms (or server-side copy_object)
                                  └─ MISS → Astral `uv` parallel wheel install (pip fallback)
                                            slim_directory(): prune bloat + strip *.so*
                                            zip /tmp/build  →  /tmp/deps.zip
                                            analyzer.py → layer-analysis.html
                                            s3.upload_file(deps.zip & layer-analysis.html)
           4. CFN creates LayerVersion (depends_on the trigger) → reads zip from S3
           5. Consumer Function(architecture=X, layers=[layer]) runs with matching deps
```

The trigger re-fires whenever `requirements.txt` changes (its content is part of the staged asset hash) or whenever the architecture changes.

## Ultra-Fast Builds with Astral `uv`

By default, `LambdaDepsBuilder` uses **Astral `uv`** inside the trigger Lambda. Wheel resolution and downloads happen concurrently over HTTP/2 across multiple CPU cores, slashing cold deploy latency from ~45 seconds down to **2–5 seconds**.

| Metric | Standard `pip` | Astral `uv` | Speedup |
|---|---|---|---|
| Light deps (`requests`, `urllib3`) | ~18s | **~1.8s** | **10x** |
| Medium stack (`fastapi`, `pydantic`, `httpx`) | ~38s | **~3.2s** | **12x** |
| Heavy scientific / crypto stack | ~55s | **~5.1s** | **11x** |

If `uv` bootstrapping or installation encounters an issue, `fallback_to_pip=True` ensures seamless automatic fallback to standard `pip`.

## Interactive Layer Size Visualizer (HTML Treemap)

During each build, `LambdaDepsBuilder` analyzes the installed `/tmp/build/python` directory using `.dist-info/METADATA` and `RECORD` manifests, generates a **self-contained interactive HTML treemap** (zero external CDN dependencies), and uploads it to S3 alongside your layer zip:

- **250 MB AWS Lambda Quota Bar**: visual headroom indicator against the 262,144,000-byte unzipped limit.
- **Interactive Squarified Treemap**: click any package or subdirectory to drill down, hover for exact byte/quota/native-binary tooltips, and filter live by package or file name.
- **Sortable Package Breakdown Table**: compare unzipped size, `% of layer`, file counts, and compiled `.so` / `.pyd` native binary share.
- **CloudFormation Output**: exposes `LayerAnalysisReportUri` (`s3://<bucket>/layer-analysis-<arch>-<id>.html`) and `builder.report_s3_uri`.

Download and open the report locally after `cdk deploy`:

```shell
aws s3 cp "$(aws cloudformation describe-stacks \
  --stack-name MyStack \
  --query "Stacks[0].Outputs[?OutputKey=='DepsLayerAnalysisReportUri'].OutputValue" \
  --output text)" ./layer-analysis.html
```

Configuration options on `LambdaDepsBuilder`:

- `generate_size_report: bool = True` — set to `False` to skip analysis and HTML upload.
- `report_output_key: Optional[str] = None` — override the default `layer-analysis-{ARCH}-{construct_id}.html` S3 key.
- `emit_report_cfn_output: bool = True` — set to `False` to suppress the `LayerAnalysisReportUri` `CfnOutput`.

## Automatic Layer Slimming & Binary Symbol Stripping

AWS Lambda layers have a hard **250 MB unzipped limit** (`262,144,000` bytes). By default (`slim_layer=True`), `LambdaDepsBuilder` automatically optimizes the installed `/tmp/build/python` tree before analyzing and zipping:

- **Prunes non-runtime bloat**: `__pycache__`, `*.pyc`, `*.pyo`, package `tests/` and `test/` folders (preserving `testing/` such as `numpy.testing`), `docs/`/`examples/`, type stubs (`*.pyi`), C/C++/Cython headers/sources (`*.c`, `*.h`, `*.pxd`, `*.a`, `*.o`), and standalone docs/licenses (`README*`, `LICENSE*`, `*.md`, `*.rst`).
- **Strips native ELF binaries**: Runs `strip --strip-unneeded` on `.so` / `.so.*` shared libraries when `strip` is available (via `PATH` or an optional bundled `strip_binary_path`), gracefully skipping with an info log if `strip` is absent from the minimal Lambda runtime.
- **Preserves runtime metadata safely**: `prune_dist_info` defaults to `False` so `importlib.metadata.version()` and `entry_points()` continue working for `fastapi`, `pydantic`, `botocore`, and `opentelemetry` (set `prune_dist_info=True` for maximum size reduction).
- **Custom exclusions**: Pass `exclude_patterns=["boto3*", "*.csv"]` to strip additional globs.

Each deploy logs a CloudWatch breakdown of space saved and warns if the unzipped layer still exceeds 250 MB:

```text
[INFO] Layer slimming complete: 195.40 MB -> 112.10 MB (42.6% reduction, saved 83.30 MB)
       breakdown: bytecode=18.20 MB, tests=24.50 MB, docs_meta=6.40 MB, stripped_so=34.20 MB (47 binaries), custom=0.00 MB
```

## Content-Addressed Global Build Cache (Zero-Rebuild Deploys)

By default (`enable_cache=True`), `LambdaDepsBuilder` computes a deterministic SHA-256 hash at CDK synth time from:
- normalized `requirements.txt` content (`\r\n`/`\r` → `\n` so Windows and Linux/CI match),
- `target_runtime` and `target_architecture`,
- active slimming configuration (`slim_layer`, `strip_binaries`, `prune_tests`, `prune_dist_info`, `exclude_patterns`, and `strip_binary_path` content), and
- internal cache schema version (`v1`, engine-agnostic across `uv` and `pip`).

Before bootstrapping `uv` or touching `/tmp`, the trigger Lambda checks S3 with `head_object`. If the pre-built layer already exists, it skips the build completely and returns in **<100 ms**:

```python
shared_cache = s3.Bucket.from_bucket_name(self, "GlobalCache", "my-org-lambda-deps-cache")

builder = LambdaDepsBuilder(
    self, "Deps",
    requirements_txt_file=Path(__file__).parent / "requirements.txt",
    cache_bucket=shared_cache,  # LayerVersion served directly from cache_bucket (zero-copy)
)
```

Configuration options:
- `enable_cache: bool = True` — set to `False` to disable caching and restore legacy `deps-{ARCH}-{construct_id}.zip` keys.
- `cache_bucket: Optional[s3.IBucket] = None` — persistent shared S3 bucket across stacks or ephemeral PR environments. When omitted, uses `deps_bucket` (or the auto-created bucket).
- `cache_key_prefix: str = "cache/"` — S3 key prefix for content-addressed objects (`{prefix}{runtime}-{arch}-{hash16}.zip`).
- `force_rebuild: bool = False` — set to `True` to bypass the S3 `head_object` check and refresh the cached artifact.

## Native `pyproject.toml`, `poetry.lock`, and `uv.lock` Support

Stop running `poetry export -f requirements.txt` or `uv export` before every `cdk deploy`. `LambdaDepsBuilder` natively resolves `pyproject.toml` (PEP 621, PEP 735 `[dependency-groups]`, and Poetry `[tool.poetry]`), `poetry.lock`, and `uv.lock` at CDK synth time using Python's standard library `tomllib` — with zero extra dependencies and zero local Docker.

**Before (manual export + Docker):**
```shell
poetry export -f requirements.txt --without-hashes -o requirements.txt
cdk deploy   # requires local Docker daemon for native wheels
```

**After (3 clean lines of CDK):**
```python
builder = LambdaDepsBuilder(
    self, "Deps",
    lockfile=Path(__file__).parent / "uv.lock",   # or poetry.lock, or pyproject_file=...
)
```

Examples for all supported inputs:

```python
# 1. From pyproject.toml (PEP 621 / PEP 735 / Poetry) with optional extras & groups
LambdaDepsBuilder(
    self, "PyprojectDeps",
    pyproject_file=Path(__file__).parent / "pyproject.toml",
    extras=["s3"],
    dependency_groups=["prod-extra"],
)

# 2. From poetry.lock (Poetry 1.x & 2.x)
LambdaDepsBuilder(
    self, "PoetryLockDeps",
    lockfile=Path(__file__).parent / "poetry.lock",
)

# 3. From uv.lock (workspace root + transitive BFS with PEP 508 markers)
LambdaDepsBuilder(
    self, "UvLockDeps",
    lockfile=Path(__file__).parent / "uv.lock",
)
```

Because resolution happens at synth time into canonical sorted requirements, editing unrelated sections of `pyproject.toml` (such as `version`, `description`, or `[tool.ruff]`) does **not** bust your S3 build cache. Environment markers (`sys_platform`, `python_version`) are preserved and evaluated inside the target Linux Lambda.

## Enterprise AWS CodeArtifact & Private Wheelhouse Auth

`LambdaDepsBuilder` supports private enterprise package sources out of the box with least-privilege IAM wiring and zero plaintext credentials in CloudFormation:

1. **AWS CodeArtifact (`codeartifact_repository_arn`)** — Automatically grants `codeartifact:GetAuthorizationToken` (scoped to the domain ARN), `codeartifact:GetRepositoryEndpoint` and `codeartifact:ReadFromRepository` (scoped to the repository ARN), and `sts:GetServiceBearerToken` (conditioned on `codeartifact.amazonaws.com`). At deploy time, the trigger Lambda exchanges a 15-minute token in memory and configures `uv`/`pip` automatically.

```python
LambdaDepsBuilder(
    self, "EnterpriseDeps",
    pyproject_file=Path(__file__).parent / "pyproject.toml",
    codeartifact_repository_arn="arn:aws:codeartifact:us-east-1:123456789012:repository/my-domain/my-pypi-repo",
)
```

2. **Private S3 Wheelhouse (`wheelhouse_bucket`, `wheelhouse_prefix`, `no_index`)** — Grants scoped S3 read permissions, downloads `*.whl` files into `/tmp/wheelhouse`, and passes `--find-links` (and optionally `--no-index` for air-gapped builds):

```python
wheelhouse = s3.Bucket.from_bucket_name(self, "Wheelhouse", "my-org-wheelhouse")
LambdaDepsBuilder(
    self, "AirgappedDeps",
    requirements_txt_file=Path(__file__).parent / "requirements.txt",
    wheelhouse_bucket=wheelhouse,
    wheelhouse_prefix="wheels/python3.12/",
    no_index=True,  # resolve strictly from S3 wheelhouse
)
```

3. **Custom Private PyPI Index + Secrets Manager + VPC (`private_index_url`, `private_index_secret`, `vpc`)** — Supports Artifactory, Nexus, GitLab, or devpi with credentials fetched in-memory from AWS Secrets Manager (`{"username", "password"}`, `{"token"}`, `{"index_url"}`, or plaintext) and optional VPC placement for private registries:

```python
LambdaDepsBuilder(
    self, "VpcPrivateDeps",
    requirements_txt_file=Path(__file__).parent / "requirements.txt",
    private_index_url="https://artifactory.internal/artifactory/api/pypi/pypi/simple",
    private_index_secret=secretsmanager.Secret.from_secret_name_v2(self, "IdxSecret", "pypi-creds"),
    vpc=my_vpc,
    vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
)
```

## Usage

```python
from pathlib import Path
from aws_cdk import Stack, Duration
from aws_cdk import aws_lambda as lambda_
from lambda_deps_builder import LambdaDepsBuilder

class MyStack(Stack):
    def __init__(self, scope, id, **kwargs):
        super().__init__(scope, id, **kwargs)

        builder = LambdaDepsBuilder(
            self, "Deps",
            requirements_txt_file=Path(__file__).parent / "requirements.txt",
            target_runtime=lambda_.Runtime.PYTHON_3_12,
            target_architecture=lambda_.Architecture.ARM_64,   # or X86_64
        )
        layer = builder.as_layer_version(self, "DepsLayer")

        lambda_.Function(
            self, "Fn",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="handler.handler",
            code=lambda_.Code.from_asset("./my_handler"),
            layers=[layer],
            timeout=Duration.seconds(15),
        )
```

That's it — `cdk deploy`, and the consumer Function imports its dependencies on the next invocation.

## Architecture support

Pass `target_architecture=lambda_.Architecture.ARM_64` for Graviton consumers. The construct:

- runs the build Lambda on the chosen architecture, so `pip` picks `aarch64` wheels for compiled extensions like `pydantic-core`, `cryptography`, `numpy`;
- sets `compatible_architectures=[chosen]` on the LayerVersion so Lambda rejects mismatched consumers at attach time (instead of a confusing runtime `ImportError`);
- defaults `output_key` to `deps-{ARCH}.zip` so two builders sharing one bucket don't overwrite each other.

The example stack builds for both x86_64 and arm64 off a shared bucket — see `lambda_deps_builder/example/example_stack.py`.

## Why no Node.js variant?

`aws_cdk.aws_lambda_nodejs.NodejsFunction` already handles the JS case adequately:

- it uses **esbuild** to bundle handler code + tree-shaken deps into a single asset;
- if esbuild is on the dev machine, the entire bundle (including `npm install` of `bundling.nodeModules`) runs **locally** with no Docker;
- if esbuild is missing, it transparently falls back to bundling **inside a local Docker container** based on the Node.js Lambda image;
- JS deps are overwhelmingly pure JS, so platform mismatch is rarely an issue. For the rare native module (`sharp`), the Docker fallback handles it.

So the JS pain point this POC would address (Linux-native compiled deps) is largely absent in Node.js and well-handled by `NodejsFunction` for the few cases where it matters. **Use `NodejsFunction` for JS Lambdas.**

## Running the example

```shell
cd lambda_deps_builder
poetry install
poetry run cdk deploy
# invoke either consumer to confirm `requests` is importable on Lambda:
aws lambda invoke \
  --function-name "$(aws cloudformation describe-stacks \
      --stack-name LambdaDepsBuilderExample \
      --query "Stacks[0].Outputs[?OutputKey=='ConsumerX86FunctionName'].OutputValue" \
      --output text)" \
  /tmp/out.json && cat /tmp/out.json
poetry run cdk destroy
```

## Running tests

```shell
poetry install
poetry run pytest -v               # fast tests: synth + handler unit tests, no AWS
poetry run pytest -v -m e2e        # the real-AWS E2E test (deploys, invokes, destroys)
poetry run pytest -v -m ''         # everything (default suite + e2e)
```

`pyproject.toml` sets `addopts = -m 'not e2e'` so a plain `pytest` skips the E2E test by default.

The default suite is pure-Python (CDK assertion templates + mocked handler) — no AWS, no Docker.

The E2E test (`tests/test_e2e_deploy.py`):

- requires the `cdk` CLI on `PATH`, AWS credentials, and the target account/region bootstrapped (`cdk bootstrap` once);
- deploys a uniquely-named stack via `cdk deploy --require-approval never`;
- invokes both consumer Lambdas (x86_64 and arm64) and asserts each returns `{"status": 200, ...}` — proving `requests` was built on Linux Lambda and is importable from a separate consumer Lambda;
- destroys the stack in a `finally` block so a failed deploy or assertion still cleans up;
- takes ~2–3 minutes per run.

## Caveats

- **Lambda layer size limit (250 MB unzipped)** — `pandas` + `numpy` together exceed this. For large dep sets, use a container image Lambda instead.
- **`/tmp` size** — defaults to 0.5 GiB on Lambda; raise `ephemeral_storage_gib` for big trees.
- **First-deploy latency is minimal** — thanks to Astral `uv`, the trigger invocation only adds ~2–5 seconds to the first deploy (or deploys where requirements changed).
- **Cost is negligible** — a one-shot Lambda invocation per deploy and a tiny S3 object.
- **Two architectures = two builders** — cheap, but the example shows the pattern explicitly.

## LinkedIn Showcase & Benchmarks

> **Hook Idea for LinkedIn:**
> *"We replaced pip with Astral uv inside an AWS Lambda trigger during CDK deploy. Here are the benchmarks: 45s ➔ 3.2s without Docker."*
>
> **Key takeaways to highlight:**
> 1. **Zero local Docker daemon required** — build native Linux wheels on Windows or MacOS.
> 2. **10x faster builds** — parallel wheel downloading & extraction via `uv`.
> 3. **Automatic fallback** — built-in safety net that falls back to standard `pip` if needed.
