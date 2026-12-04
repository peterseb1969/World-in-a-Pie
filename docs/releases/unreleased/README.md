# Unreleased changes — one file per entry

Every change on `develop` that the next release note must carry adds **one new
file** here. Nobody edits a shared release file, so parallel lanes write their
notes to different files and adding a note does not conflict on rebase. CI
(`scripts/release-notes.py check`) refuses a malformed fragment and refuses a
recreated `docs/releases/unreleased.md`.

A change that alters a documented rule corrects the unreleased fragments that
state it, in the same commit. That is the rule a lane follows, not a guarantee:
`release-notes.py check` validates a fragment's form — its frontmatter, section
and headings — so it cannot tell whether the change behind a fragment left
another fragment still stating the old rule.

## A fragment

`case-<n>-<short-slug>.md`. Two entries on one case are two files.

```markdown
---
section: fixes
cases: [1260]
packages: [wip-client]
---

### What changed, as a heading

The entry, written as the release note should read it: what changed, who is
affected, and the **Action:** an operator or app must take, if any.
```

| key | | values |
|---|---|---|
| `section` | required | `action-required`, `new`, `fixes`, `first-start`, `deployment`, `operational` |
| `cases` | optional | case numbers |
| `packages` | optional | `wip-client`, `wip-react`, `wip-proxy`, `wip-archive`, `wip-toolkit` (the libraries apps vendor), `wip-auth`, `wip-deploy`: the packages the change touches |

The body is one or more `###` entries; no `#` or `##` headings outside code
fences (the section heading comes from `section`).

## Reading and releasing

- `scripts/release-notes.py preview` prints the whole unreleased note
  (`--out FILE` to write it). Do not commit the rendering.
- `scripts/release-notes.py cut X.Y.Z` is the release cut. It writes
  `docs/releases/vX.Y.Z.md`, grouped by section in file-name order, deletes the
  fragments, and defines the version of everything the release ships: X.Y.Z
  for every platform component (`scripts/lib_artifacts.py platform`), and each
  library's computed version (`scripts/lib_artifacts.py version`) as its new
  base, so the release keeps the numbers apps already have. It refuses, and
  changes nothing, while any library holds content not yet on develop. Curate
  the written note, then commit and push the cut as one commit.
- Versions are never edited for a fix: libraries compute theirs, and the
  platform components keep the last release's number until the next cut.

The `000-pre-fragments-*.md` files are the old `unreleased.md`, kept as it
stood at the cut-over, one per section it had. Nothing is added to them and no
entry is dropped, but the next cut ships their text as it stands — so a
statement the platform has since reversed is corrected where it stands. An edit
to one of these files is allowed for that: one correction per commit, naming
the case. They stay outside the no-shared-file rule because nothing is appended
to them: an edit rewrites an entry that is already there, where every lane
would otherwise add its own line. That removes the append conflict, not every
conflict — two lanes correcting the same entry still overlap, and the lane that
rebases second resolves it. Which is why a correction stays one commit and
names its case.
