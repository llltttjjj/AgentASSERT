"""Report generation: Verified-only detailed vulnerability report."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .models import SCH, EvidenceRecord, Finding, Verdict


def _md_escape(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _record_table(records: list[EvidenceRecord]) -> list[str]:
    lines = [
        "| record_id | direction | file:line | module | snippet |",
        "|---|---|---|---|---|",
    ]
    for rec in records:
        lines.append(
            "| {rid} | {direction} | `{file}:{line}` | {module} | `{snippet}` |".format(
                rid=rec.record_id,
                direction=_md_escape(rec.direction),
                file=_md_escape(rec.file),
                line=rec.line,
                module=_md_escape(rec.module),
                snippet=_md_escape(rec.snippet)[:120],
            )
        )
    return lines


def render_report(
    *,
    findings: list[Finding],
    verdicts: list[Verdict],
    schs: list[SCH],
    store: Any,
    cfg: dict[str, Any],
    evidence_path: str = "",
    audit_path: str = "",
    verdicts_path: str = "",
    repo_path: str = "reference/ardupilot",
) -> str:
    """Render a Markdown report; only Verified verdicts get detail sections."""
    sch_by_id = {sch.sch_id: sch for sch in schs}
    finding_by_id = {f.finding_id: f for f in findings}
    verified = [v for v in verdicts if v.verdict == "Verified"]
    counts = {
        state: sum(1 for v in verdicts if v.verdict == state)
        for state in ("Verified", "Refuted", "Inconclusive")
    }
    lines: list[str] = [
        "# EOEG-Agent Audit Report",
        "",
        "## Summary",
        "",
        f"- Hypotheses audited: {len(findings)}",
        f"- Verdicts: Verified={counts['Verified']}, "
        f"Refuted={counts['Refuted']}, Inconclusive={counts['Inconclusive']}",
        "- Reporting policy: **only Verified findings are reported as "
        "vulnerabilities**; Refuted/Inconclusive items are listed in the "
        "verdict table without vulnerability detail.",
        "",
        "## Verdict Overview",
        "",
        "| finding_id | command | state | reader_module | verdict | mode |",
        "|---|---|---|---|---|---|",
    ]
    for v in verdicts:
        f = finding_by_id.get(v.finding_id)
        lines.append(
            "| {fid} | {cmd} | {state} | {reader} | {verdict} | {mode} |".format(
                fid=v.finding_id,
                cmd=_md_escape(f.command if f else ""),
                state=_md_escape(f.state if f else ""),
                reader=_md_escape(f.reader_module if f else ""),
                verdict=v.verdict,
                mode=v.mode,
            )
        )
    lines.append("")
    if not verified:
        lines.extend([
            "## Verified Findings", "",
            "_No finding passed deterministic SITL oracle verification._", "",
        ])
        return "\n".join(lines)
    lines.extend(["## Verified Findings", ""])
    for idx, v in enumerate(verified, start=1):
        f = finding_by_id.get(v.finding_id)
        sch = sch_by_id.get(v.sch_id)
        if f is None or sch is None:
            continue
        lines.extend(_verified_section(idx, f, sch, v, store))
    return "\n".join(lines)


def _verified_section(idx, f, sch, v, store):
    lines: list[str] = [
        f"### V{idx}. {f.command} -> {f.state} -> {f.reader_module}",
        "",
        f"- **Finding ID**: `{f.finding_id}`",
        f"- **Verdict**: `{v.verdict}` (mode `{v.mode}`, deterministic="
        f"{v.deterministic})",
        f"- **Hypothesis**: {f.hypothesis}",
        f"- **Explanation**: {v.explanation}",
        "",
        "#### State-Contract Hypothesis (SCH)",
        "",
        f"- **Command**: `{sch.command}`",
        f"- **State**: `{sch.state}`",
        f"- **Reader module**: `{sch.reader_module}`",
        f"- **Description**: {sch.description}",
        "",
        "| clause | decision | status | reason | citations |",
        "|---|---|---|---|---|",
    ]
    for clause in sch.clauses:
        cites = "; ".join(
            f"`{c['location']}` ({c['record_id']})"
            for c in clause.get("citations", [])
        )
        lines.append(
            "| {cid} | {decision} | {status} | {reason} | {cites} |".format(
                cid=clause.get("clause_id", ""),
                decision=_md_escape(clause.get("decision", "")),
                status=_md_escape(clause.get("status", "")),
                reason=_md_escape(clause.get("decision_reason", "")),
                cites=_md_escape(cites),
            )
        )
    lines.extend(["", "#### Evidence Chain", ""])
    chain_ids: list[str] = []
    for rid in list(sch.write_path_refs) + list(sch.read_refs):
        if rid not in chain_ids:
            chain_ids.append(rid)
    chain_records = [
        r for r in (store.get(rid) for rid in chain_ids) if r is not None
    ]
    lines.extend(_record_table(chain_records))
    lines.extend(["", "#### Negative Queries (Notification Absence)", ""])
    if f.negative_refs:
        for rid in f.negative_refs:
            rec = store.get(rid)
            if rec is None:
                continue
            meta = rec.metadata or {}
            lines.append(
                f"- `{rec.record_id}` `{rec.file}:{rec.line}` result="
                f"`{meta.get('result', rec.direction)}` patterns="
                f"`{meta.get('patterns', [])}` scanned files="
                f"`{meta.get('scanned_files', [])}`"
            )
    else:
        lines.append("- (no persisted negative records)")
    lines.extend([
        "", "#### Compiled Oracle Rules", "",
        "| rule | expr | expected | description |",
        "|---|---|---|---|",
    ])
    for rule in v.metadata.get("compiled_oracle", {}).get("rules", []):
        lines.append(
            "| {id} | `{expr}` | `{val}` | {desc} |".format(
                id=rule.get("id", ""),
                expr=_md_escape(rule.get("expr", "")),
                val=_md_escape(rule.get("value", "")),
                desc=_md_escape(rule.get("description", "")),
            )
        )
    lines.extend([
        "", "#### Oracle Evaluation", "",
        "| rule | observed | expected | passed |",
        "|---|---|---|---|",
    ])
    for res in v.oracle_results:
        lines.append(
            f"| {res.get('id', '')} | {_md_escape(res.get('observed'))} | "
            f"{_md_escape(res.get('expected'))} | {res.get('passed')} |"
        )
    sitl_mode = str((v.diagnostics or {}).get("sitl_mode", "") or "")
    repro_mode = "real" if sitl_mode in {"sitl", "real"} else "mock"
    lines.extend([
        "", "#### Reproduction", "",
        f"- **Synthesized SITL script**: `{v.script_path}`",
        "",
        "```bash",
        "PYTHONPATH=src .venv/bin/python -m eoeg.cli run-pipeline \\",
        f"  --repo reference/ardupilot --no-human-evidence --sitl-mode {repro_mode}",
        "```",
        "",
        "#### SITL Log Excerpt", "",
        "```text", (v.log_excerpt or "")[:1200], "```", "",
    ])
    return lines


def write_report(path: str | Path, markdown: str) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(markdown, encoding="utf-8")
    return out

