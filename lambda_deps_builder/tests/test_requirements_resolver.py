from pathlib import Path

import pytest

from lambda_deps_builder import compute_cache_hash, resolve_requirements


def test_requirements_txt_passthrough(tmp_path: Path) -> None:
    req_file = tmp_path / "requirements.txt"
    raw = "requests==2.32.3\r\n# comment\r\nhttpx>=0.27\r\n"
    req_file.write_bytes(raw.encode("utf-8"))

    res = resolve_requirements(requirements_txt_file=req_file)
    assert res.source_type == "requirements.txt"
    assert res.content == raw
    assert res.requirements == ["requests==2.32.3", "httpx>=0.27"]


def test_pep621_pyproject_with_extras_and_dependency_groups(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        """
[project]
name = "my-lambda"
version = "0.1.0"
dependencies = [
    "requests>=2.31",
    "pydantic>=2.0,<3.0",
]

[project.optional-dependencies]
s3 = ["boto3>=1.34", "s3transfer>=0.10"]
crypto = ["cryptography>=42.0"]

[dependency-groups]
test = ["pytest>=8.0"]
dev = [{include-group = "test"}, "ruff>=0.5"]
""",
        encoding="utf-8",
    )

    main_only = resolve_requirements(pyproject_file=pyproject)
    assert main_only.source_type == "pyproject.toml"
    assert main_only.requirements == ["pydantic>=2.0,<3.0", "requests>=2.31"]

    with_extras_and_groups = resolve_requirements(
        pyproject_file=pyproject,
        extras=["s3"],
        dependency_groups=["dev"],
    )
    assert with_extras_and_groups.requirements == [
        "boto3>=1.34",
        "pydantic>=2.0,<3.0",
        "pytest>=8.0",
        "requests>=2.31",
        "ruff>=0.5",
        "s3transfer>=0.10",
    ]


