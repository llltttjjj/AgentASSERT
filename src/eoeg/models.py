"""Shared data models for EOEG-Agent.

All records are plain dataclasses with ``to_dict`` helpers so they can be written
to JSONL and SQLite without pulling in the legacy IMF stack.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def stable_id(prefix: str, *parts: Any) -> str:
    payload = "|".join(str(p) for p in parts)
    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}-{digest}"


@dataclass
class EvidenceRecord:
    """One static evidence item.

    Required fields (per specification): record_id, command, state, direction,
    file, line, snippet, codeql_query_name.  Extra provenance lives in ``symbol``,
    ``module`` and ``metadata``.
    """

    record_id: str
    command: str
    state: str
    direction: str  # command | write | read | bridge | negative
    file: str
    line: int
    snippet: str
    codeql_query_name: str
    symbol: str = ""
    module: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EvidenceRecord":
        return cls(
            record_id=data["record_id"],
            command=data.get("command", ""),
            state=data.get("state", ""),
            direction=data["direction"],
            file=data.get("file", ""),
            line=int(data.get("line", 0) or 0),
            snippet=data.get("snippet", ""),
            codeql_query_name=data.get("codeql_query_name", ""),
            symbol=data.get("symbol", ""),
            module=data.get("module", ""),
            metadata=dict(data.get("metadata") or {}),
        )


def make_evidence_id(
    command: str,
    state: str,
    direction: str,
    file: str,
    line: int,
    query: str,
    symbol: str = "",
) -> str:
    return stable_id(
        "ev", command, state, direction, file, line, query, symbol
    )


@dataclass
class SCGNode:
    node_id: str
    node_type: str  # command | state | module | function
    name: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SCGEdge:
    edge_id: str
    src: str
    dst: str
    edge_type: str  # write | read | bridge
    record_id: str
    kind: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Gap:
    gap_type: str  # evidence_gap | oracle_gap
    missing: list[dict[str, Any]] = field(default_factory=list)
    detail: str = ""
    oracle_error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SCH:
    """State-Contract Hypothesis shared by the Planner, Orchestrator, Refiner,
    Oracle Compiler, Synthesizer and Verifier."""

    sch_id: str
    command: str
    state: str
    reader_module: str
    hypothesis: str
    description: str
    expected_oracle: dict[str, Any]
    preconditions: dict[str, Any] = field(default_factory=dict)
    clauses: list[dict[str, Any]] = field(default_factory=list)
    write_path_refs: list[str] = field(default_factory=list)
    read_refs: list[str] = field(default_factory=list)
    bridge_refs: list[str] = field(default_factory=list)
    negative_query_refs: list[str] = field(default_factory=list)
    scg_edge_ids: list[str] = field(default_factory=list)
    framework: str = "ardupilot"
    planner_meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SCH":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class Finding:
    """Output of the Evidence Orchestrator: a gated hypothesis or a gap."""

    finding_id: str
    sch_id: str
    status: str  # finding_with_evidence | evidence_gap | oracle_gap
    command: str
    state: str
    reader_module: str
    hypothesis: str
    expected_oracle: dict[str, Any] = field(default_factory=dict)
    clauses: list[dict[str, Any]] = field(default_factory=list)
    evidence_refs: list[str] = field(default_factory=list)
    negative_refs: list[str] = field(default_factory=list)
    ledger: list[dict[str, Any]] = field(default_factory=list)
    detail: str = ""
    oracle_error: str = ""
    sufficiency_bypassed: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Finding":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class Verdict:
    """Three-state deterministic SITL oracle verdict."""

    verdict_id: str
    finding_id: str
    sch_id: str
    verdict: str  # Verified | Refuted | Inconclusive
    mode: str
    explanation: str
    oracle_results: list[dict[str, Any]] = field(default_factory=list)
    observed: dict[str, Any] = field(default_factory=dict)
    compiled_rules: list[dict[str, Any]] = field(default_factory=list)
    script_path: str = ""
    log_excerpt: str = ""
    diagnostics: dict[str, Any] = field(default_factory=dict)
    ablation: dict[str, Any] = field(default_factory=dict)
    deterministic: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Verdict":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})


def dumps_compact(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)
