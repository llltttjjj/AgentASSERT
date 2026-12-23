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
from .sources import SourceIndex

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


def _default_call_patterns(state_info: dict[str, Any]) -> list[str]:
    patterns: list[str] = []
    for symbol in state_info.get("store_symbols", []) or []:
        leaf = str(symbol).split("::")[-1]
        if leaf:
            patterns.append(rf"\b{re.escape(leaf)}\s*\(")
    return patterns


def _match_pattern(patterns: list[str], code: str) -> str:
    for pattern in patterns:
        try:
            match = re.search(pattern, code)
        except re.error:
            continue
        if match:
            return match.group(0)
    return ""


def _is_call_definition(code: str) -> bool:
    """Return True when ``code`` looks like a function definition header."""
    stripped = code.strip()
    if not stripped:
        return True
    if FUNC_HEADER_RE.match(code):
        return True
    if stripped.startswith(("return ", "if ", "while ", "for ", "switch ")):
        return False
    if stripped.endswith((";", ",")):
        return False
    if re.match(
        r"^[\w:<>,\*&\s]+\s+[A-Za-z_]\w*(?:::[A-Za-z_]\w*)?\s*\(",
        stripped,
    ):
        return True
    prefix = code.split("(", 1)[0]
    return "::" in prefix


def extract_source_evidence(
    repo_root: str | Path,
    registry: dict[str, Any] | None = None,
) -> list[EvidenceRecord]:
    """Extract command/write/read/bridge evidence records from ArduPilot source."""
    root = Path(repo_root).resolve()
    reg = registry or knowledge.resolve_registry(None)
    states: dict[str, dict[str, Any]] = reg.get("states") or {}
    commands: dict[str, dict[str, Any]] = reg.get("commands") or {}
    reader_module_files: dict[str, list[str]] = reg.get("reader_module_files") or {}

    def _commands_for_state_reg(state: str) -> list[str]:
        return [c for c, info in commands.items() if info.get("state") == state]

    def _state_for_command_reg(command: str) -> str:
        return commands.get(command, {}).get("state", "")

    def _reader_modules_for_state(state: str) -> list[str]:
        modules: list[str] = []
        for info in commands.values():
            if info.get("state") == state:
                for mod in info.get("reader_modules", []) or []:
                    if mod not in modules:
                        modules.append(mod)
        return modules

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
    index = SourceIndex(root, max_files=4000)
    span_cache: dict[str, list[FunctionSpan]] = {}

    def spans_for(rel_path: str) -> list[FunctionSpan]:
        if rel_path not in span_cache:
            if rel_path.endswith((".cpp", ".cc", ".cxx", ".c")):
                span_cache[rel_path] = index_functions(index.lines(rel_path))
            else:
                span_cache[rel_path] = []
        return span_cache[rel_path]

    gcs_path = _find_file(
        root, ["libraries/GCS_MAVLink/GCS_Common.cpp"], fallback_name="GCS_Common.cpp"
    )
    handlers: list[tuple[str, str]] = []
    handler_locations: set[tuple[str, int]] = set()
    if gcs_path is not None and gcs_path.exists():
        rel = gcs_path.relative_to(root).as_posix()
        lines = _read_lines(gcs_path)
        spans = index_functions(lines)
        for idx, line in enumerate(lines):
            m = re.search(r"\bcase\s+(MAV_CMD_\w+)\s*:", line)
            if not m:
                continue
            command = m.group(1)
            state = _state_for_command_reg(command)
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
            handler = handler or commands.get(command, {}).get("handler_hint", "")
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

        # 2. Handler -> write call (bridge: direct_call)
        seen_handlers: set[str] = set()
        for command, handler in handlers:
            if not handler or handler in seen_handlers:
                continue
            seen_handlers.add(handler)
            state = _state_for_command_reg(command)
            state_info = states.get(state, {})
            patterns = (
                commands.get(command, {}).get("write_call_patterns")
                or _default_call_patterns(state_info)
            )
            for span in spans:
                if span.name.split("::")[-1] != handler:
                    continue
                for offset in range(span.start_line, span.end_line + 1):
                    bline = lines[offset - 1]
                    code = re.sub(r"//.*$", "", bline)
                    matched = _match_pattern(patterns, code)
                    if not matched or _is_call_definition(code):
                        continue
                    callee = re.sub(r"[^\w:]", "", matched).rstrip(".")
                    handler_locations.add((rel, offset))
                    add(
                        command=command, state=state, direction="bridge",
                        rel_file=rel, line=offset, snippet=bline,
                        query="StateWriteSink", symbol=span.name, module="GCS_MAVLink",
                        metadata={
                            "kind": "direct_call", "callee": callee,
                            "stage": 1, "command": command,
                        },
                    )

    # 3. Write-call bridge sites outside the GCS handler (bridge: direct_call)
    pattern_owners: dict[str, list[str]] = {}
    for command, info in commands.items():
        state = str(info.get("state", ""))
        if not state:
            continue
        pats = info.get("write_call_patterns") or _default_call_patterns(
            states.get(state, {})
        )
        for pat in pats:
            pattern_owners.setdefault(pat, []).append(command)
    for pattern, owner_commands in pattern_owners.items():
        command = owner_commands[0]
        state = _state_for_command_reg(command)
        for hit in index.grep(pattern, limit=200):
            rel = str(hit["file"])
            line_no = int(hit["line"])
            if (rel, line_no) in handler_locations:
                continue
            lines = index.lines(rel)
            bline = lines[line_no - 1] if 0 < line_no <= len(lines) else ""
            code = re.sub(r"//.*$", "", bline)
            matched = _match_pattern([pattern], code)
            if not matched or _is_call_definition(code):
                continue
            before = code[: code.find(matched)].rstrip()
            if not (
                before.endswith(".") or before.endswith("::")
                or before.endswith("->")
            ):
                continue
            span = enclosing_function(spans_for(rel), line_no)
            symbol = span.name if span else ""
            callee = re.sub(r"[^\w:]", "", matched).rstrip(".")
            add(
                command=command, state=state, direction="bridge",
                rel_file=rel, line=line_no, snippet=bline,
                query="StateWriteSink", symbol=symbol,
                module=knowledge.module_for_path(rel),
                metadata={
                    "kind": "direct_call", "callee": callee,
                    "stage": 2, "command": command,
                },
            )

    # 4. State write sinks (state fields assigned inside store_symbol functions)
    for state, state_info in states.items():
        owned_commands = _commands_for_state_reg(state)
        if not owned_commands:
            continue
        command = owned_commands[0]
        store_symbols = [str(s) for s in state_info.get("store_symbols", []) or []]
        store_fields = [str(f) for f in state_info.get("store_fields", []) or []]
        if not store_symbols or not store_fields:
            continue
        seen_spans: set[tuple[str, str, int]] = set()
        for sym in store_symbols:
            leaf = sym.split("::")[-1]
            if not leaf:
                continue
            # Prefer the qualified symbol: short leaf names such as ``enable(``
            # match more than the grep limit and would miss the definition.
            hits = index.grep(rf"\b{re.escape(sym)}\s*\(", limit=100)
            if not hits:
                hits = index.grep(rf"\b{re.escape(leaf)}\s*\(", limit=100)
            for hit in hits:
                rel = str(hit["file"])
                line_no = int(hit["line"])
                span = enclosing_function(spans_for(rel), line_no)
                if span is None or not span.name.endswith(sym):
                    continue
                if not (
                    span.start_line
                    <= line_no
                    <= min(span.start_line + 3, span.end_line)
                ):
                    continue
                key = (rel, span.name, span.start_line)
                if key in seen_spans:
                    continue
                seen_spans.add(key)
                lines = index.lines(rel)
                for offset in range(span.start_line, span.end_line + 1):
                    bline = lines[offset - 1]
                    code = re.sub(r"//.*$", "", bline)
                    field_hit = None
                    for field in store_fields:
                        if re.search(
                            rf"\b{re.escape(field)}\b\s*(?:\[[^\]\n]*\])?\s*=\s*[^=]",
                            code,
                        ):
                            field_hit = field
                            break
                    if field_hit is None:
                        continue
                    add(
                        command=command, state=state, direction="write",
                        rel_file=rel, line=offset, snippet=bline,
                        query="StateWriteSink", symbol=span.name,
                        module=knowledge.module_for_path(rel),
                        metadata={
                            "kind": "state_write", "field": field_hit,
                            "stage": 3, "command": command,
                        },
                    )
                    break


    # 5. Reader consumers (StateReadConsumer equivalent) + bridge records
    for state, state_info in states.items():
        owned_commands = _commands_for_state_reg(state)
        command = owned_commands[0] if owned_commands else ""
        modules = _reader_modules_for_state(state) or ["AC_Fence"]
        for module in modules:
            rel_candidates = list(reader_module_files.get(module, []))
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
            if not files:
                for rel_candidate in index.resolve_module_files(module):
                    p = root / rel_candidate
                    if p.exists() and p not in files:
                        files.append(p)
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
                        before_stripped = before.rstrip()
                        if "AP::ahrs()" in accessor or "AP::ahrs()" in before:
                            bridge_kind = "singleton_store_load"
                        elif (
                            "ahrs." in accessor
                            or before_stripped.endswith(".")
                            or before_stripped.endswith("::")
                            or before_stripped.endswith("->")
                        ):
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

