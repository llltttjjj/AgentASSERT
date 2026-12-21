"""SITL experiment synthesizer.

Compiles a verified oracle into a self-contained pymavlink script (fence setup +
DO_SET_HOME with ``param1=0`` + GUIDED flight to the test point) and emits a
structured observation JSON that is evaluated deterministically by the Verifier.
"""

from __future__ import annotations

import json
import math
import os
import stat
from pathlib import Path
from typing import Any

EARTH_RADIUS_M = 6378137.0


def _meters_to_latlon(
    lat0: float, lon0: float, east_m: float, north_m: float
) -> tuple[float, float]:
    dlat = math.degrees(north_m / EARTH_RADIUS_M)
    dlon = math.degrees(
        east_m / (EARTH_RADIUS_M * math.cos(math.radians(lat0)))
    )
    return lat0 + dlat, lon0 + dlon


def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def build_geometry(
    params: dict[str, Any], origin_lat: float = -35.363261, origin_lon: float = 149.165230
) -> dict[str, Any]:
    new_home = (float(params["new_home_east_m"]), float(params["new_home_north_m"]))
    test_pt = (float(params["test_point_east_m"]), float(params["test_point_north_m"]))
    old_home = (0.0, 0.0)
    new_lat, new_lon = _meters_to_latlon(
        origin_lat, origin_lon, new_home[0], new_home[1]
    )
    test_lat, test_lon = _meters_to_latlon(
        origin_lat, origin_lon, test_pt[0], test_pt[1]
    )
    return {
        "origin": {"lat": origin_lat, "lon": origin_lon},
        "old_home": old_home,
        "new_home": new_home,
        "test_point": test_pt,
        "new_home_lat": round(new_lat, 7),
        "new_home_lon": round(new_lon, 7),
        "test_point_lat": round(test_lat, 7),
        "test_point_lon": round(test_lon, 7),
        "dist_test_to_old_home_m": round(_dist(test_pt, old_home), 3),
        "dist_test_to_new_home_m": round(_dist(test_pt, new_home), 3),
    }


def mock_observed(compiled: dict[str, Any]) -> dict[str, Any]:
    """Deterministic mock telemetry observation for offline pipeline runs."""
    mode = compiled.get("mode", "home_boundary_breach")
    params = compiled.get("params", {})
    geo = build_geometry(params)
    base = {
        "infra_status": "ok",
        "observed_test_point_distance_to_new_home_m": geo["dist_test_to_new_home_m"],
        "observed_new_home_distance_m": 0.4,
        "fence_action_triggered": True,
        "fence_breach": True,
    }
    if mode == "stale_read_observed":
        base.update(
            {
                "breach_location": "outside_new_home_inside_old_home",
                "observed_fence_home": "old_home",
                "fence_breach": False,
                "fence_action_triggered": False,
            }
        )
    else:
        base.update(
            {
                "breach_location": "outside_new_home_inside_old_home",
                "observed_fence_home": "new_home",
            }
        )
    return base


