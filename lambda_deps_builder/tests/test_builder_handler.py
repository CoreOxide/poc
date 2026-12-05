import importlib
import subprocess
import sys
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def fake_boto3(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Stub `boto3` so the handler module can be imported on the dev machine."""
    fake = MagicMock(name="boto3")
    monkeypatch.setitem(sys.modules, "boto3", fake)
    return fake


@pytest.fixture
def handler_module(fake_boto3: MagicMock):
    """Re-import the handler module fresh each test so module-level patches stick."""
    sys.modules.pop("lambda_deps_builder.builder_handler.package_auth", None)
    sys.modules.pop("lambda_deps_builder.builder_handler.handler", None)
    return importlib.import_module("lambda_deps_builder.builder_handler.handler")


def _patch_build_paths(
    monkeypatch: pytest.MonkeyPatch, handler_module, tmp_path: Path
) -> tuple[Path, Path, Path, Path]:
    build_root = tmp_path / "build"
    zip_base = tmp_path / "deps"
    zip_path = zip_base.with_suffix(".zip")
    warm_uv_dir = tmp_path / "uv_tool"
    warm_uv_bin = warm_uv_dir / "bin" / "uv"
    stage_uv_dir = tmp_path / "uv_bin"
    stage_uv_bin = stage_uv_dir / "uv"
    bundled_uv = tmp_path / "bundled_uv"
    report_path = tmp_path / "layer-analysis.html"
    bundled_strip = tmp_path / "bundled_strip"
    stage_strip_dir = tmp_path / "strip_bin"
    stage_strip_bin = stage_strip_dir / "strip"

    monkeypatch.setattr(handler_module, "_BUILD_ROOT", build_root)
    monkeypatch.setattr(handler_module, "_ZIP_BASE", zip_base)
    monkeypatch.setattr(handler_module, "_ZIP_PATH", zip_path)
    monkeypatch.setattr(handler_module, "_WARM_UV_DIR", warm_uv_dir)
    monkeypatch.setattr(handler_module, "_WARM_UV_BIN", warm_uv_bin)
    monkeypatch.setattr(handler_module, "_STAGE_UV_DIR", stage_uv_dir)
    monkeypatch.setattr(handler_module, "_STAGE_UV_BIN", stage_uv_bin)
    monkeypatch.setattr(handler_module, "_BUNDLED_UV", bundled_uv)
    monkeypatch.setattr(handler_module, "_REPORT_PATH", report_path)
    monkeypatch.setattr(handler_module, "_BUNDLED_STRIP", bundled_strip)
    monkeypatch.setattr(handler_module, "_STAGE_STRIP_DIR", stage_strip_dir)
    monkeypatch.setattr(handler_module, "_STAGE_STRIP_BIN", stage_strip_bin)
    return zip_path, warm_uv_bin, stage_uv_bin, bundled_uv


def _fake_run(
    cmd: list,
    check: bool,
    env: dict,
    *,
    fixture_files: dict,
    warm_uv_bin: Path,
):
    cmd_str = [str(c) for c in cmd]
    if "pip" in cmd_str and "install" in cmd_str and "-t" in cmd_str:
        target = Path(cmd_str[cmd_str.index("-t") + 1])
        target.mkdir(parents=True, exist_ok=True)
        if any("uv" in part for part in cmd_str[cmd_str.index("install") + 1 : cmd_str.index("-t")]):
            warm_uv_bin.parent.mkdir(parents=True, exist_ok=True)
            warm_uv_bin.write_text("#!/bin/sh\n")
        else:
            for relpath, content in fixture_files.items():
                f = target / relpath
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(content)
    elif "--target" in cmd_str:
        target = Path(cmd_str[cmd_str.index("--target") + 1])
        target.mkdir(parents=True, exist_ok=True)
        for relpath, content in fixture_files.items():
            f = target / relpath
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(content)

    class _Result:
        returncode = 0

    return _Result()


def test_handler_uses_uv_by_default_bootstraps_and_installs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    """Default BUILD_ENGINE='uv' bootstraps uv via pip, then runs uv pip install."""
    zip_path, warm_uv_bin, _, _ = _patch_build_paths(monkeypatch, handler_module, tmp_path)
    monkeypatch.setenv("BUCKET_NAME", "my-bucket")
    monkeypatch.setenv("OBJECT_KEY", "deps.zip")

    invocations: list[dict] = []

    def fake_subprocess_run(cmd, check, env):
        cmd_str = [str(c) for c in cmd]
        invocations.append({"cmd": cmd_str, "env": env})
        return _fake_run(
            cmd,
            check,
            env,
            fixture_files={"fakepkg/__init__.py": "OK\n"},
            warm_uv_bin=warm_uv_bin,
        )

    monkeypatch.setattr(handler_module.subprocess, "run", fake_subprocess_run)

    s3_client = MagicMock(name="s3_client")
    fake_boto3.client.return_value = s3_client

    result = handler_module.handler({}, None)

    # Invocations: 1. pip install uv, 2. uv pip install ...
    assert len(invocations) == 2
    assert "uv" in invocations[0]["cmd"]
    assert invocations[0]["cmd"][:4] == [sys.executable, "-m", "pip", "install"]

    uv_call = invocations[1]
    assert uv_call["cmd"][0] == str(warm_uv_bin)
    assert uv_call["cmd"][1:3] == ["pip", "install"]
    assert "--only-binary" in uv_call["cmd"] and ":all:" in uv_call["cmd"]
    assert "--no-cache" in uv_call["cmd"]
    assert "--python" in uv_call["cmd"] and sys.executable in uv_call["cmd"]
    assert uv_call["env"]["HOME"] == "/tmp"
    assert uv_call["env"]["UV_CACHE_DIR"] == "/tmp/.uv_cache"

    fake_boto3.client.assert_called_once_with("s3")
    s3_client.upload_file.assert_called_once_with(
        str(zip_path), "my-bucket", "deps.zip"
    )

    assert zip_path.is_file()
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
    assert any(n == "python/fakepkg/__init__.py" for n in names)
    assert all(n.startswith("python/") or n == "python/" for n in names)

    assert result["bucket"] == "my-bucket"
    assert result["key"] == "deps.zip"
    assert result["size"] == zip_path.stat().st_size
    assert result["engine"] == "uv"
    assert result["slim"]["enabled"] is True


def test_handler_reuses_warm_uv_binary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    """If uv is already installed in /tmp from warm container, pip install uv is skipped."""
    zip_path, warm_uv_bin, _, _ = _patch_build_paths(monkeypatch, handler_module, tmp_path)
    monkeypatch.setenv("BUCKET_NAME", "my-bucket")
    monkeypatch.setenv("OBJECT_KEY", "deps.zip")

    # Pre-create the warm uv binary
    warm_uv_bin.parent.mkdir(parents=True, exist_ok=True)
    warm_uv_bin.write_text("#!/bin/sh\n")

    invocations: list[dict] = []

    def fake_subprocess_run(cmd, check, env):
        cmd_str = [str(c) for c in cmd]
        invocations.append({"cmd": cmd_str, "env": env})
        return _fake_run(
            cmd,
            check,
            env,
            fixture_files={"freshpkg/__init__.py": "FRESH\n"},
            warm_uv_bin=warm_uv_bin,
        )

    monkeypatch.setattr(handler_module.subprocess, "run", fake_subprocess_run)
    fake_boto3.client.return_value = MagicMock()

    result = handler_module.handler({}, None)

    # Only 1 invocation (uv pip install) - no pip install uv!
    assert len(invocations) == 1
    assert invocations[0]["cmd"][0] == str(warm_uv_bin)
    assert result["engine"] == "uv"


def test_handler_uses_bundled_uv_binary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    """If uv binary is bundled in the Lambda asset, it is copied to /tmp and used."""
    zip_path, warm_uv_bin, stage_uv_bin, bundled_uv = _patch_build_paths(
        monkeypatch, handler_module, tmp_path
    )
    monkeypatch.setenv("BUCKET_NAME", "my-bucket")
    monkeypatch.setenv("OBJECT_KEY", "deps.zip")

    # Pre-create bundled uv
    bundled_uv.parent.mkdir(parents=True, exist_ok=True)
    bundled_uv.write_text("#!/bin/sh\n")

    invocations: list[dict] = []

    def fake_subprocess_run(cmd, check, env):
        cmd_str = [str(c) for c in cmd]
        invocations.append({"cmd": cmd_str, "env": env})
        return _fake_run(
            cmd,
            check,
            env,
            fixture_files={"bundledpkg/__init__.py": "OK\n"},
            warm_uv_bin=warm_uv_bin,
        )

    monkeypatch.setattr(handler_module.subprocess, "run", fake_subprocess_run)
    fake_boto3.client.return_value = MagicMock()

    result = handler_module.handler({}, None)

    assert stage_uv_bin.is_file()
    assert len(invocations) == 1
    assert invocations[0]["cmd"][0] == str(stage_uv_bin)
    assert result["engine"] == "uv"


def test_handler_falls_back_to_pip_on_uv_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    """When uv install fails and FALLBACK_TO_PIP is enabled, falls back to standard pip."""
    zip_path, warm_uv_bin, _, _ = _patch_build_paths(monkeypatch, handler_module, tmp_path)
    monkeypatch.setenv("BUCKET_NAME", "my-bucket")
    monkeypatch.setenv("OBJECT_KEY", "deps.zip")
    monkeypatch.setenv("FALLBACK_TO_PIP", "1")

    call_count = 0

    def fake_subprocess_run(cmd, check, env):
        nonlocal call_count
        call_count += 1
        cmd_str = [str(c) for c in cmd]
        # Fail when trying to install or run uv
        if "uv" in cmd_str:
            raise subprocess.CalledProcessError(1, cmd, output="uv error")
        # Succeed for standard pip fallback
        return _fake_run(
            cmd,
            check,
            env,
            fixture_files={"fallbackpkg/__init__.py": "OK\n"},
            warm_uv_bin=warm_uv_bin,
        )

    monkeypatch.setattr(handler_module.subprocess, "run", fake_subprocess_run)
    fake_boto3.client.return_value = MagicMock()

    result = handler_module.handler({}, None)

    assert result["engine"] == "pip"
    with zipfile.ZipFile(zip_path) as zf:
        assert "python/fallbackpkg/__init__.py" in zf.namelist()


def test_handler_raises_when_uv_fails_and_fallback_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    """When FALLBACK_TO_PIP is '0' and uv fails, raises immediately without fallback."""
    _patch_build_paths(monkeypatch, handler_module, tmp_path)
    monkeypatch.setenv("BUCKET_NAME", "my-bucket")
    monkeypatch.setenv("OBJECT_KEY", "deps.zip")
    monkeypatch.setenv("FALLBACK_TO_PIP", "0")

    def fake_subprocess_run(cmd, check, env):
        raise subprocess.CalledProcessError(1, cmd, output="uv bootstrap failed")

    monkeypatch.setattr(handler_module.subprocess, "run", fake_subprocess_run)
    fake_boto3.client.return_value = MagicMock()

    with pytest.raises(subprocess.CalledProcessError):
        handler_module.handler({}, None)


def test_handler_respects_pip_engine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    """When BUILD_ENGINE='pip', uses standard pip install directly without uv."""
    zip_path, warm_uv_bin, _, _ = _patch_build_paths(monkeypatch, handler_module, tmp_path)
    monkeypatch.setenv("BUCKET_NAME", "my-bucket")
    monkeypatch.setenv("OBJECT_KEY", "deps.zip")
    monkeypatch.setenv("BUILD_ENGINE", "pip")

    invocations: list[dict] = []

    def fake_subprocess_run(cmd, check, env):
        cmd_str = [str(c) for c in cmd]
        invocations.append({"cmd": cmd_str, "env": env})
        return _fake_run(
            cmd,
            check,
            env,
            fixture_files={"pippkg/__init__.py": "OK\n"},
            warm_uv_bin=warm_uv_bin,
        )

    monkeypatch.setattr(handler_module.subprocess, "run", fake_subprocess_run)
    fake_boto3.client.return_value = MagicMock()

    result = handler_module.handler({}, None)

    assert len(invocations) == 1
    assert invocations[0]["cmd"][:4] == [sys.executable, "-m", "pip", "install"]
    assert "-t" in invocations[0]["cmd"]
    assert result["engine"] == "pip"


def test_handler_clears_stale_build_dir_on_warm_invocation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    """A pre-existing /tmp/build from a previous warm invocation must be wiped before install."""
    zip_path, warm_uv_bin, _, _ = _patch_build_paths(monkeypatch, handler_module, tmp_path)
    monkeypatch.setenv("BUCKET_NAME", "b")
    monkeypatch.setenv("OBJECT_KEY", "k")
    monkeypatch.setenv("BUILD_ENGINE", "pip")

    stale_dir = tmp_path / "build" / "python" / "stalepkg"
    stale_dir.mkdir(parents=True)
    (stale_dir / "__init__.py").write_text("STALE\n")

    def fake_run(cmd, check, env):
        return _fake_run(
            cmd,
            check,
            env,
            fixture_files={"freshpkg/__init__.py": "FRESH\n"},
            warm_uv_bin=warm_uv_bin,
        )

    monkeypatch.setattr(handler_module.subprocess, "run", fake_run)
    fake_boto3.client.return_value = MagicMock()

    handler_module.handler({}, None)

    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
    assert "python/freshpkg/__init__.py" in names
    assert not any("stalepkg" in n for n in names), (
        f"stale package leaked into new layer: {names}"
    )


def test_handler_fails_loudly_on_empty_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    """Empty requirements.txt => empty install => RuntimeError, not a silently empty layer."""
    _, warm_uv_bin, _, _ = _patch_build_paths(monkeypatch, handler_module, tmp_path)
    monkeypatch.setenv("BUCKET_NAME", "b")
    monkeypatch.setenv("OBJECT_KEY", "k")
    monkeypatch.setenv("BUILD_ENGINE", "pip")

    def fake_run(cmd, check, env):
        return _fake_run(cmd, check, env, fixture_files={}, warm_uv_bin=warm_uv_bin)

    monkeypatch.setattr(handler_module.subprocess, "run", fake_run)
    s3_client = MagicMock()
    fake_boto3.client.return_value = s3_client

    with pytest.raises(RuntimeError, match="produced no files"):
        handler_module.handler({}, None)
    s3_client.upload_file.assert_not_called()


def test_handler_raises_when_env_vars_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    _patch_build_paths(monkeypatch, handler_module, tmp_path)
    monkeypatch.delenv("BUCKET_NAME", raising=False)
    monkeypatch.delenv("OBJECT_KEY", raising=False)

    with pytest.raises(KeyError):
        handler_module.handler({}, None)


def test_handler_generates_and_uploads_size_report_when_enabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    zip_path, warm_uv_bin, _, _ = _patch_build_paths(monkeypatch, handler_module, tmp_path)
    monkeypatch.setenv("BUCKET_NAME", "my-bucket")
    monkeypatch.setenv("OBJECT_KEY", "deps.zip")
    monkeypatch.setenv("BUILD_ENGINE", "pip")
    monkeypatch.setenv("GENERATE_SIZE_REPORT", "1")
    monkeypatch.setenv("REPORT_OBJECT_KEY", "layer-analysis.html")
    monkeypatch.setenv("TARGET_RUNTIME", "python3.12")
    monkeypatch.setenv("TARGET_ARCHITECTURE", "x86_64")

    def fake_run(cmd, check, env):
        return _fake_run(
            cmd,
            check,
            env,
            fixture_files={
                "demo_pkg/__init__.py": "OK\n",
                "demo_pkg-1.2.3.dist-info/METADATA": "Name: demo-pkg\nVersion: 1.2.3\n",
                "demo_pkg-1.2.3.dist-info/RECORD": "demo_pkg/__init__.py,,\n",
            },
            warm_uv_bin=warm_uv_bin,
        )

    monkeypatch.setattr(handler_module.subprocess, "run", fake_run)
    s3_client = MagicMock(name="s3_client")
    fake_boto3.client.return_value = s3_client

    result = handler_module.handler({}, None)

    assert s3_client.upload_file.call_count == 2
    s3_client.upload_file.assert_any_call(str(zip_path), "my-bucket", "deps.zip")
    report_path = tmp_path / "layer-analysis.html"
    s3_client.upload_file.assert_any_call(
        str(report_path),
        "my-bucket",
        "layer-analysis.html",
        ExtraArgs={"ContentType": "text/html; charset=utf-8"},
    )
    assert report_path.is_file()
    html_text = report_path.read_text(encoding="utf-8")
    assert html_text.startswith("<!DOCTYPE html>")
    assert "demo-pkg" in html_text
    assert result["report_key"] == "layer-analysis.html"
    assert result["unzipped_size"] > 0
    assert result["package_count"] == 1


def test_handler_skips_size_report_when_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    zip_path, warm_uv_bin, _, _ = _patch_build_paths(monkeypatch, handler_module, tmp_path)
    monkeypatch.setenv("BUCKET_NAME", "my-bucket")
    monkeypatch.setenv("OBJECT_KEY", "deps.zip")
    monkeypatch.setenv("BUILD_ENGINE", "pip")
    monkeypatch.setenv("GENERATE_SIZE_REPORT", "0")
    monkeypatch.setenv("REPORT_OBJECT_KEY", "layer-analysis.html")

    def fake_run(cmd, check, env):
        return _fake_run(
            cmd,
            check,
            env,
            fixture_files={"fakepkg/__init__.py": "OK\n"},
            warm_uv_bin=warm_uv_bin,
        )

    monkeypatch.setattr(handler_module.subprocess, "run", fake_run)
    s3_client = MagicMock(name="s3_client")
    fake_boto3.client.return_value = s3_client

    result = handler_module.handler({}, None)

    s3_client.upload_file.assert_called_once_with(str(zip_path), "my-bucket", "deps.zip")
    assert "report_key" not in result
    assert not (tmp_path / "layer-analysis.html").exists()


def test_handler_slims_layer_by_default_and_respects_exclude_patterns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    zip_path, warm_uv_bin, _, _ = _patch_build_paths(monkeypatch, handler_module, tmp_path)
    monkeypatch.setenv("BUCKET_NAME", "b")
    monkeypatch.setenv("OBJECT_KEY", "k")
    monkeypatch.setenv("BUILD_ENGINE", "pip")
    monkeypatch.setenv("EXCLUDE_PATTERNS", '["*.csv"]')

    def fake_run(cmd, check, env):
        return _fake_run(
            cmd,
            check,
            env,
            fixture_files={
                "pkg/__init__.py": "OK\n",
                "pkg/__pycache__/mod.cpython-312.pyc": "BYTECODE",
                "pkg/tests/test_pkg.py": "TEST",
                "pkg/data.csv": "a,b,c\n",
            },
            warm_uv_bin=warm_uv_bin,
        )

    monkeypatch.setattr(handler_module.subprocess, "run", fake_run)
    fake_boto3.client.return_value = MagicMock()

    result = handler_module.handler({}, None)

    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())

    assert "python/pkg/__init__.py" in names
    assert not any("__pycache__" in n for n in names)
    assert not any("/tests/" in n for n in names)
    assert not any(n.endswith("data.csv") for n in names)
    assert result["slim"]["enabled"] is True
    assert result["slim"]["saved_bytes"] > 0


def test_handler_skips_slimming_when_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    zip_path, warm_uv_bin, _, _ = _patch_build_paths(monkeypatch, handler_module, tmp_path)
    monkeypatch.setenv("BUCKET_NAME", "b")
    monkeypatch.setenv("OBJECT_KEY", "k")
    monkeypatch.setenv("BUILD_ENGINE", "pip")
    monkeypatch.setenv("SLIM_LAYER", "0")

    def fake_run(cmd, check, env):
        return _fake_run(
            cmd,
            check,
            env,
            fixture_files={
                "pkg/__init__.py": "OK\n",
                "pkg/__pycache__/mod.cpython-312.pyc": "BYTECODE",
                "pkg/tests/test_pkg.py": "TEST",
            },
            warm_uv_bin=warm_uv_bin,
        )

    monkeypatch.setattr(handler_module.subprocess, "run", fake_run)
    fake_boto3.client.return_value = MagicMock()

    result = handler_module.handler({}, None)

    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())

    assert "python/pkg/__pycache__/mod.cpython-312.pyc" in names
    assert "python/pkg/tests/test_pkg.py" in names
    assert result["slim"]["enabled"] is False
    assert result["slim"]["saved_bytes"] == 0


def _make_s3_404_error():
    err = Exception("Not Found")
    err.response = {
        "Error": {"Code": "404", "Message": "Not Found"},
        "ResponseMetadata": {"HTTPStatusCode": 404},
    }
    return err


def test_handler_cache_hit_same_bucket_zero_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    _patch_build_paths(monkeypatch, handler_module, tmp_path)
    monkeypatch.setenv("BUCKET_NAME", "cache-bucket")
    monkeypatch.setenv("OBJECT_KEY", "cache/python3.12-x86_64-0123456789abcdef.zip")
    monkeypatch.setenv("ENABLE_CACHE", "1")
    monkeypatch.setenv("CACHE_HASH", "0123456789abcdef" * 4)
    monkeypatch.setenv("CACHE_BUCKET_NAME", "cache-bucket")
    monkeypatch.setenv(
        "CACHE_OBJECT_KEY", "cache/python3.12-x86_64-0123456789abcdef.zip"
    )
    monkeypatch.setenv("GENERATE_SIZE_REPORT", "1")
    monkeypatch.setenv(
        "REPORT_OBJECT_KEY", "cache/python3.12-x86_64-0123456789abcdef.html"
    )
    monkeypatch.setenv(
        "CACHE_REPORT_OBJECT_KEY", "cache/python3.12-x86_64-0123456789abcdef.html"
    )

    def fail_subprocess(*args, **kwargs):
        raise AssertionError("subprocess.run must not be called on cache hit")

    monkeypatch.setattr(handler_module.subprocess, "run", fail_subprocess)
    s3_client = MagicMock(name="s3_client")
    s3_client.head_object.side_effect = [
        {"ContentLength": 12345},
        {"ContentLength": 4567},
    ]
    fake_boto3.client.return_value = s3_client

    result = handler_module.handler({}, None)

    assert result["cache_hit"] is True
    assert result["engine"] == "cache"
    assert result["size"] == 12345
    assert result["report_key"] == "cache/python3.12-x86_64-0123456789abcdef.html"
    s3_client.copy_object.assert_not_called()
    s3_client.upload_file.assert_not_called()


def test_handler_cache_hit_cross_bucket_copies_zip_and_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    _patch_build_paths(monkeypatch, handler_module, tmp_path)
    monkeypatch.setenv("BUCKET_NAME", "stack-bucket")
    monkeypatch.setenv("OBJECT_KEY", "custom/layer.zip")
    monkeypatch.setenv("ENABLE_CACHE", "1")
    monkeypatch.setenv("CACHE_HASH", "abcdef0123456789" * 4)
    monkeypatch.setenv("CACHE_BUCKET_NAME", "global-cache")
    monkeypatch.setenv(
        "CACHE_OBJECT_KEY", "cache/python3.12-x86_64-abcdef0123456789.zip"
    )
    monkeypatch.setenv("GENERATE_SIZE_REPORT", "1")
    monkeypatch.setenv("REPORT_OBJECT_KEY", "custom/report.html")
    monkeypatch.setenv(
        "CACHE_REPORT_OBJECT_KEY", "cache/python3.12-x86_64-abcdef0123456789.html"
    )

    monkeypatch.setattr(
        handler_module.subprocess,
        "run",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not build")),
    )
    s3_client = MagicMock(name="s3_client")
    s3_client.head_object.side_effect = [
        {"ContentLength": 9999},
        {"ContentLength": 2222},
    ]
    fake_boto3.client.return_value = s3_client

    result = handler_module.handler({}, None)

    assert result["cache_hit"] is True
    assert result["engine"] == "cache"
    assert s3_client.copy_object.call_count == 2
    s3_client.copy_object.assert_any_call(
        CopySource={
            "Bucket": "global-cache",
            "Key": "cache/python3.12-x86_64-abcdef0123456789.zip",
        },
        Bucket="stack-bucket",
        Key="custom/layer.zip",
    )
    s3_client.copy_object.assert_any_call(
        CopySource={
            "Bucket": "global-cache",
            "Key": "cache/python3.12-x86_64-abcdef0123456789.html",
        },
        Bucket="stack-bucket",
        Key="custom/report.html",
    )
    s3_client.upload_file.assert_not_called()


def test_handler_cache_partial_hit_rebuilds_when_report_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    zip_path, warm_uv_bin, _, _ = _patch_build_paths(monkeypatch, handler_module, tmp_path)
    monkeypatch.setenv("BUCKET_NAME", "cache-bucket")
    monkeypatch.setenv("OBJECT_KEY", "cache/deps.zip")
    monkeypatch.setenv("BUILD_ENGINE", "pip")
    monkeypatch.setenv("ENABLE_CACHE", "1")
    monkeypatch.setenv("CACHE_HASH", "1111222233334444" * 4)
    monkeypatch.setenv("CACHE_BUCKET_NAME", "cache-bucket")
    monkeypatch.setenv("CACHE_OBJECT_KEY", "cache/deps.zip")
    monkeypatch.setenv("GENERATE_SIZE_REPORT", "1")
    monkeypatch.setenv("REPORT_OBJECT_KEY", "cache/deps.html")
    monkeypatch.setenv("CACHE_REPORT_OBJECT_KEY", "cache/deps.html")

    s3_client = MagicMock(name="s3_client")
    s3_client.head_object.side_effect = [
        {"ContentLength": 5555},
        _make_s3_404_error(),
    ]
    fake_boto3.client.return_value = s3_client

    monkeypatch.setattr(
        handler_module.subprocess,
        "run",
        lambda cmd, check, env: _fake_run(
            cmd, check, env, fixture_files={"pkg/__init__.py": "OK\n"}, warm_uv_bin=warm_uv_bin
        ),
    )

    result = handler_module.handler({}, None)

    assert result["cache_hit"] is False
    assert result["engine"] == "pip"
    assert s3_client.upload_file.call_count == 2


def test_handler_cache_miss_builds_and_populates_distinct_cache_bucket(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    zip_path, warm_uv_bin, _, _ = _patch_build_paths(monkeypatch, handler_module, tmp_path)
    monkeypatch.setenv("BUCKET_NAME", "stack-bucket")
    monkeypatch.setenv("OBJECT_KEY", "custom/layer.zip")
    monkeypatch.setenv("BUILD_ENGINE", "pip")
    monkeypatch.setenv("ENABLE_CACHE", "1")
    monkeypatch.setenv("CACHE_HASH", "deadbeef" * 8)
    monkeypatch.setenv("CACHE_BUCKET_NAME", "global-cache")
    monkeypatch.setenv("CACHE_OBJECT_KEY", "cache/layer.zip")

    s3_client = MagicMock(name="s3_client")
    s3_client.head_object.side_effect = _make_s3_404_error()
    fake_boto3.client.return_value = s3_client

    monkeypatch.setattr(
        handler_module.subprocess,
        "run",
        lambda cmd, check, env: _fake_run(
            cmd, check, env, fixture_files={"pkg/__init__.py": "OK\n"}, warm_uv_bin=warm_uv_bin
        ),
    )

    result = handler_module.handler({}, None)

    assert result["cache_hit"] is False
    assert result["cache_hash"] == "deadbeef" * 8
    assert s3_client.upload_file.call_count == 2
    s3_client.upload_file.assert_any_call(
        str(zip_path),
        "stack-bucket",
        "custom/layer.zip",
        ExtraArgs={"Metadata": {"cache-hash": "deadbeef" * 8}},
    )
    s3_client.upload_file.assert_any_call(
        str(zip_path),
        "global-cache",
        "cache/layer.zip",
        ExtraArgs={"Metadata": {"cache-hash": "deadbeef" * 8}},
    )


def test_handler_cache_403_error_propagates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    _patch_build_paths(monkeypatch, handler_module, tmp_path)
    monkeypatch.setenv("BUCKET_NAME", "cache-bucket")
    monkeypatch.setenv("OBJECT_KEY", "cache/deps.zip")
    monkeypatch.setenv("ENABLE_CACHE", "1")
    monkeypatch.setenv("CACHE_BUCKET_NAME", "cache-bucket")
    monkeypatch.setenv("CACHE_OBJECT_KEY", "cache/deps.zip")

    err = Exception("Access Denied")
    err.response = {
        "Error": {"Code": "403", "Message": "Forbidden"},
        "ResponseMetadata": {"HTTPStatusCode": 403},
    }
    s3_client = MagicMock(name="s3_client")
    s3_client.head_object.side_effect = err
    fake_boto3.client.return_value = s3_client

    with pytest.raises(Exception, match="Access Denied"):
        handler_module.handler({}, None)


def test_handler_force_rebuild_skips_cache_lookup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    zip_path, warm_uv_bin, _, _ = _patch_build_paths(monkeypatch, handler_module, tmp_path)
    monkeypatch.setenv("BUCKET_NAME", "cache-bucket")
    monkeypatch.setenv("OBJECT_KEY", "cache/deps.zip")
    monkeypatch.setenv("BUILD_ENGINE", "pip")
    monkeypatch.setenv("ENABLE_CACHE", "1")
    monkeypatch.setenv("FORCE_REBUILD", "1")
    monkeypatch.setenv("CACHE_HASH", "facefeed" * 8)
    monkeypatch.setenv("CACHE_BUCKET_NAME", "cache-bucket")
    monkeypatch.setenv("CACHE_OBJECT_KEY", "cache/deps.zip")

    s3_client = MagicMock(name="s3_client")
    fake_boto3.client.return_value = s3_client

    monkeypatch.setattr(
        handler_module.subprocess,
        "run",
        lambda cmd, check, env: _fake_run(
            cmd, check, env, fixture_files={"pkg/__init__.py": "OK\n"}, warm_uv_bin=warm_uv_bin
        ),
    )

    result = handler_module.handler({}, None)

    s3_client.head_object.assert_not_called()
    assert result["cache_hit"] is False
    assert result["engine"] == "pip"



def test_handler_propagates_codeartifact_and_wheelhouse_to_uv_bootstrap_and_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    _, warm_uv_bin, _, _ = _patch_build_paths(monkeypatch, handler_module, tmp_path)
    wheelhouse_dir = tmp_path / "wheelhouse"
    monkeypatch.setattr(handler_module, "_WHEELHOUSE_DIR", wheelhouse_dir)
    monkeypatch.setenv("BUCKET_NAME", "my-bucket")
    monkeypatch.setenv("OBJECT_KEY", "deps.zip")
    monkeypatch.setenv(
        "CODEARTIFACT_REPOSITORY_ARN",
        "arn:aws:codeartifact:us-east-1:123456789012:repository/my-dom/my-repo",
    )
    monkeypatch.setenv("WHEELHOUSE_BUCKET", "wh-bucket")
    monkeypatch.setenv("WHEELHOUSE_PREFIX", "wheels/")

    ca_client = MagicMock(name="codeartifact")
    ca_client.get_authorization_token.return_value = {"authorizationToken": "ca-tok-xyz"}
    ca_client.get_repository_endpoint.return_value = {
        "repositoryEndpoint": "https://my-dom-123.d.codeartifact.us-east-1.amazonaws.com/pypi/my-repo/"
    }

    s3_client = MagicMock(name="s3_client")
    paginator = MagicMock()
    paginator.paginate.return_value = [{"Contents": [{"Key": "wheels/pkg-1.0-py3-none-any.whl"}]}]
    s3_client.get_paginator.return_value = paginator

    def client_factory(service: str, **kwargs):
        if service == "s3":
            return s3_client
        if service == "codeartifact":
            return ca_client
        raise AssertionError(f"Unexpected boto3 client: {service}")

    fake_boto3.client.side_effect = client_factory
    monkeypatch.setattr(handler_module.package_auth, "boto3", fake_boto3)

    invocations: list[dict] = []

    def fake_subprocess_run(cmd, check, env):
        cmd_str = [str(c) for c in cmd]
        invocations.append({"cmd": cmd_str, "env": env})
        return _fake_run(
            cmd,
            check,
            env,
            fixture_files={"privpkg/__init__.py": "OK\n"},
            warm_uv_bin=warm_uv_bin,
        )

    monkeypatch.setattr(handler_module.subprocess, "run", fake_subprocess_run)

    result = handler_module.handler({}, None)

    assert len(invocations) == 2
    pip_bootstrap, uv_install = invocations
    expected_index = (
        "https://aws:ca-tok-xyz@my-dom-123.d.codeartifact.us-east-1.amazonaws.com/pypi/my-repo/simple/"
    )
    assert pip_bootstrap["env"]["PIP_INDEX_URL"] == expected_index
    assert uv_install["env"]["UV_INDEX_URL"] == expected_index
    assert "--find-links" in pip_bootstrap["cmd"]
    assert str(wheelhouse_dir) in pip_bootstrap["cmd"]
    assert "--find-links" in uv_install["cmd"]
    assert str(wheelhouse_dir) in uv_install["cmd"]
    assert all("ca-tok-xyz" not in arg for inv in invocations for arg in inv["cmd"])
    assert result["package_sources"]["codeartifact"]["domain"] == "my-dom"
    assert result["package_sources"]["wheelhouse"]["wheel_count"] == 1


def test_handler_cache_hit_skips_codeartifact_and_wheelhouse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_boto3: MagicMock,
    handler_module,
) -> None:
    _patch_build_paths(monkeypatch, handler_module, tmp_path)
    monkeypatch.setenv("BUCKET_NAME", "cache-bucket")
    monkeypatch.setenv("OBJECT_KEY", "cache/deps.zip")
    monkeypatch.setenv("ENABLE_CACHE", "1")
    monkeypatch.setenv("CACHE_BUCKET_NAME", "cache-bucket")
    monkeypatch.setenv("CACHE_OBJECT_KEY", "cache/deps.zip")
    monkeypatch.setenv(
        "CODEARTIFACT_REPOSITORY_ARN",
        "arn:aws:codeartifact:us-east-1:123456789012:repository/my-dom/my-repo",
    )
    monkeypatch.setenv("WHEELHOUSE_BUCKET", "wh-bucket")

    s3_client = MagicMock(name="s3_client")
    s3_client.head_object.return_value = {"ContentLength": 42}
    fake_boto3.client.return_value = s3_client

    result = handler_module.handler({}, None)

    assert result["cache_hit"] is True
    fake_boto3.client.assert_called_once_with("s3")
    s3_client.get_paginator.assert_not_called()
