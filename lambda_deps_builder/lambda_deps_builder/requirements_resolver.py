from __future__ import annotations

import re
import tomllib
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Literal, Optional, Set, Tuple

SourceType = Literal["requirements.txt", "pyproject.toml", "poetry.lock", "uv.lock"]

_PEP440_PREFIXES = ("==", "!=", ">=", "<=", "~=", "===", ">", "<")
_NAME_SPLIT_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")


@dataclass(frozen=True)
class ResolvedRequirements:
    """Canonical requirements resolution result produced at CDK synth time."""

    content: str
    source_type: SourceType
    requirements: List[str]


def _normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _format_requirements(reqs: Iterable[str]) -> Tuple[List[str], str]:
    unique = sorted({r.strip() for r in reqs if r and r.strip()}, key=str.lower)
    content = "\n".join(unique) + ("\n" if unique else "")
    return unique, content


def _combine_markers_and(m1: Optional[str], m2: Optional[str]) -> Optional[str]:
    if not m1:
        return m2
    if not m2:
        return m1
    if m1 == m2:
        return m1
    return f"({m1}) and ({m2})"


def _combine_markers_or(markers: List[Optional[str]]) -> Optional[str]:
    if not markers or any(m is None or m == "" for m in markers):
        return None
    unique = sorted({m for m in markers if m})
    if len(unique) == 1:
        return unique[0]
    return " or ".join(f"({m})" for m in unique)


def _poetry_clause_to_pep440(clause: str) -> Optional[str]:
    clause = clause.strip()
    if not clause or clause == "*":
        return None

    if clause.startswith(_PEP440_PREFIXES):
        return clause

    if clause.startswith("^"):
        ver = clause[1:].strip()
        parts = [int(p) for p in ver.split(".") if p.isdigit()]
        if not parts:
            raise ValueError(f"Unsupported Poetry caret constraint: {clause!r}")
        if len(parts) == 1:
            upper = f"{parts[0] + 1}"
        elif parts[0] > 0:
            upper = f"{parts[0] + 1}" + (".0" * (len(parts) - 1))
        elif parts[1] > 0:
            upper = f"0.{parts[1] + 1}" + (".0" * max(0, len(parts) - 2))
        elif len(parts) >= 3:
            upper = f"0.0.{parts[2] + 1}"
        else:
            upper = f"0.1"
        return f">={ver},<{upper}"

    if clause.startswith("~"):
        ver = clause[1:].strip()
        parts = [int(p) for p in ver.split(".") if p.isdigit()]
        if not parts:
            raise ValueError(f"Unsupported Poetry tilde constraint: {clause!r}")
        if len(parts) == 1:
            upper = f"{parts[0] + 1}.0.0"
        else:
            upper = f"{parts[0]}.{parts[1] + 1}.0"
        return f">={ver},<{upper}"

    if "*" in clause:
        return f"=={clause}"

    return f"=={clause}"


def _poetry_version_to_pep440(spec: str) -> str:
    spec = spec.strip()
    if not spec or spec == "*":
        return ""
    clauses = [c.strip() for c in spec.split(",") if c.strip()]
    converted = [c for c in (_poetry_clause_to_pep440(cl) for cl in clauses) if c]
    return ",".join(converted)


def _poetry_python_to_marker(py_spec: str) -> str:
    pep440 = _poetry_version_to_pep440(py_spec)
    if not pep440:
        return ""
    parts = [c.strip() for c in pep440.split(",") if c.strip()]
    clauses = []
    for part in parts:
        for prefix in _PEP440_PREFIXES:
            if part.startswith(prefix):
                ver = part[len(prefix) :].strip()
                clauses.append(f'python_version {prefix} "{ver}"')
                break
    return " and ".join(clauses)


