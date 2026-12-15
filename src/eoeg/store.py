"""EvidenceStore and State-Contract Graph (SCG) persistence.

Schemas are EOEG-specific (SQLite).  SCG edges reference EvidenceStore
``record_id`` values; nothing here is shared with or imported from IMF.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable

from .models import (
    EvidenceRecord,
    SCGEdge,
    SCGNode,
    make_evidence_id,
    stable_id,
    utc_now,
)


class EvidenceStore:
    """SQLite-backed evidence store.

    Required record fields: record_id, command, state, direction, file, line,
    snippet, codeql_query_name (plus symbol/module/metadata).
    """

    def __init__(self, db_path: str | Path, create: bool = True):
        self.db_path = Path(db_path)
        if create:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        if create:
            self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS evidence (
                record_id TEXT PRIMARY KEY,
                command TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT '',
                direction TEXT NOT NULL,
                file TEXT NOT NULL DEFAULT '',
                line INTEGER NOT NULL DEFAULT 0,
                snippet TEXT NOT NULL DEFAULT '',
                codeql_query_name TEXT NOT NULL DEFAULT '',
                symbol TEXT NOT NULL DEFAULT '',
                module TEXT NOT NULL DEFAULT '',
                metadata_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_evidence_direction ON evidence(direction);
            CREATE INDEX IF NOT EXISTS idx_evidence_state ON evidence(state);
            CREATE INDEX IF NOT EXISTS idx_evidence_command ON evidence(command);
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        self.conn.commit()

    def set_meta(self, key: str, value: Any) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value, default=str)),
        )
        self.conn.commit()

    def get_meta(self, key: str, default: Any = None) -> Any:
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return row["value"]

    def add_record(self, record: EvidenceRecord) -> EvidenceRecord:
        if not record.record_id:
            record.record_id = make_evidence_id(
                record.command, record.state, record.direction, record.file,
                record.line, record.codeql_query_name, record.symbol,
            )
        self.conn.execute(
            """
            INSERT INTO evidence(
                record_id, command, state, direction, file, line, snippet,
                codeql_query_name, symbol, module, metadata_json
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(record_id) DO UPDATE SET
                command=excluded.command, state=excluded.state,
                direction=excluded.direction, file=excluded.file,
                line=excluded.line, snippet=excluded.snippet,
                codeql_query_name=excluded.codeql_query_name,
                symbol=excluded.symbol, module=excluded.module,
                metadata_json=excluded.metadata_json
            """,
            (
                record.record_id, record.command, record.state, record.direction,
                record.file, int(record.line or 0), record.snippet,
                record.codeql_query_name, record.symbol, record.module,
                json.dumps(record.metadata or {}, default=str),
            ),
        )
        self.conn.commit()
        return record

    def add_records(self, records: Iterable[EvidenceRecord]) -> int:
        count = 0
        for record in records:
            self.add_record(record)
            count += 1
        return count


    def _row_to_record(self, row: sqlite3.Row) -> EvidenceRecord:
        try:
            metadata = json.loads(row["metadata_json"] or "{}")
        except json.JSONDecodeError:
            metadata = {}
        return EvidenceRecord(
            record_id=row["record_id"],
            command=row["command"],
            state=row["state"],
            direction=row["direction"],
            file=row["file"],
            line=int(row["line"] or 0),
            snippet=row["snippet"],
            codeql_query_name=row["codeql_query_name"],
            symbol=row["symbol"],
            module=row["module"],
            metadata=metadata,
        )

    def get(self, record_id: str) -> EvidenceRecord | None:
        row = self.conn.execute(
            "SELECT * FROM evidence WHERE record_id=?", (record_id,)
        ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def query(
        self,
        *,
        command: str | None = None,
        state: str | None = None,
        direction: str | None = None,
        module: str | None = None,
        symbol: str | None = None,
        file: str | None = None,
    ) -> list[EvidenceRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("command", command), ("state", state), ("direction", direction),
            ("module", module), ("symbol", symbol), ("file", file),
        ):
            if value is not None:
                clauses.append(f"{column}=?")
                params.append(value)
        sql = "SELECT * FROM evidence"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY file, line, record_id"
        rows = self.conn.execute(sql, params).fetchall()
        return [self._row_to_record(r) for r in rows]

    def all_records(self) -> list[EvidenceRecord]:
        return self.query()

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass


def build_scg(
    evidence_path: str | Path,
    out_path: str | Path,
    *,
    framework: str = "ardupilot",
    source_root: str | Path | None = None,
) -> dict[str, Any]:
    """Build an SCG SQLite database from an EvidenceStore."""
    evidence_path = Path(evidence_path).resolve()
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    store = EvidenceStore(evidence_path, create=False)
    records = store.all_records()
    resolved_root = source_root or store.get_meta("source_root", "")
    if not resolved_root:
        resolved_root = str(evidence_path.parent)
    store.set_meta("source_root", str(Path(resolved_root).resolve()))

    nodes: dict[str, SCGNode] = {}
    edges: list[SCGEdge] = []

    def add_node(node_id: str, node_type: str, name: str, metadata: dict[str, Any] | None = None) -> None:
        if node_id not in nodes:
            nodes[node_id] = SCGNode(node_id=node_id, node_type=node_type, name=name, metadata=metadata or {})

    for rec in records:
        if rec.command:
            add_node(f"cmd:{rec.command}", "command", rec.command)
        if rec.state:
            add_node(f"state:{rec.state}", "state", rec.state)
        if rec.module:
            add_node(f"module:{rec.module}", "module", rec.module)
        if rec.symbol and rec.direction in {"command", "write", "bridge"}:
            add_node(f"fn:{rec.symbol}", "function", rec.symbol, {"module": rec.module})

        if rec.direction == "command" and rec.command and rec.state:
            kind = rec.metadata.get("kind", "command_dispatch")
            edges.append(
                SCGEdge(
                    edge_id=stable_id("edge", f"cmd:{rec.command}", f"state:{rec.state}", "write", rec.record_id),
                    src=f"cmd:{rec.command}", dst=f"state:{rec.state}",
                    edge_type="write", record_id=rec.record_id, kind=kind,
                    metadata={"symbol": rec.symbol, "stage": rec.metadata.get("stage", 0), **rec.metadata},
                )
            )
        elif rec.direction == "write" and rec.state:
            src = f"fn:{rec.symbol}" if rec.symbol else (f"module:{rec.module}" if rec.module else "")
            if not src:
                continue
            edges.append(
                SCGEdge(
                    edge_id=stable_id("edge", src, f"state:{rec.state}", "write", rec.record_id),
                    src=src, dst=f"state:{rec.state}", edge_type="write",
                    record_id=rec.record_id, kind=rec.metadata.get("kind", "state_write"),
                    metadata={"symbol": rec.symbol, **rec.metadata},
                )
            )
        elif rec.direction == "read" and rec.state and rec.module:
            edges.append(
                SCGEdge(
                    edge_id=stable_id("edge", f"state:{rec.state}", f"module:{rec.module}", "read", rec.record_id),
                    src=f"state:{rec.state}", dst=f"module:{rec.module}", edge_type="read",
                    record_id=rec.record_id, kind=rec.metadata.get("kind", "consumer_read"),
                    metadata={"symbol": rec.symbol, "function": rec.symbol, **rec.metadata},
                )
            )
        elif rec.direction == "bridge" and rec.state:
            kind = rec.metadata.get("kind", "direct_call")
            if kind == "singleton_store_load" and rec.module:
                src, dst = f"state:{rec.state}", f"module:{rec.module}"
            elif rec.symbol:
                src, dst = f"fn:{rec.symbol}", f"state:{rec.state}"
            elif rec.module:
                src, dst = f"module:{rec.module}", f"state:{rec.state}"
            else:
                continue
            edges.append(
                SCGEdge(
                    edge_id=stable_id("edge", src, dst, "bridge", rec.record_id),
                    src=src, dst=dst, edge_type="bridge", record_id=rec.record_id,
                    kind=kind, metadata={"symbol": rec.symbol, "module": rec.module, **rec.metadata},
                )
            )


    conn = sqlite3.connect(str(out_path))
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS nodes (
            node_id TEXT PRIMARY KEY, node_type TEXT NOT NULL,
            name TEXT NOT NULL, metadata_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE IF NOT EXISTS edges (
            edge_id TEXT PRIMARY KEY, src TEXT NOT NULL, dst TEXT NOT NULL,
            edge_type TEXT NOT NULL, record_id TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT '', metadata_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_edges_type ON edges(edge_type);
        CREATE INDEX IF NOT EXISTS idx_edges_record ON edges(record_id);
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY, value TEXT NOT NULL
        );
        """
    )
    conn.execute("DELETE FROM nodes")
    conn.execute("DELETE FROM edges")
    conn.execute("DELETE FROM meta")
    for node in nodes.values():
        conn.execute(
            "INSERT INTO nodes(node_id, node_type, name, metadata_json) VALUES(?,?,?,?)",
            (node.node_id, node.node_type, node.name, json.dumps(node.metadata, default=str)),
        )
    for edge in edges:
        conn.execute(
            "INSERT INTO edges(edge_id, src, dst, edge_type, record_id, kind, metadata_json) "
            "VALUES(?,?,?,?,?,?,?)",
            (edge.edge_id, edge.src, edge.dst, edge.edge_type, edge.record_id, edge.kind,
             json.dumps(edge.metadata, default=str)),
        )
    meta = {
        "framework": framework,
        "source_root": str(Path(resolved_root).resolve()),
        "evidence_path": str(evidence_path),
        "created_at": utc_now(),
        "builder": "eoeg.scg.v1",
    }
    for key, value in meta.items():
        conn.execute("INSERT INTO meta(key, value) VALUES(?,?)", (key, json.dumps(value)))
    conn.commit()
    conn.close()
    store.close()
    return {
        "out": str(out_path),
        "nodes": len(nodes),
        "edges": len(edges),
        "records": len(records),
        "source_root": str(Path(resolved_root).resolve()),
    }


