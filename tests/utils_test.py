from datetime import UTC, datetime, timedelta

import pytest

from fastapi_websocket_rpc.schemas import RpcRequest
from fastapi_websocket_rpc.utils import RandomUtils, StringUtils, gen_token, pydantic_parse


def test_random_ids_and_date_bounds() -> None:
    assert len(bytes.fromhex(RandomUtils.gen_cookie_id())) == 16
    assert len(bytes.fromhex(gen_token())) == 32
    with pytest.raises(ValueError, match="positive even"):
        gen_token(5)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = start + timedelta(seconds=30)
    assert start <= RandomUtils.random_datetime(start, end) < end
    with pytest.raises(ValueError, match="at least one"):
        RandomUtils.random_datetime(start, start)


def test_random_date_follows_the_time_zone_of_the_only_bound() -> None:
    for zone in (None, UTC):
        now = datetime.now(zone)
        end = now + timedelta(hours=1)
        assert now <= RandomUtils.random_datetime(end=end) < end
        assert now <= RandomUtils.random_datetime(start=now) < now + timedelta(days=1)


def test_name_conversion_and_request_parsing() -> None:
    assert StringUtils.convert_camelcase_to_underscore("RPCServer") == "rpc_server"
    assert StringUtils.convert_camelcase_to_underscore("RPCServer", lower=False) == "RPC_SERVER"
    request = pydantic_parse(RpcRequest, {"method": "example"})
    assert request.arguments == {}
