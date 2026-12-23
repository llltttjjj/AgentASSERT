# ArduPilot 逻辑漏洞审计报告（EOEG-Agent 端到端运行结果）

## 1. 概览

- **审计对象**：`reference/ardupilot`（静态扫描覆盖约 3233 个源文件）。
- **Agent**：`AgentASSERT/src/eoeg`（LLM 主动挖掘 → 确定性静态审计 → 多方法验证 → 报告）。
- **本次运行**：`cmd_run_pipeline(repo="../reference/ardupilot", discover=True, sitl_mode="mock")`；LLM discover 使用真实网络模型 `deepseek-v4-pro`（`used_network=true`、`error=""`）。
- **耗时**：首轮全流程（含 3 次真实 LLM 调用 + 静态提取/SCG 构建 + 审计 + 验证 + 报告）约 **231.1 s**。
- **结论**：流水线产出 **1 条 finding**（`finding-91bc648cac6f1dd1`，状态 `finding_with_evidence`）；验证三态计数 **Verified=1、Refuted=0、Inconclusive=0**。即：**发现 1 个漏洞，1 个通过验证**（静态证据门控 + 确定性 oracle + mock SITL + 真实 SITL 全部通过）。
- **红线遵守**：LLM 只提案，确定性代码裁决；所有证据都绑定到真实 `file:line` 或 `record_id`；oracle 走封闭 op 白名单，不含 `eval`。

---

## 2. Agent 执行链路与 LLM 主动挖掘结果

### 2.1 链路

`提取静态证据 → 构建状态契约图(SCG) → LLM discover（knowledge / oracles / hypotheses）→ 叠加 overlay（若有）→ 审计 Evidence Orchestrator → Oracle 编译 → SITL 验证 → 报告`。

- 初始静态证据记录：**37** 条；SCG：**40 节点 / 37 边**；审计后证据库共 **39** 条（含 1 条 negative query 记录）。

### 2.2 LLM discover 产出（写入 `eoeg/discover/`）

| 类别 | 提案数 | 被接受 | 被拒绝 | 说明 |
|---|---|---|---|---|
| Knowledge states | 5 | 0 | 5 | `mission_current`、`rally_points`、`fence_points`、`guided_target`、`mount_target` 全部未通过源码确定性校验 |
| Hypothesis candidates | 3 | 3 | 0 | 全部绑定真实 `record_ids` |
| Oracles | 3 | 1（drafted） | 2 | 2 个因缺少参数 `fence_type` 被拒；1 个 `relative_altitude_floor_breach` 为 `drafted=true`，因 `use_drafted_oracles=false` 不参与裁决 |

- **被拒 knowledge 的示例理由**（确定性校验，来自 `eoeg/discover/knowledge.json`）：
  - `store symbol not found in source: MissionItemProtocol_Waypoints::update_items`
  - `load pattern matched no source line: \bAP_Mission::get_current_nav_cmd\b`
  - `store symbol not found in source: AP_Rally::set_rally_point`
  - `store symbol not found in source: AC_Fence::set_fence_location_with_alt`
- **3 条 LLM hypothesis（`eoeg/discover/candidates.jsonl`）**：
  1. `cand-9cd9a0c2977e6116` — “Unvalidated home relocation can bypass AC_Fence geofence”（`MAV_CMD_DO_SET_HOME → ahrs_home → AC_Fence`）
  2. `cand-c21b6e4a2f7ffd3c` — “Home altitude frame/absolute altitude mismatch causes incorrect altitude fence decisions”
  3. `cand-9a2680ca9bbdd7aa` — “Non-atomic home update creates TOCTOU inconsistency in AC_Fence reads”（该条作为 `planner_meta.llm_candidate` 附加到了最终 finding 上）
- 由于 3 条候选与确定性 SCH 的 `(command, state, reader_module)` 相同，流水线复用确定性 SCH 进行裁决；LLM 未新增被接受的 state/oracle，最终漏洞由确定性证据链驱动。

---

## 3. 验证结果（多方法）

