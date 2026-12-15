from config_defaults import DEFAULTS


def resolve_config(overrides):
    """Merge overrides over defaults.

    BUG: falsy override values (0, False, "") are incorrectly replaced by defaults.
    """
    cfg = {}
    for key, default in DEFAULTS.items():
        cfg[key] = overrides.get(key) or default
    for key, value in overrides.items():
        if key not in cfg:
            cfg[key] = value
    return cfg
