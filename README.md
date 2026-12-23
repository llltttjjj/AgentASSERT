# EOEG-Agent

Self-contained agent package for mining and SITL-verifying cross-module
state-logic vulnerabilities in ArduPilot.

## Layout

```text
src/eoeg/                 Core package and CLI (8 subcommands)
tests/eoeg/               Unit, oracle, SITL-mock, CLI and end-to-end tests
eoeg/config.yaml          Default YAML configuration
eoeg/codeql/queries/      CodeQL queries for command entry, write sink, read consumer
eoeg/                     Generated evidence store, SCG, audit, verdicts and report
```

## Install

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

## Run tests

```bash
PYTHONPATH=src .venv/bin/python -m pytest tests/eoeg -q
```

## LLM API keys

EOEG resolves credentials for every entry under `models` in this order:

1. the environment variable named by `models.<name>.api_key_env`
   (`EOEG_STRONG_API_KEY` for planner/refiner, `EOEG_CHEAP_API_KEY` for
   evidence_classifier/verifier_explainer);
2. `models.<name>.api_key` in `eoeg/config.yaml`;
3. the workspace `config.yaml` (auto-detected from `./config.yaml`,
   `../config.yaml` or the repository root): strong tier uses
   `llm.reasoning_model.api_key`, cheap tier uses `llm.tool_model.api_key`.

```bash
# auto-detected: run from AgentASSERT/, where ../config.yaml is the workspace config
PYTHONPATH=src .venv/bin/python -m eoeg discover --repo ../reference/ardupilot

# or point at an explicit file (also via EOEG_LLM_CONFIG=/path/to/config.yaml)
PYTHONPATH=src .venv/bin/python -m eoeg discover \
  --repo ../reference/ardupilot --llm-config /path/to/config.yaml

# force the offline deterministic FakeLLM even when config.yaml is present
EOEG_DISABLE_EXTERNAL_LLM=1 PYTHONPATH=src .venv/bin/python -m eoeg run-pipeline \
  --repo ../reference/ardupilot --no-human-evidence --sitl-mode mock
```

If an API call fails, EOEG logs the reason to stderr, records it in
`LLMResponse.error` and falls back to `FakeLLM`. Config copies written to disk
redact inline API keys.

## Run the pipeline (mock SITL, no human evidence)

```bash
PYTHONPATH=src .venv/bin/python -m eoeg run-pipeline \
  --repo ../reference/ardupilot \
  --no-human-evidence \
  --sitl-mode mock
```

Outputs are written to default paths under `eoeg/`:

- `eoeg/evidence_store.sqlite`
- `eoeg/scg.sqlite`
- `eoeg/audit.jsonl`
- `eoeg/verdicts.jsonl`
- `eoeg/report.md`
- `eoeg/run/<finding_id>/oracle_experiment.py`

## CLI subcommands

`codeql-build`, `codeql-extract`, `build-scg`, `audit`, `discover`, `verify`,
`report`, and `run-pipeline`. Use `python -m eoeg <subcommand> --help` for options.

## LLM-assisted discovery (opt-in)

`discover` uses the configured LLM to broaden the audited surface while keeping
every gate deterministic:

- knowledge proposals (new state/command/reader entries) are accepted only when
  every symbol, field, regex, command and reader module is found in source;
  accepted entries are persisted as an overlay bound to `file:line` evidence;
- candidate hypotheses are accepted only when bound to existing EvidenceStore
  `record_id`s (unbound/hallucinated items are dropped);
- oracle drafts use the closed rule vocabulary in `oracle_compiler` and are
  compiled deterministically; drafted new modes are opt-in via
  `discover.use_drafted_oracles`.

```bash
PYTHONPATH=src .venv/bin/python -m eoeg discover \
  --repo ../reference/ardupilot --scg eoeg/scg.sqlite
# or run the whole flow with discovery enabled:
PYTHONPATH=src .venv/bin/python -m eoeg run-pipeline \
  --repo ../reference/ardupilot --discover --no-human-evidence --sitl-mode mock
```

Outputs go to `eoeg/discover/{knowledge.json,oracles.json,candidates.jsonl}`.
Without API keys the pipeline transparently falls back to the deterministic
`FakeLLM` (empty proposals), so existing V1 verification results are unchanged.
LLM output never decides evidence sufficiency, notification classification,
oracle evaluation or the final verdict.

## Ablations

- `--disable-A` disables the deterministic evidence-sufficiency gate.
- `--disable-B` disables compiled-oracle deterministic evaluation.
- `--llm-as-verifier` lets the LLM judge verdicts (uses `FakeLLM` without API keys).
