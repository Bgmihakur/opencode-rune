from config import load_config


def fetch_plan(key, env=None):
    cfg = load_config(env)
    # BUG: hardcodes retries instead of using cfg["max_retries"].
    return {"key": key, "endpoint": cfg["endpoint"], "max_retries": 2, "attempts": 3}
