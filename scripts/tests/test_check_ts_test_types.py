"""The TS test type-check gate: growth refused, shrink demanded, vacuity caught.

The baseline in ``scripts/ts-test-types-baseline.json`` is the only thing
standing between lifting ``tests/`` out of the libs' tsconfig exclude and a
red CI, so the rules that hold it are the contract: a new error fails, a fixed
error must be written back, and a run that checked nothing must not read as a
pass. npm is not available in this job, so the tsc output is canned — the
parsing, comparison and config checks are the parts under test.

Run with:  .venv/bin/pytest scripts/tests/test_check_ts_test_types.py
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

CHECKER = Path(__file__).resolve().parents[1] / "check-ts-test-types.py"
REPO = CHECKER.parent.parent
BASELINE = REPO / "scripts" / "ts-test-types-baseline.json"

_spec = importlib.util.spec_from_file_location("check_ts_test_types", CHECKER)
assert _spec and _spec.loader
ck = importlib.util.module_from_spec(_spec)
sys.modules["check_ts_test_types"] = ck  # dataclasses resolve their module
_spec.loader.exec_module(ck)


def _lib(tmp_path: Path, *, config: dict | None = None, package: dict | None = None,
         tests: tuple[str, ...] = ("tests/a.test.ts",)) -> Path:
    """A minimal lib directory with tests, a tsconfig.test.json and a script."""
    lib = tmp_path / "libs" / "fakelib"
    for rel in tests:
        path = lib / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("export const x = 1\n")
    if config is not None:
        (lib / "tsconfig.test.json").write_text(json.dumps(config))
    if package is not None:
        (lib / "package.json").write_text(json.dumps(package))
    return lib


GOOD_CONFIG = {
    "extends": "./tsconfig.json",
    "compilerOptions": {"rootDir": ".", "noEmit": True},
    "include": ["src/**/*.ts", "tests/**/*.ts"],
    "exclude": ["node_modules", "dist"],
}
GOOD_PACKAGE = {"scripts": {"typecheck:tests": "tsc -p tsconfig.test.json"}}


# --------------------------------------------------------------------------
# Parsing tsc's output.
# --------------------------------------------------------------------------


def test_counts_errors_per_file_and_code(tmp_path):
    output = (
        "tests/a.test.ts(3,5): error TS2339: Property 'x' does not exist.\n"
        "tests/a.test.ts(9,1): error TS2339: Property 'y' does not exist.\n"
        "tests/a.test.ts(11,2): error TS18046: 'err' is of type 'unknown'.\n"
        "  Property 'namespace' is missing in type '{}'.\n"
    )
    errors, _, orphans = ck.parse_output(output, tmp_path)
    assert errors == {"tests/a.test.ts": {"TS2339": 2, "TS18046": 1}}
    assert orphans == []


def test_collected_diagnostic_without_a_file_is_surfaced(tmp_path):
    """TS18003 is what a config matching nothing reports; it must not vanish."""
    output = "error TS18003: No inputs were found in config file 'tsconfig.test.json'.\n"
    errors, listed, orphans = ck.parse_output(output, tmp_path)
    assert errors == {} and listed == []
    assert len(orphans) == 1 and "TS18003" in orphans[0]


def test_listed_files_become_lib_relative(tmp_path):
    """Coverage is compared against paths on disk, so tsc's absolute paths are
    made lib-relative; anything outside the lib — a sibling reached through
    the `file:../wip-client` link — is not this lib's test coverage."""
    lib = tmp_path / "libs" / "fakelib"
    lib.mkdir(parents=True)
    output = (
        f"{lib}/tests/a.test.ts\n"
        f"{lib}/src/index.ts\n"
        f"{lib}/node_modules/vitest/dist/index.d.ts\n"
        f"{tmp_path}/libs/wip-client/dist/index.d.ts\n"
    )
    _, listed, _ = ck.parse_output(output, lib.resolve())
    assert listed == ["node_modules/vitest/dist/index.d.ts", "src/index.ts", "tests/a.test.ts"]


