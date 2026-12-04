---
section: fixes
cases: [1456, 1492]
packages: [wip-deploy]
---

### `connector add` stops on the secret backend before it reads the secret

On an install whose secret backend is not `file` (`k8s-secret`, `sops`),
`wip-deploy connector add --secret-file -` read the secret first and refused the
backend a line later — on a terminal the verb waited for input with no message,
and a piped client secret was read and thrown away, instead of getting
`error: connector secrets need the file secret backend; this install uses 'sops'`
straight away. The backend is now settled before the secret is read, which is the
order `connector set-secret` already used. Nothing to change: a connector secret
still needs an install on the `file` backend.
