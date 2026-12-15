"""Independent deterministic source scanner for ArduPilot state contracts.

This is NOT a replacement for CodeQL: the primary static layer is the custom
CodeQL query suite under ``eoeg/codeql/queries``.  When a CodeQL database is not
available (offline/CI), this scanner provides the same EvidenceStore schema by
locating symbolic call sites in source.  It never hardcodes file:line positions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import knowledge
from .models import EvidenceRecord, make_evidence_id

FUNC_HEADER_RE = re.compile(
    r"^\s*(?:template\s*<[^>]*>\s*)?"
    r"(?:(?:static|inline|virtual|const|extern|constexpr)\s+)*"
    r"[\w:<>,\*&\s]+?\s+"
    r"([A-Za-z_]\w*(?:::[A-Za-z_]\w*)+)\s*\("
)


@dataclass
class FunctionSpan:
    name: str
    start_line: int  # 1-based
    end_line: int    # 1-based


def _read_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def index_functions(lines: list[str]) -> list[FunctionSpan]:
    """Lightweight brace-matching function index for C++ source files."""
    spans: list[FunctionSpan] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()
        if (
            "::" in line
            and "(" in line
            and not stripped.startswith("//")
            and not stripped.startswith("*")
            and not stripped.endswith(";")
        ):
            match = FUNC_HEADER_RE.match(line)
            if match:
                # Find the opening brace within the next few lines.
                brace_line = None
                depth = 0
                started = False
                end_line = None
                for j in range(i, n):
                    segment = re.sub(r"//.*$", "", lines[j])
                    if not started and "{" in segment:
                        started = True
                        brace_line = j
                    if started:
                        depth += segment.count("{") - segment.count("}")
                        if depth <= 0 and brace_line is not None and j >= brace_line:
                            end_line = j
                            break
                    elif ";" in segment and "{" not in segment:
                        break
                if brace_line is not None and end_line is not None:
                    spans.append(
                        FunctionSpan(
                            name=match.group(1),
                            start_line=i + 1,
                            end_line=end_line + 1,
                        )
                    )
                    i = end_line + 1
                    continue
        i += 1
    return spans


def enclosing_function(spans: list[FunctionSpan], line_no: int) -> FunctionSpan | None:
    for span in spans:
        if span.start_line <= line_no <= span.end_line:
            return span
    return None


def _find_file(root: Path, candidates: list[str], fallback_name: str | None = None) -> Path | None:
    for rel in candidates:
        path = root / rel
        if path.exists():
            return path
    if fallback_name:
        for top in sorted(p for p in root.iterdir() if p.is_dir()):
            if top.name in {"modules", "build", ".git"}:
                continue
            for sub in ("", "libraries"):
                candidate = top / sub / fallback_name if sub else top / fallback_name
                if candidate.exists():
                    return candidate
    return None


def _commands_for_state(state: str) -> list[str]:
    return [c for c, info in knowledge.COMMANDS.items() if info.get("state") == state]


def extract_source_evidence(repo_root: str | Path) -> list[EvidenceRecord]:
    """Extract command/write/read/bridge evidence records from ArduPilot source."""
    root = Path(repo_root).resolve()
    records: dict[str, EvidenceRecord] = {}

    def add(
        *,
        command: str,
        state: str,
        direction: str,
        rel_file: str,
        line: int,
        snippet: str,
        query: str,
        symbol: str = "",
        module: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        meta = dict(metadata or {})
        meta.setdefault("extractor", "eoeg.source_scan.v1")
        record_id = make_evidence_id(
            command, state, direction, rel_file, line, query, symbol
        )
        records[record_id] = EvidenceRecord(
            record_id=record_id, command=command, state=state,
            direction=direction, file=rel_file, line=line,
            snippet=snippet.strip(), codeql_query_name=query,
            symbol=symbol, module=module, metadata=meta,
        )

    # 1. MAVLink command dispatch entries (MavCmdEntry equivalent)
    gcs_path = _find_file(
        root, ["libraries/GCS_MAVLink/GCS_Common.cpp"], fallback_name="GCS_Common.cpp"
    )
    handlers: list[tuple[str, str]] = []
    if gcs_path is not None and gcs_path.exists():
        rel = gcs_path.relative_to(root).as_posix()
        lines = _read_lines(gcs_path)
        spans = index_functions(lines)
        for idx, line in enumerate(lines):
            m = re.search(r"\bcase\s+(MAV_CMD_\w+)\s*:", line)
            if not m:
                continue
            command = m.group(1)
            state = knowledge.state_for_command(command)
            if not state:
                continue
            line_no = idx + 1
            enclosing = enclosing_function(spans, line_no)
            if enclosing is None or "handle_command" not in enclosing.name:
                continue
            handler = ""
            for look in range(idx, min(len(lines), idx + 12)):
                hm = re.search(r"\b(handle_command_\w+)\s*\(", lines[look])
                if hm:
                    handler = hm.group(1)
                    break
            handler = handler or knowledge.COMMANDS.get(command, {}).get("handler_hint", "")
            add(
                command=command, state=state, direction="command",
                rel_file=rel, line=line_no, snippet=line,
                query="MavCmdEntry", symbol=enclosing.name, module="GCS_MAVLink",
                metadata={
                    "kind": "command_dispatch", "stage": 0,
                    "handler": handler, "command": command,
                },
            )
            handlers.append((command, handler))

        # 2. Handler -> vehicle set_home call (bridge: direct_call)
        seen_handlers: set[str] = set()
        for command, handler in handlers:
            if not handler or handler in seen_handlers:
                continue
            seen_handlers.add(handler)
            state = knowledge.state_for_command(command)
            for span in spans:
                if span.name.split("::")[-1] != handler:
                    continue
                for offset in range(span.start_line, span.end_line + 1):
                    bline = lines[offset - 1]
                    code = re.sub(r"//.*$", "", bline)
                    if not re.search(r"\bset_home\s*\(", code):
                        continue
                    prefix = code.split("(", 1)[0]
                    if "::" in prefix or re.search(
                        r"\b(?:bool|void|int|MAV_RESULT)\s+set_home\b", code
                    ):
                        continue
                    add(
                        command=command, state=state, direction="bridge",
                        rel_file=rel, line=offset, snippet=bline,
                        query="StateWriteSink", symbol=span.name, module="GCS_MAVLink",
                        metadata={
                            "kind": "direct_call", "callee": "set_home",
                            "stage": 1, "command": command,
                        },
                    )

    # 3. Vehicle set_home implementations -> AP_AHRS::set_home (bridge)
    vehicle_command_files: list[Path] = []
    if root.exists():
        for top in sorted(p for p in root.iterdir() if p.is_dir()):
            if top.name in {"modules", "build", ".git", "libraries", "Tools", "tests"}:
                continue
            cmd_file = top / "commands.cpp"
            if cmd_file.exists():
                vehicle_command_files.append(cmd_file)
    for vpath in vehicle_command_files:
        rel = vpath.relative_to(root).as_posix()
        lines = _read_lines(vpath)
        spans = index_functions(lines)
        vehicle = vpath.parent.name
        for span in spans:
            if span.name.split("::")[-1] != "set_home":
                continue
            for offset in range(span.start_line, span.end_line + 1):
                bline = lines[offset - 1]
                code = re.sub(r"//.*$", "", bline)
                if not re.search(r"\bahrs\.set_home\s*\(", code):
                    continue
                for state in knowledge.STATES:
                    commands = _commands_for_state(state)
                    if not commands:
                        continue
                    add(
                        command=commands[0], state=state, direction="bridge",
                        rel_file=rel, line=offset, snippet=bline,
                        query="StateWriteSink", symbol=span.name, module=vehicle,
                        metadata={
                            "kind": "direct_call", "callee": "ahrs.set_home",
                            "stage": 2, "command": commands[0],
                        },
                    )

    # 4. State write sink (AP_AHRS::set_home stores _home)
    ahrs_cpp = _find_file(
        root, ["libraries/AP_AHRS/AP_AHRS.cpp"], fallback_name="AP_AHRS.cpp"
    )
    if ahrs_cpp is not None and ahrs_cpp.exists():
        rel = ahrs_cpp.relative_to(root).as_posix()
        lines = _read_lines(ahrs_cpp)
        spans = index_functions(lines)
        for state, state_info in knowledge.STATES.items():
            commands = _commands_for_state(state)
            if not commands:
                continue
            for span in spans:
                if not any(span.name.endswith(sym) for sym in state_info["store_symbols"]):
                    continue
                for offset in range(span.start_line, span.end_line + 1):
                    bline = lines[offset - 1]
                    code = re.sub(r"//.*$", "", bline)
                    field_hit = None
                    for field in state_info.get("store_fields", []):
                        if re.search(rf"\b{re.escape(field)}\s*=\s*[^=]", code):
                            field_hit = field
                            break
                    if field_hit is None:
                        continue
                    add(
                        command=commands[0], state=state, direction="write",
                        rel_file=rel, line=offset, snippet=bline,
                        query="StateWriteSink", symbol=span.name, module="AP_AHRS",
                        metadata={
                            "kind": "state_write", "field": field_hit,
                            "stage": 3, "command": commands[0],
                        },
                    )
                    break


    # 5. Reader consumers (StateReadConsumer equivalent) + bridge records
    for state, state_info in knowledge.STATES.items():
        commands = _commands_for_state(state)
        command = commands[0] if commands else ""
        modules = knowledge.reader_module_for_state(state) or ["AC_Fence"]
        for module in modules:
            rel_candidates = knowledge.READER_MODULE_FILES.get(module, [])
            files: list[Path] = []
            for rel_candidate in rel_candidates:
                p = root / rel_candidate
                if p.exists():
                    files.append(p)
            module_dir = root / "libraries" / module
            if module_dir.exists():
                for extra in sorted(module_dir.glob(f"{module}.*")):
                    if extra not in files and extra.suffix in {".cpp", ".h"}:
                        files.append(extra)
            for path in files:
                rel = path.relative_to(root).as_posix()
                lines = _read_lines(path)
                spans = index_functions(lines) if path.suffix == ".cpp" else []
                for idx, line in enumerate(lines):
                    line_no = idx + 1
                    stripped = line.strip()
                    if stripped.startswith("//") or stripped.startswith("*"):
                        continue
                    for pattern in state_info.get("load_patterns", []):
                        match = re.search(pattern, line)
                        if not match:
                            continue
                        before = line[: match.start()]
                        if "//" in before:
                            continue
                        func = enclosing_function(spans, line_no) if spans else None
                        symbol = func.name if func else f"{module}::<module>"
                        add(
                            command=command, state=state, direction="read",
                            rel_file=rel, line=line_no, snippet=line,
                            query="StateReadConsumer", symbol=symbol, module=module,
                            metadata={"kind": "consumer_read", "stage": 4},
                        )
                        accessor = match.group(0)
                        if "AP::ahrs()" in accessor:
                            bridge_kind = "singleton_store_load"
                        elif "ahrs." in accessor:
                            bridge_kind = "direct_call"
                        else:
                            bridge_kind = "indirect_pubsub"
                        add(
                            command=command, state=state, direction="bridge",
                            rel_file=rel, line=line_no, snippet=line,
                            query="StateReadConsumer", symbol=symbol, module=module,
                            metadata={
                                "kind": bridge_kind, "accessor": accessor,
                                "stage": 4, "reader_module": module,
                                "side": "reader",
                            },
                        )
                        break

    return sorted(records.values(), key=lambda r: (r.file, r.line, r.direction, r.record_id))

