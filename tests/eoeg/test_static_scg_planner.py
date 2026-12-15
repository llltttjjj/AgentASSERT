"""Tests for static extraction, SCG construction and SCH planning."""

from __future__ import annotations

from eoeg.pipeline import _store_records, cmd_build_scg
from eoeg.planner import plan_from_scg
from eoeg.static_scan import extract_source_evidence
from eoeg.store import SCG


def _build(tmp_path, repo):
    records = extract_source_evidence(repo)
    ev = tmp_path / "evidence.sqlite"
    scg_path = tmp_path / "scg.sqlite"
    _store_records(ev, records, str(repo), "ardupilot")
    info = cmd_build_scg(str(ev), str(scg_path), source_root=str(repo))
    return records, info, scg_path


def test_extract_source_evidence_finds_all_directions(mini_repo):
    records = extract_source_evidence(mini_repo)
    directions = {r.direction for r in records}
    assert {"command", "bridge", "write", "read"} <= directions
    command = [r for r in records if r.direction == "command"]
    assert command and command[0].command == "MAV_CMD_DO_SET_HOME"
    assert "case MAV_CMD_DO_SET_HOME:" in command[0].snippet
    writes = [r for r in records if r.direction == "write"]
    assert writes and writes[0].state == "ahrs_home"
    assert "_home =" in writes[0].snippet
    reads = [r for r in records if r.direction == "read" and r.module == "AC_Fence"]
    assert reads and any("get_relative_position_NE_home" in r.snippet for r in reads)


def test_scg_enumerates_write_read_pairs(tmp_path, mini_repo):
    records, info, scg_path = _build(tmp_path, mini_repo)
    assert info["records"] == len(records)
    assert info["edges"] >= len(records)
    scg = SCG(scg_path)
    try:
        pairs = scg.enumerate_write_read_pairs()
        assert any(
            p["command"] == "MAV_CMD_DO_SET_HOME"
            and p["state"] == "ahrs_home"
            and p["reader_module"] == "AC_Fence"
            for p in pairs
        )
    finally:
        scg.close()


def test_planner_builds_contract_with_all_clauses(tmp_path, mini_repo, base_cfg):
    _, _, scg_path = _build(tmp_path, mini_repo)
    scg = SCG(scg_path)
    try:
        schs = plan_from_scg(scg, base_cfg)
    finally:
        scg.close()
    assert schs
    sch = schs[0]
    assert sch.command == "MAV_CMD_DO_SET_HOME"
    assert sch.state == "ahrs_home"
    assert sch.reader_module == "AC_Fence"
    assert sch.write_path_refs and sch.read_refs
    ids = [c["clause_id"] for c in sch.clauses]
    assert ids == [
        "C1_write_path_complete",
        "C2_reader_consumes_state",
        "C3_no_notification_on_change",
        "C4_reader_not_cached",
        "C5_oracle_compilable",
    ]
    for clause in sch.clauses:
        for ref in clause.get("record_ids", []):
            assert ref.startswith("ev-")
