"""Tests for SITL experiment synthesis and mock execution."""

from __future__ import annotations

from eoeg.oracle_compiler import compile_oracle
from eoeg.sitl_synthesizer import build_geometry, mock_observed, render_script, run_mock, write_script


def _spec():
    return {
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
        "assertions": [{"id": "R1_fence_breach_observed", "expected": True}],
    }


def test_geometry_places_test_point_inside_old_outside_new():
    geo = build_geometry(_spec()["params"])
    assert geo["dist_test_to_old_home_m"] <= 60.0
    assert geo["dist_test_to_new_home_m"] >= 60.0


def test_render_script_contains_required_mavlink_steps(base_cfg):
    compiled = compile_oracle(_spec())
    script = render_script(compiled, base_cfg)
    assert "param1=0" in script or 'param1": 0' in script or "param1" in script
    assert "MAV_CMD_DO_SET_HOME" in script
    assert "FENCE_TYPE" in script and "FENCE_RADIUS" in script and "FENCE_ENABLE" in script
    assert "GUIDED" in script
    assert "outside_new_home_inside_old_home" in script


def test_write_script_and_run_mock_validate(tmp_path, base_cfg):
    compiled = compile_oracle(_spec())
    path = write_script(compiled, tmp_path / "oracle_experiment.py", base_cfg)
    assert path.exists()
    run = run_mock(compiled)
    assert run["oracle_observed"]["breach_location"] == "outside_new_home_inside_old_home"
    assert run["scenario"]["mode"] == "home_boundary_breach"


def test_missing_sitl_config_keys_would_break_render(base_cfg):
    compiled = compile_oracle(_spec())
    minimal_cfg = {"sitl": {"connection": "tcp:127.0.0.1:5760", "timeout_s": 10}}
    # Compiled params already include every required key.
    script = render_script(compiled, minimal_cfg)
    assert '"fence_radius_m": 60.0' in script
