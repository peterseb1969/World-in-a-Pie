---
section: fixes
cases: [1527]
packages: [wip-deploy]
---

### Dev-render notes say when an app cannot build, and print where they are news

- An `--app-source` checkout with neither a `Dockerfile.dev` nor a
  `Dockerfile` was noted as building "from its production Dockerfile", though
  there was no production Dockerfile to build from. The note now says the
  checkout has neither, so the render names no Dockerfile for its build; an
  engine that also reads a `Containerfile`, as podman-compose does, may build
  from that.
- The dev render's notes (a mounted component that needs a restart after an
  edit, an app source without a `Dockerfile.dev`) printed on every verb that
  re-renders the install, `status --diff` included. They now print on
  `render`, `install` and `add-app --app-source` only.
- `docs/wip-guide.md` §4.3 no longer says a spec-declared key keeps "full
  declared scope" after a Mongo rebuild whatever it declares: a key without
  `grants` comes back without access unless a system backup restores its
  grants. For a key whose grants the file owns, the guide now says the API
  refuses every grant change, and which earlier API grants the import replaces
  or removes.
