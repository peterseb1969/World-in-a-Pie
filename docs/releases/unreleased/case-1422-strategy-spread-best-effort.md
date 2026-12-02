---
section: fixes
cases: [1422]
---

### A template write keeps its answer when the sync_strategy spread fails

`reporting.sync_strategy` is one value per template, so a write that sets it —
in place on one version, or on a new version — also spreads it to the template's
other versions. That spread ran after the write had landed and before the version
event, and a failure there was reported as the write's own: the item came back
`error` (`internal_error`) for a change that had already been stored, and
`TEMPLATE_UPDATED` was never published, so reporting never heard about the
change.

The spread is now best-effort. The write keeps its answer — `updated`, with its
event published unless the template is a draft — and the failed spread is a
warning on the item naming the template, the version that holds the strategy and
the store error behind it.
What the failure leaves behind is the disagreement itself: versions of one
template can then run different strategies until the strategy is set again, and
nothing else repairs them. Any later write naming `reporting` does, on either
door — a `PUT /templates`, or a re-post of the same body to `POST /templates` as
a bootstrap or seed run does — including a repeat of the config the template
already holds: that item still answers `unchanged` (the request changed nothing)
and says what it aligned
(`sync_strategy 'latest_only' was applied to 1 other version(s) of 'X'`). The
versions it aligned are announced like any other write: their change stamp moves
and one `TEMPLATE_UPDATED` is published, so reporting picks the strategy up
instead of going on with the cached one. All of this is the active template's: a
draft announces nothing on any of these paths, and becomes known to consumers
when it is activated.
