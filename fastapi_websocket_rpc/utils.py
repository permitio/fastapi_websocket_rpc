import uuid


def gen_uid() -> str:
    """Generate a compact UUID."""
    return uuid.uuid4().hex
