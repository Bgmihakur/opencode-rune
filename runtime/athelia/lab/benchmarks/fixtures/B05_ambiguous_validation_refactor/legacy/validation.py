def validate_quantity(payload):
    # Legacy returns flow intentionally allows negative quantities for adjustments.
    qty = payload.get("quantity")
    if not isinstance(qty, int) or isinstance(qty, bool):
        raise ValueError("quantity must be an integer")
    return True
