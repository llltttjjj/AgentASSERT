"""Tests for LLM-assisted discovery with deterministic validation gates."""

from __future__ import annotations

import json
from pathlib import Path

from eoeg import knowledge
from eoeg.discover import (
    discover_hypotheses,
    discover_knowledge,
    discover_oracles,
    parse_json_payload,
    validate_knowledge_candidate,
)
from eoeg.llm import BaseLLM, LLMResponse
from eoeg.oracle_compiler import compile_oracle, evaluate_compiled, oracle_compilable
from eoeg.sources import SourceIndex
from eoeg.pipeline import (
    _store_records,
    cmd_audit,
    cmd_build_scg,
    cmd_discover,
    cmd_run_pipeline,
)
from eoeg.planner import plan_from_scg
from eoeg.static_scan import extract_source_evidence
from eoeg.store import SCG


class StubLLM(BaseLLM):
    """Deterministic test double that returns canned JSON per task."""

    def __init__(self, responses: dict[str, object]):
        super().__init__({})
        self.responses = responses

    def generate(self, task: str, payload: dict) -> LLMResponse:
        return LLMResponse(
            text=json.dumps(self.responses.get(task, {})),
            tier="stub",
            model="stub-llm",
            used_network=False,
        )


MOTOR_STATE_CANDIDATE = {
    "state": "motor_output",
    "display_name": "Motor/servo output PWM",
    "store_symbols": ["SRV_Channels::set_output_pwm"],
    "store_fields": ["_output_pwm"],
    "load_patterns": [r"get_output_pwm\("],
    "cache_field_regex": "",
    "usage_tokens": ["get_output_pwm", "_output_pwm"],
    "commands": ["MAV_CMD_DO_AUX_FUNCTION"],
    "reader_modules": ["AC_Fence"],
    "handler_hint": "handle_command_do_aux_function",
}

SRV_SOURCE = """\
#include "SRV_Channel.h"

void SRV_Channels::set_output_pwm(uint8_t chan, uint16_t pwm)
{
    _output_pwm[chan] = pwm;
}

uint16_t SRV_Channels::get_output_pwm(uint8_t chan) const
{
    return _output_pwm[chan];
}
"""

GCS_EXTRA = """\

MAV_RESULT GCS_MAVLINK::handle_command_do_aux_function(const mavlink_command_long_t &packet)
{
    switch (packet.command) {
    case MAV_CMD_DO_AUX_FUNCTION:
        SRV_Channels::set_output_pwm(0, 1500);
        return MAV_RESULT_ACCEPTED;
    }
    return MAV_RESULT_UNSUPPORTED;
}
"""

FENCE_EXTRA = """\

// motor output reader path
uint16_t AC_Fence::output_pwm_probe()
{
    return SRV_Channels::get_output_pwm(0);
}
"""


def _extend_repo(repo: Path) -> Path:
    srv = repo / "libraries" / "SRV_Channel" / "SRV_Channel.cpp"
    srv.parent.mkdir(parents=True, exist_ok=True)
    srv.write_text(SRV_SOURCE, encoding="utf-8")
    gcs = repo / "libraries" / "GCS_MAVLink" / "GCS_Common.cpp"
    gcs.write_text(gcs.read_text(encoding="utf-8") + GCS_EXTRA, encoding="utf-8")
    fence = repo / "libraries" / "AC_Fence" / "AC_Fence.cpp"
    fence.write_text(fence.read_text(encoding="utf-8") + FENCE_EXTRA, encoding="utf-8")
    return repo


def test_parse_json_payload_handles_fences_and_noise():
    assert parse_json_payload('```json\n{"states": []}\n```') == {"states": []}
    assert parse_json_payload('prefix {"a": 1} suffix') == {"a": 1}
    assert parse_json_payload("not json") == {}


def test_fake_llm_discovery_returns_empty_without_network(mini_repo, base_cfg):
    report = discover_knowledge(mini_repo, base_cfg)
    assert report["accepted"] == []
    assert report["rejected"] == []
    assert report["overlay"] == {
        "states": {}, "commands": {}, "reader_module_files": {},
    }
    assert report["llm"]["used_network"] is False


