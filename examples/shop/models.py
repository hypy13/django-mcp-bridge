from django.db import models


class Customer(models.Model):
    name = models.CharField(max_length=80, unique=True)
    registered = models.DateField()

    def __str__(self):
        return self.name


class ArchivedCustomer(models.Model):
    name = models.CharField(max_length=80)
    archived = models.DateField()


class Product(models.Model):
    sku = models.CharField(max_length=40, unique=True)
    stock = models.PositiveIntegerField()
    threshold = models.PositiveIntegerField()


class Order(models.Model):
    customer = models.ForeignKey(Customer, related_name="orders", on_delete=models.PROTECT)
    category = models.CharField(max_length=40)
    amount = models.PositiveIntegerField()
    completed = models.BooleanField()
    placed = models.DateField()
    internal = models.BooleanField(default=False)
