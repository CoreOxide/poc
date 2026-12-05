import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

import boto3

try:
    from . import analyzer
except ImportError:  # pragma: no cover - flat Lambda /var/task layout
    import analyzer  # type: ignore[no-redef]

try:
    from . import slimmer
except ImportError:  # pragma: no cover - flat Lambda /var/task layout
    import slimmer  # type: ignore[no-redef]

try:
    from . import package_auth
except ImportError:  # pragma: no cover - flat Lambda /var/task layout
    import package_auth  # type: ignore[no-redef]

_REQUIREMENTS_FILE = Path("/var/task/requirements.txt")
_BUILD_ROOT = Path("/tmp/build")
_ZIP_BASE = Path("/tmp/deps")
_ZIP_PATH = _ZIP_BASE.with_suffix(".zip")
_REPORT_PATH = Path("/tmp/layer-analysis.html")
_WHEELHOUSE_DIR = Path("/tmp/wheelhouse")

_BUNDLED_UV = Path("/var/task/bin/uv")
_WARM_UV_DIR = Path("/tmp/uv_tool")
_WARM_UV_BIN = _WARM_UV_DIR / "bin" / "uv"
_STAGE_UV_DIR = Path("/tmp/uv_bin")
_STAGE_UV_BIN = _STAGE_UV_DIR / "uv"

_BUNDLED_STRIP = Path("/var/task/bin/strip")
_STAGE_STRIP_DIR = Path("/tmp/strip_bin")
_STAGE_STRIP_BIN = _STAGE_STRIP_DIR / "strip"


def _resolve_uv_binary(
    uv_package_spec: str,
    install_config: Optional[package_auth.PackageInstallConfig] = None,
) -> Path:
    """
    Locate or bootstrap the `uv` executable.

    1. Checks if `uv` is bundled in the staged Lambda asset (`_BUNDLED_UV`).
       If present, copies it to `/tmp/uv_bin/uv` and sets executable permissions.
    2. Checks if `uv` was already installed in `/tmp` from a previous warm invocation.
    3. If not found, bootstraps `uv` via `pip install <uv_package_spec>` into `/tmp/uv_tool`.
    """
    if _BUNDLED_UV.is_file():
        if not _STAGE_UV_BIN.is_file():
            _STAGE_UV_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copy(_BUNDLED_UV, _STAGE_UV_BIN)
            try:
                _STAGE_UV_BIN.chmod(0o755)
            except OSError:
                pass
        return _STAGE_UV_BIN

    if _WARM_UV_BIN.is_file():
        return _WARM_UV_BIN

    win_uv = _WARM_UV_DIR / "Scripts" / "uv.exe"
    if win_uv.is_file():
        return win_uv

    _WARM_UV_DIR.mkdir(parents=True, exist_ok=True)
    pip_env = {
        **os.environ,
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "HOME": "/tmp",
    }
    if install_config is not None:
        pip_env.update(install_config.pip_env_overrides)
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "install",
        uv_package_spec,
        "-t",
        str(_WARM_UV_DIR),
        "--no-cache-dir",
        "--only-binary",
        ":all:",
    ]
    if install_config is not None:
        cmd.extend(install_config.cli_args)
    subprocess.run(cmd, check=True, env=pip_env)

    if _WARM_UV_BIN.is_file():
        try:
            _WARM_UV_BIN.chmod(0o755)
        except OSError:
            pass
        return _WARM_UV_BIN

    if win_uv.is_file():
        return win_uv

    for cand in _WARM_UV_DIR.glob("**/uv*"):
        if cand.is_file() and cand.stem == "uv":
            try:
                cand.chmod(0o755)
            except OSError:
                pass
            return cand

    raise RuntimeError(f"uv executable not found in {_WARM_UV_DIR} after pip install")


