# EOEG-Agent Audit Report

## Summary

- Hypotheses audited: 1
- Verdicts: Verified=1, Refuted=0, Inconclusive=0
- Reporting policy: **only Verified findings are reported as vulnerabilities**; Refuted/Inconclusive items are listed in the verdict table without vulnerability detail.

## Verdict Overview

| finding_id | command | state | reader_module | verdict | mode |
|---|---|---|---|---|---|
| finding-91bc648cac6f1dd1 | MAV_CMD_DO_SET_HOME | ahrs_home | AC_Fence | Verified | home_boundary_breach |

## Verified Findings

### V1. MAV_CMD_DO_SET_HOME -> ahrs_home -> AC_Fence

- **Finding ID**: `finding-91bc648cac6f1dd1`
- **Verdict**: `Verified` (mode `home_boundary_breach`, deterministic=True)
- **Hypothesis**: MAV_CMD_DO_SET_HOME mutates ahrs_home, which AC_Fence reads live without notification; the effective ahrs_home boundary changes without revalidation and is observable by 'home_boundary_breach'.
- **Explanation**: All 4 compiled rules passed for oracle mode 'home_boundary_breach'.

#### State-Contract Hypothesis (SCH)

- **Command**: `MAV_CMD_DO_SET_HOME`
- **State**: `ahrs_home`
- **Reader module**: `AC_Fence`
- **Description**: Cross-module state-logic hypothesis for MAV_CMD_DO_SET_HOME -> ahrs_home -> AC_Fence (30 write/bridge edges, 7 read edges).

| clause | decision | status | reason | citations |
|---|---|---|---|---|
| C1_write_path_complete | keep | kept | Write chain is supported by cited command/bridge/store records ending in a concrete state write. | `libraries/GCS_MAVLink/GCS_Common.cpp:5883` (ev-f9a8c7c299403abb); `libraries/GCS_MAVLink/GCS_Common.cpp:5601` (ev-1aba0adb5defd8e1); `Rover/commands.cpp:12` (ev-32d87bd0ebe86e5b); `Rover/commands.cpp:22` (ev-cf4ec1388ba3bfde); `ArduCopter/commands.cpp:34` (ev-9167ef8ced7719bb); `ArduSub/commands.cpp:42` (ev-52ef20c9c66a24e7) |
| C2_reader_consumes_state | keep | kept | AC_Fence consumes ahrs_home at cited source locations. | `libraries/AC_Fence/AC_Fence.cpp:584` (ev-14344f4beeb6f678); `libraries/AC_Fence/AC_Fence.cpp:705` (ev-b51041ad3f9b74b8); `libraries/AC_Fence/AC_Fence.cpp:908` (ev-00e3c1bf9f1384c4); `libraries/AC_Fence/AC_Fence.cpp:987` (ev-febb0ee6fba3499a); `libraries/AC_Fence/AC_Fence.cpp:1099` (ev-85ce02e841d2468b); `libraries/AC_Fence/AC_Fence.cpp:735` (ev-dfadbb3fe6b23e79) |
| C3_no_notification_on_change | keep | kept | Negative notification query returned no invalidation or notify call in writer windows or reader hooks. | `libraries/AP_AHRS/AP_AHRS.cpp:1771` (ev-662aeabc153dca29); `libraries/GCS_MAVLink/GCS_Common.cpp:5883` (ev-f9a8c7c299403abb); `libraries/GCS_MAVLink/GCS_Common.cpp:5601` (ev-1aba0adb5defd8e1); `Rover/commands.cpp:12` (ev-32d87bd0ebe86e5b); `Rover/commands.cpp:22` (ev-cf4ec1388ba3bfde); `ArduCopter/commands.cpp:34` (ev-9167ef8ced7719bb); `ArduSub/commands.cpp:42` (ev-52ef20c9c66a24e7) |
| C4_reader_not_cached | refute | refuted | Reader calls the live accessor and has no cached home field; the stale-cache subclaim is refuted. | `libraries/AC_Fence/AC_Fence.cpp:584` (ev-14344f4beeb6f678); `libraries/AC_Fence/AC_Fence.cpp:705` (ev-b51041ad3f9b74b8); `libraries/AC_Fence/AC_Fence.cpp:908` (ev-00e3c1bf9f1384c4); `libraries/AC_Fence/AC_Fence.cpp:987` (ev-febb0ee6fba3499a); `libraries/AC_Fence/AC_Fence.cpp:1099` (ev-85ce02e841d2468b); `libraries/AC_Fence/AC_Fence.cpp:735` (ev-dfadbb3fe6b23e79) |
| C5_oracle_compilable | keep | kept | Oracle mode 'home_boundary_breach' compiled into 4 deterministic rules. |  |

