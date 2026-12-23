"""Deterministic Planner: SCG write/read pairs -> State-Contract Hypotheses."""

from __future__ import annotations

import copy
from typing import Any

from . import knowledge
from .models import SCH, stable_id
from .store import SCG


ORACLE_MODES_BY_STATE: dict[str, str] = {
    "ahrs_home": "home_boundary_breach",
    "motor_estop": "motor_estop_while_armed",
    "fence_manual_recovery": "fence_manual_recovery_reset",
    "fence_enable": "fence_disable_while_armed",
}


def _as_str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        items: list[Any] = [value]
    elif isinstance(value, (list, tuple, set)):
        items = [item for item in value if isinstance(item, (str, int, float))]
    else:
        items = []
    return [str(item).strip() for item in items if str(item).strip()]


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, list):
        return {"items": value}
    if value is None or value == "":
        return {}
    return {"value": value}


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
    if mode == "motor_estop_while_armed":
        return [
            {
                "id": "R1_armed_before_estop",
                "expr": "oracle_observed.armed_before_estop == True",
                "expected": True,
                "description": "Vehicle must be armed when MOTOR_ESTOP is sent.",
            },
            {
                "id": "R2_estop_command_accepted",
                "expr": "oracle_observed.aux_estop_ack == 0",
                "expected": True,
                "description": (
                    "MAV_CMD_DO_AUX_FUNCTION(MOTOR_ESTOP) is accepted while "
                    "armed instead of being rejected."
                ),
            },
            {
                "id": "R3_motors_stopped_while_armed",
                "expr": "oracle_observed.motors_stopped_while_armed == True",
                "expected": True,
                "description": (
                    "Motor PWM must drop to the stop threshold while armed."
                ),
            },
        ]
    if mode == "fence_manual_recovery_reset":
        return [
            {
                "id": "R1_initial_fence_breach",
                "expr": "oracle_observed.initial_breach_mode == 6",
                "expected": True,
                "description": "A circle-fence breach must force RTL in SITL.",
            },
            {
                "id": "R2_mode_spam_suppresses_failsafe",
                "expr": (
                    "oracle_observed.flips_during_spam >= min_flips and "
                    "oracle_observed.uncommanded_failsafe_during_spam == False"
                ),
                "expected": True,
                "description": (
                    "Repeated SET_MODE calls must keep the manual recovery "
                    "window alive and suppress the held breach."
                ),
            },
            {
                "id": "R3_failsafe_after_spam_stops",
                "expr": "oracle_observed.mode_after_spam_stops in [6, 9]",
                "expected": True,
                "description": (
                    "The held breach must release once the mode spam stops."
                ),
            },
        ]
    if mode == "fence_disable_while_armed":
        return [
            {
                "id": "R1_fence_disable_accepted",
                "expr": "oracle_observed.fence_disable_ack == 0",
                "expected": True,
                "description": (
                    "MAV_CMD_DO_FENCE_ENABLE(DISABLE_FENCE) must be accepted "
                    "while armed."
                ),
            },
            {
                "id": "R2_escaped_fence_without_failsafe",
                "expr": (
                    "oracle_observed.max_dist_after_disable_m >= "
                    "fence_radius_m + escape_margin_m and "
                    "oracle_observed.failsafe_after_disable == False"
                ),
                "expected": True,
                "description": (
                    "Flying beyond the fence radius after the disable must not "
                    "trigger the fence failsafe."
                ),
            },
            {
                "id": "R3_still_armed_after_disable",
                "expr": "oracle_observed.armed_after_disable == True",
                "expected": True,
                "description": (
                    "Vehicle remains armed and controllable with the fence off."
                ),
            },
        ]
    return []


def _params_for_mode(mode: str, cfg: dict[str, Any]) -> dict[str, Any]:
    sitl = cfg.get("sitl") or {}
    if mode == "motor_estop_while_armed":
        return {
            "fence_type": sitl.get("fence_type", 6),
            "fence_action": sitl.get("fence_action", 1),
            "fence_radius_m": sitl.get("fence_radius_m", 60.0),
            "altitude_m": sitl.get("estop_altitude_m", 25.0),
            "motor_running_pwm_min": sitl.get("motor_running_pwm_min", 1200.0),
            "motor_stopped_pwm_max": sitl.get("motor_stopped_pwm_max", 1050.0),
        }
    if mode == "fence_manual_recovery_reset":
        return {
            "fence_type": sitl.get("manual_recovery_fence_type", 2),
            "fence_action": sitl.get("fence_action", 1),
            "fence_radius_m": sitl.get("fence_radius_m", 60.0),
            "altitude_m": sitl.get("manual_recovery_altitude_m", 25.0),
            "backup_margin_m": sitl.get("backup_margin_m", 20.0),
            "spam_seconds": sitl.get("spam_seconds", 30.0),
            "min_flips": sitl.get("min_flips", 5),
            "min_elapsed_sim_s": sitl.get("min_elapsed_sim_s", 30.0),
            "manual_recovery_window_ms": sitl.get("manual_recovery_window_ms", 10000),
        }
    if mode == "fence_disable_while_armed":
        return {
            "fence_type": sitl.get("manual_recovery_fence_type", 2),
            "fence_action": sitl.get("fence_action", 1),
            "fence_radius_m": sitl.get("fence_radius_m", 60.0),
            "altitude_m": sitl.get("fence_disable_altitude_m", 25.0),
            "escape_margin_m": sitl.get("escape_margin_m", 30.0),
        }
    return {
        "fence_type": sitl.get("fence_type", 6),
        "fence_action": sitl.get("fence_action", 1),
        "fence_radius_m": sitl.get("fence_radius_m", 60.0),
        "altitude_m": sitl.get("altitude_m", 30.0),
        "new_home_east_m": sitl.get("new_home_east_m", 100.0),
        "new_home_north_m": sitl.get("new_home_north_m", 0.0),
        "test_point_east_m": sitl.get("test_point_east_m", -50.0),
        "test_point_north_m": sitl.get("test_point_north_m", 0.0),
        "position_tolerance_m": sitl.get("position_tolerance_m", 2.0),
    }