# --------------------------------------------------------------------------
# The baseline rules.
# --------------------------------------------------------------------------


def test_matching_the_baseline_passes():
    errors = {"tests/a.test.ts": {"TS2339": 2}}
    assert ck.compare("fakelib", errors, {"tests/a.test.ts": {"TS2339": 2}}) == []


def test_a_new_error_fails_and_is_named():
    problems = ck.compare(
        "fakelib",
        {"tests/a.test.ts": {"TS2339": 1}, "tests/new.test.ts": {"TS2345": 1}},
        {"tests/a.test.ts": {"TS2339": 1}},
    )
    assert problems == ["fakelib: tests/new.test.ts TS2345 has 1 error(s), baseline allows 0"]


def test_growth_within_a_known_file_and_code_fails():
    """The point of keying per (file, code): a fix elsewhere buys nothing here."""
    problems = ck.compare(
        "fakelib",
        {"tests/a.test.ts": {"TS2339": 3, "TS2345": 1}, "tests/b.test.ts": {"TS2339": 0}},
        {"tests/a.test.ts": {"TS2339": 2}, "tests/b.test.ts": {"TS2339": 2}},
    )
    assert any("tests/a.test.ts TS2339 has 3 error(s), baseline allows 2" in p for p in problems)
    # b's surplus does not cover a's deficit: each pair is judged on its own.
    assert sum("a.test.ts TS2339" in p for p in problems) == 1


def test_a_count_below_the_baseline_fails_so_the_baseline_shrinks():
    problems = ck.compare("fakelib", {"tests/a.test.ts": {"TS2339": 1}}, {"tests/a.test.ts": {"TS2339": 4}})
    assert problems == ["fakelib: tests/a.test.ts TS2339 is down to 1 from 4 — lower the baseline to 1"]


def test_a_cleared_entry_must_be_removed():
    problems = ck.compare("fakelib", {}, {"tests/a.test.ts": {"TS2339": 2}})
    assert problems == ["fakelib: tests/a.test.ts TS2339 is down to 0 from 2 — drop the TS2339 entry"]


# --------------------------------------------------------------------------
# Vacuity: the gate must not be able to pass while checking nothing.
# --------------------------------------------------------------------------


def test_config_excluding_tests_is_refused(tmp_path):
    """The footgun that hid the errors: `exclude` is inherited from the base
    tsconfig, which lists tests, unless the child overrides it."""
    blind = dict(GOOD_CONFIG, exclude=["node_modules", "dist", "tests"])
    lib = _lib(tmp_path, config=blind, package=GOOD_PACKAGE)
    problems = ck.config_problems(lib)
    assert any("'exclude' still lists tests/" in p for p in problems)


def test_config_without_an_exclude_is_refused(tmp_path):
    inherited = {k: v for k, v in GOOD_CONFIG.items() if k != "exclude"}
    lib = _lib(tmp_path, config=inherited, package=GOOD_PACKAGE)
    assert any("no 'exclude'" in p for p in ck.config_problems(lib))


def test_config_including_no_tests_path_is_refused(tmp_path):
    lib = _lib(tmp_path, config=dict(GOOD_CONFIG, include=["src/**/*.ts"]), package=GOOD_PACKAGE)
    assert any("'include' names no tests/" in p for p in ck.config_problems(lib))


def test_missing_config_or_script_is_refused(tmp_path):
    lib = _lib(tmp_path)
    problems = ck.config_problems(lib)
    assert any("tsconfig.test.json is missing" in p for p in problems)
    lib.joinpath("tsconfig.test.json").write_text(json.dumps(GOOD_CONFIG))
    lib.joinpath("package.json").write_text(json.dumps({"scripts": {}}))
    assert any("no 'typecheck:tests' script" in p for p in ck.config_problems(lib))


def test_a_test_file_tsc_did_not_parse_is_refused():
    result = ck.LibResult(name="fakelib", test_files=["tests/a.test.ts"])
    assert ck.coverage_problems(result, ["tests/a.test.ts", "tests/b.test.ts"]) == [
        "fakelib: tests/b.test.ts is on disk but was not parsed by tsconfig.test.json"
    ]


