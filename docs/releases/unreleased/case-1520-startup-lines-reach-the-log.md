---
section: operational
cases: [1520]
---

### document-store, def-store and template-store startup lines reach the log as they are written

These three services write their startup lines (including "Registry service is
not reachable" and "Template Store service is not reachable") to stdout, and
their images did not set `PYTHONUNBUFFERED`. Python buffers stdout in a
container, so those lines appeared only when the process exited. The images now
set `PYTHONUNBUFFERED=1`, as the other service images already did.

**Action:** none; the next image build carries it.
