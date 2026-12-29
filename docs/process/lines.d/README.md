# Release lines, one file per pull request (R1258)

A pull request that changes something a person sees or relies on adds one new file here, named `VERSION-SLUG.md`, for example
`0.7.2-row-1651.md`. Nobody adds to the shared `../release-notes-VERSION-lines.md` files any more: two pull requests that did so
conflicted, and each needed a new full run.

- Every paragraph is one bullet on one line, `- Row N: ...` or `- Subject (PR #N): ...`, in plain words, with the versions a fault concerned.
- `python scripts/release_lines.py 0.7.2` prints all lines of a version, the shared file's first. The version's section in `docs/CHANGES.md` is written from them.
- The files stay after the release, like the shared ones.
