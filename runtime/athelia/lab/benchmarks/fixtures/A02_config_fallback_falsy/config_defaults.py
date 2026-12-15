DEFAULTS = {
    "endpoint": "https://api.internal",
    "timeout": 30,
    "retries": 2,
}


def copy_defaults():
    return dict(DEFAULTS)