def _run_uv_install(
    uv_bin: Path,
    target: Path,
    install_config: Optional[package_auth.PackageInstallConfig] = None,
) -> None:
    """Run `uv pip install` inside Lambda with matching Python runtime."""
    uv_env = {
        **os.environ,
        "HOME": "/tmp",
        "UV_CACHE_DIR": "/tmp/.uv_cache",
    }
    if install_config is not None:
        uv_env.update(install_config.uv_env_overrides)
    cmd = [
        str(uv_bin),
        "pip",
        "install",
        "-r",
        str(_REQUIREMENTS_FILE),
        "--target",
        str(target),
        "--python",
        sys.executable,
        "--no-cache",
        "--only-binary",
        ":all:",
    ]
    if install_config is not None:
        cmd.extend(install_config.cli_args)
    subprocess.run(cmd, check=True, env=uv_env)


def _run_pip_install(
    target: Path,
    install_config: Optional[package_auth.PackageInstallConfig] = None,
) -> None:
    """Run standard `pip install` inside Lambda."""
    pip_env = {
        **os.environ,
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "HOME": "/tmp",
    }
    if install_config is not None:
        pip_env.update(install_config.pip_env_overrides)
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "-r",
        str(_REQUIREMENTS_FILE),
        "-t",
        str(target),
        "--no-cache-dir",
        "--only-binary",
        ":all:",
    ]
    if install_config is not None:
        cmd.extend(install_config.cli_args)
    subprocess.run(cmd, check=True, env=pip_env)


def _parse_bool_env(name: str, default: str) -> bool:
    return os.environ.get(name, default).lower() in ("1", "true", "yes")


def _parse_exclude_patterns(raw: str) -> list[str]:
    parsed = json.loads(raw)
    if not isinstance(parsed, list) or not all(isinstance(p, str) for p in parsed):
        raise ValueError(
            f"EXCLUDE_PATTERNS must be a JSON array of strings, got {type(parsed).__name__}"
        )
    return parsed


def _s3_object_size(s3_client, bucket: str, key: str) -> Optional[int]:
    """Return object size in bytes via S3 ``head_object``, or ``None`` on 404."""
    try:
        resp = s3_client.head_object(Bucket=bucket, Key=key)
    except Exception as exc:
        response = getattr(exc, "response", None)
        if isinstance(response, dict):
            code = str(response.get("Error", {}).get("Code", ""))
            status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code in ("404", "NoSuchKey", "NotFound") or status == 404:
                return None
        raise
    return int(resp.get("ContentLength", 0))


