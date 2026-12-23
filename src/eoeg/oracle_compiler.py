"""Structured deterministic oracle compilation (Innovation B).

A hypothesis is compiled into a machine-evaluable oracle: required telemetry
fields, parameter schema, and deterministic assertion rules.  No LLM is involved
in compilation or evaluation.
"""

from __future__ import annotations

import re
from typing import Any

SUPPORTED_MODES = (
    "home_boundary_breach",
    "stale_read_observed",
    "motor_estop_while_armed",
    "fence_manual_recovery_reset",
    "fence_disable_while_armed",
)

# LLM-drafted oracle specs (``drafted: true``) must use this closed vocabulary;
# compilation never evaluates arbitrary expressions.
GENERIC_OPS = ("eq", "ne", "le", "lt", "ge", "gt", "in")
GENERIC_MODE_RE = re.compile(r"^[a-z][a-z0-9_]{2,63}$")
GENERIC_FIELD_RE = re.compile(r"^[a-z][a-z0-9_]*$")
GENERIC_MAX_ASSERTIONS = 12

REQUIRED_PARAMS: dict[str, list[str]] = {
    "home_boundary_breach": [
        "fence_type", "fence_action", "fence_radius_m", "altitude_m",
        "new_home_east_m", "new_home_north_m", "test_point_east_m",
        "test_point_north_m", "position_tolerance_m",
    ],
    "stale_read_observed": [
        "fence_type", "fence_action", "fence_radius_m", "altitude_m",
        "new_home_east_m", "new_home_north_m", "test_point_east_m",
        "test_point_north_m", "position_tolerance_m",
    ],
    "motor_estop_while_armed": [
        "fence_type", "fence_action", "fence_radius_m", "altitude_m",
        "motor_running_pwm_min", "motor_stopped_pwm_max",
    ],
    "fence_manual_recovery_reset": [
        "fence_type", "fence_action", "fence_radius_m", "altitude_m",
        "backup_margin_m", "spam_seconds", "min_flips", "min_elapsed_sim_s",
        "manual_recovery_window_ms",
    ],
    "fence_disable_while_armed": [
        "fence_type", "fence_action", "fence_radius_m", "altitude_m",
        "escape_margin_m",
    ],
}

REQUIRED_OBSERVED_FIELDS: dict[str, list[str]] = {
    "home_boundary_breach": [
        "breach_location", "fence_action_triggered", "fence_breach",
        "observed_new_home_distance_m", "observed_fence_home",
    ],
    "stale_read_observed": [
        "observed_fence_home", "fence_breach", "fence_action_triggered",
        "observed_new_home_distance_m",
    ],
    "motor_estop_while_armed": [
        "armed_before_estop", "aux_estop_ack", "motor_avg_before_m",
        "motor_avg_after_m", "motors_stopped_while_armed",
    ],
    "fence_manual_recovery_reset": [
        "initial_breach_mode", "backup_crossed", "flips_during_spam",
        "reset_interval_below_window", "uncommanded_failsafe_during_spam",
        "mode_after_spam_stops", "elapsed_sim_s",
    ],
    "fence_disable_while_armed": [
        "fence_disable_ack", "armed_after_disable", "failsafe_after_disable",
        "max_dist_after_disable_m", "mode_after_disable",
    ],
}


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fmt(value: Any) -> str:
    return f"'{value}'" if isinstance(value, str) else str(value)


def rule_expr(rule: dict[str, Any]) -> str:
    op = rule["op"]
    field = rule["field"]
    value = rule["value"]
    if op == "eq":
        return f"observed.{field} == {_fmt(value)}"
    if op == "ne":
        return f"observed.{field} != {_fmt(value)}"
    if op == "le":
        return f"observed.{field} <= {_fmt(value)}"
    if op == "lt":
        return f"observed.{field} < {_fmt(value)}"
    if op == "ge":
        return f"observed.{field} >= {_fmt(value)}"
    if op == "gt":
        return f"observed.{field} > {_fmt(value)}"
    if op == "in":
        return f"observed.{field} in {value!r}"
    return f"observed.{field} {op} {value!r}"


def _is_drafted_spec(spec: dict[str, Any]) -> bool:
    return bool(spec.get("drafted") or spec.get("generic"))


