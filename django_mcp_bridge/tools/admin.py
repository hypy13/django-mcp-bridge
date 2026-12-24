"""Permission-aware model discovery and reads using the registered ModelAdmin."""
from contextlib import contextmanager
import math

from django import forms
from django.contrib.admin import options as admin_options
from django.contrib.admin import SimpleListFilter
from django.contrib.admin.exceptions import DisallowedModelAdminLookup
from django.contrib.admin.utils import flatten_fieldsets, lookup_field, quote
from django.contrib.admin.views.main import IncorrectLookupParameters
from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.db import models, router
from django.db.models.functions import TruncDay, TruncMonth, TruncWeek, TruncYear
from django.http import QueryDict
from django.urls import NoReverseMatch, reverse
from django.utils.html import strip_tags
from django.utils.safestring import SafeData

from .api import AdminTool, ToolError, object_schema

MODEL = {"type": "string", "maxLength": 200, "description": "Label from admin_list_models, for example auth.group."}
PK = {"type": "string", "maxLength": 512, "description": "Record ID as returned by a list, for example 42 as a string."}
SEARCH = {"type": "string", "maxLength": 200, "minLength": 1}
FILTERS = {"type": "object", "description": "String values keyed by filter parameters from admin_describe_model.", "maxProperties": 20, "additionalProperties": {"type": "string", "maxLength": 500}}
FIELD = {"type": "string", "minLength": 1, "maxLength": 200}
METRICS = {"count": models.Count, "sum": models.Sum, "avg": models.Avg, "min": models.Min, "max": models.Max}
DATE_BUCKETS = {"year": TruncYear, "month": TruncMonth, "week": TruncWeek, "day": TruncDay}
AGGREGATE_ORDERS = ("value_desc", "value_asc", "label_asc", "label_desc")
LOCATION = {"type": "string", "enum": ["change_list", "change_form"]}
FIELDS = {"type": "array", "description": "Concrete names from admin_describe_model.fields, for example [\"name\"].", "items": FIELD, "minItems": 1, "maxItems": 20, "uniqueItems": True}
SORT = {
    "type": "array", "items": FIELD, "minItems": 1, "maxItems": 5, "uniqueItems": True,
    "description": (
        "Use names from admin_describe_model.sort_fields for the model being listed. "
        "Prefix a name with - for descending order. Omit for the admin's default ordering."
    ),
}
IDS = {"type": "array", "items": PK, "minItems": 1, "maxItems": 50, "uniqueItems": True}


def allowed(_context):
    return True


def hidden_field(context, admin, name):
    normalized = name.lower()
    sensitive = ("password", "secret", "token", "credential", "api_key", "private_key", "session_key")
    return (
        any(fragment in normalized for fragment in sensitive)
        or context.excludes_field(admin.opts.label_lower, name)
    )


def admin_url(admin, operation, pk=None):
    try:
        return reverse(
            "%s:%s_%s_%s" % (admin.admin_site.name, admin.opts.app_label, admin.opts.model_name, operation),
            args=[quote(pk)] if pk is not None else None,
            current_app=admin.admin_site.name,
        )
    except NoReverseMatch:
        return None


def registered(context):
    for model, admin in context.site._registry.items():
        if not context.allows_model(model._meta.label_lower):
            continue
        request = context.request
        can_write = "write" in context.scopes and context.allows_write_model(model._meta.label_lower)
        if admin.has_module_permission(request) and (
            admin.has_view_or_change_permission(request)
            or (can_write and (admin.has_add_permission(request) or admin.has_delete_permission(request)))
        ):
            yield admin


def get_admin(context, label):
    for admin in registered(context):
        if admin.opts.label_lower == label:
            return admin
    raise ToolError("not_found", "Model is unavailable.")


def get_record(context, admin, pk, permission, lock=False):
    queryset = admin.get_queryset(context.request)
    if lock:
        queryset = queryset.using(router.db_for_write(admin.model))
    try:
        record = queryset.get(pk=pk)
    except (admin.model.DoesNotExist, ValidationError, ValueError, TypeError, OverflowError):
        raise ToolError("not_found", "Record is unavailable.") from None
    if str(record.pk) != pk or not permission(context.request, record):
        raise ToolError("not_found", "Record is unavailable.")
    if lock:
        # Lock by primary key using a join-free queryset. An admin queryset may
        # include nullable joins, which PostgreSQL cannot lock with FOR UPDATE.
        try:
            admin.model._base_manager.using(queryset.db).select_for_update().get(pk=record.pk)
            record = queryset.get(pk=record.pk)
        except admin.model.DoesNotExist:
            raise ToolError("not_found", "Record is unavailable.") from None
        if not permission(context.request, record):
            raise ToolError("not_found", "Record is unavailable.")
    return record


