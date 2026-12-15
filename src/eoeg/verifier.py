"""Deterministic SITL Verifier.

Verdicts are three-state: Verified / Refuted / Inconclusive.  The oracle is
compiled deterministically and evaluated with ``evaluate_compiled``; an
infrastructure failure always yields Inconclusive.  LLM judging is only used
behind the explicit ``llm_as_verifier`` / ``disable_B`` ablation flags.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from .llm import BaseLLM, make_llm
from .models import Verdict, stable_id
from .oracle_compiler import compile_oracle, evaluate_compiled
from .sitl_synthesizer import run_mock, write_script


class Verifier:
    def __init__(self, cfg: dict[str, Any], llm: BaseLLM | None = None):
        self.cfg = cfg
        self.llm = llm or make_llm(cfg)
        self.ablation = dict(cfg.get("ablation") or {})

    # ---- experiment execution -------------------------------------------
    def execute_experiment(
        self,
        compiled: dict[str, Any],
        work_dir: str | Path,
        sitl_mode: str | None = None,
    ) -> dict[str, Any]:
        work = Path(work_dir)
        work.mkdir(parents=True, exist_ok=True)
        script = write_script(compiled, work / "oracle_experiment.py", self.cfg)
        mode = sitl_mode or (self.cfg.get("sitl") or {}).get("mode", "mock")
        if mode == "mock":
            payload = run_mock(compiled)
            obs_path = work / "oracle_observation.json"
            obs_path.write_text(
                json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8"
            )
            return {
                "payload": payload,
                "script_path": str(script),
                "log_excerpt": json.dumps(payload["oracle_observed"], sort_keys=True)[:800],
                "sitl_mode": "mock",
            }
        obs_path = work / "oracle_observation.json"
        conn = str((self.cfg.get("sitl") or {}).get("connection", "tcp:127.0.0.1:5760"))
        timeout_s = float((self.cfg.get("sitl") or {}).get("timeout_s", 120)) + 30
        cmd = [sys.executable, str(script), "--connection", conn, "--out", str(obs_path)]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout_s, check=False
            )
            log = (proc.stdout or "") + (proc.stderr or "")
        except Exception as exc:  # timeout, missing interpreter, ...
            return {
                "payload": {
                    "oracle_observed": {
                        "infra_status": "error",
                        "infra_error": f"experiment launch failed: {exc}",
                    }
                },
                "script_path": str(script),
                "log_excerpt": str(exc)[:800],
                "sitl_mode": "sitl",
            }
        payload: dict[str, Any]
        if obs_path.exists():
            try:
                payload = json.loads(obs_path.read_text(encoding="utf-8"))
            except Exception as exc:
                payload = {
                    "oracle_observed": {
                        "infra_status": "error",
                        "infra_error": f"invalid observation json: {exc}",
                    }
                }
        else:
            payload = {
                "oracle_observed": {
                    "infra_status": "error",
                    "infra_error": "observation file was not produced",
                }
            }
        return {
            "payload": payload,
            "script_path": str(script),
            "log_excerpt": log[-2000:],
            "sitl_mode": "sitl",
        }

    # ---- verdict evaluation --------------------------------------------
    def verify(
        self,
        *,
        finding_id: str,
        sch_id: str,
        expected_oracle: dict[str, Any],
        observation_payload: dict[str, Any],
        script_path: str = "",
        log_excerpt: str = "",
        extra_diagnostics: dict[str, Any] | None = None,
    ) -> Verdict:
        compiled = compile_oracle(expected_oracle)
        mode = compiled.get("mode", expected_oracle.get("mode", ""))
        observed = observation_payload.get("oracle_observed", observation_payload)
        if not isinstance(observed, dict):
            observed = {}
        disable_B = bool(self.ablation.get("disable_B"))
        llm_as_verifier = bool(self.ablation.get("llm_as_verifier"))
        diagnostics: dict[str, Any] = dict(extra_diagnostics or {})
        deterministic_eval = evaluate_compiled(compiled, observed)
        diagnostics["deterministic_eval"] = deterministic_eval
        diagnostics["sitl_observation"] = {
            k: v for k, v in observed.items() if k in {
                "infra_status", "infra_error", "set_home_ack"
            }
        }
        if disable_B or llm_as_verifier:
            route = "llm_judge"
            label = self.llm.judge_verdict(observation_payload, {
                "finding_id": finding_id, "sch_id": sch_id, "mode": mode,
            })
            label = label if label in {"Verified", "Refuted", "Inconclusive"} else "Inconclusive"
            verdict = label
            results = deterministic_eval.get("results", [])
            explanation = (
                f"[ablation: {'disable_B' if disable_B else 'llm_as_verifier'}] "
                f"LLM judge returned {label} for oracle mode '{mode}'."
            )
            deterministic = False
            diagnostics["ablation_route"] = route
        else:
            deterministic = True
            infra = observed.get("infra_status", "ok")
            if compiled.get("status") != "compiled":
                verdict = "Inconclusive"
                results = []
                explanation = (
                    "Oracle could not be compiled: "
                    + str(compiled.get("error", "unknown error"))
                )
            elif infra != "ok":
                verdict = "Inconclusive"
                results = deterministic_eval.get("results", [])
                explanation = (
                    "SITL infrastructure failed ("
                    + str(observed.get("infra_error", infra))
                    + "); observation is insufficient for a verdict."
                )
            elif deterministic_eval.get("inconclusive"):
                verdict = "Inconclusive"
                results = deterministic_eval.get("results", [])
                explanation = (
                    "Observation is missing required oracle fields: "
                    + str(deterministic_eval.get("error", ""))
                )
            elif deterministic_eval.get("all_passed"):
                verdict = "Verified"
                results = deterministic_eval.get("results", [])
                explanation = (
                    f"All {len(results)} compiled rules passed for oracle mode "
                    f"'{mode}'."
                )
            else:
                verdict = "Refuted"
                results = deterministic_eval.get("results", [])
                failed = [r["id"] for r in results if r.get("passed") is False]
                explanation = (
                    "Compiled oracle evaluation failed rule(s): "
                    + ", ".join(failed)
                    + f" for mode '{mode}'."
                )
        verdict_id = stable_id(
            "verdict", finding_id, sch_id, mode, verdict
        )
        return Verdict(
            verdict_id=verdict_id,
            finding_id=finding_id,
            sch_id=sch_id,
            verdict=verdict,
            mode=mode,
            explanation=explanation,
            oracle_results=results,
            observed=observed,
            compiled_rules=compiled.get("rules", []),
            script_path=script_path,
            log_excerpt=log_excerpt,
            diagnostics=diagnostics,
            ablation={
                "disable_A": bool(self.ablation.get("disable_A")),
                "disable_B": disable_B,
                "llm_as_verifier": llm_as_verifier,
            },
            deterministic=deterministic,
            metadata={
                "compiled_status": compiled.get("status", ""),
                "compiled_oracle": compiled,
            },
        )

    def verify_finding(
        self,
        finding: dict[str, Any],
        work_dir: str | Path,
        sitl_mode: str | None = None,
    ) -> Verdict:
        compiled = compile_oracle(finding.get("expected_oracle") or {})
        if compiled.get("status") != "compiled":
            return self.verify(
                finding_id=finding.get("finding_id", ""),
                sch_id=finding.get("sch_id", ""),
                expected_oracle=finding.get("expected_oracle") or {},
                observation_payload={"oracle_observed": {"infra_status": "ok"}},
            )
        exp_dir = Path(work_dir) / finding.get("finding_id", finding.get("sch_id", "finding"))
        run = self.execute_experiment(compiled, exp_dir, sitl_mode=sitl_mode)
        return self.verify(
            finding_id=finding.get("finding_id", ""),
            sch_id=finding.get("sch_id", ""),
            expected_oracle=finding.get("expected_oracle") or {},
            observation_payload=run["payload"],
            script_path=run["script_path"],
            log_excerpt=run["log_excerpt"],
            extra_diagnostics={
                "sitl_mode": run["sitl_mode"],
                "iterations": finding.get("metadata", {}).get("iterations"),
            },
        )

