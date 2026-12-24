from django_mcp_bridge.tools import AdminTool, WritePlan


def read_site(context, arguments):
    return {"site": context.site.name}


def prepare_site(context, arguments, lock=False):
    return WritePlan({"site": context.site.name}, context.site.name, lambda: {"committed": True})


def read_table(context, arguments):
    return {"title": "Results", "columns": ["Name"], "rows": [["private-row"]]}


def has_access(context):
    return context.user.is_superuser


site_tool = AdminTool(
    "site_tool", "Read the configured admin site.",
    {"type": "object", "additionalProperties": False}, read_site, has_access,
)
table_tool = AdminTool(
    "table_tool", "Return a table of records.",
    {"type": "object", "additionalProperties": False}, read_table, has_access,
)
project_write = AdminTool(
    "project_write", "Run a project-specific write.",
    {"type": "object", "additionalProperties": False}, prepare_site, has_access, writes=True,
)