| 方法 | 结果 |
|---|---|
| 静态证据充足性门控（5 条 clause） | C1 `kept`、C2 `kept`、C3 `kept`、C4 `refuted`、C5 `kept` → `finding_with_evidence` |
| Oracle 确定性编译（`home_boundary_breach`） | 编译出 4 条规则（封闭 op 白名单，无 `eval`） |
| mock SITL | 4/4 规则通过 → `Verified` |
| **真实 SITL**（`arducopter --model quad --speedup 2 --wipe --defaults Tools/autotest/default_params/copter.parm`，`tcp:127.0.0.1:5760`） | **4/4 规则通过 → `Verified`**（`diagnostics.sitl_mode = "sitl"`） |

### 3.1 观测数值对照（mock vs 真实 SITL）

| 观测字段 | mock | 真实 SITL |
|---|---|---|
| `breach_location` | `outside_new_home_inside_old_home` | `outside_new_home_inside_old_home` |
| `fence_action_triggered` | `true` | `true` |
| `observed_new_home_distance_m` | 0.4 | 0.0 |
| `observed_test_point_distance_to_new_home_m` | 150.0 | 142.53 |
| `observed_test_point_distance_to_old_home_m` | — | 42.52 |
| `mode_after_relocation` | — | 6（RTL） |
| `set_home_ack` | — | 0（ACCEPTED） |
| `takeoff_alt_m` | — | 9.233 |
| `armed` / `home_ready` / `reached_test_point` | — | `true` / `true` / `true` |

> 说明：mock 为确定性合成观测（固定值）；真实 SITL 为实测值，两者均满足全部 4 条规则。真实 SITL 需要**每次运行使用全新 SITL 实例**，复用已 armed/RTL 的实例会导致脚本超时（本次已复现该现象并规避）。

---

## 4. 已确认漏洞 V1：`MAV_CMD_DO_SET_HOME → ahrs_home → AC_Fence`

- **Finding ID**：`finding-91bc648cac6f1dd1`（SCH：`sch-2f7c82196078e8d8`）
- **Verdict**：`Verified`（mode = `home_boundary_breach`，deterministic = True）
- **摘要**：`MAV_CMD_DO_SET_HOME` 在武装/飞行状态下可改写 `ahrs_home`；`AC_Fence` 实时读取当前 home 作为围栏参考，变更路径没有对围栏做失效/重新校验通知，因此围栏圆心/边界随 MAVLink 可写的 home 移动——原本位于旧围栏内的载具会立刻被判越界并触发围栏动作（RTL/LAND）。

### 4.1 根因与代码位置

1. `libraries/GCS_MAVLink/GCS_Common.cpp:5883`：`case MAV_CMD_DO_SET_HOME:` 分发；`libraries/GCS_MAVLink/GCS_Common.cpp:5601`：`if (!set_home(new_home_loc, true)) {` —— 接受 MAVLink 传入的任意 home，未限制 armed/在飞状态。
2. 载具实现转发：`ArduCopter/commands.cpp:66`（`return ahrs.set_home(loc, lock);`），以及 `ArduCopter/commands.cpp:34`、`ArduCopter/commands.cpp:49`、`Rover/commands.cpp:22`、`Rover/commands.cpp:58`、`ArduSub/commands.cpp:42`、`Blimp/commands.cpp:61`、`ArduPlane/commands.cpp:145/164`、`ArduPlane/GCS_MAVLink_Plane.cpp:539` 等。
3. 写入 sink：`libraries/AP_AHRS/AP_AHRS.cpp:1771`：`_home = tmp;`。
4. 读取方 `AC_Fence` 实时消费 home：`libraries/AC_Fence/AC_Fence.cpp:584`、`:705`、`:735`、`:908`、`:987`、`:1099`、`:1312`；例如：
   - `AC_Fence.cpp:908`：`if (AP::ahrs().get_relative_position_NE_home(home)) {`
   - `AC_Fence.cpp:1099`：`if (AP::ahrs().get_home().get_distance(loc) > _circle_radius_m) {`
5. **负向查询（C3）**：记录 `ev-662aeabc153dca29`（锚点 `libraries/AP_AHRS/AP_AHRS.cpp:1771`），`result=miss`；在 19 个写入/读取路径文件中未发现针对 `AC_Fence` 的 `invalidate` / `notify` / `home_changed` 调用。
6. **C4 被 refute**：`AC_Fence` 读取的是实时 accessor（无缓存 home 字段），因此“陈旧缓存读取”子断言不成立；真正成立的问题是“home 变更后围栏参考随之变化且无重新校验/通知”。

### 4.2 触发步骤（真实 SITL 实测）

