# Rule cards: hashing the section a card condenses

**Status:** Decided and implemented (2026-12-04). The guard is
`components/mcp-server/tests/test_card_drift.py`; the cards are `docs/cards/*.md`.

## The cost, measured

A card records, in a `card-sources` comment, what it condenses and when it was last
reviewed against it. The guard hashed each source **whole**, so any edit anywhere in a
long source failed the test — including edits to parts no card ever took.

At `ad15744b`, over the 90 days before it: 115 commits touched `docs/cards/`, and 83 of
them changed nothing but `card-sources` lines — commits whose only content is a hash. The
sources behind that (commits touching the file, same window): the deployable-app contract
48, the wip-client README 22, the app CLAUDE.md template 21, the wip-react README 19, the
PoNIFs 12, the deployer's app spec 8.

## Options

**(a) Hash the whole source** — what the guard did. Misses nothing. Costs one review per
edit anywhere in the source, and that is the 83 commits above.

**(b) Hash named sections** — the card names, per line, the heading whose span it
condensed; the span runs from that heading to the next heading of the same or a higher
level, so a section carries its subsections. Churn drops to edits inside spans the card
actually took. It misses a rule that moves into, or is newly written in, a section no line
names — mitigated by naming the enclosing section rather than its subsections when a card
takes most of it. It fails loudly, not silently, when a named heading is renamed or
deleted, or when the same name appears twice. **Chosen.**

**(c) Hash marked rule lines** — the source marks the lines a card condenses. Least churn,
most maintenance: the marks have to be added by whoever edits the source, so a new
unmarked rule is missed silently — the (b) risk, more likely — and the marks would sit in
READMEs that ship inside the library tarballs and in the served `wip://` texts.

**(b) with one line per section** is the shape: a failure names one section, and an edit to
one section re-stamps one line. Sources a card condenses end to end, and a source with no
headings to name (`deployer/src/wip_deploy/spec/app.py`), keep a whole-source line: a
whole-source line is never a coverage gap, only the wider review it costs.

Granularity follows what a card covers, not the churn log. What the churn log says the
model buys — hunk lines in the same window, inside or outside the sections the cards
name: the wip-client README has 35 of its 49 outside them, and the app CLAUDE.md template
33 of 46 — that is where the reviews stop. The react README has 47 of 56 inside them, and
the contract 84 of 102, because its busiest section, `## Platform invariants you can rely
on`, holds 44 hunks and both the build and the ship card condense it: edits there still fail
both. Against the contract's own detail the model does help — 18 hunk lines in all fall
outside what the cards name: 10 in
`## Attached apps: under the umbrella without wip-deploy`, and the other 8 in
`## Scaffold gaps to fold in`, `## Local dev with this scaffolded in`, `## Companion
contract: your data lives in WIP's primitives` and the preamble above the first heading.

## Format

    libs/wip-client/README.md § Retry Behavior sha256:<first 16 hex> reviewed:<commit>
    docs/ui-guidance.md sha256:<first 16 hex> reviewed:<commit>

- `§ <heading>` names one section; the heading text must match exactly once in the source.
  A source may appear on several lines, one per section.
- A heading is 1 to 6 `#` at column 0 outside a code fence (the fence may be indented, as in
  the contract's yaml samples). Comment lines in a code sample (`# Terminology composite
  key` in Vision) are not headings.
- The hashed span is the heading line through the line before the next heading of the same
  or a higher level, minus the blank lines that trail it.
- A `wip://` source hashes the served text; its section names are the headings of that
  text, and the diff the failure names is in `components/mcp-server/src/wip_mcp/server.py`.
- The four cards carry 81 source lines between them (core 10, model 26, build 41, ship 4)
  against 20 distinct sources. Every card's rule text is byte-identical to before; the
  comment is what grew, and an agent that opens a card with Read pays for it: 3,926 to
  4,448 characters in `core.md`, 9,989 to 12,078 in `model.md`, 10,298 to 13,375 in
  `build.md`, 5,993 to 6,237 in `ship.md`. The post-compaction hook strips the comment.

## The budget, and the sources list

The size budget is counted on the body after the `card-sources` comment. Under whole-file
counting `build.md` sat 2 characters under 10,300 and `ship.md` 7 under 6,000, so a header
that grows could not land at all. Body-only counting changes no number and leaves
`build.md` 889 and `ship.md` 270 to work with.

Neither remedy the case weighed helps: splitting `build.md` leaves the same READMEs and the
same contract as sources of one half, so the churn follows the split, and dropping sources
removes real coverage — Guides 4 to 6 and the retry rules come from the guardrails and the
READMEs, the provider order from the technology stack, the app-config rule from the proxy.
Splitting stays open as a content question (the card is long), not as a way to cut churn.

## A failure says what to check

- **Span changed:** names the card, the section, the source, the lines the section runs now
  and the recorded commit, gives the `git diff` to read limited to those lines, and prints
  the one line to replace.
- **Heading gone:** names the card, the source and the heading, says to find where the rules
  went (`git log -S '<heading>' -- <source>`), lists the source's headings (the first 20,
  with the total), and allows dropping the line when nothing on the card still comes from
  that part.
- **Heading matches twice:** names both spans — a card line must point at one.
- **Line that does not parse:** fails instead of being checked by nothing.

Re-stamp only the line whose hash changed, in the same commit as the source edit; moving
only a `reviewed:` commit changes nothing the guard checks.
