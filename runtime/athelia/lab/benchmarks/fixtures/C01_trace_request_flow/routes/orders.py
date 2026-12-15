from services.order_service import OrderService
from repos.order_repo import OrderRepository

_ROWS = {"ord-1": {"id": "ord-1", "status": "paid"}, "ord-2": {"id": "ord-2", "status": "open"}}
_SERVICE = OrderService(OrderRepository(_ROWS))


def get_order(order_id):
    return _SERVICE.fetch(order_id)