def test_discover_knowledge_accepts_source_grounded_candidate(mini_repo, base_cfg):
    repo = _extend_repo(mini_repo)
    llm = StubLLM({"discover_knowledge": {"states": [MOTOR_STATE_CANDIDATE]}})
    report = discover_knowledge(repo, base_cfg, llm=llm)
    assert [a["state"] for a in report["accepted"]] == ["motor_output"]
    assert report["rejected"] == []
    accepted = report["accepted"][0]
    assert accepted["evidence"]["store_symbol_hits"]
    assert accepted["evidence"]["load_hits"]
    assert accepted["evidence"]["command_hits"]
    overlay = report["overlay"]
    assert overlay["commands"]["MAV_CMD_DO_AUX_FUNCTION"]["state"] == "motor_output"
    assert overlay["reader_module_files"]["AC_Fence"]
    assert overlay["states"]["motor_output"]["discovered"] is True


def test_discover_knowledge_rejects_hallucinated_candidate(mini_repo, base_cfg):
    ghost = {
        "state": "ghost_state",
        "store_symbols": ["Ghost::set_ghost"],
        "store_fields": ["_ghost_field"],
        "load_patterns": [r"get_ghost\("],
        "commands": ["MAV_CMD_GHOST"],
        "reader_modules": ["GhostModule"],
    }
    llm = StubLLM({"discover_knowledge": {"states": [ghost]}})
    report = discover_knowledge(mini_repo, base_cfg, llm=llm)
    assert report["accepted"] == []
    assert len(report["rejected"]) == 1
    reasons = " ".join(report["rejected"][0]["reasons"])
    assert "store symbol not found" in reasons
    assert "store field assignment not found" in reasons
    assert "load pattern matched no source line" in reasons
    assert "command not found" in reasons
    assert "reader module has no source files" in reasons
    assert report["overlay"]["states"] == {}
    assert report["overlay"]["commands"] == {}


def test_discover_knowledge_rejects_duplicate_registry_state(mini_repo, base_cfg):
    duplicate = dict(MOTOR_STATE_CANDIDATE, state="ahrs_home")
    llm = StubLLM({"discover_knowledge": {"states": [duplicate]}})
    report = discover_knowledge(mini_repo, base_cfg, llm=llm)
    assert report["accepted"] == []
    assert "already in deterministic registry" in " ".join(
        report["rejected"][0]["reasons"]
    )


def test_discovered_knowledge_flows_into_extraction_scg_and_planner(
    tmp_path, mini_repo, base_cfg
):
    repo = _extend_repo(mini_repo)
    llm = StubLLM({"discover_knowledge": {"states": [MOTOR_STATE_CANDIDATE]}})
    report = discover_knowledge(repo, base_cfg, llm=llm)
    registry = knowledge.resolve_registry(report["overlay"])
    records = extract_source_evidence(repo, registry=registry)
    observed = {(r.state, r.direction) for r in records if r.state == "motor_output"}
    assert {
        ("motor_output", "command"),
        ("motor_output", "write"),
        ("motor_output", "read"),
        ("motor_output", "bridge"),
    } <= observed
    # Base state extraction must remain intact when an overlay is applied.
    assert any(r.state == "ahrs_home" and r.direction == "write" for r in records)

    ev = tmp_path / "ev.sqlite"
    scg_path = tmp_path / "scg.sqlite"
    _store_records(ev, records, str(repo), "ardupilot")
    cmd_build_scg(str(ev), str(scg_path), source_root=str(repo))
    scg = SCG(scg_path)
    try:
        schs = plan_from_scg(scg, base_cfg, registry=registry)
    finally:
        scg.close()
    motor_schs = [s for s in schs if s.state == "motor_output"]
    assert motor_schs
    sch = motor_schs[0]
    assert sch.command == "MAV_CMD_DO_AUX_FUNCTION"
    assert sch.reader_module == "AC_Fence"
    assert sch.write_path_refs and sch.read_refs
    # No oracle mode is known for the discovered state: must be an oracle gap,
    # never a silent fallback to the home-boundary oracle.
    assert sch.expected_oracle["mode"] == ""
    ok, err = oracle_compilable(sch.expected_oracle)
    assert ok is False
    assert "unsupported" in err


