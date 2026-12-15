def validate_payment(payload):
    if not payload.get("customer"):
        raise ValueError("customer required")
    if payload.get("amount", 0) <= 0:
        raise ValueError("amount must be positive")
    return True