def _poetry_spec_to_pep508(name: str, spec: Any) -> Optional[str]:
    """Convert a single Poetry dependency spec (str or dict) to a PEP 508 string."""
    if isinstance(spec, str):
        ver = _poetry_version_to_pep440(spec)
        return f"{name}{ver}"

    if not isinstance(spec, dict):
        raise ValueError(f"Unsupported Poetry dependency spec for {name!r}: {spec!r}")

    if "path" in spec:
        raise ValueError(
            f"Local path dependency {name!r} ({spec['path']!r}) cannot be built inside AWS Lambda"
        )

    extras_list = spec.get("extras") or []
    extras_str = f"[{','.join(extras_list)}]" if extras_list else ""
    pkg_part = f"{name}{extras_str}"

    if "url" in spec:
        req = f"{pkg_part} @ {spec['url']}"
    elif "git" in spec:
        git_url = spec["git"]
        if not git_url.startswith("git+"):
            git_url = f"git+{git_url}"
        ref = spec.get("rev") or spec.get("tag") or spec.get("branch")
        if ref:
            git_url = f"{git_url}@{ref}"
        req = f"{pkg_part} @ {git_url}"
    else:
        ver = _poetry_version_to_pep440(str(spec.get("version", "*")))
        req = f"{pkg_part}{ver}"

    markers = spec.get("markers")
    py_marker = _poetry_python_to_marker(spec["python"]) if "python" in spec else None
    combined_marker = _combine_markers_and(markers, py_marker)
    if combined_marker:
        req = f"{req} ; {combined_marker}"
    return req


def _extract_poetry_entries(name: str, spec: Any) -> List[Tuple[str, bool]]:
    """Return list of (pep508_string, is_optional) for a Poetry dependency entry."""
    if isinstance(spec, list):
        results: List[Tuple[str, bool]] = []
        for item in spec:
            req = _poetry_spec_to_pep508(name, item)
            if req:
                results.append((req, bool(isinstance(item, dict) and item.get("optional", False))))
        return results

    is_optional = bool(isinstance(spec, dict) and spec.get("optional", False))
    req = _poetry_spec_to_pep508(name, spec)
    return [(req, is_optional)] if req else []


def _resolve_pep735_group(
    group_name: str,
    groups_table: Dict[str, Any],
    seen: Optional[Set[str]] = None,
) -> List[str]:
    if group_name not in groups_table:
        available = ", ".join(sorted(groups_table.keys())) or "<none>"
        raise ValueError(
            f"Unknown dependency group {group_name!r}; available groups: {available}"
        )
    active = set(seen or set())
    if group_name in active:
        raise ValueError(f"Circular include-group detected involving {group_name!r}")
    active.add(group_name)

    entries = groups_table[group_name]
    if not isinstance(entries, list):
        raise ValueError(f"Invalid [dependency-groups.{group_name}] format: expected list")

    reqs: List[str] = []
    for entry in entries:
        if isinstance(entry, str):
            reqs.append(entry)
        elif isinstance(entry, dict) and "include-group" in entry:
            reqs.extend(_resolve_pep735_group(entry["include-group"], groups_table, active))
        else:
            raise ValueError(f"Unsupported entry in [dependency-groups.{group_name}]: {entry!r}")
    return reqs


