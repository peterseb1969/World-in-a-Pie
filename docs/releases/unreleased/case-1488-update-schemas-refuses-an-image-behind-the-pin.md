---
section: action-required
cases: [1488]
---

### `scripts/update-schemas.sh` refuses a container that is not on the API pin

The script required images rebuilt on `constraints-api.txt` and could not
tell whether it had them. A dev install whose images predate a pin bump
serves the document the FastAPI inside them emits, and fetching from such an
image put that document in `schemas/` as the contract the pinned versions
build: a version gap then surfaced as changed specs no edit explains. The
script now reads each container's installed versions of the pinned packages,
with `podman exec <container> python -c`, before fetching from it: a
mismatch prints `STALE IMAGE (fastapi 0.146.0 != pin 0.162.2)` with the
rebuild command, that service keeps the spec file it had, and the run exits
non-zero while the services at the pin refresh normally. A container whose
versions cannot be read is reported as unreadable and is not fetched.

The closing lines also stop saying `@wip/client` has no generator: it has one
(`npm run generate-types`), but its output under `src/types/generated/` is
git-ignored and imported by nothing, so the types the client ships stay the
hand-written ones under `src/types/`.

**Action:** for each service printed as `STALE IMAGE`, rebuild it on the pin
(`wip-deploy rebuild <svc>`) and run `./scripts/update-schemas.sh` again.
