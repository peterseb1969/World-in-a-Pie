---
section: fixes
cases: [1621]
---

### The restore's refusal of a non-v3 archive names a command that runs

A restore of an archive that is not format 3 answers 400 (or fails the job)
and says to convert it first. The command it gave,
`python -m wip_toolkit convert-archive <src> <dst>`, does not run: the
toolkit has no such entry point. It now gives
`python -m wip_toolkit.convert_archive OLD.zip NEW.zip`.
