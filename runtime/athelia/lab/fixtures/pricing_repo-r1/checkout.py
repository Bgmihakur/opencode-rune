"""Checkout facade used by the storefront."""
from pricing import order_total
import settings


def checkout_summary(items):
    total = order_total(items)
    return f"{total} {settings.CURRENCY}"