def list_models(context, _arguments):
    return {"models": [{
        "model": admin.opts.label_lower,
        "label": str(admin.opts.verbose_name_plural),
        "url": admin_url(admin, "changelist"),
    } for admin in registered(context)]}


def _value(value, depth=0):
    if depth >= 4:
        return None
    if isinstance(value, str):
        return value[:2000]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, dict):
        return {
            str(key)[:200]: _value(item, depth + 1)
            for key, item in list(value.items())[:30]
            if not any(term in str(key).lower() for term in ("password", "secret", "token", "credential", "api_key", "private_key"))
        }
    if isinstance(value, (list, tuple)):
        return [_value(item, depth + 1) for item in value[:30]]
    return str(value)[:2000]


def serialize_record(context, admin, record, detail=False, *, fields=None):
    names = fields
    if names is None:
        names = (
            flatten_fieldsets(admin.get_fieldsets(context.request, record))
            if detail else admin.get_list_display(context.request)
        )
    values = {}
    for name in names:
        if not isinstance(name, str) or hidden_field(context, admin, name):
            continue
        try:
            model_field = admin.opts.get_field(name)
        except FieldDoesNotExist:
            if name == "__str__":
                # A custom representation may compose excluded values.
                if not any(hidden_field(context, admin, f.name) for f in admin.opts.concrete_fields):
                    values[name] = _value(str(record))
                continue
            if "__" in name or name == "action_checkbox":
                continue
            if not callable(getattr(admin, name, None)):
                continue
            try:
                _, _, value = lookup_field(name, record, admin)
            except (AttributeError, FieldDoesNotExist):
                continue
            values[name] = _value(strip_tags(value) if isinstance(value, SafeData) else value)
            continue
        if model_field.many_to_many:
            related = context.site._registry.get(model_field.related_model)
            if detail and related and context.allows_model(related.opts.label_lower) and related.has_view_or_change_permission(context.request):
                members = getattr(record, name).all().order_by("pk")
                matches = related.get_queryset(context.request).filter(pk__in=members.values("pk"))
                values[name] = [
                    str(obj.pk) for obj in matches[:50] if related.has_view_or_change_permission(context.request, obj)
                ]
            continue
        if not model_field.concrete:
            continue
        if hidden_field(context, admin, model_field.name) or hidden_field(context, admin, model_field.attname):
            continue
        value = getattr(record, model_field.attname)
        if isinstance(model_field, models.FileField):
            values[name] = {"attached": bool(value)}
        elif model_field.is_relation:
            if value is None:
                values[name] = None
                continue
            related = context.site._registry.get(model_field.related_model)
            if related and context.allows_model(related.opts.label_lower) and related.has_view_or_change_permission(context.request):
                try:
                    target = related.get_queryset(context.request).get(**{model_field.target_field.name: value})
                except related.model.DoesNotExist:
                    continue
                target_field = model_field.target_field
                if (
                    not hidden_field(context, related, target_field.name)
                    and not hidden_field(context, related, target_field.attname)
                    and related.has_view_or_change_permission(context.request, target)
                ):
                    values[name] = str(value)
        else:
            values[name] = _value(value)
    return {"id": str(record.pk), "fields": values, "url": admin_url(admin, "change", record.pk)}


def _view_admin(context, label):
    admin = get_admin(context, label)
    if not admin.has_view_or_change_permission(context.request):
        raise ToolError("not_found", "Model is unavailable.")
    return admin


def get_one(context, arguments):
    admin = _view_admin(context, arguments["model"])
    record = get_record(context, admin, arguments["id"], admin.has_view_or_change_permission)
    from .writes import read_inlines

    return {
        "record": serialize_record(context, admin, record, detail=True),
        "inlines": read_inlines(context, admin, record),
    }


def _changelist(admin, request):
    try:
        return admin.get_changelist_instance(request)
    except (IncorrectLookupParameters, DisallowedModelAdminLookup, ValueError):
        raise ToolError("invalid_input", "Invalid admin search, filter, or ordering.") from None


