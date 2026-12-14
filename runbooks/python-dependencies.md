# Python dependency failures

## ModuleNotFoundError in CI but not locally
The package is installed in your local environment but not declared in the project.
1. Check that the import is listed in `pyproject.toml` under `dependencies` (or the dev group for test-only imports).
2. Run `uv sync --locked` locally in a clean checkout; it fails the same way CI does.
3. Commit the updated `uv.lock` together with `pyproject.toml`.

## Lock file out of date
`uv sync --locked` fails with "The lockfile needs to be updated". Someone changed `pyproject.toml`
without re-locking. Run `uv lock`, review the diff, commit it.

## Resolver conflict after a new release
An unpinned upstream release can make resolution impossible. Pin the last good version in
`pyproject.toml`, open an issue to track the upgrade, and link the upstream changelog.
