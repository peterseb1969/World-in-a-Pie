---
section: fixes
cases: [1519]
packages: [wip-client]
---

### A file upload's restriction refusal names its rule, and a deeply nested `custom` is a 422

A re-upload of stored bytes refused for a different `allowed_templates` now
answers `409` with `detail.message`, `detail.error_code` (`invalid_state`) and
`detail.details.rule` (`restriction_mismatch`); it carried only a message
string before. The upload's other file-service refusals keep their string
`detail`.

An upload whose `custom` form field is nested deeper than the service can
decode or check is refused with `422` ("custom is nested too deeply"), where it
failed with `500`.

The `@wip/client` documentation of `FileUploadMetadata.allowed_templates` now
says that an empty list is not sent: on a re-upload it returns the stored file
with its restriction as it stands, and `updateFileMetadata` with
`allowed_templates: []` clears it.