def _visible_lookup(context, admin, name):
    parts = name.split("__")
    for part in parts:
        if hidden_field(context, admin, part):
            return False
        try:
            field = admin.opts.pk if part == "pk" else admin.opts.get_field(part)
        except FieldDoesNotExist:
            return True  # Custom filter parameter or field lookup.
        if hidden_field(context, admin, field.name) or hidden_field(context, admin, getattr(field, "attname", field.name)):
            return False
        if not field.is_relation:
            return True  # Remaining components are lookups on this permitted scalar field.
        if field.related_model is None:
            return False
        try:
            admin = _view_admin(context, field.related_model._meta.label_lower)
        except ToolError:
            return False
        target = getattr(field, "target_field", None)
        if target is not None and (
            hidden_field(context, admin, target.name) or hidden_field(context, admin, target.attname)
        ):
            return False
    return True


def _filters(context, admin, changelist):
    result = []
    for spec in changelist.filter_specs:
        parameters = [
            parameter for parameter in spec.expected_parameters()
            if _visible_lookup(context, admin, parameter)
        ]
        if parameters:
            item = {"title": str(spec.title), "parameters": parameters}
            field = getattr(spec, "field", None)
            if isinstance(spec, SimpleListFilter) and len(spec.lookup_choices) <= 50:
                item["choices"] = [{"value": str(value), "label": str(label)} for value, label in spec.lookup_choices]
            elif field is not None and not field.is_relation and field.choices and len(field.flatchoices) <= 50:
                item["choices"] = [{"value": str(value), "label": str(label)} for value, label in field.flatchoices]
            result.append(item)
    for depth in ("year", "month", "day"):
        name = changelist.date_hierarchy
        if name and _visible_lookup(context, admin, name):
            result.append({"title": str(name), "parameters": [name + "__" + depth]})
    return result


def _ordering(context, admin, changelist):
    result = {}
    for index, name in enumerate(changelist.list_display):
        if not isinstance(name, str) or name == "action_checkbox":
            continue
        if changelist.sortable_by is not None and name not in changelist.sortable_by:
            continue
        order_field = changelist.get_ordering_field(name)
        if isinstance(order_field, str) and _visible_lookup(context, admin, order_field.lstrip("-")):
            result[str(index)] = name
    return result


def _search_enabled(context, admin):
    fields = admin.get_search_fields(context.request)
    return bool(fields) and all(
        _visible_lookup(context, admin, name.lstrip("^=@")) for name in fields
    )


@contextmanager
def _filtered_changelist(context, admin, arguments):
    request = context.request
    original_query = request.GET
    try:
        request.GET = QueryDict()
        filters = arguments.get("filters", {})
        base = _changelist(admin, request) if filters or "ordering" in arguments or "sort" in arguments else None
        query = QueryDict(mutable=True)
        if "search" in arguments:
            if not _search_enabled(context, admin):
                raise ToolError("invalid_input", "Search is unavailable for this model.")
            query["q"] = arguments["search"]
        if "sort" in arguments:
            if "ordering" in arguments:
                raise ToolError("invalid_input", "Use one ordering format.")
            positions = {name: index for index, name in _ordering(context, admin, base).items()}
            order = []
            for name in arguments["sort"]:
                index = positions.get(name.removeprefix("-"))
                if index is None:
                    raise ToolError(
                        "invalid_input", "Ordering field is unavailable.",
                        details={"sort_fields": list(positions)},
                    )
                order.append(("-" if name.startswith("-") else "") + index)
            query["o"] = ".".join(order)
        if "ordering" in arguments:
            ordering = _ordering(context, admin, base)
            if any(index.lstrip("-") not in ordering for index in arguments["ordering"].split(".")):
                raise ToolError(
                    "invalid_input", "Ordering field is unavailable.",
                    details={"ordering": ordering, "sort_fields": list(ordering.values())},
                )
            query["o"] = arguments["ordering"]
        if filters:
            parameters = {parameter for spec in _filters(context, admin, base) for parameter in spec["parameters"]}
            for name, value in filters.items():
                if name not in parameters:
                    raise ToolError("invalid_input", "Filter is unavailable.")
                query[name] = value
        request.GET = query
        yield _changelist(admin, request)
    finally:
        request.GET = original_query


def list_records(context, arguments):
    admin = _view_admin(context, arguments["model"])
    return _list_records(context, admin, arguments)


