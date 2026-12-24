"""Compile structured tool inputs into Django admin forms and write plans."""
from contextlib import contextmanager
from datetime import date, datetime, time
import json

from django import forms
from django.contrib.admin.utils import NestedObjects, flatten_fieldsets
from django.db import models, router
from django.forms.formsets import DELETION_FIELD_NAME, ORDERING_FIELD_NAME, all_valid
from django.forms.utils import ErrorDict
from django.forms.widgets import MultiWidget
from django.http import HttpResponseRedirect, QueryDict
from django.template.response import SimpleTemplateResponse
from django.utils.datastructures import MultiValueDict

from .admin import action_enabled, admin_url, available_actions, get_admin, get_record, hidden_field
from .api import ToolError, WritePlan

MAX_ROWS = 50


def _serialize_state(obj):
    if obj is None or obj.pk is None or obj._state.adding:
        return None
    return [obj._meta.label_lower, str(obj.pk), [
        field.value_to_string(obj) for field in obj._meta.concrete_fields
    ]]


def _form_state(form):
    state = _serialize_state(form.instance)
    relations = {}
    for name, field in form.fields.items():
        if isinstance(field, forms.ModelMultipleChoiceField):
            relations[name] = sorted(str(value) for value in (field.prepare_value(form.initial.get(name, [])) or ()))
    return [state, relations]


def _field_schema(context, admin, fields):
    description = {}
    for name, field in fields.items():
        if field.widget.is_hidden or field.disabled:
            continue
        if context.excludes_field(admin.opts.label_lower, name):
            continue
        entry = {
            "label": str(field.label or name),
            "required": field.required,
            "kind": field.__class__.__name__,
            "sensitive": hidden_field(context, admin, name) or isinstance(field.widget, forms.PasswordInput),
        }
        if isinstance(field.widget, MultiWidget):
            entry["parts"] = len(field.widget.widgets)
        if isinstance(field, forms.FileField):
            entry["format"] = {"upload_id": "upload ID", "clear": "true to clear an optional file"}
        if isinstance(field, (forms.ModelChoiceField, forms.ModelMultipleChoiceField)):
            label = field.queryset.model._meta.label_lower
            if not context.allows_model(label):
                continue
            entry["related_model"] = label
        elif isinstance(field, forms.ChoiceField):
            entry["choices"] = [
                {"value": str(value), "label": str(label)}
                for value, label in list(field.choices)[:50]
                if not isinstance(label, (list, tuple))
            ]
        description[name] = entry
    return description


def _form_class(admin, request, obj, change):
    fields = flatten_fieldsets(admin.get_fieldsets(request, obj))
    return admin.get_form(request, obj, change=change, fields=fields)


def _inline_classes(admin, request, obj):
    prefixes = {}
    for formset_class, inline in admin.get_formsets_with_inlines(request, obj):
        prefix = formset_class.get_default_prefix()
        prefixes[prefix] = prefixes.get(prefix, 0) + 1
        if prefixes[prefix] != 1 or not prefix:
            prefix = "%s-%s" % (prefix, prefixes[prefix])
        yield prefix, formset_class, inline


def describe_forms(context, admin, pk):
    request = context.request
    obj = None
    if pk is not None:
        obj = get_record(context, admin, pk, admin.has_view_or_change_permission)
    can_save = admin.has_add_permission(request) if obj is None else admin.has_change_permission(request, obj)
    result = {
        "can_save": can_save,
        "can_save_as_new": bool(obj is not None and admin.save_as and admin.has_add_permission(request)),
        "can_delete": bool(obj is not None and admin.has_delete_permission(request, obj)),
        "bulk_editable": [name for name in admin.get_changelist_instance(request).list_editable
                          if not context.excludes_field(admin.opts.label_lower, name)]
        if admin.has_change_permission(request) else [],
        "fields": {},
        "inlines": {},
    }
    if not can_save:
        return result
    result["fields"] = _field_schema(context, admin, _form_class(admin, request, obj, obj is not None).base_fields)
    for prefix, formset, inline in _inline_classes(admin, request, obj):
        if not context.allows_write_model(inline.opts.label_lower):
            continue
        result["inlines"][prefix] = {
            "model": inline.opts.label_lower,
            "fields": _field_schema(context, inline, formset.form.base_fields),
            "can_add": inline.has_add_permission(request, obj),
            "can_change": inline.has_change_permission(request, obj),
            "can_delete": inline.can_delete and inline.has_delete_permission(request, obj),
        }
    return result


