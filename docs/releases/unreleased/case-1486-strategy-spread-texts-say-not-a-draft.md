---
section: fixes
cases: [1486]
---

### Three sync_strategy spread texts called the publish active-only

A template's status is `draft`, `active` or `inactive`, and every spread path
publishes on `status != "draft"` — so a deactivated template publishes too.
Three texts said *active only*, which is narrower than what runs. No behaviour
changed.

- **`_propagate_sync_strategy`'s docstring.** "Every spread path above publishes
  for an active template only" now reads "unless the template is a draft", the
  wording the same docstring uses two paragraphs above for the write's own
  event.
- **The CASE-1452 note.** "The first two publish only for an active template"
  named the new-version path and the no-op repair. The repair reads the latest
  version without a status filter, so an `inactive` template that repeats a
  reporting config has the versions it aligned announced.
- **The CASE-1422 note.** "All of this is the active template's: a draft
  announces nothing on any of these paths" now says none of it is announced for
  a draft, which is what the guards skip.

Checked live on the running stack: an in-place reporting change on a template
whose latest version was `inactive` answered `updated`, moved that strategy onto
its other version, and reporting-sync processed one more event in the same
second.

**Action:** none. No guard, event or refusal changed; the three texts read as the
code does.