DRAFT_ORACLE = {
    "state": "motor_output",
    "mode": "motor_output_discontinuity",
    "drafted": True,
    "params": {"expected_pwm": 1500},
    "assertions": [
        {
            "id": "R1_output_high",
            "field": "observed_output_pwm",
            "op": "gt",
            "value": 1500,
            "description": "Output channel exceeds the commanded threshold.",
        },
        {
            "id": "R2_state_ok",
            "field": "infra_status",
            "op": "eq",
            "value": "ok",
            "description": "SITL infrastructure reported ok.",
        },
    ],
}


def test_discover_oracles_compiles_drafted_spec_deterministically(base_cfg):
    llm = StubLLM({"discover_oracle": {"oracles": [DRAFT_ORACLE]}})
    report = discover_oracles(base_cfg, llm=llm)
    assert len(report["accepted"]) == 1
    assert report["rejected"] == []
    item = report["accepted"][0]
    assert item["deterministic"] is True
    assert item["spec"]["mode"] == "motor_output_discontinuity"
    compiled = item["compiled"]
    assert compiled["status"] == "compiled"
    assert compiled["drafted"] is True
    assert [r["id"] for r in compiled["rules"]] == ["R1_output_high", "R2_state_ok"]
    ok_obs = evaluate_compiled(
        compiled, {"observed_output_pwm": 1600, "infra_status": "ok"}
    )
    assert ok_obs["all_passed"] is True
    bad_obs = evaluate_compiled(
        compiled, {"observed_output_pwm": 1400, "infra_status": "ok"}
    )
    assert bad_obs["all_passed"] is False
    missing = evaluate_compiled(compiled, {"infra_status": "ok"})
    assert missing["inconclusive"] is True


def test_discover_oracles_rejects_bad_assertions(base_cfg):
    bad = {
        "state": "motor_output",
        "mode": "bad_oracle",
        "drafted": True,
        "params": {},
        "assertions": [{"id": "R1", "field": "observed_x", "op": "eval", "value": 1}],
    }
    llm = StubLLM({"discover_oracle": {"oracles": [bad]}})
    report = discover_oracles(base_cfg, llm=llm)
    assert report["accepted"] == []
    assert "unsupported assertion op" in " ".join(report["rejected"][0]["reasons"])


def test_generic_drafted_oracle_requires_explicit_flag():
    # An unknown mode without drafted=True stays unsupported (no generic fallback).
    ok, err = oracle_compilable({"mode": "nope"})
    assert ok is False
    assert "nope" in err
    drafted = {
        "mode": "nope_mode",
        "drafted": True,
        "assertions": [{"id": "R1", "field": "x", "op": "eq", "value": True}],
    }
    ok, err = oracle_compilable(drafted)
    assert ok is True, err
    compiled = compile_oracle(drafted)
    assert compiled["status"] == "compiled"
    assert evaluate_compiled(compiled, {"x": True})["all_passed"] is True
    assert evaluate_compiled(compiled, {"x": False})["all_passed"] is False


