"""The TS test type-check gate: any error fails, and vacuity is caught.

The rules are the contract: a type error in a lib's tests fails, and a run
that checked nothing must not read as a pass. npm is not available in this
job, so the tsc output is canned — the parsing, reporting and config checks
are the parts under test.

Run with:  .venv/bin/pytest scripts/tests/test_check_ts_test_types.py
"""

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

CHECKER = Path(__file__).resolve().parents[1] / "check-ts-test-types.py"
REPO = CHECKER.parent.parent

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
# Every error is reported.
# --------------------------------------------------------------------------


def test_each_file_and_code_is_named_with_its_count():
    lines = ck.error_lines("fakelib", {"tests/b.test.ts": {"TS2345": 1}, "tests/a.test.ts": {"TS2339": 2, "TS18046": 1}})
    assert lines == [
        "fakelib: tests/a.test.ts TS18046 has 1 error(s)",
        "fakelib: tests/a.test.ts TS2339 has 2 error(s)",
        "fakelib: tests/b.test.ts TS2345 has 1 error(s)",
    ]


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


def test_check_one_passes_a_clean_run(tmp_path, monkeypatch, fake_lib):
    monkeypatch.setattr(ck, "run_typecheck", lambda lib_dir: f"{(fake_lib / 'tests' / 'a.test.ts').resolve()}\n")
    result = ck.check_one("fakelib", tmp_path)
    assert result.problems == []
    assert result.test_files == ["tests/a.test.ts"]


def test_check_one_refuses_any_error(tmp_path, monkeypatch, fake_lib):
    output = f"tests/a.test.ts(1,1): error TS2345: nope.\n{(fake_lib / 'tests' / 'a.test.ts').resolve()}\n"
    monkeypatch.setattr(ck, "run_typecheck", lambda lib_dir: output)
    result = ck.check_one("fakelib", tmp_path)
    assert result.problems == ["fakelib: tests/a.test.ts TS2345 has 1 error(s)"]
    assert ck.report([result]) == 1


def test_check_one_does_not_pass_when_npm_is_missing(tmp_path, monkeypatch, fake_lib):
    def boom(lib_dir):
        raise RuntimeError("npm is not on PATH")

    monkeypatch.setattr(ck, "run_typecheck", boom)
    result = ck.check_one("fakelib", tmp_path)
    assert result.problems == ["fakelib: npm is not on PATH"]
    assert ck.report([result]) == 1


def test_main_exits_nonzero_and_counts_the_errors_per_lib(tmp_path, monkeypatch, fake_lib, capsys):
    a = (fake_lib / "tests" / "a.test.ts").resolve()
    output = f"tests/a.test.ts(1,1): error TS2339: nope.\ntests/a.test.ts(4,1): error TS18046: unknown.\n{a}\n"
    monkeypatch.setattr(ck, "run_typecheck", lambda lib_dir: output)
    assert ck.main(["--root", str(tmp_path)]) == 1
    assert "fakelib: 2 type error(s) in 1 test file(s)" in capsys.readouterr().out


def test_main_exits_zero_on_a_clean_run(tmp_path, monkeypatch, fake_lib, capsys):
    monkeypatch.setattr(ck, "run_typecheck", lambda lib_dir: f"{(fake_lib / 'tests' / 'a.test.ts').resolve()}\n")
    assert ck.main(["--root", str(tmp_path)]) == 0
    assert "the libs' tests type-check" in capsys.readouterr().out


def test_a_lib_without_tests_is_skipped_not_failed(tmp_path, fake_lib):
    """The CI matrix names every lib; one without tests must pass its leg."""
    (fake_lib / "tests").rename(fake_lib / "_unused")
    result = ck.check_one("fakelib", tmp_path)
    assert result.problems == [] and result.skipped
    assert ck.report([result]) == 0


# --------------------------------------------------------------------------
# The run itself: npm's exit status is part of the answer.
# --------------------------------------------------------------------------


class _Proc:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _stub_npm(monkeypatch, proc: _Proc) -> None:
    """The gate's subprocess.run, answering with `proc` and running nothing."""
    monkeypatch.setattr(ck, "subprocess", SimpleNamespace(run=lambda *a, **kw: proc))


def test_a_clean_exit_returns_the_output(monkeypatch, tmp_path):
    _stub_npm(monkeypatch, _Proc(0, stdout=f"{tmp_path}/tests/a.test.ts\n"))
    assert ck.run_typecheck(tmp_path) == f"{tmp_path}/tests/a.test.ts\n"


def test_a_failing_exit_with_diagnostics_returns_the_output(monkeypatch, tmp_path):
    """A non-zero exit naming diagnostics is tsc reporting type errors: the
    output comes back so they are counted, not treated as a broken run."""
    out = "tests/a.test.ts(1,1): error TS2345: nope.\n"
    _stub_npm(monkeypatch, _Proc(2, stdout=out))
    assert ck.run_typecheck(tmp_path) == out


def test_a_failing_exit_without_a_diagnostic_raises(monkeypatch, tmp_path):
    """A run that died before checking names no error; the exit status is all
    there is, and reading it is what stops this reading as a pass."""
    _stub_npm(monkeypatch, _Proc(2, stderr="npm ERR! could not determine executable to run\n"))
    with pytest.raises(RuntimeError) as excinfo:
        ck.run_typecheck(tmp_path)
    assert "exited 2" in str(excinfo.value)


def test_a_run_that_died_is_blocked_and_fails(tmp_path, monkeypatch, fake_lib):
    _stub_npm(monkeypatch, _Proc(2, stderr="npm ERR! no such file\n"))
    result = ck.check_one("fakelib", tmp_path)
    assert result.total == 0 and len(result.blocked) == 1 and "exited 2" in result.blocked[0]
    assert ck.report([result]) == 1


def test_the_hint_is_printed_only_for_a_run_with_type_errors(capsys):
    blocked = ck.LibResult(name="fakelib", blocked=["fakelib: npm is not on PATH"])
    assert ck.report([blocked]) == 1
    assert "fix them" not in capsys.readouterr().out

    failing = ck.LibResult(name="fakelib", errors={"tests/a.test.ts": {"TS2345": 1}})
    assert ck.report([failing]) == 1
    assert "fix them" in capsys.readouterr().out


# --------------------------------------------------------------------------
# The real repo: the gate is wired.
# --------------------------------------------------------------------------


def test_libs_with_tests_are_discovered():
    assert ck.discover_libs(REPO) == ["wip-client", "wip-react"]


def test_both_libs_pass_the_config_checks():
    """The exclude override is load-bearing and this is the check that lives
    outside npm, so a regression in either tsconfig.test.json is caught even
    where node is absent."""
    for name in ck.discover_libs(REPO):
        assert ck.config_problems(REPO / "libs" / name) == []
