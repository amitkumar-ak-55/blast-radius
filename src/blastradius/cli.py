"""BlastRadius entry point: serving, preparation, onboarding and diagnostics."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Literal

from blastradius import __version__


def _serve(
    profile: Literal["full", "core"] | None = None,
    output_profile: Literal["full", "compact"] | None = None,
    view: Literal["summary", "evidence", "patch"] = "summary",
) -> int:
    if profile == "core" and output_profile == "compact":
        from blastradius.core_stdio import run as run_core_stdio

        run_core_stdio()
        return 0
    from blastradius.server import main as server_main

    if profile is None and output_profile is None and view == "summary":
        server_main()
    else:
        server_main(profile=profile, output_profile=output_profile, view=view)
    return 0


def _is_tty(stream: Any) -> bool:
    """Return whether a stream is a real terminal, tolerating wrapped streams."""
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def _client_values(primary: list[str] | None, fallback: list[str] | None) -> list[str] | None:
    return primary if primary else fallback


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="blastradius",
        description="BlastRadius AST/call-graph MCP server and onboarding CLI.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--repo", dest="top_repo", default=None)
    parser.add_argument("--client", dest="top_client", action="append", default=None)
    parser.add_argument("--yes", dest="top_yes", action="store_true")
    parser.add_argument("--dry-run", dest="top_dry_run", action="store_true")
    parser.add_argument("--json", dest="top_json", action="store_true")
    parser.add_argument("--absolute-path", dest="top_absolute_path", action="store_true")
    subparsers = parser.add_subparsers(dest="command")

    p_serve = subparsers.add_parser("serve", help="Run the silent MCP stdio server.")
    p_serve.add_argument("--profile", choices=("full", "core"), default=None)
    p_serve.add_argument("--view", choices=("summary", "evidence", "patch"), default="summary")
    p_serve.add_argument("--output-profile", choices=("full", "compact"), default=None)

    p_prepare = subparsers.add_parser(
        "prepare", help="Build or reuse the repository-local persistent index."
    )
    p_prepare.add_argument("--repo", default=None)
    p_prepare.add_argument("--json", action="store_true")

    p_init = subparsers.add_parser("init", help="Configure repo-local agent clients.")
    p_init.add_argument(
        "--client", "--agent", action="append", dest="client", default=None, metavar="NAME"
    )
    p_init.add_argument("--repo", default=None)
    p_init.add_argument("--yes", action="store_true")
    p_init.add_argument("--dry-run", action="store_true")
    p_init.add_argument(
        "--prepare", action="store_true", help="Build warm SQLite index after init."
    )
    p_init.add_argument("--absolute-path", action="store_true")
    p_init.add_argument("--json", action="store_true")
    p_init.add_argument("--profile", choices=("full", "core"), default="full")
    p_init.add_argument("--output-profile", choices=("full", "compact"), default="full")

    p_doc = subparsers.add_parser("doctor", help="Validate resources, configs, launcher, and MCP.")
    p_doc.add_argument("--repo", default=None)
    p_doc.add_argument("--json", action="store_true")
    p_doc.add_argument("--profile", choices=("full", "core"), default=None)
    p_doc.add_argument("--output-profile", choices=("full", "compact"), default=None)

    p_un = subparsers.add_parser("uninstall", help="Remove only manifest-owned files.")
    p_un.add_argument("--repo", default=None)
    p_un.add_argument("--yes", action="store_true")
    p_un.add_argument("--dry-run", action="store_true")
    p_un.add_argument("--remove-cache", action="store_true")
    p_un.add_argument("--json", action="store_true")

    p_chk = subparsers.add_parser("check", help="Run opt-in contract counterexample checks.")
    p_chk.add_argument("--repo", default=None)
    p_chk.add_argument("--baseline", default=None)
    p_chk.add_argument("--json", action="store_true")
    p_chk.add_argument("--strict", action="store_true")
    p_chk.add_argument(
        "--include-indeterminate",
        action="store_true",
        help="Include all indeterminate findings in JSON output.",
    )
    return parser


def _resolve(
    options: argparse.Namespace,
) -> tuple[str | None, list[str] | None, bool, bool, bool, bool]:
    repo = getattr(options, "repo", None) or options.top_repo
    clients = _client_values(
        getattr(options, "client", None),
        options.top_client,
    )
    yes = bool(getattr(options, "yes", False) or options.top_yes)
    dry_run = bool(getattr(options, "dry_run", False) or options.top_dry_run)
    json_output = bool(getattr(options, "json", False) or options.top_json)
    absolute = bool(getattr(options, "absolute_path", False) or options.top_absolute_path)
    return repo, clients, yes, dry_run, json_output, absolute


def _require_noninteractive_flags(
    *,
    repo: str | None,
    clients: list[str] | None,
    yes: bool,
    dry_run: bool,
) -> str | None:
    if not repo or not clients:
        return "--client and --repo are required for non-interactive init"
    if not dry_run and not yes:
        return "non-interactive init requires --yes"
    return None


def main(argv: list[str] | None = None) -> int:
    """Dispatch commands; bare non-TTY invocations always launch silent MCP stdio."""
    args = _build_parser().parse_args(argv)
    repo_arg, clients, yes, dry_run, json_output, absolute = _resolve(args)
    if args.command == "serve":
        return _serve(
            view=args.view,
            profile=getattr(args, "profile", None),
            output_profile=getattr(args, "output_profile", None),
        )
    if args.command is None and not (_is_tty(sys.stdin) and _is_tty(sys.stdout)):
        return _serve()

    from blastradius.setup.adapters import detect_clients
    from blastradius.setup.wizard import (
        is_interactive,
        resolve_repo_root,
        run_doctor,
        run_install,
        run_uninstall,
        run_wizard,
        refuse_home,
    )

    try:
        if args.command is None:
            repo_root = resolve_repo_root(repo_arg)
            refuse_home(repo_root, repo_arg)
            return run_wizard(
                repo_root,
                clients,
                yes=yes,
                json_output=json_output,
                dry_run=dry_run,
                absolute_path=absolute,
                raw_repo=repo_arg,
            )
        if args.command == "uninstall":
            repo_root = resolve_repo_root(repo_arg)
            return run_uninstall(
                repo_root,
                yes=yes,
                dry_run=dry_run,
                remove_cache=bool(getattr(args, "remove_cache", False)),
                json_output=json_output,
            )
        repo_root = resolve_repo_root(repo_arg)
        refuse_home(repo_root, repo_arg)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.command == "init":
        if not is_interactive() and not dry_run:
            problem = _require_noninteractive_flags(
                repo=repo_arg, clients=clients, yes=yes, dry_run=dry_run
            )
            if problem:
                print(f"error: {problem}", file=sys.stderr)
                return 2
        if not is_interactive() and dry_run and not (repo_arg and clients):
            print(
                "error: non-interactive --dry-run requires --client and --repo",
                file=sys.stderr,
            )
            return 2
        try:
            rc = run_install(
                repo_root,
                clients or detect_clients(repo_root),
                yes=yes or not is_interactive(),
                dry_run=dry_run,
                json_output=json_output,
                absolute_path=absolute,
                detection=detect_clients(repo_root),
                profile=str(getattr(args, "profile", "full") or "full"),
                output_profile=str(getattr(args, "output_profile", "full") or "full"),
            )
            if rc == 0 and not dry_run and bool(getattr(args, "prepare", False)):
                print("[blastradius] preparing warm SQLite index...", file=sys.stderr)
                prep_rc = _prepare(repo_root, json_output=False)
                if prep_rc != 0:
                    return prep_rc
            return rc
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        except OSError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    if args.command == "prepare":
        return _prepare(repo_root, json_output=bool(getattr(args, "json", False)))

    if args.command == "doctor":
        report = run_doctor(repo_root)
        if json_output:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            status = "OK" if report["healthy"] else "UNHEALTHY"
            print(
                f"BlastRadius {report['version']} doctor [{status}] "
                f"python={report['python_version']}"
            )
            print(f"  deps:  {report['dependencies']}")
            print(f"  tools: {report['external_tools']}")
            print(f"  cache: {report['cache']}")
            resources = report["resources"]
            loaded = sum(1 for present in resources.values() if present)
            print(f"  resources: {loaded}/{len(resources)} packaged skill files")
            print(f"  clients: {', '.join(report['configured_clients']) or 'none'}")
            launcher = report["launcher"]
            verified = "verified" if launcher["handshake"]["ok"] else "unverified"
            if launcher["command"] and not launcher["matches_manifest"]:
                verified = "manifest path mismatch"
            print(f"  launcher: {launcher['command'] or 'not installed'} ({verified})")
            manifest = report["manifest"]
            print(
                f"  manifest: {'intact' if manifest['intact'] else manifest['reason']}"
            )
        return 0 if report["healthy"] else 1

    if args.command == "check":
        from blastradius.verify_checks import run_repo_contract_checks

        base_arg = getattr(args, "baseline", None)
        base_dir = Path(base_arg).resolve() if base_arg else None
        summary = run_repo_contract_checks(repo_root, baseline_dir=base_dir)
        if json_output:
            all_findings = list(summary.get("findings", []))
            indeterminate_count = sum(
                1 for item in all_findings if item.get("status") == "indeterminate"
            )
            compatible_count = sum(
                1
                for item in all_findings
                if item.get("status") in ("compatible", "not_applicable")
            )
            include_indet = bool(getattr(args, "include_indeterminate", False))
            payload = dict(summary)
            payload["indeterminate_count"] = indeterminate_count
            payload["compatible_count"] = compatible_count
            if include_indet:
                payload["omitted_indeterminate_count"] = 0
                payload["omitted_compatible_count"] = 0
            else:
                payload["findings"] = [
                    item
                    for item in all_findings
                    if item.get("status") not in ("indeterminate", "compatible", "not_applicable")
                ]
                payload["omitted_indeterminate_count"] = indeterminate_count
                payload["omitted_compatible_count"] = compatible_count
            print(json.dumps(payload, indent=2, sort_keys=True))
        elif summary["overall_status"] == "compatible":
            print("Supported checks passed")
        elif summary["overall_status"] == "not_applicable":
            print("No applicable checks were performed")
        else:
            print(
                f"BlastRadius check [{summary['overall_status']}] "
                f"checked={summary['checked_scope_count']} "
                f"unknown={summary['unknown_scope_count']}"
            )
            for item in summary["findings"][:10]:
                if item["status"] != "compatible":
                    print(
                        f"  [{item['status']}] {item['file']}:{item['line']} "
                        f"{item['kind']}: {item['reason']}"
                    )
        if summary["overall_status"] == "confirmed_break":
            return 1
        if getattr(args, "strict", False) and summary["overall_status"] == "indeterminate":
            return 1
        return 0

    return 0


def _prepare(repo_root: Path, *, json_output: bool) -> int:
    """Prepare or reuse the authoritative persistent repository snapshot."""
    from blastradius.snapshot_service import ensure_graph_state, last_cache_behavior

    started = time.perf_counter()
    cache_path = repo_root / ".blastradius" / "cache.sqlite"
    if not json_output:
        print(f"Preparing BlastRadius index: {repo_root}", file=sys.stderr)
    try:
        graph, warnings, _ = ensure_graph_state(repo_root, persist_cache=True)
    except (OSError, RuntimeError, ValueError) as exc:
        failure = {"status": "failed", "repository": str(repo_root), "error": str(exc)}
        if json_output:
            print(json.dumps(failure, sort_keys=True))
        else:
            print(f"Preparation failed: {exc}", file=sys.stderr)
        return 1
    behavior = last_cache_behavior()
    mode = str(behavior.get("mode", ""))
    persistent = cache_path.is_file()
    # Actual reuse: the run genuinely restored or incrementally reused compatible
    # persistent/in-memory state. Merely having a SQLite file present before and
    # after does not prove reuse (an incompatible or corrupt cache is rebuilt).
    reused_existing_cache = mode in (
        "persistent_restoration",
        "in_memory_reuse",
        "incremental_update",
    )
    payload: dict[str, Any] = {
        "status": "ready" if persistent else "memory_only",
        "cache_behavior": mode,
        "repository": str(repo_root),
        "reused_existing_cache": reused_existing_cache,
        "persistent": persistent,
        "cache_bytes": cache_path.stat().st_size if persistent else 0,
        "nodes": graph.node_count,
        "edges": graph.edge_count,
        "warnings": sorted(warnings),
        "elapsed_s": round(time.perf_counter() - started, 4),
    }
    if json_output:
        print(json.dumps(payload, sort_keys=True))
    else:
        print(
            f"Index {payload['status']}: nodes={payload['nodes']} "
            f"edges={payload['edges']} cache={payload['cache_bytes']} bytes "
            f"elapsed={payload['elapsed_s']}s",
            file=sys.stderr,
        )
        for warning in payload["warnings"][:10]:
            print(f"warning: {warning}", file=sys.stderr)
    return 0 if persistent else 1


def run_init(
    repo_root: Path,
    *,
    client: str = "all",
    absolute_path: bool = False,
) -> dict[str, Any]:
    """Compatibility API used by older callers; apply immediately without a prompt."""
    from blastradius.setup.adapters import build_install_plan, detect_clients, normalize_clients
    from blastradius.setup.wizard import apply_plan

    selected = normalize_clients([client], detect_clients(repo_root))
    plan = build_install_plan(
        repo_root,
        selected,
        package_version=__version__,
        absolute_path=absolute_path,
    )
    updated, verified, warnings = apply_plan(plan)
    return {
        "client": client,
        "launcher_verified": verified,
        "repo_root": str(repo_root),
        "status": "ok",
        "updated_files": sorted(updated),
        "warnings": warnings,
    }


def run_doctor(repo_root: Path) -> dict[str, Any]:
    """Compatibility API for the doctor implementation."""
    from blastradius.setup.doctor import run_doctor as doctor

    return doctor(repo_root)


if __name__ == "__main__":
    raise SystemExit(main())
