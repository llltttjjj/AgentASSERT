# ArduPilot Copter 固件逻辑漏洞审计报告（SITL 实测）

## 1. 概览

- **审计对象**：`reference/ardupilot`（ArduCopter，源码版本 `7ba0cb78ef`）。
- **构建与运行**：`./waf configure --board sitl` + `./waf copter -j8`；SITL 启动参数为 `--model quad --speedup 2 --wipe --defaults Tools/autotest/default_params/copter.parm`，GCS 连接 `tcp:127.0.0.1:5760`。
- **结论**：共交付 **3 个在 SITL 中完整复现（触发流程 + 可观测后果）的逻辑漏洞**，均已保留可直接运行的 PoC 脚本与原始观测 JSON。
- **分级说明**：优先级按“对飞行安全的直接影响”排序；V1 同时由 EOEG 自动流水线完成 `Verified` 判定并生成 `eoeg/report.md`，V2/V3 为基于同一份源码与 SITL 环境补充完成的确定性 PoC（全部写入观测文件）。

| 优先级 | ID | MAVLink/入口 | 根因摘要 | 直接后果 | SITL 判定 | 证据文件 |
|---|---|---|---|---|---|---|
| P0 | V2 | `MAV_CMD_DO_AUX_FUNCTION` (218) | MAVLink 可设置 `AUX_FUNC::MOTOR_ESTOP`，无 armed/来源限制 | 飞行中四路电机输出瞬间归零，坠机 | 通过（`success=true`） | `pocs/observation_estop.json` |
| P1 | V1 | `MAV_CMD_DO_SET_HOME` (179) | 武装状态下可任意重定位 home，圆形围栏圆心随 home 移动 | 原有围栏保护失效/误触发 RTL，RTL 目标点被改到攻击者指定位置 | EOEG `Verified`（4/4 规则通过） | `pocs/observation_home_relocation.json` |
| P2 | V3 | `SET_MODE`（GUIDED↔BRAKE 交替） | 每次模式切换都重置 10 秒 fence manual-recovery 窗口 | 反复切换模式可无限期压制备用围栏的自动 RTL/LAND 响应 | 通过（`success=true`） | `pocs/observation_fence_manual_recovery.json` |

> 说明：所有测试均在本机 SITL 中执行，未对实机或固件二进制做修改；文件行号基于上述 `reference/ardupilot` 源码。

---

## 2. 漏洞 V1：`MAV_CMD_DO_SET_HOME` 在武装状态下移动围栏圆心并改变 RTL 目标

### 2.1 根因与代码位置

1. `libraries/GCS_MAVLink/GCS_Common.cpp:5584-5605` `handle_command_do_set_home()`：**未检查载具是否已解锁/在飞**，直接接受 MAVLink 传入的任意经纬度，并调用 `set_home(new_home_loc, true)`（`GCS_Common.cpp:5601`）。
2. `ArduCopter/commands.cpp:58-66` `Copter::set_home()` → `libraries/AP_AHRS/AP_AHRS.cpp:1746-1771` `AP_AHRS::set_home()`：写 `_home = tmp`（`AP_AHRS.cpp:1771`），仅发送 `HOME`/`ORIGIN` 消息给 GCS，**没有任何围栏重新校验、失效通知或对已解锁状态下的写保护**。
3. `libraries/AC_Fence/AC_Fence.cpp:900-935` `check_fence_circle()`：每次检查都通过 `AP::ahrs().get_relative_position_NE_home(home)`（`:908`）读取**当前** home 作为圆心；当 `_home_distance_m >= _circle_radius_m` 时记录/返回 breach（`:924-933`）。
4. `ArduCopter/fence.cpp:76-80`：`FENCE_ACTION=RTL_AND_LAND` 时由围栏触发 `set_mode(Mode::Number::RTL, ModeReason::FENCE_BREACHED)`；而 RTL 又使用被篡改后的 home 作为返航点。
5. `libraries/AC_Fence/AC_Fence.cpp:1099` 的 `check_location_within_fence()` 同样按当前 home 判断目标点：GUIDED 不能直接下发旧围栏外的目标点，但**先飞到旧围栏内、再重定位 home** 即可绕过该检查。

