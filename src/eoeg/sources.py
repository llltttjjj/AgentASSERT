"""Shared read-only source indexing helpers.

Used by the deterministic extractor and by LLM discovery validation so both
sides agree on how repository files are enumerated and searched.  Nothing in
this module mutates the repository or evaluates LLM output.
"""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path

SOURCE_SUFFIXES = {".cpp", ".h", ".hpp", ".cc", ".cxx", ".c"}
SKIP_DIRS = {
    "modules", "build", ".git", "Tools", "tests", "__pycache__", ".venv",
}


def iter_source_files(
    root: str | Path,
    max_files: int = 4000,
    include: list[str] | None = None,
) -> list[str]:
    """Return relative paths of source files under ``root`` in stable order.

    ``include`` is an optional list of glob patterns matched against the
    relative POSIX path (e.g. ``libraries/AC_Fence/*``).  When provided, only
    matching files are returned, which keeps discovery prompts small.
    """
    base = Path(root).resolve()
    if not base.exists():
        return []
    patterns = [str(p).strip() for p in (include or []) if str(p).strip()]
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(
            d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")
        )
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if path.suffix.lower() not in SOURCE_SUFFIXES:
                continue
            try:
                rel = path.relative_to(base).as_posix()
            except ValueError:
                continue
            if patterns and not any(
                fnmatch.fnmatchcase(rel, pattern) for pattern in patterns
            ):
                continue
            out.append(rel)
            if len(out) >= max_files:
                return out
    return out


class SourceIndex:
    """Lazy line cache over a bounded list of repository source files."""

    def __init__(
        self,
        root: str | Path,
        max_files: int = 4000,
        include: list[str] | None = None,
    ):
        self.root = Path(root).resolve()
        self.max_files = max_files
        self.include = [str(p).strip() for p in (include or []) if str(p).strip()]
        self.files = iter_source_files(self.root, max_files, include=self.include)
        self._lines: dict[str, list[str]] = {}

    def lines(self, rel: str) -> list[str]:
        if rel not in self._lines:
            try:
                text = (self.root / rel).read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            self._lines[rel] = text.splitlines()
        return self._lines[rel]

    def grep(
        self,
        pattern: str,
        *,
        limit: int = 50,
        skip_comments: bool = True,
    ) -> list[dict[str, object]]:
        """Return ``{file, line, snippet}`` hits for a regex across indexed files."""
        rx = re.compile(pattern, re.IGNORECASE)
        hits: list[dict[str, object]] = []
        for rel in self.files:
            for idx, text in enumerate(self.lines(rel), start=1):
                if skip_comments:
                    stripped = text.strip()
                    if not stripped or stripped.startswith("//") or stripped.startswith("*"):
                        continue
                if rx.search(text):
                    hits.append({
                        "file": rel,
                        "line": idx,
                        "snippet": text.strip()[:200],
                    })
                    if len(hits) >= limit:
                        return hits
        return hits

    def resolve_module_files(self, module: str, limit: int = 8) -> list[str]:
        """Resolve a reader module label to likely source files."""
        canonical = [f"libraries/{module}/{module}.cpp", f"libraries/{module}/{module}.h"]
        found = [c for c in canonical if (self.root / c).exists()]
        for rel in self.files:
            if rel in canonical:
                continue
            if (
                rel.startswith(f"libraries/{module}/")
                or Path(rel).stem == module
                or rel == f"{module}/commands.cpp"
            ):
                found.append(rel)
                if len(found) >= limit:
                    break
        return found[:limit]
