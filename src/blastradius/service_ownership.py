"""Service/app ownership provenance and HTTP routing decision logic.

Pure, stateless model shared by HTTP graph edges, hidden-contract aggregation,
and Next.js rewrite scoping.  No FileFacts fields are changed here, so the cache
version is unaffected.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from urllib.parse import urlparse

if TYPE_CHECKING:
    from blastradius.indexer import ContractEndpoint, FileFacts, NextRewrite

from blastradius.config_io import read_contained_config_bytes

_PORT_RE = re.compile(r":(\d{2,5})(?=/|$)")


def _pdir(path: str) -> str:
    return str(PurePosixPath(path).parent)


def _pjoin(*parts: str) -> str:
    return str(PurePosixPath(*parts))


@dataclass(frozen=True)
class FrontendCall:
    """An outbound HTTP call from a frontend/client file."""

    path: str  # normalized request path
    method: str  # HTTP method
    frontend_root: str | None  # enclosing package.json/next.config.*/vite.config.* dir
    evidence_service: str | None  # corroborated target service root, if any


@dataclass(frozen=True)
class OwnershipDecision:
    """Outcome of matching a frontend call to backend endpoint ownership."""

    status: str  # "owned" | "ambiguous" | "unmatched"
    matched_endpoints: tuple[ContractEndpoint, ...] = ()
    reason: str = ""
    warning: str = ""


class OwnershipIndex:
    """Maps files to service roots and frontend roots to corroborated services."""

    def __init__(self) -> None:
        # repo-relative POSIX file -> service root (parent dir of an entrypoint
        # that exposes server HTTP endpoints).
        self.file_service: dict[str, str] = {}
        # service roots discovered across the repo.
        self.service_roots: frozenset[str] = frozenset()
        # frontend root -> corroborated backend service root (legacy/summary).
        self.frontend_service_hint: dict[str, str] = {}
        # frontend root -> all (NextRewrite, service_id) corroborated pairs.
        self.frontend_rewrites: dict[str, tuple[tuple[NextRewrite, str], ...]] = {}
        # file -> frontend root (enclosing app config directory).
        self.frontend_root_of_file: dict[str, str] = {}


@dataclass(frozen=True)
class _BackendService:
    root: str
    port: int | None = None


def build_ownership_index(
    file_facts: Mapping[str, FileFacts],
    repo_root: Path | None,
) -> OwnershipIndex:
    """Build the ownership index from indexed file facts.

    A backend *service* is a directory that exposes server HTTP endpoints
    (FastAPI/APIRouter route declarations).  Its service root is the directory
    containing the entrypoint file.  Frontend apps are directories enclosing a
    ``package.json``/``next.config.*``/``vite.config.*``.
    """
    repo_root = repo_root.resolve() if repo_root is not None else None
    index = OwnershipIndex()

    # 1. Backend services: files exposing server HTTP endpoints or FastAPI() apps.
    fastapi_files_by_dir: dict[str, list[str]] = {}
    for file, facts in sorted(file_facts.items()):
        if facts.language != "python":
            continue
        has_fastapi = any(
            getattr(ri, "var_name", "") and getattr(ri, "kind", "fastapi") == "fastapi"
            for ri in facts.router_inits
        )
        if has_fastapi:
            fastapi_files_by_dir.setdefault(_pdir(file) or ".", []).append(file)
    multi_app_dirs = {d for d, files in fastapi_files_by_dir.items() if len(files) >= 2}

    for file, facts in sorted(file_facts.items()):
        if facts.language != "python":
            continue
        server_eps = [
            ep
            for ep in facts.contract_endpoints
            if ep.protocol == "http" and ep.role == "server"
        ]
        if server_eps or facts.route_declarations:
            parent_dir = _pdir(file) or "."
            index.file_service[file] = file if parent_dir in multi_app_dirs else parent_dir
    index.service_roots = frozenset(index.file_service.values())

    service_ports = compute_service_ports(index.file_service, repo_root)
    compose_services = _discover_compose_services(repo_root, index.service_roots)

    config_files = _find_app_configs(repo_root) if repo_root is not None else []
    cfg_dirs = _config_rel_dirs(config_files, repo_root) if repo_root is not None else []
    inferred_roots = _infer_proxy_app_roots(file_facts, cfg_dirs)
    all_cfg_dirs = sorted(
        set(cfg_dirs) | set(inferred_roots),
        key=lambda d: (-len(PurePosixPath(d).parts) if d != "." else 0, d),
    )
    for file in file_facts:
        if file.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")):
            frontend_root = _match_enclosing_dir(file, all_cfg_dirs)
            if frontend_root is not None:
                index.frontend_root_of_file[file] = frontend_root

    rewrites_acc: dict[str, list[tuple[NextRewrite, str]]] = {}
    seen_rewrite_files: set[str] = set()
    for file, facts in sorted(file_facts.items()):
        if facts.language != "typescript":
            continue
        frontend_root = index.frontend_root_of_file.get(file)
        if frontend_root is None:
            continue
        if facts.next_rewrites:
            seen_rewrite_files.add(file)
        for rewrite in facts.next_rewrites:
            hint = _rewrite_corroborated_service(
                rewrite,
                service_ports,
                service_roots=index.service_roots,
                compose_services=compose_services,
            )
            rewrites_acc.setdefault(frontend_root, []).append((rewrite, hint or ""))
    if repo_root is not None:
        from blastradius.extractors.nextjs_helpers import load_contained_next_rewrites

        for cfg in config_files:
            if not cfg.name.startswith("next.config."):
                continue
            try:
                rel_cfg = cfg.relative_to(repo_root).as_posix()
            except ValueError:
                continue
            if rel_cfg in seen_rewrite_files:
                continue
            frontend_root = _match_enclosing_dir(rel_cfg, all_cfg_dirs)
            if frontend_root is None:
                continue
            for rewrite in load_contained_next_rewrites(repo_root, cfg):
                hint = _rewrite_corroborated_service(
                    rewrite,
                    service_ports,
                    service_roots=index.service_roots,
                    compose_services=compose_services,
                )
                rewrites_acc.setdefault(frontend_root, []).append((rewrite, hint or ""))
    index.frontend_rewrites = {k: tuple(v) for k, v in rewrites_acc.items()}
    for root, rules in index.frontend_rewrites.items():
        hints = {hint for _, hint in rules if hint}
        if len(hints) == 1:
            index.frontend_service_hint[root] = next(iter(hints))
    return index


def compute_service_ports(
    file_service: Mapping[str, str], repo_root: Path | None
) -> dict[str, int]:
    """Infer advertised backend service ports from nearby Dockerfiles."""
    service_ports: dict[str, int] = {}
    if repo_root is None:
        return service_ports
    repo_root = repo_root.resolve()
    dockerfile_ports: dict[Path, int | None] = {}
    for _file, sr in sorted(file_service.items()):
        sr_dir = _pdir(sr) if sr.endswith(".py") else sr
        cur_dir = repo_root if sr_dir in ("", ".") else (repo_root / sr_dir)
        port: int | None = None
        while True:
            dockerfile = cur_dir / "Dockerfile"
            if dockerfile not in dockerfile_ports:
                dockerfile_ports[dockerfile] = _dockerfile_launch_port(repo_root, dockerfile)
            port = dockerfile_ports[dockerfile]
            if port is not None or cur_dir == repo_root or cur_dir.parent == cur_dir:
                break
            cur_dir = cur_dir.parent
        if port is not None:
            service_ports.setdefault(sr, port)
    return service_ports


def recorroborate_rewrites(
    rewrites: Mapping[str, tuple[tuple[NextRewrite, str], ...]],
    file_service: Mapping[str, str],
    repo_root: Path | None,
) -> tuple[dict[str, tuple[tuple[NextRewrite, str], ...]], dict[str, str]]:
    """Re-compute rewrite service corroboration using ``file_service`` ports and hosts."""
    service_ports = compute_service_ports(file_service, repo_root)
    service_roots = frozenset(file_service.values())
    compose_services = _discover_compose_services(repo_root, service_roots)
    out_rewrites = {
        root: tuple(
            (
                rw,
                _rewrite_corroborated_service(
                    rw,
                    service_ports,
                    service_roots=service_roots,
                    compose_services=compose_services,
                )
                or "",
            )
            for rw, _ in pairs
        )
        for root, pairs in rewrites.items()
    }
    hints_by_root: dict[str, str] = {}
    for root, rules in out_rewrites.items():
        hints = {h for _, h in rules if h}
        if len(hints) == 1:
            hints_by_root[root] = next(iter(hints))
    return out_rewrites, hints_by_root


def _dockerfile_launch_port(repo_root: Path, dockerfile: Path) -> int | None:
    """Return the launch port advertised by a Dockerfile, if any."""
    if not dockerfile.is_file():
        return None
    data_bytes, reason = read_contained_config_bytes(repo_root, dockerfile)
    if reason is not None or data_bytes is None:
        return None
    try:
        text = data_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    port: int | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        upper = line.upper()
        if upper.startswith("EXPOSE "):
            token = line[len("EXPOSE "):].split()[0]
            m = re.fullmatch(r"\d{2,5}", token)
            if m:
                port = int(m.group(0))
        elif "UVICORN" in upper or "GUNICORN" in upper:
            m = re.search(r"--port\s+(\d{2,5})", line)
            if m:
                port = int(m.group(1))
    return port


def _find_app_configs(repo_root: Path) -> list[Path]:
    """Return app config files (package.json / next.config.* / vite.config.*)."""
    names = {
        "package.json",
        "next.config.js", "next.config.mjs", "next.config.cjs", "next.config.ts",
        "vite.config.js", "vite.config.mjs", "vite.config.cjs", "vite.config.ts",
    }
    found: list[Path] = []
    root_resolved = repo_root.resolve()
    for cur_dir, dirs, files in os.walk(root_resolved, followlinks=False):
        dirs[:] = [d for d in sorted(dirs) if d not in _SKIP_DIRS]
        for cfg in sorted(files):
            if cfg in names:
                cfg_path = Path(cur_dir) / cfg
                if cfg_path.is_symlink():
                    try:
                        if cfg_path.resolve().is_relative_to(root_resolved):
                            found.append(cfg_path)
                    except OSError:
                        continue
                else:
                    found.append(cfg_path)
    found.sort(key=lambda p: p.relative_to(root_resolved).as_posix())
    return found


def _config_rel_dirs(config_files: list[Path], repo_root: Path) -> list[str]:
    """Return unique repo-relative POSIX config directories sorted deepest-first."""
    root_resolved = repo_root.resolve()
    dirs: set[str] = set()
    for cfg in config_files:
        try:
            rel_dir = cfg.parent.relative_to(root_resolved).as_posix()
        except ValueError:
            try:
                rel_dir = cfg.resolve().parent.relative_to(root_resolved).as_posix()
            except (OSError, ValueError):
                continue
        dirs.add(rel_dir or ".")
    return sorted(dirs, key=lambda d: (-len(PurePosixPath(d).parts) if d != "." else 0, d))


def _infer_proxy_app_roots(
    file_facts: Mapping[str, FileFacts], existing_cfg_dirs: list[str]
) -> set[str]:
    """Infer app root from ``(src/)?app/.../route.*`` when no package/next config encloses it."""
    from blastradius.extractors.nextjs_proxy import parse_app_router_catchall

    inferred: set[str] = set()
    for posix_file, facts in file_facts.items():
        if not facts.next_rewrites or parse_app_router_catchall(posix_file) is None:
            continue
        if _match_enclosing_dir(posix_file, existing_cfg_dirs) is not None:
            continue
        parts = posix_file.split("/")
        app_idx = max(i for i, part in enumerate(parts) if part == "app")
        root_end = app_idx - 1 if app_idx > 0 and parts[app_idx - 1] == "src" else app_idx
        inferred.add("/".join(parts[:root_end]) or ".")
    return inferred


def _match_enclosing_dir(file: str, sorted_cfg_dirs: list[str]) -> str | None:
    """Return deepest config dir in ``sorted_cfg_dirs`` enclosing POSIX path ``file``."""
    for cfg_dir in sorted_cfg_dirs:
        if cfg_dir == "." or file == cfg_dir or file.startswith(f"{cfg_dir}/"):
            return cfg_dir
    return None


_SKIP_DIRS: frozenset[str] = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "env",
    "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", ".blastradius", "dist", "build",
})


def _enclosing_config_dir(
    file: str, config_files: list[Path], repo_root: Path | None
) -> str | None:
    """Nearest config directory that is an ancestor of ``file``."""
    if repo_root is None or not config_files:
        return None
    norm_file = file.replace("\\", "/")
    if ".." not in norm_file.split("/") and not norm_file.startswith("/"):
        return _match_enclosing_dir(norm_file, _config_rel_dirs(config_files, repo_root))
    file_path = (repo_root / file).resolve()
    best: Path | None = None
    best_depth = -1
    for cfg in config_files:
        cfg_dir = cfg.resolve().parent
        try:
            file_path.relative_to(cfg_dir)
        except ValueError:
            continue
        depth = len(cfg_dir.parts)
        if depth > best_depth:
            best = cfg_dir
            best_depth = depth
    if best is None:
        return None
    try:
        rel = best.relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return None
    return rel or "."


def changed_frontend_cfg_dirs(changed_files: set[str] | None) -> set[str]:
    """Return frontend root directories for changed Next/Vite/package config files."""
    if not changed_files:
        return set()
    dirs: set[str] = set()
    for rel in changed_files:
        name = rel.rsplit("/", 1)[-1]
        if name.startswith(("next.config.", "vite.config.")) or name == "package.json":
            dirs.add(rel.rsplit("/", 1)[0] if "/" in rel else ".")
    return dirs


def is_client_file_in_scope(
    rel: str,
    changed_files: set[str] | None,
    cfg_dirs: set[str] | None = None,
) -> bool:
    """Return True when ``rel`` was edited directly or lives under a changed frontend config."""
    if changed_files is None or rel in changed_files:
        return True
    if not cfg_dirs:
        return False
    return "." in cfg_dirs or any(rel.startswith(f"{d}/") for d in cfg_dirs)


_LOCAL_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1"})


def _discover_compose_services(
    repo_root: Path | None, service_roots: frozenset[str]
) -> dict[str, str]:
    """Map docker-compose service names to unique matching backend ``service_roots``."""
    if repo_root is None or not service_roots:
        return {}
    repo_root = repo_root.resolve()
    compose_names = ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")
    out: dict[str, str] = {}
    for cname in compose_names:
        cpath = repo_root / cname
        if not cpath.is_file():
            continue
        data_bytes, reason = read_contained_config_bytes(repo_root, cpath)
        if reason is not None or data_bytes is None:
            continue
        try:
            lines = data_bytes.decode("utf-8-sig").splitlines()
        except UnicodeDecodeError:
            continue
        in_services = False
        svc_indent: int | None = None
        cur_svc: str | None = None
        for raw in lines:
            stripped = raw.split("#", 1)[0].rstrip()
            if not stripped.strip():
                continue
            indent = len(stripped) - len(stripped.lstrip(" "))
            tok = stripped.strip()
            if indent == 0:
                in_services = tok == "services:"
                svc_indent = None
                cur_svc = None
                continue
            if not in_services:
                continue
            if svc_indent is None or indent <= svc_indent:
                if tok.endswith(":") and " " not in tok[:-1]:
                    svc_indent = indent
                    cur_svc = tok[:-1].strip().strip("'\"")
                continue
            if cur_svc and (tok.startswith("context:") or tok.startswith("build:")):
                val = tok.split(":", 1)[1].strip().strip("'\"")
                if val and not val.startswith("{"):
                    ctx_norm = str(PurePosixPath(val.replace("\\", "/").lstrip("./"))) or "."
                    matches = [
                        sr
                        for sr in service_roots
                        if ctx_norm == "." or sr == ctx_norm or sr.startswith(f"{ctx_norm}/")
                    ]
                    if len(matches) == 1:
                        out[cur_svc.lower()] = matches[0]
    return out


def _host_matches_service(host: str, service_roots: frozenset[str]) -> str | None:
    """Return unique backend service root whose directory tokens match ``host``."""
    h = host.lower().strip()
    if not h or h in _LOCAL_HOSTS or "." in h:
        return None
    matches: list[str] = []
    for sr in sorted(service_roots):
        if sr in ("", "."):
            continue
        segs = [s.lower() for s in sr.split("/") if s]
        tokens = {t for seg in segs for t in re.split(r"[_-]+", seg) if t}
        if h in segs or h in tokens:
            matches.append(sr)
    return matches[0] if len(matches) == 1 else None


def _rewrite_corroborated_service(
    rewrite: NextRewrite,
    service_ports: dict[str, int],
    *,
    service_roots: frozenset[str] = frozenset(),
    compose_services: Mapping[str, str] | None = None,
) -> str | None:
    """Return the backend service corroborated by rewrite port, compose, or service host."""
    destination = getattr(rewrite, "destination", "") or ""
    m = _PORT_RE.search(destination)
    if m:
        port = int(m.group(1))
        matches = [root for root, p in service_ports.items() if p == port]
        if len(matches) == 1:
            return matches[0]
    if destination.startswith(("http://", "https://")):
        host = (urlparse(destination).hostname or "").lower()
        if host and compose_services and host in compose_services:
            return compose_services[host]
        if host and service_roots:
            return _host_matches_service(host, service_roots)
    return None


def _pattern_matches_path(pattern: str, request_path: str) -> bool:
    """True if a Next.js rewrite source/destination path pattern matches ``request_path``."""
    raw = pattern.strip()
    if raw.startswith(("http://", "https://")):
        raw = urlparse(raw).path or "/"
    if not raw.startswith("/"):
        return False
    escaped = re.sub(
        r":[A-Za-z0-9_]+\*|\*|:[A-Za-z0-9_]+|\{[^}]+\}|[.+^$()|[\]\\]",
        lambda m: (
            ".*"
            if m.group(0).endswith("*")
            else ("[^/]+" if m.group(0).startswith((":", "{")) else "\\" + m.group(0))
        ),
        raw,
    )
    return re.match(f"^{escaped}$", request_path) is not None


def corroborated_service_for_request(
    frontend_root: str | None,
    request_path: str,
    index: OwnershipIndex,
) -> str | None:
    """Return the corroborated backend service matching ``request_path``'s rewrite rule."""
    if frontend_root is None:
        return None
    rules = index.frontend_rewrites.get(frontend_root, ())
    matched_services = {
        svc
        for rewrite, svc in rules
        if svc
        and (
            _pattern_matches_path(rewrite.source, request_path)
            or _pattern_matches_path(rewrite.destination, request_path)
        )
    }
    if len(matched_services) == 1:
        return next(iter(matched_services))
    return None


