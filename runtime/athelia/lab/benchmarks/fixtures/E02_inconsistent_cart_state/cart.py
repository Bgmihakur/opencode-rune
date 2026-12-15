class Cart:
    def __init__(self):
        self._items = {}
        self._total_cents = 0

    def add_item(self, sku, price_cents, qty=1):
        self._items[sku] = {"price": price_cents, "qty": self._items.get(sku, {}).get("qty", 0) + qty}
        self._total_cents += price_cents * qty

    def update_quantity(self, sku, qty):
        # BUG: changes stored quantity without adjusting total or removing zero/negative lines.
        if sku in self._items:
            self._items[sku]["qty"] = qty

    def remove_item(self, sku):
        # BUG: removes line but leaves stale total.
        self._items.pop(sku, None)

    def total_cents(self):
        return self._total_cents

    def items(self):
        return {sku: line["qty"] for sku, line in self._items.items() if line["qty"] > 0}