def test_pep735_circular_include_group_raises(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        """
[project]
name = "my-lambda"
version = "0.1.0"
dependencies = ["requests"]

[dependency-groups]
a = [{include-group = "b"}]
b = [{include-group = "a"}]
""",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Circular include-group"):
        resolve_requirements(pyproject_file=pyproject, dependency_groups=["a"])


def test_poetry_pyproject_versions_extras_markers_and_groups(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        """
[tool.poetry]
name = "poetry-lambda"
version = "0.1.0"

[tool.poetry.dependencies]
python = "^3.11"
requests = "^2.32.3"
urllib3 = "~2.2.0"
httpx = "^0.27"
tiny = "^0.0.3"
star = "*"
wild = "1.2.*"
bare = "1.0.0"
compound = "^1.2, !=1.2.5"
pydantic = {version = ">=2.0", extras = ["email"], markers = "sys_platform == 'linux'", python = "^3.11"}
orjson = {version = "^3.10", optional = true}
mygit = {git = "https://github.com/org/repo.git", tag = "v1.0.0"}
myurl = {url = "https://example.com/pkg-1.0-py3-none-any.whl"}

[tool.poetry.extras]
fast = ["orjson"]

[tool.poetry.group.dev.dependencies]
pytest = "^8.0.0"

[tool.poetry.dev-dependencies]
flake8 = "^7.0"
""",
        encoding="utf-8",
    )

    res = resolve_requirements(pyproject_file=pyproject)
    assert res.source_type == "pyproject.toml"
    assert res.requirements == [
        "bare==1.0.0",
        "compound>=1.2,<2.0,!=1.2.5",
        "httpx>=0.27,<0.28",
        "mygit @ git+https://github.com/org/repo.git@v1.0.0",
        "myurl @ https://example.com/pkg-1.0-py3-none-any.whl",
        'pydantic[email]>=2.0 ; (sys_platform == \'linux\') and (python_version >= "3.11" and python_version < "4.0")',
        "requests>=2.32.3,<3.0.0",
        "star",
        "tiny>=0.0.3,<0.0.4",
        "urllib3>=2.2.0,<2.3.0",
        "wild==1.2.*",
    ]

    with_extra_and_group = resolve_requirements(
        pyproject_file=pyproject,
        extras=["fast"],
        dependency_groups=["dev"],
    )
    assert "orjson>=3.10,<4.0" in with_extra_and_group.requirements
    assert "pytest>=8.0.0,<9.0.0" in with_extra_and_group.requirements


def test_poetry_legacy_dev_dependencies(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        """
[tool.poetry]
name = "legacy"
version = "0.1.0"

[tool.poetry.dependencies]
python = "^3.12"
requests = "^2.31"

[tool.poetry.dev-dependencies]
pytest = "^8.0"
""",
        encoding="utf-8",
    )

    res = resolve_requirements(pyproject_file=pyproject, dependency_groups=["dev"])
    assert res.requirements == ["pytest>=8.0,<9.0", "requests>=2.31,<3.0"]


def test_hybrid_poetry_2_pyproject(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        """
[project]
name = "hybrid"
version = "0.1.0"
dependencies = ["requests>=2.32"]

[tool.poetry.group.dev.dependencies]
pytest = "^8.0"
""",
        encoding="utf-8",
    )

    res = resolve_requirements(pyproject_file=pyproject, dependency_groups=["dev"])
    assert res.requirements == ["pytest>=8.0,<9.0", "requests>=2.32"]


def test_poetry_pyproject_rejects_local_path(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        """
[tool.poetry.dependencies]
python = "^3.12"
localpkg = {path = "../localpkg"}
""",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Local path dependency"):
        resolve_requirements(pyproject_file=pyproject)


def test_poetry_lock_v1_and_v2_groups_extras_and_markers(tmp_path: Path) -> None:
    lock = tmp_path / "poetry.lock"
    lock.write_text(
        """
[[package]]
name = "requests"
version = "2.32.3"
category = "main"
optional = false
python-versions = ">=3.8"

[package.dependencies]
urllib3 = ">=1.21.1"

[[package]]
name = "urllib3"
version = "2.2.3"
groups = ["main"]
optional = false
markers = "python_version >= '3.8'"

[[package]]
name = "orjson"
version = "3.10.7"
groups = ["main"]
optional = true

[package.dependencies]
typing-extensions = ">=4.0"

[[package]]
name = "typing-extensions"
version = "4.12.2"
groups = ["main"]
optional = true

[[package]]
name = "pytest"
version = "8.3.3"
groups = ["dev"]
optional = false

[metadata]
lock-version = "2.0"
content-hash = "abc123"

[extras]
fast = ["orjson (>=3.10)"]
""",
        encoding="utf-8",
    )

    main_only = resolve_requirements(lockfile=lock)
    assert main_only.source_type == "poetry.lock"
    assert main_only.requirements == [
        "requests==2.32.3",
        "urllib3==2.2.3 ; python_version >= '3.8'",
    ]

    with_extra_and_dev = resolve_requirements(
        lockfile=lock,
        extras=["fast"],
        dependency_groups=["dev"],
    )
    assert with_extra_and_dev.requirements == [
        "orjson==3.10.7",
        "pytest==8.3.3",
        "requests==2.32.3",
        "typing-extensions==4.12.2",
        "urllib3==2.2.3 ; python_version >= '3.8'",
    ]


def test_real_repo_poetry_lock_smoke() -> None:
    repo_lock = Path(__file__).resolve().parent.parent / "poetry.lock"
    res = resolve_requirements(lockfile=repo_lock)
    assert res.source_type == "poetry.lock"
    assert any(r.startswith("aws-cdk-lib==") for r in res.requirements)
    assert any(r.startswith("constructs==") for r in res.requirements)
    assert not any(r.startswith("pytest==") for r in res.requirements)

    with_dev = resolve_requirements(lockfile=repo_lock, dependency_groups=["dev"])
    assert any(r.startswith("pytest==") for r in with_dev.requirements)


def test_uv_lock_bfs_markers_extras_and_groups(tmp_path: Path) -> None:
    lock = tmp_path / "uv.lock"
    lock.write_text(
        """
version = 1
requires-python = ">=3.12"

[[package]]
name = "my-app"
version = "0.1.0"
source = { virtual = "." }
dependencies = [
    { name = "requests" },
    { name = "shared-dep", marker = "sys_platform == 'linux'" },
]

[package.optional-dependencies]
s3 = [
    { name = "boto3" },
]

[package.dev-dependencies]
dev = [
    { name = "pytest" },
]

[[package]]
name = "requests"
version = "2.32.3"
source = { registry = "https://pypi.org/simple" }
dependencies = [
    { name = "urllib3" },
    { name = "shared-dep" },
]

[[package]]
name = "urllib3"
version = "2.2.3"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "shared-dep"
version = "1.0.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "boto3"
version = "1.35.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "pytest"
version = "8.3.3"
source = { registry = "https://pypi.org/simple" }
""",
        encoding="utf-8",
    )

    main_only = resolve_requirements(lockfile=lock)
    assert main_only.source_type == "uv.lock"
    # shared-dep is reachable both conditionally and unconditionally via requests, so marker is dropped
    assert main_only.requirements == [
        "requests==2.32.3",
        "shared-dep==1.0.0",
        "urllib3==2.2.3",
    ]

    with_all = resolve_requirements(
        lockfile=lock,
        extras=["s3"],
        dependency_groups=["dev"],
    )
    assert with_all.requirements == [
        "boto3==1.35.0",
        "pytest==8.3.3",
        "requests==2.32.3",
        "shared-dep==1.0.0",
        "urllib3==2.2.3",
    ]


def test_uv_lock_marker_propagation_and_or(tmp_path: Path) -> None:
    lock = tmp_path / "uv.lock"
    lock.write_text(
        """
version = 1
requires-python = ">=3.12"

[[package]]
name = "my-app"
version = "0.1.0"
source = { editable = "." }
dependencies = [
    { name = "a", marker = "sys_platform == 'linux'" },
    { name = "b", marker = "platform_machine == 'aarch64'" },
]

[[package]]
name = "a"
version = "1.0.0"
source = { registry = "https://pypi.org/simple" }
dependencies = [
    { name = "leaf", marker = "python_version >= '3.12'" },
]

[[package]]
name = "b"
version = "1.0.0"
source = { registry = "https://pypi.org/simple" }
dependencies = [
    { name = "leaf" },
]

[[package]]
name = "leaf"
version = "2.0.0"
source = { registry = "https://pypi.org/simple" }
""",
        encoding="utf-8",
    )

    res = resolve_requirements(lockfile=lock)
    assert res.requirements == [
        "a==1.0.0 ; sys_platform == 'linux'",
        "b==1.0.0 ; platform_machine == 'aarch64'",
        "leaf==2.0.0 ; ((sys_platform == 'linux') and (python_version >= '3.12')) or (platform_machine == 'aarch64')",
    ]


def test_uv_lock_rejects_local_non_root_dependency(tmp_path: Path) -> None:
    lock = tmp_path / "uv.lock"
    lock.write_text(
        """
version = 1
requires-python = ">=3.12"

[[package]]
name = "my-app"
version = "0.1.0"
source = { virtual = "." }
dependencies = [{ name = "local-lib" }]

[[package]]
name = "local-lib"
version = "0.1.0"
source = { directory = "../local-lib" }
""",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Local path dependency"):
        resolve_requirements(lockfile=lock)


def test_validation_errors(tmp_path: Path) -> None:
    req = tmp_path / "requirements.txt"
    req.write_text("requests==2.32.3\n", encoding="utf-8")
    pyp = tmp_path / "pyproject.toml"
    pyp.write_text("[project]\nname='x'\nversion='0.1.0'\ndependencies=['requests']\n", encoding="utf-8")

    with pytest.raises(ValueError, match="Exactly one"):
        resolve_requirements()

    with pytest.raises(ValueError, match="Exactly one"):
        resolve_requirements(requirements_txt_file=req, pyproject_file=pyp)

    with pytest.raises(FileNotFoundError, match="pyproject_file does not exist"):
        resolve_requirements(pyproject_file=tmp_path / "missing.toml")

    with pytest.raises(ValueError, match="dependency_groups cannot be specified"):
        resolve_requirements(requirements_txt_file=req, dependency_groups=["dev"])

    with pytest.raises(ValueError, match="extras cannot be specified"):
        resolve_requirements(requirements_txt_file=req, extras=["s3"])

    with pytest.raises(ValueError, match="Unknown extra"):
        resolve_requirements(pyproject_file=pyp, extras=["nope"])

    with pytest.raises(ValueError, match="Unknown dependency group"):
        resolve_requirements(pyproject_file=pyp, dependency_groups=["nope"])

    empty_pyp = tmp_path / "empty.toml"
    empty_pyp.write_text("[project]\nname='x'\nversion='0.1.0'\ndependencies=[]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="No dependencies resolved"):
        resolve_requirements(pyproject_file=empty_pyp)

    unknown_lock = tmp_path / "unknown.lock"
    unknown_lock.write_text("foo = 'bar'\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Unable to detect lockfile format"):
        resolve_requirements(lockfile=unknown_lock)


def test_determinism_and_cache_hash_stability(tmp_path: Path) -> None:
    pyp1 = tmp_path / "p1.toml"
    pyp1.write_text(
        """
[project]
name = "svc"
version = "0.1.0"
description = "first"
dependencies = ["urllib3>=2.0", "requests>=2.32"]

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
description = "second"
dependencies = ["requests>=2.32", "urllib3>=2.0"]

[tool.ruff]
line-length = 120
""",
        encoding="utf-8",
    )

    r1 = resolve_requirements(pyproject_file=pyp1)
    r2 = resolve_requirements(pyproject_file=pyp2)
    assert r1.content == r2.content

    h1 = compute_cache_hash(
        requirements_content=r1.content.encode("utf-8"),
        target_runtime="python3.12",
        target_architecture="x86_64",
        slim_layer=True,
        strip_binaries=True,
        prune_tests=True,
        prune_dist_info=False,
        exclude_patterns=[],
    )
    h2 = compute_cache_hash(
        requirements_content=r2.content.encode("utf-8"),
        target_runtime="python3.12",
        target_architecture="x86_64",
        slim_layer=True,
        strip_binaries=True,
        prune_tests=True,
        prune_dist_info=False,
        exclude_patterns=[],
    )
    assert h1 == h2
