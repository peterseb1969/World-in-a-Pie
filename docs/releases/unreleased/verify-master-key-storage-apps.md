---
section: fixes
packages: [wip-deploy]
---

### `verify --security` reads the master key's holders in k8s apps with storage

On k8s the check "only privileged apps hold the master key" skipped every app
with its own volume, such as React Console and AuthorAssist, and passed without
having read it. It now reads those apps too, and fails when an enabled app has
no rendered file.
