from django.contrib import admin

from .models import ArchivedCustomer, Customer, Order, Product


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ("id", "customer", "amount", "category", "completed", "placed")
    list_filter = ("completed", "category")
    date_hierarchy = "placed"

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        return queryset if request.user.is_superuser else queryset.filter(internal=False)


@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display = ("name", "registered")
    search_fields = ("name",)
    agent_relationships = ("orders",)
    date_hierarchy = "registered"


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ("sku", "stock", "threshold")
    search_fields = ("sku",)


admin.site.register(ArchivedCustomer)
