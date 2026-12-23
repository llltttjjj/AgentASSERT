"""LLM-assisted discovery of knowledge, hypotheses and oracle drafts.

The LLM only *proposes* structured candidates.  Deterministic checks over the
source tree (``SourceIndex``) and the EvidenceStore decide what is accepted:
every accepted knowledge entry and hypothesis is bound to real ``file:line``
or ``record_id`` evidence, and oracle drafts are compiled with the closed rule
vocabulary in ``oracle_compiler``.  Nothing here can mark a finding Verified.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from . import knowledge
from .llm import BaseLLM, make_llm
from .models import stable_id, utc_now
from .oracle_compiler import (
    REQUIRED_PARAMS,
    SUPPORTED_MODES,
    compile_oracle,
    oracle_compilable,
)
from .sources import SourceIndex
from .store import SCG

STATE_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,47}$")
IDENT_RE = re.compile(r"^[A-Za-z_]\w*$")
COMMAND_RE = re.compile(r"^MAV_CMD_[A-Z0-9_]+$")


def parse_json_payload(text: str) -> Any:
    """Extract the first JSON value from an LLM text response."""
    raw = (text or "").strip()
    if not raw:
        return {}
    fence = re.search(r"```(?:json)?\s*(.*?)```", raw, re.S | re.I)
    if fence:
        raw = fence.group(1).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        start = raw.find(opener)
        end = raw.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(raw[start : end + 1])
            except json.JSONDecodeError:
                continue
    return {}


def _list_candidates(parsed: Any, key: str, item_key: str) -> list[dict[str, Any]]:
    if isinstance(parsed, list):
        return [c for c in parsed if isinstance(c, dict)]
    if isinstance(parsed, dict):
        value = parsed.get(key)
        if isinstance(value, list):
            return [c for c in value if isinstance(c, dict)]
        if isinstance(parsed.get(item_key), str):
            return [parsed]
    return []


def _as_str_list(value: Any) -> list[str]:
    """Coerce an LLM-provided scalar/list into a clean list of strings."""
    if isinstance(value, str):
        items: list[Any] = [value]
    elif isinstance(value, (list, tuple, set)):
        items = [item for item in value if isinstance(item, (str, int, float))]
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        items = [value]
    else:
        items = []
    return [str(item).strip() for item in items if str(item).strip()]


def _as_dict(value: Any) -> dict[str, Any]:
    """Coerce an LLM-provided mapping; wrap list/scalar values instead of crashing."""
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, list):
        return {"items": value}
    if value is None or value == "":
        return {}
    return {"value": value}


def _pattern_hits(
    index: SourceIndex, compiled: re.Pattern[str], limit: int = 5
) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for rel in index.files:
        for idx, text in enumerate(index.lines(rel), start=1):
            stripped = text.strip()
            if not stripped or stripped.startswith("//") or stripped.startswith("*"):
                continue
            if compiled.search(text):
                hits.append({"file": rel, "line": idx, "snippet": stripped[:200]})
                if len(hits) >= limit:
                    return hits
    return hits


def _merge_overlays(overlays: list[dict[str, Any]]) -> dict[str, Any]:
    merged: dict[str, Any] = {
        "states": {},
        "commands": {},
        "reader_module_files": {},
    }
    for overlay in overlays:
        for key in ("states", "commands", "reader_module_files"):
            for name, value in (overlay.get(key) or {}).items():
                merged[key].setdefault(name, value)
    return merged


def validate_knowledge_candidate(
    candidate: dict[str, Any],
    index: SourceIndex,
    *,
    max_hits: int = 20,
) -> tuple[dict[str, Any] | None, list[str], dict[str, Any]]:
    """Validate one LLM-proposed state entry against the source tree.

    Returns ``(accepted_entry_or_None, rejection_reasons, evidence)``.
    """
    reasons: list[str] = []
    evidence: dict[str, Any] = {}
    if not isinstance(candidate, dict):
        return None, ["candidate is not an object"], evidence

    state = str(candidate.get("state", "")).strip()
    if not STATE_NAME_RE.match(state):
        return None, [f"invalid state name: {state!r}"], evidence
    if state in knowledge.STATES:
        return None, [f"state '{state}' already in deterministic registry"], evidence

    store_symbols = _as_str_list(candidate.get("store_symbols"))
    store_fields = _as_str_list(candidate.get("store_fields"))
    load_patterns = _as_str_list(candidate.get("load_patterns"))
    commands = _as_str_list(candidate.get("commands"))
    reader_modules = _as_str_list(candidate.get("reader_modules"))
    for name, values in (
        ("store_symbols", store_symbols),
        ("store_fields", store_fields),
        ("load_patterns", load_patterns),
        ("commands", commands),
        ("reader_modules", reader_modules),
    ):
        if not values:
            reasons.append(f"{name} is empty")

    symbol_hits: list[dict[str, Any]] = []
    for sym in store_symbols[:8]:
        leaf = sym.split("::")[-1]
        if not IDENT_RE.match(leaf):
            reasons.append(f"invalid store symbol: {sym!r}")
            continue
        hits = index.grep(rf"\b{re.escape(leaf)}\s*\(", limit=5)
        if not hits:
            reasons.append(f"store symbol not found in source: {sym}")
        symbol_hits.extend(hits)
    evidence["store_symbol_hits"] = symbol_hits[:max_hits]

    field_hits: list[dict[str, Any]] = []
    for field in store_fields[:8]:
        if not IDENT_RE.match(field):
            reasons.append(f"invalid store field: {field!r}")
            continue
        hits = index.grep(
            rf"\b{re.escape(field)}\b\s*(?:\[[^\]\n]*\])?\s*=\s*[^=]",
            limit=5,
        )
        if not hits:
            reasons.append(f"store field assignment not found in source: {field}")
        field_hits.extend(hits)
    evidence["store_field_hits"] = field_hits[:max_hits]

    valid_patterns: list[str] = []
    load_hits: list[dict[str, Any]] = []
    for pattern in load_patterns[:8]:
        try:
            compiled = re.compile(pattern)
        except re.error as exc:
            reasons.append(f"invalid load pattern {pattern!r}: {exc}")
            continue
        valid_patterns.append(pattern)
        hits = _pattern_hits(index, compiled, limit=5)
        if not hits:
            reasons.append(f"load pattern matched no source line: {pattern}")
        load_hits.extend(hits)
    evidence["load_hits"] = load_hits[:max_hits]

    command_hits: list[dict[str, Any]] = []
    for command in commands[:4]:
        if not COMMAND_RE.match(command):
            reasons.append(f"invalid MAVLink command name: {command!r}")
            continue
        if command in knowledge.COMMANDS:
            reasons.append(f"command already registered: {command}")
            continue
        hits = index.grep(rf"\b{re.escape(command)}\b", limit=3)
        if not hits:
            reasons.append(f"command not found in source: {command}")
        command_hits.extend(hits)
    evidence["command_hits"] = command_hits[:10]

    reader_files: dict[str, list[str]] = {}
    for module in reader_modules[:4]:
        if not IDENT_RE.match(module):
            reasons.append(f"invalid reader module name: {module!r}")
            continue
        files = index.resolve_module_files(module)
        if not files:
            reasons.append(f"reader module has no source files: {module}")
        else:
            reader_files[module] = files
    evidence["reader_files"] = reader_files

    cache_regex = str(candidate.get("cache_field_regex") or "")
    if cache_regex:
        try:
            re.compile(cache_regex)
        except re.error as exc:
            reasons.append(f"invalid cache_field_regex: {exc}")

    if reasons:
        return None, reasons, evidence

    entry = {
        "display_name": str(candidate.get("display_name") or state.replace("_", " "))[:120],
        "store_symbols": store_symbols[:8],
        "store_fields": store_fields[:8],
        "load_patterns": valid_patterns,
        "cache_field_regex": cache_regex,
        "usage_tokens": [
            str(t) for t in (candidate.get("usage_tokens") or valid_patterns[:2])
        ][:8],
        "commands": commands[:4],
        "reader_modules": reader_modules[:4],
        "discovered": True,
    }
    handler_hint = str(candidate.get("handler_hint") or "")
    overlay = {
        "states": {state: entry},
        "commands": {
            command: {
                "state": state,
                "handler_hint": handler_hint,
                "write_call_patterns": [
                    rf"\b{re.escape(sym.split('::')[-1])}\s*\("
                    for sym in store_symbols[:4]
                ],
                "reader_modules": reader_modules[:4],
                "discovered": True,
            }
            for command in commands[:4]
        },
        "reader_module_files": reader_files,
    }
    accepted = {
        "state": state,
        "entry": entry,
        "overlay": overlay,
        "evidence": evidence,
    }
    return accepted, [], evidence


def discover_knowledge(
    repo_root: str | Path,
    cfg: dict[str, Any],
    *,
    llm: BaseLLM | None = None,
    scg: SCG | None = None,
) -> dict[str, Any]:
    """Ask the LLM for new state entries and keep only source-grounded ones."""
    settings = cfg.get("discover") or {}
    llm = llm or make_llm(cfg)
    filters = _as_str_list(settings.get("path_filters"))
    index = SourceIndex(
        repo_root,
        max_files=int(settings.get("max_files", 4000)),
        include=filters or None,
    )
    payload: dict[str, Any] = {
        "instructions": (
            "Propose NEW shared-state entries for a state-contract vulnerability "
            "audit of this C++ repository. Return ONLY JSON: {\"states\": [...]}. "
            "Each state object must contain: state (snake_case), display_name, "
            "store_symbols (bare function/method identifiers that write the state; "
            "NO Class:: prefix, NO parentheses or argument lists), "
            "store_fields (bare member-field identifiers assigned by those writers; "
            "NO Class:: prefix or access operator), load_patterns "
            "(regexes matched against literal source lines that read the state), "
            "cache_field_regex, usage_tokens, "
            "commands (bare MAV_CMD_* entries that mutate it), reader_modules (bare "
            "module names such as AC_Fence that consume it and might miss a "
            "notification), handler_hint. "
            "Only propose entries you can ground in the source_inventory files."
        ),
        "existing_states": sorted(knowledge.STATES),
        "existing_commands": sorted(knowledge.COMMANDS),
        "source_inventory": index.files,
    }
    if scg is not None:
        try:
            payload["scg_commands"] = sorted({n.name for n in scg.nodes("command")})
            payload["scg_states"] = sorted({n.name for n in scg.nodes("state")})
        except Exception:
            payload["scg_commands"] = []
            payload["scg_states"] = []

    response = llm.generate("discover_knowledge", payload)
    parsed = parse_json_payload(response.text)
    candidates = _list_candidates(parsed, "states", "state")
    max_candidates = int(settings.get("max_candidates", 12))
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for candidate in candidates[:max_candidates]:
        result, reasons, evidence = validate_knowledge_candidate(candidate, index)
        if result is not None:
            accepted.append(result)
        else:
            rejected.append(
                {
                    "state": str((candidate or {}).get("state", "")),
                    "reasons": reasons,
                    "evidence": evidence,
                }
            )
    return {
        "repo_root": str(index.root),
        "path_filters": filters,
        "inventory_files": len(index.files),
        "accepted": accepted,
        "rejected": rejected,
        "overlay": _merge_overlays([a["overlay"] for a in accepted]),
        "llm": response.to_dict(),
        "discovered_at": utc_now(),
    }


def discover_oracles(
    cfg: dict[str, Any],
    *,
    llm: BaseLLM | None = None,
    knowledge_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Draft oracle specs; existing modes and generic drafts are compiled deterministically."""
    settings = cfg.get("discover") or {}
    llm = llm or make_llm(cfg)
    payload: dict[str, Any] = {
        "instructions": (
            "Propose deterministic SITL oracle specs. Return ONLY JSON: "
            "{\"oracles\": [{state, mode, params, assertions}]}. For an existing "
            f"mode {list(SUPPORTED_MODES)}, params MUST contain every key listed in "
            "required_params[mode] with numeric values (missing keys reject the "
            "draft). For a NEW mode set \"drafted\": true and provide assertions as a "
            "list of {id, field, op, value, description} where op is one of "
            "eq, ne, le, lt, ge, gt, in. Only use telemetry-observable fields."
        ),
        "supported_modes": list(SUPPORTED_MODES),
        "required_params": {
            mode: list(REQUIRED_PARAMS[mode]) for mode in SUPPORTED_MODES
        },
        "known_states": sorted(knowledge.STATES),
    }
    if knowledge_report:
        payload["discovered_states"] = [
            a["state"] for a in knowledge_report.get("accepted", [])
        ]
    response = llm.generate("discover_oracle", payload)
    parsed = parse_json_payload(response.text)
    candidates = _list_candidates(parsed, "oracles", "mode")
    max_candidates = int(settings.get("max_candidates", 12))
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for candidate in candidates[:max_candidates]:
        spec = dict(candidate)
        if not isinstance(spec.get("mode"), str):
            rejected.append({"mode": "", "reasons": ["oracle mode is missing"]})
            continue
        if spec["mode"] not in SUPPORTED_MODES:
            spec["drafted"] = True
        ok, error = oracle_compilable(spec)
        if not ok:
            rejected.append({"mode": spec.get("mode", ""), "reasons": [error]})
            continue
        compiled = compile_oracle(spec)
        if compiled.get("status") != "compiled":
            rejected.append({
                "mode": spec.get("mode", ""),
                "reasons": [str(compiled.get("error", "compile failed"))],
            })
            continue
        stored_spec = {
            key: spec[key]
            for key in ("state", "mode", "params", "assertions", "drafted")
            if key in spec
        }
        stored_spec.setdefault("state", "")
        stored_spec.setdefault("params", {})
        accepted.append({
            "spec": stored_spec,
            "compiled": compiled,
            "deterministic": True,
        })
    return {
        "accepted": accepted,
        "rejected": rejected,
        "llm": response.to_dict(),
        "discovered_at": utc_now(),
    }


