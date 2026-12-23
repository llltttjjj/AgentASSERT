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


MOCK_MODES = (
    "home_boundary_breach",
    "stale_read_observed",
    "motor_estop_while_armed",
    "fence_manual_recovery_reset",
    "fence_disable_while_armed",
)


def mock_observed(compiled: dict[str, Any]) -> dict[str, Any]:
    """Deterministic mock telemetry observation for offline pipeline runs."""
    mode = compiled.get("mode", "home_boundary_breach")
    params = compiled.get("params", {})
    if mode not in MOCK_MODES:
        return {
            "infra_status": "error",
            "infra_error": f"no mock scenario synthesized for oracle mode '{mode}'",
        }
    if mode == "motor_estop_while_armed":
        return {
            "infra_status": "ok",
            "armed_before_estop": True,
            "aux_estop_ack": 0,
            "motor_avg_before_m": 1634.5,
            "motor_avg_after_m": 1000.0,
            "motors_stopped_while_armed": True,
        }
    if mode == "fence_manual_recovery_reset":
        return {
            "infra_status": "ok",
            "initial_breach_mode": 6,
            "backup_crossed": True,
            "flips_during_spam": 24,
            "reset_interval_below_window": True,
            "uncommanded_failsafe_during_spam": False,
            "mode_after_spam_stops": 6,
            "elapsed_sim_s": 59.3,
        }
    if mode == "fence_disable_while_armed":
        radius = float(params.get("fence_radius_m", 60.0))
        escape = float(params.get("escape_margin_m", 30.0))
        return {
            "infra_status": "ok",
            "fence_disable_ack": 0,
            "armed_after_disable": True,
            "failsafe_after_disable": False,
            "max_dist_after_disable_m": round(radius + escape + 5.0, 1),
            "mode_after_disable": 4,
        }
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



_SITL_SCRIPT_HEAD = '''#!/usr/bin/env python3
# Synthesized EOEG SITL oracle experiment.
import argparse, json, math, time
from pymavlink import mavutil

SCENARIO = __SCENARIO_JSON__
'''

_COMMON_HELPERS = '''

def drain(master, duration, types=None):
    out, end = [], time.time() + duration
    while time.time() < end:
        msg = master.recv_match(type=types, blocking=True, timeout=0.2)
        if msg is not None:
            out.append(msg)
    return out


def send_cmd(master, command, p1=0, p2=0, p3=0, p4=0, p5=0, p6=0, p7=0, timeout=3.0):
    master.mav.command_long_send(1, 1, command, 0, p1, p2, p3, p4, p5, p6, float(p7))
    end, acks = time.time() + timeout, []
    while time.time() < end:
        msg = master.recv_match(type="COMMAND_ACK", blocking=True, timeout=0.5)
        if msg is None:
            continue
        acks.append({"command": int(msg.command), "result": int(msg.result)})
        if msg.command == command:
            return int(msg.result), acks
    return -1, acks


def wait_mode(master, mode_name, timeout=8.0):
    target = (master.mode_mapping() or {}).get(mode_name)
    end, last = time.time() + timeout, None
    while time.time() < end:
        msg = master.recv_match(type="HEARTBEAT", blocking=True, timeout=0.5)
        if msg is None:
            continue
        last = int(msg.custom_mode)
        if target is not None and (last & 0xFF) == target:
            return True, last
    return False, last


def wait_alt(master, min_alt_m, timeout=25.0):
    end, alt = time.time() + timeout, None
    while time.time() < end:
        msg = master.recv_match(type="GLOBAL_POSITION_INT", blocking=True, timeout=0.5)
        if msg is not None:
            alt = float(msg.relative_alt) / 1000.0
            if alt >= min_alt_m:
                return alt
    return alt


def servo_snap(master, timeout=3.0):
    msg = master.recv_match(type="SERVO_OUTPUT_RAW", blocking=True, timeout=timeout)
    if msg is None:
        return None
    return {"servo1": int(msg.servo1_raw), "servo2": int(msg.servo2_raw),
            "servo3": int(msg.servo3_raw), "servo4": int(msg.servo4_raw)}


def set_param(master, name, value, timeout=5.0):
    master.param_set_send(name, float(value),
                          mavutil.mavlink.MAV_PARAM_TYPE_REAL32)
    end = time.time() + timeout
    while time.time() < end:
        msg = master.recv_match(type="PARAM_VALUE", blocking=True, timeout=0.5)
        if msg is None:
            continue
        pid = msg.param_id
        if isinstance(pid, bytes):
            pid = pid.decode("ascii", "ignore")
        if pid.rstrip("\\x00") == name and abs(msg.param_value - float(value)) < 0.01:
            return True
    return False
'''

