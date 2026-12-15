"""Shared input validators."""


def validate_username(value):
    if not isinstance(value, str):
        raise ValueError("username must be a string")
    trimmed = value.strip()
    if len(trimmed) < 3:
        raise ValueError("username must be at least 3 characters")
    if any(ch.isspace() for ch in trimmed):
        raise ValueError("username must not contain whitespace")
    return trimmed.lower()