def read_inlines(context, admin, obj):
    from .admin import _value

    request = context.request
    result = {}
    for prefix, formset_class, inline in _inline_classes(admin, request, obj):
        if not context.allows_model(inline.opts.label_lower) or not inline.has_view_or_change_permission(request, obj):
            continue
        formset = formset_class(**admin.get_formset_kwargs(request, obj, inline, prefix))
        allowed_fields = [
            name for name in inline.get_fields(request, obj)
            if isinstance(name, str) and not hidden_field(context, inline, name)
        ]
        fields = {
            field.name: field for field in inline.opts.concrete_fields
            if field.name in allowed_fields and not field.is_relation and not isinstance(field, models.FileField)
        }
        records = []
        for child in formset.get_queryset()[:MAX_ROWS]:
            try:
                _check_inline_record(context, inline, child, "view")
            except ToolError:
                continue
            records.append({"id": str(child.pk), "fields": {
                name: _value(getattr(child, field.attname)) for name, field in fields.items()
            }})
        result[prefix] = records
    return result


@contextmanager
def _post(request, data, files):
    method, previous_data, previous_files = request.method, request.POST, request.FILES
    file_attr = "_files" if isinstance(getattr(type(request), "FILES", None), property) else "FILES"
    request.method = "POST"
    request.POST = data
    setattr(request, file_attr, files)
    try:
        yield
    finally:
        request.method = method
        request.POST = previous_data
        setattr(request, file_attr, previous_files)


def _field_names(field, name):
    if isinstance(field.widget, MultiWidget):
        suffixes = getattr(field.widget, "widgets_names", ["_%s" % i for i in range(len(field.widget.widgets))])
        return [name + suffix for suffix in suffixes]
    return [name]


def _scalar(value):
    if value is None:
        return ""
    if isinstance(value, (str, int, float, bool, date, datetime, time)) or hasattr(value, "as_tuple"):
        return str(value)
    raise ToolError("invalid_input", "Use Django widget values for form fields.")


def _restrict_choices(context, field):
    if not isinstance(field, (forms.ModelChoiceField, forms.ModelMultipleChoiceField)):
        return
    if not context.allows_model(field.queryset.model._meta.label_lower):
        field.queryset = field.queryset.none()
        return
    related = context.site._registry.get(field.queryset.model)
    if related is None:
        return
    field.queryset = field.queryset.filter(
        pk__in=related.get_queryset(context.request).order_by().values("pk")
    )


def _related_permissions(context, form):
    for name, field in form.fields.items():
        if name not in form.changed_data or not isinstance(field, (forms.ModelChoiceField, forms.ModelMultipleChoiceField)):
            continue
        related = context.site._registry.get(field.queryset.model)
        if related is None:
            continue
        chosen = form.cleaned_data.get(name)
        if chosen is None:
            continue
        choices = chosen if isinstance(field, forms.ModelMultipleChoiceField) else [chosen]
        for obj in choices:
            if not related.has_view_or_change_permission(context.request, obj):
                raise ToolError("invalid_input", "A selected related record is unavailable.")


