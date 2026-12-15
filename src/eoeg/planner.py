"""Deterministic Planner: SCG write/read pairs -> State-Contract Hypotheses."""

from __future__ import annotations

from typing import Any

from . import knowledge
from .models import SCH, stable_id
from .store import SCG


ORACLE_MODES_BY_STATE: dict[str, str] = {
    "ahrs_home": "home_boundary_breach",
}


def _assertions_for_mode(mode: str) -> list[dict[str, Any]]:
    if mode == "home_boundary_breach":
        return [
            {
                "id": "R1_fence_breach_observed",
                "expr": "oracle_observed.breach_location == 'outside_new_home_inside_old_home'",
                "expected": True,
                "description": (
                    "After relocating home, a vehicle at a point inside the old "
                    "fence and outside the new-home-centred fence must be "
                    "reported as breached if the reader consumes live home."
                ),
            },
            {
                "id": "R2_fence_action_triggered",
                "expr": "oracle_observed.fence_action_triggered == True",
                "expected": True,
                "description": "Fence failsafe/action must have been reached in SITL.",
            },
            {
                "id": "R3_home_relocated",
                "expr": "observed_new_home_distance_m <= position_tolerance_m",
                "expected": True,
                "description": "DO_SET_HOME must have relocated the home position.",
            },
        ]
    if mode == "stale_read_observed":
        return [
            {
                "id": "R1_stale_home_observed",
                "expr": "oracle_observed.observed_fence_home == 'old_home'",
                "expected": True,
                "description": (
                    "A cache-only reader keeps evaluating against the old home "
                    "after the write; the oracle observes the stale value."
                ),
            },
            {
                "id": "R2_no_breach_at_unsafe_point",
                "expr": "oracle_observed.fence_breach == False",
                "expected": True,
                "description": "Stale reader misses the boundary breach.",
            },
        ]
    return []


def _oracle_spec(state: str, cfg: dict[str, Any]) -> dict[str, Any]:
    mode = ORACLE_MODES_BY_STATE.get(state, "home_boundary_breach")
    sitl = cfg.get("sitl", {})
    return {
        "mode": mode,
        "state": state,
        "params": {
            "fence_type": sitl.get("fence_type", 6),
            "fence_action": sitl.get("fence_action", 1),
            "fence_radius_m": sitl.get("fence_radius_m", 60.0),
            "altitude_m": sitl.get("altitude_m", 30.0),
            "new_home_east_m": sitl.get("new_home_east_m", 100.0),
            "new_home_north_m": sitl.get("new_home_north_m", 0.0),
            "test_point_east_m": sitl.get("test_point_east_m", -50.0),
            "test_point_north_m": sitl.get("test_point_north_m", 0.0),
            "position_tolerance_m": sitl.get("position_tolerance_m", 2.0),
        },
        "assertions": _assertions_for_mode(mode),
    }


