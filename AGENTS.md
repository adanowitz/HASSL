# HASSL Development Workflow

## Required preflight

Before editing, review:

```bash
git status --short --branch
git diff --stat
git diff
git diff --cached
git log -5 --oneline --decorate
git remote -v
```

Existing modifications and unpushed commits are user-owned. Preserve them exactly. Do not use destructive Git commands, discard them, or silently fold them into a new fix.

If existing work is complete and the user requested a commit, test and commit it separately before beginning the new fix. If it overlaps the requested work, explain the overlap before editing and reconcile it deliberately.

## Implementing fixes

- Work on top of the newest preserved local state, not a fresh clone of an older remote state.
- Keep independent changes in independent commits.
- Add focused regression coverage for every bug fix.
- Run `pytest -q` before committing.
- Before committing, compare the final diff with the preflight diff and confirm no earlier changes were lost.
- Before pushing, list `git log --oneline origin/main..main`; after pushing, confirm `HEAD`, `origin/main`, and the working tree agree.

## Rebuilding `hassle_tests/home`

- Use this checkout's compiler, not an installed or different checkout.
- Compile each non-empty immediate subdirectory of `/Users/adanowit/hassle_tests/home` separately.
- Pass `/Users/adanowit/hassle_tests` as `--module-root` so package names remain rooted at `home.*`.
- Build all areas into a temporary directory first. Replace `/Users/adanowit/hassle_tests/packages/out` only after every area succeeds.
- Keep the previous output as a dated backup when replacing it.
- Verify the generated YAML contains the intended entity IDs and changed automations.
