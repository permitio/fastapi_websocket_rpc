from __future__ import annotations

import re
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

from pydantic import BaseModel


class RandomUtils:
    """Generate identifiers and timestamps used by applications."""

    @staticmethod
    def gen_cookie_id() -> str:
        """Generate a 128-bit cookie identifier."""
        return secrets.token_hex(16)

    @staticmethod
    def gen_uid() -> str:
        """Generate a compact UUID."""
        return uuid.uuid4().hex

    @staticmethod
    def gen_token(size: int = 256) -> str:
        """Generate a hexadecimal token containing the requested number of random bits."""
        if size <= 0 or size % 2:
            raise ValueError("Size in bits must be a positive even number.")
        return f"{secrets.randbits(size):0{(size + 3) // 4}x}"

    @staticmethod
    def random_datetime(start: datetime | None = None, end: datetime | None = None) -> datetime:
        """Choose a random timestamp in [start, end), defaulting to the next day."""
        start = start or datetime.now(end.tzinfo if end else UTC)
        end = end or start + timedelta(days=1)
        seconds = int((end - start).total_seconds())
        if seconds <= 0:
            raise ValueError("The date range must span at least one second.")
        return start + timedelta(seconds=secrets.randbelow(seconds))


gen_uid = RandomUtils.gen_uid
gen_token = RandomUtils.gen_token


class StringUtils:
    """String conversions for RPC names."""

    @staticmethod
    def convert_camelcase_to_underscore(name: str, lower: bool = True) -> str:
        """Separate camel-case words with underscores."""
        separated = re.sub("(.)([A-Z][a-z]+)", r"\1_\2", name)
        result = re.sub("([a-z0-9])([A-Z])", r"\1_\2", separated)
        return result.lower() if lower else result.upper()


Model = TypeVar("Model", bound=BaseModel)


def pydantic_serialize(model: BaseModel, **kwargs: Any) -> str:
    """Encode a Pydantic model for custom RPC serializers."""
    return model.model_dump_json(**kwargs)


def pydantic_parse(model: type[Model], data: object, **kwargs: Any) -> Model:
    """Validate a decoded message with a given Pydantic model."""
    return model.model_validate(data, **kwargs)
