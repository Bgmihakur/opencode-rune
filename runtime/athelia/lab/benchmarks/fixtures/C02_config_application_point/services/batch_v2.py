# Experimental unused implementation.
DEFAULT_SIZE = 25


def run_batch(rows, env=None):
    return [rows[i:i + DEFAULT_SIZE] for i in range(0, len(rows), DEFAULT_SIZE)]
