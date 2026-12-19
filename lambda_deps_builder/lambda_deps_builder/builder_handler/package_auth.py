from dataclasses import dataclass, field
import json
import re
import shutil
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import quote, urlsplit, urlunsplit

import boto3

_CODEARTIFACT_REPO_ARN_RE = re.compile(
    r"^arn:(aws[a-z-]*):codeartifact:([a-z0-9-]+):(\d{12}):repository/([^/]+)/([^/]+)$"
)
_SECRETSMANAGER_ARN_RE = re.compile(
    r"^arn:aws[a-z-]*:secretsmanager:([a-z0-9-]+):(\d{12}):secret:.+$"
)


@dataclass
class PackageInstallConfig:
    """Resolved package index, wheelhouse, and CLI configuration for pip/uv."""

    pip_env_overrides: dict[str, str] = field(default_factory=dict)
    uv_env_overrides: dict[str, str] = field(default_factory=dict)
    cli_args: list[str] = field(default_factory=list)
    sources_metadata: dict[str, Any] = field(default_factory=dict)


def parse_codeartifact_arn(arn: str) -> dict[str, str]:
    """
    Parse an AWS CodeArtifact repository ARN into its components.

    Expected format:
    ``arn:<partition>:codeartifact:<region>:<account>:repository/<domain>/<repository>``
    """
    match = _CODEARTIFACT_REPO_ARN_RE.match(arn.strip())
    if not match:
        raise ValueError(
            "Invalid CodeArtifact repository ARN "
            f"'{arn}'. Expected format: "
            "arn:<partition>:codeartifact:<region>:<account>:repository/<domain>/<repository>"
        )
    partition, region, domain_owner, domain, repository = match.groups()
    return {
        "partition": partition,
        "region": region,
        "domain_owner": domain_owner,
        "domain": domain,
        "repository": repository,
    }


def redact_url(url: str) -> str:
    """Strip embedded username/password credentials from a URL for safe logging."""
    parts = urlsplit(url)
    if parts.username is None and parts.password is None:
        return url
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port is not None else host
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _inject_basic_auth(url: str, username: str, password: str) -> str:
    """Return `url` with URL-encoded `username:password@` injected into netloc."""
    parts = urlsplit(url)
    if not parts.scheme or not parts.hostname:
        raise ValueError(f"Invalid index URL: '{redact_url(url)}'")
    host = parts.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    hostport = f"{host}:{parts.port}" if parts.port is not None else host
    q_user = quote(username, safe="")
    q_pass = quote(password, safe="")
    return urlunsplit((parts.scheme, f"{q_user}:{q_pass}@{hostport}", parts.path, parts.query, parts.fragment))


def _ensure_simple_path(url: str) -> str:
    """Ensure a PEP 503 PyPI repository endpoint ends with `/simple/`."""
    parts = urlsplit(url)
    path = parts.path or "/"
    if path.endswith("/simple/"):
        return url
    if path.endswith("/simple"):
        new_path = f"{path}/"
    else:
        new_path = f"{path.rstrip('/')}/simple/"
    return urlunsplit((parts.scheme, parts.netloc, new_path, parts.query, parts.fragment))


def resolve_codeartifact_index(
    repo_arn: str, *, duration_seconds: int = 900
) -> tuple[str, dict[str, str]]:
    """
    Fetch a short-lived CodeArtifact auth token and PyPI endpoint URL.

    Returns ``(authenticated_index_url, credential_free_metadata)``.
    """
    parsed = parse_codeartifact_arn(repo_arn)
    client = boto3.client("codeartifact", region_name=parsed["region"])

    token_resp = client.get_authorization_token(
        domain=parsed["domain"],
        domainOwner=parsed["domain_owner"],
        durationSeconds=duration_seconds,
    )
    token = token_resp["authorizationToken"]

    endpoint_resp = client.get_repository_endpoint(
        domain=parsed["domain"],
        domainOwner=parsed["domain_owner"],
        repository=parsed["repository"],
        format="pypi",
    )
    endpoint = _ensure_simple_path(endpoint_resp["repositoryEndpoint"])
    sanitized_endpoint = redact_url(endpoint)
    authenticated_url = _inject_basic_auth(endpoint, "aws", token)

    print(
        f"[INFO] Resolved CodeArtifact PyPI index: {sanitized_endpoint} "
        f"(domain={parsed['domain']}, repo={parsed['repository']}, region={parsed['region']})"
    )
    return authenticated_url, {
        "domain": parsed["domain"],
        "domain_owner": parsed["domain_owner"],
        "repository": parsed["repository"],
        "region": parsed["region"],
        "endpoint": sanitized_endpoint,
    }


def resolve_private_index_with_secret(index_url: str, secret_arn: str) -> str:
    """
    Resolve credentials for `index_url` from AWS Secrets Manager.

    Supports JSON secrets (`{"username", "password"}`, `{"token"}`, or `{"index_url"}`)
    as well as plaintext strings (full URL or raw token).
    """
    arn_match = _SECRETSMANAGER_ARN_RE.match(secret_arn.strip())
    if arn_match:
        client = boto3.client("secretsmanager", region_name=arn_match.group(1))
    else:
        client = boto3.client("secretsmanager")

    resp = client.get_secret_value(SecretId=secret_arn)
    secret_str = resp.get("SecretString")
    if not secret_str or not str(secret_str).strip():
        raise ValueError(
            f"Secret '{secret_arn}' did not contain a non-empty SecretString"
        )

    raw = str(secret_str).strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = None

    if isinstance(data, dict):
        if "index_url" in data and data["index_url"]:
            return str(data["index_url"]).strip()
        if "username" in data and "password" in data:
            return _inject_basic_auth(
                index_url, str(data["username"]), str(data["password"])
            )
        if "token" in data and data["token"]:
            username = str(data.get("username", "__token__"))
            return _inject_basic_auth(index_url, username, str(data["token"]))
        raise ValueError(
            f"Secret '{secret_arn}' JSON must contain 'username'/'password', 'token', or 'index_url'"
        )

    if raw.startswith("http://") or raw.startswith("https://"):
        return raw
    return _inject_basic_auth(index_url, "__token__", raw)


