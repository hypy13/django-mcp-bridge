from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase

from django_mcp_bridge.service import issue_token, tool_call
from django_mcp_bridge.tools import ToolError
from examples.shop.models import Product


class InventoryTests(TestCase):
    def test_review_and_stale_receipt(self):
        product = Product.objects.create(sku="P01", stock=2, threshold=5)
        request = RequestFactory().post("/mcp")
        request.user = get_user_model().objects.create_superuser(username="receiver")
        self.client.force_login(request.user)
        token, _ = issue_token(request.user, "stock", True)
        args = {"operation": "stock_receive", "inputs": {"id": str(product.pk), "units": 3}}
        for stale in (True, False):
            preview = tool_call(request, "admin_preview_change", args, token)
            self.assertEqual(preview["status"], "awaiting_review")
            self.assertEqual(preview["changes"]["new_stock"], product.stock + 3)
            self.client.post(preview["review_url"], {"decision": "approve"})
            commit = {**args, "preview_id": preview["preview_id"]}
            if stale:
                product.stock = 6
                product.save()
                with self.assertRaises(ToolError) as error:
                    tool_call(request, "admin_commit_change", commit, token)
                self.assertEqual(error.exception.code, "stale_preview")
            else:
                result = tool_call(request, "admin_commit_change", commit, token)
                self.assertEqual(result["stock"], 9)
        product.refresh_from_db()
        self.assertEqual(product.stock, 9)
