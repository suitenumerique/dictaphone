# Changelog fragments

Add a fragment here for each pull request. Towncrier collects the fragments in
`CHANGELOG.md` during release preparation.

Use `<PR number>.<type>.md` to append the pull request number to the entry, or
`+<short-name>.<type>.md` for an entry without a number. Use lowercase letters,
digits, and hyphens in short names.

| Type | Release section |
| --- | --- |
| `added` | Added |
| `changed` | Changed |
| `fixed` | Fixed |
| `upgrade` | Upgrade notes |

Write a short `<gitmoji>(scope) lowercase summary` without a leading bullet.
For upgrade instructions, use a separate `.upgrade.md` fragment with as many
lines as needed. Keep each rendered line under 80 columns, including the bullet
or indentation and any pull request references.

For example, `changelog.d/321.added.md` with this content

```text
✨(frontend) add playback speed controls
```

becomes `- ✨(frontend) add playback speed controls #321` under **Added**.

Preview the notes from the repository root with

```sh
uvx towncrier==26.9.0 build --draft --version 1.2.3
```

Run `bin/prepare-release.sh 1.2.3` to bump the application versions, generate
the release notes, and remove the fragments included in the release.
