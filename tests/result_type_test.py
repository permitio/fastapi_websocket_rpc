import sys
from inspect import getmembers, iscoroutinefunction
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from fastapi_websocket_rpc import RpcChannel, RpcMethodsBase, RpcUtilityMethods
from tests.channel_test import Socket
from tests.wire_peer import NewlyAnsweredMethods, ResultMethods

if TYPE_CHECKING:
    from collections.abc import Sequence  # noqa: TC004 - the name must be missing at run time.

# Python 3.14 gives both spellings of a union the same name.
OPTIONAL, PIPE = ("Union", "Union") if sys.version_info >= (3, 14) else ("Optional", "unknown-type")

RELEASED_REPLIES = {
    "unannotated": '"result":"3","result_type":"str"',
    "unannotated_none": '"result":"None","result_type":"str"',
    "unannotated_model": '"result":"name=\'a\'","result_type":"str"',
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


async def sent_frames(methods: RpcMethodsBase, name: str) -> list[str]:
    transport = Socket()
    channel = RpcChannel(methods, transport)
    await channel.on_message({"request": {"method": name, "arguments": {}, "call_id": "1"}})
    return [message.model_dump_json() for message in transport.sent]


def frames(reply: str) -> list[str]:
    return [f'{{"request":null,"response":{{{reply},"call_id":"1"}}}}']


@pytest.mark.parametrize(("name", "reply"), RELEASED_REPLIES.items())
async def test_annotation_decides_the_reply(name: str, reply: str) -> None:
    assert await sent_frames(ResultMethods(), name) == frames(reply)


@pytest.mark.parametrize(("name", "reply"), NEW_REPLIES.items())
async def test_quoted_annotation_is_applied(name: str, reply: str) -> None:
    assert await sent_frames(NewlyAnsweredMethods(), name) == frames(reply)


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


if sys.version_info >= (3, 14):

    async def test_lazy_annotation_of_a_missing_name() -> None:
        class Methods(RpcMethodsBase):
            async def numbers(self) -> Sequence[int]:
                return [1, 2]

        assert await sent_frames(Methods(), "numbers") == frames(
            '"result":[1,2],"result_type":"unknown-type"'
        )