def _list_records(context, admin, arguments, relation=None):
    request = context.request
    fields = arguments.get("fields")
    if fields is not None:
        for name in fields:
            _query_field(context, admin, name)
    with _filtered_changelist(context, admin, arguments) as changelist:
        queryset = changelist.queryset
        if relation is not None:
            if relation.db != queryset.db:
                raise ToolError("unsupported_query", "Related records across databases are unavailable.")
            queryset = queryset.filter(pk__in=relation)
        offset = arguments.get("offset", 0)
        limit = arguments.get("limit", 20)
        records = []
        scanned = 0
        # The offset tracks candidates so denied rows never stall pagination.
        scan_limit = limit * 5
        for record in queryset[offset:offset + scan_limit]:
            scanned += 1
            if admin.has_view_or_change_permission(request, record):
                records.append(serialize_record(context, admin, record, fields=fields))
            if len(records) == limit:
                break
        next_offset = offset + scanned
        has_more = queryset[next_offset:next_offset + 1].exists()
        truncated = has_more and next_offset > 10000
        result = {"records": records, "next_offset": next_offset if has_more and not truncated else None,
                  "truncated": truncated}
        if truncated:
            result.update(reason="pagination_limit", note="The pagination limit was reached. Narrow the query using filters.")
        return result


def get_many(context, arguments):
    admin = _view_admin(context, arguments["model"])
    fields = arguments.get("fields")
    for name in fields or ():
        _query_field(context, admin, name)
    records = []
    unavailable = []
    for pk in arguments["ids"]:
        try:
            record = get_record(context, admin, pk, admin.has_view_or_change_permission)
        except ToolError as error:
            if error.code != "not_found":
                raise
            unavailable.append(pk)
        else:
            records.append(serialize_record(context, admin, record, fields=fields))
    return {"model": admin.opts.label_lower, "records": records, "unavailable_ids": unavailable}


def _relationships(context, admin):
    getter = getattr(admin, "get_agent_relationships", None)
    names = getter(context.request) if getter else getattr(admin, "agent_relationships", ())
    for name in names:
        try:
            field = admin.opts.get_field(name)
        except FieldDoesNotExist:
            continue
        if not field.is_relation or not field.related_model or not _visible_lookup(context, admin, name):
            continue
        try:
            target = _view_admin(context, field.related_model._meta.label_lower)
        except ToolError:
            continue
        reverse_field = getattr(field, "field", None) if field.auto_created else None
        if reverse_field and (
            hidden_field(context, target, reverse_field.name)
            or hidden_field(context, target, getattr(reverse_field, "attname", reverse_field.name))
        ):
            continue
        if hidden_field(context, target, target.opts.pk.name):
            continue
        yield name, target


def list_related(context, arguments):
    admin = _view_admin(context, arguments["model"])
    record = get_record(context, admin, arguments["id"], admin.has_view_or_change_permission)
    name = arguments["relationship"]
    related = dict(_relationships(context, admin)).get(name)
    if related is None:
        raise ToolError("not_found", "Relationship is unavailable.")
    # The source is permission-checked above, and the target is scoped by its
    # own changelist and per-object permissions below.
    relation = (
        admin.get_queryset(context.request).filter(pk=record.pk).order_by().values(f"{name}__pk")
    )
    return {"model": related.opts.label_lower, **_list_records(context, related, arguments, relation)}


def _query_field(context, admin, name):
    try:
        field = admin.opts.get_field(name)
    except FieldDoesNotExist:
        raise ToolError("invalid_input", "Field is unavailable.") from None
    if not field.concrete or hidden_field(context, admin, field.name) or hidden_field(context, admin, field.attname):
        raise ToolError("invalid_input", "Field is unavailable.")
    if field.is_relation and not _visible_lookup(context, admin, name):
        raise ToolError("invalid_input", "Field is unavailable.")
    return field


def _check_aggregate_permissions(admin):
    hooks = ("has_view_or_change_permission", "has_view_permission", "has_change_permission")
    if any(
        getattr(getattr(admin, hook), "__func__", None) is not getattr(admin_options.ModelAdmin, hook)
        for hook in hooks
    ):
        raise ToolError("unsupported_query", "Aggregation is unavailable for this model's custom object permissions.")


def _aggregation_queryset(admin, queryset):
    query = queryset.query
    joins = (getattr(alias, "join_field", None) for alias in query.alias_map.values())
    duplicates = any(
        getattr(field, "one_to_many", False) or getattr(field, "many_to_many", False)
        for field in joins
    )
    if not query.distinct and not duplicates:
        return queryset.order_by()
    # A filter or search crossing a multi-valued relation can repeat records.
    subset = queryset if query.distinct_fields else queryset.order_by()
    return admin.model._base_manager.using(queryset.db).filter(pk__in=subset.values("pk"))


def _related_label_field(context, related, target):
    for name in ("name", "title", "label", "username", "order_number", "first_name", "last_name"):
        if any(candidate.name == name and isinstance(candidate, models.CharField) for candidate in related.opts.concrete_fields):
            if _visible_lookup(context, related, name):
                return name
    return target.name