def _validate_drafted_spec(spec: dict[str, Any]) -> tuple[bool, str]:
    """Deterministic schema check for LLM-drafted oracle specs."""
    mode = spec.get("mode", "")
    if not isinstance(mode, str) or not GENERIC_MODE_RE.match(mode):
        return False, f"invalid drafted oracle mode: {mode!r}"
    params = spec.get("params") or {}
    if not isinstance(params, dict):
        return False, "drafted oracle params must be an object"
    for key, value in params.items():
        if not isinstance(key, str) or not key:
            return False, "drafted oracle param names must be non-empty strings"
        if isinstance(value, (dict, list)):
            return False, f"drafted oracle param must be a scalar: {key}"
    assertions = spec.get("assertions")
    if not isinstance(assertions, list) or not assertions:
        return False, "oracle spec has no assertions"
    if len(assertions) > GENERIC_MAX_ASSERTIONS:
        return False, (
            f"drafted oracle has too many assertions (max {GENERIC_MAX_ASSERTIONS})"
        )
    seen_ids: set[str] = set()
    for idx, assertion in enumerate(assertions):
        if not isinstance(assertion, dict):
            return False, f"assertion #{idx + 1} is not an object"
        aid = assertion.get("id") or f"R{idx + 1}"
        if not isinstance(aid, str) or not re.match(r"^[A-Za-z][A-Za-z0-9_]*$", aid):
            return False, f"invalid assertion id: {aid!r}"
        if aid in seen_ids:
            return False, f"duplicate assertion id: {aid}"
        seen_ids.add(aid)
        field = assertion.get("field")
        if not isinstance(field, str) or not GENERIC_FIELD_RE.match(field):
            return False, f"invalid assertion field: {field!r}"
        op = assertion.get("op")
        if op not in GENERIC_OPS:
            return False, f"unsupported assertion op: {op!r}"
        if "value" not in assertion:
            return False, f"assertion {aid} has no value"
        value = assertion["value"]
        if op == "in":
            if not isinstance(value, list) or not value:
                return False, f"assertion {aid} op 'in' requires a non-empty list"
        elif isinstance(value, (dict, list)):
            return False, f"assertion {aid} value must be a scalar"
    return True, ""


def oracle_compilable(spec: dict[str, Any]) -> tuple[bool, str]:
    """Preflight check used by the Orchestrator for oracle-gap classification."""
    if not isinstance(spec, dict) or not spec:
        return False, "expected_oracle spec is missing"
    mode = spec.get("mode", "")
    if mode not in SUPPORTED_MODES:
        if _is_drafted_spec(spec):
            return _validate_drafted_spec(spec)
        return False, f"unsupported oracle mode: {mode!r}"
    params = spec.get("params") or {}
    if not isinstance(params, dict):
        return False, "oracle params must be an object"
    for key in REQUIRED_PARAMS[mode]:
        if key not in params:
            return False, f"missing oracle parameter: {key}"
        if _as_float(params[key]) is None:
            return False, f"non-numeric oracle parameter: {key}={params[key]!r}"
    radius = float(params["fence_radius_m"])
    if radius <= 0:
        return False, "fence_radius_m must be > 0"
    if mode == "home_boundary_breach":
        tol = float(params["position_tolerance_m"])
        new_home = (float(params["new_home_east_m"]), float(params["new_home_north_m"]))
        test_pt = (float(params["test_point_east_m"]), float(params["test_point_north_m"]))
        dist_old = (test_pt[0] ** 2 + test_pt[1] ** 2) ** 0.5
        dist_new = (
            (test_pt[0] - new_home[0]) ** 2 + (test_pt[1] - new_home[1]) ** 2
        ) ** 0.5
        if not (dist_old <= radius - tol):
            return (
                False,
                f"test point (dist_old={dist_old:.2f}m) is not safely inside the "
                f"old-home fence radius {radius}m",
            )
        if not (dist_new >= radius + tol):
            return (
                False,
                f"test point (dist_new={dist_new:.2f}m) is not outside the "
                f"new-home fence radius {radius}m",
            )
    assertions = spec.get("assertions")
    if not isinstance(assertions, list) or not assertions:
        return False, "oracle spec has no assertions"
    return True, ""



def _compile_drafted_spec(spec: dict[str, Any]) -> dict[str, Any]:
    """Compile an LLM-drafted spec using only the closed rule vocabulary."""
    rules: list[dict[str, Any]] = []
    required_fields: list[str] = []
    for idx, assertion in enumerate(spec.get("assertions") or []):
        rule = {
            "id": assertion.get("id") or f"R{idx + 1}",
            "field": assertion["field"],
            "op": assertion["op"],
            "value": assertion["value"],
            "description": str(assertion.get("description", "")),
        }
        rule["expr"] = rule_expr(rule)
        rules.append(rule)
        if assertion["field"] not in required_fields:
            required_fields.append(assertion["field"])
    return {
        "status": "compiled",
        "mode": spec["mode"],
        "state": spec.get("state", ""),
        "params": dict(spec.get("params") or {}),
        "required_fields": required_fields,
        "rules": rules,
        "compiler": "eoeg.oracle_compiler.generic.v1",
        "deterministic": True,
        "drafted": True,
    }


