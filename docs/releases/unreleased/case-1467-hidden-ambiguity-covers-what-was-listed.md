---
section: fixes
cases: [1467]
packages: [wip-auth]
---

### A hidden ambiguity is claimed only of the bearers the Registry listed

`docs/api-conventions.md` and the MCP server's `wip://conventions` resource said an identifier whose *every* bearer sits in a namespace the caller cannot read answers as a miss. The check runs over the candidates the answer carries, and the Registry lists at most 10 of them, so a bearer past that cap may still be readable. The contracts now say every bearer the Registry listed, and the section that describes the miss names `truncated` as the flag for a list the cap cut short.

The two bulk resolve doors log the miss an all-hidden ambiguity leaves, and the sentence named every bearer. It now reads `truncated`: on a cut-off list it says the listed bearers are hidden and the list stops at its cap, so an operator tracing an under-registered value can tell a complete list from a short one.

**Action:** none. The answers are unchanged; only what they claim about them.