def _payload(context, admin, form, values, data, files, copy=False, formset=False):
    internal = {DELETION_FIELD_NAME, ORDERING_FIELD_NAME} if formset else set()
    unknown = set(values) - (form.fields.keys() - internal)
    if unknown:
        raise ToolError("invalid_input", "Unknown or read-only form field.")
    for name, field in form.fields.items():
        if name in internal:
            continue
        if name in values and (
            field.disabled or field.widget.is_hidden
            or context.excludes_field(admin.opts.label_lower, name)
        ):
            raise ToolError("invalid_input", "Form field is unavailable.")
        supplied = name in values
        if not supplied:
            if field.widget.is_hidden or field.disabled:
                continue
            if copy and (
                hidden_field(context, admin, name)
                or isinstance(field.widget, forms.PasswordInput)
                or (isinstance(field, forms.ModelChoiceField)
                    and not context.allows_model(field.queryset.model._meta.label_lower))
            ):
                continue
        value = values[name] if supplied else form.initial.get(name, field.initial)
        if callable(value):
            value = value()
        html_name = form.add_prefix(name)
        if isinstance(field, forms.FileField):
            if not supplied:
                continue
            if value == {"clear": True} and not field.required:
                data[html_name + "-clear"] = "on"
            elif isinstance(value, dict) and set(value) == {"upload_id"} and context.open_upload:
                files[html_name] = context.open_upload(value["upload_id"])
            else:
                raise ToolError("invalid_input", "Supply an upload ID or clear an optional file.")
        elif isinstance(field.widget, MultiWidget):
            parts = value if supplied else field.widget.decompress(value)
            names = _field_names(field, html_name)
            if not isinstance(parts, (list, tuple)) or len(parts) != len(names):
                raise ToolError("invalid_input", "Supply a value for each part of the widget.")
            for part_name, part in zip(names, parts):
                data[part_name] = _scalar(part)
        elif isinstance(field, forms.JSONField):
            data[html_name] = json.dumps(value, ensure_ascii=False, allow_nan=False)
        elif isinstance(field, (forms.MultipleChoiceField, forms.ModelMultipleChoiceField)):
            selections = field.prepare_value(value)
            if selections is None:
                selections = []
            if not isinstance(selections, (list, tuple)):
                raise ToolError("invalid_input", "Multiple-choice fields require an array.")
            data.setlist(html_name, [_scalar(item) for item in selections])
        elif isinstance(field.widget, forms.CheckboxInput):
            if supplied and not isinstance(value, bool):
                raise ToolError("invalid_input", "Checkbox fields require a boolean.")
            data[html_name] = "true" if value else "false"
        else:
            value = field.prepare_value(value)
            if isinstance(value, (list, tuple)):
                data.setlist(html_name, [_scalar(item) for item in value])
            else:
                data[html_name] = _scalar(value)


def _errors(form):
    return {name: [error.code or "invalid" for error in errors] for name, errors in form.errors.as_data().items()}


def _validate_forms(context, parent, formsets):
    parent_valid = parent.is_valid()
    groups_valid = all_valid(formsets)
    if not parent_valid or not groups_valid:
        details = {"fields": _errors(parent)}
        for formset in formsets:
            if formset.total_error_count():
                details[formset.prefix] = {
                    "rows": [_errors(form) for form in formset.forms],
                    "group": [error.code or "invalid" for error in formset.non_form_errors().as_data()],
                }
        raise ToolError("validation_failed", "Django admin validation failed.", details)
    _related_permissions(context, parent)
    for formset in formsets:
        for form in formset.forms:
            if form.cleaned_data and not form.cleaned_data.get("DELETE"):
                _related_permissions(context, form)


def _check_inline_record(context, inline, obj, operation):
    registered_admin = context.site._registry.get(inline.model)
    if registered_admin is None:
        return
    permission = (
        registered_admin.has_view_or_change_permission if operation == "view"
        else getattr(registered_admin, "has_%s_permission" % operation)
    )
    if not (
        permission(context.request, obj)
        and registered_admin.get_queryset(context.request).filter(pk=obj.pk).exists()
    ):
        raise ToolError("not_found", "Inline record is unavailable.")


