---
section: fixes
cases: [1471]
---

### `/dependencies` counts documents only where the caller can read, and names what it could not count

`GET /api/template-store/templates/{id}/dependencies` judged a child template's
namespace by `can_read` when naming it, but counted documents over the
Registry's accessible-namespaces list. The two are separate 30-second caches, so
they can disagree, and a list naming nothing the caller can read summed to 0:
the answer read as "no documents use this template" when no namespace had been
counted. The counted namespaces are now the list kept down to what `can_read`
admits, the same judgement the names are filtered by. A set left empty gives
`document_count: -1` — unknown, not none — and `has_dependencies` stays null
unless a child was counted.

- Where one namespace's count fails, the total stays `-1` (a partial sum would
  understate what depends on the template), and the warning names the
  namespaces that did not answer instead of blaming Document Store as a whole.
- The per-namespace `can_read` checks that `/children`, `/descendants` and
  `/dependencies` make now run together instead of one after another. The
  counting path asks `can_read` once per namespace in the list; each answer is
  the Registry's, cached for 30 seconds.
- `child_template_count` and `child_templates` now carry descriptions saying
  why the count can exceed the names: at most 10 children are ever named, and
  only those in namespaces the caller can read.

**Action:** none. A caller reading `document_count` already had to treat `-1`
as unknown when Document Store was unreachable; it now also appears when the
namespaces to count could not be established.
