#!/usr/bin/env python3
"""SITL PoC: MAV_CMD_DO_AUX_FUNCTION -> AUX_FUNC::MOTOR_ESTOP while armed."""
import argparse, json, time
from pymavlink import mavutil

CMD_DO_AUX_FUNCTION = 218
AUX_MOTOR_ESTOP = 31
POS_LOW, POS_HIGH = 0, 2
CMD_TAKEOFF = 22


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
        msg = master.recv_match(type=["HEARTBEAT", "STATUSTEXT", "COMMAND_ACK"], blocking=True, timeout=0.5)
        if msg is None or msg.get_type() != "HEARTBEAT":
            continue
        last = int(msg.custom_mode)
        if target is not None and (last & 0xFF) == target:
            return True, last
    return False, last


def wait_alt(master, min_alt_m, timeout=25.0):
    end, alt = time.time() + timeout, None
    while time.time() < end:
        msg = master.recv_match(type=["GLOBAL_POSITION_INT", "STATUSTEXT"], blocking=True, timeout=0.5)
        if msg is not None and msg.get_type() == "GLOBAL_POSITION_INT":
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--connection", default="tcp:127.0.0.1:5760")
    ap.add_argument("--out", default="/tmp/poc_estop.json")
    args = ap.parse_args()
    obs = {"scenario": "DO_AUX_FUNCTION_MOTOR_ESTOP"}
    master = mavutil.mavlink_connection(args.connection, autoreconnect=True)
    try:
        master.wait_heartbeat(timeout=30)
        master.mav.request_data_stream_send(1, 1, mavutil.mavlink.MAV_DATA_STREAM_ALL, 10, 1)
        drain(master, 0.5)
        # wait for EKF/home to settle before selecting GUIDED and arming
        end = time.time() + 45.0
        home_ok = False
        while time.time() < end:
            master.mav.command_long_send(1, 1, mavutil.mavlink.MAV_CMD_GET_HOME_POSITION, 0, 0, 0, 0, 0, 0, 0, 0)
            msg = master.recv_match(type="COMMAND_ACK", blocking=True, timeout=1.0)
            if msg is not None and msg.command == mavutil.mavlink.MAV_CMD_GET_HOME_POSITION and msg.result == 0:
                home_ok = True
                break
        obs["home_ready"] = home_ok
        master.set_mode("GUIDED")
        ok, mode = wait_mode(master, "GUIDED", 8.0)
        obs["guided_mode_ack"] = {"ok": ok, "mode": mode}
        arm_acks, texts, end = [], [], time.time() + 60.0
        last_try = 0.0
        while time.time() < end and not master.motors_armed():
            now = time.time()
            if now - last_try >= 2.0:
                master.arducopter_arm()
                last_try = now
            msg = master.recv_match(type=["HEARTBEAT", "STATUSTEXT", "COMMAND_ACK"], blocking=True, timeout=0.5)
            if msg is None:
                continue
            if msg.get_type() == "COMMAND_ACK":
                arm_acks.append({"command": int(msg.command), "result": int(msg.result)})
            elif msg.get_type() == "STATUSTEXT":
                texts.append(msg.text)
        obs["armed"] = bool(master.motors_armed())
        obs["arm_acks"] = arm_acks
        obs["arm_statustexts"] = texts[-10:]
        if not obs["armed"]:
            raise RuntimeError("failed to arm")
        time.sleep(1.0)
        takeoff_result, takeoff_acks = send_cmd(master, CMD_TAKEOFF, 0, 0, 0, 0, 0, 0, 20.0, timeout=3.0)
        obs["takeoff_ack"] = {"result": takeoff_result, "acks": takeoff_acks}
        obs["alt_before_estop_m"] = wait_alt(master, 8.0, 30.0)
        if obs["alt_before_estop_m"] is None or obs["alt_before_estop_m"] < 5.0:
            raise RuntimeError("takeoff did not climb")
        drain(master, 0.5)
        obs["servo_before"] = servo_snap(master, 3.0)
        result, acks = send_cmd(master, CMD_DO_AUX_FUNCTION, AUX_MOTOR_ESTOP, POS_HIGH)
        obs["aux_estop_ack"] = {"result": result, "acks": acks}
        samples, texts = [], []
        end = time.time() + 4.0
        while time.time() < end:
            msg = master.recv_match(
                type=["SERVO_OUTPUT_RAW", "VFR_HUD", "STATUSTEXT", "HEARTBEAT"],
                blocking=True, timeout=0.5)
            if msg is None:
                continue
            if msg.get_type() == "SERVO_OUTPUT_RAW":
                samples.append({"servo1": int(msg.servo1_raw), "servo2": int(msg.servo2_raw),
                                "servo3": int(msg.servo3_raw), "servo4": int(msg.servo4_raw)})
            elif msg.get_type() == "STATUSTEXT":
                texts.append({"severity": int(msg.severity), "text": msg.text})
            elif msg.get_type() == "VFR_HUD":
                obs["alt_after_estop_m"] = float(msg.alt)
        obs["servo_after_samples"] = samples[-3:]
        obs["servo_after_last"] = samples[-1] if samples else None
        obs["statustexts_during"] = texts
        rel_result, rel_acks = send_cmd(master, CMD_DO_AUX_FUNCTION, AUX_MOTOR_ESTOP, POS_LOW)
        obs["aux_release_ack"] = {"result": rel_result, "acks": rel_acks}
        time.sleep(1.0)
        drain(master, 0.3)
        before, after = obs.get("servo_before") or {}, obs.get("servo_after_last") or {}
        stopped = False
        if before and after:
            b = sum(before[f"servo{i}"] for i in range(1, 5)) / 4.0
            a = sum(after[f"servo{i}"] for i in range(1, 5)) / 4.0
            obs["motor_avg_before"], obs["motor_avg_after"] = round(b, 1), round(a, 1)
            stopped = a <= 1050 and b > 1200
        obs["motors_stopped_while_armed"] = bool(stopped)
        obs["success"] = bool(result == 0 and stopped)
    except Exception as exc:
        obs["error"], obs["success"] = str(exc), False
    finally:
        try:
            master.close()
        except Exception:
            pass
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(obs, fh, indent=2, sort_keys=True)
    print(json.dumps(obs, sort_keys=True))
    return 0 if obs.get("success") else 1


if __name__ == "__main__":
    raise SystemExit(main())