def _pair_record_ids(pair: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    for edge in (
        list(pair.get("write_edges") or [])
        + list(pair.get("read_edges") or [])
        + list(pair.get("bridge_edges") or [])
    ):
        if isinstance(edge, dict):
            rid = str(edge.get("record_id", ""))
        else:
            rid = str(getattr(edge, "record_id", ""))
        if rid and rid not in ids:
            ids.append(rid)
    return ids


def _validate_hypothesis_candidate(
    candidate: dict[str, Any],
    store: Any,
) -> dict[str, Any] | None:
    if not isinstance(candidate, dict):
        return None
    command = str(candidate.get("command", "")).strip()
    state = str(candidate.get("state", "")).strip()
    reader_module = str(candidate.get("reader_module", "")).strip()
    hypothesis = str(candidate.get("hypothesis", "")).strip()
    if not command or not state or not reader_module or not hypothesis:
        return None
    raw_refs = _as_str_list(candidate.get("record_ids"))
    if not raw_refs:
        return None
    records = []
    for rid in raw_refs:
        rec = store.get(rid)
        if rec is None:
            return None
        records.append(rec)
    write_ids = [
        r.record_id for r in records
        if r.direction in {"command", "write", "bridge"}
    ]
    read_ids = [r.record_id for r in records if r.direction == "read"]
    if not write_ids or not read_ids:
        return None
    return {
        "candidate_id": stable_id("cand", command, state, reader_module, hypothesis),
        "command": command,
        "state": state,
        "reader_module": reader_module,
        "hypothesis": hypothesis[:500],
        "description": str(candidate.get("description", ""))[:500],
        "preconditions": _as_dict(candidate.get("preconditions")),
        "record_ids": [r.record_id for r in records],
        "write_record_ids": write_ids,
        "read_record_ids": read_ids,
        "file_line_refs": [f"{r.file}:{r.line}" for r in records],
        "source": "llm_discovery",
        "created_at": utc_now(),
    }


def discover_hypotheses(
    scg: SCG | None,
    cfg: dict[str, Any],
    *,
    llm: BaseLLM | None = None,
) -> dict[str, Any]:
    """Ask the LLM for candidate hypotheses bound to existing evidence records.

    Candidates referencing unknown record ids are rejected; accepted candidates
    are persisted as ``candidates.jsonl`` for the audit stage.
    """
    settings = cfg.get("discover") or {}
    llm = llm or make_llm(cfg)
    if scg is None:
        return {
            "accepted": [],
            "rejected": [],
            "llm": {
                "text": "", "tier": "", "model": "",
                "used_network": False, "error": "",
            },
            "discovered_at": utc_now(),
        }
    max_pairs = int(settings.get("max_pairs", 8))
    store = scg.open_evidence()
    pair_payload: list[dict[str, Any]] = []
    try:
        for pair in scg.enumerate_write_read_pairs()[:max_pairs]:
            record_ids = _pair_record_ids(pair)
            for edge in scg.get_write_path(pair["command"]):
                if edge.record_id not in record_ids:
                    record_ids.append(edge.record_id)
            records = []
            for rid in record_ids[:16]:
                rec = store.get(rid)
                if rec is None:
                    continue
                records.append({
                    "record_id": rec.record_id,
                    "direction": rec.direction,
                    "file": rec.file,
                    "line": rec.line,
                    "snippet": rec.snippet[:200],
                })
            pair_payload.append({
                "command": pair["command"],
                "state": pair["state"],
                "reader_module": pair["reader_module"],
                "records": records,
            })
        payload = {
            "instructions": (
                "Given state-contract write/read pairs with evidence records, "
                "propose candidate vulnerability hypotheses. Return ONLY JSON: "
                "{\"hypotheses\": [{command, state, reader_module, hypothesis, "
                "description, record_ids, preconditions}]}. Every record_id must "
                "come from the provided pair records; unbound hypotheses are "
                "discarded."
            ),
            "pairs": pair_payload,
        }
        response = llm.generate("discover_hypothesis", payload)
        parsed = parse_json_payload(response.text)
        candidates = _list_candidates(parsed, "hypotheses", "hypothesis")
        max_candidates = int(settings.get("max_hypotheses", 12))
        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for candidate in candidates[:max_candidates]:
            check = _validate_hypothesis_candidate(candidate, store)
            if check is None:
                rejected.append({
                    "hypothesis": str(candidate.get("hypothesis", ""))[:160],
                    "reasons": ["hypothesis is not bound to valid evidence"],
                })
                continue
            accepted.append(check)
    finally:
        store.close()
    return {
        "accepted": accepted,
        "rejected": rejected,
        "llm": response.to_dict(),
        "discovered_at": utc_now(),
    }


def load_knowledge_overlay(path: str | Path) -> dict[str, Any]:
    """Load a persisted discovery report and return its merged overlay."""
    p = Path(path)
    empty = {"states": {}, "commands": {}, "reader_module_files": {}}
    if not p.exists():
        return empty
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty
    overlay = data.get("overlay")
    if isinstance(overlay, dict):
        return _merge_overlays([overlay])
    return empty

