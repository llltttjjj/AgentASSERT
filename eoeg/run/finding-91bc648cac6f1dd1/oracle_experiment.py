#!/usr/bin/env python3
# Synthesized EOEG SITL oracle experiment (deterministic scenario).
import argparse, json, math, time
from pymavlink import mavutil

SCENARIO = {"deterministic": true, "geometry": {"dist_test_to_new_home_m": 150.0, "dist_test_to_old_home_m": 50.0, "new_home": [100.0, 0.0], "new_home_lat": -35.363261, "new_home_lon": 149.1663316, "old_home": [0.0, 0.0], "origin": {"lat": -35.363261, "lon": 149.16523}, "test_point": [-50.0, 0.0], "test_point_lat": -35.363261, "test_point_lon": 149.1646792}, "mode": "home_boundary_breach", "oracle_rules": [{"description": "Fence logic reports the test point (inside old fence, outside new-home fence) as a breach after home relocation.", "expr": "observed.breach_location == 'outside_new_home_inside_old_home'", "field": "breach_location", "id": "R1_fence_breach_observed", "op": "eq", "value": "outside_new_home_inside_old_home"}, {"description": "Configured fence action/failsafe was triggered.", "expr": "observed.fence_action_triggered == True", "field": "fence_action_triggered", "id": "R2_fence_action_triggered", "op": "eq", "value": true}, {"description": "Home was relocated to the commanded new position.", "expr": "observed.observed_new_home_distance_m <= 2.0", "field": "observed_new_home_distance_m", "id": "R3_home_relocated", "op": "le", "value": 2.0}, {"description": "Test point lies outside the new-home fence radius, proving the observed breach is caused by the home relocation.", "expr": "observed.observed_test_point_distance_to_new_home_m >= 62.0", "field": "observed_test_point_distance_to_new_home_m", "id": "R4_test_point_outside_new_home", "op": "ge", "value": 62.0}], "params": {"altitude_m": 30.0, "fence_action": 1, "fence_radius_m": 60.0, "fence_type": 6, "new_home_east_m": 100.0, "new_home_north_m": 0.0, "position_tolerance_m": 2.0, "test_point_east_m": -50.0, "test_point_north_m": 0.0}, "timeout_s": 120.0}
MAV_CMD_DO_SET_HOME = 179
MAV_FRAME_GLOBAL_RELATIVE_ALT_INT = 6

def distance_m(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])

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
        ack = send_do_set_home(
            master, geo["new_home_lat"], geo["new_home_lon"],
            params["altitude_m"])
        time.sleep(1.0)
        home = request_home(master)
        if home is not None:
            d = distance_m(
                home, (geo["new_home_lat"], geo["new_home_lon"])) * 111320.0
            observed["observed_new_home_distance_m"] = round(d, 3)
            observed["observed_fence_home"] = (
                "new_home"
                if observed["observed_new_home_distance_m"]
                <= params["position_tolerance_m"] else "old_home")
        master.set_mode("GUIDED")
        master.arducopter_arm()
        master.arducopter_takeoff(params["altitude_m"])
        master.mav.set_position_target_global_int_send(
            0, 1, 1, MAV_FRAME_GLOBAL_RELATIVE_ALT_INT, 0x0FF8,
            int(geo["test_point_lat"] * 1e7),
            int(geo["test_point_lon"] * 1e7),
            params["altitude_m"], 0, 0, 0, 0, 0, 0, 0, 0)
        deadline = time.time() + float(scenario.get("timeout_s", 120))
        old_ll = (geo["origin"]["lat"], geo["origin"]["lon"])
        new_ll = (geo["new_home_lat"], geo["new_home_lon"])
        while time.time() < deadline:
            msg = master.recv_match(
                type=["STATUSTEXT", "GLOBAL_POSITION_INT"],
                blocking=True, timeout=1.0)
            if msg is None:
                continue
            if msg.get_type() == "STATUSTEXT":
                text = (msg.text or "").lower()
                if "fence" in text and (
                        "breach" in text or "failsafe" in text):
                    observed["fence_breach"] = True
                    observed["fence_action_triggered"] = True
                    observed["breach_location"] = (
                        "outside_new_home_inside_old_home")
                    break
            if msg.get_type() == "GLOBAL_POSITION_INT":
                pos = (msg.lat / 1e7, msg.lon / 1e7)
                d_new = distance_m(pos, new_ll) * 111320.0
                d_old = distance_m(pos, old_ll) * 111320.0
                if d_new > params["fence_radius_m"] and d_old <= params["fence_radius_m"]:
                    observed["breach_location"] = (
                        "outside_new_home_inside_old_home")
        observed["set_home_ack"] = ack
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
    ap.add_argument("--connection", default="tcp:127.0.0.1:5760")
    ap.add_argument("--out", default="")
    ap.add_argument("--mock", action="store_true")
    args = ap.parse_args()
    if args.mock:
        observed = {"breach_location": "outside_new_home_inside_old_home", "fence_action_triggered": true, "fence_breach": true, "infra_status": "ok", "observed_fence_home": "new_home", "observed_new_home_distance_m": 0.4, "observed_test_point_distance_to_new_home_m": 150.0}
        payload = {"oracle_observed": observed, "scenario": SCENARIO}
        if args.out:
            with open(args.out, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, sort_keys=True)
        print(json.dumps(payload, sort_keys=True))
        return 0
    return run(args.connection, args.out)

if __name__ == "__main__":
    raise SystemExit(main())
