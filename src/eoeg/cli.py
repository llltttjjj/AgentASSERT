"""Command-line interface for the EOEG-Agent (8 subcommands)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .config import apply_ablation_overrides, load_config
from .pipeline import (
    cmd_audit,
    cmd_build_scg,
    cmd_codeql_build,
    cmd_codeql_extract,
    cmd_discover,
    cmd_report,
    cmd_run_pipeline,
    cmd_verify,
)


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", default=None, help="Path to YAML config")
    parser.add_argument(
        "--llm-config",
        default=None,
        help="Path to workspace config.yaml providing LLM API keys (default: auto-detect)",
    )
    parser.add_argument("--repo", default="reference/ardupilot", help="Target repository root")
    parser.add_argument("--framework", default=None, help="Framework key (default: ardupilot)")
    parser.add_argument("--no-human-evidence", action="store_true", help="Never request human evidence")
    parser.add_argument("--disable-A", action="store_true", help="Ablation: disable sufficiency gate A")
    parser.add_argument("--disable-B", action="store_true", help="Ablation: bypass deterministic oracle")
    parser.add_argument("--llm-as-verifier", action="store_true", help="Ablation: LLM judges verdicts")
    parser.add_argument("--sitl-mode", default=None, choices=["mock", "real"], help="SITL execution mode")
    parser.add_argument("--out", default="", help="Primary output path for this subcommand")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="eoeg", description="EOEG-Agent vulnerability audit pipeline")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("codeql-build", help="Build the CodeQL database")
    _add_common(p)
    p.add_argument("--codeql-db", "--out-db", dest="codeql_db", default="")
    p.add_argument("--force", action="store_true")

    p = sub.add_parser("codeql-extract", help="Run CodeQL queries and store evidence")
    _add_common(p)
    p.add_argument("--codeql-db", default="")
    p.add_argument("--out-db", "--evidence", dest="out_db", default="")
    p.add_argument("--sarif", default="")
    p.add_argument("--queries-dir", default="")

    p = sub.add_parser("build-scg", help="Build the state-contract graph")
    _add_common(p)
    p.add_argument("--evidence", default="")
    p.add_argument("--scg", default="")
    p.add_argument("--out-db", dest="scg_alt", default="")

    p = sub.add_parser("audit", help="Plan SCHs, audit evidence sufficiency, refine clauses")
    _add_common(p)
    p.add_argument("--scg", default="")
    p.add_argument("--audit", default="")
    p.add_argument("--trace", default=None)

    p = sub.add_parser(
        "discover",
        help="LLM-assisted knowledge/oracle/hypothesis discovery (source-validated)",
    )
    _add_common(p)
    p.add_argument("--scg", default="")
    p.add_argument("--knowledge", default="", help="Output knowledge overlay JSON")
    p.add_argument("--oracles", default="", help="Output oracle drafts JSON")
    p.add_argument("--candidates", default="", help="Output candidate hypotheses JSONL")
    p.add_argument(
        "--path-filter",
        action="append",
        default=None,
        help="Glob subset for the discovery source inventory (repeatable)",
    )
    p.add_argument(
        "--max-requests",
        type=int,
        default=None,
        help="Hard cap on LLM HTTP requests for this run (0 = unlimited)",
    )

    p = sub.add_parser("verify", help="SITL-verify eligible findings via compiled oracles")
    _add_common(p)
    p.add_argument("--audit", default="")
    p.add_argument("--verdicts", default="")
    p.add_argument("--work-dir", default="")

    p = sub.add_parser("report", help="Render the Verified-only Markdown report")
    _add_common(p)
    p.add_argument("--audit", default="")
    p.add_argument("--verdicts", default="")
    p.add_argument("--evidence", default="")

    p = sub.add_parser("run-pipeline", help="Run extract -> SCG -> audit -> verify -> report")
    _add_common(p)
    p.add_argument("--evidence", "--out-db", dest="evidence_db", default="")
    p.add_argument("--scg", default="")
    p.add_argument("--audit", default="")
    p.add_argument("--verdicts", default="")
    p.add_argument("--work-dir", default="")
    p.add_argument("--codeql-db", default="")
    p.add_argument("--use-codeql", action="store_true")
    p.add_argument(
        "--discover",
        action="store_true",
        help="Run LLM-assisted discovery before extraction/audit",
    )
    return parser


def _load(args: argparse.Namespace) -> dict[str, Any]:
    cfg = load_config(
        args.config, llm_config_path=getattr(args, "llm_config", None)
    )
    cfg = apply_ablation_overrides(
        cfg,
        disable_A=True if args.disable_A else None,
        disable_B=True if args.disable_B else None,
        llm_as_verifier=True if args.llm_as_verifier else None,
        sitl_mode=args.sitl_mode,
    )
    if args.framework:
        cfg["framework"] = args.framework
        cfg.setdefault("pipeline", {})["framework"] = args.framework
    if args.no_human_evidence:
        cfg.setdefault("evidence", {})["allow_human"] = False
    if getattr(args, "use_codeql", False):
        cfg.setdefault("pipeline", {})["use_codeql"] = True
    if getattr(args, "discover", False):
        cfg.setdefault("discover", {})["enabled"] = True
    if getattr(args, "path_filter", None):
        cfg.setdefault("discover", {})["path_filters"] = list(args.path_filter)
    if getattr(args, "max_requests", None) is not None:
        cfg.setdefault("llm", {})["max_requests"] = int(args.max_requests)
    return cfg


def _paths(cfg: dict[str, Any]) -> dict[str, str]:
    p = dict(cfg.get("paths") or {})
    return {k: str(v) for k, v in p.items()}



def dispatch(args: argparse.Namespace) -> dict[str, Any]:
    cfg = _load(args)
    paths = _paths(cfg)
    command = args.command
    if command == "codeql-build":
        db = args.codeql_db or args.out or paths.get("codeql_db", "eoeg/codeql_db")
        return cmd_codeql_build(args.repo, db, cfg)
    if command == "codeql-extract":
        out_db = args.out_db or args.out or paths.get("evidence_store", "eoeg/evidence_store.sqlite")
        return cmd_codeql_extract(
            args.repo,
            out_db,
            db_path=args.codeql_db or paths.get("codeql_db", ""),
            sarif_path=args.sarif,
            queries_dir=args.queries_dir,
            cfg=cfg,
        )
    if command == "build-scg":
        evidence = args.evidence or paths.get("evidence_store", "eoeg/evidence_store.sqlite")
        scg = args.scg or args.scg_alt or args.out or paths.get("scg", "eoeg/scg.sqlite")
        return cmd_build_scg(
            evidence, scg,
            source_root=args.repo,
            framework=cfg.get("framework", "ardupilot"),
        )
    if command == "audit":
        scg = args.scg or paths.get("scg", "eoeg/scg.sqlite")
        out = args.audit or args.out or paths.get("audit", "eoeg/audit.jsonl")
        return cmd_audit(
            scg_path=scg, cfg=cfg, out_audit=out, trace_path=args.trace, source_root=args.repo
        )
    if command == "discover":
        scg = args.scg or paths.get("scg", "eoeg/scg.sqlite")
        return cmd_discover(
            repo=args.repo,
            cfg=cfg,
            scg_path=scg if Path(scg).exists() else "",
            out_knowledge=args.knowledge or args.out or paths.get(
                "knowledge_overlay", "eoeg/discover/knowledge.json"
            ),
            out_oracles=args.oracles or paths.get(
                "oracle_drafts", "eoeg/discover/oracles.json"
            ),
            out_candidates=args.candidates or paths.get(
                "candidates", "eoeg/discover/candidates.jsonl"
            ),
        )
    if command == "verify":
        audit = args.audit or paths.get("audit", "eoeg/audit.jsonl")
        out = args.verdicts or args.out or paths.get("verdicts", "eoeg/verdicts.jsonl")
        return cmd_verify(
            audit_path=audit, out_verdicts=out, cfg=cfg,
            work_dir=args.work_dir or paths.get("work_dir", "eoeg/run"),
            sitl_mode=args.sitl_mode or "",
        )
    if command == "report":
        audit = args.audit or paths.get("audit", "eoeg/audit.jsonl")
        verdicts = args.verdicts or paths.get("verdicts", "eoeg/verdicts.jsonl")
        out = args.out or paths.get("report", "eoeg/report.md")
        evidence = args.evidence or paths.get("evidence_store", "eoeg/evidence_store.sqlite")
        return cmd_report(
            audit_path=audit, verdicts_path=verdicts, out_report=out,
            evidence_db=evidence, cfg=cfg, repo_path=args.repo,
        )
    if command == "run-pipeline":
        return cmd_run_pipeline(
            repo=args.repo, cfg=cfg,
            evidence_db=args.evidence_db or paths.get("evidence_store", ""),
            scg_path=args.scg or paths.get("scg", ""),
            audit_path=args.audit or paths.get("audit", ""),
            verdicts_path=args.verdicts or paths.get("verdicts", ""),
            report_path=args.out or paths.get("report", ""),
            work_dir=args.work_dir or paths.get("work_dir", ""),
            sitl_mode=args.sitl_mode or "",
            discover=bool(getattr(args, "discover", False)),
        )
    raise SystemExit(f"unknown command: {command}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    result = dispatch(args)
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
