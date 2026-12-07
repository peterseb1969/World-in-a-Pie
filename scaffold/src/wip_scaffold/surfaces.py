"""The surface matrix — content-family surfaces for both roles.

All file surfaces live here: content propagation (CLAUDE.md, settings,
commands, playbooks, reference docs, hook, wake-rollover, session-role,
app-meta), .mcp.json, distribution (client-lib tarballs, toolkit wheel,
bootstrap templates, query preset, the synced lockfile), and .env.
ACTIONS — anything with an external side effect (venv bootstrap,
enable_kb, the namespace upsert, npm/wheel builds, the npm run behind the
lockfile sync, git init) — stay in the bash
wrappers permanently; the boundary rule is in the design doc §3b: if it
can't be expressed as "write these bytes under this policy", it's an
action. Create-only surfaces (bootstrap, query preset, .env) are
CREATE_ONLY: on a refresh run (--refresh) the engine writes only the
targets that do not exist yet, so a refresh never overwrites app code. The
guard keys on the declared refresh, not on what exists: a create may
merge into a file already there (the query preset's .gitignore). The
app wrapper declares the refresh for any populated directory, and passes
these flags only on create, or on a refresh that retrofits a missing file
(.env, an absent templates/bootstrap/).

Every entry carries a substantive rationale — the incident lesson written
out, not a ticket number — and the unit tests pin each policy's behavior
so "why is this here" survives refactors.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .engine import Context, Policy, Surface, written
from .render import render

# --- shared producers --------------------------------------------------------

def _template(ctx: Context, rel: str) -> str:
    return (ctx.wip_root / "scaffold/templates" / rel).read_text()


def _commands(ctx: Context, source_subdir: str) -> dict[str, bytes]:
    src = ctx.wip_root / "docs/slash-commands" / source_subdir
    if not src.is_dir():
        # The commands surface wipes the installed set before it copies; an
        # empty copy would leave the agent with no commands at all.
        raise FileNotFoundError(f"slash-command source directory not found: {src}")
    out: dict[str, bytes] = {}
    for p in sorted(src.glob("*.md")):
        if p.name == "wip-case.md" and not ctx.tier3:
            continue  # tier 2 has no KB: shipping /wip-case would error on use
        out[f".claude/commands/{p.name}"] = p.read_bytes()
    return out


# The slim profile's command set: the shared phase commands, minus the ones a
# small-context agent never used, with its own short wake, setup and report.
SLIM_DROPPED_COMMANDS = {
    "wip-analyst.md", "wip-add-app.md", "wip-bootstrap.md", "wip-fireside.md", "wip-status.md",
}


def _slim_commands(ctx: Context) -> dict[str, bytes]:
    out = {k: v for k, v in _commands(ctx, "app-builder").items()
           if Path(k).name not in SLIM_DROPPED_COMMANDS}
    out.update(_commands(ctx, "app-slim"))
    return out


def _wake_brief(ctx: Context) -> dict[str, bytes]:
    src = ctx.wip_root / "agent-scripts/src/wake_brief.py"
    return {".claude/scripts/wake-brief.py": src.read_bytes()}


def _wake_rollover(ctx: Context) -> dict[str, bytes]:
    src = ctx.wip_root / "agent-scripts/src/wake_rollover.py"
    return {".claude/scripts/wake-rollover.py": src.read_bytes()}


def _yac_status(ctx: Context) -> dict[str, bytes]:
    src = ctx.wip_root / "agent-scripts/src/yac_status.py"
    return {".claude/scripts/yac-status.py": src.read_bytes()}


def _set_phase(ctx: Context) -> dict[str, bytes]:
    src = ctx.wip_root / "agent-scripts/src/set_phase.py"
    return {".claude/scripts/set-phase.py": src.read_bytes()}


def _log_commit(ctx: Context) -> dict[str, bytes]:
    src = ctx.wip_root / "agent-scripts/src/log_commit.py"
    return {".claude/scripts/log-commit.py": src.read_bytes()}


def _session_role(ctx: Context) -> dict[str, bytes]:
    dest = ctx.target_root / ".claude/.session-role"
    if ctx.role_prefix:
        return {".claude/.session-role": (ctx.role_prefix + "\n").encode()}
    if dest.exists():
        ctx.notes.append(f"Kept: .claude/.session-role ({dest.read_text().strip()})")
        return {}
    ctx.notes.append(
        "WARNING: no --prefix given and no .claude/.session-role present. "
        "/wip-setup and /wip-wake need it to mint session IDs."
    )
    return {}


def _post_commit_log(ctx: Context) -> dict[str, bytes]:
    if (ctx.target_root / ".githooks/post-commit").exists():
        ctx.notes.append("Kept: .githooks/post-commit (app-owned once present)")
        return {}
    return {".githooks/post-commit": _template(ctx, "hooks/post-commit-log.sh").encode()}


# sha256 of every pre-commit gate the scaffold shipped before the current
# one, with what the current gate does that it did not. A clone still holding
# one of these byte for byte never extended it, so a refresh replaces it with
# the current gate; any other content is the app's and is kept.
SUPERSEDED_PRE_COMMIT_GATES = {
    # The first shipped gate read the staged paths C-quoted, so a .env or a
    # key under a directory with a non-ASCII character, a '"' or a backslash
    # passed every check.
    "353e2fb9ad99e3febff94980799dcfbb289beb79db9268cdc0fdd9113e812035": (
        "it let a .env or a key through under a directory whose name has a "
        "non-ASCII character, a '\"' or a backslash"
    ),
    # The second read each secret file in its own subshell and diffed each
    # staged file twice: on a host with many installs, over a second on every
    # commit before it looked at what was staged.
    "5d5ff58876c6b637279624ebd7a2b753dfcae42ba480eb343ce0eff4ee2e42fc": (
        "it read this host's secret files one subshell at a time, which on a "
        "host with many installs added over a second to every commit"
    ),
    # The third read every secret file in one awk, which kept a NUL byte and
    # what follows it inside the value on gawk and mawk, so a binary secret
    # file was never matched on Linux.
    "04d32124d1867576c923c31bc694a094851f51f6e6c1ac10f209ae4c53c2e1c5": (
        "on Linux it never matched a secret file containing a NUL byte"
    ),
    # The fourth stopped at a secret file it could not open, and lost the
    # value of the file before it too, so a commit carrying either passed.
    "bc04e85dec2b801f52e8ddba851dcd7b74c158db86fdc4646b9812028aa90cd8": (
        "a secret file removed or made unreadable after it was listed stopped "
        "the check, and a commit carrying another secret's value passed"
    ),
    # The fifth passed a commit when no secret file could be opened, and did
    # not look for credential shapes in .githooks/pre-commit itself, the file
    # an app extends.
    "f323e92084a8a5826ac9f0494d85e3739e7d5be72d260ca084654951db6a0d6a": (
        "it passed a commit when none of this host's secret files could be "
        "opened, and did not check .githooks/pre-commit itself for credential "
        "shapes"
    ),
    # The sixth took no note of a secret path it could not read: an unreadable
    # file fell off the list, and a secrets folder closed to the committing user
    # gave the listing no file at all — wip-deploy chmods a secrets folder 0700
    # when it writes one, so a folder left by a deploy run under another uid is
    # that shape, and a closed ~/.wip-deploy hides every install. Such a host
    # had nothing to compare against, and the commit passed.
    "285833ab90cb29f711849d8adf60dab73c24b0644e53bb8062abbb7db638a780": (
        "it took no note of a secret file or secrets folder it could not read, "
        "and passed the commit having compared nothing on a host whose secrets "
        "were closed to the committing user"
    ),
    # The seventh counted an install folder as unreadable when it only needed to
    # be searched: the install folder is traversed to the fixed name `secrets`,
    # not listed, so execute alone is enough. With an execute-only install
    # folder and no secret files to read, the commit was refused.
    "4cf42bef8b9f2ba6791ee478bd5bbca26137f0bd3d14458067caa7dab3e1f926": (
        "it counted an install folder that could be searched but not read, so a "
        "host with an execute-only install folder and no secret files was refused"
    ),
}


def _pre_commit_gate(ctx: Context) -> dict[str, bytes]:
    current = _template(ctx, "hooks/pre-commit-local-config.sh").encode()
    target = ctx.target_root / ".githooks/pre-commit"
    if not target.exists():
        return {".githooks/pre-commit": current}
    existing = target.read_bytes()
    if existing == current:
        ctx.notes.append("Kept: .githooks/pre-commit (app-owned once present)")
        return {}
    superseded = SUPERSEDED_PRE_COMMIT_GATES.get(hashlib.sha256(existing).hexdigest())
    if superseded:
        ctx.notes.append(
            f"{written(ctx, 'Replaced', 'Would replace')}: .githooks/pre-commit was an "
            f"earlier shipped gate, unmodified; {superseded}"
        )
        return {".githooks/pre-commit": current}
    ctx.notes.append(
        "WARNING: .githooks/pre-commit differs from the shipped gate and was kept "
        "(app-owned). Compare it with scaffold/templates/hooks/pre-commit-local-config.sh: "
        "earlier shipped gates read staged paths with `git diff --cached --name-only`, "
        "which quotes a path with a non-ASCII character, a '\"' or a backslash, so such "
        "a .env or key was committed unchecked (read them NUL-delimited, `-z`); read "
        "each secret file under ~/.wip-deploy in its own subshell, which slowed every "
        "commit on a host with many installs (read them in one pass); kept a NUL byte "
        "inside a secret's value on gawk and mawk, so a binary secret never matched "
        "(cut each line at its NUL); stopped at a secret file they could not open "
        "(skip it with a note); passed a commit when none could be opened (refuse it); "
        "took no note of a secret file or secrets folder this user could not "
        "read, or of an install folder this user could not search (count them, "
        "and refuse the commit when none of this host's secret files could be "
        "read); and skipped check 3 for .githooks/pre-commit (check it too)."
    )
    return {}


KB_JSON_EXAMPLE = """{
  "kb_app_url": "https://<kb-host>",
  "kb_api_key_file": "<path to the KB API key file issued with this installation>"
}
"""


def _kb_json_example(ctx: Context) -> dict[str, bytes]:
    if not ctx.tier3 or (ctx.target_root / ".claude/kb.json.example").exists():
        return {}
    return {".claude/kb.json.example": KB_JSON_EXAMPLE.encode()}


def mcp_json_surface(python_path: str, base_url: str, key_file: str) -> Surface:
    """Shared .mcp.json writer for both roles (the two bash heredocs had the
    same shape and were drifting apart independently). The key is always a
    key FILE, so rotation applies without re-running the scaffold; an empty
    one is refused here, at the layer that writes the file, not only by the
    wrappers that resolve it. The remote (ssh/http) backend transports write
    different shapes and stay in bash; they simply don't request this
    surface.

    Only the `wip` server is the scaffold's. Every other entry in an
    existing .mcp.json (an MCP server the project added itself, e.g. a
    browser driver for QA) and any other top-level key is kept; the file is
    written exactly as before when there is nothing else to keep."""
    if not key_file:
        raise ValueError(".mcp.json needs an API key file (--mcp-key-file); none was given")
    key_line = f'"WIP_API_KEY_FILE": "{key_file}"'
    body = f"""{{
  "mcpServers": {{
    "wip": {{
      "type": "stdio",
      "command": "{python_path}",
      "args": ["-m", "wip_mcp.server"],
      "env": {{
        {key_line},
        "REGISTRY_URL": "{base_url}",
        "DEF_STORE_URL": "{base_url}",
        "TEMPLATE_STORE_URL": "{base_url}",
        "DOCUMENT_STORE_URL": "{base_url}",
        "REPORTING_SYNC_URL": "{base_url}",
        "WIP_VERIFY_TLS": "false"
      }}
    }}
  }}
}}
"""
    def produce(ctx: Context) -> dict[str, bytes]:
        existing_path = ctx.target_root / ".mcp.json"
        if not existing_path.is_file():
            return {".mcp.json": body.encode()}
        # A file that cannot be read is kept like one that cannot be parsed:
        # its content is unknown, and a rewrite would succeed anyway (the
        # atomic replace needs the directory's permissions, not the file's).
        # The file is gitignored, so nothing could restore what a rewrite
        # destroyed.
        fix = "Fix .mcp.json"
        try:
            existing = json.loads(existing_path.read_text(encoding="utf-8"))
            problem = None
        except OSError as e:
            existing, problem = None, f"could not be read ({e.strerror or e})"
            fix = "Make .mcp.json readable"
        except (ValueError, UnicodeDecodeError) as e:
            existing, problem = None, f"is not valid JSON ({e})"
        if problem is None and not isinstance(existing, dict):
            problem = "is not a JSON object"
        if problem is None and not isinstance(existing.get("mcpServers", {}), dict):
            problem = 'has an "mcpServers" that is not an object'
        if problem is not None:
            # Hand-edited config: a comment or a trailing comma is enough to
            # fail the parse. Keep the file, as settings files are kept.
            ctx.notes.append(
                f"NOTICE: .mcp.json {problem} — left untouched; the scaffold's version "
                f"{written(ctx, 'was written', 'would be written')} to .mcp.json.refresh. "
                f"{fix}, then re-run."
            )
            return {".mcp.json.refresh": body.encode()}
        servers = existing.get("mcpServers", {})
        others = {k: v for k, v in servers.items() if k != "wip"}
        extra_keys = {k: v for k, v in existing.items() if k != "mcpServers"}
        if not others and not extra_keys:
            return {".mcp.json": body.encode()}
        merged = {**extra_keys, "mcpServers": {**json.loads(body)["mcpServers"], **others}}
        ctx.notes.append(f"Kept in .mcp.json: {', '.join(sorted(others)) or 'other top-level keys'}")
        return {".mcp.json": (json.dumps(merged, indent=2) + "\n").encode()}

    return Surface(
        name="mcp-json",
        policy=Policy.REGENERATE,
        rationale="one writer for both roles ends the two-heredoc drift; key file over literal so rotation needs no re-scaffold; only the wip server is regenerated, servers the project added are kept",
        produce=produce,
    )


BOOTSTRAP_TEMPLATES = [
    "bootstrap.server.ts.template",
    "bootstrap.routes.ts.template",
    "BootstrapGate.tsx.template",
]

# Inert seed stubs (the loader skips `_`-prefixed files) copied verbatim:
# JSON cannot carry the `//` banner, so seed/README.md says they are
# genesis copies instead.
BOOTSTRAP_SEED_STUBS = [
    "seed/README.md",
    "seed/_namespaces.example.json",
    "seed/views/_00_example.json",
]


def bootstrap_surface() -> Surface:
    """Genesis copies of the bootstrap starting points, each stamped with a
    banner naming the source commit and a delete-after-use instruction — an
    unmarked frozen copy invites grepping it as canonical scaffold behavior
    (that misread has shipped fixes against long-drifted code). The wrapper
    decides WHEN to seed (create: always; refresh: only on explicit retrofit
    of a dir that is absent — never resurrect a deliberately deleted one);
    this surface only knows HOW. The emitted banner text reproduces the
    legacy scripts byte-for-byte (golden-pinned output)."""

    def produce(ctx: Context) -> dict[str, bytes]:
        import datetime
        import subprocess

        src_dir = ctx.wip_root / "apps/templates/bootstrap"
        if not src_dir.is_dir():
            ctx.notes.append(f"Warning: {src_dir} not found, skipping bootstrap templates")
            return {}
        try:
            sha = subprocess.run(
                ["git", "-C", str(ctx.wip_root), "rev-parse", "--short", "HEAD"],
                capture_output=True, text=True, timeout=15,
            ).stdout.strip() or "unknown"
        except Exception:
            sha = "unknown"
        date = datetime.date.today().isoformat()
        banner = f"""// ============================================================================
