from app.settings import ENVELOPE_VERSION


def handle_message(message):
    if message.get("version") != ENVELOPE_VERSION:
        raise ValueError("unsupported envelope")
    return message["data"]
