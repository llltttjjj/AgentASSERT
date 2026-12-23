"""Pipeline orchestration for the EOEG-Agent CLI subcommands."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import knowledge
from .codeql import extract_codeql_evidence
from .config import load_config
from .discover import discover_hypotheses, discover_knowledge, discover_oracles
from .evidence_orchestrator import EvidenceOrchestrator
from .llm import make_llm
from .models import SCH, EvidenceRecord, Finding, Verdict, utc_now
from .planner import plan_from_scg, sch_from_candidate
from .refiner import refine_sch
from .report import render_report, write_report
from .static_scan import extract_source_evidence
from .store import EvidenceStore, SCG, build_scg
from .verifier import Verifier


def _write_jsonl(path: str | Path, items: list[dict[str, Any]]) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8") as fh:
        for item in items:
            fh.write(json.dumps(item, sort_keys=True, default=str) + "\n")
    return out


def _read_jsonl(path: str | Path) -> list[dict[str, Any]]:
    p = Path(path)
    if not p.exists():
        return []
    out: list[dict[str, Any]] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def _store_records(evidence_db: str | Path, records: list[EvidenceRecord], source_root: str, framework: str) -> int:
    db = Path(evidence_db)
    if db.exists():
        db.unlink()
    store = EvidenceStore(db)
    store.set_meta("framework", framework)
    store.set_meta("source_root", str(Path(source_root).resolve()))
    store.set_meta("evidence_path", str(db.resolve()))
    store.set_meta("created_at", utc_now())
    store.set_meta("extractor", "static_scan" if records and records[0].metadata.get("query") != "codeql" else "codeql")
    count = store.add_records(records)
    store.close()
    return count


def cmd_codeql_build(
    repo: str, db_path: str, cfg: dict[str, Any] | None = None
) -> dict[str, Any]:
    from .codeql import build_database
    return build_database(repo, db_path, timeout_s=int(((cfg or {}).get("pipeline") or {}).get("codeql_timeout_s", 3600)))


def cmd_codeql_extract(
    repo: str,
    out_db: str,
    *,
    db_path: str = "",
    sarif_path: str = "",
    queries_dir: str = "",
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cfg = cfg or load_config()
    framework = str((cfg.get("pipeline") or {}).get("framework", "ardupilot"))
    records = extract_codeql_evidence(
        repo,
        db_path=db_path or None,
        sarif_path=sarif_path or None,
        queries_dir=queries_dir or None,
    )
    count = _store_records(out_db, records, repo, framework)
    return {"out_db": str(out_db), "records": count, "source": "codeql"}


def cmd_build_scg(
    evidence_db: str, out_scg: str, *, source_root: str = "", framework: str = "ardupilot"
) -> dict[str, Any]:
    return build_scg(evidence_db, out_scg, framework=framework, source_root=source_root or None)


def cmd_audit(
    *,
    scg_path: str,
    cfg: dict[str, Any],
    out_audit: str,
    trace_path: str | None = None,
    source_root: str = "",
    knowledge_overlay: dict[str, Any] | None = None,
    oracle_specs: dict[str, dict[str, Any]] | None = None,
    candidates_path: str = "",
) -> dict[str, Any]:
    scg = SCG(scg_path)
    root = source_root or str(scg.source_root)
    trace = (trace_path if trace_path is not None
             else (cfg.get("trace") or {}).get("output_path", ""))
    trace_full = f"{trace}.audit.jsonl" if trace else None
    orch = EvidenceOrchestrator(scg, cfg, trace_full)
    findings: list[Finding] = []
    reported_schs: list[tuple[Finding, SCH]] = []
    registry = (
        knowledge.resolve_registry(knowledge_overlay)
        if knowledge_overlay else None
    )
    planned = plan_from_scg(scg, cfg, registry=registry, oracle_specs=oracle_specs)
    planned_keys = {(s.command, s.state, s.reader_module): s for s in planned}
    candidates = _read_jsonl(candidates_path) if candidates_path else []
    for candidate in candidates:
        key = (
            str(candidate.get("command", "")),
            str(candidate.get("state", "")),
            str(candidate.get("reader_module", "")),
        )
        matched = planned_keys.get(key)
        if matched is not None:
            matched.planner_meta["llm_candidate"] = candidate
            continue
        sch = sch_from_candidate(candidate, cfg, framework=scg.framework)
        if sch is not None and key not in planned_keys:
            planned.append(sch)
            planned_keys[key] = sch
    try:
        for sch in planned:
            finding = orch.audit_sch(sch)
            findings.append(finding)
            reported_schs.append((finding, sch))
    finally:
        orch.close()
    evidence = scg.open_evidence()
    try:
        for finding, sch in reported_schs:
            refined = refine_sch(sch, evidence, cfg, root)
            finding.clauses = refined.clauses
            finding.metadata["sch"] = refined.to_dict()
            finding.metadata["refiner"] = refined.planner_meta.get("refiner", {})
    finally:
        evidence.close()
        scg.close()
    _write_jsonl(out_audit, [f.to_dict() for f in findings])
    return {
        "audit": str(out_audit),
        "findings": len(findings),
        "statuses": {
            s: sum(1 for f in findings if f.status == s)
            for s in ("finding_with_evidence", "evidence_gap", "oracle_gap")
        },
    }


def cmd_verify(
    *,
    audit_path: str,
    out_verdicts: str,
    cfg: dict[str, Any],
    work_dir: str = "",
    sitl_mode: str = "",
) -> dict[str, Any]:
    findings = [Finding.from_dict(d) for d in _read_jsonl(audit_path)]
    verifier = Verifier(cfg)
    base_work = Path(work_dir or (cfg.get("paths") or {}).get("work_dir", "eoeg/run"))
    verdicts: list[Verdict] = []
    for finding in findings:
        if finding.status != "finding_with_evidence":
            verdicts.append(
                Verdict(
                    verdict_id=f"verdict-{finding.finding_id}",
                    finding_id=finding.finding_id,
                    sch_id=finding.sch_id,
                    verdict="Inconclusive",
                    mode=str(finding.expected_oracle.get("mode", "")),
                    explanation=(
                        f"Not eligible for SITL verification: status={finding.status} "
                        f"({finding.detail})"
                    ),
                    diagnostics={"finding_status": finding.status},
                    ablation=dict(cfg.get("ablation") or {}),
                    deterministic=True,
                    metadata={"expected_oracle": finding.expected_oracle},
                )
            )
            continue
        verdict = verifier.verify_finding(
            finding.to_dict(), base_work, sitl_mode=sitl_mode or None
        )
        verdicts.append(verdict)
    _write_jsonl(out_verdicts, [v.to_dict() for v in verdicts])
    return {
        "verdicts_path": str(out_verdicts),
        "verdicts": {
            s: sum(1 for v in verdicts if v.verdict == s)
            for s in ("Verified", "Refuted", "Inconclusive")
        },
    }


def cmd_report(
    *,
    audit_path: str,
    verdicts_path: str,
    out_report: str,
    evidence_db: str,
    cfg: dict[str, Any],
    repo_path: str = "",
) -> dict[str, Any]:
    findings = [Finding.from_dict(d) for d in _read_jsonl(audit_path)]
    verdicts = [Verdict.from_dict(d) for d in _read_jsonl(verdicts_path)]
    schs: list[SCH] = []
    for f in findings:
        sch_data = f.metadata.get("sch")
        if isinstance(sch_data, dict):
            schs.append(SCH.from_dict(sch_data))
    store = EvidenceStore(evidence_db, create=False)
    try:
        markdown = render_report(
            findings=findings,
            verdicts=verdicts,
            schs=schs,
            store=store,
            cfg=cfg,
            evidence_path=str(evidence_db),
            audit_path=str(audit_path),
            verdicts_path=str(verdicts_path),
            repo_path=repo_path or "reference/ardupilot",
        )
    finally:
        store.close()
    path = write_report(out_report, markdown)
    return {"report": str(path), "bytes": len(markdown)}


def _oracle_specs_from_report(
    report: dict[str, Any], cfg: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    allow_drafted = bool(
        (cfg.get("discover") or {}).get("use_drafted_oracles", False)
    )
    specs: dict[str, dict[str, Any]] = {}
    for item in report.get("accepted", []):
        spec = dict(item.get("spec") or {})
        state = str(spec.get("state", ""))
        mode = str(spec.get("mode", ""))
        if not state or not mode:
            continue
        if spec.get("drafted") and not allow_drafted:
            continue
        specs[state] = spec
    return specs


def cmd_discover(
    *,
    repo: str,
    cfg: dict[str, Any],
    scg_path: str = "",
    out_knowledge: str = "",
    out_oracles: str = "",
    out_candidates: str = "",
    llm: Any = None,
) -> dict[str, Any]:
    paths = cfg.get("paths") or {}
    out_knowledge = out_knowledge or paths.get(
        "knowledge_overlay", "eoeg/discover/knowledge.json"
    )
    out_oracles = out_oracles or paths.get(
        "oracle_drafts", "eoeg/discover/oracles.json"
    )
    out_candidates = out_candidates or paths.get(
        "candidates", "eoeg/discover/candidates.jsonl"
    )
    client = llm or make_llm(cfg)
    scg = SCG(scg_path) if scg_path and Path(scg_path).exists() else None
    try:
        knowledge_report = discover_knowledge(repo, cfg, llm=client, scg=scg)
        oracle_report = discover_oracles(
            cfg, llm=client, knowledge_report=knowledge_report
        )
        hypothesis_report = discover_hypotheses(scg, cfg, llm=client)
    finally:
        if scg is not None:
            scg.close()
    for path, payload in (
        (out_knowledge, knowledge_report),
        (out_oracles, oracle_report),
    ):
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps(payload, indent=2, sort_keys=True, default=str),
            encoding="utf-8",
        )
    _write_jsonl(out_candidates, hypothesis_report["accepted"])
    return {
        "knowledge": str(out_knowledge),
        "oracles": str(out_oracles),
        "candidates": str(out_candidates),
        "path_filters": knowledge_report.get("path_filters", []),
        "inventory_files": knowledge_report.get("inventory_files", 0),
        "llm_requests": int(getattr(client, "request_count", 0)),
        "overlay": knowledge_report["overlay"],
        "accepted_states": [a["state"] for a in knowledge_report["accepted"]],
        "rejected_states": [r["state"] for r in knowledge_report["rejected"]],
        "accepted_oracles": len(oracle_report["accepted"]),
        "rejected_oracles": len(oracle_report["rejected"]),
        "hypotheses": len(hypothesis_report["accepted"]),
        "rejected_hypotheses": len(hypothesis_report["rejected"]),
        "knowledge_report": knowledge_report,
        "oracle_report": oracle_report,
        "hypothesis_report": hypothesis_report,
    }


def cmd_run_pipeline(
    *,
    repo: str,
    cfg: dict[str, Any],
    evidence_db: str = "",
    scg_path: str = "",
    audit_path: str = "",
    verdicts_path: str = "",
    report_path: str = "",
    work_dir: str = "",
    sitl_mode: str = "",
    discover: bool = False,
) -> dict[str, Any]:
    paths = cfg.get("paths") or {}
    evidence_db = evidence_db or paths.get("evidence_store", "eoeg/evidence_store.sqlite")
    scg_path = scg_path or paths.get("scg", "eoeg/scg.sqlite")
    audit_path = audit_path or paths.get("audit", "eoeg/audit.jsonl")
    verdicts_path = verdicts_path or paths.get("verdicts", "eoeg/verdicts.jsonl")
    report_path = report_path or paths.get("report", "eoeg/report.md")
    explicit_work_dir = bool(work_dir)
    work_dir = work_dir or paths.get("work_dir", "eoeg/run")
    framework = str((cfg.get("pipeline") or {}).get("framework", "ardupilot"))
    use_codeql = bool((cfg.get("pipeline") or {}).get("use_codeql", False))
    discover_enabled = bool(discover or (cfg.get("discover") or {}).get("enabled", False))
    knowledge_overlay: dict[str, Any] | None = None
    oracle_specs: dict[str, dict[str, Any]] | None = None
    candidates_path = ""
    discover_info: dict[str, Any] | None = None

    def _extract_and_build(
        registry: dict[str, Any] | None = None,
    ) -> tuple[str, int, dict[str, Any]]:
        if use_codeql:
            codeql_db = str(paths.get("codeql_db", "eoeg/codeql_db"))
            records = extract_codeql_evidence(repo, db_path=codeql_db)
            backend = "codeql"
        else:
            records = extract_source_evidence(repo, registry=registry)
            backend = "static_scan"
        count = _store_records(evidence_db, records, repo, framework)
        info = build_scg(evidence_db, scg_path, framework=framework, source_root=repo)
        return backend, count, info

    backend, record_count, scg_info = _extract_and_build()
    if discover_enabled:
        discover_info = cmd_discover(repo=repo, cfg=cfg, scg_path=scg_path)
        knowledge_overlay = discover_info["overlay"]
        if knowledge_overlay and (
            knowledge_overlay.get("states") or knowledge_overlay.get("commands")
        ):
            backend, record_count, scg_info = _extract_and_build(
                registry=knowledge.resolve_registry(knowledge_overlay)
            )
        oracle_specs = _oracle_specs_from_report(discover_info["oracle_report"], cfg)
        candidates_path = discover_info["candidates"]
    audit_info = cmd_audit(
        scg_path=scg_path, cfg=cfg, out_audit=audit_path, source_root=repo,
        knowledge_overlay=knowledge_overlay,
        oracle_specs=oracle_specs,
        candidates_path=candidates_path,
        trace_path=(str(Path(work_dir) / "trace.jsonl")
                    if explicit_work_dir else None),
    )
    verify_info = cmd_verify(
        audit_path=audit_path,
        out_verdicts=verdicts_path,
        cfg=cfg,
        work_dir=work_dir,
        sitl_mode=sitl_mode,
    )
    report_info = cmd_report(
        audit_path=audit_path,
        verdicts_path=verdicts_path,
        out_report=report_path,
        evidence_db=evidence_db,
        cfg=cfg,
        repo_path=repo,
    )
    result: dict[str, Any] = {
        "backend": backend,
        "evidence_db": str(evidence_db),
        "records": record_count,
        "scg": scg_info,
        "audit": audit_info,
        "verify": verify_info,
        "report": report_info,
    }
    if discover_info is not None:
        result["discover"] = {
            "knowledge": discover_info["knowledge"],
            "oracles": discover_info["oracles"],
            "candidates": discover_info["candidates"],
            "accepted_states": discover_info["accepted_states"],
            "rejected_states": discover_info["rejected_states"],
            "accepted_oracles": discover_info["accepted_oracles"],
            "rejected_oracles": discover_info["rejected_oracles"],
            "hypotheses": discover_info["hypotheses"],
            "rejected_hypotheses": discover_info["rejected_hypotheses"],
        }
    return result
