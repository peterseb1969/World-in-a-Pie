---
section: new
cases: [1650]
---

### The app scaffold moves `.env` to the app's own key once the app is part of the install

`scripts/create-app-project.sh` pointed an app's `.env` at the install's master
key on every run, and left it there after `wip-deploy add-app`. An app developed
that way runs with admin on everything, so a call its own key will be refused
passes in development and fails only once deployed. Now:

- **When the install holds the app's own key** (`app-<slug>-api-key` beside the
  master key, written by `wip-deploy add-app`), a new `.env`, on create or on a
  fresh checkout, points at it.
- **A re-run repoints an existing `.env`** whose `WIP_API_KEY_FILE` line is
  exactly the master key, and says so. Any other value, an operator's own
  choice, and every other line stay as they are.
- `.mcp.json` and CLAUDE.md keep the master key: the development MCP server
  works across namespaces.
- **Every run says which key `.env` uses.** Without an app key it names the
  file it looked for.

**Action:** for an app already in an install, re-run
`scripts/create-app-project.sh <app dir>` once to move its `.env`. The scaffold
looks for `app-<slug>-api-key`. When the manifest's `metadata.name` differs
from the slug, the key is `app-<metadata.name>-api-key`: set
`WIP_API_KEY_FILE` in `.env` to it by hand.
