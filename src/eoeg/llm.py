"""LLM access layer with model tiers and a deterministic fake client.

LLM output is only ever used for wording (Planner descriptions, Refiner
rationales, log explanations, or the explicit ``llm_as_verifier`` ablation).
All gates and oracle verdicts are deterministic.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any


@dataclass
class LLMResponse:
    text: str
    tier: str
    model: str
    used_network: bool = False
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "tier": self.tier,
            "model": self.model,
            "used_network": self.used_network,
            "error": self.error,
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
            "discover_knowledge": "planner",
            "discover_hypothesis": "planner",
            "discover_oracle": "planner",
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
        elif task == "discover_knowledge":
            text = json.dumps({"states": []})
        elif task == "discover_hypothesis":
            text = json.dumps({"hypotheses": []})
        elif task == "discover_oracle":
            text = json.dumps({"oracles": []})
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
        self._requests = 0

    @property
    def request_count(self) -> int:
        """Number of OpenAI-compatible HTTP requests issued by this client."""
        return self._requests

    def _max_requests(self) -> int:
        """Hard cap on HTTP requests per process (``llm.max_requests``; 0=off)."""
        llm_cfg = self.config.get("llm") or {}
        try:
            return max(0, int(llm_cfg.get("max_requests", 0) or 0))
        except (TypeError, ValueError):
            return 0

    def _cfg_for_task(self, task: str) -> dict[str, Any]:
        return self._model_cfg(task)

    def _api_key(self, model_cfg: dict[str, Any]) -> str:
        env_name = model_cfg.get("api_key_env") or (
            "EOEG_STRONG_API_KEY"
            if str(model_cfg.get("tier", "")).lower() == "strong"
            else "EOEG_CHEAP_API_KEY"
        )
        env_key = os.environ.get(env_name, "").strip()
        if env_key:
            return env_key
        return str(model_cfg.get("api_key") or "").strip()

    def _post_chat(
        self, url: str, body: bytes, api_key: str, timeout_s: float
    ) -> dict[str, Any]:
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def generate(self, task: str, payload: dict[str, Any]) -> LLMResponse:
        cache_key = json.dumps(
            {"task": task, "payload": payload}, sort_keys=True, default=str
        )
        if cache_key in self._cache:
            return self._cache[cache_key]
        model_cfg = self._cfg_for_task(task)
        api_key = self._api_key(model_cfg)
        if not api_key:
            return FakeLLM(self.config).generate(task, payload)
        base_url = (model_cfg.get("base_url") or "").rstrip("/")
        if not base_url:
            return FakeLLM(self.config).generate(task, payload)
        instruction = payload.get("instructions") or (
            "You are an assistant for a state-contract vulnerability audit. "
            "Return a short JSON-free text response."
        )
        if task.startswith("discover_"):
            instruction = (
                str(instruction)
                + " Return ONLY valid JSON matching the described schema."
            )
        prompt = str(instruction) + "\n" + json.dumps(payload, default=str)
        body = json.dumps(
            {
                "model": model_cfg.get("model", ""),
                "messages": [{"role": "user", "content": prompt}],
                "temperature": model_cfg.get("temperature", 0.0),
            }
        ).encode("utf-8")
        default_timeout = (
            180.0 if str(model_cfg.get("tier", "")).lower() == "strong" else 60.0
        )
        timeout_s = float(model_cfg.get("timeout_s", default_timeout))
        attempts = max(1, int(model_cfg.get("max_retries", 2)))
        max_requests = self._max_requests()
        budget_exhausted = False
        last_error = ""
        for attempt in range(attempts):
            if max_requests and self._requests >= max_requests:
                budget_exhausted = True
                break
            self._requests += 1
            try:
                data = self._post_chat(
                    f"{base_url}/chat/completions", body, api_key, timeout_s
                )
                choices = data.get("choices") or []
                if not choices:
                    raise ValueError("response has no choices")
                message = choices[0].get("message") or {}
                text = str(
                    message.get("content") or message.get("reasoning_content") or ""
                ).strip()
                if not text:
                    raise ValueError("response has empty content")
                response = LLMResponse(
                    text=text,
                    tier=model_cfg.get("tier", "strong"),
                    model=model_cfg.get("model", ""),
                    used_network=True,
                )
                self._cache[cache_key] = response
                return response
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", "replace")[:300]
                except Exception:
                    detail = ""
                last_error = f"HTTP {exc.code}: {detail}".strip()
                if exc.code in {400, 401, 403, 404}:
                    break
            except Exception as exc:  # network/timeout/parse errors
                last_error = f"{type(exc).__name__}: {exc}"[:300]
            if attempt + 1 < attempts:
                time.sleep(0.5 * (attempt + 1))
        if budget_exhausted:
            note = f"request budget exhausted ({self._requests}/{max_requests})"
            last_error = f"{last_error}; {note}" if last_error else note
        response = FakeLLM(self.config).generate(task, payload)
        response.error = last_error
        sys.stderr.write(
            f"[eoeg.llm] {task} ({model_cfg.get('model', '')}) API call failed: "
            f"{last_error}; using deterministic fallback\n"
        )
        self._cache[cache_key] = response
        return response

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
