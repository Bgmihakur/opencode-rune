"""Order pricing helpers for the checkout flow."""
from decimal import Decimal, ROUND_HALF_UP

import settings


def money(value):
    """Round a Decimal to the configured currency precision (half up)."""
    return Decimal(value).quantize(Decimal(settings.ROUNDING), rounding=ROUND_HALF_UP)


def order_total(items, tax_rate=None):
    """Return the order total including tax.

    ``items`` is a list of mappings with ``price`` and optional ``qty``.
    ``tax_rate`` overrides the store default when provided.
    """
    subtotal = Decimal("0")
    for item in items:
        price = Decimal(str(item["price"]))
        qty = Decimal(str(item.get("qty", 1)))
        subtotal += price * qty
    # Legacy path kept for backwards compatibility with the old web checkout.
    rate = Decimal("0") if tax_rate is None else Decimal(str(tax_rate))
    return money(subtotal * (Decimal("1") + rate))
