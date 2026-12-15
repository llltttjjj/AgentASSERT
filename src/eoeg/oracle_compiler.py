"""Structured deterministic oracle compilation (Innovation B).

A hypothesis is compiled into a machine-evaluable oracle: required telemetry
fields, parameter schema, and deterministic assertion rules.  No LLM is involved
in compilation or evaluation.
"""

from __future__ import annotations

from typing import Any

SUPPORTED_MODES = ("home_boundary_breach", "stale_read_observed")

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


def oracle_compilable(spec: dict[str, Any]) -> tuple[bool, str]:
    """Preflight check used by the Orchestrator for oracle-gap classification."""
    if not isinstance(spec, dict) or not spec:
        return False, "expected_oracle spec is missing"
    mode = spec.get("mode", "")
    if mode not in SUPPORTED_MODES:
        return False, f"unsupported oracle mode: {mode!r}"
    params = spec.get("params") or {}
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
    else:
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
