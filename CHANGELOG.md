# Changelog

## 0.1.0 (unreleased)

First public preview of Django MCP Bridge.

- Connect MCP clients over Streamable HTTP with scoped, expiring bearer tokens.
- Query Django admin data in chat, switch between tables and charts, and export CSV reports.
- Register project tools and review proposed writes before committing them.

### Upgrading from development builds

Use `django_mcp_bridge` in `INSTALLED_APPS`, imports, and URL includes. Put plugin options in `MCP_BRIDGE`. Update URL reversals to the `django_mcp_bridge` namespace and scheduled commands to `cleanup_mcp_bridge`. The Django app label `django_daisy_mcp` still identifies migration history, models and permissions. Run `python manage.py migrate` before starting updated workers. Migration 0003 adds encrypted review data, usage accounting, execution leases and audit timing.

### Behavior

- Default admin lists include the string representation when eligible. Check display methods before granting model access.
- Lists report incomplete pages explicitly. CSV exports that cannot include every result return HTTP 422.
- Private review fields, deployment allowlists, rate limits, execution slots, report budgets, token limits and spend limits are opt-in.
- Stable results advertise schemas. Write hints, validation guidance and provider schema constraints help agents choose valid calls.
- An optional chat policy requires a successful tool result before showing an answer.
- Provider HTTP error bodies are discarded. Tool traces include durations.
- The package includes two example projects, ten read-only evaluations and reproducible local routing measurements.
