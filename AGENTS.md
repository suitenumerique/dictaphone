# Agent instructions

Read [CONTRIBUTING.md](CONTRIBUTING.md) for contribution guidelines.

## Release baseline and migrations

- Use `main` as the released baseline. Work that has yet to reach `main` is
  development in progress.
- Preserve upgrade paths for existing data and behavior on `main`. Skip
  migrations and compatibility code for intermediate formats or behavior that
  existed only outside `main`.

## Code readability and documentation

- Use clear names and straightforward control flow. Simplify code that needs a
  long explanation, then document the constraints that remain.
- Prefer adding or updating Python type hints for parameters and return values
  when editing existing functions or methods or adding new ones.
- Add or update docstrings or JSDoc for new or changed APIs with non-obvious
  contracts. Describe relevant preconditions, return values, side effects,
  ownership, and failure behavior.
- Add comments where the reason for the code is hard to infer. In particular,
  explain ordering and concurrency guarantees, recovery and compatibility
  constraints, workarounds, and protocol constants. Put each comment next to
  the code it explains.
- Review changed code for missing or stale documentation before finishing.
  Prefer comments that explain why a decision matters over comments that
  repeat the code.

## Backend checks

- After editing backend code or tests, run
  `make lint-backend && make test-back-parallel` before finishing the task.
- Fix failures and rerun the checks. Targeted tests do not replace these checks.
- If a check cannot run, report the blocker and which checks remain unverified.

## Audit logging

- Include audit logging when implementing new backend features. Use the existing
  structured audit logging to record auditable operations and their applicable
  outcomes, including success, denial, and failure.
- Keep [docs/audit-logs.md](docs/audit-logs.md) in sync when adding,
  removing, or changing audit events. Update the table for the affected
  component with emission conditions, outcomes, and diagnostic fields.
- Log the operation the component can verify. Distinguish authorization or
  acceptance from a transfer or a committed state change. Use stable IDs and
  safe diagnostic codes. Do not copy credentials, signed URLs, request bodies,
  or content into audit events.

## Git conventions

```text
<gitmoji>(scope) lowercase title

Mandatory description explaining why.
```

- No space between the emoji and `(`; one space after `)`.
- Use component scopes such as `backend`, `frontend`, `mobile`, `audio-extractor`,
  `ci`, `docker`, `dev`, or `chart`. Join multiple scopes with `/`.
- Sign commits (`-S`) and include a sign-off (`--signoff`).
- Keep each commit focused on one concern, including its tests and documentation.

## Changelog

- Add a Towncrier fragment in [changelog.d/](changelog.d/README.md) for each pull
  request. Use `<PR number>.<type>.md` when the number is known or
  `+<short-name>.<type>.md` otherwise. Types are `added`, `changed`, `fixed`,
  and `upgrade`.
- Use `<gitmoji>(scope) lowercase summary` for change entries. Put upgrade
  instructions in a separate `.upgrade.md` fragment and keep rendered lines
  under 80 columns.
- Use `bin/prepare-release.sh <new-version>` to generate `CHANGELOG.md` and
  consume the fragments when preparing a release.

## Changelog requests

- Group entries into sections such as Added, Fixed, and Maintenance.
- Write each entry as `<gitmoji>(scope) lowercase summary`, using the component
  scopes and spacing from the git conventions above.
- Summarize related commits into concise, user-facing entries rather than
  reproducing the commit log. Preserve important upgrade notes separately.
- When given a starting commit, cover changes after that commit through HEAD
  unless another endpoint is specified, and state the range or release versions.
- Provide the changelog in the response unless asked to update a file.