### 2.2 SITL 触发流程（EOEG 合成脚本 `pocs/poc_home_relocation.py`）

1. 设置 `FENCE_TYPE=6`、`FENCE_ACTION=1`、`FENCE_RADIUS=60`、`FENCE_ENABLE=1`；等待 home/EKF 就绪。
2. 进入 `GUIDED`，解锁并起飞至 30 m。
3. 发送位置目标，飞到旧 home 围栏内、距旧 home 50 m 的测试点 `[-50, 0]`（旧围栏半径 60 m，因此该点合法且位于围栏内）。
4. 在**武装在飞**状态下发送 `MAV_CMD_DO_SET_HOME`，把 home 改到 `[100, 0]`（旧 home 以东 100 m）。
5. 观察 `HOME_POSITION`、`HEARTBEAT`、`STATUSTEXT` 与 `GLOBAL_POSITION_INT`。

### 2.3 实测结果（真实 SITL，非 mock）

- `set_home_ack = 0`，`observed_fence_home = "new_home"`，`observed_new_home_distance_m = 0.0`。
- 测试点到新 home 距离 `142.94 m`（> 60 m），到旧 home 距离 `42.94 m`（≤ 60 m）。
- 围栏判定 `breach_location = "outside_new_home_inside_old_home"`，`fence_breach = true`，`fence_action_triggered = true`，`mode_after_relocation = 6`（RTL）。
- EOEG 4 条确定性规则 R1–R4 全部通过，`verdict=Verified`；完整记录见 `eoeg/verdicts.jsonl`、`eoeg/report.md` 与 `pocs/observation_home_relocation.json`。

### 2.4 影响

- **围栏保护原点可被任意移动**：攻击者/异常 GCS 可以重定位 home 使当前载具立刻落在新围栏外，触发强制 RTL；也可把 home 移到载具当前位置附近，使原有围栏边界整体平移，掩盖真实越界。
- **返航点被劫持**：`DO_SET_HOME` 同时改变 RTL 的 home，触发 RTL 后载具会飞向 MAVLink 指定的新 home，而非操作员原定返航点，可导致载具被引向错误位置。
- **绕过目标点检查**：GUIDED 的目标点检查（`AC_Fence.cpp:1099`）本身以当前 home 为准，无法阻止“先进入旧围栏内再改 home”这一组合。

### 2.5 修复建议

- 在 `handle_command_do_set_home`/`Copter::set_home` 中增加 armed/飞行状态策略：默认拒绝解锁状态下的 home 重定位，或要求显式参数/本地开关授权。
- home 变更时强制触发 `fence` 重新校验（包括备份围栏与目标点检查），并在 `AP_AHRS::set_home` 变更路径中通知 `AC_Fence`。
- 将“操作员地理围栏原点”与可变 RTL home 解耦，避免围栏边界跟随 MAVLink 可写的 home 任意移动。

---

## 3. 漏洞 V2：飞行中通过 MAVLink `DO_AUX_FUNCTION` 触发 `MOTOR_ESTOP` 导致坠机

### 3.1 根因与代码位置

1. `libraries/GCS_MAVLink/GCS_Common.cpp:5806-5807`：`MAV_CMD_DO_AUX_FUNCTION` 分发到 `handle_command_do_aux_function(packet)`。
2. `libraries/GCS_MAVLink/GCS_Common.cpp:3218-3230`：只校验 `param2 > 2` 等参数范围；`aux_func = param1` 后直接调用 `run_aux_function(aux_func, param2, Source::MAVLINK)`（`:3230`）——**没有检查 `Source::MAVLINK` 是否允许触发该危险功能，也没有检查载具是否 armed/在飞**。
3. `libraries/RC_Channel/RC_Channel.cpp:1459-1472` `run_aux_function()` 及 `:1504` `do_aux_function()`：通用执行路径未对来源做额外拦截；`AUX_FUNC::MOTOR_ESTOP = 31`（`libraries/RC_Channel/RC_Channel.h:183`）。
4. `libraries/RC_Channel/RC_Channel.cpp:1675-1689`：`MOTOR_ESTOP` 分支在 `HIGH` 时调用 `SRV_Channels::set_emergency_stop(true)`（`:1685` 附近）。
5. `libraries/SRV_Channel/SRV_Channels.cpp:572-583` `SRV_Channels::set_emergency_stop()`：仅置位 `emergency_stop` 标志并写日志；下游混控立即将电机输出切为 0，不要求本地 RC 触发、不要求已落地。

