"""Optional CodeQL static extraction backend.

Self-written queries under ``eoeg/codeql/queries`` produce SARIF that is parsed
into the same EvidenceRecord schema as the deterministic offline scanner.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from . import knowledge
from .models import EvidenceRecord, make_evidence_id

DEFAULT_QUERIES_DIR = Path(__file__).resolve().parents[2] / "eoeg" / "codeql" / "queries"


def _fallback_queries_dir() -> Path:
    if DEFAULT_QUERIES_DIR.exists():
        return DEFAULT_QUERIES_DIR
    return Path("eoeg/codeql/queries")


def build_database(
    repo_root: str | Path,
    db_path: str | Path,
    *,
    timeout_s: int = 3600,
    codeql_bin: str = "codeql",
) -> dict[str, Any]:
    db = Path(db_path)
    db.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        codeql_bin, "database", "create", str(db),
        "--language=cpp", f"--source-root={Path(repo_root).resolve()}",
        "--build-mode=none", "--overwrite",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            "codeql database create failed: " + (proc.stderr or proc.stdout)[-2000:]
        )
    return {"db": str(db), "command": cmd, "returncode": proc.returncode}


def run_queries(
    db_path: str | Path,
    *,
    queries_dir: str | Path | None = None,
    sarif_path: str | Path | None = None,
    timeout_s: int = 3600,
    codeql_bin: str = "codeql",
) -> dict[str, Any]:
    queries = Path(queries_dir) if queries_dir else _fallback_queries_dir()
    sarif = Path(sarif_path) if sarif_path else Path(db_path).with_suffix(".sarif")
    sarif.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        codeql_bin, "database", "analyze", str(db_path), str(queries),
        "--format=sarif-latest", f"--output={sarif}", "--rerun-tasks",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            "codeql database analyze failed: " + (proc.stderr or proc.stdout)[-2000:]
        )
    return {"sarif": str(sarif), "command": cmd, "returncode": proc.returncode}


def _read_line(root: Path | None, rel: str, line: int) -> str:
    if root is None or not rel or line <= 0:
        return ""
    path = root / rel
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[line - 1].strip() if line <= len(lines) else ""
    except OSError:
        return ""


def _snippet(result: dict[str, Any], root: Path | None, rel: str, line: int) -> str:
    loc = ((result.get("locations") or [{}])[0].get("physicalLocation") or {})
    snippet = (loc.get("snippet") or {}).get("text", "")
    if snippet:
        return snippet.strip().splitlines()[0][:400]
    return _read_line(root, rel, line)[:400]


def _classify_rule(rule_id: str, query_name: str) -> str:
    blob = f"{rule_id} {query_name}".lower()
    if "mavcmdentry" in blob or "mav-cmd" in blob or "mav_cmd" in blob:
        return "command"
    if "statewritesink" in blob or "state-write" in blob or "write_sink" in blob:
        return "write"
    if "statereadconsumer" in blob or "state-read" in blob or "read_consumer" in blob:
        return "read"
    return ""


def parse_sarif(
    sarif_path: str | Path,
    source_root: str | Path | None = None,
) -> list[EvidenceRecord]:
    """Parse SARIF results from the EOEG CodeQL queries into EvidenceRecords."""
    root = Path(source_root) if source_root else None
    data = json.loads(Path(sarif_path).read_text(encoding="utf-8"))
    records: dict[str, EvidenceRecord] = {}
    for run in data.get("runs", []):
        rules = {
            r.get("id", ""): r for r in (run.get("tool", {}).get("driver", {}).get("rules") or [])
        }
        for result in run.get("results", []):
            rule_id = result.get("ruleId", "")
            rule = rules.get(rule_id, {})
            query_name = (
                rule.get("name")
                or (rule.get("properties") or {}).get("queryName")
                or rule_id
            )
            direction = _classify_rule(rule_id, query_name)
            if not direction:
                continue
            locations = result.get("locations") or []
            if not locations:
                continue
            phys = locations[0].get("physicalLocation") or {}
            artifact = phys.get("artifactLocation") or {}
            uri = str(artifact.get("uri") or artifact.get("index") or "").strip()
            if uri.startswith("file://"):
                uri = uri[len("file://"):]
            rel = uri.lstrip("/") if uri.startswith("/") else uri
            line = int(((phys.get("region") or {}).get("startLine")) or 0)
            if not rel:
                continue
            module = knowledge.module_for_path(rel)
            command = ""
            state = ""
            if direction == "command":
                command = "MAV_CMD_DO_SET_HOME"
                state = knowledge.state_for_command(command)
            elif direction == "write":
                state = "ahrs_home"
                for cmd, info in knowledge.COMMANDS.items():
                    if info.get("state") == state:
                        command = cmd
                        break
            elif direction == "read":
                if module not in knowledge.READER_MODULE_FILES:
                    continue
                state = "ahrs_home"
                for cmd, info in knowledge.COMMANDS.items():
                    if info.get("state") == state:
                        command = cmd
                        break
            snippet = _snippet(result, root, rel, line)
            symbol = str((rule.get("properties") or {}).get("symbol", ""))
            rid = make_evidence_id(command, state, direction, rel, line, query_name, symbol)
            records[rid] = EvidenceRecord(
                record_id=rid,
                command=command,
                state=state,
                direction=direction,
                file=rel,
                line=line,
                snippet=snippet,
                codeql_query_name=query_name,
                symbol=symbol,
                module=module,
                metadata={
                    "query": rule_id,
                    "message": result.get("message", {}).get("text", ""),
                    "source": "codeql",
                },
            )
    return sorted(records.values(), key=lambda r: (r.file, r.line, r.direction, r.record_id))


def extract_codeql_evidence(
    repo_root: str | Path,
    *,
    db_path: str | Path | None = None,
    sarif_path: str | Path | None = None,
    queries_dir: str | Path | None = None,
    rebuild_db: bool = False,
    timeout_s: int = 3600,
) -> list[EvidenceRecord]:
    """Build DB if needed, run EOEG CodeQL queries, and parse SARIF records."""
    repo = Path(repo_root).resolve()
    db = Path(db_path) if db_path else repo.parent / "eoeg_codeql_db"
    if rebuild_db or not db.exists():
        build_database(repo, db, timeout_s=timeout_s)
    sarif = Path(sarif_path) if sarif_path else db.with_suffix(".sarif")
    run_queries(db, queries_dir=queries_dir, sarif_path=sarif, timeout_s=timeout_s)
    return parse_sarif(sarif, source_root=repo)