def parse_pyproject_toml(
    data: Dict[str, Any],
    *,
    dependency_groups: Optional[List[str]] = None,
    extras: Optional[List[str]] = None,
) -> List[str]:
    """Extract PEP 508 requirements from a parsed pyproject.toml dictionary."""
    project = data.get("project") or {}
    poetry = (data.get("tool") or {}).get("poetry") or {}

    reqs: List[str] = []

    # 1. Main dependencies
    poetry_optional_map: Dict[str, List[str]] = {}
    if isinstance(project.get("dependencies"), list):
        reqs.extend(str(r) for r in project["dependencies"])
    elif isinstance(poetry.get("dependencies"), dict):
        for pkg_name, spec in poetry["dependencies"].items():
            if pkg_name.lower() == "python":
                continue
            for req_str, is_opt in _extract_poetry_entries(pkg_name, spec):
                if is_opt:
                    poetry_optional_map.setdefault(_normalize_name(pkg_name), []).append(req_str)
                else:
                    reqs.append(req_str)

    # Also collect poetry optional dependencies if [tool.poetry.dependencies] is present alongside [project]
    if isinstance(project.get("dependencies"), list) and isinstance(poetry.get("dependencies"), dict):
        for pkg_name, spec in poetry["dependencies"].items():
            if pkg_name.lower() == "python":
                continue
            for req_str, is_opt in _extract_poetry_entries(pkg_name, spec):
                if is_opt:
                    poetry_optional_map.setdefault(_normalize_name(pkg_name), []).append(req_str)

    # 2. Extras ([project.optional-dependencies] and/or [tool.poetry.extras])
    if extras:
        pep621_extras = project.get("optional-dependencies") or {}
        poetry_extras = poetry.get("extras") or {}
        for extra in extras:
            matched = False
            if extra in pep621_extras:
                reqs.extend(str(r) for r in pep621_extras[extra])
                matched = True
            if extra in poetry_extras:
                for pkg_name in poetry_extras[extra]:
                    norm = _normalize_name(str(pkg_name))
                    if norm in poetry_optional_map:
                        reqs.extend(poetry_optional_map[norm])
                    else:
                        reqs.append(str(pkg_name))
                matched = True
            if not matched:
                available = sorted(set(pep621_extras.keys()) | set(poetry_extras.keys()))
                avail_str = ", ".join(available) if available else "<none>"
                raise ValueError(f"Unknown extra {extra!r}; available extras: {avail_str}")

    # 3. Dependency groups (PEP 735 [dependency-groups] and/or [tool.poetry.group.<g>.dependencies])
    if dependency_groups:
        pep735_groups = data.get("dependency-groups") or {}
        poetry_groups = poetry.get("group") or {}
        poetry_legacy_dev = poetry.get("dev-dependencies")

        for group in dependency_groups:
            matched = False
            if group in pep735_groups:
                reqs.extend(_resolve_pep735_group(group, pep735_groups))
                matched = True
            if group in poetry_groups and isinstance(poetry_groups[group], dict):
                group_deps = poetry_groups[group].get("dependencies") or {}
                for pkg_name, spec in group_deps.items():
                    if pkg_name.lower() == "python":
                        continue
                    for req_str, _ in _extract_poetry_entries(pkg_name, spec):
                        reqs.append(req_str)
                matched = True
            if group == "dev" and isinstance(poetry_legacy_dev, dict) and not matched:
                for pkg_name, spec in poetry_legacy_dev.items():
                    if pkg_name.lower() == "python":
                        continue
                    for req_str, _ in _extract_poetry_entries(pkg_name, spec):
                        reqs.append(req_str)
                matched = True
            if not matched:
                available = sorted(
                    set(pep735_groups.keys())
                    | set(poetry_groups.keys())
                    | ({"dev"} if isinstance(poetry_legacy_dev, dict) else set())
                )
                avail_str = ", ".join(available) if available else "<none>"
                raise ValueError(
                    f"Unknown dependency group {group!r}; available groups: {avail_str}"
                )

    formatted, _ = _format_requirements(reqs)
    return formatted


def _strip_poetry_extra_item(raw: str) -> str:
    match = _NAME_SPLIT_RE.match(raw.strip())
    if not match:
        raise ValueError(f"Invalid package name in poetry.lock extras: {raw!r}")
    return _normalize_name(match.group(1))


def _poetry_pkg_to_req(pkg: Dict[str, Any]) -> str:
    name = str(pkg["name"])
    source = pkg.get("source") or {}
    src_type = source.get("type")

    if src_type in ("directory", "file"):
        raise ValueError(
            f"Local {src_type} dependency {name!r} ({source.get('url')!r}) cannot be built inside AWS Lambda"
        )
    if src_type == "url":
        req = f"{name} @ {source['url']}"
    elif src_type == "git":
        git_url = source["url"]
        if not git_url.startswith("git+"):
            git_url = f"git+{git_url}"
        ref = source.get("resolved_reference") or source.get("reference")
        if ref:
            git_url = f"{git_url}@{ref}"
        req = f"{name} @ {git_url}"
    else:
        version = str(pkg["version"])
        req = f"{name}=={version}"

    markers = pkg.get("markers")
    if markers:
        req = f"{req} ; {markers}"
    return req


