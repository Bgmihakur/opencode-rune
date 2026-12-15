from routes.orders import get_order


def dispatch(path, order_id):
    if path.startswith("/orders/"):
        return get_order(order_id)
    raise KeyError(path)
