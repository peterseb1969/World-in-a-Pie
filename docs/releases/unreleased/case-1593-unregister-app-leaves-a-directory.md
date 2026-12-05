---
section: fixes
cases: [1593]
packages: [wip-deploy]
---

### unregister-app leaves a `<name>.yaml` that is a directory alone

Each registered app holds one `<name>.yaml` under `~/.wip-deploy/apps/`. A
directory under that name registers nothing — an install skips a registry file
it cannot read — but `wip-deploy unregister-app NAME` tried to delete it and
failed with an uncaught OS error instead of answering. The verb now unlinks
files only, so the directory stays and the command reports that the app was
not registered.