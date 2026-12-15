"""YAML configuration loading with CLI override support."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_PATH = Path("eoeg/config.yaml")
PACKAGE_CONFIG_PATH = Path(__file__).with_name("default_config.yaml")


DEFAULT_CONFIG: dict[str, Any] = {
    "project": "EOEG-Agent",
    "framework": "ardupilot",
    "models": {
        "planner": {"tier": "strong", "model": "deepseek-v4-pro"},
        "refiner": {"tier": "strong", "model": "deepseek-v4-pro"},
        "evidence_classifier": {"tier": "cheap", "model": "deepseek-flash"},
        "verifier_explainer": {"tier": "cheap", "model": "deepseek-flash"},
    },
    "evidence": {
        "window": 8,
        "max_iterations": 6,
        "notification_patterns": [
            "invalidate",
            "notify",
            "home_changed",
            "on_home_change",
            "fence.*(update|recheck|notify|invalidate)",
        ],
        "read_only_instrumentation": False,
    },
    "oracle": {"supported_modes": ["home_boundary_breach", "stale_read_observed"]},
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


def load_config(
    path: str | Path | None = None,
    overrides: dict[str, Any] | None = None,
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


def written_config_copy(cfg: dict[str, Any], out_path: str | Path) -> Path:
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(cfg, sort_keys=True), encoding="utf-8")
    return path