### 3.2 SITL 触发流程（`pocs/poc_estop.py`）

1. 启动全新 SITL，等待 home/EKF 稳定；进入 `GUIDED` 模式。
2. 循环解锁（`arducopter_arm()`，最长 60 s）。
3. 解锁后起飞并等待高度 `alt_before_estop_m >= 8.0 m`（实测 `8.001 m`）。
4. 通过 MAVLink 发送 `COMMAND_LONG`：`command=218`（`MAV_CMD_DO_AUX_FUNCTION`），`param1=31`（`MOTOR_ESTOP`），`param2=2`（HIGH）。
5. 采集 `COMMAND_ACK`、`SERVO_OUTPUT_RAW`、`STATUSTEXT` 与解锁状态。

### 3.3 实测结果（`pocs/observation_estop.json`）

- `aux_estop_ack.result = 0`（ACCEPTED）。
- 解锁且在 8 m 空中时电机 PWM：`servo1..4 = 1635/1634/1635/1634`，平均 `1634.5` → 命令后全部降到 `1000`，平均 `1000.0`，`motors_stopped_while_armed = true`。
- `STATUSTEXT` 记录：`Potential Thrust Loss (3)` → `SIM Hit ground at 12.23039 m/s` → `Disarming motors`（电机停转后从约 8 m 高度坠落，落地冲击后被 disarm）。
- `success = true`。

### 3.4 影响

- 任意能够向飞控发送 MAVLink 命令的对端（地面站、伴随计算机、链路注入者）无需 RC 发射机、无需本地开关，即可在飞行中**直接切断全部动力**，造成坠机。
- `Source::MAVLINK` 与 RC/本地安全开关同等权限，且 `DO_AUX_FUNCTION` 还覆盖其他危险辅助功能（如 `ARM_EMERGENCY_STOP=165` 等），属于可被远程触发的安全关键状态变更。

### 3.5 修复建议

- 对 `MOTOR_ESTOP`（以及 `ARM_EMERGENCY_STOP`、`KILL_IMU*`、`GPS_DISABLE`、飞行终止等高危 AUX 功能）禁止从 `MAVLINK` 来源执行；仅允许本地 RC/物理开关或经显式安全授权（签名/参数使能）触发。
- 在 `run_aux_function`/`do_aux_function` 层增加“来源 + armed/飞行 + 功能危险等级”的统一策略判断；飞行中拒绝非本地 E-Stop，要求先落地或满足明确授权条件。
- 对 `MAV_CMD_DO_AUX_FUNCTION` 做来源白名单与速率限制，并在飞控日志中记录触发来源。

---


## 4. 漏洞 V3：反复 MAVLink 模式切换重置 fence manual-recovery 窗口，持续压制备用围栏 RTL

### 4.1 根因与代码位置

1. `ArduCopter/mode.cpp:438-444`：任何被接受的飞行模式切换，只要围栏 action 不是仅报告模式，就会无条件调用 `fence.manual_recovery_start()`；代码注释明确认为自动模式切换是“harmless”，**没有限定 `ModeReason` 必须是本地 RC/手动来源**，因此 `SET_MODE`（GCS 命令）也算“manual recovery”。
2. `libraries/AC_Fence/AC_Fence.cpp:1245-1261` `manual_recovery_start()`：当围栏已 breach 且 armed 时，把 `_manual_recovery_start_ms = AP_HAL::millis()`，即**每次模式切换都重新开始计时**。
3. `libraries/AC_Fence/AC_Fence.cpp:37`：`AC_FENCE_MANUAL_RECOVERY_TIME_MIN = 10000`（10 秒）。
4. `libraries/AC_Fence/AC_Fence.cpp:1053-1065` `check_fence_circle()`：在 10 秒窗口内，新 breach 会被记录到 `_manual_recovery_breaches` 并通过 `return 0` 压制（不对 Copter 触发动作）；只有窗口过期后才释放 held breach 并复位。
5. `libraries/AC_Fence/AC_Fence.cpp:927-933`：主围栏 breach 后，以“当前 home 距离 + 20 m”重建备份圆形围栏（`:932`；`AC_FENCE_CIRCLE_RADIUS_BACKUP_DISTANCE=20.0`，`:43`）；`ArduCopter/fence.cpp:76-80` 在 breach 释放后执行 RTL/LAND。

