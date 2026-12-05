"""Drift guard for the rule cards in ``docs/cards/``.

A card condenses longer documents (Vision, the PoNIFs, the served MCP
resources, the deployable-app contract, ...) into the few rules an app agent
reads instead of them. A card that silently falls behind its sources teaches
the old rule with full authority, so each card records, in a ``card-sources``
comment at its top, what it took from each source — the part it condenses, a
hash of that part, and the commit at which the card was last reviewed against
it:

    docs/Vision.md § Design Principles sha256:<first 16 hex> reviewed:<commit>
    wip://conventions § Identity & Versioning sha256:<first 16 hex> reviewed:<commit>
    docs/WIP_DevGuardrails.md sha256:<first 16 hex> reviewed:<commit>

``§ <heading>`` names one section of a source: the heading line, plus the lines
down to the next heading of the same or a higher level, so a section carries its
subsections. Only that span is hashed, which keeps an edit elsewhere in a long
source from failing the test. A line with no ``§`` hashes the whole source: a
document the card condenses end to end, or one with no headings to name (a
Python file).

A heading is a line of 1 to 6 ``#`` outside a fenced code block, matched to the
name on the card line by its exact text. A named heading that has gone, or that
matches twice, fails the test too: the card must point at one span.

A ``wip://`` source is hashed as the text the MCP server serves, not as
``server.py``, which changes for unrelated reasons every few days. Its section
names are the headings of the served text; the diff to read is in ``server.py``.

When a hashed span changes, the test fails and names the review to do: diff the
source since the recorded commit, update the card if the change touches a rule on
it, then record the new hash on that one line.

The cards also hold a size budget (they exist to be short), counted on the body
after the ``card-sources`` comment: the comment is bookkeeping for this test, and
the post-compaction hook strips it before re-anchoring a slim session. Cards
carry no case tokens or scaffold placeholders — apps receive them byte for byte,
and their readers may have no KB.

Why this model, against hashing a whole source or marked rule lines, and what each
costs, is in ``docs/design/rule-card-section-hashing.md``.

This lives in the mcp-server suite because it is the one suite that imports the
served resource texts.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
from pathlib import Path

import pytest

import wip_mcp.server as server_module

REPO_ROOT = Path(__file__).resolve().parents[3]
CARDS_DIR = REPO_ROOT / "docs" / "cards"
SERVER_PATH = "components/mcp-server/src/wip_mcp/server.py"

# Card -> size budget in characters of body, about 4 characters per token. The
# card-sources comment is not counted (see the module docstring).
CARD_BUDGETS = {
    "core.md": 8_000,
    "model.md": 10_000,
    # At 10_000 the card could not carry these five together: the primary
    # hex, the SEED_DIR default, the @wip/react version floor, the G4 to
    # PoNIF #4 cross-reference and useUpdateDocuments.
    # At 10_200 G6 could not name both the long reporting calls and the
    # @wip/react hooks that wrap them, which is the retry rule an app builder
    # actually applies.
    "build.md": 10_300,
    "ship.md": 6_000,
}

RESOURCE_FUNCTIONS = {
    "wip://conventions": "get_conventions",
    "wip://data-model": "get_data_model",
    "wip://development-guide": "get_development_guide",
    "wip://ponifs": "get_ponifs",
}

HEADER_RE = re.compile(r"\A<!-- card-sources:.*?\n(.*?)-->", re.DOTALL)
SOURCE_LINE_RE = re.compile(r"\A(\S+)(?: § (.+))? sha256:(\S+) reviewed:(\S+)\Z")
HEADING_RE = re.compile(r"\A(#{1,6})[ \t]+(.*\S)[ \t]*\Z")
FENCE_RE = re.compile(r"\A[ \t]*(`{3,}|~{3,})")
MAX_HEADINGS_SHOWN = 20


def _resource_text(uri: str) -> str:
    fn = getattr(server_module, RESOURCE_FUNCTIONS[uri])
    fn = getattr(fn, "fn", None) or getattr(fn, "__wrapped__", None) or fn
    return fn()


def _source_text(source: str) -> str:
    """What a card line hashes against: the served text, or the file."""
    if source.startswith("wip://"):
        return _resource_text(source)
    return (REPO_ROOT / source).read_text(encoding="utf-8")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _heading_spans(text: str) -> list[tuple[str, int, int]]:
    """(heading, start line, end line) per heading, 1-based and inclusive.

    A span runs from its heading to the next heading of the same or a higher
    level, so it owns its subsections. A ``#`` line inside a fenced code block
    is a comment in a sample, not a heading.
    """
    lines = text.splitlines()
    found: list[tuple[int, str, int]] = []
    fence: str | None = None
    for number, line in enumerate(lines, start=1):
        mark = FENCE_RE.match(line)
        if fence:
            if mark and mark.group(1)[0] == fence[0]:
                fence = None
            continue
        if mark:
            fence = mark.group(1)
            continue
        heading = HEADING_RE.match(line)
        if heading:
            found.append((len(heading.group(1)), heading.group(2), number))
    spans = []
    for position, (level, title, start) in enumerate(found):
        end = len(lines)
        for next_level, _, next_start in found[position + 1:]:
            if next_level <= level:
                end = next_start - 1
                break
        spans.append((title, start, end))
    return spans


def _named_spans(text: str, section: str) -> list[tuple[int, int]]:
    return [(start, end) for title, start, end in _heading_spans(text) if title == section]


def _span_text(text: str, start: int, end: int) -> str:
    """The named section as hashed: its lines, without the blank lines that
    trail it before the next heading."""
    return "\n".join(text.splitlines()[start - 1:end]).rstrip() + "\n"


def _line_hash(text: str, section: str | None) -> str:
    """What a card line records: the whole source, or the named section of it."""
    if section is None:
        return _sha(text)
    start, end = _named_spans(text, section)[0]
    return _sha(_span_text(text, start, end))


def _card_parts(card: str) -> tuple[list[str], str]:
    """(source lines, body) of a card: its card-sources comment and what follows."""
    text = (CARDS_DIR / card).read_text(encoding="utf-8")
    match = HEADER_RE.match(text)
    if not match:
        return [], text
    return match.group(1).splitlines(), text[match.end():].removeprefix("\n")


def _sources(card: str) -> list[tuple[str, str | None, str, str]]:
    out = []
    for line in _card_parts(card)[0]:
        parsed = SOURCE_LINE_RE.match(line.strip())
        if parsed:
            source, section, recorded, reviewed = parsed.groups()
            out.append((source, section, recorded, reviewed))
    return out


def _head() -> str:
    try:
        return subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "<current commit>"


def _source_pairs() -> list:
    pairs = []
    for card in CARD_BUDGETS:
        if (CARDS_DIR / card).is_file():
            for source, section, recorded, reviewed in _sources(card):
                label = f"{card}:{source}" + (f" § {section}" if section else "")
                pairs.append(pytest.param(card, source, section, recorded, reviewed, id=label))
    return pairs


def _stamp(source: str, section: str | None, recorded: str) -> str:
    part = f"{source} § {section}" if section else source
    return f"{part} sha256:{recorded} reviewed:{_head()}"


def _heading_overview(text: str) -> str:
    titles = [title for title, _, _ in _heading_spans(text)]
    shown = ", ".join(titles[:MAX_HEADINGS_SHOWN])
    if len(titles) > MAX_HEADINGS_SHOWN:
        shown += f" … ({len(titles)} in all)"
    return shown


@pytest.mark.parametrize("card", sorted(CARD_BUDGETS))
def test_card_names_its_sources(card):
    assert (CARDS_DIR / card).is_file(), f"docs/cards/{card} is missing"
    lines, _ = _card_parts(card)
    assert lines, (
        f"docs/cards/{card} must open with a <!-- card-sources: ... --> comment listing what it "
        "condenses, one line per source or section: "
        "'<path or wip:// uri>[ § <heading>] sha256:<hash> reviewed:<commit>'"
    )
    unparsed = [line for line in lines if line.strip() and not SOURCE_LINE_RE.match(line.strip())]
    assert not unparsed, (
        f"docs/cards/{card} has a card-sources line that does not parse: {unparsed[0]!r}. "
        "The form is '<path or wip:// uri>[ § <heading>] sha256:<hash> reviewed:<commit>'; "
        "an unparseable line is checked by nothing."
    )
    for source, _, _, _ in _sources(card):
        if source.startswith("wip://"):
            assert source in RESOURCE_FUNCTIONS, f"docs/cards/{card}: unknown resource {source}"
        else:
            assert (REPO_ROOT / source).is_file(), f"docs/cards/{card}: {source} does not exist"


@pytest.mark.parametrize(
    ("card", "source", "section", "recorded", "reviewed"),
    _source_pairs(),
)
def test_card_reviewed_against_current_source(card, source, section, recorded, reviewed):
    diff_path = SERVER_PATH if source.startswith("wip://") else source
    what = f"the served {source} text" if source.startswith("wip://") else source
    text = _source_text(source)
    if section is None:
        _check_whole(card, source, what, diff_path, reviewed, recorded, _line_hash(text, None))
        return
    spans = _named_spans(text, section)
    if not spans:
        _fail_missing_heading(card, source, section, text, diff_path)
    if len(spans) > 1:
        _fail_ambiguous_heading(card, source, section, spans)
    start, end = spans[0]
    current = _line_hash(text, section)
    if current == recorded:
        return
    if source.startswith("wip://"):
        where = (
            f"read the hunks under the heading \"{section}\" in the served text "
            f"(lines {start}-{end} of the served text, not of {diff_path})"
        )
    else:
        where = f"read the hunks in lines {start}-{end}"
    pytest.fail(
        f"docs/cards/{card}: section \"{section}\" of {what} changed since the card was "
        f"reviewed at {reviewed}; the section now runs lines {start}-{end}.\n"
        f"  1. Run `git diff {reviewed} -- {diff_path}` and {where}"
        " — that span is what this line hashes.\n"
        f"  2. Update docs/cards/{card} if a rule on the card comes from this section.\n"
        f"  3. Then replace the card's source line with:\n"
        f"     {_stamp(source, section, current)}"
    )


def _check_whole(card: str, source: str, what: str, diff_path: str,
                 reviewed: str, recorded: str, current: str) -> None:
    """A line that hashes a whole source, named with no section."""
    if current == recorded:
        return
    pytest.fail(
        f"docs/cards/{card}: {what} changed since the card was reviewed.\n"
        f"  1. Run `git diff {reviewed} -- {diff_path}` and read what changed.\n"
        f"  2. Update docs/cards/{card} if the change touches a rule on the card.\n"
        f"  3. Then replace the card's source line with:\n"
        f"     {_stamp(source, None, current)}"
    )


def _fail_missing_heading(card: str, source: str, section: str, text: str,
                          diff_path: str) -> None:
    pytest.fail(
        f"docs/cards/{card} names section \"{section}\" of {source}, which has no such heading.\n"
        f"  1. Find where those rules went: `git log -S '{section}' -- {diff_path}`.\n"
        f"  2. Point this line at the heading that holds them now, or drop the line if nothing "
        "on the card comes from that part of the source any more.\n"
        f"  Headings in {source}: {_heading_overview(text)}"
    )


def _fail_ambiguous_heading(card: str, source: str, section: str, spans: list[tuple[int, int]]) -> None:
    lines = ", ".join(f"{start}-{end}" for start, end in spans)
    pytest.fail(
        f"docs/cards/{card} names section \"{section}\" of {source}, which has that heading "
        f"{len(spans)} times (lines {lines}): the hashed span is unclear. Name a heading that "
        "matches once, or rename one of the two in the source."
    )


@pytest.mark.parametrize("card", sorted(CARD_BUDGETS))
def test_card_within_budget(card):
    size = len(_card_parts(card)[1])
    budget = CARD_BUDGETS[card]
    assert size <= budget, (
        f"docs/cards/{card} is {size} characters of body, over its {budget} budget (the "
        "card-sources comment is not counted). "
        "A card holds only the rules that prevent a wrong action; move detail to the depth documents."
    )


@pytest.mark.parametrize("card", sorted(CARD_BUDGETS))
def test_card_carries_no_case_tokens_or_placeholders(card):
    text = (CARDS_DIR / card).read_text(encoding="utf-8")
    assert not re.search(r"\bCASE-\d+", text), (
        f"docs/cards/{card} cites a case number; its readers may have no KB — state the rule in full"
    )
    placeholder = re.search(r"__[A-Z][A-Z_]*__", text)
    assert not placeholder, (
        f"docs/cards/{card} contains {placeholder.group(0)}; cards are copied into apps verbatim, "
        "never rendered"
    )


SAMPLE = """# Guide

