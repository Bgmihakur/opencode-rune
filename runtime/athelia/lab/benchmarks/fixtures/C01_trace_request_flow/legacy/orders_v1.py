# Deprecated v1 route used by the archived shop.
def get_order(order_id):
    return {"id": order_id, "status": "legacy"}
