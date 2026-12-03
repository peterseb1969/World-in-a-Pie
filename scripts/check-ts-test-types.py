#!/usr/bin/env python3
"""Type-check the TS libs' tests: any type error in a test fails.

Both libs' tsconfig.json files exclude ``tests/``, so their test files were
never type-checked: ``vitest`` transpiles with esbuild, which strips types and
reports nothing, so a test could call a service method with the wrong argument
count, or assert a field the response type does not have, and stay green
forever. Lifting the exclusion found 64 such errors, among them tests asserting
fields the API never sent (an upload read as ``url`` where the answer has
``download_url``, namespace stats read as ``total_entries`` where they carry
``entity_counts``) and a test sending a backup parameter the server refuses.
They were fixed, and each lib's ``tsconfig.test.json`` now checks its tests.

Three ways this gate could pass without checking anything are closed
explicitly, because all three are how the exclusion stayed invisible:

- the config's ``exclude`` is inherited from the base tsconfig, which lists
  ``tests``: an omitted override silently re-blinds it, so the parsed JSON is
  checked for it before npm runs;
- a config whose ``include`` matches nothing fails only as "no errors", so
  every ``tests/**.ts(x)`` file on disk must appear in tsc's own file list;
- a run where npm is missing reports zero errors, so a non-zero exit with no
  parseable output is an error, never a pass.

Usage:
    check-ts-test-types.py [--lib NAME ...] [--root DIR]

Exit 0 when every lib's tests type-check, 1 when any does not. ``npm`` is run
in the lib directory, so the lib's own typescript version does the checking;
install the libs first (``npm ci``), and build ``@wip/client`` before
checking ``@wip/react``, which links it.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TS_SUFFIXES = (".ts", ".tsx")
TEST_PREFIX = "tests/"

# tsc's own diagnostic line: `tests/http.test.ts(12,7): error TS2339: ...`.
ERROR_RE = re.compile(r"^(?P<file>[^\s(][^(]*)\(\d+,\d+\):\s+error\s+TS(?P<code>\d+):")
# A diagnostic with no file, e.g. TS18003 "No inputs were found".
ORPHAN_RE = re.compile(r"^error\s+TS(?P<code>\d+):")
# One path per line from tsc's --listFiles, absolute.
LISTED_RE = re.compile(r"^(/\S+\.(?:ts|tsx))$")

# Errors per (file, code): {file: {code: count}}.
Counted = dict[str, dict[str, int]]


@dataclass
class LibResult:
    """What one lib's test type-check produced.

    ``blocked`` is a run that did not produce trustworthy numbers at all — the
    config cannot see the tests, npm was missing, the command exited without a
    tsc diagnostic, tsc parsed nothing — and is reported apart from the type
    errors the run did find.
    """

    name: str
    errors: Counted = field(default_factory=dict)
    test_files: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    skipped: bool = False

    @property
    def problems(self) -> list[str]:
        return self.blocked + error_lines(self.name, self.errors)

    @property
    def total(self) -> int:
        return total_errors({self.name: self.errors})


def discover_libs(root: Path) -> list[str]:
    """Libs whose tests must be type-checked: a package.json and ts files
    under ``tests/``, the directory a lib's own tsconfig excludes. A lib with
    no ``tests/`` (wip-proxy keeps its tests beside the sources in ``src/``,
    which its tsconfig includes, so ``npm run typecheck`` already checks them)
    has nothing for this gate; the day it grows a ``tests/``, this picks it up
    and demands the wiring too."""
    libs_dir = root / "libs"
    names = []
    for lib in sorted(libs_dir.iterdir()) if libs_dir.is_dir() else []:
        if not (lib / "package.json").is_file():
            continue
        if on_disk_test_files(lib):
            names.append(lib.name)
    return names


def on_disk_test_files(lib_dir: Path) -> list[str]:
    """Repo-relative-to-lib paths of every TypeScript file under tests/."""
    tests = lib_dir / "tests"
    if not tests.is_dir():
        return []
    return sorted(
        str(p.relative_to(lib_dir))
        for p in tests.rglob("*")
        if p.is_file() and p.suffix in TS_SUFFIXES
    )


def config_problems(lib_dir: Path) -> list[str]:
    """Refuse a config that cannot see the tests it is supposed to check.

    The base tsconfig excludes ``tests``, and tsconfig's ``exclude`` is
    inherited unless the child states it: the one mistake that makes this whole
    gate a no-op while it reports a clean run.
    """
    path = lib_dir / "tsconfig.test.json"
    if not path.is_file():
        return [f"{lib_dir.name}: tsconfig.test.json is missing — the lib has tests but no test type-check config"]
    config = json.loads(path.read_text())
    problems = []
    excludes = config.get("exclude")
    if excludes is None:
        problems.append(f"{lib_dir.name}: tsconfig.test.json has no 'exclude' — the base config's exclusion of tests/ is inherited")
    elif any(str(item).startswith("tests") for item in excludes):
        problems.append(f"{lib_dir.name}: tsconfig.test.json 'exclude' still lists tests/, so nothing under it is checked")
    if not any(str(item).startswith("tests/") for item in config.get("include", [])):
        problems.append(f"{lib_dir.name}: tsconfig.test.json 'include' names no tests/ path")

    package = json.loads((lib_dir / "package.json").read_text())
    script = package.get("scripts", {}).get("typecheck:tests")
    if not script:
        problems.append(f"{lib_dir.name}/package.json: no 'typecheck:tests' script")
    elif "tsconfig.test.json" not in script:
        problems.append(f"{lib_dir.name}/package.json: 'typecheck:tests' does not use tsconfig.test.json")
    return problems


def run_typecheck(lib_dir: Path) -> str:
    """tsc's full output for the lib's tests, including its file list.

    A non-zero exit is how tsc reports type errors, which the output names;
    a missing npm is not one, and must not read as "no errors". So a non-zero
    exit whose output names no diagnostic raises too: without it, a run that
    died before checking anything comes back as output with no errors in it.
    """
    try:
        proc = subprocess.run(
            [
                "npm",
                "run",
                "--silent",
                "typecheck:tests",
                "--",
                "--listFiles",
                "--pretty",
                "false",
            ],
            cwd=lib_dir,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "npm is not on PATH — install the libs' dependencies before running this check"
        ) from exc
    output = proc.stdout + proc.stderr
    if proc.returncode != 0 and not has_diagnostic(output):
        raise RuntimeError(
            f"npm run typecheck:tests exited {proc.returncode} without a tsc diagnostic — "
            "the run checked nothing"
        )
    return output


def has_diagnostic(output: str) -> bool:
    """Whether any output line is a tsc diagnostic, attributed to a file or not."""
    return any(ERROR_RE.match(line) or ORPHAN_RE.match(line) for line in output.splitlines())


def parse_output(output: str, lib_dir: Path) -> tuple[Counted, list[str], list[str]]:
    """(errors per file and code, every lib-relative file tsc parsed,
    unattributed errors)."""
    counts: Counter[tuple[str, str]] = Counter()
    listed: set[str] = set()
    orphans: list[str] = []
    for raw in output.splitlines():
        line = raw.strip()
        match = ERROR_RE.match(line)
        if match:
            counts[(match.group("file"), f"TS{match.group('code')}")] += 1
            continue
        orphan = ORPHAN_RE.match(line)
        if orphan:
            orphans.append(line)
            continue
        rel = listed_relative(line, lib_dir)
        if rel:
            listed.add(rel)
    errors: Counted = {}
    for (file_name, code), n in counts.items():
        errors.setdefault(file_name, {})[code] = n
    return errors, sorted(listed), orphans


def listed_relative(line: str, lib_dir: Path) -> str | None:
    """A --listFiles line as a lib-relative path, or None if it is outside."""
    match = LISTED_RE.match(line)
    if not match:
        return None
    try:
        return str(Path(match.group(1)).relative_to(lib_dir.resolve()))
    except ValueError:
        return None


def error_lines(lib: str, errors: Counted) -> list[str]:
    """One line per test file and error code, with its count."""
    return [
        f"{lib}: {file_name} {code} has {n} error(s)"
        for file_name in sorted(errors)
        for code, n in sorted(errors[file_name].items())
    ]


def coverage_problems(lib: LibResult, on_disk: list[str]) -> list[str]:
    """Every test file on disk must be one tsc parsed."""
    unseen = sorted(set(on_disk) - set(lib.test_files))
    problems = [
        f"{lib.name}: {name} is on disk but was not parsed by tsconfig.test.json" for name in unseen
    ]
    if not lib.test_files:
        problems.append(f"{lib.name}: tsc parsed no test files at all")
    return problems


def check_one(name: str, root: Path) -> LibResult:
    lib_dir = root / "libs" / name
    lib = LibResult(name=name)
    if not (lib_dir / "package.json").is_file():
        lib.blocked.append(f"{name}: libs/{name} has no package.json")
        return lib
    on_disk = on_disk_test_files(lib_dir)
    if not on_disk:
        # Naming a lib with no tests/ is not a failure: the CI matrix runs
        # this over every lib, and wip-proxy's tests live in src/, which its
        # own tsconfig (and so `npm run typecheck`) already covers.
        lib.skipped = True
        return lib
    lib.blocked.extend(config_problems(lib_dir))
    if lib.blocked:
        return lib
    try:
        output = run_typecheck(lib_dir)
    except RuntimeError as exc:
        lib.blocked.append(f"{name}: {exc}")
        return lib
    lib.errors, parsed, orphans = parse_output(output, lib_dir.resolve())
    lib.test_files = [path for path in parsed if path.startswith(TEST_PREFIX)]
    lib.blocked.extend(f"{name}: {line}" for line in orphans)
    lib.blocked.extend(coverage_problems(lib, on_disk))
    return lib


def total_errors(counted: dict[str, Counted]) -> int:
    return sum(n for files in counted.values() for codes in files.values() for n in codes.values())


def report(results: list[LibResult]) -> int:
    """Print the outcome; return the exit code."""
    for lib in results:
        for problem in lib.problems:
            print(problem)
    for lib in results:
        if lib.skipped:
            print(f"{lib.name}: no tests/ directory, nothing for this gate")
        else:
            print(f"{lib.name}: {lib.total} type error(s) in {len(lib.test_files)} test file(s)")
    if any(lib.problems for lib in results):
        # The hint points at type errors; a run blocked before it checked
        # anything has none, and `npm run typecheck:tests` would show nothing.
        if any(lib.total for lib in results):
            print("fix them: `npm run typecheck:tests` in the lib shows each error where it is")
        return 1
    print("the libs' tests type-check")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--lib", action="append", dest="libs", metavar="NAME")
    ap.add_argument("--root", type=Path, default=REPO)
    args = ap.parse_args(argv)

    root = args.root.resolve()
    names = args.libs or discover_libs(root)
    if not names:
        print("no TypeScript lib with tests found under libs/ — nothing to check")
        return 0
    return report([check_one(name, root) for name in names])


if __name__ == "__main__":
    sys.exit(main())
