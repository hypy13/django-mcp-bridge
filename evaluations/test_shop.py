"""Run read-only reference workflows through the real Streamable HTTP transport."""
from pathlib import Path
from time import perf_counter
from xml.etree import ElementTree

from asgiref.testing import ApplicationCommunicator
from django.test import TransactionTestCase
from httpx2 import ASGITransport, AsyncClient
from jsonschema import Draft202012Validator
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from django_mcp_bridge.service import issue_token
from examples.shop.asgi import application
from examples.shop.seed import seed


def cases():
    return [(pair.findtext("question"), pair.findtext("answer"))
            for pair in ElementTree.parse(Path(__file__).with_name("shop.xml")).getroot()]


class ShopEvaluation(TransactionTestCase):
    def setUp(self):
        _, self.raw = issue_token(seed(), "evaluation", False)

    async def test_reference_workflows(self):
        server = ApplicationCommunicator(application, {"type": "lifespan", "asgi": {"version": "3.0"}})
        await server.send_input({"type": "lifespan.startup"})
        self.assertEqual((await server.receive_output())["type"], "lifespan.startup.complete")
        try:
            headers = {"Authorization": "Bearer " + self.raw}
            async with AsyncClient(transport=ASGITransport(app=application), headers=headers) as http:
                async with streamable_http_client("https://testserver/mcp", http_client=http) as (read, write):
                    async with ClientSession(read, write, read_timeout_seconds=10) as agent:
                        await agent.initialize()
                        self.tools = {tool.name: tool for tool in (await agent.list_tools()).tools}
                        self.assertNotIn("admin_commit_change", self.tools)
                        self.agent = agent
                        self.assertEqual(len(cases()), 10)
                        for index, (question, expected) in enumerate(cases(), 1):
                            with self.subTest(question=question):
                                self.calls = 0
                                start = perf_counter()
                                self.assertEqual(await self.solve(index), expected)
                                self.assertGreaterEqual(self.calls, 2)
                                print(f"Task {index:02d}  {self.calls} calls  {(perf_counter()-start)*1000:.0f} ms")
        finally:
            await server.send_input({"type": "lifespan.shutdown"})
            self.assertEqual((await server.receive_output())["type"], "lifespan.shutdown.complete")

    async def call(self, name, *, invalid=False, **args):
        tool = self.tools[name]
        self.assertTrue(tool.annotations.read_only_hint)
        self.calls += 1
        result = await self.agent.call_tool(name, args)
        data = result.structured_content
        if invalid:
            self.assertTrue(result.is_error)
            self.assertEqual(data["error"]["code"], "invalid_input")
        else:
            self.assertFalse(result.is_error, data)
            Draft202012Validator(tool.output_schema).validate(data)
            self.assertFalse(data.get("truncated"))
        return data

    async def solve(self, index):
        customer, order, product = "shop.customer", "shop.order", "shop.product"
        if index in (1, 2, 6):
            meta = await self.call("admin_describe_model", model=order)
            key = next(param for f in meta["filters"] for param in f["parameters"] if param == "completed__exact")
            args = {"model": order, "filters": {key: "1"}, "order_by": "value_desc"}
            if index == 2:
                return (await self.call("admin_aggregate", **args, group_by="customer"))["rows"][0][0]
            if index == 1:
                result = await self.call("admin_aggregate", **args, group_by="category", metric="sum", field="amount")
                return ",".join(row[0] for row in result["rows"][:3])
            result = await self.call("admin_aggregate", **args, group_by="placed__month", metric="avg", field="amount")
            return result["rows"][0][0][:7]
        if index == 3:
            meta = await self.call("admin_describe_model", model=customer)
            self.assertIn("registered", meta["fields"])
            stats = await self.call("admin_aggregate", model=customer, group_by="registered__month",
                                    filters={"registered__year": "2025"}, order_by="label_asc")
            return "/".join(str(row[1]) for row in stats["rows"])
        if index == 4:
            skus = (await self.call("shop_reorder"))["skus"]
            units = 0
            for sku in skus:
                data = await self.call("admin_list_records", model=product, search=sku, fields=["stock", "threshold"])
                values = data["records"][0]["fields"]
                units += values["threshold"] - values["stock"]
            return str(units)
        if index == 5:
            parent = await self.call("admin_list_records", model=customer, search="Bea")
            children = await self.call("admin_list_related_records", model=customer, id=parent["records"][0]["id"],
                                       relationship="orders", fields=["amount"], filters={"completed__exact": "1"})
            return str(sum(item["fields"]["amount"] for item in children["records"]))
        if index == 7:
            offset, codes = 0, []
            while offset is not None:
                page = await self.call("admin_list_records", model=product, sort=["sku"], fields=["sku"], offset=offset)
                codes.extend(row["fields"]["sku"] for row in page["records"])
                offset = page["next_offset"]
            self.assertEqual(codes, [f"P{i:02}" for i in range(len(codes))])
            return f"{len(set(codes))}/{codes[-1]}"
        if index == 8:
            models = await self.call("admin_list_models")
            self.assertEqual(sum("customer" in item["model"] for item in models["models"]), 2)
            return (await self.call("admin_list_records", model=customer, search="Ada"))["records"][0]["fields"]["registered"]
        if index == 9:
            error = await self.call("admin_list_records", model=product, sort=["-quantity"], invalid=True)
            self.assertIn("stock", error["error"]["details"]["sort_fields"])
            return (await self.call("admin_list_records", model=product, sort=["-stock"], limit=2))["records"][1]["fields"]["sku"]
        total = await self.call("admin_aggregate", model=order, metric="sum", field="amount")
        count = await self.call("admin_aggregate", model=order)
        return f'{count["rows"][0][1]}/{total["rows"][0][1]}'
