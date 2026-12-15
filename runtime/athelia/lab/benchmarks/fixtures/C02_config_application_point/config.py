import os


def load_config(env=None):
    env = env or os.environ
    return {"max_batch_size": int(env.get("BATCH_LIMIT", "50"))}
