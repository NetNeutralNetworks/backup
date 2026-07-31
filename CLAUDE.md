# nc_backup — conventions

## Coding
- Security first. Where there is risk, choose the defensive option: validate inputs, fail closed, least privilege.
- Keep comments terse and to the point. Avoid verbosity.
- Format Python with `ruff format` before committing.
- Prefer less code than more code, but don't apply DRY unnecessarily. Don't create god functions or objects. If code can be removed safely, remove it.

## Docs & writing
- Document the system as it is now. Do not narrate history or compare past vs. present.

## Git
- Do not commit automatically. Commit only when explicitly asked, and only for that prompt.
