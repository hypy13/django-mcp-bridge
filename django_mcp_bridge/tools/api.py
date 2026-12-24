"""Tool registration, authorization, and the preview/commit contract."""
from dataclasses import dataclass, field
from typing import Callable, FrozenSet, Optional
import re

from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.db import transaction
from django.http import HttpRequest
from jsonschema import Draft202012Validator

from .contracts import contract


class ToolError(Exception):
    def __init__(self, code, message, details=None):
        super().__init__(message)
        self.code = code
        self.details = details

    def as_dict(self):
        error = {"code": self.code, "message": str(self)}
        if self.details is not None:
            error["details"] = self.details
        return error


@dataclass(frozen=True)
class ToolContext:
    site: object
    request: HttpRequest
    scopes: FrozenSet[str] = frozenset({"read"})
    excluded_models: FrozenSet[str] = frozenset()
    excluded_fields: dict = field(default_factory=dict)
    enabled_actions: FrozenSet[str] = frozenset()
    write_operations: Optional[FrozenSet[str]] = None
    open_upload: Optional[Callable] = None
    audit: Optional[Callable] = None

    allowed_models: Optional[FrozenSet[str]] = None
    writable_models: Optional[FrozenSet[str]] = None

    review_fields: dict = field(default_factory=dict)
    allowed_fields: dict = field(default_factory=dict)

    def excludes_field(self, label, name):
        return name in self.excluded_fields.get(label, ()) or (
            label in self.allowed_fields and name not in self.allowed_fields[label]
        )

    def allows_model(self, label):
        return label not in self.excluded_models and (self.allowed_models is None or label in self.allowed_models)

    def allows_write_model(self, label):
        return self.allows_model(label) and (self.writable_models is None or label in self.writable_models)

    @property
    def user(self):
        return self.request.user


@dataclass(frozen=True)
class WritePlan:
    """A validated preview and a callback that may write on the supplied database."""

    summary: dict
    state: object
    apply: Callable
    database: str = "default"
    receipt: Optional[Callable] = None
    review_rows: tuple = ()


@dataclass(frozen=True)
class AdminTool:
    name: str
    description: str
    input_schema: dict
    handler: Callable
    permission: Callable
    writes: bool = False
    model: Optional[str] = None
    receipt_status: Optional[Callable] = None
    output_schema: Optional[dict] = None
    annotations: Optional[dict] = None

    def descriptor(self):
        descriptor = {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }
        if self.output_schema is not None:
            descriptor["output_schema"] = self.output_schema
        if self.annotations is not None:
            descriptor["annotations"] = self.annotations
        return descriptor


def object_schema(properties, required=()):
    return {
        "type": "object", "properties": properties,
        "required": list(required), "additionalProperties": False,
    }


def validate_schema(schema: dict, arguments: dict) -> None:
    """Report the failed constraint without echoing submitted data."""
    validator = Draft202012Validator(schema)
    error = next(validator.iter_errors(arguments), None)
    if error is not None:
        path = [str(part)[:100] for part in error.absolute_path]
        details = {"path": path, "rule": error.validator}
        rule = error.validator
        if rule in {"maximum", "minimum", "maxLength", "minLength", "maxItems", "minItems", "maxProperties", "type", "enum"}:
            details["expected"] = error.validator_value
        if rule == "required":
            details["missing"] = [key for key in error.validator_value if key not in error.instance]
        details["suggestion"] = "Correct the indicated argument using the advertised schema and retry."
        raise ToolError("invalid_input", f"Check {'.'.join(path) or 'arguments'} against the {rule} constraint.", details)


