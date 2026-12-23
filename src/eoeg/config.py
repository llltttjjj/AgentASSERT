"""YAML configuration loading with CLI override support."""

from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_PATH = Path("eoeg/config.yaml")
PACKAGE_CONFIG_PATH = Path(__file__).with_name("default_config.yaml")
EXTERNAL_LLM_CONFIG_ENV = "EOEG_LLM_CONFIG"
DISABLE_EXTERNAL_LLM_ENV = "EOEG_DISABLE_EXTERNAL_LLM"
# Root workspace config.yaml (drone-audit-agent) exposes two OpenAI-compatible
# models; EOEG's strong tier maps to reasoning_model and cheap tier to
# tool_model.  Set EOEG_DISABLE_EXTERNAL_LLM=1 to force the offline FakeLLM.
_EXTERNAL_TIER_KEYS = {"strong": "reasoning_model", "cheap": "tool_model"}


DEFAULT_CONFIG: dict[str, Any] = {
    "project": "EOEG-Agent",
    "framework": "ardupilot",
    "models": {
        "planner": {"tier": "strong", "model": "deepseek-v4-pro", "timeout_s": 180},
        "refiner": {"tier": "strong", "model": "deepseek-v4-pro", "timeout_s": 180},
        "evidence_classifier": {"tier": "cheap", "model": "deepseek-flash", "timeout_s": 60},
        "verifier_explainer": {"tier": "cheap", "model": "deepseek-flash", "timeout_s": 60},
    },
    "evidence": {
        "window": 8,
        "max_iterations": 6,
        "notification_patterns": [
            "invalidate",
            "(?<![A-Za-z0-9_])notify",
            "home_changed",
            "on_home_change",
            "fence.*(update|recheck|notify|invalidate)",
        ],
        "read_only_instrumentation": False,
    },
    "oracle": {"supported_modes": ["home_boundary_breach", "stale_read_observed"]},
    "llm": {"max_requests": 0},
    "discover": {
        "enabled": False,
        "max_files": 4000,
        "path_filters": [],
        "max_candidates": 12,
        "max_pairs": 8,
        "max_hypotheses": 12,
        "use_drafted_oracles": False,
    },
    "sitl": {
        "mode": "mock",
        "timeout_s": 120,
        "connection": "tcp:127.0.0.1:5760",
        "fence_type": 6,
        "fence_action": 1,
        "fence_radius_m": 60.0,
        "altitude_m": 30.0,
        "new_home_east_m": 100.0,
        "new_home_north_m": 0.0,
        "test_point_east_m": -50.0,
        "test_point_north_m": 0.0,
        "position_tolerance_m": 2.0,
    },
    "ablation": {"disable_A": False, "disable_B": False, "llm_as_verifier": False},
    "trace": {"output_path": "eoeg/run/trace.jsonl"},
    "paths": {
        "codeql_db": "eoeg/codeql_db",
        "evidence_store": "eoeg/evidence_store.sqlite",
        "scg": "eoeg/scg.sqlite",
        "audit": "eoeg/audit.jsonl",
        "verdicts": "eoeg/verdicts.jsonl",
        "report": "eoeg/report.md",
        "work_dir": "eoeg/run",
        "knowledge_overlay": "eoeg/discover/knowledge.json",
        "oracle_drafts": "eoeg/discover/oracles.json",
        "candidates": "eoeg/discover/candidates.jsonl",
    },
    "pipeline": {"use_codeql": False, "framework": "ardupilot"},
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def resolve_config_path(path: str | Path | None = None) -> Path | None:
    if path is not None:
        candidate = Path(path)
        return candidate if candidate.exists() else None
    for candidate in (DEFAULT_CONFIG_PATH, PACKAGE_CONFIG_PATH):
        if candidate.exists():
            return candidate
    return None


def _external_llm_disabled() -> bool:
    return os.environ.get(DISABLE_EXTERNAL_LLM_ENV, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def resolve_external_llm_config_path(path: str | Path | None = None) -> Path | None:
    """Locate the workspace ``config.yaml`` that stores LLM credentials.

    Order: explicit path, ``EOEG_LLM_CONFIG``, ``config.yaml`` in the current
    directory, in the parent directory, then the repository root relative to
    this package (``<repo>/AgentASSERT/src/eoeg/config.py`` -> ``<repo>/config.yaml``).
    """
    candidates: list[Path] = []
    if path is not None:
        candidates.append(Path(path).expanduser())
    env_path = os.environ.get(EXTERNAL_LLM_CONFIG_ENV, "").strip()
    if env_path:
        candidates.append(Path(env_path).expanduser())
    candidates.extend(
        [
            Path.cwd() / "config.yaml",
            Path.cwd().parent / "config.yaml",
            Path(__file__).resolve().parents[3] / "config.yaml",
        ]
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def load_external_llm_config(
    path: str | Path | None = None,
) -> dict[str, dict[str, str]]:
    """Read ``llm.reasoning_model`` / ``llm.tool_model`` from workspace config.yaml.

    Returns a ``{"strong": {...}, "cheap": {...}}`` mapping for entries that
    carry a non-empty ``api_key``.  Returns ``{}`` when the env switch
    ``EOEG_DISABLE_EXTERNAL_LLM`` is set or no external config is found.
    """
    if _external_llm_disabled():
        return {}
    cfg_path = resolve_external_llm_config_path(path)
    if cfg_path is None:
        return {}
    try:
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}
    llm_section = raw.get("llm") or {}
    if not isinstance(llm_section, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for tier, key in _EXTERNAL_TIER_KEYS.items():
        entry = llm_section.get(key) or {}
        if not isinstance(entry, dict):
            continue
        api_key = str(entry.get("api_key") or "").strip()
        if not api_key:
            continue
        out[tier] = {
            "provider": str(entry.get("provider") or "openai"),
            "base_url": str(entry.get("base_url") or "").rstrip("/"),
            "model": str(entry.get("model") or ""),
            "api_key": api_key,
        }
    return out


def _tier_of_model(task: str, model_cfg: dict[str, Any]) -> str:
    tier = str(model_cfg.get("tier") or "").strip().lower()
    if tier:
        return tier
    return "strong" if task in {"planner", "refiner"} else "cheap"


def apply_external_llm_credentials(
    cfg: dict[str, Any],
    external: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Fill missing model credentials from the workspace config.yaml.

    Existing values in ``cfg['models'][task]`` win; nothing is overwritten.
    Environment variables named by ``api_key_env`` are still resolved later in
    ``llm.OpenAICompatibleLLM._api_key`` and take precedence over this value.
    """
    if external is None:
        external = load_external_llm_config()
    if not external:
        return cfg
    models = cfg.get("models")
    if not isinstance(models, dict):
        return cfg
    for task, model_cfg in models.items():
        if not isinstance(model_cfg, dict):
            continue
        source = external.get(_tier_of_model(task, model_cfg))
        if not source:
            continue
        if not str(model_cfg.get("api_key") or "").strip():
            model_cfg["api_key"] = source["api_key"]
        for field in ("base_url", "model"):
            if not str(model_cfg.get(field) or "").strip() and source.get(field):
                model_cfg[field] = source[field]
    return cfg


def load_config(
    path: str | Path | None = None,
    overrides: dict[str, Any] | None = None,
    *,
    llm_config_path: str | Path | None = None,
    with_llm_credentials: bool = True,
) -> dict[str, Any]:
    resolved = resolve_config_path(path)
    if path is not None and resolved is None:
        raise FileNotFoundError(f"config not found: {path}")
    raw: dict[str, Any] = {}
    if resolved is not None:
        raw = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
    cfg = _deep_merge(DEFAULT_CONFIG, raw)
    if overrides:
        cfg = _deep_merge(cfg, overrides)
    if with_llm_credentials:
        apply_external_llm_credentials(cfg, load_external_llm_config(llm_config_path))
    return cfg


def apply_ablation_overrides(
    cfg: dict[str, Any],
    *,
    disable_A: bool | None = None,
    disable_B: bool | None = None,
    llm_as_verifier: bool | None = None,
    sitl_mode: str | None = None,
) -> dict[str, Any]:
    """Return a copy of ``cfg`` with explicit ablation/SITL CLI switches applied."""
    out = copy.deepcopy(cfg)
    ablation = out.setdefault("ablation", {})
    if disable_A is not None:
        ablation["disable_A"] = bool(disable_A)
    if disable_B is not None:
        ablation["disable_B"] = bool(disable_B)
    if llm_as_verifier is not None:
        ablation["llm_as_verifier"] = bool(llm_as_verifier)
    if sitl_mode is not None:
        out.setdefault("sitl", {})["mode"] = sitl_mode
    return out


def redact_llm_credentials(cfg: dict[str, Any]) -> dict[str, Any]:
    """Return a deep copy of ``cfg`` with inline API keys removed."""
    out = copy.deepcopy(cfg)
    models = out.get("models")
    if isinstance(models, dict):
        for model_cfg in models.values():
            if isinstance(model_cfg, dict) and "api_key" in model_cfg:
                if str(model_cfg.get("api_key") or "").strip():
                    model_cfg["api_key"] = "<redacted>"
    return out


def written_config_copy(cfg: dict[str, Any], out_path: str | Path) -> Path:
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(redact_llm_credentials(cfg), sort_keys=True),
        encoding="utf-8",
    )
    return path