def handler(event, context):
    """
    Lambda entry point. Installs the bundled requirements.txt into a layer-shaped
    directory, optionally slims & strips binaries, zips it, and uploads to S3 at
    the bucket/key supplied via environment.

    :param event: Lambda invocation event (unused).
    :param context: Lambda context (unused).
    :return: `{"bucket": ..., "key": ..., "size": <bytes>, "engine": <str>, "slim": <dict>}`.
    """
    bucket_name = os.environ["BUCKET_NAME"]
    object_key = os.environ["OBJECT_KEY"]
    build_engine = os.environ.get("BUILD_ENGINE", "uv").lower()
    uv_package_spec = os.environ.get("UV_PACKAGE_SPEC", "uv")
    fallback_to_pip = _parse_bool_env("FALLBACK_TO_PIP", "1")
    slim_layer = _parse_bool_env("SLIM_LAYER", "1")
    strip_binaries = _parse_bool_env("STRIP_BINARIES", "1")
    prune_tests = _parse_bool_env("PRUNE_TESTS", "1")
    prune_dist_info = _parse_bool_env("PRUNE_DIST_INFO", "0")
    exclude_patterns = _parse_exclude_patterns(os.environ.get("EXCLUDE_PATTERNS", "[]"))
    generate_size_report = _parse_bool_env("GENERATE_SIZE_REPORT", "0")
    report_object_key = os.environ.get("REPORT_OBJECT_KEY", "")
    target_runtime = os.environ.get("TARGET_RUNTIME", "")
    target_architecture = os.environ.get("TARGET_ARCHITECTURE", "")

    enable_cache = _parse_bool_env("ENABLE_CACHE", "0")
    force_rebuild = _parse_bool_env("FORCE_REBUILD", "0")
    cache_hash = os.environ.get("CACHE_HASH", "")
    cache_bucket = os.environ.get("CACHE_BUCKET_NAME", bucket_name)
    cache_object_key = os.environ.get("CACHE_OBJECT_KEY", "")
    cache_report_key = os.environ.get("CACHE_REPORT_OBJECT_KEY", "")
    should_report = generate_size_report and bool(report_object_key)

    start_time = time.monotonic()
    s3_client = None

    if enable_cache and not force_rebuild and cache_object_key:
        s3_client = boto3.client("s3")
        cached_zip_size = _s3_object_size(s3_client, cache_bucket, cache_object_key)
        if cached_zip_size is not None:
            report_ok = True
            if should_report and cache_report_key:
                if _s3_object_size(s3_client, cache_bucket, cache_report_key) is None:
                    report_ok = False
                    print(
                        f"[INFO] Cache partial hit ({cache_hash[:16]}): "
                        "zip exists but HTML report is missing; rebuilding..."
                    )
            if report_ok:
                if (cache_bucket, cache_object_key) != (bucket_name, object_key):
                    s3_client.copy_object(
                        CopySource={"Bucket": cache_bucket, "Key": cache_object_key},
                        Bucket=bucket_name,
                        Key=object_key,
                    )
                if (
                    should_report
                    and cache_report_key
                    and (cache_bucket, cache_report_key)
                    != (bucket_name, report_object_key)
                ):
                    s3_client.copy_object(
                        CopySource={"Bucket": cache_bucket, "Key": cache_report_key},
                        Bucket=bucket_name,
                        Key=report_object_key,
                    )
                elapsed_ms = round((time.monotonic() - start_time) * 1000, 1)
                print(
                    f"[INFO] Cache HIT ({cache_hash[:16]}): "
                    f"s3://{cache_bucket}/{cache_object_key} "
                    f"({cached_zip_size} bytes) in {elapsed_ms} ms - skipped dependency build"
                )
                hit_result = {
                    "bucket": bucket_name,
                    "key": object_key,
                    "size": cached_zip_size,
                    "engine": "cache",
                    "cache_hit": True,
                    "cache_hash": cache_hash,
                    "cache_bucket": cache_bucket,
                    "cache_key": cache_object_key,
                    "duration_ms": elapsed_ms,
                }
                if should_report:
                    hit_result["report_key"] = report_object_key
                return hit_result
        else:
            print(
                f"[INFO] Cache MISS ({cache_hash[:16]}): "
                f"s3://{cache_bucket}/{cache_object_key} not found; building dependencies..."
            )
    elif enable_cache and force_rebuild and cache_object_key:
        print(
            f"[INFO] Force rebuild enabled ({cache_hash[:16]}): skipping cache lookup..."
        )

    # Warm-container reuse can leave previous installs on /tmp; start clean so the
    # produced zip reflects only the current requirements.txt.
    if _BUILD_ROOT.exists():
        shutil.rmtree(_BUILD_ROOT)
    target = _BUILD_ROOT / "python"
    target.mkdir(parents=True)

    install_config = package_auth.build_package_install_config(
        os.environ,
        wheelhouse_dir=_WHEELHOUSE_DIR,
        s3_client=s3_client,
    )

    used_engine = build_engine
    if build_engine == "uv":
        try:
            uv_bin = _resolve_uv_binary(uv_package_spec, install_config=install_config)
            _run_uv_install(uv_bin, target, install_config=install_config)
        except Exception as e:
            if fallback_to_pip:
                print(f"[WARN] uv build failed ({e}); falling back to standard pip install")
                if target.exists():
                    shutil.rmtree(target)
                target.mkdir(parents=True)
                _run_pip_install(target, install_config=install_config)
                used_engine = "pip"
            else:
                raise
    elif build_engine == "pip":
        _run_pip_install(target, install_config=install_config)
    else:
        raise ValueError(f"Unsupported BUILD_ENGINE: {build_engine}")

    if not any(target.iterdir()):
        raise RuntimeError(
            "pip install produced no files; requirements.txt is empty or matched no packages"
        )

    if slim_layer:
        slim_stats = slimmer.slim_directory(
            target,
            strip_binaries=strip_binaries,
            prune_tests=prune_tests,
            prune_dist_info=prune_dist_info,
            exclude_patterns=exclude_patterns,
            bundled_strip_path=_BUNDLED_STRIP,
            stage_strip_path=_STAGE_STRIP_BIN,
        )
    else:
        uncompressed_size = slimmer.calculate_dir_size(target)
        slim_stats = {
            "enabled": False,
            "uncompressed_before_bytes": uncompressed_size,
            "uncompressed_after_bytes": uncompressed_size,
            "saved_bytes": 0,
            "reduction_percent": 0.0,
            "binaries_stripped": 0,
            "strip_available": False,
            "breakdown_bytes": {
                "bytecode": 0,
                "tests": 0,
                "docs_and_meta": 0,
                "custom_excludes": 0,
                "stripped_binaries": 0,
            },
        }

    analysis = analyzer.analyze_directory(target) if should_report else None

    shutil.make_archive(str(_ZIP_BASE), "zip", root_dir=str(_BUILD_ROOT), base_dir="python")
    zip_size = _ZIP_PATH.stat().st_size

    if s3_client is None:
        s3_client = boto3.client("s3")

    if enable_cache and cache_hash:
        s3_client.upload_file(
            str(_ZIP_PATH),
            bucket_name,
            object_key,
            ExtraArgs={"Metadata": {"cache-hash": cache_hash}},
        )
    else:
        s3_client.upload_file(str(_ZIP_PATH), bucket_name, object_key)

    if (
        enable_cache
        and cache_object_key
        and (cache_bucket, cache_object_key) != (bucket_name, object_key)
    ):
        if cache_hash:
            s3_client.upload_file(
                str(_ZIP_PATH),
                cache_bucket,
                cache_object_key,
                ExtraArgs={"Metadata": {"cache-hash": cache_hash}},
            )
        else:
            s3_client.upload_file(str(_ZIP_PATH), cache_bucket, cache_object_key)

    result = {
        "bucket": bucket_name,
        "key": object_key,
        "size": zip_size,
        "engine": used_engine,
        "cache_hit": False,
        "slim": slim_stats,
    }
    if cache_hash:
        result["cache_hash"] = cache_hash
    if install_config.sources_metadata:
        result["package_sources"] = install_config.sources_metadata

    if should_report and analysis is not None:
        duration_sec = round(time.monotonic() - start_time, 2)
        html_report = analyzer.render_treemap_html(
            analysis,
            zip_bytes=zip_size,
            metadata={
                "runtime": target_runtime,
                "architecture": target_architecture,
                "engine": used_engine,
                "build_duration_sec": duration_sec,
                "bucket": bucket_name,
                "object_key": object_key,
            },
        )
        _REPORT_PATH.write_text(html_report, encoding="utf-8")
        s3_client.upload_file(
            str(_REPORT_PATH),
            bucket_name,
            report_object_key,
            ExtraArgs={"ContentType": "text/html; charset=utf-8"},
        )
        if (
            enable_cache
            and cache_report_key
            and (cache_bucket, cache_report_key) != (bucket_name, report_object_key)
        ):
            s3_client.upload_file(
                str(_REPORT_PATH),
                cache_bucket,
                cache_report_key,
                ExtraArgs={"ContentType": "text/html; charset=utf-8"},
            )
        unzipped_mb = analysis["total_unzipped_bytes"] / (1024 * 1024)
        zipped_mb = zip_size / (1024 * 1024)
        print(
            f"[INFO] Layer size: {unzipped_mb:.2f} MB unzipped "
            f"({analysis['quota_percent']}% of 250 MB limit), "
            f"{zipped_mb:.2f} MB zipped across {analysis['package_count']} packages. "
            f"Report: s3://{bucket_name}/{report_object_key} "
            f"(download: aws s3 cp s3://{bucket_name}/{report_object_key} ./layer-analysis.html)"
        )
        result["report_key"] = report_object_key
        result["unzipped_size"] = analysis["total_unzipped_bytes"]
        result["package_count"] = analysis["package_count"]

    return result
