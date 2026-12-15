"""Order pricing helpers."""
from decimal import Decimal, ROUND_HALF_UP, ROUND_HALF_EVEN

# WIP-USER: keep the CURRENCY constant below; finance is still reviewing formatting.
CURRENCY = "USD"


def round_money(value):
    # BUG: uses banker's rounding instead of the half-up policy.
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)


def order_total(items, discount=Decimal("0")):
    subtotal = sum((Decimal(str(i["price"])) * int(i.get("qty", 1)) for i in items), Decimal("0"))
    after = subtotal - Decimal(str(discount))
    return round_money(after * (Decimal("1") + Decimal("0.0825")))