def test_parsing_no_test_files_at_all_is_refused():
    assert "fakelib: tsc parsed no test files at all" in ck.coverage_problems(ck.LibResult(name="fakelib"), [])


# --------------------------------------------------------------------------
# check_one end to end, with npm replaced by a recording stub.
# --------------------------------------------------------------------------


@pytest.fixture
def fake_lib(tmp_path, monkeypatch):
    lib = _lib(tmp_path, config=GOOD_CONFIG, package=GOOD_PACKAGE)
    monkeypatch.setattr(ck, "REPO", tmp_path)
    return lib


def test_check_one_reports_clean_when_output_matches(tmp_path, monkeypatch, fake_lib):
    output = (
        "tests/a.test.ts(1,1): error TS2339: nope.\n"
        f"{(fake_lib / 'tests' / 'a.test.ts').resolve()}\n"
    )
    monkeypatch.setattr(ck, "run_typecheck", lambda lib_dir: output)
    result = ck.check_one("fakelib", {"fakelib": {"tests/a.test.ts": {"TS2339": 1}}}, tmp_path)
    assert result.problems == []
    assert result.errors == {"tests/a.test.ts": {"TS2339": 1}}


def test_check_one_refuses_a_new_error(tmp_path, monkeypatch, fake_lib):
    monkeypatch.setattr(ck, "run_typecheck", lambda lib_dir: "tests/a.test.ts(1,1): error TS2345: nope.\n")
    result = ck.check_one("fakelib", {"fakelib": {"tests/a.test.ts": {"TS2339": 1}}}, tmp_path)
    assert any("tests/a.test.ts TS2345 has 1 error(s), baseline allows 0" in p for p in result.problems)
    # The stale TS2339 entry is caught too, in the same run.
    assert any("tests/a.test.ts TS2339 is down to 0" in p for p in result.problems)


def test_check_one_does_not_pass_when_npm_is_missing(tmp_path, monkeypatch, fake_lib):
    def boom(lib_dir):
        raise RuntimeError("npm is not on PATH")

    monkeypatch.setattr(ck, "run_typecheck", boom)
    result = ck.check_one("fakelib", {}, tmp_path)
    assert result.problems == ["fakelib: npm is not on PATH"]
    assert ck.report([result]) == 1


def test_main_reports_a_lib_the_baseline_still_lists(tmp_path, monkeypatch, fake_lib):
    """A lib whose tests went away must leave the baseline, not haunt it."""
    parsed = f"{(fake_lib / 'tests' / 'a.test.ts').resolve()}\n"
    monkeypatch.setattr(ck, "run_typecheck", lambda lib_dir: parsed)
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps({"gone": {"tests/a.test.ts": {"TS2339": 1}}}))
    assert ck.main(["--root", str(tmp_path), "--baseline", str(baseline)]) == 1


def test_main_exits_zero_and_counts_the_backlog_per_lib(tmp_path, monkeypatch, fake_lib, capsys):
    """The summary line is what a reviewer reads to see the baseline move, so
    it has to count real errors, not just the number of files."""
    a = (fake_lib / "tests" / "a.test.ts").resolve()
    output = f"tests/a.test.ts(1,1): error TS2339: nope.\ntests/a.test.ts(4,1): error TS18046: unknown.\n{a}\n"
    monkeypatch.setattr(ck, "run_typecheck", lambda lib_dir: output)
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps({"fakelib": {"tests/a.test.ts": {"TS2339": 1, "TS18046": 1}}}))
    assert ck.main(["--root", str(tmp_path), "--baseline", str(baseline)]) == 0
    assert "fakelib: 2 type error(s) in 1 test file(s)" in capsys.readouterr().out