def _inline_formset(formset_class, kwargs, lock):
    init_kwargs = {key: value for key, value in kwargs.items() if key not in {"data", "files", "save_as_new"}}
    formset = formset_class(**init_kwargs)
    if lock:
        queryset = formset.get_queryset()
        keys = list(queryset.values_list("pk", flat=True)[:MAX_ROWS + 1])
        if len(keys) > MAX_ROWS:
            raise ToolError("limit_exceeded", "Too many inline records for a tool call.")
        list(queryset.model._base_manager.using(queryset.db).filter(pk__in=keys).order_by("pk").select_for_update())
        formset = formset_class(**init_kwargs)
    return formset


def _build_inlines(context, admin, parent, source, copy, entries, data, files, lock):
    request = context.request
    remaining = set(entries)
    formsets, state, summary = [], [], {}
    for prefix, formset_class, inline in _inline_classes(admin, request, parent if source is not None and not copy else None):
        rows = entries.get(prefix)
        remaining.discard(prefix)
        if not context.allows_write_model(inline.opts.label_lower):
            if rows:
                raise ToolError("invalid_input", "Inline is unavailable.")
            continue
        # Include the admin's normal inline formsets even when the caller sends no edits.
        kwargs = admin.get_formset_kwargs(request, parent, inline, prefix)
        if lock:
            kwargs["queryset"] = kwargs["queryset"].using(router.db_for_write(admin.model))
        queryset = kwargs["queryset"]
        unbound = _inline_formset(formset_class, kwargs, lock)
        count = unbound.initial_form_count()
        if count > MAX_ROWS:
            raise ToolError("limit_exceeded", "Too many inline records for a tool call.")
        if rows is not None and len(rows) > MAX_ROWS:
            raise ToolError("limit_exceeded", "Too many inline edits.")
        by_id, additions = {}, []
        for row in rows or ():
            pk = row.get("id")
            if pk is None:
                if row.get("delete") or not inline.has_add_permission(request, parent):
                    raise ToolError("forbidden", "Inline addition is unavailable.")
                additions.append(row)
            elif pk in by_id:
                raise ToolError("invalid_input", "Duplicate inline selection.")
            else:
                by_id[pk] = row
        source_forms = []
        if copy:
            source_kwargs = admin.get_formset_kwargs(request, source, inline, prefix)
            if lock:
                source_kwargs["queryset"] = source_kwargs["queryset"].using(queryset.db)
            source_formset = _inline_formset(formset_class, source_kwargs, lock)
            if source_formset.initial_form_count() > MAX_ROWS:
                raise ToolError("limit_exceeded", "Too many inline records for a tool call.")
            source_forms = source_formset.initial_forms
        state.append([prefix, [_form_state(form) for form in [*unbound.initial_forms, *source_forms]]])
        if source_forms and not inline.has_view_or_change_permission(request, source):
            raise ToolError("forbidden", "Inline source records are unavailable.")
        copies = []
        for original in source_forms:
            _check_inline_record(context, inline, original.instance, "view")
            row = by_id.pop(str(original.instance.pk), {})
            if not row.get("delete"):
                copies.append((original, row.get("fields", {})))
        if (copies or additions) and not inline.has_add_permission(request, parent):
            raise ToolError("forbidden", "Inline addition is unavailable.")
        if count + len(copies) + len(additions) > MAX_ROWS:
            raise ToolError("limit_exceeded", "Too many inline rows for a tool call.")
        data[prefix + "-TOTAL_FORMS"] = str(count + len(copies) + len(additions))
        data[prefix + "-INITIAL_FORMS"] = str(count)
        for form in unbound.initial_forms:
            row = by_id.pop(str(form.instance.pk), {})
            if row.get("delete"):
                _check_inline_record(context, inline, form.instance, "delete")
                if not inline.can_delete or not inline.has_delete_permission(request, parent):
                    raise ToolError("forbidden", "Inline deletion is unavailable.")
                data[form.add_prefix("DELETE")] = "on"
            if row.get("fields"):
                _check_inline_record(context, inline, form.instance, "change")
                if not inline.has_change_permission(request, parent):
                    raise ToolError("forbidden", "Inline editing is unavailable.")
            data[form.add_prefix(form.instance._meta.pk.name)] = str(form.instance.pk)
            _payload(context, inline, form, row.get("fields", {}), data, files, formset=True)
        if by_id:
            raise ToolError("not_found", "An inline record is unavailable.")
        new_forms = [(unbound.empty_form, row.get("fields", {})) for row in additions]
        for index, (form, values) in enumerate([*copies, *new_forms], count):
            form.prefix = "%s-%s" % (prefix, index)
            _payload(context, inline, form, values, data, files, copy=copy, formset=True)
        with _post(request, data, files):
            bound_kwargs = admin.get_formset_kwargs(request, parent, inline, prefix)
            bound = formset_class(**{**bound_kwargs, "queryset": queryset})
        for index, form in enumerate(bound.forms):
            if index < count and not inline.has_change_permission(request, parent) and form.add_prefix("DELETE") not in data:
                # Django bypasses validation of view-only inline rows.
                form._errors = ErrorDict()
                form.cleaned_data = form.initial
                form.__dict__["changed_data"] = []
                continue
            foreign_key = getattr(getattr(bound, "fk", None), "name", None)
            for name, field in form.fields.items():
                if name in form.changed_data and name not in {foreign_key, inline.opts.pk.name}:
                    _restrict_choices(context, field)
        formsets.append(bound)
        if rows:
            summary[prefix] = [{
                "id": row.get("id"), "delete": bool(row.get("delete")),
                "fields": sorted(row.get("fields", {})),
            } for row in rows]
        elif copies:
            summary[prefix] = [{"id": str(form.instance.pk), "copy": True} for form, _ in copies]
    if remaining:
        raise ToolError("invalid_input", "Unknown inline prefix.")
    return formsets, state, summary