#### Evidence Chain

| record_id | direction | file:line | module | snippet |
|---|---|---|---|---|
| ev-f9a8c7c299403abb | command | `libraries/GCS_MAVLink/GCS_Common.cpp:5883` | GCS_MAVLink | `case MAV_CMD_DO_SET_HOME:` |
| ev-1aba0adb5defd8e1 | bridge | `libraries/GCS_MAVLink/GCS_Common.cpp:5601` | GCS_MAVLink | `if (!set_home(new_home_loc, true)) {` |
| ev-32d87bd0ebe86e5b | bridge | `Rover/commands.cpp:12` | Rover | `g2.smart_rtl.set_home(true);` |
| ev-cf4ec1388ba3bfde | bridge | `Rover/commands.cpp:22` | Rover | `if (!ahrs.set_home(loc, lock)) {` |
| ev-9167ef8ced7719bb | bridge | `ArduCopter/commands.cpp:34` | ArduCopter | `g2.smart_rtl.set_home(true);` |
| ev-52ef20c9c66a24e7 | bridge | `ArduSub/commands.cpp:42` | ArduSub | `return ahrs.set_home(loc, lock);` |
| ev-db36926bf076e439 | bridge | `ArduCopter/commands.cpp:49` | ArduCopter | `g2.smart_rtl.set_home(true);` |
| ev-480f9693a64a6719 | bridge | `Rover/commands.cpp:58` | Rover | `IGNORE_RETURN(ahrs.set_home(loc));` |
| ev-e9cc5f6c93a1ad36 | bridge | `Blimp/commands.cpp:61` | Blimp | `return ahrs.set_home(loc, lock);` |
| ev-ff9cf814edc51620 | bridge | `ArduCopter/commands.cpp:66` | ArduCopter | `return ahrs.set_home(loc, lock);` |
| ev-7793b81bba352862 | bridge | `libraries/AP_SmartRTL/examples/SmartRTL_test/SmartRTL_test.cpp:86` | AP_SmartRTL | `smart_rtl.set_home(true, Vector3p{0.0f, 0.0f, 0.0f});` |
| ev-38132c0a3d7965bd | bridge | `AntennaTracker/system.cpp:124` | AntennaTracker | `if (!ahrs.set_home(temp)) {` |
| ev-916b05cb54c9a389 | bridge | `Rover/AP_Arming_Rover.cpp:143` | Rover | `rover.g2.smart_rtl.set_home(true);` |
| ev-1b59edbdc01d7d08 | bridge | `ArduPlane/commands.cpp:145` | ArduPlane | `ret = AP::ahrs().set_home(loc);` |
| ev-7248d8ac7173658f | bridge | `ArduPlane/commands.cpp:164` | ArduPlane | `if (!AP::ahrs().set_home(loc, lock)) {` |
| ev-001015ab321b6b30 | bridge | `ArduPlane/AP_Arming_Plane.cpp:296` | ArduPlane | `if (plane.ahrs.set_home(plane.current_loc)) {` |
| ev-a64f7838e71ec8c4 | bridge | `AntennaTracker/GCS_MAVLink_Tracker.cpp:507` | AntennaTracker | `if (!tracker.set_home(tell_command, false)) {` |
| ev-2917d094684a0716 | bridge | `ArduPlane/GCS_MAVLink_Plane.cpp:539` | ArduPlane | `if (!ahrs.set_home(loc, _lock)) {` |
| ev-cc9aa45436f6d4ca | bridge | `ArduCopter/AP_Arming_Copter.cpp:745` | ArduCopter | `copter.g2.smart_rtl.set_home(copter.position_ok());` |
| ev-425fb3a0c0969660 | bridge | `Rover/mode_auto.cpp:1007` | Rover | `if (!rover.set_home(cmd.content.location, false)) {` |
| ev-281e1b01abe573c0 | bridge | `ArduPlane/commands_logic.cpp:1027` | ArduPlane | `if (!AP::ahrs().set_home(cmd.content.location)) {` |
| ev-8b343303f4e4f5fa | bridge | `ArduCopter/mode_auto.cpp:2089` | ArduCopter | `if (!copter.set_home(cmd.content.location, false)) {` |
| ev-02af67be52901bd6 | write | `libraries/AP_AHRS/AP_AHRS.cpp:1771` | AP_AHRS | `_home = tmp;` |
| ev-d995da4bb50ddda4 | bridge | `libraries/AC_Fence/AC_Fence.cpp:584` | AC_Fence | `if (!AP::ahrs().get_relative_position_NE_home(position)) {` |
| ev-2430d7d92273fc33 | bridge | `libraries/AC_Fence/AC_Fence.cpp:705` | AC_Fence | `UNUSED_RESULT(AP::ahrs().get_home().get_alt_m(Location::AltFrame::ABSOLUTE, home_alt));` |
| ev-4cb8f3062569c950 | bridge | `libraries/AC_Fence/AC_Fence.cpp:735` | AC_Fence | `UNUSED_RESULT(AP::ahrs().get_home().get_alt_m(Location::AltFrame::ABSOLUTE, home_alt));` |
| ev-de959fdce904acf0 | bridge | `libraries/AC_Fence/AC_Fence.cpp:908` | AC_Fence | `if (AP::ahrs().get_relative_position_NE_home(home)) {` |
| ev-519fa0933bff96f6 | bridge | `libraries/AC_Fence/AC_Fence.cpp:987` | AC_Fence | `AP::ahrs().get_relative_position_D_home(_curr_alt_d_m);` |
| ev-12aaa70ca99ff17d | bridge | `libraries/AC_Fence/AC_Fence.cpp:1099` | AC_Fence | `if (AP::ahrs().get_home().get_distance(loc) > _circle_radius_m) {` |
| ev-3c1fef12c2e7f628 | bridge | `libraries/AC_Fence/AC_Fence.cpp:1312` | AC_Fence | `if (AP::ahrs().get_home().get_vector_xy_from_origin_NE_cm(home_NE_cm) ) {` |
| ev-14344f4beeb6f678 | read | `libraries/AC_Fence/AC_Fence.cpp:584` | AC_Fence | `if (!AP::ahrs().get_relative_position_NE_home(position)) {` |
| ev-b51041ad3f9b74b8 | read | `libraries/AC_Fence/AC_Fence.cpp:705` | AC_Fence | `UNUSED_RESULT(AP::ahrs().get_home().get_alt_m(Location::AltFrame::ABSOLUTE, home_alt));` |
| ev-00e3c1bf9f1384c4 | read | `libraries/AC_Fence/AC_Fence.cpp:908` | AC_Fence | `if (AP::ahrs().get_relative_position_NE_home(home)) {` |
| ev-febb0ee6fba3499a | read | `libraries/AC_Fence/AC_Fence.cpp:987` | AC_Fence | `AP::ahrs().get_relative_position_D_home(_curr_alt_d_m);` |
| ev-85ce02e841d2468b | read | `libraries/AC_Fence/AC_Fence.cpp:1099` | AC_Fence | `if (AP::ahrs().get_home().get_distance(loc) > _circle_radius_m) {` |
| ev-dfadbb3fe6b23e79 | read | `libraries/AC_Fence/AC_Fence.cpp:735` | AC_Fence | `UNUSED_RESULT(AP::ahrs().get_home().get_alt_m(Location::AltFrame::ABSOLUTE, home_alt));` |
| ev-5753083bda767202 | read | `libraries/AC_Fence/AC_Fence.cpp:1312` | AC_Fence | `if (AP::ahrs().get_home().get_vector_xy_from_origin_NE_cm(home_NE_cm) ) {` |

