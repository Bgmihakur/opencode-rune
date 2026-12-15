import json


def append_record(path, record):
    # BUG: does not ensure a newline boundary or validate records.
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")


def recover(path):
    # BUG: crashes on blank or truncated trailing lines and never repairs the file.
    records = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            records.append(json.loads(line))
    return records