def _scenario_rules(mode: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """Deterministic rule sets for the scenario-specific oracle modes."""
    if mode == "motor_estop_while_armed":
        running_min = float(params.get("motor_running_pwm_min", 1200.0))
        stopped_max = float(params.get("motor_stopped_pwm_max", 1050.0))
        return [
            {
                "id": "R1_armed_before_estop",
                "field": "armed_before_estop", "op": "eq", "value": True,
                "description": "Vehicle was armed when MOTOR_ESTOP was commanded.",
            },
            {
                "id": "R2_estop_command_accepted",
                "field": "aux_estop_ack", "op": "eq", "value": 0,
                "description": (
                    "MAV_CMD_DO_AUX_FUNCTION(MOTOR_ESTOP) returned "
                    "MAV_RESULT_ACCEPTED while armed."
                ),
            },
            {
                "id": "R3_motors_running_before",
                "field": "motor_avg_before_m", "op": "ge", "value": running_min,
                "description": "Average motor PWM was above the running threshold.",
            },
            {
                "id": "R4_motors_stopped_after",
                "field": "motor_avg_after_m", "op": "le", "value": stopped_max,
                "description": "Average motor PWM dropped to the stop threshold.",
            },
            {
                "id": "R5_stopped_while_armed",
                "field": "motors_stopped_while_armed", "op": "eq", "value": True,
                "description": "Motors were stopped while the vehicle was armed.",
            },
        ]
    if mode == "fence_manual_recovery_reset":
        min_flips = int(params.get("min_flips", 5))
        min_elapsed = float(params.get("min_elapsed_sim_s", 30.0))
        window_ms = int(params.get("manual_recovery_window_ms", 10000))
        return [
            {
                "id": "R1_initial_fence_breach",
                "field": "initial_breach_mode", "op": "eq", "value": 6,
                "description": (
                    "Breaching the circle fence forced an RTL failsafe while armed."
                ),
            },
            {
                "id": "R2_backup_fence_crossed",
                "field": "backup_crossed", "op": "eq", "value": True,
                "description": (
                    "Vehicle ended up outside the backup fence so a second "
                    "breach existed during the mode spam."
                ),
            },
            {
                "id": "R3_mode_spam_resets_window",
                "field": "flips_during_spam", "op": "ge", "value": min_flips,
                "description": "Repeated SET_MODE calls were accepted during spam.",
            },
            {
                "id": "R4_reset_interval_below_window",
                "field": "reset_interval_below_window", "op": "eq", "value": True,
                "description": (
                    f"Every mode-change gap was below the {window_ms} ms manual "
                    "recovery window, so each flip restarted the window."
                ),
            },
            {
                "id": "R5_no_failsafe_during_spam",
                "field": "uncommanded_failsafe_during_spam", "op": "eq",
                "value": False,
                "description": (
                    "No uncommanded RTL/LAND occurred while the mode spam kept "
                    "the manual recovery window alive."
                ),
            },
            {
                "id": "R6_failsafe_after_spam_stops",
                "field": "mode_after_spam_stops", "op": "in", "value": [6, 9],
                "description": (
                    "Once the spam stopped and the window expired, the held "
                    "breach released an RTL/LAND failsafe."
                ),
            },
            {
                "id": "R7_spam_exceeds_window",
                "field": "elapsed_sim_s", "op": "ge", "value": min_elapsed,
                "description": (
                    "Simulated spam duration exceeded the manual recovery "
                    "window many times over."
                ),
            },
        ]
    if mode == "fence_disable_while_armed":
        radius = float(params.get("fence_radius_m", 60.0))
        escape = float(params.get("escape_margin_m", 30.0))
        return [
            {
                "id": "R1_fence_disable_accepted",
                "field": "fence_disable_ack", "op": "eq", "value": 0,
                "description": (
                    "MAV_CMD_DO_FENCE_ENABLE(DISABLE_FENCE) returned "
                    "MAV_RESULT_ACCEPTED while armed."
                ),
            },
            {
                "id": "R2_still_armed_after_disable",
                "field": "armed_after_disable", "op": "eq", "value": True,
                "description": "Vehicle remained armed after the fence was disabled.",
            },
            {
                "id": "R3_no_failsafe_after_disable",
                "field": "failsafe_after_disable", "op": "eq", "value": False,
                "description": (
                    "No RTL/LAND failsafe was entered after the disable while "
                    "the vehicle flew beyond the fence radius."
                ),
            },
            {
                "id": "R4_escaped_fence_radius",
                "field": "max_dist_after_disable_m", "op": "ge",
                "value": round(radius + escape, 3),
                "description": (
                    "Vehicle flew well beyond the configured fence radius with "
                    "the fence disabled."
                ),
            },
            {
                "id": "R5_mode_not_failsafe",
                "field": "mode_after_disable", "op": "in", "value": [4, 5],
                "description": (
                    "Final flight mode stayed GUIDED/LOITER instead of RTL/LAND."
                ),
            },
        ]
    return []


def compile_oracle(spec: dict[str, Any]) -> dict[str, Any]:
    """Compile a structured oracle spec into deterministic assertion rules."""
    ok, error = oracle_compilable(spec)
    if not ok:
        return {
            "status": "oracle_compile_failed",
            "mode": (spec or {}).get("mode", ""),
            "error": error,
            "rules": [],
            "required_fields": [],
            "params": {},
        }
    mode = spec["mode"]
    params = dict(spec.get("params") or {})
    if mode not in SUPPORTED_MODES:
        return _compile_drafted_spec(spec)
    tol = float(params.get("position_tolerance_m", 2.0))
    radius = float(params.get("fence_radius_m", 60.0))
    if mode == "home_boundary_breach":
        rules = [
            {
                "id": "R1_fence_breach_observed",
                "field": "breach_location", "op": "eq",
                "value": "outside_new_home_inside_old_home",
                "description": (
                    "Fence logic reports the test point (inside old fence, "
                    "outside new-home fence) as a breach after home relocation."
                ),
            },
            {
                "id": "R2_fence_action_triggered",
                "field": "fence_action_triggered", "op": "eq", "value": True,
                "description": "Configured fence action/failsafe was triggered.",
            },
            {
                "id": "R3_home_relocated",
                "field": "observed_new_home_distance_m", "op": "le", "value": tol,
                "description": "Home was relocated to the commanded new position.",
            },
            {
                "id": "R4_test_point_outside_new_home",
                "field": "observed_test_point_distance_to_new_home_m",
                "op": "ge", "value": round(radius + tol, 3),
                "description": (
                    "Test point lies outside the new-home fence radius, proving "
                    "the observed breach is caused by the home relocation."
                ),
            },
        ]
    elif mode == "stale_read_observed":
        rules = [
            {
                "id": "R1_stale_home_observed",
                "field": "observed_fence_home", "op": "eq", "value": "old_home",
                "description": "Reader evaluates against the stale old home.",
            },
            {
                "id": "R2_breach_missed",
                "field": "fence_breach", "op": "eq", "value": False,
                "description": "No breach reported at the unsafe test point.",
            },
            {
                "id": "R3_home_relocated",
                "field": "observed_new_home_distance_m", "op": "le", "value": tol,
                "description": "Home was relocated to the commanded new position.",
            },
        ]
    else:
        rules = _scenario_rules(mode, params)
    for rule in rules:
        rule["expr"] = rule_expr(rule)
    return {
        "status": "compiled",
        "mode": mode,
        "state": spec.get("state", ""),
        "params": params,
        "required_fields": list(REQUIRED_OBSERVED_FIELDS[mode]),
        "rules": rules,
        "compiler": "eoeg.oracle_compiler.v1",
        "deterministic": True,
    }


def _apply_op(op: str, observed: Any, expected: Any) -> bool:
    if op == "eq":
        return observed == expected
    if op == "ne":
        return observed != expected
    if op == "le":
        return float(observed) <= float(expected)
    if op == "lt":
        return float(observed) < float(expected)
    if op == "ge":
        return float(observed) >= float(expected)
    if op == "gt":
        return float(observed) > float(expected)
    if op == "in":
        return observed in expected
    raise ValueError(f"unsupported rule op: {op}")


def evaluate_compiled(
    compiled: dict[str, Any], observed: dict[str, Any]
) -> dict[str, Any]:
    """Deterministically evaluate compiled rules against observed telemetry."""
    if compiled.get("status") != "compiled":
        return {
            "all_passed": False, "inconclusive": True,
            "error": compiled.get("error", "oracle not compiled"), "results": [],
        }
    results: list[dict[str, Any]] = []
    missing_fields = [
        f for f in compiled.get("required_fields", []) if f not in observed
    ]
    all_passed = True
    for rule in compiled.get("rules", []):
        field = rule["field"]
        if field not in observed or observed[field] is None:
            results.append(
                {
                    "id": rule["id"], "expr": rule["expr"], "passed": None,
                    "observed": None, "expected": rule["value"], "missing": True,
                }
            )
            all_passed = False
            continue
        passed = _apply_op(rule["op"], observed[field], rule["value"])
        results.append(
            {
                "id": rule["id"], "expr": rule["expr"], "passed": bool(passed),
                "observed": observed[field], "expected": rule["value"],
                "missing": False,
            }
        )
        if not passed:
            all_passed = False
    return {
        "all_passed": bool(all_passed and not missing_fields),
        "inconclusive": bool(missing_fields),
        "error": (
            "missing observed fields: " + ", ".join(missing_fields)
            if missing_fields else ""
        ),
        "results": results,
        "mode": compiled.get("mode", ""),
    }
