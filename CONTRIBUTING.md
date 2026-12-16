# Contributing

## Development setup

From a local checkout, synchronize the development environment and run the checks.

```sh
uv sync --locked --python 3.13
.venv/bin/pytest -q
.venv/bin/ruff check src tests scripts
.venv/bin/python scripts/check_docs.py
git diff --check
```

The default test selection excludes `real_model` and `real_agents`. The former needs the downloaded embedding model. The latter checks locally installed agent binaries without running a model session.

## Tests and examples

Keep tests and documentation examples fictional. Use temporary vaults, state directories, and home directories in tests. Use `192.0.2.10` for an example network address, `example.test` for an example hostname, and `alice` for an example account. Never use actual vault content, personal data, credentials, or identifiable diagnostics in a fixture. The search-quality corpus under `tests/fixtures/search_quality/` contains fictional notes and queries.

## Commit style

Use [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/) with a short imperative subject, such as `docs(panel): explain recovery codes` or `fix(search): preserve date filters`. Describe user-visible changes in the changelog. Report security issues through the [security policy](SECURITY.md).
