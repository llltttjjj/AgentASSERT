"""Evidence Orchestrator with the evidence-sufficiency stop rule (Innovation A).

The orchestrator only uses deterministic tools over the SCG and the source tree.
An LLM (when configured) may only rephrase descriptions; it never gates evidence.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from . import knowledge
from .models import EvidenceRecord, Finding, SCH, dumps_compact, make_evidence_id, utc_now
from .oracle_compiler import oracle_compilable
from .store import SCG, EvidenceStore


_DEFINITION_RE = re.compile(
    r"^\s*(?:[\w:<>]+[\s\*&]+)+[A-Za-z_]\w*::[A-Za-z_]\w*\s*\("
)


def _is_definition_line(text: str) -> bool:
    return bool(_DEFINITION_RE.match(text))


class TraceWriter:
    def __init__(self, path: str | Path | None):
        self.path = Path(path) if path else None
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text("", encoding="utf-8")

    def emit(self, event: str, **payload: Any) -> dict[str, Any]:
        entry = {"ts": utc_now(), "event": event, **payload}
        if self.path:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(dumps_compact(entry) + "\n")
        return entry


class EvidenceOrchestrator:
    def __init__(self, scg: SCG, cfg: dict[str, Any], trace_path: str | Path | None = None):
        self.scg = scg
        self.cfg = cfg
        self.root = Path(scg.source_root)
        self.evidence = cfg.get("evidence", {})
        self.window = int(self.evidence.get("window", 8))
        self.max_iterations = int(self.evidence.get("max_iterations", 6))
        self.trace = TraceWriter(trace_path)
        self.store = EvidenceStore(self.scg.evidence_path, create=False)
        self.ledger: list[dict[str, Any]] = []
        self._added_ids: list[str] = []

    def close(self) -> None:
        self.store.close()

    def _record_call(self, tool: str, args: dict[str, Any], summary: dict[str, Any]) -> None:
        entry = {"tool": tool, "args": args, "summary": summary}
        self.ledger.append(entry)
        self.trace.emit("tool_call", tool=tool, args=args, summary=summary)

    def query_state_contract(self, state: str) -> dict[str, Any]:
        contract = self.scg.get_state_contract(state)
        self._record_call(
            "query_state_contract", {"state": state},
            {
                "writers": len(contract["writers"]),
                "readers": len(contract["readers"]),
                "bridges": len(contract["bridges"]),
                "records": len(contract["records"]),
            },
        )
        return contract

    def query_write_path(self, command: str) -> list[dict[str, Any]]:
        path = [e.to_dict() for e in self.scg.get_write_path(command)]
        self._record_call(
            "query_write_path", {"command": command}, {"edges": len(path)}
        )
        return path

    def read_evidence(self, location: str, window: int | None = None) -> dict[str, Any]:
        """Read a source window around ``file:line`` (1-based inclusive)."""
        win = int(window if window is not None else self.window)
        rel_file, _, line_s = location.rpartition(":")
        if not rel_file:
            rel_file, line_s = location, "1"
        try:
            line_no = int(line_s)
        except ValueError:
            line_no = 1
        path = self.root / rel_file
        result: dict[str, Any] = {
            "location": location, "file": rel_file, "line": line_no,
            "window": win, "exists": path.exists(), "lines": [],
        }
        if path.exists():
            all_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            start = max(1, line_no - win)
            end = min(len(all_lines), line_no + win)
            result["lines"] = [
                {"line": n, "text": all_lines[n - 1]} for n in range(start, end + 1)
            ]
            result["snippet"] = (
                all_lines[line_no - 1] if 1 <= line_no <= len(all_lines) else ""
            )
        self._record_call(
            "read_evidence", {"location": location, "window": win},
            {"exists": result["exists"], "lines": len(result["lines"])},
        )
        return result

    def grep_state_usage(self, state: str, module: str) -> list[dict[str, Any]]:
        tokens = knowledge.STATES.get(state, {}).get("usage_tokens", [state])
        hits: list[dict[str, Any]] = []
        for rel in knowledge.READER_MODULE_FILES.get(module, []):
            path = self.root / rel
            if not path.exists():
                continue
            for idx, line in enumerate(
                path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1
            ):
                if any(tok in line for tok in tokens):
                    hits.append({"file": rel, "line": idx, "snippet": line.strip()})
        self._record_call(
            "grep_state_usage", {"state": state, "module": module},
            {"hits": len(hits)},
        )
        return hits

    def check_notification(
        self,
        writer_records: list[EvidenceRecord],
        reader_module: str,
        patterns: list[str],
        *,
        command: str = "",
        state: str = "",
    ) -> dict[str, Any]:
        """Search writer windows / reader hooks for notification calls.

        A miss is persisted as a ``negative`` direction EvidenceRecord; a
        positive hit is persisted with direction ``notification``.
        """
        compiled = knowledge.compile_patterns(patterns)
        matches: list[dict[str, Any]] = []
        rel_files: list[str] = []
        for rec in writer_records:
            if rec.file and rec.file not in rel_files:
                rel_files.append(rec.file)
        for rel in knowledge.READER_MODULE_FILES.get(reader_module, []):
            if (self.root / rel).exists() and rel not in rel_files:
                rel_files.append(rel)

        for rec in writer_records:
            path = self.root / rec.file
            if not rec.file or not path.exists():
                continue
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            start = max(1, rec.line - self.window)
            end = min(len(lines), rec.line + self.window)
            for line_no in range(start, end + 1):
                text = lines[line_no - 1]
                if text.strip().startswith("//") or _is_definition_line(text):
                    continue
                for pat in compiled:
                    if pat.search(text):
                        matches.append(
                            {
                                "file": rec.file, "line": line_no,
                                "pattern": pat.pattern, "snippet": text.strip(),
                                "scope": "writer_window",
                            }
                        )

        reader_hook_hits: list[dict[str, Any]] = []
        token = state.split("_")[0].lower() if state else ""
        for rel in knowledge.READER_MODULE_FILES.get(reader_module, []):
            path = self.root / rel
            if not path.exists():
                continue
            for line_no, text in enumerate(
                path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1
            ):
                hits_home_token = "home" in text.lower() or (token and token in text.lower())
                if not hits_home_token or _is_definition_line(text):
                    continue
                for pat in compiled:
                    if pat.search(text) and reader_module.lower() in text.lower():
                        reader_hook_hits.append(
                            {
                                "file": rel, "line": line_no,
                                "pattern": pat.pattern, "snippet": text.strip(),
                                "scope": "reader_hook",
                            }
                        )

        all_hits = matches + reader_hook_hits
        if all_hits:
            anchor = all_hits[0]
            rec_id = make_evidence_id(
                command, state, "notification", anchor["file"], anchor["line"],
                "check_notification", anchor["pattern"],
            )
            record = EvidenceRecord(
                record_id=rec_id, command=command, state=state,
                direction="notification", file=anchor["file"], line=anchor["line"],
                snippet=anchor["snippet"], codeql_query_name="check_notification",
                symbol="", module=reader_module,
                metadata={
                    "kind": "notification_hit", "patterns": list(patterns),
                    "hits": all_hits, "window": self.window,
                },
            )
        else:
            anchor_rec = writer_records[-1] if writer_records else None
            rel = anchor_rec.file if anchor_rec else ""
            line_no = anchor_rec.line if anchor_rec else 0
            rec_id = make_evidence_id(
                command, state, "negative", rel, line_no,
                "check_notification", reader_module,
            )
            record = EvidenceRecord(
                record_id=rec_id, command=command, state=state,
                direction="negative", file=rel, line=line_no,
                snippet=anchor_rec.snippet if anchor_rec else "",
                codeql_query_name="check_notification", symbol="",
                module=reader_module,
                metadata={
                    "kind": "notification_absence", "query": "check_notification",
                    "result": "miss", "reader_module": reader_module,
                    "patterns": list(patterns), "window": self.window,
                    "scanned_files": rel_files,
                },
            )
        self.store.add_record(record)
        self._added_ids.append(rec_id)
        summary = {"hit": bool(all_hits), "matches": len(all_hits), "record_id": rec_id}
        self._record_call(
            "check_notification",
            {"reader_module": reader_module, "patterns": list(patterns)},
            summary,
        )
        return {"hit": bool(all_hits), "matches": all_hits, "record_id": rec_id}



    # ------------------------------------------------------------------
    # Sufficiency gate (Innovation A)
    # ------------------------------------------------------------------
    def _evidence_records(self, record_ids: list[str]) -> list[EvidenceRecord]:
        out = []
        for rid in record_ids:
            rec = self.store.get(rid)
            if rec is not None:
                out.append(rec)
        return out

    def _logical_checks(self, sch: SCH) -> dict[str, Any]:
        """Run the deterministic evidence gathering sequence for one SCH."""
        contract = self.query_state_contract(sch.state)
        write_path = self.query_write_path(sch.command)
        usage_hits = self.grep_state_usage(sch.state, sch.reader_module)

        write_records = self._evidence_records(sch.write_path_refs)
        reader_files = set(knowledge.READER_MODULE_FILES.get(sch.reader_module, []))
        # Reader-side bridge records are not part of the writer notification path.
        write_records = [r for r in write_records if r.file not in reader_files]
        read_records = self._evidence_records(sch.read_refs)
        for rec in (write_records + read_records)[:12]:
            if rec.file and rec.line:
                self.read_evidence(f"{rec.file}:{rec.line}")

        patterns = (
            self.cfg.get("evidence", {}).get("notification_patterns")
            or knowledge.DEFAULT_NOTIFICATION_PATTERNS
        )
        notification = self.check_notification(
            write_records, sch.reader_module, patterns,
            command=sch.command, state=sch.state,
        )
        return {
            "contract": contract,
            "write_path": write_path,
            "usage_hits": usage_hits,
            "write_records": write_records,
            "read_records": read_records,
            "notification": notification,
        }

    def _missing_evidence(
        self, sch: SCH, gathered: dict[str, Any], notification_record_id: str
    ) -> list[dict[str, Any]]:
        missing: list[dict[str, Any]] = []
        write_records = gathered["write_records"]
        if not write_records:
            missing.append(
                {"slot": "write_path", "sch_id": sch.sch_id,
                 "detail": "no write/bridge evidence records resolved from SCG"}
            )
        if not any(r.direction == "write" for r in write_records):
            missing.append(
                {"slot": "state_write", "sch_id": sch.sch_id,
                 "detail": "no concrete state write record (store sink) resolved"}
            )
        if not gathered["read_records"]:
            missing.append(
                {"slot": "reader_consumption", "sch_id": sch.sch_id,
                 "detail": "no reader consumption evidence record resolved"}
            )
        neg = self.store.get(notification_record_id) if notification_record_id else None
        if neg is None:
            missing.append(
                {"slot": "notification_check", "sch_id": sch.sch_id,
                 "detail": "check_notification was not executed"}
            )
        elif neg.direction == "notification" and gathered["notification"]["hit"]:
            missing.append(
                {"slot": "notification_absence_confirmed", "sch_id": sch.sch_id,
                 "detail": "positive notification evidence found; absence claim refuted",
                 "record_id": notification_record_id}
            )
        if not gathered["usage_hits"]:
            missing.append(
                {"slot": "reader_usage", "sch_id": sch.sch_id,
                 "detail": "no state usage token in reader module"}
            )
        return missing

    def audit_sch(self, sch: SCH) -> Finding:
        self.ledger = []
        self._added_ids = []
        gathered: dict[str, Any] = {}
        missing: list[dict[str, Any]] = []
        iterations = 0
        for iterations in range(1, max(1, self.max_iterations) + 1):
            gathered = self._logical_checks(sch)
            notification_id = gathered["notification"]["record_id"]
            missing = self._missing_evidence(sch, gathered, notification_id)
            if not missing:
                break
        notification_id = gathered.get("notification", {}).get("record_id", "")

        evidence_refs = list(dict.fromkeys(sch.write_path_refs + sch.read_refs))
        negative_refs = [notification_id] if notification_id else []
        if notification_id:
            neg = self.store.get(notification_id)
            if neg is not None and neg.direction == "negative":
                sch.negative_query_refs = list(
                    dict.fromkeys(sch.negative_query_refs + [notification_id])
                )
                for clause in sch.clauses:
                    if clause.get("clause_id") == "C3_no_notification_on_change":
                        clause["record_ids"] = list(
                            dict.fromkeys(list(clause.get("record_ids", [])) + [notification_id])
                        )

        compilable, oracle_error = oracle_compilable(sch.expected_oracle)
        disable_A = bool(self.cfg.get("ablation", {}).get("disable_A", False))
        trace_path = str(self.trace.path) if self.trace.path else ""

        if not compilable:
            status = "oracle_gap"
            detail = f"Oracle preflight failed: {oracle_error}"
        elif missing and not disable_A:
            status = "evidence_gap"
            detail = "Missing requirement(s): " + "; ".join(
                f"{m['slot']} ({m['detail']})" for m in missing
            )
        else:
            status = "finding_with_evidence"
            detail = "Evidence sufficiency satisfied."

        if disable_A and missing and compilable:
            detail += " [ablation: disable_A=True bypassed the sufficiency gate]"

        finding = Finding(
            finding_id=stable_finding_id(sch.sch_id, status),
            sch_id=sch.sch_id,
            status=status,
            command=sch.command,
            state=sch.state,
            reader_module=sch.reader_module,
            hypothesis=sch.hypothesis,
            expected_oracle=sch.expected_oracle,
            clauses=sch.clauses,
            evidence_refs=evidence_refs,
            negative_refs=negative_refs,
            ledger=self.ledger,
            detail=detail,
            oracle_error=oracle_error,
            sufficiency_bypassed=bool(disable_A and missing),
            metadata={
                "missing": missing,
                "negative_records": [
                    r.to_dict() for r in self._evidence_records(negative_refs)
                ],
                "ablation": dict(self.cfg.get("ablation", {})),
                "trace_path": trace_path,
                "iterations": iterations,
            },
        )
        self.trace.emit(
            "gate_decision", finding_id=finding.finding_id, status=status,
            missing=[m["slot"] for m in missing], disable_A=disable_A,
        )
        return finding


def stable_finding_id(sch_id: str, status: str) -> str:
    from .models import stable_id as _sid

    return _sid("finding", sch_id, status)

