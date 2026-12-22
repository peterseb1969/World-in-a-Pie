---
section: fixes
cases: [1683]
packages: [wip-deploy]
---

### The spec refuses two Dex users with one username or one email

`auth.users` could hold two users with the same username, who then shared
one password secret (`dex-password-<username>`) and one Dex user id, or two
with the same email, which Dex uses to identify a static user. The spec now
refuses both, naming the duplicates, and compares emails without case.
`wip-deploy user add` and `user import` already refused a username or email
the install declares; their email checks now ignore case too, so
`Admin@wip.local` clashes with `admin@wip.local`.

**Action:** none expected. A saved install whose users already share a
username, or an email differing only in case, is now refused when loaded
("failed to deserialize", naming the duplicates), so no verb, `user remove`
included, can change it. Re-specify it with `wip-deploy install --name
<install> … --reconcile`, which starts from the preset's users, then add the
others again, each once, with `wip-deploy user add`. None of the installs
on the host this was checked on has such users.
