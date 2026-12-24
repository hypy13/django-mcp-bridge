"""Seed a new demo database once. Never overwrite existing records."""
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import transaction

from .models import ArchivedCustomer, Customer, Order, Product


@transaction.atomic
def seed():
    user = get_user_model().objects.create_user(username="reporter", is_staff=True)
    user.user_permissions.set(Permission.objects.filter(content_type__app_label="shop", codename__startswith="view_"))
    customers = [Customer.objects.create(name=name, registered=day) for name, day in (
        ("Ada", "2025-01-01"), ("Bea", "2025-01-30"), ("Cy", "2025-02-15"), ("Dee", "2024-10-10"),
    )]
    ArchivedCustomer.objects.create(name="Ada", archived="2024-02-11")
    for index in range(57):
        Product.objects.create(sku=f"P{index:02}", stock=index, threshold=3)
    for owner, category, amount, completed, placed, internal in (
        (0, "Books", 90, True, "2025-01-01", False),
        (0, "Games", 70, True, "2025-02-02", False),
        (1, "Books", 40, True, "2025-01-10", False),
        (2, "Food", 30, False, "2025-01-12", False),
        (0, "Tools", 15, True, "2025-02-10", False),
        (2, "Games", 10, True, "2025-02-20", False),
        (1, "Tools", 9999, True, "2025-02-12", True),
    ):
        Order.objects.create(customer=customers[owner], category=category, amount=amount, completed=completed,
                             placed=placed, internal=internal)
    return user
