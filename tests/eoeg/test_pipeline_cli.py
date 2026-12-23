"""End-to-end tests for the 7 CLI subcommands and the mock-SITL pipeline."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from eoeg.cli import build_parser, main
from eoeg.pipeline import cmd_run_pipeline


def test_cli_exposes_eight_subcommands():
    parser = build_parser()
    actions = [a for a in parser._actions if getattr(a, "choices", None)]
    names = set(actions[0].choices)
    assert names == {
        "codeql-build", "codeql-extract", "build-scg", "audit", "discover",
        "verify", "report", "run-pipeline",
    }


def test_cli_common_flags_parse():
    parser = build_parser()
    args = parser.parse_args([
        "verify", "--repo", "r", "--audit", "a.jsonl", "--verdicts", "v.jsonl",
        "--disable-A", "--disable-B", "--llm-as-verifier", "--sitl-mode", "mock",
        "--no-human-evidence", "--framework", "ardupilot", "--config", "eoeg/config.yaml",
    ])
    assert args.disable_A and args.disable_B and args.llm_as_verifier
    assert args.sitl_mode == "mock" and args.no_human_evidence


def test_run_pipeline_mock_end_to_end(tmp_path, mini_repo, base_cfg):
    out = tmp_path / "out"
    result = cmd_run_pipeline(
        repo=str(mini_repo),
        cfg=base_cfg,
        evidence_db=str(out / "ev.sqlite"),
        scg_path=str(out / "scg.sqlite"),
        audit_path=str(out / "audit.jsonl"),
        verdicts_path=str(out / "verdicts.jsonl"),
        report_path=str(out / "report.md"),
        work_dir=str(out / "work"),
        sitl_mode="mock",
    )
    assert result["backend"] == "static_scan"
    assert result["records"] > 0
    assert result["audit"]["statuses"]["finding_with_evidence"] == 1
    assert result["verify"]["verdicts"]["Verified"] == 1
    report = (out / "report.md").read_text(encoding="utf-8")
    assert "## Verified Findings" in report
    assert "MAV_CMD_DO_SET_HOME" in report
    assert "AC_Fence" in report
    verdict = json.loads((out / "verdicts.jsonl").read_text().splitlines()[0])
    assert verdict["verdict"] == "Verified"
    assert verdict["deterministic"] is True
    assert verdict["diagnostics"]["deterministic_eval"]["all_passed"] is True
    script = (out / "work" / verdict["finding_id"] / "oracle_experiment.py").read_text()
    assert "param1" in script and "FENCE_ENABLE" in script



def test_report_lists_only_verified_details(tmp_path, mini_repo, base_cfg):
    out = tmp_path / "out"
    cmd_run_pipeline(
        repo=str(mini_repo), cfg=base_cfg,
        evidence_db=str(out / "ev.sqlite"), scg_path=str(out / "scg.sqlite"),
        audit_path=str(out / "audit.jsonl"), verdicts_path=str(out / "v.jsonl"),
        report_path=str(out / "r.md"), work_dir=str(out / "w"), sitl_mode="mock",
    )
    vpath = out / "v.jsonl"
    verdict = json.loads(vpath.read_text().splitlines()[0])
    verdict["verdict"] = "Refuted"
    verdict["explanation"] = "synthetic refutation"
    vpath.write_text(json.dumps(verdict) + "\n", encoding="utf-8")
    from eoeg.pipeline import cmd_report

    cmd_report(
        audit_path=str(out / "audit.jsonl"), verdicts_path=str(vpath),
        out_report=str(out / "r2.md"), evidence_db=str(out / "ev.sqlite"),
        cfg=base_cfg, repo_path=str(mini_repo),
    )
    text = (out / "r2.md").read_text()
    assert "_No finding passed deterministic SITL oracle verification._" in text
    assert "### V1." not in text
    assert "Refuted=1" in text


def test_cli_run_pipeline_subprocess(tmp_path, mini_repo):
    out = tmp_path / "cli"
    cmd = [
        sys.executable, "-m", "eoeg", "run-pipeline",
        "--repo", str(mini_repo), "--no-human-evidence", "--sitl-mode", "mock",
        "--out-db", str(out / "ev.sqlite"), "--scg", str(out / "scg.sqlite"),
        "--audit", str(out / "audit.jsonl"), "--verdicts", str(out / "v.jsonl"),
        "--out", str(out / "report.md"), "--work-dir", str(out / "work"),
    ]
    env = {"PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")}
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["verify"]["verdicts"]["Verified"] == 1
    scripts = list((out / "work").glob("*/oracle_experiment.py"))


def test_cli_individual_subcommands(tmp_path, mini_repo):
    from eoeg.pipeline import _store_records
    from eoeg.static_scan import extract_source_evidence

    out = tmp_path / "steps"
    base = ["--repo", str(mini_repo)]
    records = extract_source_evidence(mini_repo)
    _store_records(out / "ev.sqlite", records, str(mini_repo), "ardupilot")
    for argv in (
        ["build-scg", "--evidence", str(out / "ev.sqlite"), "--scg", str(out / "scg.sqlite")] + base,
        ["audit", "--scg", str(out / "scg.sqlite"), "--audit", str(out / "audit.jsonl"),
         "--trace", ""] + base,
        ["verify", "--audit", str(out / "audit.jsonl"), "--verdicts", str(out / "v.jsonl"),
         "--work-dir", str(out / "work"), "--sitl-mode", "mock"] + base,
        ["report", "--audit", str(out / "audit.jsonl"), "--verdicts", str(out / "v.jsonl"),
         "--evidence", str(out / "ev.sqlite"), "--out", str(out / "report.md")] + base,
    ):
        assert main(argv) == 0
    assert (out / "report.md").exists()


@pytest.mark.sitl
def test_real_sitl_verification_opt_in(tmp_path, mini_repo, base_cfg):
    """Real SITL needs a launched arducopter endpoint; opt in with EOEG_REAL_SITL=1."""
    import os

    if os.environ.get("EOEG_REAL_SITL") != "1":
        pytest.skip("set EOEG_REAL_SITL=1 with a running ArduPilot SITL endpoint")
    out = tmp_path / "real"
    cfg = json.loads(json.dumps(base_cfg))
    cfg["sitl"]["mode"] = "real"
    result = cmd_run_pipeline(
        repo=str(mini_repo), cfg=cfg,
        evidence_db=str(out / "ev.sqlite"), scg_path=str(out / "scg.sqlite"),
        audit_path=str(out / "audit.jsonl"), verdicts_path=str(out / "v.jsonl"),
        report_path=str(out / "r.md"), work_dir=str(out / "w"), sitl_mode="real",
    )
    assert result["verify"]["verdicts"]["Verified"] == 1

    assert scripts and "param1" in scripts[0].read_text()
