---
section: new
cases: [1629]
packages: [wip-deploy]
---

### The saved spec keeps copies beside it

Every write of an install's `deployment.deployer-state` also writes `deployment.deployer-state.copy1` with the same spec, and keeps the two versions before it as `.copy2` and `.copy3`. Writing the same spec again moves nothing. When the state file is missing, a verb that needs it stops with exit 2 and names `.copy1`; copying that back restores the install's spec as last written. `nuke --remove-data` removes the copies with the state. The copies live in the install folder, so they do not survive the folder's removal.
