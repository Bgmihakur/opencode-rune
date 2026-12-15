class Inventory:
    def __init__(self):
        self.stock = {}

    def add(self, sku, qty):
        self.stock[sku] = self.stock.get(sku, 0) + qty

    def reserve(self, sku, qty):
        # BUG: allows reserving more than available and permits non-positive quantities.
        remaining = self.stock.get(sku, 0) - qty
        self.stock[sku] = remaining
        return remaining
