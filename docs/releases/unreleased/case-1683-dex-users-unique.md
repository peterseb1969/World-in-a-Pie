---
section: fixes
cases: [1683]
packages: [wip-deploy]
---

### The spec refuses two Dex users with one username or one email

`auth.users` could hold two users with the same username, who then shared
one password secret (`dex-password-<username>`) and one Dex user id, or two
with the same email, which Dex uses to identify a static user. The spec now
refuses both, naming the duplicates, and compares usernames and emails without
case. The password secret is a file, and where file names ignore case (macOS)
`admin` and `Admin` were one file. `wip-deploy user add` and `user import`
already refused a username or email the install declares; they now ignore case
too, so `Admin` clashes with `admin`.

**Action:** none expected. A saved install whose users already share a
username or an email, or have two that differ only in case, is now refused when loaded
("failed to deserialize", naming the duplicates), so no verb, `user remove`
included, can change it. Re-specify it with `wip-deploy install --name
<install> … --reconcile`, which starts from the preset's users, then add the
others again, each once, with `wip-deploy user add`. Add a user whose password
was supplied as a bcrypt hash with `--password-hash-file`: without it, `user
add` prints a generated password while Dex keeps using the old hash left in
the secret store. None of the installs on the host this was checked on has
such users.