def _group_labels(context, related, field, keys, database, granularity):
    if related is None:
        choices = dict(field.flatchoices)
        return [
            "(None)" if key is None else (
                key.date().isoformat() if granularity and hasattr(key, "date") else str(choices.get(key, key))[:2000]
            )
            for key in keys
        ]
    target = field.target_field
    label_field = _related_label_field(context, related, target)
    labels = dict(
        related.get_queryset(context.request).using(database)
        .filter(**{f"{target.name}__in": [key for key in keys if key is not None]})
        .values_list(target.name, label_field)
    )
    display_labels = []
    for key in keys:
        if key is None:
            display_labels.append("(None)")
        elif key in labels:
            display_labels.append(str(labels[key] or key)[:2000])
        else:
            display_labels.append("(Unavailable)")
    return display_labels


def _metric_expression(context, admin, specification):
    metric = specification["metric"]
    field_name = specification.get("field")
    if metric == "count":
        if field_name:
            _query_field(context, admin, field_name)
        return ("count", models.Count("pk"))
    field = _query_field(context, admin, field_name or "")
    numeric_field = field.output_field if getattr(field, "generated", False) else field
    if not isinstance(numeric_field, (models.IntegerField, models.FloatField, models.DecimalField)):
        raise ToolError("invalid_input", "This metric requires a numeric field.")
    return (f"{metric}_{field.name}", METRICS[metric](field.name))


def aggregate_records(context, arguments):
    admin = _view_admin(context, arguments["model"])
    _check_aggregate_permissions(admin)
    metric = arguments.get("metric", "count")
    specifications = arguments.get("metrics")
    if specifications is not None and ("metric" in arguments or "field" in arguments):
        raise ToolError("invalid_input", "Use one metric format.")
    if specifications is None:
        specifications = [{"metric": metric, "field": arguments.get("field")}]
    metrics = [_metric_expression(context, admin, item) for item in specifications]
    names = [name for name, _ in metrics]
    if len(set(names)) != len(names):
        raise ToolError("invalid_input", "Metrics must be distinct.")

    group_by = arguments.get("group_by")
    group = related = granularity = None
    if group_by:
        name, separator, granularity = group_by.partition("__")
        group = _query_field(context, admin, name)
        group_type = group.output_field if getattr(group, "generated", False) else group
        if separator and (granularity not in DATE_BUCKETS or not isinstance(group_type, models.DateField)):
            raise ToolError("invalid_input", "Use a date field with year, month, week, or day.")
        if isinstance(group_type, (models.JSONField, models.BinaryField, models.FileField)):
            raise ToolError("invalid_input", "Field cannot be grouped.")
        if group.is_relation:
            related = _view_admin(context, group.related_model._meta.label_lower)
            _check_aggregate_permissions(related)
            _query_field(context, related, group.target_field.name)

    limit = arguments.get("limit", 24)
    with _filtered_changelist(context, admin, arguments) as changelist:
        queryset = changelist.queryset
        scoped = _aggregation_queryset(admin, queryset)
        if related is not None:
            visible = related.get_queryset(context.request)
            if visible.db != queryset.db:
                raise ToolError("unsupported_query", "Grouping across databases is unavailable.")
            scoped = scoped.filter(
                models.Q(**{f"{group.attname}__in": visible.order_by().values(group.target_field.name)})
                | models.Q(**{f"{group.attname}__isnull": True})
            )
        reserved = set(scoped.query.annotations)
        reserved.update(name for field in admin.opts.get_fields() for name in (field.name, getattr(field, "attname", "")))
        aggregates = {}
        for index, (_, expression) in enumerate(metrics):
            alias = f"daisy_metric_{index}"
            while alias in reserved:
                alias += "_"
            aggregates[alias] = expression
        value_alias = next(iter(aggregates))
        label_alias = "daisy_group"
        while label_alias in reserved:
            label_alias += "_"
        if group is None:
            totals = scoped.aggregate(**aggregates)
            pairs = [("Overall", *(totals[alias] for alias in aggregates))]
        else:
            grouping = DATE_BUCKETS[granularity](group.name) if granularity else models.F(group.attname)
            order = arguments.get("order_by", "label_asc" if granularity else "value_desc")
            sort, direction = order.split("_")
            sort_expression = models.F(value_alias if sort == "value" else label_alias)
            if sort == "label" and related is not None:
                target = group.target_field
                label_field = _related_label_field(context, related, target)
                if label_field != target.name:
                    label_expression = models.Subquery(
                        visible.filter(**{target.name: models.OuterRef(label_alias)}).order_by()
                        .values(label_field)[:1]
                    )
                    sort_expression = models.functions.Coalesce(
                        models.functions.NullIf(label_expression, models.Value("")),
                        models.functions.Cast(label_alias, models.CharField()),
                        output_field=models.CharField(),
                    )
            elif sort == "label" and group.choices:
                sort_expression = models.Case(
                    *(models.When(**{label_alias: key}, then=models.Value(str(label))) for key, label in group.flatchoices),
                    default=models.functions.Cast(label_alias, models.CharField()), output_field=models.CharField(),
                )
            ordering = sort_expression.desc(nulls_last=True) if direction == "desc" else sort_expression.asc(nulls_last=True)
            pairs = list(
                scoped.annotate(**{label_alias: grouping}).values(label_alias)
                .annotate(**aggregates).order_by(ordering, label_alias)
                .values_list(label_alias, *aggregates)[:limit + 1]
            )
        truncated = len(pairs) > limit
        pairs = pairs[:limit]
        labels = (
            _group_labels(context, related, group, [row[0] for row in pairs], queryset.db, granularity)
            if group is not None else ["Overall"]
        )
    rows = [[label, *(_aggregate_number(value) for value in row[1:])] for label, row in zip(labels, pairs)]
    columns = names if "metrics" in arguments else [metric]
    metric = specifications[0]["metric"]
    chart_rows = [row for row in rows if row[1] is not None]
    return {
        "title": f"{admin.opts.verbose_name_plural}: {', '.join(columns)}",
        "model": admin.opts.label_lower, "metric": metric, "group_by": group_by,
        "columns": [group_by or "Scope", *columns], "rows": rows,
        "labels": [row[0] for row in chart_rows], "values": [row[1] for row in chart_rows],
        "truncated": truncated, "note": f"Showing the first {limit} groups." if truncated else "",
    }


