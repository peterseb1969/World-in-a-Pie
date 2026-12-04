---
section: fixes
cases: [1512]
---

### The app pre-commit gate refuses a commit it could not check against this host's secrets, and checks its own file

The `.githooks/pre-commit` gate the scaffold installs in every app:

- refuses the commit when none of the secret files it listed could be opened.
  It used to print a note and pass, checking the commit against nothing; a host
  with no secret files to list passes, as before.
- looks for credential shapes (Anthropic keys, private-key blocks) in
  `.githooks/pre-commit` itself, the file an app extends. It used to skip that
  file.

A scaffold refresh replaces a `.githooks/pre-commit` that is still any earlier
shipped gate byte for byte, and says so. A hook the app has changed is kept,
with a warning naming what the shipped gate now does differently.

**Action:** none for an app whose gate the refresh replaces. An app that edited
its `.githooks/pre-commit` compares it with the shipped gate, as the refresh's
warning says.
