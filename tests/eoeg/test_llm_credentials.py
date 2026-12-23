"""API key resolution from workspace config.yaml and OpenAI-compatible client."""

from __future__ import annotations

import io
import json
import urllib.error

import yaml

from eoeg.config import (
    DISABLE_EXTERNAL_LLM_ENV,
    load_config,
    load_external_llm_config,
    redact_llm_credentials,
    written_config_copy,
)
from eoeg.discover import discover_knowledge
from eoeg.llm import OpenAICompatibleLLM, make_llm

STRONG_KEY = "test-strong-key-123"
CHEAP_KEY = "test-cheap-key-456"


def _write_external_config(path):
    payload = {
        "llm": {
            "tool_model": {
                "provider": "openai",
                "base_url": "https://cheap.example/v1/",
                "model": "cheap-model",
                "api_key": CHEAP_KEY,
            },
            "reasoning_model": {
                "provider": "openai",
                "base_url": "https://strong.example/v1/",
                "model": "strong-model",
                "api_key": STRONG_KEY,
            },
        }
    }
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    return path


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _chat_payload(content):
    return {"choices": [{"message": {"content": content}}]}


def test_load_config_injects_keys_from_external_config(tmp_path, monkeypatch):
    monkeypatch.delenv(DISABLE_EXTERNAL_LLM_ENV, raising=False)
    external = _write_external_config(tmp_path / "config.yaml")
    cfg = load_config(llm_config_path=external)
    models = cfg["models"]
    assert models["planner"]["api_key"] == STRONG_KEY
    assert models["refiner"]["api_key"] == STRONG_KEY
    assert models["evidence_classifier"]["api_key"] == CHEAP_KEY
    assert models["verifier_explainer"]["api_key"] == CHEAP_KEY
    # Explicit EOEG endpoint/model definitions are not overwritten.
    assert models["planner"]["base_url"] == "https://api.deepseek.com"
    assert models["planner"]["model"] == "deepseek-v4-pro"


def test_load_config_fills_missing_endpoint_fields(tmp_path, monkeypatch):
    monkeypatch.delenv(DISABLE_EXTERNAL_LLM_ENV, raising=False)
    external = _write_external_config(tmp_path / "config.yaml")
    cfg = load_config(
        overrides={"models": {"planner": {"tier": "strong", "base_url": "", "model": ""}}},
        llm_config_path=external,
    )
    planner = cfg["models"]["planner"]
    assert planner["api_key"] == STRONG_KEY
    assert planner["base_url"] == "https://strong.example/v1"
    assert planner["model"] == "strong-model"


def test_load_config_auto_detects_cwd_config_yaml(tmp_path, monkeypatch):
    monkeypatch.delenv(DISABLE_EXTERNAL_LLM_ENV, raising=False)
    _write_external_config(tmp_path / "config.yaml")
    monkeypatch.chdir(tmp_path)
    cfg = load_config()
    assert cfg["models"]["planner"]["api_key"] == STRONG_KEY
    assert cfg["models"]["evidence_classifier"]["api_key"] == CHEAP_KEY


def test_disable_switch_blocks_external_keys(tmp_path):
    external = _write_external_config(tmp_path / "config.yaml")
    assert load_external_llm_config(external) == {}
    cfg = load_config(llm_config_path=external)
    assert "api_key" not in cfg["models"]["planner"]
    assert OpenAICompatibleLLM(cfg)._api_key(cfg["models"]["planner"]) == ""


def test_env_var_takes_precedence_over_config_key(tmp_path, monkeypatch):
    monkeypatch.delenv(DISABLE_EXTERNAL_LLM_ENV, raising=False)
    external = _write_external_config(tmp_path / "config.yaml")
    cfg = load_config(llm_config_path=external)
    llm = OpenAICompatibleLLM(cfg)
    assert llm._api_key(llm._model_cfg("planner")) == STRONG_KEY
    assert llm._api_key(llm._model_cfg("classify")) == CHEAP_KEY
    monkeypatch.setenv("EOEG_STRONG_API_KEY", "env-strong")
    monkeypatch.setenv("EOEG_CHEAP_API_KEY", "env-cheap")
    assert llm._api_key(llm._model_cfg("planner")) == "env-strong"
    assert llm._api_key(llm._model_cfg("classify")) == "env-cheap"


def test_generate_sends_bearer_key_uses_tier_model_and_caches(
    tmp_path, monkeypatch
):
    monkeypatch.delenv(DISABLE_EXTERNAL_LLM_ENV, raising=False)
    external = _write_external_config(tmp_path / "config.yaml")
    cfg = load_config(llm_config_path=external)
    calls = []

    def fake_urlopen(req, timeout=None):
        body = json.loads(req.data.decode("utf-8"))
        calls.append(
            {
                "url": req.full_url,
                "auth": req.get_header("Authorization"),
                "model": body["model"],
                "timeout": timeout,
            }
        )
        return _FakeResponse(_chat_payload('{"states": []}'))

    monkeypatch.setattr("eoeg.llm.urllib.request.urlopen", fake_urlopen)
    llm = make_llm(cfg)
    first = llm.generate("discover_knowledge", {"instructions": "json please"})
    assert first.used_network is True
    assert first.error == ""
    assert first.tier == "strong"
    assert first.model == "deepseek-v4-pro"
    second = llm.generate("discover_knowledge", {"instructions": "json please"})
    assert second.text == first.text
    assert len(calls) == 1
    assert calls[0]["url"] == "https://api.deepseek.com/chat/completions"
    assert calls[0]["auth"] == f"Bearer {STRONG_KEY}"
    assert calls[0]["model"] == "deepseek-v4-pro"
    cheap = llm.generate("classify", {"text": "x"})
    assert cheap.used_network is True
    assert len(calls) == 2
    assert calls[1]["auth"] == f"Bearer {CHEAP_KEY}"
    assert calls[1]["model"] == "deepseek-flash"


