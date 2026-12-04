---
section: fixes
cases: [1467]
---

### A narrowed terminology ambiguity states no count

When a `terminology_ref` names several terminologies, the writer sees only the candidates its gate allows. The narrowed message read `Terminology 'X' is ambiguous: it resolves to 1 terminologies`: the number counted what the writer was shown, not what the name is borne by, and a count of one contradicted the word "ambiguous". Document-Store and Template-Store now name the ids the writer may see and leave the count out, the way the document-reference and business-key messages were worded for the same reason.

**Action:** none. The code to branch on stays `ambiguous_reference`; the message was never the thing to parse.
