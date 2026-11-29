# project_log — draft

> MANDATORY origin record. AI-assembled from the chat that requested this work.
> The captured request + reasoning the spec was designed from. Frozen at acceptance:
> never edited again. On any later requirement change, edit the permanent spec — NOT this draft.

## Request (verbatim intent)
The project's standard check reported that no logging module is named in the configuration. The request: keep one logging module that every module logs through, writing one log per module and one common log, and name it in the project's configuration; no module writes a log of its own.

## Clarifications (Q/A from chat)
- Q: Which events does the engine log?
  A: The ones an incident reader needs first: a job started or scheduled, and the outcome of a kill.

## Decisions
- The module is the copy that headspec carries; its files live in `$PROC_HOME/logs`.

## Resulting spec
`specs/proc_lib/project_log.spec.md`

## Invariants
- Only this module builds a logger or a handler.
- A failed log write never fails a command.

## Formulas
n/a

## I/O contracts
Those of `specs/proc_lib/project_log.spec.md`.

## Names
| canonical | kind | forbidden-aliases |
|-----------|------|-------------------|
| get_logger | function | |

## Dependencies
- Python standard library.

## Test cases
- GIVEN a start and a kill THEN the module log and the common log hold their lines.
