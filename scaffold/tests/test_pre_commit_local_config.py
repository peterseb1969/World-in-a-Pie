"""The shipped pre-commit hook refuses local config and secrets at any path.

The hook read the staged paths from `git diff --cached --name-only`, which
C-quotes a path holding a non-ASCII byte, a '"', a backslash or a control
character under git's default core.quotePath. The quoted string matched none
of the anchored path patterns and, handed back to git as a pathspec, named no
file, so a `.env` under such a directory, or a key in a file there, was
committed with no word. Paths are now read NUL-delimited and handed back as
`:(literal)` pathspecs, which also covers names starting with ':' or holding
glob characters. Each case runs the hook as installed, in a scratch
repository, with HOME pointed away from this machine's real secrets.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
HOOK = REPO / "scaffold" / "templates" / "hooks" / "pre-commit-local-config.sh"
# The oldest bash the hook must run under: macOS ships 3.2 as /bin/bash.
BASH = "/bin/bash" if Path("/bin/bash").exists() else shutil.which("bash")
KEY = "sk-ant-" + "a" * 32
LOCAL_SECRET = "s3cr3t-value-from-this-machine"


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True)


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    root = tmp_path / "app"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.quotePath", "true")  # git's default, whatever ~/.gitconfig says
    home = tmp_path / "home"
    secrets = home / ".wip-deploy" / "dev" / "secrets"
    secrets.mkdir(parents=True)
    (secrets / "api-key").write_text(LOCAL_SECRET + "\n")
    env = {**os.environ, "HOME": str(home), "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    return root, env


def _hook(root: Path, env: dict[str, str], path: str, text: str) -> subprocess.CompletedProcess:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    subprocess.run(["git", "-C", str(root), "add", "-f", "--", f":(literal){path}"],
                   check=True, capture_output=True, env=env)
    return subprocess.run([BASH, str(HOOK)], cwd=root, env=env, capture_output=True, text=True, timeout=60)


# Every directory shape that git quotes, plus the plain ASCII baseline: a
# test that passes on the baseline alone proves nothing about the fix.
DIRECTORIES = ["docs", "docs/設計", 'docs/a"b', "docs/back\\slash", "docs/tab\there"]


@pytest.mark.parametrize("directory", DIRECTORIES)
def test_a_local_env_file_is_refused_at_any_path(repo, directory):
    root, env = repo
    result = _hook(root, env, f"{directory}/.env", "A=1\n")
    assert result.returncode == 1, result.stderr
    assert "local environment config" in result.stderr


@pytest.mark.parametrize("directory", DIRECTORIES)
def test_a_key_shape_is_refused_at_any_path(repo, directory):
    root, env = repo
    result = _hook(root, env, f"{directory}/notes.txt", f"token {KEY}\n")
    assert result.returncode == 1, result.stderr
    assert "Anthropic API key" in result.stderr


@pytest.mark.parametrize("directory", DIRECTORIES)
def test_a_secret_value_from_this_machine_is_refused_at_any_path(repo, directory):
    root, env = repo
    result = _hook(root, env, f"{directory}/config.txt", f"key={LOCAL_SECRET}\n")
    assert result.returncode == 1, result.stderr
    assert "value of a secret from this machine" in result.stderr


@pytest.mark.parametrize("name", [":odd.txt", "[a].txt", "*.txt"])
def test_a_name_git_would_read_as_pathspec_magic_is_checked_as_itself(repo, name):
    root, env = repo
    result = _hook(root, env, name, f"token {KEY}\n")
    assert result.returncode == 1, result.stderr


@pytest.mark.parametrize("directory", DIRECTORIES)
def test_an_ordinary_file_passes(repo, directory):
    root, env = repo
    result = _hook(root, env, f"{directory}/readme.md", "nothing secret here\n")
    assert result.returncode == 0, result.stderr


def test_nothing_staged_passes(repo):
    root, env = repo
    result = subprocess.run([BASH, str(HOOK)], cwd=root, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


# --- collecting this machine's secret values in one pass ----------------------
#
# The gate reads every file under ~/.wip-deploy/*/secrets/ in one awk run (it
# forked a subshell per file, over a second per commit on a host with many
# installs). Each file's value is its content with every CR and LF removed,
# kept when 12 characters or longer.


def _secret(env: dict[str, str], install: str, name: str, content: bytes) -> None:
    secrets = Path(env["HOME"]) / ".wip-deploy" / install / "secrets"
    secrets.mkdir(parents=True, exist_ok=True)
    (secrets / name).write_bytes(content)


@pytest.mark.parametrize("content, value", [
    (b"value-from-another-install\n", "value-from-another-install"),
    (b"crlf-secret-value-here\r\n", "crlf-secret-value-here"),
    (b"no-trailing-newline-value", "no-trailing-newline-value"),
    (b"split-across-\nlines-value\n", "split-across-lines-value"),
])
def test_every_install_and_file_shape_is_collected(repo, content, value):
    root, env = repo
    _secret(env, "other", "token", content)
    _secret(env, "other", "empty", b"")
    result = _hook(root, env, "notes.txt", f"x={value}\n")
    assert result.returncode == 1, result.stderr
    assert "value of a secret from this machine" in result.stderr


def test_a_value_shorter_than_twelve_characters_is_not_collected(repo):
    root, env = repo
    _secret(env, "other", "short", b"elevenchars\n")
    result = _hook(root, env, "notes.txt", "x=elevenchars\n")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("value", ["first-file-value", "second-file-value", "third-file-value"])
def test_each_file_is_its_own_value_when_read_in_one_pass(repo, value):
    # One awk run reads every file; were neighbouring files joined into one
    # value, a file's own value alone would no longer match. The empty file
    # in the middle must not join its neighbours either.
    root, env = repo
    _secret(env, "a", "1", b"first-file-value\n")
    _secret(env, "a", "2", b"")
    _secret(env, "a", "3", b"second-file-value")
    _secret(env, "a", "4", b"third-file-value\n")
    result = _hook(root, env, "notes.txt", f"x={value}\n")
    assert result.returncode == 1, result.stderr


def _awk_is_busybox() -> bool:
    out = subprocess.run(["awk", "--help"], capture_output=True, text=True)
    return "BusyBox" in out.stdout + out.stderr


@pytest.mark.skipif(_awk_is_busybox(), reason=(
    "BusyBox awk ends a line at a NUL and reads the rest as the next line, so "
    "the value joins both parts and does not match the part before the NUL"))
def test_a_secret_file_with_a_nul_byte_is_read_up_to_the_nul(repo):
    # The awk that reads every secret file in one pass cuts each line at its
    # first NUL byte. BSD awk does so by itself; gawk and mawk (Linux, CI)
    # kept the NUL and the rest in the value, which then matched nothing, so
    # the hook cuts it explicitly. wip-deploy writes its secrets as text; in a
    # binary file each line is cut at its own first NUL and the lines are
    # joined, and the value counts when the result is 12 characters or longer.
    root, env = repo
    _secret(env, "other", "binary", b"visible-part-before\0rest\n")
    result = _hook(root, env, "notes.txt", "x=visible-part-before\n")
    assert result.returncode == 1, result.stderr


def _secret_reader() -> str:
    """The hook's own awk program that reads the secret files."""
    import re

    return re.search(r"awk '(BEGIN \{ nul.*?)' \\\n", HOOK.read_text(), re.S).group(1)


