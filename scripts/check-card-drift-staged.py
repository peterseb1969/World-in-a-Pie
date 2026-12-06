#!/usr/bin/env python3
"""Run the rule-card drift test against what is about to be committed.

docs/cards/*.md each pin, in a card-sources comment, a hash of the parts of
other files they condense (a doc section, a served wip:// text, a whole file).
components/mcp-server/tests/test_card_drift.py fails when a pinned part changed
and the card was not re-stamped; CI runs it in the mcp-server suite, so a
commit that edits a pinned part without re-stamping turns CI red after the push.

This runs that test before the commit, and only when the commit touches what a
card pins: a card itself, a pinned file, or the MCP server module that serves
the wip:// texts. It judges the staged files, not the working tree: it copies
docs/, components/mcp-server/ and the pinned files from the index into a
temporary directory (git checkout-index; nothing in the repository is written)
and runs the test there. Exit 0 when nothing pinned is staged or the test
passes; otherwise the test's exit code, after its output.

Used by scripts/git-hooks/pre-commit. Run by hand: scripts/check-card-drift-staged.py
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

SERVER_PATH = "components/mcp-server/src/wip_mcp/server.py"
TEST_PATH = "components/mcp-server/tests/test_card_drift.py"
CARDS_PREFIX = "docs/cards/"
SOURCE_RE = re.compile(r"^(\S+)(?: § .+)? sha256:\S+ reviewed:\S+$")


def _git(*args: str, input: bytes | None = None) -> bytes:
    return subprocess.run(["git", *args], check=True, capture_output=True, input=input).stdout


def _staged() -> set[str]:
    out = _git("diff", "--cached", "--name-only", "-z", "--diff-filter=ACMRD")
    return {p for p in out.decode().split("\0") if p}


def _pinned_files() -> set[str]:
    """The files the staged cards pin; a wip:// source is served from the MCP
    server module."""
    cards = [p for p in _git("ls-files", "-z", "--", CARDS_PREFIX).decode().split("\0")
             if p.endswith(".md")]
    pinned = {SERVER_PATH}
    for card in cards:
        for line in _git("show", f":{card}").decode().splitlines():
            match = SOURCE_RE.match(line.strip())
            if match and not match.group(1).startswith("wip://"):
                pinned.add(match.group(1))
    return pinned


def _export(root: Path, pinned: set[str]) -> None:
    """Copy docs/, the mcp-server component and the pinned files, as staged,
    under ``root``."""
    listed = _git("ls-files", "-z", "--", "docs", "components/mcp-server", *sorted(pinned))
    _git("checkout-index", f"--prefix={root}/", "-z", "--stdin", input=listed)


def main() -> int:
    staged = _staged()
    pinned = _pinned_files()
    if not (staged & pinned or any(p.startswith(CARDS_PREFIX) for p in staged)):
        return 0
    repo = Path(_git("rev-parse", "--show-toplevel").decode().strip())
    python = repo / ".venv" / "bin" / "python"
    with tempfile.TemporaryDirectory(prefix="card-drift-") as tmp:
        root = Path(tmp)
        _export(root, pinned)
        component = root / "components" / "mcp-server"
        env = {**os.environ, "PYTHONPATH": str(component / "src")}
        result = subprocess.run(
            [str(python), "-m", "pytest", "-q", "-p", "no:cacheprovider", str(root / TEST_PATH)],
            cwd=component, env=env,
        )
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
