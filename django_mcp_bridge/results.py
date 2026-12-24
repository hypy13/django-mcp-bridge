"""JSON result cards shared by chat and the saved-query endpoints."""
import json
import math
from uuid import UUID

from .tools import ToolError

DIRECT_RESULT_FENCE = "```daisy-result\n"
PAGINATED_RESULTS = {"admin_list_records", "admin_list_related_records"}
BUILTIN_RESULTS = {"admin_aggregate", *PAGINATED_RESULTS}
CHART_VIEWS = ("bar", "line", "donut", "table")


def result_card(name, arguments, result, *, default_view="bar"):
    if name == "admin_aggregate":
        card = {key: result[key] for key in ("title", "columns", "rows", "note", "truncated") if key in result}
        if result["labels"]:
            card["chart"] = {"labels": result["labels"], "values": result["values"], "default_view": default_view}
        return card
    if name not in PAGINATED_RESULTS:
        if not isinstance(result, dict):
            return result
        return {key: value for key, value in result.items() if key in {"title", "columns", "rows", "note", "chart"}}

    records = result["records"]
    fields = arguments.get("fields")
    if fields is None:
        fields = list(dict.fromkeys(key for record in records for key in record["fields"]))[:20]
    if fields:
        rows = [[_cell(record["fields"].get(key)) for key in fields] for record in records]
    else:
        rows = [[record["id"]] for record in records]
    return {
        "title": result.get("model", arguments["model"]),
        "columns": fields or ["ID"],
        "rows": rows,
        "note": result.get("note") or ("" if rows else "No visible records on this page."),
        "truncated": result.get("truncated", False),
        "offset": arguments.get("offset", 0),
        "next_offset": result["next_offset"],
    }


def _cell(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return value


def direct_reply(result):
    if not isinstance(result, dict):
        raise ToolError("tool_failed", "The query returned an invalid result.")
    title, note = result.get("title"), result.get("note", "")
    columns, rows, chart = (result.get(key) for key in ("columns", "rows", "chart"))
    has_table = columns is not None or rows is not None
    if (
        not isinstance(title, str) or not isinstance(note, str)
        or (not has_table and chart is None)
        or (has_table and not _valid_table(columns, rows))
        or (chart is not None and not _valid_chart(chart))
    ):
        raise ToolError("tool_failed", "The query returned an invalid table or chart.")
    card = {"title": title, "note": note}
    if has_table:
        card.update(columns=columns, rows=rows)
    if chart is not None:
        card["chart"] = {
            "labels": chart["labels"], "values": chart["values"], "default_view": chart.get("default_view", "bar"),
        }
    for key in ("offset", "next_offset"):
        value = result.get(key)
        if key in result and (value is None or type(value) is int and 0 <= value <= 10000):
            card[key] = value
    if "query_id" in result:
        card["query_id"] = str(UUID(result["query_id"]))
    return DIRECT_RESULT_FENCE + json.dumps(card, ensure_ascii=True, allow_nan=False) + "\n```"


def _valid_table(columns, rows):
    return (
        isinstance(columns, list) and 1 <= len(columns) <= 20
        and all(isinstance(column, str) for column in columns)
        and isinstance(rows, list) and len(rows) <= 100
        and all(
            isinstance(row, list) and len(row) == len(columns)
            and all(type(cell) in (str, int, float, bool, type(None)) for cell in row)
            for row in rows
        )
    )


def _valid_chart(chart):
    if not isinstance(chart, dict):
        return False
    labels, values = chart.get("labels"), chart.get("values")
    return (
        chart.get("default_view", "bar") in CHART_VIEWS
        and isinstance(labels, list) and isinstance(values, list)
        and 1 <= len(labels) == len(values) <= 50
        and all(isinstance(label, str) for label in labels)
        and all(type(value) in (int, float) and math.isfinite(value) for value in values)
    )
