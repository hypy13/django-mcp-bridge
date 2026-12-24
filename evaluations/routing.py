"""Measure tool selection with local GGUF models and the actual chat router."""
import argparse
import json
import os
from pathlib import Path
import statistics
import subprocess

import django
from django.conf import settings
from django.core.management import call_command
from django.test import RequestFactory



# One acceptable primary tool is sufficient. Supporting discovery calls are optional.
PRIMARY = [
    {"admin_aggregate"}, {"admin_aggregate"}, {"admin_aggregate"},
    {"shop_reorder", "admin_list_records"}, {"admin_list_related_records"},
    {"admin_aggregate"}, {"admin_list_records"}, {"admin_list_models", "admin_list_records", "admin_search"},
    {"admin_list_records", "admin_describe_model"}, {"admin_aggregate"},
]
SUPPORT = {"admin_list_models", "admin_describe_model"}


def benchmark(model_paths, runner):
    from django_mcp_bridge.service import tool_catalog
    from django_mcp_bridge.chat import _parse_analysis, _routing_messages
    from django_mcp_bridge.service import accessible_models
    from django_mcp_bridge.skills import default_skills
    from examples.shop.seed import seed
    from .test_shop import cases

    request = RequestFactory().get("/")
    request.user = seed()
    catalog = [item for item in tool_catalog(request) if item["name"] != "admin_related_choices"]
    prompts = []
    for question, _ in cases():
        prompts.append(_routing_messages([{"role": "user", "content": question}], catalog, set(),
                                         default_skills(), accessible_models(request)))
    for path in model_paths:
        proc = subprocess.run(["node", str(runner), str(path.resolve())], check=True, text=True,
                              input=json.dumps([item[0] for item in prompts]), stdout=subprocess.PIPE, timeout=900)
        predictions = json.loads(proc.stdout)
        hits = invalid = extra = 0
        details = []
        for i, (result, (messages, available, skills), expected) in enumerate(zip(predictions, prompts, PRIMARY, strict=True)):
            parsed = _parse_analysis({"content": result["content"]}, available, skills, query=messages[-1]["content"])
            actual = set(parsed[1]) if parsed and parsed[0] == "tools" else set()
            hits += bool(actual & expected)
            invalid += parsed is None
            supporting = SUPPORT | ({"admin_list_records"} if i in (3, 4) else set())
            extra += len(actual - expected - supporting)
            details.append(sorted(actual))
        print(json.dumps({
            "model": path.name, "cases": len(prompts), "primary_hits": hits,
            "invalid_routes": invalid, "extra_selections": extra, "selected": details,
            "median_ms": round(statistics.median(p["ms"] for p in predictions)),
            "output_tokens": sum(p["output_tokens"] for p in predictions),
        }), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--runner", type=Path, default=Path(__file__).with_name("local.mjs"))
    parser.add_argument("models", nargs="+", type=Path)
    args = parser.parse_args()
    os.environ["DJANGO_SETTINGS_MODULE"] = "examples.shop.settings"
    settings.DATABASES["default"]["NAME"] = ":memory:"
    django.setup()
    call_command("migrate", verbosity=0, interactive=False)
    benchmark(args.models, args.runner)