def _aggregate_number(value):
    if value is None or isinstance(value, int):
        return value
    number = float(value)
    if not math.isfinite(number):
        raise ToolError("unsupported_query", "The aggregate is outside the supported numeric range.")
    return number


def search_models(context, arguments):
    term = arguments["search"]
    results = []
    for admin in registered(context):
        if not admin.has_view_or_change_permission(context.request) or not _search_enabled(context, admin):
            continue
        queryset = admin.get_queryset(context.request)
        queryset, duplicates = admin.get_search_results(context.request, queryset, term)
        if duplicates:
            queryset = queryset.distinct()
        for record in queryset[:25]:
            if admin.has_view_or_change_permission(context.request, record):
                results.append({"model": admin.opts.label_lower, **serialize_record(context, admin, record)})
            if len(results) == 30:
                return {"records": results}
    return {"records": results}


def record_history(context, arguments):
    from django.contrib.admin.models import LogEntry
    from django.contrib.contenttypes.models import ContentType

    admin = _view_admin(context, arguments["model"])
    record = get_record(context, admin, arguments["id"], admin.has_view_or_change_permission)
    content_type = ContentType.objects.get_for_model(admin.model, for_concrete_model=False)
    entries = LogEntry.objects.filter(content_type=content_type, object_id=str(record.pk)).order_by("-action_time", "-pk")
    offset = arguments.get("offset", 0)
    rows = list(entries[offset:offset + 51])
    redact_changes = admin.opts.label_lower in context.allowed_fields or bool(
        context.excluded_fields.get(admin.opts.label_lower)
    )
    return {
        "history": [{"at": entry.action_time.isoformat(), "action": entry.action_flag,
                     "changes": None if redact_changes else _value(entry.get_change_message())} for entry in rows[:50]],
        "next_offset": offset + 50 if len(rows) > 50 and offset + 50 <= 10000 else None,
        "truncated": len(rows) > 50 and offset + 50 > 10000,
        "url": admin_url(admin, "history", record.pk),
    }