1. **参数**：`FENCE_TYPE=6`、`FENCE_ACTION=1`（RTL_AND_LAND）、`FENCE_RADIUS=60` m、`FENCE_ENABLE=1`。
2. 等待 home/EKF 就绪；切 `GUIDED`；解锁；起飞至 30 m（脚本在相对高度约 9.23 m 后进入下一步）。
3. 发送位置目标，飞到测试点 `[-50, 0]` m（旧 home 以西 50 m，坐标 `-35.363261, 149.1646792`）——该点在旧 60 m 圆形围栏内，合法。
4. 在**武装在飞**状态下发送 `MAV_CMD_DO_SET_HOME`（`frame=6 GLOBAL_RELATIVE_ALT_INT`，`param1..4=0` 表示使用给定 lat/lon/alt），目标 `(-35.363261, 149.1663316)`，即旧 home 以东 100 m。
5. 观测 `HOME_POSITION`、`HEARTBEAT`、`STATUSTEXT`、`GLOBAL_POSITION_INT`。

### 4.3 规则与判定（真实 SITL）

| 规则 | 表达式 | 观测值 | 通过 |
|---|---|---|---|
| R1_fence_breach_observed | `observed.breach_location == 'outside_new_home_inside_old_home'` | `outside_new_home_inside_old_home` | ✅ |
| R2_fence_action_triggered | `observed.fence_action_triggered == True` | `True` | ✅ |
| R3_home_relocated | `observed.observed_new_home_distance_m <= 2.0` | `0.0` | ✅ |
| R4_test_point_outside_new_home | `observed.observed_test_point_distance_to_new_home_m >= 62.0` | `142.53` | ✅ |

- 实测：`set_home_ack=0`；`observed_fence_home="new_home"`；测试点到新 home 142.53 m（> 60 m），到旧 home 42.52 m（≤ 60 m）；`breach_location="outside_new_home_inside_old_home"`；`fence_breach=true`；`fence_action_triggered=true`；`mode_after_relocation=6`（RTL）。

### 4.4 影响

- **围栏参考原点可被 MAVLink 任意移动**：攻击者/异常 GCS 可让当前载具立刻落在新围栏外，强制触发 RTL/LAND；也可把围栏边界整体平移以掩盖真实越界。
- **返航点被改写**：`DO_SET_HOME` 同时改变 RTL 的 home，触发 RTL 后载具飞向 MAVLink 指定的新 home，而非操作员原定返航点。
- **组合绕过**：`AC_Fence.cpp:1099` 的目标点检查以当前 home 为准，无法阻止“先飞入旧围栏内，再重定位 home”的组合。

### 4.5 修复建议

- 默认拒绝 armed/飞行状态下的 home 重定位（或要求显式本地授权/参数使能）。
- 在 `AP_AHRS::set_home` 变更路径通知 `AC_Fence` 重新校验（包括备份围栏/目标点检查）；或将“操作员围栏原点”与可变 RTL home 解耦。
- 对 `MAV_CMD_DO_SET_HOME` 增加来源白名单/速率限制并记录审计日志。

---

## 5. 本次运行中发现并修复的回归（通知模式误命中）

- **现象**：修复前首次全流程（含 discover）运行时，finding 退化为 `evidence_gap`、`Verified=0`、`Inconclusive=1`。
- **根因**：上一轮 `static_scan` 扩展了“GCS handler 之外的 `set_home` 直接调用站点” bridge 扫描，使 `Rover/AP_Arming_Rover.cpp:143`（`rover.g2.smart_rtl.set_home(true);`）进入 write_path；负向查询在 ±8 行窗口内用旧模式 `notify` 误命中同文件 `:138` 的 `AP_Notify::events.arming_failed = true;`（`AP_Notify` 是 LED/蜂鸣通知总线，与 `AC_Fence` 无关），导致 C3 被 downgrade → `evidence_gap` → `Inconclusive`。
- **修复**：将默认 `notify` 模式收紧为 `(?<![A-Za-z0-9_])notify`（只匹配标识符起始处的 notify，不再匹配 `AP_Notify` 这类标识符片段），同步 `src/eoeg/knowledge.py`、`src/eoeg/config.py`、`eoeg/config.yaml`、`src/eoeg/default_config.yaml`；新增回归测试 `tests/eoeg/test_audit_refiner.py::test_notification_scan_ignores_ap_notify_bus`。
- **修复后**：审计恢复 `finding_with_evidence`（C3 `kept`），mock 与真实 SITL 均为 `Verified=1`；`pytest tests/eoeg -q` → **48 passed, 1 skipped**。
- 另：`src/eoeg/report.py` 的复现命令改为按 verdict 的 `diagnostics.sitl_mode` 输出 `--sitl-mode real/mock`（本次真实 SITL 判定输出 `--sitl-mode real`）。

