---
section: fixes
cases: [1557]
---

### document-store reads a Registry 429 as an outage

document-store's Registry client counted only a 5xx as the Registry not
answering, so a 429 read as a refusal: an import failed the row instead of
stopping, and the item carried no `details.rule: "registry_unavailable"`.
wip-auth's readers already counted a 429 as the outage. document-store now
does too, on every Registry call. An upload is one such call: `POST
/api/document-store/files` mints the file's id with its own Registry request,
and a 429 there now answers 503 carrying `details.rule: "registry_unavailable"`,
where it once answered 502 as a refusal.
