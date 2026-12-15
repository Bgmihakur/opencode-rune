from api.models import Order
from api.serializers import serialize_order

ORDERS = {
    "ord-1": Order(id="ord-1", total="42.50"),
    "ord-2": Order(id="ord-2", total="7.00"),
}


def load_order(order_id):
    if order_id not in ORDERS:
        raise KeyError(order_id)
    return ORDERS[order_id]


def handle_get_order(order_id):
    return serialize_order(load_order(order_id))