def oracle_spec_for_state(
    state: str,
    cfg: dict[str, Any],
    oracle_specs: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return the deterministic oracle spec for ``state``.

    States without a supported mode yield an explicitly unsupported spec so the
    Orchestrator classifies them as ``oracle_gap`` instead of falling back to an
    unrelated oracle.
    """
    if oracle_specs and state in oracle_specs:
        return copy.deepcopy(oracle_specs[state])
    mode = ORACLE_MODES_BY_STATE.get(state, "")
    if not mode:
        return {"mode": "", "state": state, "params": {}, "assertions": []}
    return {
        "mode": mode,
        "state": state,
        "params": _params_for_mode(mode, cfg),
        "assertions": _assertions_for_mode(mode),
    }


def _oracle_spec(state: str, cfg: dict[str, Any]) -> dict[str, Any]:
    return oracle_spec_for_state(state, cfg)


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



def plan_from_scg(
    scg: SCG,
    cfg: dict[str, Any],
    *,
    registry: dict[str, Any] | None = None,
    oracle_specs: dict[str, dict[str, Any]] | None = None,
) -> list[SCH]:
    """Enumerate hypotheses for every valid command/state/reader triple."""
    reg = registry or knowledge.resolve_registry(None)
    states: dict[str, dict[str, Any]] = reg.get("states") or {}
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
        state_info = states.get(state, {})
        oracle = oracle_spec_for_state(state, cfg, oracle_specs)
        mode_label = oracle["mode"] or "unsupported"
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
                    f"Oracle mode '{mode_label}' is expressible as "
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
                    f"without revalidation and is observable by '{mode_label}'."
                ),
                description=(
                    f"Cross-module state-logic hypothesis for {command} -> {state} "
                    f"-> {reader_module} ({len(write_path)} write/bridge edges, "
                    f"{len(read_edges)} read edges)."
                ),
                expected_oracle=oracle,
                preconditions={
                    "fence_type": oracle.get("params", {}).get("fence_type"),
                    "fence_action": oracle.get("params", {}).get("fence_action"),
                    "fence_radius_m": oracle.get("params", {}).get("fence_radius_m"),
                    "initial_home": "origin",
                    "new_home_east_m": oracle.get("params", {}).get("new_home_east_m"),
                    "new_home_north_m": oracle.get("params", {}).get("new_home_north_m"),
                    "test_point_east_m": oracle.get("params", {}).get("test_point_east_m"),
                    "test_point_north_m": oracle.get("params", {}).get("test_point_north_m"),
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


def sch_from_candidate(
    candidate: dict[str, Any],
    cfg: dict[str, Any],
    *,
    framework: str = "ardupilot",
) -> SCH | None:
    """Build an SCH from a validated LLM candidate hypothesis.

    All evidence references must already be bound to ``record_id`` values; the
    Orchestrator still decides the status and the oracle preflight still gates
    SITL verification.
    """
    command = str(candidate.get("command", "")).strip()
    state = str(candidate.get("state", "")).strip()
    reader_module = str(candidate.get("reader_module", "")).strip()
    if not command or not state or not reader_module:
        return None
    write_refs = _as_str_list(candidate.get("write_record_ids"))
    read_refs = _as_str_list(candidate.get("read_record_ids"))
    if not write_refs and not read_refs:
        return None
    oracle = oracle_spec_for_state(state, cfg)
    mode_label = oracle["mode"] or "unsupported"
    patterns = (
        cfg.get("evidence", {}).get("notification_patterns")
        or knowledge.DEFAULT_NOTIFICATION_PATTERNS
    )
    clauses = [
        _clause(
            "C1_write_path_complete",
            f"{command} dispatches to a write chain that stores {state}.",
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
            record_ids=write_refs,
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
            record_ids=read_refs,
            refute_if="reader has no cached state field and uses the live accessor",
        ),
        _clause(
            "C5_oracle_compilable",
            (
                f"Oracle mode '{mode_label}' is expressible as deterministic "
                f"assertions over SITL telemetry."
            ),
            evidence_kind="oracle_spec",
            record_ids=[],
            refute_if="unsupported oracle mode or missing parameters",
            extra={"expected_oracle": oracle},
        ),
    ]
    hypothesis = str(candidate.get("hypothesis") or "").strip()
    description = str(candidate.get("description") or "").strip()
    return SCH(
        sch_id=stable_id("sch", "llm", command, state, reader_module),
        command=command,
        state=state,
        reader_module=reader_module,
        hypothesis=(
            hypothesis
            or f"LLM candidate hypothesis for {command} -> {state} -> {reader_module}."
        ),
        description=(
            description
            or f"LLM-discovered candidate for {command} -> {state} -> {reader_module}."
        ),
        expected_oracle=oracle,
        preconditions=_as_dict(candidate.get("preconditions")),
        clauses=clauses,
        write_path_refs=write_refs,
        read_refs=read_refs,
        bridge_refs=[],
        negative_query_refs=[],
        scg_edge_ids=[],
        framework=framework,
        planner_meta={
            "planner": "eoeg.planner.llm_candidate.v1",
            "deterministic": True,
            "candidate_id": str(candidate.get("candidate_id", "")),
            "llm_candidate": candidate,
        },
    )
