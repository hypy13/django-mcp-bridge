"""Wire contracts for stable MCP results. Dynamic model fields stay open."""
from copy import deepcopy


def envelope(**properties):
    return {"type": "object", "properties": properties, "required": list(properties)}


def array(items):
    return {"type": "array", "items": items}


STRING = {"type": "string"}
OPTIONAL_STRING = {"type": ["string", "null"]}
OBJECT = {"type": "object"}
BOOL = {"type": "boolean"}
NEXT = {"type": ["integer", "null"], "minimum": 0, "maximum": 10000}
RECORD = envelope(id=STRING, fields=OBJECT, url=OPTIONAL_STRING)
PAGE = envelope(records=array(RECORD), next_offset=NEXT, truncated=BOOL)
AGGREGATE = envelope(
    title=STRING, model=STRING, metric=STRING, columns=array(STRING), rows=array(array({})),
    truncated=BOOL, note=STRING, labels=array(STRING), values=array({"type": "number"}),
)
OUTPUTS = {
    "admin_list_models": envelope(models=array(envelope(model=STRING, label=STRING, url=OPTIONAL_STRING))),
    "admin_describe_model": {
        "type": "object", "required": ["model", "search", "url"],
        "properties": {"model": STRING, "search": BOOL, "url": OPTIONAL_STRING, "fields": OBJECT,
                       "sort_fields": array(STRING), "filters": array(OBJECT), "forms": OBJECT,
                       "relationships": array(OBJECT)},
    },
    "admin_get_record": envelope(record=RECORD, inlines=OBJECT),
    "admin_get_records": envelope(model=STRING, records=array(RECORD), unavailable_ids=array(STRING)),
    "admin_list_records": PAGE,
    "admin_list_related_records": envelope(model=STRING, **PAGE["properties"]),
    "admin_aggregate": AGGREGATE,
    "admin_search": envelope(records=array(RECORD)),
    "admin_record_history": envelope(history=array(OBJECT), next_offset=NEXT, truncated=BOOL, url=OPTIONAL_STRING),
    "admin_list_actions": envelope(actions=array(OBJECT)),
    "admin_related_choices": envelope(choices=array(OBJECT), next_offset=NEXT, truncated=BOOL),
    "admin_describe_write": envelope(name=STRING, description=STRING, input_schema=OBJECT),
    "admin_preview_change": envelope(preview_id=STRING, changes=OBJECT),
    "admin_operation_status": envelope(receipt_id=STRING, operation=STRING, status=STRING, changes=OBJECT),
    "admin_save_query": envelope(query_id=STRING, export_url=OPTIONAL_STRING, expires_at=STRING),
    "admin_run_saved_query": {"type": "object", "anyOf": [PAGE, AGGREGATE]},
}


def contract(descriptor):
    """Project handlers must opt in to hints. Unknown operations stay conservative."""
    name = descriptor["name"]
    if name in OUTPUTS:
        descriptor["output_schema"] = deepcopy(OUTPUTS[name])
    if name in OUTPUTS or name == "admin_commit_change":
        read = name not in {"admin_save_query", "admin_preview_change", "admin_commit_change"}
        descriptor["annotations"] = {
            "read_only_hint": read,
            "destructive_hint": name == "admin_commit_change",
            "idempotent_hint": read,
            "open_world_hint": name in {"admin_preview_change", "admin_commit_change", "admin_operation_status"},
        }
    return descriptor
