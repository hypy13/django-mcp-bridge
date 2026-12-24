# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in `django-mcp-bridge`, please report it privately rather than opening a public GitHub issue.

- **Email / Contact:** Open a private security advisory on the repository's GitHub **Security → Advisories** page.
- **Details to include:** A description of the issue, affected Django / Python versions, reproduction steps, and potential impact.

Please allow reasonable time for a fix and coordinated disclosure before sharing details publicly.

## Security Model Notes

- **Admin permissions:** Both MCP and built-in chat enforce Django's model, object, and queryset permissions for the authenticated staff user.
- **Write safety:** Writes are disabled by default (`WRITES_ENABLED = False`, `CHAT_WRITES_ENABLED = False`) and use a two-phase preview/commit flow with optional human approval (`APPROVAL_REQUIRED_OPERATIONS`).
- **Provider requests:** Stored provider API keys are encrypted with Django's `SECRET_KEY`, and chat provider connections block non-public IP addresses by default.

## Deployment checklist

Review the [operations guide](docs/operations.md) before enabling a client. Use a dedicated staff identity, an explicit model scope and project-specific field policies. Test request preparation and tenant selection using the same endpoints as the deployed client. Review custom display methods, callbacks and adapters as trusted application code.

Keep write access disabled until preview, approval, audit, timeout and recovery behavior have been exercised on representative records. Configure provider-side quotas alongside application budgets. Inspect logs for sensitive data before sending them to external monitoring services.