def _review_row(context, admin, form, pk):
    """Only explicitly approved scalar model fields belong in the private review."""
    allowed = context.review_fields.get(admin.opts.label_lower, ())
    changes = {}
    for field in admin.opts.concrete_fields:
        name = field.name
        if (name not in allowed or name not in form.changed_data or field.is_relation
                or hidden_field(context, admin, name) or isinstance(field, (models.FileField, models.JSONField))
                or isinstance(form.fields[name].widget, forms.PasswordInput)):
            continue
        before = form.initial.get(name) if pk is not None else None
        after = form.cleaned_data.get(name)
        if any(isinstance(value, (list, dict, tuple, bytes)) for value in (before, after)):
            continue
        changes[name] = {"before": before, "after": after}
    return {"id": pk, "changes": changes}


def form_plan(context, arguments, lock=False):
    admin = get_admin(context, arguments["model"])
    request = context.request
    pk = arguments.get("id")
    copy = arguments.get("save_as_new", False)
    if copy and (pk is None or not admin.save_as):
        raise ToolError("invalid_input", "Save as new is unavailable.")
    source = None
    if pk is not None:
        permission = admin.has_view_or_change_permission if copy else admin.has_change_permission
        source = get_record(context, admin, pk, permission, lock)
    change = source is not None and not copy
    if not change and not admin.has_add_permission(request):
        raise ToolError("forbidden", "Addition is unavailable.")
    data, files = QueryDict(mutable=True), MultiValueDict()
    form_class = _form_class(admin, request, source if change else None, change)
    unbound = form_class(instance=source)
    state = _form_state(unbound)
    _payload(context, admin, unbound, arguments["fields"], data, files, copy=copy)
    with _post(request, data, files):
        parent = form_class(data, files, instance=source if change else None)
    for name, field in parent.fields.items():
        if name in parent.changed_data:
            _restrict_choices(context, field)
    formsets, inline_state, inline_summary = _build_inlines(
        context, admin, parent.instance, source, copy, arguments.get("inlines", {}), data, files, lock,
    )
    with _post(request, data, files):
        _validate_forms(context, parent, formsets)

    def save():
        if copy:
            data["_saveasnew"] = "1"
        with _post(request, data, files):
            obj = admin.save_form(request, parent, change=change)
            admin.save_model(request, obj, parent, change=change)
            admin.save_related(request, parent, formsets, change=change)
            message = admin.construct_change_message(request, parent, formsets, not change)
            if change:
                admin.log_change(request, obj, message)
            else:
                admin.log_addition(request, obj, message)
        return {"id": str(obj.pk), "url": admin_url(admin, "change", obj.pk)}

    return WritePlan({
        "model": admin.opts.label_lower,
        "operation": "change" if change else "save_as_new" if copy else "add",
        "id": pk, "fields": sorted(parent.changed_data), "inlines": inline_summary,
    }, [state, inline_state], save, router.db_for_write(admin.model),
        review_rows=(_review_row(context, admin, parent, pk if change else None),))


