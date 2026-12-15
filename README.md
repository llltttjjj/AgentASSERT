# EOEG-Agent

Self-contained agent package for mining and SITL-verifying cross-module
state-logic vulnerabilities in ArduPilot.

## Layout

```text
src/eoeg/                 Core package and CLI (7 subcommands)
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

`codeql-build`, `codeql-extract`, `build-scg`, `audit`, `verify`, `report`,
and `run-pipeline`. Use `python -m eoeg <subcommand> --help` for options.

## Ablations

- `--disable-A` disables the deterministic evidence-sufficiency gate.
- `--disable-B` disables compiled-oracle deterministic evaluation.
- `--llm-as-verifier` lets the LLM judge verdicts (uses `FakeLLM` without API keys).
