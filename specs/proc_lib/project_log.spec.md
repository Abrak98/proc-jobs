# project_log — spec

> Permanent contract and source of truth. Edit THIS file directly on any change.
> Every source `.py` implementing it carries `# spec: <path-to-this-file>`.

## Intent
The one module of `proc` that builds loggers: every engine module that writes a diagnostic line gets its logger from `get_logger`, which writes `<log dir>/<module>.log` and `<log dir>/common.log`. It is named in `logger_module` of `.headspec.toml`; no other module builds a logger or a handler.

## Rationale / Key decisions
- **A copy of the module headspec carries, not a design of our own.** A change to it belongs in headspec, because `headspec shared` reports a copy edited in place as drifted.
- **The log directory is `$PROC_HOME/logs`.** `commands` calls `configure` with it before asking for a logger, so a test that replaces `core.BASE` writes into its own tmp home. This log is the engine's own diagnostics; a job's output stays in its `<name>.log`.
- **Logging never fails a command.** The caller in `commands` suppresses `OSError`, so a full disk or an unwritable folder costs the log line, not the job; the module is imported only when a line is written, so the minute-by-minute `launch-due` pass does not load `logging`.

## Rejected alternatives
- **A logger built inside each module.** Rejected: format, rotation and destinations would be decided in several places.

## Acceptance criteria
- GIVEN a started job or a kill WHEN `commands` logs it THEN the line is in `logs/commands.log` and `logs/common.log` under `$PROC_HOME` (`test_project_log.py`).

## State
Module-level: the log directory and the loggers already built; asking for the same module twice adds no second handler.

## Methods
- `configure(directory)` — where the files go; before the first `get_logger`.
- `get_logger(module) -> logging.Logger` — the logger of one module: its own file and the common one, both rotated at 5 MB with 3 backups.

## Invariants
- Standard library only.
- No other module of the package calls `logging.getLogger` or builds a handler.

## Formulas
n/a

## I/O contracts
Files `<module>.log` and `common.log` under the configured directory, one line per record: time, level, logger name, message.

## Names
| canonical | kind | forbidden-aliases |
|-----------|------|-------------------|
| get_logger | function | |
| configure | function | |
| COMMON_LOG | const | |

## Dependencies
- Python standard library (`logging`, `logging.handlers`).

## Test cases
- GIVEN a start and a kill through `commands` THEN both lines appear in the module log and the common log (`test_project_log.py`).