def bulk_plan(context, arguments, lock=False):
    admin = get_admin(context, arguments["model"])
    request = context.request
    if not admin.has_change_permission(request):
        raise ToolError("forbidden", "Bulk edits are unavailable.")
    rows = arguments["rows"]
    ids = [row["id"] for row in rows]
    if not ids or len(ids) > MAX_ROWS or len(set(ids)) != len(ids):
        raise ToolError("invalid_input", "Select distinct records for bulk edits.")
    for pk in sorted(ids):
        get_record(context, admin, pk, admin.has_change_permission, lock)
    queryset = admin.get_queryset(request).filter(pk__in=ids)
    if lock:
        queryset = queryset.using(router.db_for_write(admin.model))
    data, files = QueryDict(mutable=True), MultiValueDict()
    formset_class = admin.get_changelist_formset(request)
    unbound = formset_class(queryset=queryset)
    state = [_form_state(form) for form in unbound.initial_forms]
    prefix = unbound.prefix
    data[prefix + "-TOTAL_FORMS"] = data[prefix + "-INITIAL_FORMS"] = str(len(ids))
    inputs = {row["id"]: row["fields"] for row in rows}
    for form in unbound.initial_forms:
        obj = form.instance
        data[form.add_prefix(obj._meta.pk.name)] = str(obj.pk)
        _payload(context, admin, form, inputs[str(obj.pk)], data, files, formset=True)
    with _post(request, data, files):
        bound = formset_class(data, files, queryset=queryset)
        for form in bound.forms:
            for name, field in form.fields.items():
                if name != admin.opts.pk.name and name in form.changed_data:
                    _restrict_choices(context, field)
        if not bound.is_valid():
            raise ToolError("validation_failed", "Django admin bulk edit validation failed.",
                            {"rows": [_errors(form) for form in bound.forms]})
        for form in bound.forms:
            _related_permissions(context, form)

    def save():
        with _post(request, data, files):
            for form in bound.forms:
                if form.has_changed():
                    obj = admin.save_form(request, form, change=True)
                    admin.save_model(request, obj, form, change=True)
                    admin.save_related(request, form, [], change=True)
                    admin.log_change(request, obj, admin.construct_change_message(request, form, None))
        return {"ids": ids}

    return WritePlan({"model": admin.opts.label_lower, "rows": [
        {"id": row["id"], "fields": sorted(row["fields"])} for row in rows
    ]}, state, save, router.db_for_write(admin.model),
        review_rows=tuple(_review_row(context, admin, form, str(form.instance.pk)) for form in bound.forms))


def _selected(context, admin, ids, permission, lock):
    if not ids or len(ids) > MAX_ROWS or len(set(ids)) != len(ids):
        raise ToolError("invalid_input", "Select distinct records.")
    return [get_record(context, admin, pk, permission, lock) for pk in sorted(ids)]