def parse_poetry_lock(
    data: Dict[str, Any],
    *,
    dependency_groups: Optional[List[str]] = None,
    extras: Optional[List[str]] = None,
) -> List[str]:
    """Extract pinned PEP 508 requirements from a parsed poetry.lock dictionary."""
    packages = data.get("package") or []
    if not isinstance(packages, list):
        raise ValueError("Invalid poetry.lock: expected [[package]] list")

    selected_groups = {"main"} | set(dependency_groups or [])

    # Validate requested groups if any non-main groups were requested
    if dependency_groups:
        available_groups: Set[str] = set()
        for pkg in packages:
            if "groups" in pkg and isinstance(pkg["groups"], list):
                available_groups.update(str(g) for g in pkg["groups"])
            elif "category" in pkg:
                available_groups.add(str(pkg["category"]))
        for group in dependency_groups:
            if group not in available_groups:
                avail_str = ", ".join(sorted(available_groups)) or "<none>"
                raise ValueError(
                    f"Unknown dependency group {group!r} in poetry.lock; available groups: {avail_str}"
                )

    pkg_by_norm: Dict[str, List[Dict[str, Any]]] = {}
    for pkg in packages:
        pkg_by_norm.setdefault(_normalize_name(str(pkg["name"])), []).append(pkg)

    # Resolve optional packages reachable from requested extras
    included_optional_names: Set[str] = set()
    if extras:
        lock_extras = data.get("extras") or {}
        queue: deque[str] = deque()
        for extra in extras:
            if extra not in lock_extras:
                avail_str = ", ".join(sorted(lock_extras.keys())) or "<none>"
                raise ValueError(
                    f"Unknown extra {extra!r} in poetry.lock; available extras: {avail_str}"
                )
            for item in lock_extras[extra]:
                norm = _strip_poetry_extra_item(str(item))
                if norm not in included_optional_names:
                    included_optional_names.add(norm)
                    queue.append(norm)

        while queue:
            cur = queue.popleft()
            for pkg in pkg_by_norm.get(cur, []):
                deps = pkg.get("dependencies") or {}
                for dep_name in deps.keys():
                    dep_norm = _normalize_name(str(dep_name))
                    if dep_norm not in included_optional_names:
                        included_optional_names.add(dep_norm)
                        queue.append(dep_norm)

    reqs: List[str] = []
    for pkg in packages:
        if "groups" in pkg and isinstance(pkg["groups"], list):
            pkg_groups = {str(g) for g in pkg["groups"]}
        else:
            pkg_groups = {str(pkg.get("category", "main"))}

        if not (pkg_groups & selected_groups):
            continue

        is_optional = bool(pkg.get("optional", False))
        norm_name = _normalize_name(str(pkg["name"]))
        if is_optional and norm_name not in included_optional_names:
            continue

        reqs.append(_poetry_pkg_to_req(pkg))

    formatted, _ = _format_requirements(reqs)
    return formatted


def _uv_pkg_to_req(pkg: Dict[str, Any], marker: Optional[str]) -> str:
    name = str(pkg["name"])
    source = pkg.get("source") or {}
    if "directory" in source or "editable" in source or "path" in source:
        loc = source.get("directory") or source.get("editable") or source.get("path")
        raise ValueError(
            f"Local path dependency {name!r} ({loc!r}) cannot be built inside AWS Lambda"
        )
    if "url" in source:
        req = f"{name} @ {source['url']}"
    elif "git" in source:
        git_url = source["git"]
        if not git_url.startswith("git+"):
            git_url = f"git+{git_url}"
        req = f"{name} @ {git_url}"
    else:
        version = str(pkg["version"])
        req = f"{name}=={version}"

    if marker:
        req = f"{req} ; {marker}"
    return req


def _is_uv_root_source(source: Dict[str, Any]) -> bool:
    return "virtual" in source or "editable" in source


