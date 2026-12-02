---
section: fixes
cases: [1454]
---

### What namespace deletion says about itself now matches what it does

Several statements about deletion ownership said more than the code holds. None
of them described a behaviour that changed.

- **`DELETE /api/registry/namespaces/{prefix}` declared its 503 as "nothing was
  deleted and the namespace is unlocked again".** Three places answer that 503,
  and they leave the namespace in three states: its journal could not be stored,
  so the name was never locked; its steps could not be stored and the undo gave
  the prior status back; or the undo could not release the lock, and the detail
  says it stays locked until `resume-delete` finishes the deletion. The declared
  503 now names all three.
- **A helper's docstring stated the opposite of its return**: "whether this
  deletion still holds the lock afterwards", where the unlock answers whether
  this deletion's lock is *gone* — freed by its own write, or already off the
  record. `False` is the case where the lock it stamped is still in place, which
  is why the caller keeps the journal that finishes the deletion.
- **Two comments and the CASE-1421 note said every later step, undo, resume and
  refusal reads the lock's journal stamp.** The refusal of a `DELETE` whose
  journal the store would not take cannot: its journal is stored before any lock
  is taken, and it decides by namespace id. The three checks that do read the
  stamp are now named — each step's guard against a namespace created again, the
  undo's unlock, and `resume-delete`'s check for a name the namespace has taken
  back.
- **Two notes sold defence-in-depth as a live data-loss fix.** CASE-1421's
  opening described a resume deleting into a restored namespace; a restored
  namespace is not locked, and both the step guard and the resume door caught it
  before stamps existed. What the stamp adds is the narrower case it can see:
  two *locked* records under one name sharing a namespace id — a second deletion
  having locked the name after a restore brought the namespace back. CASE-1363's
  "every step now keeps the data" is now each step before it runs: a restore
  landing after a step's own delete has started is seen by the next step, not by
  that one.

**Action:** none. No rule, status or value changed: `DELETE` takes the same
requests and answers them as before, and its 503 detail already named the state
the namespace was left in — the declaration now covers the one it left out.