def test_discover_hypotheses_binds_records_and_drops_hallucinations(tmp_path, mini_repo, base_cfg):
    records = extract_source_evidence(mini_repo)
    write_ids = [
        r.record_id for r in records
        if r.direction in {"command", "write", "bridge"}
    ]
    read_ids = [r.record_id for r in records if r.direction == "read"]
    ev = tmp_path / "ev.sqlite"
    scg_path = tmp_path / "scg.sqlite"
    _store_records(ev, records, str(mini_repo), "ardupilot")
    cmd_build_scg(str(ev), str(scg_path), source_root=str(mini_repo))
    valid = {
        "command": "MAV_CMD_DO_SET_HOME",
        "state": "ahrs_home",
        "reader_module": "AC_Fence",
        "hypothesis": "Relocating home changes fence boundary without notification.",
        "description": "LLM candidate",
        "record_ids": write_ids[:2] + read_ids[:1],
        "preconditions": {"fence_radius_m": 60.0},
    }
    hallucinated = dict(
        valid,
        hypothesis="Ghost hypothesis",
        record_ids=["ev-doesnotexist"],
    )
    llm = StubLLM({"discover_hypothesis": {"hypotheses": [valid, hallucinated]}})
    scg = SCG(scg_path)
    try:
        report = discover_hypotheses(scg, base_cfg, llm=llm)
    finally:
        scg.close()
    assert len(report["accepted"]) == 1
    assert len(report["rejected"]) == 1
    accepted = report["accepted"][0]
    assert accepted["candidate_id"].startswith("cand-")
    assert accepted["write_record_ids"] and accepted["read_record_ids"]
    assert accepted["file_line_refs"]
    assert all(":" in ref for ref in accepted["file_line_refs"])
    assert set(accepted["record_ids"]) <= set(write_ids + read_ids)


def test_cmd_audit_consumes_llm_candidates_without_bypassing_gate(
    tmp_path, mini_repo, base_cfg
):
    records = extract_source_evidence(mini_repo)
    ev = tmp_path / "ev.sqlite"
    scg_path = tmp_path / "scg.sqlite"
    _store_records(ev, records, str(mini_repo), "ardupilot")
    cmd_build_scg(str(ev), str(scg_path), source_root=str(mini_repo))
    write_ids = [
        r.record_id for r in records
        if r.direction in {"command", "write", "bridge"}
    ]
    read_ids = [r.record_id for r in records if r.direction == "read"]
    match_candidate = {
        "candidate_id": "cand-match",
        "command": "MAV_CMD_DO_SET_HOME",
        "state": "ahrs_home",
        "reader_module": "AC_Fence",
        "hypothesis": "LLM wording for the known pair.",
        "record_ids": write_ids[:2] + read_ids[:1],
        "write_record_ids": write_ids[:2],
        "read_record_ids": read_ids[:1],
        "file_line_refs": ["libraries/AC_Fence/AC_Fence.cpp:3"],
    }
    extra_candidate = dict(
        match_candidate,
        candidate_id="cand-extra",
        reader_module="AP_Scheduler",
        hypothesis="Cross-module hypothesis for the scheduler.",
    )
    cpath = tmp_path / "candidates.jsonl"
    cpath.write_text(
        "\n".join(json.dumps(c) for c in (match_candidate, extra_candidate)) + "\n",
        encoding="utf-8",
    )
    info = cmd_audit(
        scg_path=str(scg_path), cfg=base_cfg,
        out_audit=str(tmp_path / "audit.jsonl"), trace_path="",
        source_root=str(mini_repo), candidates_path=str(cpath),
    )
    assert info["findings"] == 2
    assert info["statuses"]["finding_with_evidence"] == 1
    assert info["statuses"]["evidence_gap"] == 1
    findings = [
        json.loads(line)
        for line in (tmp_path / "audit.jsonl").read_text().splitlines()
    ]
    known = [f for f in findings if f["reader_module"] == "AC_Fence"][0]
    assert (
        known["metadata"]["sch"]["planner_meta"]["llm_candidate"]["candidate_id"]
        == "cand-match"
    )
    extra = [f for f in findings if f["reader_module"] == "AP_Scheduler"][0]
    assert extra["status"] == "evidence_gap"