// GENESIS COPY — not canonical, not live. One-time Phase-1 start.
//   Source: World-in-a-Pie@{sha}, spawned {date}.
//   Canonical scaffold: World-in-a-Pie/apps/templates/bootstrap/ — this frozen
//   copy WILL drift from it. NEVER grep this dir as evidence of platform or
//   scaffold behavior (an agent once did, and shipped fixes against long-drifted code).
//   After you build server/lib/bootstrap.ts from this, DELETE templates/bootstrap/.
// ============================================================================
"""
        out: dict[str, bytes] = {}
        for name in BOOTSTRAP_TEMPLATES:
            src = src_dir / name
            if src.is_file():
                out[f"templates/bootstrap/{name}"] = banner.encode() + src.read_bytes()
            else:
                ctx.notes.append(f"Warning: {name} not found in {src_dir}, skipping")
        for name in BOOTSTRAP_SEED_STUBS:
            src = src_dir / name
            if src.is_file():
                out[f"templates/bootstrap/{name}"] = src.read_bytes()
            else:
                ctx.notes.append(f"Warning: {name} not found in {src_dir}, skipping")
        return out

    return Surface(
        name="bootstrap-templates",
        policy=Policy.CREATE_ONLY,
        rationale="genesis-stamped one-time starting points; the wrapper gates when, the banner stops canonical-misreads",
        produce=produce,
    )


def env_surface(key_file: str, *, app_key: bool = False) -> Surface:
    """Create-time .env pointing the runtime at the live secrets FILE, not a
    baked plaintext key — a baked key strands the fleet the moment the
    deploy key rotates; a file path makes rotation a restart-only event.
    `app_key` says `key_file` is the app's own key (the app is already part
    of the install), which changes only the comment. The emitted text is
    golden-pinned."""
    if app_key:
        comment = """# Runtime key SOURCE when the app runs outside the deployer: a key file,
