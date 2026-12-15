"""Deterministic clause-level Refiner.

Each hypothesis clause is kept, downgraded or refuted using only cited
EvidenceRecords (record_id + file:line).  An LLM, if present, only rephrases the
human-readable ``decision_reason``; decisions never depend on model output.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any

from . import knowledge
from .models import SCH, EvidenceRecord
from .oracle_compiler import compile_oracle
from .store import EvidenceStore


def _citation(rec: EvidenceRecord) -> dict[str, Any]:
    return {
        "record_id": rec.record_id,
        "file": rec.file,
        "line": rec.line,
        "direction": rec.direction,
        "snippet": rec.snippet,
        "location": f"{rec.file}:{rec.line}",
    }


def _records(store: EvidenceStore, record_ids: list[str]) -> list[EvidenceRecord]:
    out = []
    for rid in record_ids:
        rec = store.get(rid)
        if rec is not None:
            out.append(rec)
    return out


def _citations(records: list[EvidenceRecord], limit: int = 6) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for rec in records:
        key = f"{rec.file}:{rec.line}:{rec.direction}"
        if key in seen:
            continue
        seen.add(key)
        out.append(_citation(rec))
        if len(out) >= limit:
            break
    return out


def _reader_cache_scan(root: Path, reader_module: str, state: str) -> dict[str, Any]:
    info = knowledge.STATES.get(state, {})
    cache_regex = info.get("cache_field_regex", "")
    compiled = re.compile(cache_regex) if cache_regex else None
    cache_hits: list[dict[str, Any]] = []
    live_hits: list[dict[str, Any]] = []
    files = knowledge.READER_MODULE_FILES.get(reader_module, [])
    for rel in files:
        path = root / rel
        if not path.exists():
            continue
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        for idx, text in enumerate(lines, start=1):
            stripped = text.strip()
            if stripped.startswith("//") or stripped.startswith("*"):
                continue
            if compiled is not None and compiled.search(text):
                cache_hits.append({"file": rel, "line": idx, "snippet": stripped})
            if any(re.search(p, text) for p in info.get("load_patterns", [])):
                live_hits.append({"file": rel, "line": idx, "snippet": stripped})
    return {
        "cache_hits": cache_hits,
        "live_hits": live_hits,
        "files_scanned": [f for f in files if (root / f).exists()],
    }


def _set_clause(
    clause: dict[str, Any],
    *,
    decision: str,
    status: str,
    reason: str,
    citations: list[dict[str, Any]],
) -> dict[str, Any]:
    clause = dict(clause)
    clause["decision"] = decision
    clause["status"] = status
    clause["decision_reason"] = reason
    clause["citations"] = citations
    return clause


def refine_sch(
    sch: SCH,
    store: EvidenceStore,
    cfg: dict[str, Any],
    source_root: str | Path,
) -> SCH:
    """Refine every clause of ``sch``; returns a new SCH with decisions."""
    root = Path(source_root)
    out = copy.deepcopy(sch)
    refined: list[dict[str, Any]] = []
    for clause in out.clauses:
        cid = clause.get("clause_id", "")
        recs = _records(store, clause.get("record_ids", []))
        citations = _citations(recs)
        if cid == "C1_write_path_complete":
            has_write = any(r.direction == "write" for r in recs)
            has_chain = any(r.direction in {"bridge", "command"} for r in recs)
            if has_write and has_chain:
                refined.append(_set_clause(
                    clause, decision="keep", status="kept",
                    reason=(
                        "Write chain is supported by cited command/bridge/store "
                        "records ending in a concrete state write."
                    ),
                    citations=citations,
                ))
            elif not recs:
                refined.append(_set_clause(
                    clause, decision="refute", status="refuted",
                    reason="No cited evidence connects the command to the state.",
                    citations=citations,
                ))
            else:
                refined.append(_set_clause(
                    clause, decision="downgrade", status="downgraded",
                    reason=(
                        "Chain is partially supported: missing a concrete state "
                        "write or bridge record."
                    ),
                    citations=citations,
                ))
        elif cid == "C2_reader_consumes_state":
            if recs:
                refined.append(_set_clause(
                    clause, decision="keep", status="kept",
                    reason=(
                        f"{out.reader_module} consumes {out.state} at cited "
                        f"source locations."
                    ),
                    citations=citations,
                ))
            else:
                refined.append(_set_clause(
                    clause, decision="refute", status="refuted",
                    reason=f"No consumer load of {out.state} found in reader.",
                    citations=citations,
                ))
        elif cid == "C3_no_notification_on_change":
            positives = [r for r in recs if r.direction == "notification"]
            negatives = [r for r in recs if r.direction == "negative"]
            if positives:
                refined.append(_set_clause(
                    clause, decision="refute", status="refuted",
                    reason=(
                        "Notification/invalidation evidence exists for the reader "
                        "module, refuting the absence claim."
                    ),
                    citations=_citations(positives) + citations,
                ))
            elif negatives:
                refined.append(_set_clause(
                    clause, decision="keep", status="kept",
                    reason=(
                        "Negative notification query returned no invalidation or "
                        "notify call in writer windows or reader hooks."
                    ),
                    citations=_citations(negatives) + citations,
                ))
            else:
                refined.append(_set_clause(
                    clause, decision="downgrade", status="downgraded",
                    reason=(
                        "Notification absence has not been checked with a "
                        "negative query."
                    ),
                    citations=citations,
                ))

        elif cid == "C4_reader_not_cached":
            scan = _reader_cache_scan(root, out.reader_module, out.state)
            if scan["live_hits"] and not scan["cache_hits"]:
                item = _set_clause(
                    clause, decision="refute", status="refuted",
                    reason=(
                        "Reader calls the live accessor and has no cached home "
                        "field; the stale-cache subclaim is refuted."
                    ),
                    citations=citations,
                )
            elif scan["cache_hits"] and scan["live_hits"]:
                item = _set_clause(
                    clause, decision="downgrade", status="downgraded",
                    reason=(
                        "Reader has both a cached home-like field and live "
                        "accessor calls; a stale cache path is unresolved."
                    ),
                    citations=citations,
                )
            elif not scan["live_hits"]:
                item = _set_clause(
                    clause, decision="downgrade", status="downgraded",
                    reason="No live accessor read discovered in the reader module.",
                    citations=citations,
                )
            else:
                item = _set_clause(
                    clause, decision="keep", status="kept",
                    reason="Reader uses a live accessor without a cache field.",
                    citations=citations,
                )
            item["scan"] = scan
            refined.append(item)
        elif cid == "C5_oracle_compilable":
            compiled = compile_oracle(out.expected_oracle)
            if compiled.get("status") == "compiled":
                item = _set_clause(
                    clause, decision="keep", status="kept",
                    reason=(
                        f"Oracle mode '{compiled['mode']}' compiled into "
                        f"{len(compiled['rules'])} deterministic rules."
                    ),
                    citations=citations,
                )
            else:
                item = _set_clause(
                    clause, decision="refute", status="refuted",
                    reason=f"Oracle compilation failed: {compiled.get('error', '')}",
                    citations=citations,
                )
            item["compiled_oracle"] = compiled
            refined.append(item)
        else:
            refined.append(_set_clause(
                clause, decision="keep" if recs else "downgrade",
                status="kept" if recs else "downgraded",
                reason="Clause evaluated with generic citation check.",
                citations=citations,
            ))
    out.clauses = refined
    out.planner_meta = dict(out.planner_meta)
    out.planner_meta["refiner"] = {
        "version": "eoeg.refiner.v1",
        "deterministic": True,
        "decisions": {c["clause_id"]: c["decision"] for c in refined},
    }
    return out

