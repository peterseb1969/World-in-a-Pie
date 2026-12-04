---
section: fixes
cases: [1444]
packages: [wip-client]
---

### The parity verdict's documented rule, and a restore's catch-up line, match what runs

Several texts still stated the rule CASE-1328 replaced — that a namespace whose
batch sync is still running is `unverified`. That holds only while the check left
the sync something to settle: a gap it proved, rows it never counted
(`counts_included: false`), or a template whose rows could not be compared
against its documents (`counts_comparable: false`, which is `sync_strategy:
all_versions`). A namespace at parity while its sync re-runs over identical rows
verifies — and `@wip/client`'s `NamespaceParityResult.verdict` now says so, with
`counts_comparable` documented, where before it carried no doc at all.

A restore's reporting catch-up line summed the document tables and the term
tables in its numerator against an expectation held only in documents, so it
could report "1200 of 1000 rows". The two surfaces are now reported apart, and
the term-table figure names what it sums — rows of terminologies, terms,
relations and the reflexive closure, plus the terms that have name rows:

    [kb] reporting catching up: 1000 of 1000 document rows, 200 on the term tables (rows, plus terms with name rows)

What keeps the wait alive is unchanged: rows landing on either surface counts as
progress.

**Action:** none. No field, value or verdict changed; only prose, and the words
around the numbers in one progress message.
