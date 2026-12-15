def validate_quantity(payload):
    qty = payload.get("quantity")
    if not isinstance(qty, int) or isinstance(qty, bool) or qty < 0:
        raise ValueError("quantity must be non-negative")
    return True
