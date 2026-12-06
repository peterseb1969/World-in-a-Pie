---
section: new
cases: [1657]
packages: [wip-deploy]
---

### An app can take an operator secret as a file, and wip-kb can trust an extra CA

An app manifest can now deliver an operator-supplied secret as a file instead
of a value: `{from_secret: <name>, supplied_by: operator, as_file: true}` on an
optional var. The container gets the secret read-only at
`/etc/wip-files/<name>`, and the var holds that path. Only the containers that
declare it get it. Without the secret in the install's store there is no var
and no mount, so existing installs render as before. A changed file restarts
the app on the next apply. On compose and dev the file is rendered into the
install's directory (`config/files/<name>`, mode 0644 inside the 0700 install
directory, so a non-root container can read it). On k8s it is mounted from the
install's `wip-secrets` Secret, with only the declaring app's keys.

wip-kb declares `NODE_EXTRA_CA_CERTS` this way, from the secret `extra-ca`.
Node adds those certificates to its built-in roots, so wip-kb can call an
internal HTTPS endpoint with a private certificate, such as a local LLM
gateway, and every other HTTPS call works as before. Python apps are not
covered: Python's certificate variables replace the system bundle, so such an
app has to build a combined bundle itself.

**Action:** none unless an install's wip-kb calls an endpoint with a private
certificate. Then put the CA's public certificate (PEM, never its private key)
in `~/.wip-deploy/<install>/secrets/extra-ca` and run
`wip-deploy redeploy --name <install>`.
