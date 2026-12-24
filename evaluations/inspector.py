"""Smoke-test a synthetic shop against the MCP Inspector CLI on loopback."""
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
from threading import Thread
import time

import django
from django.conf import settings
from django.core.management import call_command
import uvicorn


def main():
    with tempfile.TemporaryDirectory() as directory, socket.socket() as sock:
        os.environ["DJANGO_SETTINGS_MODULE"] = "examples.shop.settings"
        settings.DATABASES["default"]["NAME"] = Path(directory) / "shop.sqlite3"
        django.setup()
        from django_mcp_bridge.service import issue_token
        from examples.shop.asgi import application
        from examples.shop.seed import seed

        call_command("migrate", interactive=False, verbosity=0)
        _, raw = issue_token(seed(), "inspector", False)
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        config = Path(directory) / "clients.json"
        config.write_text(json.dumps({"mcpServers": {"shop": {
            "type": "http", "url": url, "headers": {"Authorization": "Bearer " + raw},
        }}}))
        server = uvicorn.Server(uvicorn.Config(application, log_level="warning"))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.05)
            else:
                raise RuntimeError("Demo server failed to start.")

            def inspect(method, *args):
                result = subprocess.run(
                    ["mcp-inspector", "--cli", "--config", str(config), "--server", "shop", "--method", method, *args],
                    capture_output=True, text=True, timeout=45, env={**os.environ, "HOME": directory},
                )
                if result.returncode:
                    raise RuntimeError((result.stderr + result.stdout).replace(raw, "[redacted]")[:1000])
                return json.loads(result.stdout)

            catalog = inspect("tools/list")
            tools = {item["name"] for item in catalog["tools"]}
            assert "admin_aggregate" in tools and "admin_commit_change" not in tools
            response = inspect("tools/call", "--tool-name", "admin_aggregate", "--tool-arg", "model=shop.order")
            assert response["structuredContent"]["rows"] == [["Overall", 6]], response
            print(f"Inspector discovered {len(tools)} tools and counted six visible orders.")
        finally:
            server.should_exit = True
            thread.join(10)


if __name__ == "__main__":
    main()