### 4.2 SITL 触发流程（`pocs/poc_fence_manual_recovery.py`）

1. 新 SITL：`FENCE_TYPE=6`、`FENCE_ACTION=1`、`FENCE_RADIUS=60`、`FENCE_ENABLE=1`；等待 home 就绪。
2. `GUIDED` 起飞，飞到 `TARGET_M=50 m`（实测到达约 44 m），随后在武装状态下把 `FENCE_RADIUS` 参数改为 `40 m`，立刻制造初始圆形围栏 breach；观察 `RTL(6)`。
3. 切回 `GUIDED` 进入 manual recovery；随后在 armed 状态发送 `DO_SET_HOME`，把 home 向南移动 40 m，使载具到新 home 的距离超过备份围栏半径（约 `44+20 = 64 m`），`backup_crossed` 记录成立。
4. 以约 1.2 s 间隔在 `GUIDED(4)` 与 `BRAKE(17)` 间反复发送 `SET_MODE`（共 24 次），持续 30 s 模拟控制；期间不发送任何 RC。
5. 停止模式切换，等待并观察是否释放 held breach 并触发 RTL/LAND。

### 4.3 实测结果（`pocs/observation_fence_manual_recovery.json`）

- `initial_breach`：`RTL(6)` 已观测到。
- `backup_breach`：`backup_crossed = true`，home relocation ack 为 0，距离满足 backup 条件。
- 压制阶段：模式切换 24 次，最大重置间隔约 `3.5 s`（模拟时间）< 10 s 窗口；模拟供给时长约 `59.3 s`；期间**没有**出现非预期的 RTL/LAND 自动切换。
- 释放阶段：停止切换后约 `4.13 s`（墙钟）/约 `8.3 s`（模拟时间），模式切到 `RTL(6)`；`success = true`，并记录 `reset_interval_below_window` 与 `no_uncommanded_action_during_spam`。

### 4.4 影响

- `manual_recovery_start()` 的 10 秒宽限设计本意是给**飞行员手动改模式/接管**留出恢复窗口，但 `ModeReason::GCS_COMMAND` 等 MAVLink 模式切换同样会重置计时器。
- 攻击者或失控的伴随程序只需以小于 10 秒的间隔反复切换 `GUIDED↔BRAKE`，即可让已突破主围栏并突破备份围栏的载具**无限期不执行 RTL/LAND**；在 PoC 中载具在围栏外持续 59.3 s 模拟时间未触发自动返航/降落，直到停止切换才恢复。这可被用于延迟或规避围栏失效保护（fence failsafe），延长载具在保护区外/异常位置的滞留时间。

### 4.5 修复建议

- 仅在来源为本地 RC/手动模式切换（例如 `ModeReason::RC_TRIM`/`RADIO_FAILSAFE` 之外的明确 pilot 来源）时启动 `manual_recovery_start()`；**显式排除 `ModeReason::GCS_COMMAND` 及自动模式切换**。
- 已处于 manual recovery 时，重复模式切换不得无界重置 `_manual_recovery_start_ms`；应只启动一次或限制累计恢复时间/最大重置次数。
- 备份围栏 breach 应具备最高优先级，不能被普通 MAVLink 模式切换压制；或在模式切换速率异常时直接执行 fence action。

---

## 5. EOEG 验证记录与限制

