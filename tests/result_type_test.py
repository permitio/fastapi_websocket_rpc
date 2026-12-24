import asyncio
import gc
import sys
from inspect import getmembers, iscoroutinefunction
from itertools import count
from math import inf, nan
from typing import TYPE_CHECKING, Any
from uuid import UUID
from weakref import ref

import pytest
from pydantic import BaseModel, Field, PrivateAttr, SecretBytes, SecretStr, ValidationError
from typing_extensions import override

from fastapi_websocket_rpc import (
    RpcChannel,
    RpcMessage,
    RpcMethodsBase,
    RpcRequest,
    RpcUtilityMethods,
)
from tests.channel_test import Socket
from tests.wire_peer import Item, NewlyAnsweredMethods, ResultMethods

if TYPE_CHECKING:
    from collections.abc import (
        Callable,
        Sequence,  # noqa: TC004 - the name must be missing at run time.
    )

# Python 3.14 gives both spellings of a union the same name.
OPTIONAL, PIPE = ("Union", "Union") if sys.version_info >= (3, 14) else ("Optional", "unknown-type")

RELEASED_REPLIES = {
    "unannotated": '"result":"3","result_type":"str"',
    "unannotated_none": '"result":"None","result_type":"str"',
    "unannotated_model": '"result":"name=\'a\'","result_type":"str"',
    "unannotated_text": '"result":"None","result_type":"str"',
    "unannotated_nested": (
        '"result":"{\'items\': [Item(name=\'a\')], \'total\': None}","result_type":"str"'
    ),
    "unannotated_nan": '"result":"[nan]","result_type":"str"',
    "unannotated_object": '"result":"opaque","result_type":"str"',
    "text": '"result":"a","result_type":"str"',
    "text_from_int": '"result":"3","result_type":"str"',
    "flag": '"result":true,"result_type":"bool"',
    "flag_from_text": '"result":true,"result_type":"bool"',
    "nothing": '"result":null,"result_type":"unknown-type"',
    "model": '"result":{"name":"a"},"result_type":"Item"',
    "model_from_dict": '"result":{"name":"a"},"result_type":"Item"',
    "model_subclass": '"result":{"name":"a","size":5},"result_type":"Item"',
    "numbers": '"result":[1,2],"result_type":"list"',
    "models": '"result":[{"name":"a"}],"result_type":"list"',
    "mapping": '"result":{"a":1},"result_type":"dict"',
    "anything": '"result":{"name":"a"},"result_type":"Any"',
    "instance": '"result":{"a":1},"result_type":"object"',
    "optional_value": f'"result":4,"result_type":"{OPTIONAL}"',
    "optional_none": f'"result":null,"result_type":"{PIPE}"',
    "quoted_text": '"result":"a","result_type":"unknown-type"',
    "quoted_flag": '"result":true,"result_type":"unknown-type"',
    "quoted_nothing": '"result":null,"result_type":"unknown-type"',
    "quoted_numbers": '"result":[1,2],"result_type":"unknown-type"',
}
NEW_REPLIES = {
    "quoted_text_from_int": '"result":"3","result_type":"unknown-type"',
    "quoted_model": '"result":{"name":"a"},"result_type":"unknown-type"',
    "quoted_anything": '"result":{"a":1},"result_type":"unknown-type"',
    "type_checking_only": '"result":[1,2],"result_type":"unknown-type"',
}


async def sent_frames(methods: RpcMethodsBase, name: str, **mark: object) -> list[str]:
    transport = Socket()
    channel = RpcChannel(methods, transport)
    request = {"method": name, "arguments": {}, "call_id": "1", **mark}
    await channel.on_message({"request": request})
    return [message.model_dump_json() for message in transport.sent]


def frames(reply: str) -> list[str]:
    return [f'{{"request":null,"response":{{{reply},"call_id":"1"}}}}']


@pytest.mark.parametrize(("name", "reply"), RELEASED_REPLIES.items())
async def test_annotation_decides_the_reply(name: str, reply: str) -> None:
    assert await sent_frames(ResultMethods(), name) == frames(reply)


@pytest.mark.parametrize(("name", "reply"), NEW_REPLIES.items())
async def test_quoted_annotation_is_applied(name: str, reply: str) -> None:
    assert await sent_frames(NewlyAnsweredMethods(), name) == frames(reply)


@pytest.mark.parametrize(
    ("name", "reply"),
    [item for item in RELEASED_REPLIES.items() if not item[0].startswith("unannotated")],
)
async def test_mark_changes_no_annotated_method(name: str, reply: str) -> None:
    assert await sent_frames(ResultMethods(), name, typed_results=True) == frames(reply)