def _clause(
    clause_id: str,
    claim: str,
    *,
    evidence_kind: str,
    record_ids: list[str],
    refute_if: str = "",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    clause = {
        "clause_id": clause_id,
        "claim": claim,
        "status": "pending",
        "evidence_kind": evidence_kind,
        "record_ids": record_ids,
        "citations": [],
        "refute_if": refute_if,
        "decision": "",
        "decision_reason": "",
    }
    if extra:
        clause.update(extra)
    return clause



def plan_from_scg(scg: SCG, cfg: dict[str, Any]) -> list[SCH]:
    """Enumerate hypotheses for every valid command/state/reader triple."""
    schs: list[SCH] = []
    for pair in scg.enumerate_write_read_pairs():
        command = pair["command"]
        state = pair["state"]
        reader_module = pair["reader_module"]
        write_path = [
            e for e in scg.get_write_path(command) if e.edge_type in {"write", "bridge"}
        ]
        read_edges = [
            e for e in pair["read_edges"] if e.dst == f"module:{reader_module}"
        ]
        bridge_edges = [e for e in pair["bridge_edges"] if e.kind != "indirect_pubsub"]
        if not write_path or not read_edges:
            continue

        write_refs = [e.record_id for e in write_path]
        read_refs = [e.record_id for e in read_edges]
        bridge_refs = [e.record_id for e in bridge_edges]
        edge_ids = [e.edge_id for e in write_path + read_edges + bridge_edges]
        state_info = knowledge.STATES.get(state, {})
        oracle = _oracle_spec(state, cfg)
        sch_id = stable_id("sch", command, state, reader_module, oracle["mode"])
        patterns = (
            cfg.get("evidence", {}).get("notification_patterns")
            or knowledge.DEFAULT_NOTIFICATION_PATTERNS
        )

        clauses = [
            _clause(
                "C1_write_path_complete",
                (
                    f"{command} dispatches to a write chain that stores "
                    f"{state_info.get('store_fields', [state])} in {state}."
                ),
                evidence_kind="write_path",
                record_ids=write_refs,
                refute_if="no write/bridge record connects command to state",
            ),
            _clause(
                "C2_reader_consumes_state",
                f"{reader_module} consumes {state} via discovered load accessors.",
                evidence_kind="reader_consumption",
                record_ids=read_refs,
                refute_if="no consumer load of state exists in reader module",
            ),
            _clause(
                "C3_no_notification_on_change",
                (
                    f"No notification/invalidation of {reader_module} is issued "
                    f"along the write path for {command}."
                ),
                evidence_kind="notification_absence",
                record_ids=write_refs + bridge_refs,
                refute_if="positive notification/invalidate evidence exists",
                extra={"notification_patterns": list(patterns)},
            ),
            _clause(
                "C4_reader_not_cached",
                (
                    f"{reader_module} evaluates {state} from a live store load "
                    f"rather than a stale cache field."
                ),
                evidence_kind="cache_staleness_refutation",
                record_ids=read_refs + bridge_refs,
                refute_if=(
                    "reader has no cached home field and uses the live accessor"
                ),
            ),
            _clause(
                "C5_oracle_compilable",
                (
                    f"Oracle mode '{oracle['mode']}' is expressible as "
                    f"deterministic assertions over SITL telemetry."
                ),
                evidence_kind="oracle_spec",
                record_ids=[],
                refute_if="unsupported oracle mode or missing parameters",
                extra={"expected_oracle": oracle},
            ),
        ]

        schs.append(
            SCH(
                sch_id=sch_id,
                command=command,
                state=state,
                reader_module=reader_module,
                hypothesis=(
                    f"{command} mutates {state}, which {reader_module} reads live "
                    f"without notification; the effective {state} boundary changes "
                    f"without revalidation and is observable by '{oracle['mode']}'."
                ),
                description=(
                    f"Cross-module state-logic hypothesis for {command} -> {state} "
                    f"-> {reader_module} ({len(write_path)} write/bridge edges, "
                    f"{len(read_edges)} read edges)."
                ),
                expected_oracle=oracle,
                preconditions={
                    "fence_type": oracle["params"]["fence_type"],
                    "fence_action": oracle["params"]["fence_action"],
                    "fence_radius_m": oracle["params"]["fence_radius_m"],
                    "initial_home": "origin",
                    "new_home_east_m": oracle["params"]["new_home_east_m"],
                    "new_home_north_m": oracle["params"]["new_home_north_m"],
                    "test_point_east_m": oracle["params"]["test_point_east_m"],
                    "test_point_north_m": oracle["params"]["test_point_north_m"],
                },
                clauses=clauses,
                write_path_refs=write_refs,
                read_refs=read_refs,
                bridge_refs=bridge_refs,
                negative_query_refs=[],
                scg_edge_ids=edge_ids,
                framework=scg.framework,
                planner_meta={
                    "planner": "eoeg.planner.v1",
                    "deterministic": True,
                    "write_edges": len(write_path),
                    "read_edges": len(read_edges),
                    "bridge_edges": len(bridge_edges),
                },
            )
        )
    return schs
