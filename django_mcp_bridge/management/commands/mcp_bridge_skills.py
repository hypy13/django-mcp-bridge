from pathlib import Path
import stat

from django.core.management.base import BaseCommand, CommandError
import yaml

from ...models import ChatSkill
from ...skills import MAX_SKILL_BYTES, SKILL_NAME


def read_skill(path):
    try:
        if path.is_dir():
            path /= "SKILL.md"
        if not stat.S_ISREG(path.stat().st_mode):
            raise CommandError("Provide a regular SKILL.md file or a directory containing one.")
        with path.open("rb") as source:
            data = source.read(MAX_SKILL_BYTES + 1)
        if len(data) > MAX_SKILL_BYTES:
            raise CommandError("Skill files are limited to 64 KiB.")
        first, _, remainder = data.decode("utf-8-sig").partition("\n")
    except (OSError, UnicodeError) as exc:
        raise CommandError("Could not read the skill as a UTF-8 Markdown file.") from exc

    lines = remainder.splitlines(keepends=True)
    end = next((index for index, line in enumerate(lines) if line.rstrip() == "---"), None)
    if first.rstrip() != "---" or end is None:
        raise CommandError("A skill must start with YAML front matter between --- delimiters.")
    try:
        metadata = yaml.safe_load("".join(lines[:end]))
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        raise CommandError("The skill has invalid YAML front matter.") from exc
    if not isinstance(metadata, dict):
        raise CommandError("The skill needs name and description metadata.")

    name = metadata.get("name")
    if not isinstance(name, str) or len(name) > 64 or not SKILL_NAME.fullmatch(name):
        raise CommandError("Use a skill name of up to 64 lowercase letters, digits, and single hyphens.")
    description = metadata.get("description")
    description = description.strip() if isinstance(description, str) else ""
    if not 0 < len(description) <= 1024:
        raise CommandError("Provide a skill description of 1 to 1,024 characters.")
    load_mode = metadata.get("load_mode", ChatSkill.LoadMode.DEFAULT)
    if load_mode not in ChatSkill.LoadMode.values:
        valid = ", ".join(ChatSkill.LoadMode.values)
        raise CommandError(f"Invalid load_mode {load_mode!r}; expected one of: {valid}.")
    instructions = "".join(lines[end + 1:]).strip()
    if not instructions or "\0" in description or "\0" in instructions:
        raise CommandError("Provide Markdown instructions and omit null characters.")
    return name, description, load_mode, instructions


class Command(BaseCommand):
    help = "Install, list, or remove skills for Django MCP Bridge chat."
    requires_migrations_checks = True

    def add_arguments(self, parser):
        commands = parser.add_subparsers(dest="operation", required=True)
        install = commands.add_parser("install", help="Install or update a local SKILL.md.")
        install.add_argument("path", type=Path)
        install.add_argument(
            "--explicit", action="store_true",
            help="Require explicit /skill-name invocation in chat instead of loading by default.",
        )
        commands.add_parser("list", help="List installed chat skills.")
        remove = commands.add_parser("remove", help="Remove an installed chat skill.")
        remove.add_argument("name")

    def handle(self, **options):
        operation = options["operation"]
        if operation == "install":
            name, description, load_mode, instructions = read_skill(options["path"])
            if options["explicit"]:
                load_mode = ChatSkill.LoadMode.EXPLICIT
            _, created = ChatSkill.objects.update_or_create(
                name=name, defaults={
                    "description": description, "load_mode": load_mode, "instructions": instructions,
                },
            )
            action = "Installed" if created else "Updated"
            self.stdout.write(self.style.SUCCESS(f"{action} {name}."))
        elif operation == "list":
            names = list(ChatSkill.objects.order_by("name").values_list("name", flat=True))
            self.stdout.write("\n".join(names) if names else "No chat skills installed.")
        else:
            name = options["name"]
            deleted, _ = ChatSkill.objects.filter(pk=name).delete()
            if not deleted:
                raise CommandError(f"No chat skill named {name!r} is installed.")
            self.stdout.write(self.style.SUCCESS(f"Removed {name}."))