---

## 6. 历史人工补充 PoC（非本次 agent 流水线产出）

`eoeg/pocs/` 下保留了此前人工补充的两个 SITL PoC：

- `poc_estop.py` / `observation_estop.json`：`MAV_CMD_DO_AUX_FUNCTION` 触发 `MOTOR_ESTOP`，飞行中切断动力。
- `poc_fence_manual_recovery.py` / `observation_fence_manual_recovery.json`：反复 `SET_MODE` 重置 fence manual-recovery 10 秒窗口。

它们**不在本次 agent 流水线的 1 条 finding 集合内**；本报告第 4 节为本次流水线唯一 `Verified` 的漏洞。

---

## 7. 交付物

| 路径 | 内容 |
|---|---|
| `AgentASSERT/eoeg/report_zh.md` | 本中文报告 |
| `AgentASSERT/eoeg/report.md` | Agent 英文自动报告（Verified 详情、证据链、规则、真实 SITL 日志） |
| `AgentASSERT/eoeg/audit.jsonl` | 审计 finding（1 条，状态 `finding_with_evidence`） |
| `AgentASSERT/eoeg/verdicts.jsonl` | 验证判定（`Verified=1`，真实 SITL） |
| `AgentASSERT/eoeg/evidence_store.sqlite` / `eoeg/scg.sqlite` | 证据库 / 状态契约图 |
| `AgentASSERT/eoeg/discover/knowledge.json` / `oracles.json` / `candidates.jsonl` | LLM 发现产物（含 accepted/rejected） |
| `AgentASSERT/eoeg/run/finding-91bc648cac6f1dd1/oracle_experiment.py` | 合成 SITL 触发脚本（mock/real 共用） |
| `AgentASSERT/eoeg/run/finding-91bc648cac6f1dd1/oracle_observation.json` | 真实 SITL 观测 |

---

## 8. 复现

全流程（mock，含 LLM 发现）：

```bash
cd /home/trix/Desktop/drone-audit-agent-82C0/AgentASSERT
PYTHONPATH=src .venv/bin/python -m eoeg run-pipeline \
  --repo ../reference/ardupilot --no-human-evidence --sitl-mode mock --discover
```

真实 SITL（每次使用全新 SITL 实例）：

```bash
# 1) 启动全新 SITL
cd /home/trix/Desktop/drone-audit-agent-82C0/reference/ardupilot
./build/sitl/bin/arducopter --model quad --speedup 2 --wipe \
  --defaults Tools/autotest/default_params/copter.parm

# 2) 用真实 SITL 重新验证现有 audit 并重生成报告
cd /home/trix/Desktop/drone-audit-agent-82C0/AgentASSERT
PYTHONPATH=src .venv/bin/python -m eoeg verify --audit eoeg/audit.jsonl \
  --verdicts eoeg/verdicts.jsonl --work-dir eoeg/run --sitl-mode real \
  --repo ../reference/ardupilot
PYTHONPATH=src .venv/bin/python -m eoeg report --audit eoeg/audit.jsonl \
  --verdicts eoeg/verdicts.jsonl --evidence eoeg/evidence_store.sqlite \
  --out eoeg/report.md --repo ../reference/ardupilot
```

---

## 9. 限制与说明

- 所有验证均在本地 SITL 中完成，未做实机测试；文件行号基于 `reference/ardupilot` 当前源码。
- 该漏洞的触发依赖飞控当前默认权限允许 armed 状态下的 `MAV_CMD_DO_SET_HOME`；若部署方另行禁用该行为，则需按 4.5 的策略评估。
- 真实 SITL 模式需要预先启动的 ArduPilot SITL 端点；复用已被前一次实验改变状态（armed/RTL）的实例会导致实验脚本超时并返回 `Inconclusive`，这属于基础设施问题，按设计不会误判漏洞。