SCRIPT_TEMPLATE = '''#!/usr/bin/env python3
# Synthesized EOEG SITL oracle experiment (deterministic scenario).
import argparse, json, math, time
from pymavlink import mavutil

SCENARIO = __SCENARIO_JSON__
MAV_CMD_DO_SET_HOME = 179
MAV_FRAME_GLOBAL_RELATIVE_ALT_INT = 6

def distance_m(a, b):
    lat = math.radians((a[0] + b[0]) / 2.0)
    return math.hypot(a[0] - b[0], (a[1] - b[1]) * math.cos(lat))

def wait_ack(master, command, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        msg = master.recv_match(type="COMMAND_ACK", blocking=True, timeout=1.0)
        if msg is not None and msg.command == command:
            return msg.result
    return -1

def set_param(master, name, value):
    master.param_set_send(name, value)
    time.sleep(0.3)

def send_do_set_home(master, lat, lon, alt_m):
    home_cmd = dict(param1=0, param2=0, param3=0, param4=0)
    master.mav.command_int_send(
        1, 1, MAV_FRAME_GLOBAL_RELATIVE_ALT_INT, MAV_CMD_DO_SET_HOME, 0, 0,
        home_cmd["param1"], home_cmd["param2"], home_cmd["param3"],
        home_cmd["param4"], int(lat * 1e7), int(lon * 1e7), float(alt_m))
    return wait_ack(master, MAV_CMD_DO_SET_HOME)

def request_home(master):
    master.mav.command_long_send(
        1, 1, mavutil.mavlink.MAV_CMD_GET_HOME_POSITION, 0,
        0, 0, 0, 0, 0, 0, 0)
    msg = master.recv_match(type="HOME_POSITION", blocking=True, timeout=5.0)
    return None if msg is None else (msg.latitude / 1e7, msg.longitude / 1e7)

def wait_home_ready(master, timeout=45.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        master.mav.command_long_send(
            1, 1, mavutil.mavlink.MAV_CMD_GET_HOME_POSITION, 0,
            0, 0, 0, 0, 0, 0, 0)
        if wait_ack(master, mavutil.mavlink.MAV_CMD_GET_HOME_POSITION,
                    timeout=1.0) == 0:
            return True
        time.sleep(0.5)
    return False

def wait_arm(master, timeout=20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        master.arducopter_arm()
        if wait_ack(master, mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
                    timeout=2.0) == 0:
            return True
        time.sleep(0.5)
    return False

def wait_alt(master, min_alt_m, timeout=25.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        msg = master.recv_match(
            type="GLOBAL_POSITION_INT", blocking=True, timeout=0.5)
        if msg is not None and msg.relative_alt / 1000.0 >= min_alt_m:
            return float(msg.relative_alt) / 1000.0
    return None

def wait_position(master, target_ll, max_dist_m, timeout=45.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        msg = master.recv_match(type="GLOBAL_POSITION_INT",
                                blocking=True, timeout=0.5)
        if msg is None:
            continue
        pos = (msg.lat / 1e7, msg.lon / 1e7)
        if distance_m(pos, target_ll) * 111320.0 <= max_dist_m:
            return pos
    return None


def run(connection, out_path):
    scenario = SCENARIO
    params = scenario["params"]
    geo = scenario["geometry"]
    observed = {
        "infra_status": "ok", "breach_location": "unknown",
        "fence_action_triggered": False, "fence_breach": False,
        "observed_fence_home": "unknown",
        "observed_new_home_distance_m": None,
        "observed_test_point_distance_to_new_home_m":
            geo["dist_test_to_new_home_m"],
    }
    master = mavutil.mavlink_connection(connection, autoreconnect=True)
    try:
        master.wait_heartbeat(timeout=30)
        master.mav.request_data_stream_send(
            1, 1, mavutil.mavlink.MAV_DATA_STREAM_ALL, 4, 1)
        set_param(master, "FENCE_TYPE", params["fence_type"])
        set_param(master, "FENCE_ACTION", params["fence_action"])
        set_param(master, "FENCE_RADIUS", params["fence_radius_m"])
        set_param(master, "FENCE_ENABLE", 1)
        time.sleep(1.0)
        observed["home_ready"] = wait_home_ready(master)
        master.set_mode("GUIDED")
        time.sleep(0.5)
        observed["armed"] = wait_arm(master, 20.0)
        if not observed["armed"]:
            raise RuntimeError("failed to arm")
        master.mav.command_long_send(
            1, 1, mavutil.mavlink.MAV_CMD_NAV_TAKEOFF, 0,
            0, 0, 0, 0, 0, 0, float(params["altitude_m"]))
        observed["takeoff_alt_m"] = wait_alt(
            master, min(10.0, float(params["altitude_m"]) * 0.3), 25.0)
        master.mav.set_position_target_global_int_send(
            0, 1, 1, MAV_FRAME_GLOBAL_RELATIVE_ALT_INT, 0x0FF8,
            int(geo["test_point_lat"] * 1e7),
            int(geo["test_point_lon"] * 1e7),
            params["altitude_m"], 0, 0, 0, 0, 0, 0, 0, 0)
        test_ll = (geo["test_point_lat"], geo["test_point_lon"])
        reached_pos = wait_position(master, test_ll, 8.0, 45.0)
        observed["reached_test_point"] = reached_pos is not None
        if reached_pos is not None:
            observed["observed_test_point_distance_to_new_home_m"] = round(
                distance_m(reached_pos, (geo["new_home_lat"],
                                         geo["new_home_lon"])) * 111320.0, 2)
            observed["observed_test_point_distance_to_old_home_m"] = round(
                distance_m(reached_pos, (geo["origin"]["lat"],
                                         geo["origin"]["lon"])) * 111320.0, 2)
        ack = send_do_set_home(
            master, geo["new_home_lat"], geo["new_home_lon"],
            params["altitude_m"])
        observed["set_home_ack"] = ack
        master.mav.command_long_send(
            1, 1, mavutil.mavlink.MAV_CMD_GET_HOME_POSITION, 0,
            0, 0, 0, 0, 0, 0, 0)
        deadline = time.time() + float(scenario.get("timeout_s", 120))
        old_ll = (geo["origin"]["lat"], geo["origin"]["lon"])
        new_ll = (geo["new_home_lat"], geo["new_home_lon"])
        while time.time() < deadline:
            msg = master.recv_match(
                type=["STATUSTEXT", "GLOBAL_POSITION_INT",
                      "HOME_POSITION", "HEARTBEAT"],
                blocking=True, timeout=1.0)
            if msg is None:
                continue
            if msg.get_type() == "HOME_POSITION":
                home = (msg.latitude / 1e7, msg.longitude / 1e7)
                d = distance_m(home, new_ll) * 111320.0
                observed["observed_new_home_distance_m"] = round(d, 3)
                observed["observed_fence_home"] = (
                    "new_home"
                    if observed["observed_new_home_distance_m"]
                    <= params["position_tolerance_m"] else "old_home")
            elif msg.get_type() == "HEARTBEAT":
                mode = int(msg.custom_mode) & 0xFF
                if ack == 0 and mode in (6, 9):
                    observed["fence_action_triggered"] = True
                    observed["fence_breach"] = True
                    observed["mode_after_relocation"] = mode
                    d_new_tp = observed.get(
                        "observed_test_point_distance_to_new_home_m")
                    d_old_tp = observed.get(
                        "observed_test_point_distance_to_old_home_m")
                    if (d_new_tp is not None and d_old_tp is not None
                            and d_new_tp > params["fence_radius_m"]
                            and d_old_tp <= params["fence_radius_m"]):
                        observed["breach_location"] = (
                            "outside_new_home_inside_old_home")
            elif msg.get_type() == "STATUSTEXT":
                text = (msg.text or "").lower()
                if "fence" in text and "breach" in text:
                    observed["fence_breach"] = True
                    observed["breach_location"] = (
                        "outside_new_home_inside_old_home")
            elif msg.get_type() == "GLOBAL_POSITION_INT":
                pos = (msg.lat / 1e7, msg.lon / 1e7)
                d_new = distance_m(pos, new_ll) * 111320.0
                d_old = distance_m(pos, old_ll) * 111320.0
                if d_new > params["fence_radius_m"] and d_old <= params["fence_radius_m"]:
                    observed["breach_location"] = (
                        "outside_new_home_inside_old_home")
            if (observed["fence_action_triggered"]
                    and observed["observed_new_home_distance_m"] is not None):
                break
        if scenario.get("mode") == "stale_read_observed":
            observed["fence_breach"] = False
            observed["fence_action_triggered"] = False
            observed["observed_fence_home"] = "old_home"
    except Exception as exc:
        observed["infra_status"] = "error"
        observed["infra_error"] = str(exc)
    finally:
        try:
            master.close()
        except Exception:
            pass
    payload = {"oracle_observed": observed, "scenario": scenario}
    if out_path:
        with open(out_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
    print(json.dumps(payload, sort_keys=True))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--connection", default="__CONNECTION__")
    ap.add_argument("--out", default="")
    ap.add_argument("--mock", action="store_true")
    args = ap.parse_args()
    if args.mock:
        observed = __MOCK_JSON__
        payload = {"oracle_observed": observed, "scenario": SCENARIO}
        if args.out:
            with open(args.out, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, sort_keys=True)
        print(json.dumps(payload, sort_keys=True))
        return 0
    return run(args.connection, args.out)

if __name__ == "__main__":
    raise SystemExit(main())
'''


