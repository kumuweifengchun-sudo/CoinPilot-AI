import json
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import pytest

from coinpilot_ai.core.config import validate_config
from coinpilot_ai.market.providers import parse_provider_price, parse_stream_price, price_url, stream_subscription


OKX_PAYLOAD = {"code": "0", "data": [{"instId": "BTC-USDT-SWAP", "instType": "SWAP", "last": "123.456"}]}


def test_perpetual_request_mapping():
    assert parse_qs(urlparse(price_url("okx", "BTCUSDT")).query) == {"instId": ["BTC-USDT-SWAP"]}
    assert parse_provider_price("okx", "BTCUSDT", json.dumps(OKX_PAYLOAD)) == Decimal("123.456")


@pytest.mark.parametrize("removed_source", ["binance", "bybit"])
def test_removed_providers_are_rejected(removed_source):
    with pytest.raises(ValueError, match="不支持"):
        price_url(removed_source, "BTCUSDT")
    with pytest.raises(ValueError):
        parse_provider_price(removed_source, "BTCUSDT", "{}")
    with pytest.raises(ValueError, match="不支持"):
        stream_subscription(removed_source, "BTCUSDT")
    with pytest.raises(ValueError):
        parse_stream_price(removed_source, "BTCUSDT", "{}")


def test_wrong_instrument_and_broken_payload_rejected():
    with pytest.raises(ValueError):
        parse_provider_price("okx", "ETHUSDT", json.dumps(OKX_PAYLOAD))
    for raw in ("null", "[]", "{}", "bad", '{"data": []}'):
        with pytest.raises(ValueError):
            parse_provider_price("okx", "BTCUSDT", raw)


@pytest.mark.parametrize("payload", [
    {"code": "51001", "data": []},
    {"code": "0", "data": [{"instId": "BTC-USDT-SWAP", "instType": "SPOT", "last": "1"}]},
    {"code": "0", "data": [{"instId": "BTC-USDT-SWAP", "instType": "SWAP", "last": "NaN"}]},
    {"code": "0", "data": [{"instId": "BTC-USDT-SWAP", "instType": "SWAP", "last": "0"}]},
])
def test_api_errors_derivatives_and_bad_prices_rejected(payload):
    with pytest.raises(ValueError):
        parse_provider_price("okx", "BTCUSDT", json.dumps(payload))


def test_unknown_quote_is_not_guessed_for_okx():
    for rejected in ("BTCUSDC", "USDC", "USDT"):
        with pytest.raises(ValueError, match="仅支持 USDT 交易对"):
            price_url("okx", rejected)
    assert parse_qs(urlparse(price_url("okx", "BTC")).query) == {"instId": ["BTC-USDT-SWAP"]}


def test_source_config_migration_and_bad_values():
    assert validate_config({})[0]["price_source"] == "auto"
    assert validate_config({"price_source": "okx"})[0]["price_source"] == "okx"
    assert validate_config({"price_source": "binance"})[1] == ["price_source"]
    assert validate_config({"price_source": "bybit"})[1] == ["price_source"]
    assert validate_config({"price_source": []})[1] == ["price_source"]