def test_cmd_discover_writes_all_artifacts(tmp_path, mini_repo, base_cfg):
    repo = _extend_repo(mini_repo)
    records = extract_source_evidence(repo)
    ev = tmp_path / "ev.sqlite"
    scg_path = tmp_path / "scg.sqlite"
    _store_records(ev, records, str(repo), "ardupilot")
    cmd_build_scg(str(ev), str(scg_path), source_root=str(repo))
    write_ids = [
        r.record_id for r in records
        if r.direction in {"command", "write", "bridge"}
    ]
    read_ids = [r.record_id for r in records if r.direction == "read"]
    llm = StubLLM({
        "discover_knowledge": {"states": [MOTOR_STATE_CANDIDATE]},
        "discover_oracle": {"oracles": [DRAFT_ORACLE]},
        "discover_hypothesis": {
            "hypotheses": [{
                "command": "MAV_CMD_DO_SET_HOME",
                "state": "ahrs_home",
                "reader_module": "AC_Fence",
                "hypothesis": "Home relocation boundary mismatch.",
                "record_ids": write_ids[:2] + read_ids[:1],
            }]
        },
    })
    out = tmp_path / "discover"
    info = cmd_discover(
        repo=str(repo), cfg=base_cfg, scg_path=str(scg_path),
        out_knowledge=str(out / "knowledge.json"),
        out_oracles=str(out / "oracles.json"),
        out_candidates=str(out / "candidates.jsonl"),
        llm=llm,
    )
    assert info["accepted_states"] == ["motor_output"]
    assert info["accepted_oracles"] == 1
    assert info["hypotheses"] == 1
    knowledge_payload = json.loads((out / "knowledge.json").read_text())
    assert knowledge_payload["overlay"]["states"]["motor_output"]["discovered"] is True
    oracle_payload = json.loads((out / "oracles.json").read_text())
    assert oracle_payload["accepted"][0]["compiled"]["status"] == "compiled"
    lines = (out / "candidates.jsonl").read_text().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["candidate_id"].startswith("cand-")


def test_run_pipeline_with_discover_fake_llm_keeps_v1_verified(
    tmp_path, mini_repo, base_cfg, monkeypatch
):
    monkeypatch.delenv("EOEG_STRONG_API_KEY", raising=False)
    monkeypatch.delenv("EOEG_CHEAP_API_KEY", raising=False)
    cfg = json.loads(json.dumps(base_cfg))
    out = tmp_path / "out"
    cfg["paths"]["knowledge_overlay"] = str(out / "discover" / "knowledge.json")
    cfg["paths"]["oracle_drafts"] = str(out / "discover" / "oracles.json")
    cfg["paths"]["candidates"] = str(out / "discover" / "candidates.jsonl")
    result = cmd_run_pipeline(
        repo=str(mini_repo), cfg=cfg,
        evidence_db=str(out / "ev.sqlite"), scg_path=str(out / "scg.sqlite"),
        audit_path=str(out / "audit.jsonl"), verdicts_path=str(out / "v.jsonl"),
        report_path=str(out / "report.md"), work_dir=str(out / "work"),
        sitl_mode="mock", discover=True,
    )
    assert result["verify"]["verdicts"]["Verified"] == 1
    assert result["audit"]["statuses"]["finding_with_evidence"] == 1
    assert result["discover"]["accepted_states"] == []
    assert (out / "discover" / "knowledge.json").exists()
    assert (out / "discover" / "candidates.jsonl").exists()


def test_cli_discover_subcommand_with_fake_llm(tmp_path, mini_repo, monkeypatch):
    from eoeg.cli import main

    monkeypatch.delenv("EOEG_STRONG_API_KEY", raising=False)
    monkeypatch.delenv("EOEG_CHEAP_API_KEY", raising=False)
    out = tmp_path / "cli_discover"
    rc = main([
        "discover", "--repo", str(mini_repo),
        "--scg", str(tmp_path / "missing.sqlite"),
        "--knowledge", str(out / "knowledge.json"),
        "--oracles", str(out / "oracles.json"),
        "--candidates", str(out / "candidates.jsonl"),
    ])
    assert rc == 0
    assert (out / "knowledge.json").exists()
    assert (out / "oracles.json").exists()
    assert (out / "candidates.jsonl").exists()


