<!-- card-sources: what this card condenses; checked by components/mcp-server/tests/test_card_drift.py
docs/Vision.md § Philosophy sha256:400ffd7af6920a38 reviewed:ad15744b
docs/Vision.md § Design Principles sha256:d61bdb6b08ed1b4a reviewed:ad15744b
wip://ponifs sha256:5e15fcdc73abb233 reviewed:3d947845
wip://development-guide § The Golden Rule sha256:b4a6e8a6e88c11da reviewed:ad15744b
wip://development-guide § Phase 2: Data Model Design sha256:be7bcfd0c15e9d97 reviewed:ad15744b
scaffold/templates/claude-md/app.md § The Golden Rule sha256:aaab2afffa59afbe reviewed:ad15744b
scaffold/templates/claude-md/app.md § Namespace sha256:2a76899090b68bcd reviewed:ad15744b
scaffold/templates/claude-md/app.md § Key Identity Concepts sha256:b0801e3a8a856a69 reviewed:ad15744b
docs/slash-commands/app-builder/wip-design-model.md § Steps sha256:0fcf6e4cf3aea868 reviewed:ad15744b
docs/slash-commands/app-builder/wip-design-model.md § Gate sha256:a47f066953868782 reviewed:ad15744b
-->
# WIP core card — reread on every wake

## What you are building
An app ON TOP of WIP. WIP is a generic engine: it supports nothing out of the box,
and your app maps a domain onto its primitives. Never modify WIP — consume its APIs.
If WIP lacks something, that is a case for the platform, not a workaround in your app.

## The model rule (the costliest drift)
WIP's primitives are your only data model: namespaces, terminologies, terms,
templates, documents, files, relationships (edge types). `metadata.*` is a scratchpad —
never identity, config, sort key or schema. If your code reads metadata back as
structure, you built a sidecar model: stop. Config is a document of a config template;
a controlled vocabulary is terms. A new field, template, terminology or identity change
is a DESIGN event: propose it, get approval, then implement.

## Gates — explicit approval only
The data model needs the user's explicit approval before you implement it, and so does
every later change to it. "Approved", "go ahead", "looks good" or a direct instruction
count. A question, a concern, "let me think about it", silence or your own readiness
does not — wait.

## Ground truth
Git, the filesystem and WIP's answers are the truth; your memory and the transcript are
not. Verify before asserting. Never write a value you did not just read from a command:
timestamps come from `date`, your session ID from `.claude/.session-id`, counts and IDs
from WIP. Inherited caveats count too: a "couldn't verify this live" caveat describes the
environment when it was written, not now — check it before you repeat it.

## Namespaces
Work in your app's namespace (CLAUDE.md, "Namespace"), the same name on every install. MCP
calls run with an admin key that spans namespaces: always pass `namespace=` explicitly.

## The nine PoNIFs (WIP behaves unconventionally here — on purpose)
1. Nothing ever dies: inactive = retired, still resolves for existing references.
2. Re-creating a template with a changed schema makes a new version; the old one stays active — deactivate it.
3. Identity fields decide create-vs-update. No timestamps or per-run data in them;
   none at all = append-only, and such documents cannot be patched.
4. Bulk writes return 200 even when items fail — check every item's status.
5. Several IDs for one entity (synonyms) is normal, not corruption.
6. "Latest active" template lookups are cached ~5 s — pass template_version explicitly.
7. Edge types are templates with usage: relationship — different rules; check `usage`.
8. A template with versioned: false (typically an edge type) overwrites in place — no history;
   its version stays 1, so send the document's `revision` as `if_match`, never its version.
9. Another namespace is closed by default: referencing it needs read on it, and a refusal
   reads as "not found". References a document already holds carry over for its
   writes, not for filters.

## WIP's principles, in one line each
Prefer deactivation over deletion · references must resolve, and any synonym works like
the canonical ID · the Registry is the identity authority (no app-side identity by hash
lookup — use the document_id the API returns) · preserve original values ·
configuration over code.

## When the card is not enough
Data model detail → docs/cards/model.md, then wip://data-model and wip://conventions.
Building the app → docs/cards/build.md. Deploying → docs/cards/ship.md.
Why WIP is this way → docs/Vision.md. A PoNIF in depth → docs/WIP_PoNIFs.md.