def parse_uv_lock(
    data: Dict[str, Any],
    *,
    dependency_groups: Optional[List[str]] = None,
    extras: Optional[List[str]] = None,
) -> List[str]:
    """Extract pinned PEP 508 requirements from a parsed uv.lock dictionary."""
    packages = data.get("package") or []
    if not isinstance(packages, list):
        raise ValueError("Invalid uv.lock: expected [[package]] list")

    pkg_by_norm: Dict[str, List[Dict[str, Any]]] = {}
    root_pkgs: List[Dict[str, Any]] = []
    for pkg in packages:
        norm = _normalize_name(str(pkg["name"]))
        pkg_by_norm.setdefault(norm, []).append(pkg)
        source = pkg.get("source") or {}
        if _is_uv_root_source(source):
            root_pkgs.append(pkg)

    # Prefer the "." virtual/editable root if multiple exist
    roots: List[Dict[str, Any]] = [
        p
        for p in root_pkgs
        if (p.get("source") or {}).get("virtual") == "."
        or (p.get("source") or {}).get("editable") == "."
    ] or root_pkgs

    if not roots:
        # Standalone lockfile with no virtual/editable root: emit all registry packages
        if dependency_groups:
            raise ValueError(
                f"Unknown dependency group {dependency_groups[0]!r} in uv.lock; no workspace root found"
            )
        if extras:
            raise ValueError(
                f"Unknown extra {extras[0]!r} in uv.lock; no workspace root found"
            )
        reqs = [_uv_pkg_to_req(p, None) for p in packages]
        formatted, _ = _format_requirements(reqs)
        return formatted

    root_ids = {id(r) for r in roots}

    # BFS over dependency graph: state is (pkg_obj_id, tuple_of_requested_extras) -> list of path markers
    pkg_by_id: Dict[int, Dict[str, Any]] = {id(p): p for p in packages}
    node_markers: Dict[int, List[Optional[str]]] = {}
    visited_states: Set[Tuple[int, Tuple[str, ...], Optional[str]]] = set()
    queue: deque[Tuple[Dict[str, Any], Optional[str], Tuple[str, ...]]] = deque()

    def _enqueue_edges(
        edges: List[Dict[str, Any]],
        parent_marker: Optional[str],
    ) -> None:
        for edge in edges:
            dep_norm = _normalize_name(str(edge["name"]))
            edge_marker = _combine_markers_and(parent_marker, edge.get("marker"))
            dep_extras = tuple(sorted(str(e) for e in (edge.get("extra") or [])))
            candidates = pkg_by_norm.get(dep_norm, [])
            target_ver = edge.get("version")
            for cand in candidates:
                if target_ver and cand.get("version") != target_ver:
                    continue
                if id(cand) in root_ids:
                    continue
                state = (id(cand), dep_extras, edge_marker)
                if state not in visited_states:
                    visited_states.add(state)
                    queue.append((cand, edge_marker, dep_extras))

    for root in roots:
        _enqueue_edges(root.get("dependencies") or [], None)

        if extras:
            opt_deps = root.get("optional-dependencies") or {}
            for extra in extras:
                if extra not in opt_deps:
                    avail_str = ", ".join(sorted(opt_deps.keys())) or "<none>"
                    raise ValueError(
                        f"Unknown extra {extra!r} in uv.lock; available extras: {avail_str}"
                    )
                _enqueue_edges(opt_deps[extra] or [], None)

        if dependency_groups:
            dev_deps = root.get("dev-dependencies") or {}
            dep_groups = root.get("dependency-groups") or {}
            for group in dependency_groups:
                matched = False
                if group in dev_deps:
                    _enqueue_edges(dev_deps[group] or [], None)
                    matched = True
                if group in dep_groups:
                    _enqueue_edges(dep_groups[group] or [], None)
                    matched = True
                if not matched:
                    available = sorted(set(dev_deps.keys()) | set(dep_groups.keys()))
                    avail_str = ", ".join(available) or "<none>"
                    raise ValueError(
                        f"Unknown dependency group {group!r} in uv.lock; available groups: {avail_str}"
                    )

    while queue:
        pkg, marker, req_extras = queue.popleft()
        pid = id(pkg)
        node_markers.setdefault(pid, []).append(marker)

        _enqueue_edges(pkg.get("dependencies") or [], marker)
        if req_extras:
            pkg_opt = pkg.get("optional-dependencies") or {}
            for extra_name in req_extras:
                if extra_name in pkg_opt:
                    _enqueue_edges(pkg_opt[extra_name] or [], marker)

    reqs: List[str] = []
    for pid, markers_list in node_markers.items():
        pkg = pkg_by_id[pid]
        combined = _combine_markers_or(markers_list)
        reqs.append(_uv_pkg_to_req(pkg, combined))

    formatted, _ = _format_requirements(reqs)
    return formatted