def test_auth_failure_falls_back_with_error_and_warning(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.delenv(DISABLE_EXTERNAL_LLM_ENV, raising=False)
    external = _write_external_config(tmp_path / "config.yaml")
    cfg = load_config(llm_config_path=external)
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(1)
        raise urllib.error.HTTPError(
            req.full_url,
            401,
            "Unauthorized",
            {},
            io.BytesIO(b'{"error": "invalid api key"}'),
        )

    monkeypatch.setattr("eoeg.llm.urllib.request.urlopen", fake_urlopen)
    llm = make_llm(cfg)
    response = llm.generate("discover_knowledge", {"instructions": "x"})
    assert response.used_network is False
    assert "HTTP 401" in response.error
    assert json.loads(response.text) == {"states": []}
    assert len(calls) == 1  # 401 is non-retryable
    assert "API call failed" in capsys.readouterr().err


def test_transient_error_is_retried_once(tmp_path, monkeypatch):
    monkeypatch.delenv(DISABLE_EXTERNAL_LLM_ENV, raising=False)
    external = _write_external_config(tmp_path / "config.yaml")
    cfg = load_config(llm_config_path=external)
    calls = []
    monkeypatch.setattr("eoeg.llm.time.sleep", lambda _seconds: None)

    def fake_urlopen(req, timeout=None):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.URLError("temporary network failure")
        return _FakeResponse(_chat_payload('{"states": []}'))

    monkeypatch.setattr("eoeg.llm.urllib.request.urlopen", fake_urlopen)
    response = make_llm(cfg).generate("discover_knowledge", {"instructions": "x"})
    assert response.used_network is True
    assert response.error == ""
    assert len(calls) == 2


def test_written_config_copy_redacts_api_keys(tmp_path, monkeypatch):
    monkeypatch.delenv(DISABLE_EXTERNAL_LLM_ENV, raising=False)
    external = _write_external_config(tmp_path / "config.yaml")
    cfg = load_config(llm_config_path=external)
    out = written_config_copy(cfg, tmp_path / "copy.yaml")
    text = out.read_text(encoding="utf-8")
    assert STRONG_KEY not in text
    assert CHEAP_KEY not in text
    assert "<redacted>" in text
    # The in-memory config is not mutated by redaction.
    assert cfg["models"]["planner"]["api_key"] == STRONG_KEY
    assert redact_llm_credentials(cfg)["models"]["planner"]["api_key"] == "<redacted>"


def test_discover_knowledge_uses_credentials_from_config(
    tmp_path, mini_repo, monkeypatch
):
    monkeypatch.delenv(DISABLE_EXTERNAL_LLM_ENV, raising=False)
    external = _write_external_config(tmp_path / "config.yaml")
    cfg = load_config(llm_config_path=external)
    seen_auth = []

    def fake_urlopen(req, timeout=None):
        seen_auth.append(req.get_header("Authorization"))
        return _FakeResponse(_chat_payload('{"states": []}'))

    monkeypatch.setattr("eoeg.llm.urllib.request.urlopen", fake_urlopen)
    report = discover_knowledge(mini_repo, cfg)
    assert report["llm"]["used_network"] is True
    assert report["llm"]["error"] == ""
    assert report["accepted"] == []
    assert seen_auth == [f"Bearer {STRONG_KEY}"]


def test_cli_parser_accepts_llm_config_flag():
    from eoeg.cli import build_parser

    args = build_parser().parse_args(
        ["discover", "--llm-config", "/tmp/workspace-config.yaml"]
    )
    assert args.llm_config == "/tmp/workspace-config.yaml"


def test_request_budget_caps_network_calls(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv(DISABLE_EXTERNAL_LLM_ENV, raising=False)
    external = _write_external_config(tmp_path / "config.yaml")
    cfg = load_config(llm_config_path=external)
    cfg["llm"]["max_requests"] = 2
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(req.full_url)
        return _FakeResponse(_chat_payload('{"states": []}'))

    monkeypatch.setattr("eoeg.llm.urllib.request.urlopen", fake_urlopen)
    llm = make_llm(cfg)
    assert llm.request_count == 0
    first = llm.generate("discover_knowledge", {"instructions": "1"})
    second = llm.generate("discover_knowledge", {"instructions": "2"})
    third = llm.generate("discover_knowledge", {"instructions": "3"})
    assert first.used_network is True and second.used_network is True
    assert len(calls) == 2
    assert llm.request_count == 2
    assert third.used_network is False
    assert "request budget exhausted" in third.error
    assert json.loads(third.text) == {"states": []}
    assert "API call failed" in capsys.readouterr().err