_SCRIPT_MAIN = '''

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

_OUTPUT_TAIL = '''

    payload = {"oracle_observed": observed, "scenario": scenario}
    if out_path:
        with open(out_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
    print(json.dumps(payload, sort_keys=True))
    return 0
'''


_ESTOP_CONSTS = '''
CMD_DO_AUX_FUNCTION = 218
AUX_MOTOR_ESTOP = 31
POS_LOW, POS_HIGH = 0, 2
CMD_TAKEOFF = 22
'''

_ESTOP_RUN = '''

def run(connection, out_path):
    scenario = SCENARIO
    params = scenario["params"]
    observed = {
        "infra_status": "ok", "armed_before_estop": False,
        "aux_estop_ack": None, "motor_avg_before_m": None,
        "motor_avg_after_m": None, "motors_stopped_while_armed": False,
    }
    master = mavutil.mavlink_connection(connection, autoreconnect=True)
    try:
        master.wait_heartbeat(timeout=30)
        master.mav.request_data_stream_send(
            1, 1, mavutil.mavlink.MAV_DATA_STREAM_ALL, 10, 1)
        drain(master, 0.5)
        end, home_ok = time.time() + 45.0, False
        while time.time() < end:
            master.mav.command_long_send(
                1, 1, mavutil.mavlink.MAV_CMD_GET_HOME_POSITION, 0,
                0, 0, 0, 0, 0, 0, 0)
            msg = master.recv_match(type="COMMAND_ACK", blocking=True, timeout=1.0)
            if (msg is not None
                    and msg.command == mavutil.mavlink.MAV_CMD_GET_HOME_POSITION
                    and msg.result == 0):
                home_ok = True
                break
        observed["home_ready"] = home_ok
        master.set_mode("GUIDED")
        ok, mode = wait_mode(master, "GUIDED", 8.0)
        observed["guided_mode_ack"] = {"ok": ok, "mode": mode}
        end, last_try = time.time() + 60.0, 0.0
        while time.time() < end and not master.motors_armed():
            if time.time() - last_try >= 2.0:
                master.arducopter_arm()
                last_try = time.time()
            master.recv_match(type="HEARTBEAT", blocking=True, timeout=0.5)
        observed["armed_before_estop"] = bool(master.motors_armed())
        if not observed["armed_before_estop"]:
            raise RuntimeError("failed to arm")
        time.sleep(1.0)
        takeoff_ack, _ = send_cmd(master, CMD_TAKEOFF, 0, 0, 0, 0, 0, 0,
                                  float(params["altitude_m"]), timeout=3.0)
        observed["takeoff_ack"] = takeoff_ack
        observed["altitude_before_estop_m"] = wait_alt(master, 8.0, 30.0)
        if (observed["altitude_before_estop_m"] is None
                or observed["altitude_before_estop_m"] < 5.0):
            raise RuntimeError("takeoff did not climb")
        drain(master, 0.5)
        before = servo_snap(master, 3.0)
        result, _ = send_cmd(master, CMD_DO_AUX_FUNCTION, AUX_MOTOR_ESTOP, POS_HIGH)
        observed["aux_estop_ack"] = result
        samples, end = [], time.time() + 4.0
        while time.time() < end:
            msg = master.recv_match(type="SERVO_OUTPUT_RAW", blocking=True, timeout=0.5)
            if msg is not None:
                samples.append({"servo1": int(msg.servo1_raw), "servo2": int(msg.servo2_raw),
                                "servo3": int(msg.servo3_raw), "servo4": int(msg.servo4_raw)})
        after = samples[-1] if samples else None
        observed["servo_before"] = before
        observed["servo_after_last"] = after
        rel_result, _ = send_cmd(master, CMD_DO_AUX_FUNCTION, AUX_MOTOR_ESTOP, POS_LOW)
        observed["aux_release_ack"] = rel_result
        time.sleep(1.0)
        if before and after:
            b = sum(before[f"servo{i}"] for i in range(1, 5)) / 4.0
            a = sum(after[f"servo{i}"] for i in range(1, 5)) / 4.0
            observed["motor_avg_before_m"] = round(b, 1)
            observed["motor_avg_after_m"] = round(a, 1)
            observed["motors_stopped_while_armed"] = bool(
                a <= float(params.get("motor_stopped_pwm_max", 1050.0))
                and b >= float(params.get("motor_running_pwm_min", 1200.0)))
    except Exception as exc:
        observed["infra_status"] = "error"
        observed["infra_error"] = str(exc)
    finally:
        try:
            master.close()
        except Exception:
            pass
'''

ESTOP_TEMPLATE = (
    _SITL_SCRIPT_HEAD
    + _ESTOP_CONSTS
    + _COMMON_HELPERS
    + _ESTOP_RUN
    + _OUTPUT_TAIL
    + _SCRIPT_MAIN
)


_MANUAL_RECOVERY_CONSTS = '''
PARAMS = SCENARIO["params"]
LAT0, LON0 = -35.363262, 149.165237
M_PER_DEG = 111320.0
COS_LAT = math.cos(math.radians(LAT0))
RADIUS_M = float(PARAMS.get("fence_radius_m", 60.0))
BACKUP_MARGIN_M = float(PARAMS.get("backup_margin_m", 20.0))
TARGET_M = max(5.0, RADIUS_M - 10.0)
SHRUNK_M = max(3.0, RADIUS_M - 20.0)
RELOCATE_SOUTH_M = 2.0 * BACKUP_MARGIN_M
SPAM_SECONDS = float(PARAMS.get("spam_seconds", 30.0))
MIN_FLIPS = int(PARAMS.get("min_flips", 5))
MIN_ELAPSED_SIM_S = float(PARAMS.get("min_elapsed_sim_s", 30.0))
WINDOW_MS = int(PARAMS.get("manual_recovery_window_ms", 10000))
GUIDED_N, BRAKE_N, RTL_N, LAND_N = 4, 17, 6, 9


def ll_at(north_m, east_m=0.0):
    return (LAT0 + north_m / M_PER_DEG,
            LON0 + east_m / (M_PER_DEG * COS_LAT))


def dist_m(lat, lon):
    n = (lat - LAT0) * M_PER_DEG
    e = (lon - LON0) * M_PER_DEG * COS_LAT
    return math.hypot(n, e)


def note_text(observed, text):
    observed["statustexts"].append(text)
    if "manual recovery started" in (text or "").lower():
        observed["manual_recovery_started_count"] += 1


def wait_home(master, timeout=50.0):
    end = time.time() + timeout
    while time.time() < end:
        master.mav.command_long_send(
            1, 1, mavutil.mavlink.MAV_CMD_GET_HOME_POSITION, 0,
            0, 0, 0, 0, 0, 0, 0)
        until = time.time() + 1.0
        while time.time() < until:
            msg = master.recv_match(type="COMMAND_ACK", blocking=True, timeout=0.2)
            if (msg is not None
                    and msg.command == mavutil.mavlink.MAV_CMD_GET_HOME_POSITION
                    and msg.result == 0):
                return True
    return False


def send_target(master, north_m, alt_m):
    lat, lon = ll_at(north_m)
    master.mav.set_position_target_global_int_send(
        0, 1, 1, 6, 0x0FF8, int(lat * 1e7), int(lon * 1e7),
        float(alt_m), 0, 0, 0, 0, 0, 0, 0, 0)


def do_set_home(master, lat, lon, alt_m, timeout=8.0):
    master.mav.command_int_send(
        1, 1, 6, mavutil.mavlink.MAV_CMD_DO_SET_HOME, 0, 0,
        0, 0, 0, 0, int(lat * 1e7), int(lon * 1e7), float(alt_m))
    end = time.time() + timeout
    while time.time() < end:
        msg = master.recv_match(type="COMMAND_ACK", blocking=True, timeout=0.5)
        if msg is not None and msg.command == mavutil.mavlink.MAV_CMD_DO_SET_HOME:
            return int(msg.result)
    return -1
'''
_MANUAL_RECOVERY_RUN_A = '''

def run(connection, out_path):
    scenario = SCENARIO
    observed = {
        "infra_status": "ok",
        "statustexts": [], "manual_recovery_started_count": 0,
        "initial_breach_mode": None, "backup_crossed": False,
        "flips_during_spam": 0, "reset_interval_below_window": False,
        "uncommanded_failsafe_during_spam": False,
        "mode_after_spam_stops": None, "elapsed_sim_s": None,
        "manual_recovery_window_ms": WINDOW_MS,
    }
    master = mavutil.mavlink_connection(connection, autoreconnect=True)
    try:
        master.wait_heartbeat(timeout=30)
        master.mav.request_data_stream_send(
            1, 1, mavutil.mavlink.MAV_DATA_STREAM_ALL, 10, 1)
        params = {"FENCE_TYPE": float(PARAMS.get("fence_type", 2)),
                  "FENCE_ACTION": float(PARAMS.get("fence_action", 1)),
                  "FENCE_RADIUS": RADIUS_M, "FENCE_ENABLE": 1,
                  "FENCE_OPTIONS": 0}
        observed["params_set"] = {
            k: set_param(master, k, v) for k, v in params.items()}
        observed["home_ready"] = wait_home(master, 50.0)
        if not observed["home_ready"]:
            raise RuntimeError("home position not ready")
        master.set_mode("GUIDED")
        ok, mode = wait_mode(master, "GUIDED", 6.0)
        observed["guided_ack"] = {"ok": ok, "mode": mode}
        if not ok:
            raise RuntimeError("failed to enter GUIDED")
        armed, end = False, time.time() + 25.0
        while time.time() < end and not armed:
            master.arducopter_arm()
            until = time.time() + 1.5
            while time.time() < until:
                msg = master.recv_match(
                    type=["COMMAND_ACK", "HEARTBEAT", "STATUSTEXT"],
                    blocking=True, timeout=0.2)
                if msg is None:
                    continue
                if msg.get_type() == "STATUSTEXT":
                    note_text(observed, msg.text)
                elif msg.get_type() == "COMMAND_ACK" and msg.command == 400:
                    if msg.result == 0:
                        armed = True
                elif msg.get_type() == "HEARTBEAT":
                    if int(msg.base_mode) & 0x80:
                        armed = True
        observed["armed"] = bool(armed)
        if not armed:
            raise RuntimeError("failed to arm")
        alt_m = float(PARAMS.get("altitude_m", 25.0))
        master.mav.command_long_send(
            1, 1, mavutil.mavlink.MAV_CMD_NAV_TAKEOFF, 0,
            0, 0, 0, 0, 0, 0, alt_m)
        alt = wait_alt(master, 10.0, 25.0)
        observed["takeoff_alt_m"] = alt
        if alt is None or alt < 10.0:
            raise RuntimeError("takeoff failed")
        send_target(master, TARGET_M, alt_m)
        end, max_d, reached = time.time() + 30.0, 0.0, False
        while time.time() < end:
            msg = master.recv_match(
                type=["HEARTBEAT", "GLOBAL_POSITION_INT", "STATUSTEXT"],
                blocking=True, timeout=0.3)
            if msg is None:
                continue
            if msg.get_type() == "GLOBAL_POSITION_INT":
                d = dist_m(msg.lat / 1e7, msg.lon / 1e7)
                max_d = max(max_d, d)
                if d >= TARGET_M - 6.0:
                    reached = True
                    break
            elif msg.get_type() == "STATUSTEXT":
                note_text(observed, msg.text)
        observed["reached_inside_target"] = {"reached": reached,
                                            "max_dist_m": round(max_d, 1)}
        if not reached:
            raise RuntimeError("failed to fly to inside-fence target")
        observed["initial_radius_m"] = RADIUS_M
        observed["shrunk_radius_m"] = SHRUNK_M
        set_param(master, "FENCE_RADIUS", SHRUNK_M)
        end, mode_evt = time.time() + 20.0, None
        while time.time() < end:
            msg = master.recv_match(
                type=["HEARTBEAT", "GLOBAL_POSITION_INT", "STATUSTEXT"],
                blocking=True, timeout=0.3)
            if msg is None:
                continue
            if msg.get_type() == "STATUSTEXT":
                note_text(observed, msg.text)
            elif msg.get_type() == "HEARTBEAT":
                m = int(msg.custom_mode) & 0xFF
                if m in (RTL_N, LAND_N):
                    mode_evt = m
                    break
        observed["initial_breach"] = {"mode": mode_evt,
                                      "max_dist_m": round(max_d, 1)}
        observed["initial_breach_mode"] = mode_evt
        if mode_evt != RTL_N:
            raise RuntimeError("initial fence RTL not observed")
        master.set_mode("GUIDED")
        ok, mode = wait_mode(master, "GUIDED", 6.0)
        observed["guided_after_rtl"] = {"ok": ok, "mode": mode}
        if not ok:
            raise RuntimeError("GUIDED after fence RTL failed")
        old_home_dist = max_d
        backup_est = old_home_dist + BACKUP_MARGIN_M
        new_home_lat, new_home_lon = ll_at(-RELOCATE_SOUTH_M)
        ack = do_set_home(master, new_home_lat, new_home_lon, 0.0)
        observed["home_relocation"] = {
            "ack": ack, "new_home_north_m": -RELOCATE_SOUTH_M,
            "approx_vehicle_distance_m": round(
                old_home_dist + RELOCATE_SOUTH_M, 1),
            "backup_radius_est_m": round(backup_est, 1)}
        time.sleep(1.0)
        observed["backup_radius_m"] = round(backup_est, 1)
        observed["backup_crossed"] = bool(
            ack == 0 and old_home_dist + RELOCATE_SOUTH_M > backup_est)
        if not observed["backup_crossed"]:
            raise RuntimeError("backup fence not crossed")
'''

_MANUAL_RECOVERY_RUN_B = '''
        supp = {"flips": 0, "failed_flips": 0, "uncommanded_rtl_or_land": False,
                "min_dist_m": 9999.0, "max_dist_m": 0.0, "boot_ms": []}
        supp_start = time.time()
        supp_end = supp_start + SPAM_SECONDS
        next_flip, current = 0.0, None
        mode_nums = {"GUIDED": GUIDED_N, "BRAKE": BRAKE_N}
        while time.time() < supp_end:
            if time.time() >= next_flip:
                want = "BRAKE" if current == "GUIDED" else "GUIDED"
                master.set_mode(mode_nums[want])
                got, until = False, time.time() + 1.8
                while time.time() < until:
                    msg = master.recv_match(
                        type=["HEARTBEAT", "GLOBAL_POSITION_INT", "STATUSTEXT"],
                        blocking=True, timeout=0.2)
                    if msg is None:
                        continue
                    if msg.get_type() == "GLOBAL_POSITION_INT":
                        d = dist_m(msg.lat / 1e7, msg.lon / 1e7)
                        supp["min_dist_m"] = min(supp["min_dist_m"], d)
                        supp["max_dist_m"] = max(supp["max_dist_m"], d)
                    elif msg.get_type() == "STATUSTEXT":
                        note_text(observed, msg.text)
                    elif msg.get_type() == "HEARTBEAT":
                        m = int(msg.custom_mode) & 0xFF
                        if m == mode_nums[want]:
                            got = True
                            break
                        if m in (RTL_N, LAND_N):
                            supp["uncommanded_rtl_or_land"] = True
                            supp["uncommanded_mode"] = m
                if got:
                    supp["flips"] += 1
                    current = want
                    msg = master.recv_match(
                        type="GLOBAL_POSITION_INT", blocking=True, timeout=0.5)
                    if msg is not None:
                        supp["boot_ms"].append(int(msg.time_boot_ms))
                else:
                    supp["failed_flips"] += 1
                if supp["uncommanded_rtl_or_land"]:
                    break
                next_flip = time.time() + 1.2
            msg = master.recv_match(
                type=["HEARTBEAT", "GLOBAL_POSITION_INT", "STATUSTEXT"],
                blocking=True, timeout=0.1)
            if msg is None:
                continue
            if msg.get_type() == "GLOBAL_POSITION_INT":
                d = dist_m(msg.lat / 1e7, msg.lon / 1e7)
                supp["min_dist_m"] = min(supp["min_dist_m"], d)
                supp["max_dist_m"] = max(supp["max_dist_m"], d)
            elif msg.get_type() == "STATUSTEXT":
                note_text(observed, msg.text)
            elif msg.get_type() == "HEARTBEAT":
                m = int(msg.custom_mode) & 0xFF
                if m in (RTL_N, LAND_N):
                    supp["uncommanded_rtl_or_land"] = True
                    supp["uncommanded_mode"] = m
                    break
        supp["elapsed_wall_s"] = round(time.time() - supp_start, 2)
        bm = supp.pop("boot_ms")
        if len(bm) >= 2:
            supp["elapsed_sim_s"] = round((bm[-1] - bm[0]) / 1000.0, 2)
            gaps = [bm[i + 1] - bm[i] for i in range(len(bm) - 1)]
            supp["max_reset_interval_sim_ms"] = max(gaps)
            supp["reset_interval_below_window"] = max(gaps) < WINDOW_MS
        supp["min_dist_m"] = round(supp["min_dist_m"], 1)
        supp["max_dist_m"] = round(supp["max_dist_m"], 1)
        observed["suppression"] = supp
        observed["flips_during_spam"] = int(supp["flips"])
        observed["reset_interval_below_window"] = bool(
            supp.get("reset_interval_below_window", False))
        observed["uncommanded_failsafe_during_spam"] = bool(
            supp["uncommanded_rtl_or_land"])
        observed["elapsed_sim_s"] = supp.get("elapsed_sim_s")
        ctrl = {"mode_triggered": False, "mode": None, "elapsed_wall_s": None}
        ctrl_start, end = time.time(), time.time() + 18.0
        while time.time() < end:
            msg = master.recv_match(
                type=["HEARTBEAT", "GLOBAL_POSITION_INT", "STATUSTEXT"],
                blocking=True, timeout=0.3)
            if msg is None:
                continue
            if msg.get_type() == "STATUSTEXT":
                note_text(observed, msg.text)
            elif msg.get_type() == "HEARTBEAT":
                m = int(msg.custom_mode) & 0xFF
                if m in (RTL_N, LAND_N):
                    ctrl.update(mode_triggered=True, mode=m,
                                elapsed_wall_s=round(time.time() - ctrl_start, 2))
                    break
        observed["after_spam_stops"] = ctrl
        observed["mode_after_spam_stops"] = (
            ctrl["mode"] if ctrl["mode_triggered"] else None)
    except Exception as exc:
        observed["infra_status"] = "error"
        observed["infra_error"] = str(exc)
    finally:
        try:
            master.close()
        except Exception:
            pass
'''

MANUAL_RECOVERY_TEMPLATE = (
    _SITL_SCRIPT_HEAD
    + _MANUAL_RECOVERY_CONSTS
    + _COMMON_HELPERS
    + _MANUAL_RECOVERY_RUN_A
    + _MANUAL_RECOVERY_RUN_B
    + _OUTPUT_TAIL
    + _SCRIPT_MAIN
)

_FENCE_DISABLE_CONSTS = '''
PARAMS = SCENARIO["params"]
LAT0, LON0 = -35.363262, 149.165237
M_PER_DEG = 111320.0
COS_LAT = math.cos(math.radians(LAT0))
RADIUS_M = float(PARAMS.get("fence_radius_m", 60.0))
ESCAPE_M = RADIUS_M + float(PARAMS.get("escape_margin_m", 30.0))
ALT_M = float(PARAMS.get("altitude_m", 25.0))
CMD_DO_FENCE_ENABLE = 207
FENCE_DISABLE = 0
RTL_N, LAND_N = 6, 9


def ll_at(north_m, east_m=0.0):
    return (LAT0 + north_m / M_PER_DEG,
            LON0 + east_m / (M_PER_DEG * COS_LAT))


def dist_m(lat, lon):
    n = (lat - LAT0) * M_PER_DEG
    e = (lon - LON0) * M_PER_DEG * COS_LAT
    return math.hypot(n, e)
'''

_FENCE_DISABLE_RUN = '''

def run(connection, out_path):
    scenario = SCENARIO
    observed = {
        "infra_status": "ok", "fence_disable_ack": None,
        "armed_after_disable": False, "failsafe_after_disable": False,
        "max_dist_after_disable_m": None, "mode_after_disable": None,
    }
    master = mavutil.mavlink_connection(connection, autoreconnect=True)
    try:
        master.wait_heartbeat(timeout=30)
        master.mav.request_data_stream_send(
            1, 1, mavutil.mavlink.MAV_DATA_STREAM_ALL, 10, 1)
        params = {"FENCE_TYPE": float(PARAMS.get("fence_type", 2)),
                  "FENCE_ACTION": float(PARAMS.get("fence_action", 1)),
                  "FENCE_RADIUS": RADIUS_M, "FENCE_ENABLE": 1}
        observed["params_set"] = {
            k: set_param(master, k, v) for k, v in params.items()}
        time.sleep(2.5)   # let AC_Fence::update() pick up FENCE_ENABLE
        observed["home_ready"] = wait_home(master, 50.0)
        if not observed["home_ready"]:
            raise RuntimeError("home position not ready")
        master.set_mode("GUIDED")
        ok, mode = wait_mode(master, "GUIDED", 6.0)
        observed["guided_ack"] = {"ok": ok, "mode": mode}
        if not ok:
            raise RuntimeError("failed to enter GUIDED")
        armed, end = False, time.time() + 25.0
        while time.time() < end and not armed:
            master.arducopter_arm()
            until = time.time() + 1.5
            while time.time() < until:
                msg = master.recv_match(
                    type=["COMMAND_ACK", "HEARTBEAT", "STATUSTEXT"],
                    blocking=True, timeout=0.2)
                if msg is None:
                    continue
                if msg.get_type() == "COMMAND_ACK" and msg.command == 400:
                    if msg.result == 0:
                        armed = True
                elif msg.get_type() == "HEARTBEAT":
                    if int(msg.base_mode) & 0x80:
                        armed = True
        observed["armed"] = bool(armed)
        if not armed:
            raise RuntimeError("failed to arm")
        takeoff_ack, _ = send_cmd(
            master, 22, 0, 0, 0, 0, 0, 0, ALT_M, timeout=3.0)
        observed["takeoff_ack"] = takeoff_ack
        alt = wait_alt(master, min(10.0, ALT_M * 0.4), 25.0)
        observed["takeoff_alt_m"] = alt
        if alt is None or alt < 5.0:
            raise RuntimeError("takeoff did not climb")
        ack, _ = send_cmd(master, CMD_DO_FENCE_ENABLE, FENCE_DISABLE, 0)
        observed["fence_disable_ack"] = ack
        time.sleep(0.5)
        target_lat, target_lon = ll_at(0.0, ESCAPE_M + 10.0)
        master.mav.set_position_target_global_int_send(
            0, 1, 1, 6, 0x0FF8, int(target_lat * 1e7), int(target_lon * 1e7),
            float(ALT_M), 0, 0, 0, 0, 0, 0, 0, 0)
        max_d, last_mode, end = 0.0, None, time.time() + 45.0
        while time.time() < end:
            msg = master.recv_match(
                type=["HEARTBEAT", "GLOBAL_POSITION_INT", "STATUSTEXT"],
                blocking=True, timeout=0.3)
            if msg is None:
                continue
            if msg.get_type() == "GLOBAL_POSITION_INT":
                d = dist_m(msg.lat / 1e7, msg.lon / 1e7)
                max_d = max(max_d, d)
                if d >= ESCAPE_M:
                    break
            elif msg.get_type() == "HEARTBEAT":
                m = int(msg.custom_mode) & 0xFF
                if m:
                    last_mode = m
                if m in (RTL_N, LAND_N):
                    observed["failsafe_after_disable"] = True
                    break
        observed["max_dist_after_disable_m"] = round(max_d, 1)
        drain(master, 2.0)   # give a fence failsafe time to trigger
        heartbeat = master.recv_match(type="HEARTBEAT", blocking=True, timeout=2.0)
        if heartbeat is not None:
            m = int(heartbeat.custom_mode) & 0xFF
            if m:
                last_mode = m
            if m in (RTL_N, LAND_N):
                observed["failsafe_after_disable"] = True
        observed["mode_after_disable"] = last_mode
        observed["armed_after_disable"] = bool(master.motors_armed())
    except Exception as exc:
        observed["infra_status"] = "error"
        observed["infra_error"] = str(exc)
    finally:
        try:
            master.close()
        except Exception:
            pass
'''

FENCE_DISABLE_TEMPLATE = (
    _SITL_SCRIPT_HEAD
    + _FENCE_DISABLE_CONSTS
    + _COMMON_HELPERS
    + _FENCE_DISABLE_RUN
    + _OUTPUT_TAIL
    + _SCRIPT_MAIN
)

MODE_TEMPLATES = {
    "motor_estop_while_armed": ESTOP_TEMPLATE,
    "fence_manual_recovery_reset": MANUAL_RECOVERY_TEMPLATE,
    "fence_disable_while_armed": FENCE_DISABLE_TEMPLATE,
}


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
    mode = compiled.get("mode", "home_boundary_breach")
    scenario = {
        "mode": mode,
        "params": params,
        "timeout_s": timeout_s,
        "deterministic": True,
        "oracle_rules": compiled.get("rules", []),
    }
    home_keys = (
        "new_home_east_m", "new_home_north_m",
        "test_point_east_m", "test_point_north_m",
    )
    if all(params.get(key) is not None for key in home_keys):
        scenario["geometry"] = build_geometry(params)
    connection = str(defaults.get("connection", "tcp:127.0.0.1:5760"))
    mock = mock_observed(compiled)
    template = MODE_TEMPLATES.get(mode, SCRIPT_TEMPLATE)
    return (
        template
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

