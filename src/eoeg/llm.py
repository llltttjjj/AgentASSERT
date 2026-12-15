"""LLM access layer with model tiers and a deterministic fake client.

LLM output is only ever used for wording (Planner descriptions, Refiner
rationales, log explanations, or the explicit ``llm_as_verifier`` ablation).
All gates and oracle verdicts are deterministic.
"""

from __future__ import annotations

import json
import os
import urllib.request
from dataclasses import dataclass
from typing import Any


@dataclass
class LLMResponse:
    text: str
    tier: str
    model: str
    used_network: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "tier": self.tier,
            "model": self.model,
            "used_network": self.used_network,
        }


class BaseLLM:
    def __init__(self, config: dict[str, Any] | None = None):
        self.config = config or {}

    def _model_cfg(self, task: str) -> dict[str, Any]:
        models = self.config.get("models", {})
        if task in models:
            return dict(models[task])
        mapping = {
            "planner": "planner",
            "refiner": "refiner",
            "classify": "evidence_classifier",
            "explain": "verifier_explainer",
        }
        key = mapping.get(task, "evidence_classifier")
        return dict(models.get(key, {}))

    def generate(self, task: str, payload: dict[str, Any]) -> LLMResponse:
        raise NotImplementedError

    def judge_verdict(self, observation: dict[str, Any], context: dict[str, Any]) -> str:
        """Return Verified / Refuted / Inconclusive.

        Only called when ``llm_as_verifier`` is enabled or when the deterministic
        oracle is deliberately disabled by the -B ablation.
        """
        raise NotImplementedError


class FakeLLM(BaseLLM):
    """Deterministic offline LLM substituted when no API key is configured."""

    def generate(self, task: str, payload: dict[str, Any]) -> LLMResponse:
        model_cfg = self._model_cfg(task)
        tier = model_cfg.get("tier", "cheap")
        model = model_cfg.get("model", "fake-llm")
        if task == "planner":
            text = (
                f"Hypothesis: after {payload.get('command')}, state "
                f"{payload.get('state')} is consumed by {payload.get('reader_module')} "
                "without an explicit revalidation notification."
            )
        elif task == "refiner":
            text = f"Clause decision grounded in {len(payload.get('citations', []))} citation(s)."
        elif task == "classify":
            text = payload.get("default_classification", "state_evidence")
        elif task == "explain":
            text = "Log summary: " + str(payload.get("summary", "no extra detail"))
        else:
            text = ""
        return LLMResponse(text=text, tier=tier, model=model, used_network=False)

    def judge_verdict(self, observation: dict[str, Any], context: dict[str, Any]) -> str:
        # Deliberately coarse log-only heuristic used for ablations.  It does not
        # evaluate symbolic boundary assertions, which is why -B lowers accuracy.
        infra = observation.get("infra_status", "")
        if infra != "ok":
            return "Inconclusive"
        observed = observation.get("oracle_observed", observation)
        if isinstance(observed, dict) and observed.get("breach_observed"):
            return "Verified"
        if isinstance(observed, dict) and observed.get("observed_state_matches_old"):
            return "Verified"
        return "Refuted"


class OpenAICompatibleLLM(BaseLLM):
    """Minimal OpenAI-compatible chat completion client using urllib."""

    def __init__(self, config: dict[str, Any] | None = None):
        super().__init__(config)
        self._cache: dict[str, LLMResponse] = {}

    def _cfg_for_task(self, task: str) -> dict[str, Any]:
        return self._model_cfg(task)

    def _api_key(self, model_cfg: dict[str, Any]) -> str:
        env_name = model_cfg.get("api_key_env") or "EOEG_STRONG_API_KEY"
        return os.environ.get(env_name, "") or model_cfg.get("api_key", "")

    def generate(self, task: str, payload: dict[str, Any]) -> LLMResponse:
        model_cfg = self._cfg_for_task(task)
        api_key = self._api_key(model_cfg)
        if not api_key:
            return FakeLLM(self.config).generate(task, payload)
        base_url = (model_cfg.get("base_url") or "").rstrip("/")
        if not base_url:
            return FakeLLM(self.config).generate(task, payload)
        prompt = (
            "You are an assistant for a state-contract vulnerability audit. "
            "Return a short JSON-free text response.\n"
            + json.dumps(payload, default=str)
        )
        body = json.dumps(
            {
                "model": model_cfg.get("model", ""),
                "messages": [{"role": "user", "content": prompt}],
                "temperature": model_cfg.get("temperature", 0.0),
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            text = data["choices"][0]["message"]["content"].strip()
            return LLMResponse(
                text=text,
                tier=model_cfg.get("tier", "strong"),
                model=model_cfg.get("model", ""),
                used_network=True,
            )
        except Exception:
            return FakeLLM(self.config).generate(task, payload)

    def judge_verdict(self, observation: dict[str, Any], context: dict[str, Any]) -> str:
        model_cfg = self._cfg_for_task("verifier_explainer")
        if not self._api_key(model_cfg):
            return FakeLLM(self.config).judge_verdict(observation, context)
        response = self.generate(
            "verifier_explainer",
            {
                "instruction": (
                    "Decide exactly one of Verified, Refuted, Inconclusive from the "
                    "SITL observation JSON."
                ),
                "observation": observation,
                "context": context,
            },
        )
        text = response.text.lower()
        for label in ("Verified", "Refuted", "Inconclusive"):
            if label.lower() in text:
                return label
        return "Inconclusive"


def make_llm(config: dict[str, Any]) -> BaseLLM:
    return OpenAICompatibleLLM(config)
