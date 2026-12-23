"""Tests for deterministic oracle compilation and evaluation."""

from __future__ import annotations

from eoeg.oracle_compiler import (
    SUPPORTED_MODES,
    compile_oracle,
    evaluate_compiled,
    oracle_compilable,
)


def test_supported_modes():
    assert set(SUPPORTED_MODES) == {"home_boundary_breach", "stale_read_observed"}


def test_compile_home_boundary_breach_rules():
    expected = {
        "mode": "home_boundary_breach",
        "params": {
            "fence_type": 6,
            "fence_action": 1,
            "fence_radius_m": 60.0,
            "altitude_m": 30.0,
            "new_home_east_m": 100.0,
            "new_home_north_m": 0.0,
            "test_point_east_m": -50.0,
            "test_point_north_m": 0.0,
            "position_tolerance_m": 2.0,
        },
        "observed_fields": [
            "breach_location",
            "fence_action_triggered",
            "observed_new_home_distance_m",
            "observed_test_point_distance_to_new_home_m",
        ],
        "assertions": [
            {
                "id": "R1_fence_breach_observed",
                "expr": "oracle_observed.breach_location == 'outside_new_home_inside_old_home'",
                "expected": True,
            }
        ],
    }
    ok, err = oracle_compilable(expected)
    assert ok, err
    compiled = compile_oracle(expected)
    assert [r["id"] for r in compiled["rules"]] == [
        "R1_fence_breach_observed",
        "R2_fence_action_triggered",
        "R3_home_relocated",
        "R4_test_point_outside_new_home",
    ]
    observed = {
        "breach_location": "outside_new_home_inside_old_home",
        "fence_action_triggered": True,
        "fence_breach": True,
        "observed_new_home_distance_m": 0.4,
        "observed_fence_home": "new_home",
        "observed_test_point_distance_to_new_home_m": 150.0,
    }
    result = evaluate_compiled(compiled, observed)
    assert result["all_passed"] is True
    assert result["inconclusive"] is False
    assert all(r["passed"] for r in result["results"])


def test_evaluate_missing_field_is_inconclusive():
    compiled = compile_oracle({
        "mode": "home_boundary_breach",
        "params": {"fence_radius_m": 60.0, "position_tolerance_m": 2.0},
        "assertions": [{"id": "R1_fence_breach_observed", "expected": True}],
    })
    result = evaluate_compiled(compiled, {"breach_location": "none"})
    assert result["all_passed"] is False
    assert result["inconclusive"] is True


def test_unsupported_mode_fails_compilable():
    ok, err = oracle_compilable({"mode": "nope"})
    assert ok is False
    assert "nope" in err


def test_malformed_params_fails_compilable():
    ok, err = oracle_compilable(
        {
            "mode": "home_boundary_breach",
            "params": ["fence_type", "position_tolerance_m"],
            "assertions": [{"id": "R1", "expected": True}],
        }
    )
    assert ok is False
    assert "params" in err