Intro line.

## Section A

Rule one.

### Sub A1

Rule two.

## Section B

Rule three.
"""

FENCED = """# Title

```python
# Section A
x = 1
```

## Section A

Rule.
"""


def test_a_section_carries_its_subsections():
    assert _named_spans(SAMPLE, "Section A") == [(5, 12)]
    assert _named_spans(SAMPLE, "Section B") == [(13, 15)]
    assert _named_spans(SAMPLE, "Guide") == [(1, 15)]


def test_a_comment_line_in_a_code_block_is_not_a_section():
    assert _named_spans(FENCED, "Section A") == [(8, 10)]
    # A fence may sit inside a list item; its sample still ends the block.
    indented = "## Real\n\n- example:\n\n  ```bash\n# Real\n  ```\n"
    assert _named_spans(indented, "Real") == [(1, 7)]


def test_a_heading_that_matches_twice_leaves_the_span_unclear():
    assert _named_spans("# A\n\none\n\n# A\n\ntwo\n", "A") == [(1, 4), (5, 7)]


def test_an_edit_outside_the_named_section_leaves_the_line_hash_alone():
    after = SAMPLE.replace("Rule three.", "Rule three, rewritten.\n\nMore text.")
    assert _line_hash(SAMPLE, "Section A") == _line_hash(after, "Section A")
    assert _line_hash(SAMPLE, "Section B") != _line_hash(after, "Section B")
    assert _line_hash(SAMPLE, None) != _line_hash(after, None)


def test_the_blank_lines_trailing_a_section_are_not_part_of_it():
    padded = SAMPLE.replace("Rule two.\n", "Rule two.\n\n\n")
    assert _line_hash(SAMPLE, "Section A") == _line_hash(padded, "Section A")


def test_a_card_line_names_a_section_or_hashes_the_source_whole():
    whole = SOURCE_LINE_RE.match("docs/Vision.md sha256:aa reviewed:bb")
    sectioned = SOURCE_LINE_RE.match(
        "libs/wip-client/README.md § Critical Behaviors sha256:aa reviewed:bb")
    assert whole and sectioned
    assert whole.groups() == ("docs/Vision.md", None, "aa", "bb")
    assert sectioned.groups() == ("libs/wip-client/README.md", "Critical Behaviors", "aa", "bb")
    assert SOURCE_LINE_RE.match("docs/Vision.md sha256:aa") is None
    assert SOURCE_LINE_RE.match("docs/Vision.md § sha256:aa reviewed:bb") is None


def test_the_card_budget_counts_the_body_after_the_header(tmp_path, monkeypatch):
    cards = tmp_path / "cards"
    cards.mkdir()
    (cards / "core.md").write_text(
        "<!-- card-sources: intro line\n"
        "docs/Vision.md § Philosophy sha256:aa reviewed:bb\n"
        "-->\n"
        "# WIP core card\n\nRule one.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "CARDS_DIR", cards)
    lines, body = _card_parts("core.md")
    assert lines == ["docs/Vision.md § Philosophy sha256:aa reviewed:bb"]
    assert body == "# WIP core card\n\nRule one.\n"


APP_TEMPLATE = "scaffold/templates/claude-md/app.md"


def _app_template_key_line():
    """build.md's card-sources line for the app template's ``## API Key`` section."""
    return next(((source, section, recorded, reviewed)
                 for source, section, recorded, reviewed in _sources("build.md")
                 if source == APP_TEMPLATE and section == "API Key"), None)


def test_an_edit_to_the_app_template_key_section_fails_the_build_card(monkeypatch):
    """The build card's rule to repoint `.env` at `app-<name>-api-key` once the app is
    installed comes from the app template's key section, so that section is hashed: an edit
    to it must fail the drift check rather than leave the card teaching the old step."""
    line = _app_template_key_line()
    assert line, f"docs/cards/build.md must hash {APP_TEMPLATE} § API Key"
    # Read as it stands, the line is current: the failure below comes from the edit alone.
    test_card_reviewed_against_current_source("build.md", *line)

    app = _source_text(APP_TEMPLATE)
    section = _span_text(app, *_named_spans(app, "API Key")[0])
    edited = app.replace(section, section + "A step re-worded there.\n", 1)
    assert edited != app
    monkeypatch.setattr(sys.modules[__name__], "_source_text", lambda source: edited)
    with pytest.raises(pytest.fail.Exception, match="API Key"):
        test_card_reviewed_against_current_source("build.md", *line)
