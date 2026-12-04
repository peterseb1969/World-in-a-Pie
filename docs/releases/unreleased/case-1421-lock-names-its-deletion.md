---
section: fixes
cases: [1421]
---

### A namespace deletion's lock says which deletion holds it

Whether a locked namespace was the one a deletion had been asked to remove was
inferred from its name and its namespace id, and whichever run reached the
record could give the lock back. An ID-preserving restore reproduces the
namespace id, so nothing on a locked record under the name said which deletion
held it. A run whose journal another run had taken over still unlocked the
namespace that deletion was running, and a namespace could read as usable while
its data was being removed.

Taking the lock now writes the id of the journal that owns it onto the
namespace record. Each step's guard against a namespace created again, the
undo's unlock and `resume-delete`'s check for a name the namespace has taken
back read that stamp, so they tell their own lock from another deletion's
instead of inferring it from the id:

- a step whose namespace's lock names another journal keeps everything under the
  name rather than deleting it. This is the guard the recovery loop relies on,
  since recovery has no up-front check of its own;
- `resume-delete` of a name whose lock names another deletion is refused with
  409, and names the journal to finish instead;
- a run that loses its journal to another run leaves the lock where it is: the
  deletion goes on in the run that holds the journal, and the request answers
  409 ("running already") instead of unlocking the namespace under it;
- the journal `resume-delete` builds for a namespace locked with none stamps the
  lock as it creates it, and will not overwrite a stamp another journal left.

A namespace locked before this change carries no stamp, and is not read as the
lock of the journal that took it: `resume-delete` of that journal answers 409.
A namespace locked with no journal at all is still freed by `resume-delete`,
which builds the journal and stamps the lock.

Three failures on the same path are settled with it. A key-batch drop that fails
no longer costs the unlock it followed; the batches go at the next startup
sweep. A `DELETE` refused because another deletion took the name first answers
the 409 or 404 it earned even when its own journal cannot be discarded, which
the recovery loop then discards. A run that stops with its journal still open
re-arms the recovery loop, instead of leaving that journal until the service
restarts.

A deletion that completed with warnings stays resumable, as it was: its
degraded file and reporting steps have no other remedy, because a step's keys
are authorised only against the deletion that is running.