def test_a_secret_file_that_cannot_be_opened_does_not_drop_the_others(tmp_path):
    """Every awk stops at an operand it cannot open, and the value of the
    file before it was lost too, so check 2 passed a commit carrying it. A
    file removed after the list was built is now skipped and named in a
    note, and the others are still read."""
    (tmp_path / "a").write_text("secret-value-aaaa\n")
    (tmp_path / "b").write_text("secret-value-bbbb\n")
    result = subprocess.run(
        ["awk", _secret_reader(), "a", "gone", "b"],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["secret-value-aaaa", "secret-value-bbbb"]
    assert "1 secret file(s) could not be read" in result.stderr


def test_with_every_secret_file_gone_the_reader_refuses_and_does_not_read_stdin(tmp_path):
    """Nothing could be read, so check 2 cannot run: the reader exits non-zero,
    which refuses the commit."""
    result = subprocess.run(
        ["awk", _secret_reader(), "gone-1", "gone-2"],
        cwd=tmp_path, input="secret-from-stdin-xxxx\n", capture_output=True, text=True, timeout=30,
    )
    assert result.returncode != 0
    assert result.stdout == ""


# --- secret paths this user cannot read ----------------------------------------
#
# Before this, a path the listing could not read fell off the list in silence
# and nothing was checked against its value. Five shapes reach it: a secret
# file the committing user cannot read; a secrets folder they cannot open
# (wip-deploy chmods a secrets folder 0700 when it writes one, so a folder left
# by a deploy run under another uid gives the glob no file); the install folder
# above it, which wip-deploy chmods 0700 when it writes the install tree and
# which then hides that secrets folder from the listing too; ~/.wip-deploy
# itself closed, which hides every install at once; and a key file that .env or
# .claude/kb.json names but that cannot be read. Each is counted now: the gate
# refuses when this host has such paths and none of its secret files could be
# read, and names the count in a note when some could. A host with nothing to
# read passes, as before.
#
# Root ignores the permission bits, so `-r` holds for every file and none of
# these shapes can be made: skipped there instead of passing vacuously.

skip_root = pytest.mark.skipif(os.geteuid() == 0,
                              reason="root reads every file, so `-r` never fails here")

NOTE_ONE = "1 secret file(s) or folder(s) on this host could not be read"


def _secrets_dir(env: dict[str, str], install: str = "dev") -> Path:
    return Path(env["HOME"]) / ".wip-deploy" / install / "secrets"


def _unreadable(path: Path, content: str = "a-secret-value-too-dark-to-read\n") -> Path:
    path.write_text(content)
    path.chmod(0o000)
    return path


@skip_root
def test_a_commit_is_refused_when_the_only_secret_file_cannot_be_read(repo):
    root, env = repo
    key = _secrets_dir(env) / "api-key"
    key.chmod(0o000)
    try:
        result = _hook(root, env, "readme.md", "nothing secret here\n")
    finally:
        key.chmod(0o600)
    assert result.returncode == 1, result.stderr
    assert "none could be read" in result.stderr


@skip_root
def test_a_commit_is_refused_when_the_secrets_folder_cannot_be_listed(repo):
    # The folder itself is closed, so the file glob never sees its contents.
    root, env = repo
    secrets = _secrets_dir(env)
    secrets.chmod(0o000)
    try:
        result = _hook(root, env, "readme.md", "nothing secret here\n")
    finally:
        secrets.chmod(0o700)
    assert result.returncode == 1, result.stderr
    assert "none could be read" in result.stderr


@skip_root
def test_a_commit_is_refused_when_the_deploy_folder_cannot_be_listed(repo):
    # Nothing under it can be found at all, so one count covers the host.
    root, env = repo
    wip_deploy = Path(env["HOME"]) / ".wip-deploy"
    wip_deploy.chmod(0o000)
    try:
        result = _hook(root, env, "readme.md", "nothing secret here\n")
    finally:
        wip_deploy.chmod(0o755)
    assert result.returncode == 1, result.stderr
    assert "none could be read" in result.stderr


@skip_root
def test_a_commit_is_refused_when_the_install_folder_cannot_be_searched(repo):
    # The install folder sits above its secrets folder, so closing it hides that
    # folder from `*/secrets` too: without search permission on the install
    # folder, `secrets` cannot be looked up inside it.
    root, env = repo
    install = Path(env["HOME"]) / ".wip-deploy" / "dev"
    install.chmod(0o000)
    try:
        result = _hook(root, env, "readme.md", "nothing secret here\n")
    finally:
        install.chmod(0o700)
    assert result.returncode == 1, result.stderr
    assert "1 secret file(s) or folder(s)" in result.stderr
    assert "none could be read" in result.stderr


@skip_root
def test_a_commit_passes_when_the_install_folder_can_be_searched_but_not_read(repo):
    # The install folder is traversed to the fixed name `secrets`, not listed,
    # so execute alone is enough: a folder the user can search but not read
    # hides nothing. With no secret files to read the gate counted the folder
    # as unreadable and refused; it now passes.
    root, env = repo
    install = Path(env["HOME"]) / ".wip-deploy" / "dev"
    (_secrets_dir(env) / "api-key").unlink()
    install.chmod(0o100)
    try:
        result = _hook(root, env, "readme.md", "nothing secret here\n")
    finally:
        install.chmod(0o700)
    assert result.returncode == 0, result.stderr
    assert "could not be read" not in result.stderr


@skip_root
def test_a_key_file_named_in_local_config_that_cannot_be_read_is_counted(repo):
    root, env = repo
    dark = _unreadable(Path(env["HOME"]) / "config-key")
    # .env is read from the working tree; staging it would trip check 1.
    (root / ".env").write_text(f"WIP_API_KEY_FILE={dark}\n")
    try:
        result = _hook(root, env, "readme.md", "nothing secret here\n")
    finally:
        dark.chmod(0o600)
    assert result.returncode == 0, result.stderr
    assert NOTE_ONE in result.stderr


@skip_root
def test_a_commit_is_refused_when_the_config_names_the_only_secret_and_it_cannot_be_read(repo):
    root, env = repo
    dark = _unreadable(Path(env["HOME"]) / "config-key")
    key = _secrets_dir(env) / "api-key"
    key.chmod(0o000)
    (root / ".env").write_text(f"MY_API_KEY_FILE={dark}\n")
    try:
        result = _hook(root, env, "readme.md", "nothing secret here\n")
    finally:
        dark.chmod(0o600)
        key.chmod(0o600)
    assert result.returncode == 1, result.stderr
    assert "2 secret file(s) or folder(s)" in result.stderr
    assert "none could be read" in result.stderr


@skip_root
def test_an_unreadable_secret_is_named_in_a_note_while_the_readable_ones_pass(repo):
    root, env = repo
    _unreadable(_secrets_dir(env) / "old-key")
    try:
        result = _hook(root, env, "readme.md", "nothing secret here\n")
    finally:
        (_secrets_dir(env) / "old-key").chmod(0o600)
    assert result.returncode == 0, result.stderr
    assert NOTE_ONE in result.stderr


@skip_root
def test_the_readable_secrets_are_still_checked_when_another_cannot_be_read(repo):
    root, env = repo
    _unreadable(_secrets_dir(env) / "old-key")
    try:
        result = _hook(root, env, "notes.txt", f"key={LOCAL_SECRET}\n")
    finally:
        (_secrets_dir(env) / "old-key").chmod(0o600)
    assert result.returncode == 1, result.stderr
    assert "value of a secret from this machine" in result.stderr
    assert NOTE_ONE in result.stderr


# Nothing to read is not the same as something unreadable: these hosts pass.

def test_a_key_file_entry_that_points_at_nothing_does_not_refuse(repo):
    root, env = repo
    (root / ".env").write_text("MY_API_KEY_FILE=~/no-such-install/secrets/api-key\n")
    result = _hook(root, env, "readme.md", "nothing secret here\n")
    assert result.returncode == 0, result.stderr


def test_an_empty_secrets_folder_does_not_refuse(repo):
    root, env = repo
    secrets = _secrets_dir(env)
    shutil.rmtree(secrets)
    secrets.mkdir()
    result = _hook(root, env, "readme.md", "nothing secret here\n")
    assert result.returncode == 0, result.stderr


def test_an_unreadable_certificate_or_dotfile_is_not_counted(repo):
    # Check 2 covers neither, so neither counts as a path it could not read.
    root, env = repo
    secrets = _secrets_dir(env)
    shutil.rmtree(secrets)
    secrets.mkdir()
    paths = [_unreadable(secrets / name, "not-a-secret-value-at-all\n")
             for name in ("host.crt", ".DS_Store")]
    try:
        result = _hook(root, env, "readme.md", "nothing secret here\n")
    finally:
        for path in paths:
            path.chmod(0o600)
    assert result.returncode == 0, result.stderr


def test_an_install_folder_and_secrets_folder_at_0700_are_not_counted(repo):
    # The modes wip-deploy leaves on the host that ran the deploy: install
    # folder 0700, secrets folder 0700, key file 0600. Nothing is closed to
    # the committer there, so counting a closed install folder must not
    # refuse the host that owns it.
    root, env = repo
    install = Path(env["HOME"]) / ".wip-deploy" / "dev"
    secrets = install / "secrets"
    install.chmod(0o700)
    secrets.chmod(0o700)
    (secrets / "api-key").chmod(0o600)
    result = _hook(root, env, "readme.md", "nothing secret here\n")
    assert result.returncode == 0, result.stderr
    assert "could not be read" not in result.stderr


def test_the_gate_itself_passes_its_own_checks(repo):
    """Check 3 reads .githooks/pre-commit too; the shipped gate's own patterns
    do not match its text."""
    root, env = repo
    result = _hook(root, env, ".githooks/pre-commit", HOOK.read_text())
    assert result.returncode == 0, result.stderr


def test_a_credential_added_to_the_gate_is_refused(repo):
    """An app extends .githooks/pre-commit; a key pasted into it is caught."""
    root, env = repo
    result = _hook(root, env, ".githooks/pre-commit", HOOK.read_text() + f"# token {KEY}\n")
    assert result.returncode == 1


def test_an_added_line_starting_with_plus_plus_is_checked(repo):
    # The diff shows it as "+++…", the shape of the file header the checks skip.
    root, env = repo
    result = _hook(root, env, "notes.txt", f"++{LOCAL_SECRET}\n++token {KEY}\n")
    assert "value of a secret from this machine" in result.stderr
    assert "Anthropic API key" in result.stderr


def test_a_host_without_wip_deploy_passes_and_does_not_wait_on_stdin(repo):
    root, env = repo
    shutil.rmtree(Path(env["HOME"]) / ".wip-deploy")
    result = _hook(root, env, "readme.md", "nothing secret here\n")
    assert result.returncode == 0, result.stderr
    result = _hook(root, env, "notes.txt", f"token {KEY}\n")
    assert result.returncode == 1, result.stderr
