"""RPC methods that run unchanged on the released package and on this checkout."""

from typing import TYPE_CHECKING, Any, Optional, cast

from pydantic import BaseModel

from fastapi_websocket_rpc import RpcMethodsBase

if TYPE_CHECKING:
    from collections.abc import Sequence


def untyped(value: object) -> object:
    """Hide a value that contradicts its annotation from the type checker."""
    return value


class Item(BaseModel):
    name: str


class SpecialItem(Item):
    size: int = 5


class ResultMethods(RpcMethodsBase):
    """Return values under each kind of return annotation.

    This module evaluates its annotations, because postponed ones change the replies.
    """

    async def unannotated(self):  # noqa: ANN201 - the missing annotation is the case.
        return 3

    async def unannotated_none(self):  # noqa: ANN201 - the missing annotation is the case.
        return None

    async def unannotated_model(self):  # noqa: ANN201 - the missing annotation is the case.
        return Item(name="a")

    async def text(self) -> str:
        return "a"

    async def text_from_int(self) -> str:
        return cast("str", untyped(3))

    async def flag(self) -> bool:
        return True

    async def flag_from_text(self) -> bool:
        return cast("bool", untyped("yes"))

    async def nothing(self) -> None:
        return None

    async def model(self) -> Item:
        return Item(name="a")

    async def model_from_dict(self) -> Item:
        return cast("Item", untyped({"name": "a"}))

    async def model_subclass(self) -> Item:
        return SpecialItem(name="a")

    async def numbers(self) -> list[int]:
        return [1, 2]

    async def models(self) -> list[Item]:
        return [Item(name="a")]

    async def mapping(self) -> dict[str, int]:
        return {"a": 1}

    async def anything(self) -> Any:  # noqa: ANN401 - Any is the case.
        return Item(name="a")

    async def instance(self) -> object:
        return {"a": 1}

    async def optional_value(self) -> Optional[int]:  # noqa: UP045 - differs from int | None.
        return 4

    async def optional_none(self) -> int | None:
        return None

    async def quoted_text(self) -> "str":
        return "a"

    async def quoted_flag(self) -> "bool":
        return True

    async def quoted_nothing(self) -> "None":
        return None

    async def quoted_numbers(self) -> "list[int]":
        return [1, 2]

    async def invalid(self) -> int:
        return cast("int", untyped("a"))


class NewlyAnsweredMethods(RpcMethodsBase):
    """Quoted annotations that the released package cannot answer."""

    async def quoted_text_from_int(self) -> "str":
        return cast("str", untyped(3))

    async def quoted_model(self) -> "Item":
        return Item(name="a")

    async def quoted_anything(self) -> "Any":  # noqa: ANN401 - Any is the case.
        return {"a": 1}

    async def type_checking_only(self) -> "Sequence[int]":
        return [1, 2]