def test_write_baseline_records_current_counts(tmp_path, monkeypatch, fake_lib, capsys):
    a = (fake_lib / "tests" / "a.test.ts").resolve()
    monkeypatch.setattr(ck, "run_typecheck", lambda lib_dir: f"tests/a.test.ts(1,1): error TS2339: nope.\n{a}\n")
    baseline = tmp_path / "baseline.json"
    assert ck.main(["--root", str(tmp_path), "--baseline", str(baseline), "--write-baseline"]) == 0
    assert json.loads(baseline.read_text()) == {"fakelib": {"tests/a.test.ts": {"TS2339": 1}}}
    assert "1 error(s) over 1 lib(s), was 0" in capsys.readouterr().out


def test_write_baseline_is_refused_when_a_lib_was_not_checked(tmp_path, monkeypatch, fake_lib):
    """Recording while tsc saw nothing would rewrite the baseline to describe
    a run that never happened — the vacuity this gate exists to catch."""
    blind = dict(GOOD_CONFIG, exclude=["node_modules", "dist", "tests"])
    (fake_lib / "tsconfig.test.json").write_text(json.dumps(blind))
    monkeypatch.setattr(ck, "run_typecheck", lambda lib_dir: "")
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps({"fakelib": {"tests/a.test.ts": {"TS2339": 1}}}))
    assert ck.main(["--root", str(tmp_path), "--baseline", str(baseline), "--write-baseline"]) == 1
    assert json.loads(baseline.read_text()) == {"fakelib": {"tests/a.test.ts": {"TS2339": 1}}}


def test_write_baseline_is_refused_over_a_lib_subset(tmp_path, monkeypatch, fake_lib):
    """A partial run would rewrite the file with one lib's entries and lose
    every other lib's backlog."""
    monkeypatch.setattr(ck, "run_typecheck", lambda lib_dir: "")
    baseline = tmp_path / "baseline.json"
    assert ck.main(["--root", str(tmp_path), "--baseline", str(baseline), "--lib", "fakelib", "--write-baseline"]) == 1
    assert not baseline.exists()


def test_a_lib_without_tests_is_skipped_not_failed(tmp_path, fake_lib):
    """The CI matrix names every lib; one without tests must pass its leg."""
    (fake_lib / "tests").rename(fake_lib / "_unused")
    result = ck.check_one("fakelib", {}, tmp_path)
    assert result.problems == [] and result.skipped
    assert ck.report([result]) == 0


def test_a_named_leg_does_not_call_its_siblings_stale():
    """wip-proxy is named by the matrix leg that has no tests/, and the two
    libs it does not check are in the baseline: naming one lib must not make
    the run report the other two as vanished."""
    assert ck.stale_entries(json.loads(BASELINE.read_text()), ck.discover_libs(REPO)) == []


# --------------------------------------------------------------------------
# The real repo: the gate is wired, and the committed baseline is honest.
# --------------------------------------------------------------------------


def test_libs_with_tests_are_discovered():
    assert ck.discover_libs(REPO) == ["wip-client", "wip-react"]


def test_both_libs_pass_the_config_checks():
    """The exclude override is load-bearing and this is the check that lives
    outside npm, so a regression in either tsconfig.test.json is caught even
    where node is absent."""
    for name in ck.discover_libs(REPO):
        assert ck.config_problems(REPO / "libs" / name) == []


def test_committed_baseline_holds_the_known_backlog():
    baseline = json.loads(BASELINE.read_text())
    assert set(baseline) == set(ck.discover_libs(REPO))
    totals = {lib: sum(n for codes in files.values() for n in codes.values()) for lib, files in baseline.items()}
    # A ceiling, not the exact count: the baseline only shrinks as the backlog
    # is fixed, and a total above what the gate landed with means someone
    # rewrote it to admit new errors.
    landed = {"wip-client": 28, "wip-react": 15}
    assert all(totals[lib] <= landed[lib] for lib in totals), totals
    for lib, files in baseline.items():
        for path, codes in files.items():
            assert path.startswith("tests/"), f"{lib}: {path} is not a test file"
            assert codes and all(n > 0 for n in codes.values()), f"{lib}: {path} has an empty entry"