- **自动流水线（真实 SITL 运行 5）**：`/tmp/eoeg_real_run5/finding-91bc648cac6f1dd1`；EOEG `verdicts.jsonl` 已更新为真实 SITL 结果（`verdict=Verified`，`mode=home_boundary_breach`），`eoeg/report.md` 已由该 verdict 重新生成；观测值：`observed_new_home_distance_m=0.0`、`observed_test_point_distance_to_new_home_m=142.94`、`observed_test_point_distance_to_old_home_m=42.94`、`mode_after_relocation=6`、`set_home_ack=0`。
- **V2/V3**：在相同源码构建的 SITL 上用独立 pymavlink PoC 复现，输出分别为 `pocs/observation_estop.json`、`pocs/observation_fence_manual_recovery.json`；两者 `success=true`。
- **限制**：以上均在 SITL 环境验证，未做实机测试；V3 需要先建立 breach（PoC 通过改 `FENCE_RADIUS` 与 `DO_SET_HOME` 构造），其核心缺陷是“MAVLink 模式切换可无限重置恢复窗口”，不等同于声称所有飞控参数下都会自动越界；V1 的触发依赖允许武装状态下 `DO_SET_HOME` 的默认权限。

## 6. 交付物与复现

| 路径 | 内容 |
|---|---|
| `AgentASSERT/eoeg/report_zh.md` | 本中文报告 |
| `AgentASSERT/eoeg/report.md` | EOEG 生成的英文验证报告（含 R1–R4 规则与 SITL 日志） |
| `AgentASSERT/eoeg/verdicts.jsonl` | 真实 SITL 的 EOEG verdict（V1） |
| `AgentASSERT/eoeg/pocs/poc_home_relocation.py` | V1 合成 SITL PoC |
| `AgentASSERT/eoeg/pocs/observation_home_relocation.json` | V1 原始观测 |
| `AgentASSERT/eoeg/pocs/poc_estop.py` | V2 PoC |
| `AgentASSERT/eoeg/pocs/observation_estop.json` | V2 原始观测 |
| `AgentASSERT/eoeg/pocs/poc_fence_manual_recovery.py` | V3 PoC |
| `AgentASSERT/eoeg/pocs/observation_fence_manual_recovery.json` | V3 原始观测 |

复现方式（注意：`waf` 只位于 `reference/ardupilot/` 目录，仓库根目录和 `AgentASSERT/` 下没有 `waf`，因此不要在 `AgentASSERT/` 里直接执行 `./waf`）：

1. 进入 ArduPilot 源码目录并构建 SITL：

```bash
cd /home/trix/Desktop/drone-audit-agent-82C0/reference/ardupilot
./waf --version          # 应输出 waf 2.0.x；若不可执行可改用 python3 ./waf
./waf configure --board sitl
./waf copter -j8
```

如果当前终端位于 `AgentASSERT/`，等价路径是 `cd ../reference/ardupilot`，不是 `cd reference/ardupilot`。

2. 启动一个全新 SITL：

```bash
mkdir -p /tmp/ap_run && cd /tmp/ap_run
/home/trix/Desktop/drone-audit-agent-82C0/reference/ardupilot/build/sitl/bin/arducopter \
  --model quad --speedup 2 --wipe \
  --defaults /home/trix/Desktop/drone-audit-agent-82C0/reference/ardupilot/Tools/autotest/default_params/copter.parm
```

3. 使用 `AgentASSERT/.venv` 中的 Python 运行对应 `pocs/poc_*.py`（脚本通过 `tcp:127.0.0.1:5760` 连接 SITL，结果写到 `/tmp` 或通过 `--out` 指定）：

```bash
cd /home/trix/Desktop/drone-audit-agent-82C0/AgentASSERT
.venv/bin/python eoeg/pocs/poc_estop.py --connection tcp:127.0.0.1:5760 --out /tmp/poc_estop.json
# 另两个 PoC：
# .venv/bin/python eoeg/pocs/poc_home_relocation.py --connection tcp:127.0.0.1:5760 --out /tmp/poc_home_relocation.json
# .venv/bin/python eoeg/pocs/poc_fence_manual_recovery.py --connection tcp:127.0.0.1:5760 --out /tmp/poc_fence_manual_recovery.json
```

