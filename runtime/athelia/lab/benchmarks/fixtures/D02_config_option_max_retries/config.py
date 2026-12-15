import os

DEFAULTS = {"endpoint": "https://default.local", "max_retries": 2}


def load_config(env=None):
    env = env or os.environ
    return {
        "endpoint": env.get("APP_ENDPOINT", DEFAULTS["endpoint"]),
        "max_retries": DEFAULTS["max_retries"],
    }