class ToolDispatcher:
    def __init__(self, projects=(), preview_store=None, schema_validator=None):
        from .admin import builtin_tools

        self.tools = {tool.name: tool for tool in builtin_tools()}
        for tool in projects:
            if not isinstance(tool, AdminTool):
                raise ImproperlyConfigured("Django Admin project tools must be AdminTool instances.")
            if (
                not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", tool.name)
                or tool.name.startswith("admin_")
                or tool.name in self.tools
            ):
                raise ImproperlyConfigured("Invalid or duplicate Django Admin project tool name.")
            if tool.input_schema.get("type") != "object":
                raise ImproperlyConfigured("Django Admin tool inputs must use an object schema.")
            if tool.output_schema is not None and tool.output_schema.get("type") != "object":
                raise ImproperlyConfigured("Project tool output schemas must describe objects.")
            hints = {"read_only_hint", "destructive_hint", "idempotent_hint", "open_world_hint"}
            if tool.annotations is not None and (
                not isinstance(tool.annotations, dict)
                or any(k not in hints or type(v) is not bool for k, v in tool.annotations.items())
                or (tool.writes and tool.annotations.get("read_only_hint"))
            ):
                raise ImproperlyConfigured("Invalid MCP tool annotations.")
            self.tools[tool.name] = tool
        self.preview_store = preview_store
        self.schema_validator = schema_validator or validate_schema

    def _authorized(self, context, tool):
        from .admin import registered

        user = context.user
        return (
            user.is_active and user.is_staff and context.site.has_permission(context.request)
            and "read" in context.scopes
            and (tool.model is None or any(admin.opts.label_lower == tool.model for admin in registered(context)))
            and (tool.name.startswith("admin_") or tool.model is not None or (
                context.allowed_models is None and (not tool.writes or context.writable_models is None)
            ))
            and tool.permission(context)
            and (not tool.writes or (
                "write" in context.scopes and self.preview_store is not None
                and (tool.model is None or context.allows_write_model(tool.model))
                and (context.write_operations is None or tool.name in context.write_operations)
            ))
        )

    def catalog(self, context):
        descriptors = [
            tool.descriptor() for tool in self.tools.values()
            if not tool.writes and self._authorized(context, tool)
        ]
        writes = [tool for tool in self.tools.values() if tool.writes and self._authorized(context, tool)]
        if writes:
            operation = {"type": "string", "enum": [tool.name for tool in writes]}
            inputs = {"type": "object"}
            descriptors.extend([
                {
                    "name": "admin_preview_change",
                    "description": "Validate a write and get a short-lived preview. Use admin_describe_model for admin form inputs and admin_list_actions for action inputs.",
                    "input_schema": object_schema({"operation": operation, "inputs": inputs}, ("operation", "inputs")),
                },
                {
                    "name": "admin_commit_change",
                    "description": "Commit one preview with exactly the same operation and inputs.",
                    "input_schema": object_schema({
                        "operation": operation, "inputs": inputs, "preview_id": {"type": "string", "maxLength": 64},
                    }, ("operation", "inputs", "preview_id")),
                },
                {
                    "name": "admin_describe_write",
                    "description": "Get a write operation's input schema.",
                    "input_schema": object_schema({"operation": operation}, ("operation",)),
                },
            ])
        return [contract(item) for item in descriptors]

    def job_status(self, context, operation, metadata):
        tool = self.tools.get(operation)
        if tool and tool.writes and tool.receipt_status is not None and self._authorized(context, tool):
            return tool.receipt_status(context, metadata)
        return None

    def _validate(self, schema, arguments):
        if not isinstance(arguments, dict):
            raise ToolError("invalid_input", "Tool arguments must be an object.")
        self.schema_validator(schema, arguments)

    def call(self, context, name, arguments):
        operations = {"admin_preview_change", "admin_commit_change", "admin_describe_write"}
        outcome = "failed"
        audit_name = "unknown_tool"
        try:
            if name not in operations:
                tool = self.tools.get(name)
                if tool is None or tool.writes or not self._authorized(context, tool):
                    raise ToolError("not_found", "Tool is unavailable.")
                audit_name = name
                self._validate(tool.input_schema, arguments)
                response = tool.handler(context, arguments)
                self._validate_output(tool, response)
            else:
                descriptor = next((item for item in self.catalog(context) if item["name"] == name), None)
                if descriptor is None:
                    raise ToolError("not_found", "Tool is unavailable.")
                audit_name = name
                self._validate(descriptor["input_schema"], arguments)
                operation = arguments["operation"]
                tool = self.tools.get(operation)
                if tool is None or not tool.writes or not self._authorized(context, tool):
                    raise ToolError("not_found", "Operation is unavailable.")
                if name == "admin_describe_write":
                    response = tool.descriptor()
                else:
                    action = "preview" if name == "admin_preview_change" else "commit"
                    audit_name = "%s:%s" % (action, tool.name)
                    response = self._write(context, name, tool, arguments)
            outcome = "ok"
            return response
        except PermissionDenied as exc:
            outcome = "forbidden"
            raise ToolError("forbidden", "Permission denied.") from exc
        except ToolError as exc:
            outcome = exc.code
            raise
        finally:
            if context.audit:
                context.audit(audit_name, outcome)

    @staticmethod
    def _validate_output(tool, response):
        if tool.output_schema is None:
            return
        import json
        from django.core.serializers.json import DjangoJSONEncoder

        payload = json.loads(json.dumps(response, cls=DjangoJSONEncoder, allow_nan=False))
        if not Draft202012Validator(tool.output_schema).is_valid(payload):
            raise ToolError("invalid_output", "The project tool returned an unexpected result. Contact its maintainer.")

    def _write(self, context, name, tool, arguments):
        inputs = arguments["inputs"]
        self._validate(tool.input_schema, inputs)
        if tool.name.startswith("admin_") and not context.allows_write_model(inputs["model"]):
            raise ToolError("not_found", "Operation is unavailable for this model.")
        if name == "admin_preview_change":
            plan = tool.handler(context, inputs)
            create_plan = getattr(self.preview_store, "create_plan", None)
            if create_plan is not None:
                return create_plan(tool.name, inputs, plan)
            key = self.preview_store.create(tool.name, inputs, plan.state, plan.database)
            return {"preview_id": key, "changes": plan.summary}
        key = arguments["preview_id"]
        database = self.preview_store.claim(key, tool.name, inputs)
        finish_in_transaction = getattr(self.preview_store, "finish_in_transaction", None)
        finished = False
        metadata = {}
        try:
            with transaction.atomic(using=database):
                # Reload and lock the targets before comparing them to the preview.
                plan = tool.handler(context, inputs, lock=True)
                if plan.database != database:
                    raise ToolError("stale_preview", "The write database changed. Create a new preview.")
                self.preview_store.check_state(key, plan.state)
                check_summary = getattr(self.preview_store, "check_summary", None)
                if check_summary is not None:
                    check_summary(plan.summary)
                response = plan.apply()
                self._validate_output(tool, response)
                if finish_in_transaction is not None:
                    metadata = plan.receipt(response) if plan.receipt is not None else (
                        {key: response[key] for key in ("id", "ids", "url", "deleted") if key in response}
                        if tool.name.startswith("admin_") and isinstance(response, dict) else {}
                    )
                    finished = finish_in_transaction(key, database, metadata)
        except Exception:
            self.preview_store.finish(key, "failed")
            raise
        if not finished:
            finish_committed = getattr(self.preview_store, "finish_committed", None)
            if finish_committed is None:
                self.preview_store.finish(key, "committed")
            else:
                finish_committed(key, metadata)
        return response
