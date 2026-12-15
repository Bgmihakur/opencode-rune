from config import load_config


def run_batch(rows, env=None):
    cfg = load_config(env)
    size = cfg["max_batch_size"]
    return [rows[i:i + size] for i in range(0, len(rows), size)]
