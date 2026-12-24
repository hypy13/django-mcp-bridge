# Development and release policy

## Compatibility

| Dependency | Supported range | Verification |
| --- | --- | --- |
| Python | 3.12 and newer within Django's supported versions | CI samples 3.12 and 3.13 |
| Django | 5.2, 6.0 and 6.1 | Installed wheel tests on each series |
| MCP Python SDK | 2.3 to below 3 | Streamable HTTP SDK client tests |
| Database | SQLite and PostgreSQL | PostgreSQL required for row-locking tests |
| Admin | Django Admin, optional Django Daisy and Unfold | Page rendering tests and Daisy sidebar integration |
| Clients | Streamable HTTP with custom Bearer header | SDK round trips and MCP Inspector smoke test |

Keep the public `django_mcp_bridge` namespace working. Preserve the Django app label, URL namespace, permission codenames, database tables, encryption purposes and migration history. Treat tool names, operation names, required inputs and advertised output types as public contracts. Use additive changes for compatible releases. Document breaking changes, migration instructions, deprecation periods and rollback requirements before removal. Keep security fixes scoped and follow [SECURITY.md](SECURITY.md).

## Local checks

```sh
python -m pip install -e . build twine
python -m django check --settings=tests.settings
python -m django makemigrations --check --dry-run --settings=tests.settings
python -m django test tests --settings=tests.settings
python -m django test evaluations --settings=examples.shop.settings
python -m django test examples.inventory --settings=examples.inventory.settings
python -m build
python -m twine check --strict dist/*
```

For PostgreSQL install `psycopg[binary]` and set `MCP_BRIDGE_TEST_POSTGRES_SOCKET` to a socket directory or test server hostname. Supply `MCP_BRIDGE_TEST_POSTGRES_PORT`, `MCP_TEST_DB_USER` and `MCP_TEST_DB_PASSWORD` as needed. Use an isolated account permitted to create and destroy test databases.

Install the optional extras with `python -m pip install -e '.[django-daisy,unfold]'`. Run `MCP_TEST_THEME=unfold python -m django test tests.test_theme --settings=tests.theme_settings`. Repeat with `MCP_TEST_THEME=django_daisy` and include `tests.test_plugin.AdminPluginTests.test_chat_and_skills_share_a_sidebar_group` in the test labels.

## Release checklist

1. Update the version and changelog. Review migrations, permission changes and compatibility notes.
2. Build the source archive and wheel in a clean directory. Check distribution metadata. Install the wheel in a fresh environment and run the tests from outside the checkout so source files cannot mask missing wheel contents.
3. Run the PostgreSQL concurrency, theme, evaluation and [Inspector checks](evaluations/README.md). Compare routing results with the same model files and prompts before changing routing behavior.
4. Verify the supported matrix on the release commit. A maintainer creates a matching `vX.Y.Z` tag after approval. The release workflow verifies the version, tests distributions and uses the protected PyPI environment for publishing.
5. For rollback, preserve the database backup, stop traffic and roll back code and schema together. Reversing migration 0003 removes budget, trace, lease and private review data. Reconcile any pending writes first.