def test_discover_hypotheses_tolerates_list_preconditions(
    tmp_path, mini_repo, base_cfg
):
    records = extract_source_evidence(mini_repo)
    write_ids = [
        r.record_id for r in records
        if r.direction in {"command", "write", "bridge"}
    ]
    read_ids = [r.record_id for r in records if r.direction == "read"]
    ev = tmp_path / "ev.sqlite"
    scg_path = tmp_path / "scg.sqlite"
    _store_records(ev, records, str(mini_repo), "ardupilot")
    cmd_build_scg(str(ev), str(scg_path), source_root=str(mini_repo))
    candidate = {
        "command": "MAV_CMD_DO_SET_HOME",
        "state": "ahrs_home",
        "reader_module": "AC_Fence",
        "hypothesis": "Home relocation observed without notification.",
        "record_ids": write_ids[:1] + read_ids[:1],
        "preconditions": ["vehicle armed", "home set"],
    }
    llm = StubLLM({"discover_hypothesis": {"hypotheses": [candidate]}})
    scg = SCG(scg_path)
    try:
        report = discover_hypotheses(scg, base_cfg, llm=llm)
    finally:
        scg.close()
    assert len(report["accepted"]) == 1
    assert report["accepted"][0]["preconditions"] == {
        "items": ["vehicle armed", "home set"]
    }


def test_validate_knowledge_candidate_accepts_scalar_string_fields(mini_repo):
    index = SourceIndex(mini_repo)
    candidate = {
        "state": "battery_failsafe_state",
        "display_name": "Battery failsafe state",
        "store_symbols": "set_home",
        "store_fields": "tmp",
        "load_patterns": "set_home",
        "commands": "MAV_CMD_DO_SET_HOME",
        "reader_modules": "AC_Fence",
    }
    result, reasons, evidence = validate_knowledge_candidate(candidate, index)
    assert result is None
    assert evidence["store_symbol_hits"]
    assert any("set_home" in hit["snippet"] for hit in evidence["store_symbol_hits"])
    assert not any(reason.startswith("invalid store symbol") for reason in reasons)
    assert not any(reason.endswith("is empty") for reason in reasons)





class RecordingLLM(StubLLM):
    """StubLLM that records every payload it receives."""

    def __init__(self, responses: dict[str, object]):
        super().__init__(responses)
        self.payloads: list[tuple[str, dict]] = []

    def generate(self, task: str, payload: dict) -> LLMResponse:
        self.payloads.append((task, payload))
        return super().generate(task, payload)


def test_source_index_include_filters_to_glob_subset(mini_repo):
    index = SourceIndex(
        mini_repo, include=["libraries/AC_Fence/*", "ArduCopter/*.cpp"]
    )
    assert index.files == [
        "ArduCopter/commands.cpp",
        "libraries/AC_Fence/AC_Fence.cpp",
    ]
    assert [hit["file"] for hit in index.grep("AC_Fence")] == [
        "libraries/AC_Fence/AC_Fence.cpp"
    ]


def test_discover_knowledge_path_filters_shrink_inventory(mini_repo, base_cfg):
    cfg = json.loads(json.dumps(base_cfg))
    cfg["discover"]["path_filters"] = ["libraries/AC_Fence/*"]
    llm = RecordingLLM({"discover_knowledge": {"states": []}})
    report = discover_knowledge(mini_repo, cfg, llm=llm)
    assert report["path_filters"] == ["libraries/AC_Fence/*"]
    assert report["inventory_files"] == 1
    task, payload = llm.payloads[0]
    assert task == "discover_knowledge"
    assert payload["source_inventory"] == ["libraries/AC_Fence/AC_Fence.cpp"]


def test_cli_discover_flags_configure_subset_and_budget():
    from eoeg.cli import _load, build_parser

    args = build_parser().parse_args(
        [
            "discover",
            "--path-filter", "libraries/AC_Fence/*",
            "--path-filter", "libraries/AP_AHRS/*",
            "--max-requests", "15",
        ]
    )
    cfg = _load(args)
    assert cfg["discover"]["path_filters"] == [
        "libraries/AC_Fence/*",
        "libraries/AP_AHRS/*",
    ]
    assert cfg["llm"]["max_requests"] == 15