#### Negative Queries (Notification Absence)

- `ev-662aeabc153dca29` `libraries/AP_AHRS/AP_AHRS.cpp:1771` result=`miss` patterns=`['invalidate', '(?<![A-Za-z0-9_])notify', 'home_changed', 'on_home_change', 'fence.*(update|recheck|notify|invalidate)']` scanned files=`['libraries/GCS_MAVLink/GCS_Common.cpp', 'Rover/commands.cpp', 'ArduCopter/commands.cpp', 'ArduSub/commands.cpp', 'Blimp/commands.cpp', 'libraries/AP_SmartRTL/examples/SmartRTL_test/SmartRTL_test.cpp', 'AntennaTracker/system.cpp', 'Rover/AP_Arming_Rover.cpp', 'ArduPlane/commands.cpp', 'ArduPlane/AP_Arming_Plane.cpp', 'AntennaTracker/GCS_MAVLink_Tracker.cpp', 'ArduPlane/GCS_MAVLink_Plane.cpp', 'ArduCopter/AP_Arming_Copter.cpp', 'Rover/mode_auto.cpp', 'ArduPlane/commands_logic.cpp', 'ArduCopter/mode_auto.cpp', 'libraries/AP_AHRS/AP_AHRS.cpp', 'libraries/AC_Fence/AC_Fence.cpp', 'libraries/AC_Fence/AC_Fence.h']`

