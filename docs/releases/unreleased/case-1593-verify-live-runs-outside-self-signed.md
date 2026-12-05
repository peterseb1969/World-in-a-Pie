---
section: fixes
cases: [1593]
packages: [wip-deploy]
---

### verify --live runs on an install whose certificate is not the cluster's

`wip-deploy verify --security --live` selected the install's recorded cluster
before it read the trust anchor. On a k8s install with `tls: external` or
`tls: letsencrypt` the anchor is the system trust store and no kubectl call
reads a certificate, yet a cluster that could not be selected made the verb
report the live checks as not run, with the reason that the anchor is read
from that cluster. The verb now selects a cluster only for a `self-signed`
install, whose anchor is the certificate in its TLS Secret; the live checks
run for the other modes.