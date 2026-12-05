import importlib
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def fake_boto3(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    fake = MagicMock(name="boto3")
    monkeypatch.setitem(sys.modules, "boto3", fake)
    return fake


@pytest.fixture
def pa_module(fake_boto3: MagicMock):
    sys.modules.pop("lambda_deps_builder.builder_handler.package_auth", None)
    return importlib.import_module("lambda_deps_builder.builder_handler.package_auth")


def test_parse_codeartifact_arn_standard_gov_and_china(pa_module) -> None:
    parsed = pa_module.parse_codeartifact_arn(
        "arn:aws:codeartifact:us-east-1:123456789012:repository/my-domain/my-repo"
    )
    assert parsed == {
        "partition": "aws",
        "region": "us-east-1",
        "domain_owner": "123456789012",
        "domain": "my-domain",
        "repository": "my-repo",
    }

    gov = pa_module.parse_codeartifact_arn(
        "arn:aws-us-gov:codeartifact:us-gov-west-1:210987654321:repository/gov-dom/pypi-internal"
    )
    assert gov["partition"] == "aws-us-gov"
    assert gov["region"] == "us-gov-west-1"

    cn = pa_module.parse_codeartifact_arn(
        "arn:aws-cn:codeartifact:cn-north-1:111122223333:repository/cn-dom/pypi"
    )
    assert cn["partition"] == "aws-cn"


def test_parse_codeartifact_arn_invalid_raises(pa_module) -> None:
    with pytest.raises(ValueError, match="Invalid CodeArtifact repository ARN"):
        pa_module.parse_codeartifact_arn("arn:aws:codeartifact:us-east-1:123456789012:domain/my-domain")


def test_redact_url_strips_credentials_only(pa_module) -> None:
    assert (
        pa_module.redact_url("https://aws:super-secret-token@my-domain-123.d.codeartifact.us-east-1.amazonaws.com:443/pypi/repo/simple/")
        == "https://my-domain-123.d.codeartifact.us-east-1.amazonaws.com:443/pypi/repo/simple/"
    )
    plain = "https://pypi.internal.corp/simple/"
    assert pa_module.redact_url(plain) == plain


def test_resolve_codeartifact_index_and_no_token_logged(
    pa_module, fake_boto3: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    ca_client = MagicMock(name="codeartifact")
    ca_client.get_authorization_token.return_value = {
        "authorizationToken": "tok+en/with=special&chars"
    }
    ca_client.get_repository_endpoint.return_value = {
        "repositoryEndpoint": "https://my-dom-123456789012.d.codeartifact.eu-west-1.amazonaws.com/pypi/my-repo/"
    }
    fake_boto3.client.return_value = ca_client

    url, meta = pa_module.resolve_codeartifact_index(
        "arn:aws:codeartifact:eu-west-1:123456789012:repository/my-dom/my-repo"
    )

    fake_boto3.client.assert_called_once_with("codeartifact", region_name="eu-west-1")
    ca_client.get_authorization_token.assert_called_once_with(
        domain="my-dom",
        domainOwner="123456789012",
        durationSeconds=900,
    )
    ca_client.get_repository_endpoint.assert_called_once_with(
        domain="my-dom",
        domainOwner="123456789012",
        repository="my-repo",
        format="pypi",
    )
    assert url == (
        "https://aws:tok%2Ben%2Fwith%3Dspecial%26chars@"
        "my-dom-123456789012.d.codeartifact.eu-west-1.amazonaws.com/pypi/my-repo/simple/"
    )
    assert meta["domain"] == "my-dom"
    assert meta["repository"] == "my-repo"
    assert meta["region"] == "eu-west-1"
    assert meta["endpoint"] == (
        "https://my-dom-123456789012.d.codeartifact.eu-west-1.amazonaws.com/pypi/my-repo/simple/"
    )

    captured = capsys.readouterr().out
    assert "tok+en" not in captured
    assert "tok%2Ben" not in captured
    assert "Resolved CodeArtifact PyPI index" in captured


@pytest.mark.parametrize(
    ("secret_string", "expected_url"),
    [
        (
            json.dumps({"username": "ci-bot", "password": "p@ss:word/1"}),
            "https://ci-bot:p%40ss%3Aword%2F1@artifactory.corp/simple",
        ),
        (
            json.dumps({"token": "glpat-xyz"}),
            "https://__token__:glpat-xyz@artifactory.corp/simple",
        ),
        (
            json.dumps({"index_url": "https://svc:sec@artifactory.corp/custom/simple"}),
            "https://svc:sec@artifactory.corp/custom/simple",
        ),
        (
            "https://direct:pass@artifactory.corp/simple",
            "https://direct:pass@artifactory.corp/simple",
        ),
        (
            "raw-token-value",
            "https://__token__:raw-token-value@artifactory.corp/simple",
        ),
    ],
)
def test_resolve_private_index_with_secret_formats(
    pa_module, fake_boto3: MagicMock, secret_string: str, expected_url: str
) -> None:
    sm_client = MagicMock(name="secretsmanager")
    sm_client.get_secret_value.return_value = {"SecretString": secret_string}
    fake_boto3.client.return_value = sm_client

    resolved = pa_module.resolve_private_index_with_secret(
        "https://artifactory.corp/simple",
        "arn:aws:secretsmanager:us-west-2:123456789012:secret:pypi-creds-AbCdEf",
    )

    fake_boto3.client.assert_called_once_with("secretsmanager", region_name="us-west-2")
    assert resolved == expected_url


def test_download_wheelhouse_cleans_stale_and_blocks_traversal(
    pa_module, tmp_path: Path
) -> None:
    wh_dir = tmp_path / "wheelhouse"
    wh_dir.mkdir()
    stale = wh_dir / "old-0.1.0-py3-none-any.whl"
    stale.write_text("stale")

    s3_client = MagicMock(name="s3")
    paginator = MagicMock()
    paginator.paginate.return_value = [
        {
            "Contents": [
                {"Key": "wheels/pkg_a-1.0.0-py3-none-any.whl"},
                {"Key": "wheels/README.md"},
                {"Key": "wheels/nested/pkg_b-2.0.0-py3-none-any.whl"},
            ]
        }
    ]
    s3_client.get_paginator.return_value = paginator

    def fake_download(bucket: str, key: str, dest: str) -> None:
        Path(dest).write_bytes(b"wheel-bytes")

    s3_client.download_file.side_effect = fake_download

    count = pa_module.download_wheelhouse("wh-bucket", "wheels/", wh_dir, s3_client=s3_client)
    assert count == 2
    assert not stale.exists()
    assert (wh_dir / "pkg_a-1.0.0-py3-none-any.whl").is_file()
    assert (wh_dir / "pkg_b-2.0.0-py3-none-any.whl").is_file()
    assert not (wh_dir / "README.md").exists()

    # Path traversal key must be rejected
    paginator.paginate.return_value = [{"Contents": [{"Key": "wheels/../evil.whl"}]}]
    with pytest.raises(ValueError, match="Unsafe wheelhouse"):
        pa_module.download_wheelhouse("wh-bucket", "wheels/", wh_dir, s3_client=s3_client)


def test_build_package_install_config_combinations(
    pa_module, fake_boto3: MagicMock, tmp_path: Path
) -> None:
    ca_client = MagicMock(name="codeartifact")
    ca_client.get_authorization_token.return_value = {"authorizationToken": "ca-secret-tok"}
    ca_client.get_repository_endpoint.return_value = {
        "repositoryEndpoint": "https://dom-123.d.codeartifact.us-east-1.amazonaws.com/pypi/repo/"
    }
    sm_client = MagicMock(name="secretsmanager")
    sm_client.get_secret_value.return_value = {
        "SecretString": json.dumps({"username": "u", "password": "pw"})
    }

    def client_factory(service_name: str, **kwargs):
        if service_name == "codeartifact":
            return ca_client
        if service_name == "secretsmanager":
            return sm_client
        raise AssertionError(f"Unexpected service: {service_name}")

    fake_boto3.client.side_effect = client_factory

    s3_client = MagicMock(name="s3")
    paginator = MagicMock()
    paginator.paginate.return_value = [{"Contents": [{"Key": "wh/foo-1.0-py3-none-any.whl"}]}]
    s3_client.get_paginator.return_value = paginator

    wh_dir = tmp_path / "wheelhouse"
    env = {
        "CODEARTIFACT_REPOSITORY_ARN": "arn:aws:codeartifact:us-east-1:123456789012:repository/dom/repo",
        "CODEARTIFACT_AS_EXTRA_INDEX": "1",
        "PRIVATE_INDEX_URL": "https://pypi.internal/simple",
        "PRIVATE_INDEX_SECRET_ARN": "arn:aws:secretsmanager:us-east-1:123456789012:secret:idx-123456",
        "EXTRA_INDEX_URLS": json.dumps(["https://extra.internal/simple"]),
        "WHEELHOUSE_BUCKET": "my-wh",
        "WHEELHOUSE_PREFIX": "wh/",
        "NO_INDEX": "1",
    }

    cfg = pa_module.build_package_install_config(env, wheelhouse_dir=wh_dir, s3_client=s3_client)

    assert cfg.pip_env_overrides["PIP_INDEX_URL"] == "https://u:pw@pypi.internal/simple"
    assert cfg.uv_env_overrides["UV_INDEX_URL"] == "https://u:pw@pypi.internal/simple"
    expected_extra = (
        "https://aws:ca-secret-tok@dom-123.d.codeartifact.us-east-1.amazonaws.com/pypi/repo/simple/ "
        "https://extra.internal/simple"
    )
    assert cfg.pip_env_overrides["PIP_EXTRA_INDEX_URL"] == expected_extra
    assert cfg.uv_env_overrides["UV_EXTRA_INDEX_URL"] == expected_extra
    assert cfg.cli_args == ["--find-links", str(wh_dir), "--no-index"]

    # Secrets must never appear in cli_args or sources_metadata
    assert all("ca-secret-tok" not in a and "pw" not in a for a in cfg.cli_args)
    meta_json = json.dumps(cfg.sources_metadata)
    assert "ca-secret-tok" not in meta_json
    assert "pw" not in meta_json
    assert cfg.sources_metadata["codeartifact"]["role"] == "extra"
    assert cfg.sources_metadata["wheelhouse"]["wheel_count"] == 1
    assert cfg.sources_metadata["no_index"] is True
