class OrderRepository:
    def __init__(self, rows):
        self._rows = dict(rows)

    def find_by_id(self, order_id):
        return self._rows.get(order_id)
