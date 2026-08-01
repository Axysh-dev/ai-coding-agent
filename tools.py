"""
tools.py
--------
A small set of sandboxed tools the agent can call. Every path is resolved
against REPO_ROOT and checked to make sure it can't escape the target
repository (basic path-traversal guard). Directories like node_modules
and .git are skipped during exploration to keep context small.
"""

from __future__ import annotations
import os
import re
import subprocess
from pathlib import Path

IGNORED_DIRS = {"node_modules", ".git", "dist", "build", ".next", "coverage"}
MAX_FILE_BYTES = 40_000  # guard against dumping huge files into the LLM context


class RepoSandbox:
    def __init__(self, repo_root: str):
        self.root = Path(repo_root).resolve()
        if not self.root.exists():
            raise FileNotFoundError(f"Repo root does not exist: {self.root}")

    # ---- internal helpers -------------------------------------------------
    def _resolve(self, rel_path: str) -> Path:
        candidate = (self.root / rel_path).resolve()
        if self.root not in candidate.parents and candidate != self.root:
            raise PermissionError(f"Path escapes repo sandbox: {rel_path}")
        return candidate

    # ---- tools --------------------------------------------------------
    def list_dir(self, rel_path: str = ".") -> str:
        """Recursively list files under rel_path (skips ignored dirs)."""
        base = self._resolve(rel_path)
        lines = []
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in IGNORED_DIRS and not d.startswith(".")]
            rel_dir = os.path.relpath(dirpath, self.root)
            for f in sorted(filenames):
                p = f if rel_dir == "." else f"{rel_dir}/{f}"
                lines.append(p)
        return "\n".join(sorted(lines)) if lines else "(empty)"

    def read_file(self, rel_path: str) -> str:
        p = self._resolve(rel_path)
        if not p.exists():
            return f"ERROR: file not found: {rel_path}"
        data = p.read_bytes()
        if len(data) > MAX_FILE_BYTES:
            return (data[:MAX_FILE_BYTES].decode("utf-8", errors="replace")
                    + f"\n...[truncated, file is {len(data)} bytes]")
        return data.decode("utf-8", errors="replace")

    def write_file(self, rel_path: str, content: str) -> str:
        p = self._resolve(rel_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        existed = p.exists()
        p.write_text(content, encoding="utf-8")
        return f"{'Updated' if existed else 'Created'} {rel_path} ({len(content)} chars)"

    def search_code(self, pattern: str, rel_path: str = ".") -> str:
        """Regex search across files under rel_path. Returns file:line:match."""
        base = self._resolve(rel_path)
        try:
            regex = re.compile(pattern)
        except re.error as e:
            return f"ERROR: invalid regex: {e}"
        hits = []
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in IGNORED_DIRS and not d.startswith(".")]
            for f in filenames:
                fp = Path(dirpath) / f
                try:
                    text = fp.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    continue
                for i, line in enumerate(text.splitlines(), 1):
                    if regex.search(line):
                        rel = os.path.relpath(fp, self.root)
                        hits.append(f"{rel}:{i}: {line.strip()[:200]}")
        if not hits:
            return "No matches."
        return "\n".join(hits[:200])

    def syntax_check(self, rel_path: str) -> str:
        """Best-effort sanity check for JS files using `node --check`."""
        p = self._resolve(rel_path)
        if not p.exists():
            return f"ERROR: file not found: {rel_path}"
        if p.suffix != ".js":
            return "SKIPPED: syntax_check only supports .js files"
        try:
            result = subprocess.run(
                ["node", "--check", str(p)],
                capture_output=True, text=True, timeout=15,
            )
        except FileNotFoundError:
            return "SKIPPED: node not available in this environment"
        if result.returncode == 0:
            return "OK: no syntax errors"
        return f"SYNTAX ERROR:\n{result.stderr}"
