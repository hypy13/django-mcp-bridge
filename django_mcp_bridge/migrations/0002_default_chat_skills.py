from django.db import migrations


DEFAULT_SKILLS = (
    (
        "chart-data",
        "Use for charts, trends, or distributions based on admin data.",
        "Use `admin_aggregate` to compute the requested metric and grouping over visible records. "
        "Use date buckets such as `date_joined__week` for trends. For user registrations, "
        "resolve the registered user model and its joining date, typically `date_joined`. "
        "Use direct rendering for a requested chart. Set `render_direct: false` only when a "
        "requested explanation needs the computed values. Use `admin_describe_model` to "
        "discover supported fields and filters when needed.",
    ),
    (
        "summarize-records",
        "Use to summarize or compare Django admin records.",
        "Use `admin_aggregate` for counts, totals, averages, comparisons, and distributions. "
        "Set `render_direct: false` when you need the computed values to answer a reasoning question. "
        "Use `admin_list_records` with `fields` limited to the columns the user needs, and "
        "`render_direct: true` for a list or a table. Use `admin_get_record` for specific record "
        "details. Distinguish complete aggregates from results with omitted groups.",
    ),
    (
        "review-record-history",
        "Use to review when or how a Django admin record changed.",
        "Use `admin_record_history` with the model label and record ID. Resolve a missing ID by "
        "searching for the record, and ask the user to clarify when multiple results match. "
        "Report action dates and changes from the history entries and include the history link when helpful. "
        "Say when the entries lack the detail needed to answer the question.",
    ),
)


def install_default_skills(apps, schema_editor):
    chat_skill = apps.get_model("django_daisy_mcp", "ChatSkill")
    alias = schema_editor.connection.alias
    for name, description, instructions in DEFAULT_SKILLS:
        chat_skill.objects.using(alias).get_or_create(
            name=name, defaults={"description": description, "instructions": instructions},
        )


class Migration(migrations.Migration):
    dependencies = [("django_daisy_mcp", "0001_initial")]

    operations = [
        # Keep installed rows on rollback because operators may have edited them.
        migrations.RunPython(
            install_default_skills,
            migrations.RunPython.noop,
            hints={"model_name": "chatskill"},
        ),
    ]