class SCG:
    """Read-only view over a persisted State-Contract Graph."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        if not self.db_path.exists():
            raise FileNotFoundError(f"SCG database not found: {self.db_path}")
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row

    def _meta_raw(self) -> dict[str, Any]:
        meta: dict[str, Any] = {}
        for row in self.conn.execute("SELECT key, value FROM meta"):
            try:
                meta[row["key"]] = json.loads(row["value"])
            except json.JSONDecodeError:
                meta[row["key"]] = row["value"]
        return meta

    @property
    def framework(self) -> str:
        return str(self._meta_raw().get("framework", "ardupilot"))

    @property
    def source_root(self) -> Path:
        return Path(str(self._meta_raw().get("source_root", ".")))

    @property
    def evidence_path(self) -> Path:
        return Path(str(self._meta_raw().get("evidence_path", "")))

    def meta(self) -> dict[str, Any]:
        return self._meta_raw()

    def nodes(self, node_type: str | None = None) -> list[SCGNode]:
        sql = "SELECT * FROM nodes"
        params: list[Any] = []
        if node_type:
            sql += " WHERE node_type=?"
            params.append(node_type)
        sql += " ORDER BY node_id"
        out = []
        for row in self.conn.execute(sql, params):
            out.append(
                SCGNode(
                    node_id=row["node_id"], node_type=row["node_type"], name=row["name"],
                    metadata=json.loads(row["metadata_json"] or "{}"),
                )
            )
        return out

    def edges(self, edge_type: str | None = None) -> list[SCGEdge]:
        sql = "SELECT * FROM edges"
        params: list[Any] = []
        if edge_type:
            sql += " WHERE edge_type=?"
            params.append(edge_type)
        sql += " ORDER BY edge_id"
        out = []
        for row in self.conn.execute(sql, params):
            out.append(
                SCGEdge(
                    edge_id=row["edge_id"], src=row["src"], dst=row["dst"],
                    edge_type=row["edge_type"], record_id=row["record_id"],
                    kind=row["kind"], metadata=json.loads(row["metadata_json"] or "{}"),
                )
            )
        return out

    def open_evidence(self) -> EvidenceStore:
        if not self.evidence_path.exists():
            raise FileNotFoundError(
                f"EvidenceStore referenced by SCG is missing: {self.evidence_path}"
            )
        return EvidenceStore(self.evidence_path, create=False)

    def get_state_contract(self, state: str) -> dict[str, Any]:
        """Return writes/reads/bridges touching ``state`` (records included)."""
        store = self.open_evidence()
        try:
            edges = self.edges()
            state_node = f"state:{state}"
            relevant = [
                e for e in edges
                if (e.src == state_node or e.dst == state_node)
                and e.edge_type in {"write", "read", "bridge"}
            ]
            records = []
            for e in relevant:
                rec = store.get(e.record_id)
                if rec is not None:
                    records.append(rec.to_dict())
            return {
                "state": state,
                "writers": [e.to_dict() for e in relevant if e.edge_type == "write"],
                "readers": [e.to_dict() for e in relevant if e.edge_type == "read"],
                "bridges": [e.to_dict() for e in relevant if e.edge_type == "bridge"],
                "records": records,
            }
        finally:
            store.close()

    def get_write_path(self, command: str) -> list[SCGEdge]:
        """Edges forming the command's write path, ordered by stage then location."""
        store = self.open_evidence()
        try:
            selected: list[tuple[int, str, int, SCGEdge]] = []
            for edge in self.edges():
                if edge.edge_type not in {"write", "bridge"}:
                    continue
                if edge.src != f"cmd:{command}" and not (
                    edge.metadata.get("command") == command
                ):
                    # For bridge edges from handler/vehicle functions we match by record.
                    rec = store.get(edge.record_id)
                    if rec is None or rec.command != command:
                        continue
                stage = int(edge.metadata.get("stage", 0) or 0)
                rec = store.get(edge.record_id)
                line = rec.line if rec else 0
                selected.append((stage, edge.edge_id, line, edge))
            selected.sort(key=lambda item: (item[0], item[2], item[1]))
            return [item[3] for item in selected]
        finally:
            store.close()

    def enumerate_write_read_pairs(self) -> list[dict[str, Any]]:
        """Enumerate (command, state, reader_module) pairs from SCG edges."""
        edges = self.edges()
        pairs: dict[tuple[str, str, str], dict[str, Any]] = {}
        write_edges_by_state: dict[str, list[SCGEdge]] = {}
        for e in edges:
            if e.edge_type == "write":
                write_edges_by_state.setdefault(e.dst.replace("state:", ""), []).append(e)
        read_edges_by_state: dict[str, list[SCGEdge]] = {}
        for e in edges:
            if e.edge_type == "read":
                read_edges_by_state.setdefault(e.src.replace("state:", ""), []).append(e)
        bridge_edges = [e for e in edges if e.edge_type == "bridge"]

        for state, write_edges in write_edges_by_state.items():
            command_edges = [
                e for e in write_edges
                if e.src.startswith("cmd:") and e.kind in {"command_dispatch", ""}
            ]
            if not command_edges:
                # A command node may appear only as write edge metadata command.
                for e in write_edges:
                    cmd = e.metadata.get("command", "")
                    if cmd:
                        command_edges.append(e)
            read_edges = read_edges_by_state.get(state, [])
            for ce in command_edges:
                command = ce.src.replace("cmd:", "") if ce.src.startswith("cmd:") else ce.metadata.get("command", "")
                if not command:
                    continue
                for re_edge in read_edges:
                    module = re_edge.dst.replace("module:", "")
                    key = (command, state, module)
                    entry = pairs.setdefault(
                        key,
                        {
                            "command": command,
                            "state": state,
                            "reader_module": module,
                            "write_edges": [],
                            "read_edges": [],
                            "bridge_edges": [],
                        },
                    )
                    if ce.edge_id not in [x.edge_id for x in entry["write_edges"]]:
                        entry["write_edges"].append(ce)
                    if re_edge.edge_id not in [x.edge_id for x in entry["read_edges"]]:
                        entry["read_edges"].append(re_edge)
                    for be in bridge_edges:
                        touches_state = be.src == f"state:{state}" or be.dst == f"state:{state}"
                        if touches_state:
                            if be.edge_id not in [x.edge_id for x in entry["bridge_edges"]]:
                                entry["bridge_edges"].append(be)
        return list(pairs.values())

    def close(self) -> None:
        self.conn.close()