def describe_model(context, arguments):
    from .writes import describe_forms

    admin = get_admin(context, arguments["model"])
    data = {
        "model": admin.opts.label_lower,
        "url": admin_url(admin, "changelist"),
        "search": _search_enabled(context, admin),
    }
    if admin.has_view_or_change_permission(context.request):
        changelist = _changelist(admin, context.request)
        data["filters"] = _filters(context, admin, changelist)
        data["ordering"] = _ordering(context, admin, changelist)
        data["sort_fields"] = list(data["ordering"].values())
        data["relationships"] = [
            {"name": name, "model": target.opts.label_lower, "label": str(target.opts.verbose_name_plural)}
            for name, target in _relationships(context, admin)
        ]
        data["fields"] = {
            field.name: field.get_internal_type()
            for field in admin.opts.concrete_fields
            if _visible_lookup(context, admin, field.name)
        }
        data["field_labels"] = {
            field.name: str(field.verbose_name)
            for field in admin.opts.concrete_fields if field.name in data["fields"]
        }
    if "write" in context.scopes and context.allows_write_model(admin.opts.label_lower):
        data["forms"] = describe_forms(context, admin, arguments.get("id"))
    return data


def related_choices(context, arguments):
    from .writes import _form_class, _inline_classes

    admin = _view_admin(context, arguments["model"])
    request = context.request
    obj = get_record(context, admin, arguments["id"], admin.has_view_or_change_permission) if "id" in arguments else None
    name = arguments["field"]
    field_owner = admin
    if "inline" in arguments:
        group = next(((cls, inline) for prefix, cls, inline in _inline_classes(admin, request, obj)
                      if prefix == arguments["inline"] and context.allows_model(inline.opts.label_lower)), None)
        if group is None:
            raise ToolError("not_found", "Inline is unavailable.")
        formset, field_owner = group
        field = formset.form.base_fields.get(name)
    else:
        field = _form_class(admin, request, obj, obj is not None).base_fields.get(name)
    if (
        not isinstance(field, forms.ModelChoiceField)
        or field.disabled or field.widget.is_hidden or hidden_field(context, field_owner, name)
    ):
        raise ToolError("not_found", "Related field is unavailable.")
    related = _view_admin(context, field.queryset.model._meta.label_lower)
    queryset = related.get_queryset(request)
    search = arguments.get("search")
    if search:
        if not _search_enabled(context, related):
            raise ToolError("invalid_input", "Search is unavailable for this model.")
        queryset, duplicates = related.get_search_results(request, queryset, search)
        if duplicates:
            queryset = queryset.distinct()
    queryset = queryset.filter(pk__in=field.queryset.order_by().values("pk"))
    offset = arguments.get("offset", 0)
    rows = list(queryset[offset:offset + 51])
    return {
        "choices": [{
            "id": str(obj.pk), "value": str(field.prepare_value(obj)),
            "label": _value(field.label_from_instance(obj)),
        } for obj in rows[:50] if related.has_view_or_change_permission(request, obj)],
        "next_offset": offset + 50 if len(rows) > 50 and offset + 50 <= 10000 else None,
        "truncated": len(rows) > 50 and offset + 50 > 10000,
    }


def action_key(admin, name):
    return "%s.%s" % (admin.opts.label_lower, name)


def action_enabled(context, admin, name):
    return action_key(admin, name) in context.enabled_actions


def available_actions(admin, request, location):
    locations = getattr(admin_options, "ActionLocation", None)
    if locations is None:
        return admin.get_actions(request) if location == "change_list" else {}
    action_location = locations[location.upper()]
    get_actions = getattr(admin, "_get_actions_with_action_location", None)
    if get_actions is not None:
        return get_actions(request, action_location=action_location)
    return admin.get_actions(request, action_location=action_location)


def list_actions(context, arguments):
    admin = _view_admin(context, arguments["model"])
    location = arguments.get("location", "change_list")
    allowed_operations = context.write_operations
    can_run = "write" in context.scopes and (allowed_operations is None or "admin_run_action" in allowed_operations)
    result = []
    for name, action in available_actions(admin, context.request, location).items():
        _, _, label = action
        if location == "change_list":
            label = getattr(action, "plural_description", label)
        result.append({
            "name": name, "label": str(label), "location": location,
            "enabled": can_run and context.allows_write_model(admin.opts.label_lower) and (
                (allowed_operations is None or "admin_delete_records" in allowed_operations)
                if name == "delete_selected" else action_enabled(context, admin, name)
            ),
            "url": admin_url(admin, "changelist"),
        })
    return {"actions": result}


