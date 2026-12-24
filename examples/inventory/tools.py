from django.db import router

from django_mcp_bridge.tools import AdminTool, ToolError, WritePlan, get_admin, get_record


def prepare_receipt(context, arguments, lock=False):
    admin = get_admin(context, "shop.product")
    product = get_record(context, admin, arguments["id"], admin.has_change_permission, lock=lock)
    if not admin.has_view_permission(context.request, product):
        raise ToolError("forbidden", "Product is unavailable.")
    before = product.stock
    after = before + arguments["units"]
    using = router.db_for_write(admin.model)

    def apply():
        product.stock = after
        product.full_clean()
        product.save(using=using, update_fields=["stock"])
        admin.log_change(context.request, product, "Inventory received")
        return {"id": str(product.pk), "stock": product.stock}

    # Stock and SKU are explicitly non-sensitive in this synthetic demo.
    return WritePlan(
        summary={"sku": product.sku, "previous_stock": before, "new_stock": after},
        state=[str(product.pk), product.sku, before], apply=apply, database=using,
        receipt=lambda result: {"id": result["id"]},
    )


receive = AdminTool(
    name="stock_receive", model="shop.product", writes=True,
    description="Receive units into a product's stock. Review the SKU and both stock counts.",
    permission=lambda context: context.user.has_perm("shop.change_product"),
    handler=prepare_receipt,
    input_schema={"type": "object", "additionalProperties": False, "required": ["id", "units"],
                  "properties": {"id": {"type": "string", "maxLength": 32},
                                 "units": {"type": "integer", "minimum": 1, "maximum": 1000}}},
    output_schema={"type": "object", "required": ["id", "stock"],
                   "properties": {"id": {"type": "string"}, "stock": {"type": "integer"}}},
)
