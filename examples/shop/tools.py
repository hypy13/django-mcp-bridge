from django.db.models import F

from django_mcp_bridge.tools import AdminTool, get_admin


def low_stock(context, arguments):
    admin = get_admin(context, "shop.product")
    rows = admin.get_queryset(context.request).filter(stock__lt=F("threshold")).order_by("sku")
    candidates = list(rows[:51])
    visible = [obj.sku for obj in candidates[:50] if admin.has_view_permission(context.request, obj)]
    return {"skus": visible, "truncated": len(candidates) > 50}


reorder = AdminTool(
    name="shop_reorder", description="List SKUs with stock strictly below their reorder threshold.",
    model="shop.product", permission=lambda ctx: ctx.user.has_perm("shop.view_product"), handler=low_stock,
    input_schema={"type": "object", "additionalProperties": False},
    output_schema={"type": "object", "required": ["skus", "truncated"], "properties": {
        "skus": {"type": "array", "items": {"type": "string"}}, "truncated": {"type": "boolean"},
    }},
    annotations={"read_only_hint": True, "open_world_hint": False},
)
