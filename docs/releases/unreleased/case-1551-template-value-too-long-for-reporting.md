---
section: action-required
cases: [1551]
---

### A template whose reporting tables cannot be named is refused

Reporting names a template's version tables `<base>__v<N>`, where the base is
`reporting.table_name` or `doc_<value lowercased>`, and PostgreSQL names end at
63 bytes. A base of more than 59 bytes leaves no room for `__v1`. Such a template
was accepted and stored its documents, but reporting-sync failed on every event
for it, so none of its documents reached PostgreSQL.

Template-store now refuses such a template with 422, naming the base and its
length: on create and re-post, a template value of more than 55 bytes (measured
in UTF-8, lowercased) without a `reporting.table_name`, or a
`reporting.table_name` of more than 59 bytes; on update, a
`reporting.table_name` of more than 59 bytes. The reporting settings do not
matter: a template with reporting sync disabled is refused too. A restore is
not checked: it writes the archive's templates as they are.

A new version is refused the same way when its own table name would pass 63
bytes: a 59-byte base fits versions 1 to 9, a 58-byte base 1 to 99. The update,
the re-post and the cascade that re-pins a child template answer it as an error
item, `validation_failed` with `details.rule` `reporting_name_too_long`; the
existing versions are untouched.

**Action:** an app whose bootstrap posts such a template gets 422 where it got
200. Shorten the value, or set a `reporting.table_name` of at most 59 bytes. A
template refused a new version can only go on under a shorter value: the value
and `reporting.table_name` are fixed once it exists.