def download_wheelhouse(
    bucket: str, prefix: str, target_dir: Path, *, s3_client=None
) -> int:
    """
    Sync all ``*.whl`` objects from ``s3://<bucket>/<prefix>`` into ``target_dir``.
    """
    if target_dir.exists():
        shutil.rmtree(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    client = s3_client if s3_client is not None else boto3.client("s3")
    paginator = client.get_paginator("list_objects_v2")
    paginate_kwargs: dict[str, Any] = {"Bucket": bucket}
    if prefix:
        paginate_kwargs["Prefix"] = prefix

    count = 0
    resolved_target = target_dir.resolve()
    for page in paginator.paginate(**paginate_kwargs):
        for obj in page.get("Contents", []):
            key = obj.get("Key", "")
            if not key.lower().endswith(".whl"):
                continue
            if ".." in key.replace("\\", "/").split("/"):
                raise ValueError(f"Unsafe wheelhouse object key: '{key}'")
            filename = Path(key).name
            if not filename or filename in (".", "..") or "/" in filename or "\\" in filename:
                raise ValueError(f"Unsafe wheelhouse object key: '{key}'")
            dest = (target_dir / filename).resolve()
            if dest.parent != resolved_target:
                raise ValueError(f"Path traversal detected for wheelhouse key: '{key}'")
            client.download_file(bucket, key, str(dest))
            count += 1

    print(
        f"[INFO] Downloaded {count} wheel(s) from s3://{bucket}/{prefix} to {target_dir}"
    )
    return count


def _parse_bool_env(env: Mapping[str, str], name: str, default: str = "0") -> bool:
    return env.get(name, default).lower() in ("1", "true", "yes")


def build_package_install_config(
    env: Mapping[str, str], *, wheelhouse_dir: Path, s3_client=None
) -> PackageInstallConfig:
    """
    Build pip/uv environment overrides and CLI args from Lambda environment variables.

    All credentials are kept strictly in ``pip_env_overrides`` / ``uv_env_overrides``
    and never placed in ``cli_args`` or ``sources_metadata``.
    """
    config = PackageInstallConfig()

    codeartifact_arn = env.get("CODEARTIFACT_REPOSITORY_ARN", "").strip()
    codeartifact_as_extra = _parse_bool_env(env, "CODEARTIFACT_AS_EXTRA_INDEX", "0")
    private_index_url = env.get("PRIVATE_INDEX_URL", "").strip()
    private_index_secret_arn = env.get("PRIVATE_INDEX_SECRET_ARN", "").strip()
    extra_index_urls_raw = env.get("EXTRA_INDEX_URLS", "").strip()
    wheelhouse_bucket = env.get("WHEELHOUSE_BUCKET", "").strip()
    wheelhouse_prefix = env.get("WHEELHOUSE_PREFIX", "").strip()
    no_index = _parse_bool_env(env, "NO_INDEX", "0")

    primary_index: Optional[str] = None
    extra_indexes: list[str] = []

    if codeartifact_arn:
        ca_url, ca_meta = resolve_codeartifact_index(codeartifact_arn)
        config.sources_metadata["codeartifact"] = {
            **ca_meta,
            "role": "extra" if codeartifact_as_extra else "primary",
        }
        if codeartifact_as_extra:
            extra_indexes.append(ca_url)
        else:
            primary_index = ca_url

    if private_index_url:
        resolved_private_url = (
            resolve_private_index_with_secret(private_index_url, private_index_secret_arn)
            if private_index_secret_arn
            else private_index_url
        )
        config.sources_metadata["private_index_url"] = redact_url(private_index_url)
        if primary_index is None:
            primary_index = resolved_private_url
        else:
            extra_indexes.append(resolved_private_url)

    if extra_index_urls_raw:
        parsed_extras = json.loads(extra_index_urls_raw)
        if not isinstance(parsed_extras, list) or not all(
            isinstance(u, str) for u in parsed_extras
        ):
            raise ValueError("EXTRA_INDEX_URLS must be a JSON array of strings")
        if parsed_extras:
            extra_indexes.extend(parsed_extras)
            config.sources_metadata["extra_index_urls"] = [
                redact_url(u) for u in parsed_extras
            ]

    if primary_index is not None:
        config.pip_env_overrides["PIP_INDEX_URL"] = primary_index
        config.uv_env_overrides["UV_INDEX_URL"] = primary_index

    if extra_indexes:
        joined = " ".join(extra_indexes)
        config.pip_env_overrides["PIP_EXTRA_INDEX_URL"] = joined
        config.uv_env_overrides["UV_EXTRA_INDEX_URL"] = joined

    if wheelhouse_bucket:
        wheel_count = download_wheelhouse(
            wheelhouse_bucket, wheelhouse_prefix, wheelhouse_dir, s3_client=s3_client
        )
        config.cli_args.extend(["--find-links", str(wheelhouse_dir)])
        config.sources_metadata["wheelhouse"] = {
            "bucket": wheelhouse_bucket,
            "prefix": wheelhouse_prefix,
            "wheel_count": wheel_count,
        }

    if no_index:
        config.cli_args.append("--no-index")
        config.sources_metadata["no_index"] = True

    return config