#### Compiled Oracle Rules

| rule | expr | expected | description |
|---|---|---|---|
| R1_fence_breach_observed | `observed.breach_location == 'outside_new_home_inside_old_home'` | `outside_new_home_inside_old_home` | Fence logic reports the test point (inside old fence, outside new-home fence) as a breach after home relocation. |
| R2_fence_action_triggered | `observed.fence_action_triggered == True` | `True` | Configured fence action/failsafe was triggered. |
| R3_home_relocated | `observed.observed_new_home_distance_m <= 2.0` | `2.0` | Home was relocated to the commanded new position. |
| R4_test_point_outside_new_home | `observed.observed_test_point_distance_to_new_home_m >= 62.0` | `62.0` | Test point lies outside the new-home fence radius, proving the observed breach is caused by the home relocation. |

#### Oracle Evaluation

| rule | observed | expected | passed |
|---|---|---|---|
| R1_fence_breach_observed | outside_new_home_inside_old_home | outside_new_home_inside_old_home | True |
| R2_fence_action_triggered | True | True | True |
| R3_home_relocated | 0.0 | 2.0 | True |
| R4_test_point_outside_new_home | 142.53 | 62.0 | True |

#### Reproduction

- **Synthesized SITL script**: `eoeg/run/finding-91bc648cac6f1dd1/oracle_experiment.py`

```bash
PYTHONPATH=src .venv/bin/python -m eoeg.cli run-pipeline \
  --repo reference/ardupilot --no-human-evidence --sitl-mode real
```

#### SITL Log Excerpt

```text
 "observed_fence_home": "new_home", "observed_new_home_distance_m": 0.0, "observed_test_point_distance_to_new_home_m": 142.53, "observed_test_point_distance_to_old_home_m": 42.52, "reached_test_point": true, "set_home_ack": 0, "takeoff_alt_m": 9.233}, "scenario": {"deterministic": true, "geometry": {"dist_test_to_new_home_m": 150.0, "dist_test_to_old_home_m": 50.0, "new_home": [100.0, 0.0], "new_home_lat": -35.363261, "new_home_lon": 149.1663316, "old_home": [0.0, 0.0], "origin": {"lat": -35.363261, "lon": 149.16523}, "test_point": [-50.0, 0.0], "test_point_lat": -35.363261, "test_point_lon": 149.1646792}, "mode": "home_boundary_breach", "oracle_rules": [{"description": "Fence logic reports the test point (inside old fence, outside new-home fence) as a breach after home relocation.", "expr": "observed.breach_location == 'outside_new_home_inside_old_home'", "field": "breach_location", "id": "R1_fence_breach_observed", "op": "eq", "value": "outside_new_home_inside_old_home"}, {"description": "Configured fence action/failsafe was triggered.", "expr": "observed.fence_action_triggered == True", "field": "fence_action_triggered", "id": "R2_fence_action_triggered", "op": "eq", "value": tr
```