def builtin_tools():
    from .writes import action_plan, bulk_plan, delete_plan, form_plan

    record_input = object_schema({"model": MODEL, "id": PK}, ("model", "id"))

    list_options = {
        "search": {"type": "string", "maxLength": 200},
        "filters": FILTERS, "fields": FIELDS, "sort": SORT,
        "ordering": {
            "type": "string", "pattern": r"^-?\d+(\.-?\d+)*$", "maxLength": 50,
            "description": "Admin column positions from admin_describe_model.ordering. Use sort for field names.",
        },
        "offset": {"type": "integer", "minimum": 0, "maximum": 10000},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
    }

    return (
        AdminTool("admin_list_models", "List accessible registered admin models.", object_schema({}), list_models, allowed),
        AdminTool("admin_describe_model", "Describe available filters, ordering, and forms.", object_schema({"model": MODEL, "id": PK}, ("model",)), describe_model, allowed),
        AdminTool("admin_list_records", "List or search records using Django admin filters. Follow next_offset until null. If truncated, narrow the query and report incomplete results.",
                  object_schema({"model": MODEL, **list_options}, ("model",)), list_records, allowed),
        AdminTool("admin_get_records", "Fetch up to 50 explicit record IDs, with optional selected fields.",
                  object_schema({"model": MODEL, "ids": IDS, "fields": FIELDS}, ("model", "ids")), get_many, allowed),
        AdminTool("admin_list_related_records", "Follow a relationship exposed by admin_describe_model. Filters and sorting apply to the related model.",
                  object_schema({"model": MODEL, "id": PK, "relationship": FIELD, **list_options},
                                ("model", "id", "relationship")), list_related, allowed),
        AdminTool("admin_aggregate", "Count, sum, average, find minimum or maximum across accessible records. Optionally group by a field or date bucket (for example date_joined__week).",
                  object_schema({
                      "model": MODEL, "group_by": FIELD, "field": FIELD,
                      "metric": {"type": "string", "enum": list(METRICS)},
                      "metrics": {"type": "array", "minItems": 1, "maxItems": 5, "items": object_schema({
                          "metric": {"type": "string", "enum": list(METRICS)}, "field": FIELD,
                      }, ("metric",))},
                      "filters": FILTERS, "search": SEARCH,
                      "order_by": {"type": "string", "enum": list(AGGREGATE_ORDERS)},
                      "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                  }, ("model",)), aggregate_records, allowed),
        AdminTool("admin_get_record", "Get a record and its readable admin fields.", record_input, get_one, allowed),
        AdminTool("admin_search", "Search across registered models with configured Django admin search.", object_schema({
            "search": SEARCH,
        }, ("search",)), search_models, allowed),
        AdminTool("admin_record_history", "Show Django admin change history for an accessible record.", object_schema({
            "model": MODEL, "id": PK, "offset": {"type": "integer", "minimum": 0, "maximum": 10000},
        }, ("model", "id")), record_history, allowed),
        AdminTool("admin_list_actions", "List available Django changelist or change form actions for a model.", object_schema({
            "model": MODEL, "location": LOCATION,
        }, ("model",)), list_actions, allowed),
        AdminTool("admin_related_choices", "List permitted choices for an admin relationship field.", object_schema({
            "model": MODEL, "id": PK, "field": FIELD, "inline": FIELD,
            "search": {"type": "string", "maxLength": 200},
            "offset": {"type": "integer", "minimum": 0, "maximum": 10000},
        }, ("model", "field")), related_choices, allowed),
        AdminTool("admin_save_record", "Add, edit, or save a copy. Submit Django widget values keyed by field name and explicit inline rows keyed by prefix.", object_schema({
            "model": MODEL, "id": PK, "save_as_new": {"type": "boolean"},
            "fields": {"type": "object", "maxProperties": 100},
            "inlines": {"type": "object", "maxProperties": 20, "additionalProperties": {
                "type": "array", "maxItems": 50, "items": object_schema({
                    "id": PK, "delete": {"type": "boolean"},
                    "fields": {"type": "object", "maxProperties": 100},
                }),
            }},
        }, ("model", "fields")), form_plan, allowed, writes=True),
        AdminTool("admin_bulk_edit", "Edit list_editable fields for explicit rows.", object_schema({
            "model": MODEL, "rows": {"type": "array", "minItems": 1, "maxItems": 50, "items": object_schema({
                "id": PK, "fields": {"type": "object", "maxProperties": 100},
            }, ("id", "fields"))},
        }, ("model", "rows")), bulk_plan, allowed, writes=True),
        AdminTool("admin_delete_records", "Delete one or more explicitly selected records.", object_schema({
            "model": MODEL, "ids": IDS,
        }, ("model", "ids")), delete_plan, allowed, writes=True),
        AdminTool("admin_run_action", "Run an enabled immediate Django admin action on explicit records.", object_schema({
            "model": MODEL, "action": {"type": "string", "maxLength": 100}, "ids": IDS,
            "location": LOCATION,
        }, ("model", "action", "ids")), action_plan, allowed, writes=True),
    )
