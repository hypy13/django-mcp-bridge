"""Optional offline chat benchmark. Replace only the provider with a local JSON bridge."""
import argparse
import json
import os
from pathlib import Path
from subprocess import PIPE, Popen
from time import perf_counter
from unittest.mock import patch

import django
from django.conf import settings
from django.core.management import call_command
from django.test import RequestFactory


class LocalProvider:
    def __init__(self, process):
        self.process = process
        self.calls = []
        self.generated = 0
        self.invalid = 0
        self.routes = []

    def complete(self, messages, tools, *, config, allow_tools=True):
        system = messages[0]["content"]
        routing = system.startswith("Route this Django admin request.")
        if routing:
            prompt = messages[-1]["content"]
        else:
            catalog = [item["function"] for item in tools] if allow_tools else []
            system += (
                '\nSelect at most one available tool as {"name":"tool_name","arguments":{...}}. '
                'When ready return {"answer":"exact requested value"}. Use records only from tool results. '
                "Do not repeat a completed query. Available tools follow.\n"
                + json.dumps(catalog, separators=(",", ":"))
            )
            prompt = json.dumps(messages[1:], separators=(",", ":"))
        self.process.stdin.write(json.dumps({"system": system, "prompt": prompt}) + "\n")
        self.process.stdin.flush()
        raw = self.process.stdout.readline()
        if not raw:
            raise RuntimeError("Local inference process stopped early")
        result = json.loads(raw)
        self.generated += result["tokens"]
        try:
            data = json.loads(result["output"])
        except ValueError:
            data = None
        if routing:
            self.routes.append(data.get("tools") if isinstance(data, dict) else None)
            return {"content": result["output"]}, None
        if isinstance(data, dict) and isinstance(data.get("name"), str) and allow_tools:
            name = data["name"]
            args = json.dumps(data.get("arguments", {}), sort_keys=True)
            self.calls.append((name, args))
            return {"tool_calls": [{"id": str(len(self.calls)), "type": "function",
                                     "function": {"name": name, "arguments": args}}]}, None
        if not isinstance(data, dict) or "answer" not in data:
            self.invalid += 1
            return {"content": "invalid response"}, None
        return {"content": str(data["answer"])}, None


def run(model, runner, request, preferences):
    from django_mcp_bridge.models import Conversation, ToolAudit
    from django_mcp_bridge.tools import ToolError
    from django_mcp_bridge.chat import AI_ANALYSIS_MODE, run_turn
    from .test_shop import cases

    results = []
    with Popen(["node", str(runner), str(model.resolve())], stdin=PIPE, stdout=PIPE, text=True) as process:
        try:
            for index, (question, expected) in enumerate(cases(), 1):
                provider = LocalProvider(process)
                thread = Conversation.objects.create(user=request.user, title=f"Case {index}")
                start = perf_counter()
                with patch("django_mcp_bridge.chat.complete", provider.complete):
                    try:
                        reply, _, _, _ = run_turn(request, thread, question, preferences, {}, response_mode=AI_ANALYSIS_MODE)
                    except ToolError:
                        reply = ""
                audits = list(ToolAudit.objects.filter(trace_id=request.mcp_trace_id).order_by("pk"))
                outcomes = [item.outcome for item in audits]
                failed = [i for i, outcome in enumerate(outcomes) if outcome != "ok"]
                result = {
                    "case": index, "exact": reply.strip() == expected, "calls": len(provider.calls),
                    "duplicates": len(provider.calls) - len(set(provider.calls)),
                    "invalid_responses": provider.invalid, "failed_tools": len(failed),
                    "recovered": bool(failed and "ok" in outcomes[failed[0] + 1:]),
                    "grounded": "ok" in outcomes, "generated_tokens": provider.generated,
                    "elapsed_ms": round((perf_counter() - start) * 1000),
                }
                results.append(result)
                print(json.dumps(result), flush=True)
        finally:
            process.stdin.close()
    print(json.dumps({"model": model.name, "totals": {
        key: sum(row[key] for row in results) for key in results[0] if key != "case"
    }}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--runner", type=Path, default=Path(__file__).with_name("agent.mjs"))
    parser.add_argument("models", nargs="+", type=Path)
    args = parser.parse_args()
    os.environ["DJANGO_SETTINGS_MODULE"] = "examples.shop.settings"
    settings.DATABASES["default"]["NAME"] = ":memory:"
    django.setup()
    call_command("migrate", verbosity=0, interactive=False)
    from django_mcp_bridge.models import ChatPreferences
    from examples.shop.seed import seed

    request = RequestFactory().post("/admin/mcp/chat/")
    request.user = seed()
    prefs = ChatPreferences.objects.create(user=request.user)
    for model in args.models:
        run(model, args.runner, request, prefs)
