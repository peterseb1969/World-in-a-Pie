#!/usr/bin/env python3
"""Type-check the TS libs' tests, against a shrink-only baseline.

Both libs' tsconfig.json files excluded ``tests/``, so 26 test files — more
than a third of the two libs' TypeScript — were never type-checked: ``vitest``
transpiles with esbuild, which strips types and reports nothing, so a test
could call a service method with the wrong argument count, or assert a field
the response type does not have, and stay green forever. Eight of the errors
lifting the exclusion revealed are of the second kind, three of them against a
field the client's own types declare under another name: an upload read as
``url`` where ``types/file.ts`` says ``download_url``, namespace stats read as
``total_entries`` where ``types/registry.ts`` says ``entity_counts``, an
incoming-references lookup read as ``references`` where the response type has
``entity``.

Lifting the exclusion in one step is not possible. The two libs carried 64
errors: 21 went with a ``@types/node`` dev dependency (the tests that read the
sources and READMEs through ``node:`` modules), and the other 43 are fixes to
test code, which CI cannot stay red for while they are worked through. So this check lands the gate with a committed
baseline, in the same shape as ``check-complexity-ratchet.py`` — which caps
existing complexity and refuses new complexity rather than demanding a clean
slate. Per-file counts, not per-lib totals: a per-lib total lets one fix
elsewhere pay for one new error here, which is the exact drift this is here to
stop.

Three ways this gate could pass without checking anything are closed
explicitly, because all three are how the exclusion stayed invisible:

- the config's ``exclude`` is inherited from the base tsconfig, which lists
  ``tests``: an omitted override silently re-blinds it, so the parsed JSON is
  checked for it before npm runs;
- a config whose ``include`` matches nothing fails only as "no errors", so
  every ``tests/**.ts(x)`` file on disk must appear in tsc's own file list;
- a run where npm is missing reports zero errors, so a non-zero exit with no
  parseable output is an error, never a pass.

Baseline entries only ever go down: a count that exceeds its entry fails as
"grew", and a count below it fails too, with the number to write back. The
backlog is therefore visible in the diff of every case that burns it down
(CASE-1436), and a stale entry cannot quietly make the gate weaker than the
code.

Usage:
    check-ts-test-types.py [--lib NAME ...] [--baseline PATH]
                           [--write-baseline] [--root DIR]

Exit 0 when every lib matches its baseline, 1 when any does. ``npm`` is run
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
DEFAULT_BASELINE = REPO / "scripts" / "ts-test-types-baseline.json"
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
    """What one lib's test type-check produced, and how it compares.

    ``blocked`` is a run that did not produce trustworthy numbers at all — the
    config cannot see the tests, npm was missing, tsc parsed nothing. It is
    kept apart from ``drift`` (counts that differ from the baseline) because
    only the latter is something ``--write-baseline`` may legitimately record.
    """

    name: str
    errors: Counted = field(default_factory=dict)
    test_files: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    drift: list[str] = field(default_factory=list)
    skipped: bool = False

    @property
    def problems(self) -> list[str]:
        return self.blocked + self.drift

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

    A non-zero exit is the normal case while the baseline holds real errors;
    a missing npm is not, and must not read as "no errors".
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
    return proc.stdout + proc.stderr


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


def count(errors: Counted, file_name: str, code: str) -> int:
    return errors.get(file_name, {}).get(code, 0)


def compare(lib: str, errors: Counted, baseline: Counted) -> list[str]:
    """Refuse growth, and refuse a baseline that is looser than the code.

    The second half is what makes the baseline shrink-only: without it an
    entry could sit at a number the tree no longer reaches, and the next
    regression up to that number would pass.
    """
    problems = []
    for file_name in sorted(set(errors) | set(baseline)):
        for code in sorted(set(errors.get(file_name, {})) | set(baseline.get(file_name, {}))):
            now, allowed = count(errors, file_name, code), count(baseline, file_name, code)
            if now > allowed:
                problems.append(
                    f"{lib}: {file_name} {code} has {now} error(s), baseline allows {allowed}"
                )
            elif now < allowed:
                advice = (
                    f"drop the {code} entry"
                    if now == 0
                    else f"lower the baseline to {now}"
                )
                problems.append(
                    f"{lib}: {file_name} {code} is down to {now} from {allowed} — {advice}"
                )
    return problems


def coverage_problems(lib: LibResult, on_disk: list[str]) -> list[str]:
    """Every test file on disk must be one tsc parsed."""
    unseen = sorted(set(on_disk) - set(lib.test_files))
    problems = [
        f"{lib.name}: {name} is on disk but was not parsed by tsconfig.test.json" for name in unseen
    ]
    if not lib.test_files:
        problems.append(f"{lib.name}: tsc parsed no test files at all")
    return problems


def load_baseline(path: Path) -> dict[str, Counted]:
    if not path.is_file():
        return {}
    counted: dict[str, Counted] = json.loads(path.read_text())
    return counted


def check_one(name: str, baseline: dict[str, Counted], root: Path) -> LibResult:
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
    lib.drift.extend(compare(name, lib.errors, baseline.get(name, {})))
    return lib


def total_errors(counted: dict[str, Counted]) -> int:
    return sum(n for files in counted.values() for codes in files.values() for n in codes.values())


def write_baseline(path: Path, results: list[LibResult], previous: dict[str, Counted]) -> int:
    """Record today's counts, so shrinking the backlog is one command.

    Refused while a lib is blocked: writing then would drop that lib's entries
    and leave the file describing a run that never type-checked anything. The
    new total is printed against the old one, so growth is a number a commit
    has to account for rather than a diff line to be missed.
    """
    blocked = [lib for lib in results if lib.blocked]
    if blocked:
        for lib in blocked:
            for problem in lib.blocked:
                print(problem)
        print("--write-baseline refused: not every lib was type-checked")
        return 1
    data = {lib.name: lib.errors for lib in results if lib.errors}
    before, after = total_errors(previous), total_errors(data)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    print(f"wrote {path}: {after} error(s) over {len(data)} lib(s), was {before}")
    return 0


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
        print(
            "fix the errors, or --write-baseline to record new counts — only for an "
            "intended change, and a raised total belongs in the commit message"
        )
        return 1
    print("test type-check matches the baseline")
    return 0


def stale_entries(baseline: dict[str, Counted], discovered: list[str]) -> list[LibResult]:
    """Baseline entries for libs that no longer have any tests to check.

    Judged against what is on disk, not against the libs this invocation was
    asked about, so the per-lib CI leg does not report its siblings stale.
    """
    return [
        LibResult(name=name, blocked=[f"{name}: in the baseline but has no tests/ to check"])
        for name in sorted(set(baseline) - set(discovered))
    ]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--lib", action="append", dest="libs", metavar="NAME")
    ap.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE)
    ap.add_argument("--write-baseline", action="store_true")
    ap.add_argument("--root", type=Path, default=REPO)
    args = ap.parse_args(argv)

    if args.write_baseline and args.libs:
        print("--write-baseline has to run over every lib; with --lib the file loses the others")
        return 1
    root = args.root.resolve()
    discovered = discover_libs(root)
    names = args.libs or discovered
    if not names:
        print("no TypeScript lib with tests found under libs/ — nothing to check")
        return 0
    baseline = load_baseline(args.baseline)
    results = [check_one(name, baseline, root) for name in names]
    results.extend(stale_entries(baseline, discovered))
    if args.write_baseline:
        return write_baseline(args.baseline, results, baseline)
    return report(results)


if __name__ == "__main__":
    sys.exit(main())
