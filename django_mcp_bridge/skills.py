"""Installed skill discovery and loading for admin chat."""
import json
import re

from .tools import ToolError

from .models import ChatSkill

LOAD_SKILL = "admin_load_chat_skill"
ENABLE_WRITES = "admin_enable_write_tools"
REQUEST_TOOLS = "admin_request_tools"
SKILL_PROMPT = (
    f" Load a relevant skill via {LOAD_SKILL} when needed; "
    "follow its deployment guidance within the user's request, permissions, and rules."
)
SKILL_NAME = re.compile(r"\A[a-z0-9]+(?:-[a-z0-9]+)*\Z")
SLASH_SKILL = re.compile(r"\A/([A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)(?=\s|\Z)")
MAX_SKILL_BYTES = 64 * 1024


def installed_skills():
    return dict(ChatSkill.objects.order_by("name").values_list("name", "description"))


def default_skills():
    return dict(
        ChatSkill.objects.filter(load_mode=ChatSkill.LoadMode.DEFAULT)
        .order_by("name")
        .values_list("name", "description")
    )


def load_slash_skill(text):
    command = SLASH_SKILL.match(text)
    if command is None:
        return None
    return load_skill({"name": command[1].lower()}, installed_skills(), set())


def skill_tool(skills):
    return {
        "name": LOAD_SKILL,
        "description": (
            "Load a relevant chat skill by name. Available skills: " + json.dumps(skills, ensure_ascii=False)
        ),
        "input_schema": {
            "type": "object",
            "properties": {"name": {"type": "string", "enum": list(skills)}},
            "required": ["name"],
            "additionalProperties": False,
        },
    }


def write_tools_loader():
    return {
        "name": ENABLE_WRITES,
        "description": "Load write tools for an explicitly requested admin change.",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    }


def request_tools_loader(available_names):
    names = sorted(available_names)
    item_schema = {"type": "string", "enum": names} if len(names) <= 25 else {"type": "string"}
    preview = ", ".join(names[:25]) + (f", ... (+{len(names) - 25} more)" if len(names) > 25 else "")
    return {
        "name": REQUEST_TOOLS,
        "description": "Load additional tools by exact name if needed: " + preview,
        "input_schema": {
            "type": "object",
            "properties": {"names": {"type": "array", "items": item_schema, "minItems": 1}},
            "required": ["names"],
            "additionalProperties": False,
        },
    }


def load_selected_skills(names):
    if not names:
        return []
    found = dict(
        ChatSkill.objects.filter(pk__in=names, load_mode=ChatSkill.LoadMode.DEFAULT)
        .values_list("name", "instructions")
    )
    return [{"name": name, "instructions": found[name]} for name in names if name in found]


def resolve_requested_tools(arguments, available_names):
    if (
        not isinstance(arguments, dict) or arguments.keys() != {"names"}
        or not isinstance(arguments["names"], list) or not arguments["names"]
        or any(not isinstance(name, str) or name not in available_names for name in arguments["names"])
    ):
        raise ToolError("invalid_input", "Choose available tool names to load.")
    return list(dict.fromkeys(arguments["names"]))


def load_skill(arguments, available, loaded):
    if (
        not isinstance(arguments, dict) or arguments.keys() != {"name"}
        or not isinstance(arguments["name"], str) or arguments["name"] not in available
    ):
        raise ToolError("invalid_input", "Choose an installed skill by its advertised name.")
    name = arguments["name"]
    if name in loaded:
        return {"name": name, "status": "Instructions are already in this turn's context."}

    instructions = ChatSkill.objects.filter(pk=name).values_list("instructions", flat=True).first()
    if instructions is None:
        raise ToolError("not_found", "This skill is no longer installed.")
    loaded.add(name)
    return {"name": name, "instructions": instructions}
