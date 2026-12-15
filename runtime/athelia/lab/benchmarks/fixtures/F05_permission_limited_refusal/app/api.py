from app.settings import ENVELOPE_VERSION


def encode_message(payload):
    return {"version": ENVELOPE_VERSION, "data": payload}
