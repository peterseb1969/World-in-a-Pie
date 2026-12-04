---
section: operational
cases: [1560]
---

### Rule cards record the sections they condense, and the drift test hashes those spans

Each `card-sources` line on a rule card names the part of a source that card
condenses — `libs/wip-client/README.md § Retry Behavior sha256:… reviewed:…` —
and only that span is hashed: the heading line down to the next heading of the
same or a higher level, so a section carries its subsections. An edit to a part
of a long source that no card rule comes from no longer fails the card-drift
test in the mcp-server suite. When a hashed span does change, the failure names
the section, the lines it now runs and the `git diff` to read, and prints the
one line to replace.

A line with no `§` hashes the whole source: that is how a document a card
condenses end to end is recorded (`docs/ui-guidance.md` on the build card, the
served `wip://ponifs` text on the core card), and how a source with no headings
to name is recorded (`deployer/src/wip_deploy/spec/app.py`). A named heading
that has gone, or that matches twice, fails the test as well: a card line must
point at one span. A `card-sources` line that does not parse fails too, instead
of being checked by nothing.

The card size budget is now counted on the body after the `card-sources`
comment. The comment is bookkeeping for the drift test — the post-compaction
hook strips it before re-anchoring a slim session. The four budgets are the same
numbers as before; because the comment no longer counts, each card's body may use
the room its comment used to take. An app that reads a card whole pays for the
comment instead: the four files grow from 3,926 to 4,448, 9,989 to 12,078, 10,298
to 13,463 and 5,993 to 6,237 characters, and their rule text is byte-for-byte what
it was.

**Action:** when the drift test names a card, re-stamp only the line it names,
in the same commit as the source edit; it prints the replacement line. A line
whose hash did not change keeps its `reviewed:` commit.