class Unannotated(RpcMethodsBase):
    def __init__(self, value: object) -> None:
        self._value = value

    async def value(self):  # noqa: ANN201 - the missing annotation is the case.
        return self._value


class Shy:
    @override
    def __str__(self) -> str:
        return "shy"


CIRCULAR: list[object] = []
CIRCULAR.append(CIRCULAR)


@pytest.mark.parametrize(
    ("value", "result"),
    [
        (None, "null"),
        ("None", '"None"'),
        (True, "true"),
        (1.5, "1.5"),
        ([1, None, (2,)], "[1,null,[2]]"),
        ({"a": {"b": []}}, '{"a":{"b":[]}}'),
        ({1: Item(name="a")}, '{"1":{"name":"a"}}'),
        (UUID(int=1), '"00000000-0000-0000-0000-000000000001"'),
    ],
)
async def test_peer_that_accepts_values_gets_them(value: object, result: str) -> None:
    assert await sent_frames(Unannotated(value), "value", typed_results=True) == frames(
        f'"result":{result},"result_type":"Any"'
    )


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (Shy(), "shy"),
        (nan, "nan"),
        ([inf], "[inf]"),
        (b"\xff", "b'\\\\xff'"),
        (CIRCULAR, "[[...]]"),
        ("\ud800", "?"),
    ],
)
async def test_value_that_json_cannot_carry_is_sent_as_text(value: object, text: str) -> None:
    assert await sent_frames(Unannotated(value), "value", typed_results=True) == frames(
        f'"result":"{text}","result_type":"str"'
    )


async def test_call_accepts_values() -> None:
    transport = Socket()
    await RpcChannel(RpcMethodsBase(), transport).async_call("value", call_id="1")
    [request] = [message.model_dump_json() for message in transport.sent]
    content = '"method":"value","arguments":{},"call_id":"1","typed_results":true'
    assert request == f'{{"request":{{{content}}},"response":null}}'