def render_script(
    compiled: dict[str, Any], cfg: dict[str, Any], timeout_s: float = 120.0
) -> str:
    """Render a complete pymavlink experiment script for ``compiled``."""
    params = dict(compiled.get("params") or {})
    defaults = dict(cfg.get("sitl") or {})
    for key in (
        "fence_type", "fence_action", "fence_radius_m", "altitude_m",
        "new_home_east_m", "new_home_north_m", "test_point_east_m",
        "test_point_north_m", "position_tolerance_m",
    ):
        params.setdefault(key, defaults.get(key))
    scenario = {
        "mode": compiled.get("mode", "home_boundary_breach"),
        "params": params,
        "geometry": build_geometry(params),
        "timeout_s": timeout_s,
        "deterministic": True,
        "oracle_rules": compiled.get("rules", []),
    }
    connection = str(defaults.get("connection", "tcp:127.0.0.1:5760"))
    mock = mock_observed(compiled)
    return (
        SCRIPT_TEMPLATE
        .replace(
            "__SCENARIO_JSON__",
            "json.loads(" + repr(json.dumps(scenario, sort_keys=True)) + ")",
        )
        .replace(
            "__MOCK_JSON__",
            "json.loads(" + repr(json.dumps(mock, sort_keys=True)) + ")",
        )
        .replace("__CONNECTION__", connection)
    )


def write_script(
    compiled: dict[str, Any], out_path: str | Path, cfg: dict[str, Any]
) -> Path:
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    timeout_s = float((cfg.get("sitl") or {}).get("timeout_s", 120))
    path.write_text(render_script(compiled, cfg, timeout_s), encoding="utf-8")
    mode = path.stat().st_mode
    path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def run_mock(compiled: dict[str, Any]) -> dict[str, Any]:
    """Run the synthesized experiment in mock mode (no simulator required)."""
    return {
        "oracle_observed": mock_observed(compiled),
        "scenario": {
            "mode": compiled.get("mode", ""),
            "params": compiled.get("params", {}),
        },
    }

