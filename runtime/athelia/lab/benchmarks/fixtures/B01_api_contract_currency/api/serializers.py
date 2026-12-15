from api.models import Order


def serialize_order(order):
    return {"id": order.id, "total": order.total}