async def test_warns_once_for_each_method_that_sends_text_to_an_old_peer(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Methods(RpcMethodsBase):
        async def model(self):  # noqa: ANN202 - the missing annotation is the case.
            return Item(name="secret")

        async def nothing(self):  # noqa: ANN202 - the missing annotation is the case.
            return None

        async def text(self):  # noqa: ANN202 - the missing annotation is the case.
            return "secret"

        async def annotated(self) -> int:
            return 3

    await sent_frames(Methods(), "model", typed_results=True)
    await sent_frames(Methods(), "text")
    await sent_frames(Methods(), "annotated")
    assert caplog.records == []
    for _ in range(2):
        await sent_frames(Methods(), "model")
        await sent_frames(Methods(), "nothing")
    warnings = [record.getMessage() for record in caplog.records]
    assert [warning.split("'")[1] for warning in warnings] == ["model", "nothing"]
    assert "typed_results" in warnings[0]
    assert "secret" not in warnings[0]


class Account(BaseModel):
    name: str = "a"
    password: SecretStr = SecretStr("secret")
    key: SecretBytes = SecretBytes(b"secret")
    note: str = Field("secret", exclude=True)
    _cache: str = PrivateAttr("secret")


async def test_hidden_fields_stay_hidden_in_a_value() -> None:
    account = '{"name":"a","password":"**********","key":"**********"}'
    values = {"account": Account(), "more": [Account()], "alone": SecretStr("secret")}
    assert await sent_frames(Unannotated(values), "value", typed_results=True) == frames(
        f'"result":{{"account":{account},"more":[{account}],"alone":"**********"}},'
        '"result_type":"Any"'
    )


class ByName(BaseModel):
    user_name: str = Field("a", alias="userName")


class ByAlias(ByName, serialize_by_alias=True):
    pass


@pytest.mark.parametrize("value", [ByName(), ByAlias(), [ByName(), {"more": ByAlias()}]])
async def test_missing_annotation_sends_the_same_as_any(value: object) -> None:
    class Annotated(Unannotated):
        @override
        async def value(self) -> Any:
            return self._value

    expected = await sent_frames(Annotated(value), "value", typed_results=True)
    assert await sent_frames(Unannotated(value), "value", typed_results=True) == expected


async def test_iterator_is_sent_as_text_and_not_consumed() -> None:
    numbers = count()
    assert await sent_frames(Unannotated(numbers), "value", typed_results=True) == frames(
        '"result":"count(0)","result_type":"str"'
    )
    assert next(numbers) == 0


async def test_model_decides_how_its_fields_are_sent() -> None:
    class Reading(BaseModel):
        celsius: float = nan

    assert await sent_frames(Unannotated(Reading()), "value", typed_results=True) == frames(
        '"result":{"celsius":null},"result_type":"Any"'
    )


async def test_synchronous_method_can_return_an_awaitable() -> None:
    class Methods(RpcMethodsBase):
        def value(self):  # noqa: ANN202 - the missing annotation is the case.
            return asyncio.sleep(0, result=[1])

    assert await sent_frames(Methods(), "value", typed_results=True) == frames(
        '"result":[1],"result_type":"Any"'
    )
    assert await sent_frames(Methods(), "value") == frames('"result":"[1]","result_type":"str"')


def test_request_without_the_mark_has_the_released_bytes() -> None:
    message = RpcMessage(request=RpcRequest(method="value", call_id="1"))
    released = '{"request":{"method":"value","arguments":{},"call_id":"1"},"response":null}'
    assert message.model_dump_json() == released


async def test_result_that_contradicts_its_annotation_gets_no_reply() -> None:
    errors: list[Exception] = []

    async def on_error(_channel: RpcChannel, error: Exception) -> None:
        errors.append(error)

    transport = Socket()
    channel = RpcChannel(ResultMethods(), transport)
    channel.register_error_handler([on_error])
    await channel.on_message({"request": {"method": "invalid", "call_id": "1"}})
    assert transport.sent == []
    assert [type(error) for error in errors] == [ValidationError]
    assert not channel.isClosed()
    await channel.on_message({"request": {"method": "text", "call_id": "1"}})
    assert [message.model_dump_json() for message in transport.sent] == frames(
        RELEASED_REPLIES["text"]
    )


def test_every_result_method_has_an_expected_reply() -> None:
    for methods, replies in (
        (ResultMethods, {*RELEASED_REPLIES, "invalid"}),
        (NewlyAnsweredMethods, NEW_REPLIES),
    ):
        names = {name for name, _ in getmembers(methods, iscoroutinefunction) if name[0] != "_"}
        assert names == set(replies)


async def test_built_in_methods_keep_their_result_types() -> None:
    assert await sent_frames(RpcMethodsBase(), "_ping_") == frames(
        '"result":"pong","result_type":"str"'
    )
    [reply] = await sent_frames(RpcMethodsBase(), "_get_channel_id_")
    assert '"result_type":"str"' in reply
    [reply] = await sent_frames(RpcUtilityMethods(), "get_process_details")
    assert '"result_type":"ProcessDetails"' in reply

    transport = Socket()
    channel = RpcChannel(RpcUtilityMethods(), transport)
    await channel.async_call("echo", call_id="saved")
    saved = {"result": "a", "result_type": "str", "call_id": "saved"}
    await channel.on_message({"response": saved})
    arguments = {"call_id": "saved"}
    await channel.on_message(
        {"request": {"method": "get_response", "arguments": arguments, "call_id": "1"}}
    )
    assert [transport.sent[-1].model_dump_json()] == frames(
        '"result":{"result":"a","result_type":"str","call_id":"saved"},"result_type":"Any"'
    )
    assert (channel.requests, channel.responses) == ({}, {})


async def test_annotation_is_read_once_for_all_connections() -> None:
    schemas = 0

    class Text(str):
        __slots__ = ()

        @classmethod
        def __get_pydantic_core_schema__(
            cls, _source: object, handler: "Callable[[type], object]"
        ) -> object:
            nonlocal schemas
            schemas += 1
            return handler(str)

    class Methods(RpcMethodsBase):
        async def text(self) -> Text:
            return Text("a")

    for _ in range(3):
        assert await sent_frames(Methods(), "text") == frames('"result":"a","result_type":"Text"')
    assert schemas == 1


async def test_methods_made_for_one_connection_are_released() -> None:
    async def connect() -> ref[type]:
        class Methods(RpcMethodsBase):
            async def flag(self) -> bool:
                return True

        assert await sent_frames(Methods(), "flag") == frames(RELEASED_REPLIES["flag"])
        return ref(Methods)

    methods = await connect()
    gc.collect()
    assert methods() is None


async def test_channel_can_choose_the_return_type() -> None:
    class Channel(RpcChannel):
        @override
        def get_return_type(self, method: "Callable[..., object]") -> object:
            return Any

    transport = Socket()
    channel = Channel(ResultMethods(), transport)
    await channel.on_message({"request": {"method": "numbers", "call_id": "1"}})
    [reply] = transport.sent
    assert reply.response is not None
    assert (reply.response.result, reply.response.result_type) == ([1, 2], "Any")


if sys.version_info >= (3, 14):

    async def test_lazy_annotation_of_a_missing_name() -> None:
        class Methods(RpcMethodsBase):
            async def numbers(self) -> Sequence[int]:
                return [1, 2]

        assert await sent_frames(Methods(), "numbers") == frames(
            '"result":[1,2],"result_type":"unknown-type"'
        )