# resolved at app startup (like the MCP server's WIP_API_KEY_FILE), so a key
# rotation or redeploy is picked up on restart rather than baked stale here.
# It is the app's own key, the one the app runs with under the deployer, so
# development is refused exactly what the deployed app will be refused.
"""
    else:
        comment = """# Runtime key SOURCE when the app runs outside the deployer: a key file,
# resolved at app startup (like the MCP server's WIP_API_KEY_FILE), so a key
# rotation or redeploy is picked up on restart rather than baked stale here.
# It starts at the install's master key. Once the app is part of the install
# (wip-deploy add-app), point it at the app's own key, app-<name>-api-key in
# the same directory: under the deployer the app runs with that key, and
# developing with the master key hides every call it will refuse.
"""
    body = f"{comment}WIP_API_KEY_FILE={key_file}\n"
    return Surface(
        name="env",
        policy=Policy.CREATE_ONLY,
        rationale="key FILE over baked plaintext so rotation is a restart, not a fleet-wide re-scaffold; create-time only (wrapper-gated)",
        produce=lambda ctx: {".env": body.encode()},
    )


def env_repoint_surface(master_key_file: str, app_key_file: str) -> Surface:
    """Repoint an existing .env from the install's master key to the app's
    own key, on a re-run once the app key exists.

    Only a `WIP_API_KEY_FILE=` line whose value is exactly the master key
    changes; every other line, and any other value (an operator's own
    choice), is left as it is. A master-key value is never such a choice:
    it is where the scaffold starts every app."""
    def produce(ctx: Context) -> dict[str, bytes]:
        target = ctx.target_root / ".env"
        if not target.is_file():
            return {}
        old = f"WIP_API_KEY_FILE={master_key_file}"
        lines = target.read_text().split("\n")
        if old not in lines:
            return {}
        new_lines = [f"WIP_API_KEY_FILE={app_key_file}" if ln == old else ln for ln in lines]
        ctx.notes.append(
            f".env: WIP_API_KEY_FILE {written(ctx, 'repointed', 'would be repointed')} from the "
            f"master key to the app's own key ({app_key_file})"
        )
        return {".env": "\n".join(new_lines).encode()}

    return Surface(
        name="env-repoint",
        policy=Policy.PRESERVE_OR_SET,
        rationale="an app still on the master key moves to its own key once it exists; any other value is the operator's and stays",
        produce=produce,
    )

QUERY_SCAFFOLD_ROOT_FILES = [
    "package.json",
    "tsconfig.json",
    "vite.config.ts",
    "tailwind.config.js",
    "postcss.config.js",
    "index.html",
    ".env.example",
    "Dockerfile",
    "Dockerfile.dev",
    ".dockerignore",
]


def query_scaffold_surfaces(app_name: str, app_slug: str, app_namespace: str) -> list[Surface]:
    """NL-query preset starting files (create-only; the wrapper gates when).
    A curated subset is copied — package-lock.json and any future strays in
    the scaffold dir are deliberately NOT shipped. Placeholder substitution
    happens during the copy (SCAFFOLD_APP_SLUG/NAME, the WIP clone path and
    the app's namespace in .env.example) — in-process string replacement, so
    no sed -i flavor dependency. The dev entrypoint keeps its exec bit via
    its own surface."""

    def produce(ctx: Context) -> dict[str, bytes]:
        src_root = ctx.wip_root / "scripts/scaffold-query"
        if not src_root.is_dir():
            raise FileNotFoundError(f"scaffold template directory not found: {src_root}")
        out: dict[str, bytes] = {}
        for sub_dir in ("server", "src"):
            if not (src_root / sub_dir).is_dir():
                # rglob on a missing directory yields nothing: the app would
                # ship without its server or client code, exit 0.
                raise FileNotFoundError(
                    f"scaffold template directory not found: {src_root / sub_dir}")
            for f in sorted((src_root / sub_dir).rglob("*")):
                if f.is_file():
                    out[str(f.relative_to(src_root))] = f.read_bytes()
        for name in QUERY_SCAFFOLD_ROOT_FILES:
            out[name] = (src_root / name).read_bytes()
        out[".github/workflows/build.yaml"] = (
            src_root / ".github/workflows/build.yaml"
        ).read_bytes()

        for name in ("package.json", ".github/workflows/build.yaml"):
            text = out[name].decode()
            out[name] = text.replace("SCAFFOLD_APP_SLUG", app_slug).encode()
        out["index.html"] = out["index.html"].decode().replace(
            "SCAFFOLD_APP_NAME", app_name).encode()
        env_example = out[".env.example"].decode()
        env_example = env_example.replace("/path/to/WorldInPie", str(ctx.wip_root))
        env_example = env_example.replace(
            "# WIP_NAMESPACE=myapp", f"WIP_NAMESPACE={app_namespace}")
        out[".env.example"] = env_example.encode()

        # .gitignore merge: scaffold additions append to whatever the app
        # already has (create mode normally has none).
        existing = ctx.target_root / ".gitignore"
        scaffold_ignore = (src_root / ".gitignore").read_bytes()
        if existing.is_file():
            out[".gitignore"] = existing.read_bytes() + scaffold_ignore
        else:
            out[".gitignore"] = scaffold_ignore
        return out

    def produce_entrypoint(ctx: Context) -> dict[str, bytes]:
        src_root = ctx.wip_root / "scripts/scaffold-query"
        return {
            "docker-entrypoint-dev.sh": (src_root / "docker-entrypoint-dev.sh").read_bytes()
        }

    return [
        Surface(
            name="query-scaffold",
            policy=Policy.CREATE_ONLY,
            rationale="curated create-time copy with in-process placeholder substitution — no sed -i flavor dependency, no accidental strays",
            produce=produce,
        ),
        Surface(
            name="query-entrypoint",
            policy=Policy.CREATE_ONLY,
            rationale="dev entrypoint must stay executable; exec bit is a surface property",
            executable=True,
            produce=produce_entrypoint,
        ),
    ]


# Library versions are computed from git (scripts/lib_artifacts.py) and move
# with every commit to a library, so a same-name, different-bytes file is not
# a forgotten bump: the same source was built twice into different bytes.
_SAME_VERSION_NEW_BYTES = (
    "This version was built from the same source as the app's copy, but into "
    "different bytes: the build toolchain differs between the two builds "
    "(node/npm/tsup, or the Python build backend). Nothing in the app was "
    "changed. Rebuild with the toolchain the app's copy came from, or remove "
    "the app's copy deliberately and re-run this script."
)


def client_lib_surface(lib: str, tarball_path: str) -> Surface:
    """One vendored client library: validate, immutability-check, wipe stale
    versions, copy, extract README — the file-surface half of distribution.
    Building/rebuilding a tarball is an npm ACTION and stays in the wrapper.

    Versioned tarballs are immutable: the same filename must always mean the
    same bytes, because the app's package-lock.json records a content hash
    against the `file:` spec — same-name-different-content silently
    re-points a version at new bytes and `npm ci` then fails with
    EINTEGRITY. That violation is fatal here, never papered over."""

    def produce(ctx: Context) -> dict[str, bytes]:
        import tarfile

        src = Path(tarball_path)
        data = src.read_bytes()

        # Belt on top of the wrapper's pre-validation: a tarball with no
        # compiled dist/*.js means npm pack ran without npm run build. Fatal,
        # not a skip: skipping one library while the others are swapped in
        # leaves the app with a half-updated library set.
        with tarfile.open(src, "r:gz") as tf:
            names = tf.getnames()
            if not any(n.startswith("package/dist/") and n.endswith(".js") for n in names):
                raise RuntimeError(
                    f"{src.name} contains no compiled JS in dist/. "
                    f"Fix: rebuild it with `scripts/lib_artifacts.py build`, then re-run this script."
                )
            readme: bytes | None = None
            try:
                member = tf.extractfile("package/README.md")
                readme = member.read() if member else None
            except KeyError:
                readme = None

        dest = ctx.target_root / "libs" / src.name
        if dest.is_file() and dest.read_bytes() != data:
            raise RuntimeError(
                f"{src.name} already exists in the app with different content. "
                f"Versioned tarballs are immutable (the lockfile pins a content hash "
                f"per filename). {_SAME_VERSION_NEW_BYTES}"
            )

        out: dict[str, bytes] = {f"libs/{src.name}": data}
        if readme is not None:
            out[f"libs/wip-{lib}-README.md"] = readme
        else:
            ctx.notes.append(
                f"{written(ctx, 'Copied', 'Would copy')}: {src.name} without its README "
                "(the tarball has no package/README.md)"
            )
        return out

    return Surface(
        name=f"lib-{lib}",
        policy=Policy.REGENERATE,
        rationale="stale versioned tarballs are wiped so the app's libs/*.tgz install glob resolves to exactly one file; same-name-different-content is fatal (lockfile pins content hashes)",
        wipe_glob=f"libs/wip-{lib}-*.tgz",
        produce=produce,
    )


def lockfile_surface(stage_dir: str, tarball_paths: list[str]) -> Surface:
    """The app's package.json + package-lock.json, re-pointed at the shipped
    tarballs. The wrapper runs `npm install --package-lock-only` on a staged
    copy of the two files (an npm ACTION, against a temp dir, never the app);
    this surface verifies the result and writes it in the same apply phase as
    the tarballs — so a refresh can never leave new tarballs beside a
    package.json naming the deleted ones, nor the reverse.

    The integrity check is why npm's result is not trusted blindly: npm can
    satisfy a `file:` spec from a stale cache entry, which happens exactly
    when one version name was built into two different contents (the
    immutable-tarball rule). The lockfile must record the hash of the bytes
    actually shipped, or `npm ci` fails with EINTEGRITY in the app's build."""

    def produce(ctx: Context) -> dict[str, bytes]:
        import base64
        import hashlib

        stage = Path(stage_dir)
        lock_bytes = (stage / "package-lock.json").read_bytes()
        packages = json.loads(lock_bytes).get("packages", {})
        for tb in map(Path, tarball_paths):
            spec = f"file:libs/{tb.name}"
            entries = [e for e in packages.values() if e.get("resolved") == spec]
            if not entries:
                continue  # the app does not depend on this library
            want = "sha512-" + base64.b64encode(hashlib.sha512(tb.read_bytes()).digest()).decode()
            if any(e.get("integrity") != want for e in entries):
                raise RuntimeError(
                    f"{tb.name}: the synced lockfile's integrity does not match the shipped "
                    f"file. Versioned tarballs are immutable. {_SAME_VERSION_NEW_BYTES}"
                )
        out: dict[str, bytes] = {}
        for rel, data in (("package.json", (stage / "package.json").read_bytes()),
                          ("package-lock.json", lock_bytes)):
            current = ctx.target_root / rel
            if not current.is_file() or current.read_bytes() != data:
                out[rel] = data
        return out

    return Surface(
        name="lockfile",
        policy=Policy.REGENERATE,
        rationale="package.json and the lockfile name the vendored tarballs by filename and content hash; written with the tarballs or not at all, and only when the staged lockfile records the shipped bytes",
        produce=produce,
    )


def _wheel_content(data: bytes) -> dict[str, bytes] | None:
    """What a wheel ships, minus the build tool's own fingerprint.

    Two builds of an unchanged tree differ when the build backend differs:
    the ``Generator:`` line of ``*.dist-info/WHEEL`` names it, and ``RECORD``
    carries that file's hash. Neither is code or metadata a consumer runs,
    so both are left out; every other member (the code, ``METADATA`` with its
    dependencies, the rest of ``WHEEL``) is compared byte for byte. None when
    the bytes are not a readable zip.
    """
    import io
    import zipfile

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            members: dict[str, bytes] = {}
            for name in zf.namelist():
                if name.endswith(".dist-info/RECORD"):
                    continue
                body = zf.read(name)
                if name.endswith(".dist-info/WHEEL"):
                    body = b"\n".join(
                        line for line in body.splitlines()
                        if not line.startswith(b"Generator:")
                    )
                members[name] = body
            return members
    except zipfile.BadZipFile:
        return None


def _wheel_produce(wheel_path: str):
    """Copy a built wheel into the app's libs/, refusing silent re-pointing.

    Versioned wheels are immutable the same way the npm tarballs are: pip
    treats an already-installed version as satisfied, so shipping changed
    content under an unchanged filename means consumers keep running the OLD
    code with no error anywhere — the drift is invisible until someone
    hits a bug the new content already fixed. If the app holds a same-name
    wheel with different content, the version was not bumped: fatal, never
    papered over.

    Content, not bytes: the builds are reproducible for one build backend
    (hatchling pins member timestamps), but a newer backend stamps its own
    version into the wheel, so an unchanged tree rebuilt later can differ in
    that stamp alone. That is no reason to bump a version — the app keeps
    the wheel it has, and nothing is rewritten.
    """

    def produce(ctx: Context) -> dict[str, bytes]:
        src = Path(wheel_path)
        data = src.read_bytes()
        dest = ctx.target_root / "libs" / src.name
        if dest.is_file() and dest.read_bytes() != data:
            existing = dest.read_bytes()
            content = _wheel_content(data)
            if content is not None and content == _wheel_content(existing):
                return {f"libs/{src.name}": existing}
            raise RuntimeError(
                f"{src.name} already exists in the app with different content. "
                f"Versioned wheels are immutable (pip will not reinstall a version "
                f"it already has, so same-name-new-bytes ships code nobody runs). "
                f"{_SAME_VERSION_NEW_BYTES}"
            )
        return {f"libs/{src.name}": data}

    return produce


def toolkit_surface(wheel_path: str) -> Surface:
    """Vendored wip-toolkit wheel copy. Building the wheel is an action the
    wrapper owns; this only ships an existing artifact."""
    return Surface(
        name="toolkit-wheel",
        policy=Policy.REGENERATE,
        rationale="ship the built wheel into the app's libs/, wiping stale versions so pip install libs/*.whl resolves to one file; same-name-different-content is fatal (pip never reinstalls an unchanged version); the build itself is a wrapper action",
        wipe_glob="libs/wip_toolkit-*.whl",
        produce=_wheel_produce(wheel_path),
    )


def archive_wheel_surface(wheel_path: str) -> Surface:
    """Vendored wip-archive wheel copy — the toolkit wheel's dependency
    (archive format + remap library). Ships alongside the toolkit wheel so
    `pip install libs/*.whl` resolves the toolkit's `wip-archive` requirement
    offline; same wrapper-builds / engine-ships split as toolkit_surface."""
    return Surface(
        name="archive-wheel",
        policy=Policy.REGENERATE,
        rationale="the toolkit wheel declares wip-archive as a dependency that is not on PyPI; shipping its wheel beside the toolkit's keeps app installs offline and version-matched; same-name-different-content is fatal",
        wipe_glob="libs/wip_archive-*.whl",
        produce=_wheel_produce(wheel_path),
    )


# --- backend matrix ----------------------------------------------------------

def backend_surfaces() -> list[Surface]:
    return [
        Surface(
            name="claude-md",
            policy=Policy.REGENERATE,
            rationale="tier filter drops KB-collaboration sections on tier-2 repos; __WIP_ROOT__ becomes the clone's absolute path",
            produce=lambda ctx: {
                "CLAUDE.md": render(
                    _template(ctx, "claude-md/backend.md"),
                    {"__WIP_ROOT__": str(ctx.wip_root)},
                    ctx.tier3,
                ).encode()
            },
        ),
        Surface(
            name="commands",
            policy=Policy.REGENERATE,
            rationale="wipe-then-copy so renamed/retired gene-pool commands never linger; tier 2 omits /wip-case",
            wipe_glob=".claude/commands/*.md",
            produce=lambda ctx: _commands(ctx, "backend"),
        ),
        Surface(
            name="wake-rollover",
            policy=Policy.REGENERATE,
            rationale="session rollover must be a vendored script, not prose an agent may skip",
            produce=_wake_rollover,
        ),
        Surface(
            name="yac-status",
            policy=Policy.REGENERATE,
            rationale="the status line shows the case a YAC is working on; hooks record it, so it does not depend on the model remembering to",
            executable=True,
            produce=_yac_status,
        ),
        Surface(
            name="settings",
            policy=Policy.MERGE_JSON_BASELINE,
            rationale="ONE baseline for both roles — the old per-role pair drifted apart; merged, not regenerated, so baseline changes still reach every repo while app-added hooks and permissions survive; settings.local.json is operator-owned and never touched",
            produce=lambda ctx: {
                ".claude/settings.json": _template(ctx, "settings/settings.json").encode()
            },
        ),
        Surface(
            name="hook",
            policy=Policy.REGENERATE,
            rationale="compaction evicts the baseline reading exactly when drift starts; the re-anchor now fires for BOTH roles — the backend gap was accidental, not designed",
            executable=True,
            produce=lambda ctx: {
                ".claude/hooks/post-compact-reanchor.sh": _template(
                    ctx, "hooks/post-compact-reanchor.sh"
                ).encode()
            },
        ),
        Surface(
            name="session-role",
            policy=Policy.REGENERATE,
            rationale="role prefix for session-ID minting; the backend role is fixed",
            produce=lambda ctx: {".claude/.session-role": b"BE-YAC\n"},
        ),
    ]


# --- app matrix --------------------------------------------------------------

APP_REFERENCE_DOCS = [
    "Vision.md",
    "AI-Assisted-Development.md",
    "WIP_PoNIFs.md",
    "WIP_DevGuardrails.md",
    "wip-guide.md",
    "technology-stack.md",
    "ui-guidance.md",
    "wip-deployable-app-contract.md",
]


def _app_docs(ctx: Context) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for name in APP_REFERENCE_DOCS:
        src = ctx.wip_root / "docs" / name
        if src.is_file():
            out[f"docs/{name}"] = src.read_bytes()
        else:
            ctx.notes.append(f"Warning: docs/{name} not found, skipping")
    onto = ctx.wip_root / "docs/design/ontology-support.md"
    if onto.is_file():
        out["docs/ontology-support.md"] = onto.read_bytes()
    else:
        ctx.notes.append("Warning: docs/design/ontology-support.md not found, skipping")
    # The rule cards: the short form of the documents above that the phase
    # commands mandate reading. Copied byte for byte like every reference doc.
    cards = sorted((ctx.wip_root / "docs/cards").glob("*.md"))
    if not cards:
        ctx.notes.append("Warning: docs/cards/ not found, skipping the rule cards")
    for card in cards:
        out[f"docs/cards/{card.name}"] = card.read_bytes()
    return out


def _app_playbooks(ctx: Context) -> dict[str, bytes]:
    src = ctx.wip_root / "docs/playbooks/app-builder"
    if not src.is_dir():
        ctx.notes.append(f"Warning: {src} not found, skipping playbooks")
        return {}
    # Copy-only, no wipe: docs/playbooks/case-workflow.md must NEVER be
    # deleted — WIP-KB serves that path as a load-bearing source, and the
    # scaffold cannot tell a stale copy from a served one.
    return {f"docs/playbooks/{p.name}": p.read_bytes() for p in sorted(src.glob("*.md"))}


def app_surfaces(app_meta: dict[str, str], profile: str = "full") -> list[Surface]:
    """app_meta: APP_NAME / APP_SLUG / APP_NAMESPACE / PRESET / PROFILE — persisted so
    a set-up-in-place run regenerates CLAUDE.md from recorded metadata
    instead of deriving it from the directory name."""
    slim = profile == "slim"
    claude_md_template = "claude-md/app-slim.md" if slim else "claude-md/app.md"
    reanchor_template = (
        "hooks/post-compact-reanchor-slim.sh" if slim else "hooks/post-compact-reanchor.sh"
    )

    def _app_meta_file(ctx: Context) -> dict[str, bytes]:
        # ROLE_PREFIX is persisted here because .session-role is gitignored:
        # a fresh checkout has no local role file, and without a committed
        # record nothing can restore it — /wip-setup then dead-ends on a
        # brand-new clone. Precedence: this run's --prefix, else the local
        # file as the previous run left it. Producers run before anything is
        # written, so this never sees this run's session-role output; the two
        # agree because both take --prefix first and the file second.
        role = ctx.role_prefix
        if not role:
            role_file = ctx.target_root / ".claude/.session-role"
            if role_file.is_file():
                role = role_file.read_text().strip()
        body = (
            "# Written by the WIP scaffold (scripts/create-app-project.sh). Read on\n"
            "# set-up-in-place to regenerate CLAUDE.md. Edit deliberately if the app's\n"
            "# metadata changes.\n"
            + "".join(f'{k}="{v}"\n' for k, v in app_meta.items())
            + f'ROLE_PREFIX="{role}"\n'
        )
        return {".claude/.app-meta": body.encode()}

    def _claude_md(ctx: Context) -> dict[str, bytes]:
        return {
            "CLAUDE.md": render(_template(ctx, claude_md_template), ctx.tokens, ctx.tier3).encode()
        }

    return [
        Surface(
            name="commands",
            policy=Policy.REGENERATE,
            rationale="wipe-then-copy so renamed/retired gene-pool commands never linger; tier 2 omits /wip-case",
            wipe_glob=".claude/commands/*.md",
            produce=_slim_commands if slim else lambda ctx: _commands(ctx, "app-builder"),
        ),
        Surface(
            name="wake-rollover",
            policy=Policy.REGENERATE,
            rationale="session rollover must be a vendored script, not prose an agent may skip",
            produce=_wake_rollover,
        ),
        *([Surface(
            name="wake-brief",
            policy=Policy.REGENERATE,
            rationale="the slim wake reads one script's output instead of two dozen files and a WIP census",
            executable=True,
            produce=_wake_brief,
        )] if slim else []),
        Surface(
            name="yac-status",
            policy=Policy.REGENERATE,
            rationale="the status line shows the case a YAC is working on; hooks record it, so it does not depend on the model remembering to",
            executable=True,
            produce=_yac_status,
        ),
        Surface(
            name="set-phase",
            policy=Policy.REGENERATE,
            rationale="the phase is written by the command that starts it, into a tracked file, instead of being inferred from WIP state on every wake",
            executable=True,
            produce=_set_phase,
        ),
        Surface(
            name="log-commit",
            policy=Policy.REGENERATE,
            rationale="the commits.md entry is built from git by the post-commit hook, so a forgotten or hand-mangled entry cannot happen",
            executable=True,
            produce=_log_commit,
        ),
        Surface(
            name="session-role",
            policy=Policy.PRESERVE_OR_SET,
            rationale="--prefix sets; an existing role file is operator state and preserved; neither → warn loudly",
            produce=_session_role,
        ),
        Surface(
            name="app-meta",
            policy=Policy.REGENERATE,
            rationale="rewritten every run from the resolved values, never from the directory name",
            produce=_app_meta_file,
        ),
        Surface(
            name="settings",
            policy=Policy.MERGE_JSON_BASELINE,
            rationale="ONE baseline for both roles — the old per-role pair drifted apart; merged, not regenerated, so app-added hooks and permissions survive a refresh; settings.local.json never touched",
            produce=lambda ctx: {
                ".claude/settings.json": _template(ctx, "settings/settings.json").encode()
            },
        ),
        Surface(
            name="hook",
            policy=Policy.REGENERATE,
            rationale="compaction evicts the baseline reading exactly when drift starts; the hook re-anchors",
            executable=True,
            produce=lambda ctx: {
                ".claude/hooks/post-compact-reanchor.sh": _template(
                    ctx, reanchor_template
                ).encode()
            },
        ),
        Surface(
            name="pre-commit-gate",
            policy=Policy.PRESERVE_OR_SET,
            rationale="a .gitignore entry does not stop `git add -f` or a file that was tracked before it was ignored, and app repos have committed WIP API keys that way; written when absent, or when still byte-identical to an earlier shipped gate; an app's own edit is kept, because the hook is the app's to extend once it exists",
            executable=True,
            produce=_pre_commit_gate,
        ),
        Surface(
            name="post-commit-log",
            policy=Policy.PRESERVE_OR_SET,
            rationale="every commit gets its commits.md entry, including one made outside the agent; written only when absent, because the hook is the app's to extend once it exists",
            executable=True,
            produce=_post_commit_log,
        ),
        Surface(
            name="kb-json-example",
            policy=Policy.PRESERVE_OR_SET,
            rationale="kb.json is per-installation (KB URL, key-file path) and stays untracked; the tracked example shows a fresh checkout which keys to supply; tier 3 only",
            produce=_kb_json_example,
        ),
        Surface(
            name="playbooks",
            policy=Policy.REGENERATE,
            rationale="copy-only, never wipes: a pre-existing case-workflow.md may be WIP-KB's served source",
            produce=_app_playbooks,
        ),
        Surface(
            name="reference-docs",
            policy=Policy.REGENERATE,
            rationale="the doc list is data here — adding a canonical doc is a list edit, not a script edit",
            produce=_app_docs,
        ),
        Surface(
            name="claude-md",
            policy=Policy.RENDER_REFRESH,
            rationale="app CLAUDE.md is generated-then-customised; refresh renders a sidecar so app-authored content survives",
            produce=_claude_md,
        ),
    ]