def delete_plan(context, arguments, lock=False):
    admin = get_admin(context, arguments["model"])
    request = context.request
    ids = arguments["ids"]
    if not admin.has_delete_permission(request):
        raise ToolError("forbidden", "Deletion is unavailable.")
    objects = _selected(context, admin, ids, admin.has_delete_permission, lock)
    queryset = admin.get_queryset(request).filter(pk__in=[obj.pk for obj in objects])
    _, counts, forbidden, protected = admin.get_deleted_objects(queryset, request)
    if forbidden or protected:
        raise ToolError("forbidden", "Related permissions or protected records prevent deletion.")
    counts = {str(name): count for name, count in counts.items()}
    database = router.db_for_write(admin.model)
    collector = NestedObjects(using=database, origin=queryset)
    collector.collect(objects)
    related_state = []
    if sum(len(items) for items in collector.model_objs.values()) > 1000:
        raise ToolError("limit_exceeded", "Use Django admin to delete this selection with a large cascade.")
    for model, group in sorted(collector.model_objs.items(), key=lambda item: item[0]._meta.label_lower):
        registered_admin = context.site._registry.get(model)
        if not context.allows_write_model(model._meta.label_lower) or (
            registered_admin and any(
                not registered_admin.get_queryset(request).filter(pk=obj.pk).exists()
                or not registered_admin.has_delete_permission(request, obj)
                for obj in group
            )
        ):
            raise ToolError("forbidden", "Related permissions prevent deletion.")
        if lock:
            ids_to_lock = [obj.pk for obj in group]
            group = list(model._base_manager.using(database).filter(pk__in=ids_to_lock).order_by("pk").select_for_update())
        related_state.extend(_serialize_state(obj) for obj in sorted(group, key=lambda obj: str(obj.pk)))

    def delete():
        with _post(request, QueryDict("post=yes"), MultiValueDict()):
            if hasattr(admin, "log_deletions"):
                admin.log_deletions(request, objects)
            else:
                for obj in objects:
                    admin.log_deletion(request, obj, str(obj))
            if len(objects) == 1 and arguments.get("action") != "delete_selected":
                admin.delete_model(request, objects[0])
            else:
                admin.delete_queryset(request, queryset)
        return {"ids": ids}

    return WritePlan({"model": admin.opts.label_lower, "ids": ids, "affected": counts},
                     [related_state, counts], delete, database)


def action_plan(context, arguments, lock=False):
    admin = get_admin(context, arguments["model"])
    request = context.request
    name = arguments["action"]
    location = arguments.get("location", "change_list")
    if location == "change_form" and len(arguments["ids"]) != 1:
        raise ToolError("invalid_input", "A change form action requires exactly one record.")
    available = available_actions(admin, request, location)
    if name == "delete_selected" and name in available:
        if context.write_operations is not None and "admin_delete_records" not in context.write_operations:
            raise ToolError("forbidden", "Deletion is unavailable.")
        return delete_plan(context, arguments, lock=lock)
    if name not in available or not action_enabled(context, admin, name):
        raise ToolError("unsupported", "This action needs an enabled project adapter or manual admin access.",
                        {"url": admin_url(admin, "changelist")})
    function, _, _ = available[name]
    checks = getattr(function, "allowed_permissions", ("change",))

    def permission(request, obj):
        if not admin.has_view_or_change_permission(request, obj):
            return False
        for check in checks:
            if check == "add":
                if admin.has_add_permission(request):
                    return True
            elif check in {"view", "change", "delete"}:
                if getattr(admin, "has_%s_permission" % check)(request, obj):
                    return True
            elif getattr(admin, "has_%s_permission" % check)(request):
                return True
        return False

    ids = arguments["ids"]
    objects = _selected(context, admin, ids, permission, lock)
    queryset = admin.get_queryset(request).filter(pk__in=[obj.pk for obj in objects])

    def run():
        data = QueryDict(mutable=True)
        data["action"] = name
        data.setlist("_selected_action", ids)
        with _post(request, data, MultiValueDict()):
            response = function(admin, request, queryset)
        if response is not None and (
            isinstance(response, SimpleTemplateResponse) or not isinstance(response, HttpResponseRedirect)
        ):
            raise ToolError("unsupported", "This action requires a project tool adapter.",
                            {"url": admin_url(admin, "changelist")})
        return {"ids": ids, "action": name}

    return WritePlan({"model": admin.opts.label_lower, "ids": ids, "action": name},
                     [_serialize_state(obj) for obj in objects], run, router.db_for_write(admin.model))