def service_root_for(endpoint: ContractEndpoint, index: OwnershipIndex) -> str | None:
    """Service root owning a backend endpoint, or ``None`` if unknown."""
    return index.file_service.get(endpoint.file)


def match_http_service_ownership(
    frontend_call: FrontendCall,
    candidate_backend_endpoints: tuple[ContractEndpoint, ...],
    index: OwnershipIndex,
) -> OwnershipDecision:
    """Decide whether a frontend call is owned by exactly one backend service.

    ``matched_endpoints`` is non-empty only when ``status == "owned"``.
    """
    candidates = tuple(
        ep
        for ep in candidate_backend_endpoints
        if ep.protocol == "http" and ep.role == "server"
    )
    if not candidates:
        return OwnershipDecision(
            status="unmatched",
            reason="no backend server endpoints for this route",
        )

    candidate_services = {
        index.file_service.get(ep.file, ".") for ep in candidates
    }

    evidence = frontend_call.evidence_service
    if evidence is not None:
        if evidence in candidate_services:
            matched = tuple(
                ep for ep in candidates if index.file_service.get(ep.file, ".") == evidence
            )
            return OwnershipDecision(
                "owned", matched, f"corroborated frontend evidence selects {evidence}"
            )
        return OwnershipDecision(
            "unmatched",
            reason=f"corroborated evidence selects {evidence}, not {sorted(candidate_services)}",
        )
    total_services = len(index.service_roots)
    if total_services == 1 or len(candidate_services) == 1:
        reason = (
            "single backend service in repository"
            if total_services == 1
            else "only one candidate service for the route"
        )
        return OwnershipDecision("owned", candidates, reason)

    return OwnershipDecision(
        status="ambiguous",
        warning=(
            f"route {frontend_call.method} {frontend_call.path} is AMBIGUOUS: matches "
            f"{len(candidate_services)} backend services ({sorted(candidate_services)}) "
            "without corroborating ownership evidence; refusing to emit direct edges"
        ),
    )


