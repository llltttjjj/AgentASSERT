"""Tests for the evidence-sufficiency gate (A) and the deterministic Refiner."""

from __future__ import annotations

from eoeg.pipeline import _store_records, cmd_audit, cmd_build_scg
from eoeg.static_scan import extract_source_evidence


def _audit(tmp_path, repo, cfg):
    records = extract_source_evidence(repo)
    ev = tmp_path / "evidence.sqlite"
    scg_path = tmp_path / "scg.sqlite"
    audit_path = tmp_path / "audit.jsonl"
    _store_records(ev, records, str(repo), "ardupilot")
    cmd_build_scg(str(ev), str(scg_path), source_root=str(repo))
    info = cmd_audit(scg_path=str(scg_path), cfg=cfg, out_audit=str(audit_path), trace_path="")
    return info, audit_path, ev, scg_path


def test_sufficiency_gate_and_refiner_decisions(tmp_path, mini_repo, base_cfg):
    import json

    info, audit_path, _, _ = _audit(tmp_path, mini_repo, base_cfg)
    assert info["findings"] == 1
    assert info["statuses"]["finding_with_evidence"] == 1
    finding = json.loads(audit_path.read_text().splitlines()[0])
    clauses = {c["clause_id"]: c for c in finding["clauses"]}
    assert clauses["C1_write_path_complete"]["status"] == "kept"
    assert clauses["C2_reader_consumes_state"]["status"] == "kept"
    assert clauses["C3_no_notification_on_change"]["status"] == "kept"
    assert clauses["C4_reader_not_cached"]["status"] == "refuted"
    assert clauses["C5_oracle_compilable"]["status"] == "kept"
    assert finding["negative_refs"]
    neg = finding["metadata"]["negative_records"]
    assert neg and neg[0]["direction"] == "negative"


def test_ablation_disable_A_bypasses_gate(tmp_path, mini_repo, base_cfg):
    import copy
    import json

    from eoeg.evidence_orchestrator import EvidenceOrchestrator
    from eoeg.planner import plan_from_scg
    from eoeg.store import SCG

    records = extract_source_evidence(mini_repo)
    ev = tmp_path / "evidence.sqlite"
    scg_path = tmp_path / "scg.sqlite"
    _store_records(ev, records, str(mini_repo), "ardupilot")
    cmd_build_scg(str(ev), str(scg_path), source_root=str(mini_repo))

    scg = SCG(scg_path)
    sch = copy.deepcopy(plan_from_scg(scg, base_cfg)[0])
    sch.write_path_refs = []  # no write evidence resolves -> missing write_path
    orch = EvidenceOrchestrator(scg, base_cfg)
    try:
        strict = orch.audit_sch(copy.deepcopy(sch))
    finally:
        orch.close()
    assert strict.status == "evidence_gap"
    assert any(m["slot"] == "write_path" for m in strict.metadata["missing"])

    cfg = copy.deepcopy(base_cfg)
    cfg["ablation"]["disable_A"] = True
    orch = EvidenceOrchestrator(scg, cfg)
    try:
        bypass = orch.audit_sch(copy.deepcopy(sch))
    finally:
        orch.close()
        scg.close()
    assert bypass.status == "finding_with_evidence"
    assert bypass.sufficiency_bypassed is True
    assert "disable_A=True" in bypass.detail