def _detect_lockfile_format(data: Dict[str, Any], path: Path) -> Literal["poetry.lock", "uv.lock"]:
    metadata = data.get("metadata")
    if isinstance(metadata, dict) and ("lock-version" in metadata or "content-hash" in metadata):
        return "poetry.lock"

    if isinstance(data.get("version"), int) and (
        "requires-python" in data
        or any(
            isinstance(p, dict) and isinstance(p.get("source"), dict)
            for p in (data.get("package") or [])
        )
    ):
        return "uv.lock"

    packages = data.get("package") or []
    if isinstance(packages, list) and any(
        isinstance(p, dict) and ("python-versions" in p or "category" in p)
        for p in packages
    ):
        return "poetry.lock"

    name = path.name.lower()
    if name == "poetry.lock":
        return "poetry.lock"
    if name == "uv.lock":
        return "uv.lock"

    raise ValueError(
        f"Unable to detect lockfile format for {path}; expected poetry.lock or uv.lock"
    )


def resolve_requirements(
    *,
    requirements_txt_file: Optional[Path] = None,
    pyproject_file: Optional[Path] = None,
    lockfile: Optional[Path] = None,
    dependency_groups: Optional[List[str]] = None,
    extras: Optional[List[str]] = None,
) -> ResolvedRequirements:
    """
    Resolve a dependency source (`requirements.txt`, `pyproject.toml`, `poetry.lock`,
    or `uv.lock`) into canonical `requirements.txt` content at CDK synth time.
    """
    provided = [
        ("requirements_txt_file", requirements_txt_file),
        ("pyproject_file", pyproject_file),
        ("lockfile", lockfile),
    ]
    active = [(name, path) for name, path in provided if path is not None]
    if len(active) != 1:
        raise ValueError(
            "Exactly one of requirements_txt_file, pyproject_file, or lockfile must be provided"
        )

    param_name, file_path = active[0]
    if not file_path.is_file():
        raise FileNotFoundError(f"{param_name} does not exist: {file_path}")

    if requirements_txt_file is not None:
        if dependency_groups:
            raise ValueError(
                "dependency_groups cannot be specified with requirements_txt_file"
            )
        if extras:
            raise ValueError("extras cannot be specified with requirements_txt_file")
        raw = requirements_txt_file.read_bytes().decode("utf-8")
        lines = [
            line.strip()
            for line in raw.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        return ResolvedRequirements(
            content=raw,
            source_type="requirements.txt",
            requirements=lines,
        )

    raw_toml = file_path.read_text(encoding="utf-8")
    data = tomllib.loads(raw_toml)

    if pyproject_file is not None:
        reqs = parse_pyproject_toml(
            data, dependency_groups=dependency_groups, extras=extras
        )
        source_type: SourceType = "pyproject.toml"
    else:
        assert lockfile is not None
        fmt = _detect_lockfile_format(data, lockfile)
        if fmt == "poetry.lock":
            reqs = parse_poetry_lock(
                data, dependency_groups=dependency_groups, extras=extras
            )
        else:
            reqs = parse_uv_lock(
                data, dependency_groups=dependency_groups, extras=extras
            )
        source_type = fmt

    if not reqs:
        raise ValueError(
            f"No dependencies resolved from {source_type} ({file_path})"
        )

    unique, content = _format_requirements(reqs)
    return ResolvedRequirements(
        content=content,
        source_type=source_type,
        requirements=unique,
    )
