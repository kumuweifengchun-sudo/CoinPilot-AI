import json
from decimal import Decimal

import pytest
from PyQt6.QtNetwork import QNetworkProxy

from coinpilot_ai.market.client import MarketClient
from coinpilot_ai.market.providers import parse_stream_price, stream_subscription
from coinpilot_ai.market.streaming import PriceStream
from coinpilot_ai.ui.qt import require
from test_network import Manager


class ClockedPriceStream(PriceStream):
    test_time: list[float]


class Signal:
    def __init__(self):
        self.callbacks = []

    def connect(self, callback):
        self.callbacks.append(callback)

    def emit(self, *args):
        for callback in self.callbacks:
            callback(*args)


class Socket:
    def __init__(self):
        self.connected = Signal()
        self.textMessageReceived = Signal()
        self.disconnected = Signal()
        self.errorOccurred = Signal()
        self.sent = []
        self.aborted = self.deleted = False

    def setProxy(self, proxy):
        self.proxy = proxy

    def open(self, url):
        self.url = url.toString()

    def sendTextMessage(self, text):
        self.sent.append(text)

    def ping(self):
        self.sent.append("<ping frame>")

    def abort(self):
        self.aborted = True
        self.disconnected.emit()

    def deleteLater(self):
        self.deleted = True


def okx_ticker(price="123", inst_id="BTC-USDT-SWAP"):
    return json.dumps({
        "arg": {"channel": "tickers", "instId": inst_id},
        "data": [{"instId": inst_id, "instType": "SWAP", "last": price}],
    })


@pytest.fixture
def stream(app):
    now = [100.0]
    instance = ClockedPriceStream("BTCUSDT", "auto", QNetworkProxy(), socket_factory=Socket, clock=lambda: now[0])
    instance.test_time = now
    instance.start()
    yield instance
    instance.close()


def test_okx_stream_price_and_ignored_messages():
    assert parse_stream_price("okx", "BTCUSDT", okx_ticker("123")) == Decimal("123")
    assert parse_stream_price("okx", "BTCUSDT", "pong") is None
    assert parse_stream_price("okx", "BTCUSDT", '{"event":"subscribe","arg":{"channel":"tickers","instId":"BTC-USDT-SWAP"}}') is None
    assert parse_stream_price("okx", "BTCUSDT", okx_ticker("123", "ETH-USDT-SWAP")) is None


@pytest.mark.parametrize("message", [
    "bad",
    "[]",
    '{"code":-1}',
    okx_ticker("NaN"),
    okx_ticker("0"),
    okx_ticker("Infinity"),
    '{"event":"error"}',
    '{"success":false}',
])
def test_invalid_stream_data(message):
    with pytest.raises(ValueError):
        parse_stream_price("okx", "BTCUSDT", message)


def test_burst_coalesces_and_latest_price_wins(stream):
    results = []
    stream.price_ready.connect(lambda *args: results.append(args))
    for price in range(1, 100):
        stream.socket.textMessageReceived.emit(okx_ticker(str(price)))
    assert stream.healthy() and not results
    stream._flush()
    assert results == [("BTCUSDT", Decimal("99"), "okx")]
    stream._flush()
    assert len(results) == 1


def test_disconnect_retries_and_ignores_late_messages(stream):
    old = stream.socket
    old.errorOccurred.emit(1)
    old.disconnected.emit()
    old.textMessageReceived.emit(okx_ticker())
    assert stream.source == "okx" and stream.retry.interval() == 1000
    assert not stream.healthy() and stream.pending_price is None
    stream.start()
    stream.socket.connected.emit()
    assert json.loads(stream.socket.sent[0])["args"][0]["instId"] == "BTC-USDT-SWAP"
    assert old.aborted and old.deleted


def test_heartbeat_does_not_hide_stale_subscription(stream):
    stream.test_time[0] += 15
    stream._check()
    assert stream.socket.sent == ["ping"]
    stream.socket.textMessageReceived.emit("pong")
    stream.test_time[0] += 15
    stream._check()
    assert stream.socket is None and stream.source == "okx"


def test_fixed_source_backoff_and_shutdown(app):
    stream = PriceStream("BTCUSDT", "okx", QNetworkProxy(), socket_factory=Socket)
    for attempt in range(8):
        stream.start()
        require(stream.socket).errorOccurred.emit(1)
        assert stream.source == "okx"
        assert stream.retry.interval() == min(30_000, 1000 * 2 ** attempt)
    stream.close()
    stream.start()
    assert not stream.retry.isActive() and stream.socket is None


@pytest.fixture
def client(app, tmp_path):
    def factory(*args, **kwargs):
        return PriceStream(*args, socket_factory=Socket, **kwargs)
    instance = MarketClient(tmp_path, manager=Manager(), stream_factory=factory)
    yield instance
    instance.close()


def test_stream_suppresses_polling_and_stale_http_results(client):
    results = []
    client.price_ready.connect(lambda *args: results.append(args))
    client.refresh_prices(["BTCUSDT", "BTCUSDT"])
    stream = client.streams["BTCUSDT"]
    old_reply = client.manager.replies[0]
    stream.socket.textMessageReceived.emit(okx_ticker("200"))
    old_reply.complete(status=503)
    assert not results and not client.price_jobs
    stream._flush()
    client.refresh_prices(["BTCUSDT"])
    assert len(client.manager.requests) == 1
    assert results == [("BTCUSDT", Decimal("200"), "", "okx")]
    stream.socket.errorOccurred.emit(1)
    assert len(client.manager.requests) == 2
    client.manager.replies[-1].complete()
    assert len(results) == 2


def test_stream_aborts_pending_http_and_symbol_removal(client):
    client.refresh_prices(["BTCUSDT", "ETHUSDT"])
    stream = client.streams["BTCUSDT"]
    stream.socket.textMessageReceived.emit(okx_ticker())
    stream._flush()
    assert client.manager.replies[0].aborted
    client.refresh_prices(["ETHUSDT"])
    assert stream.closed and set(client.streams) == {"ETHUSDT"}


def test_proxy_and_source_changes_clear_old_streams(client):
    client.refresh_prices(["BTCUSDT"])
    old = client.streams["BTCUSDT"]
    client.set_proxy({"proxy_enabled": True, "proxy_type": "socks5", "proxy_host": "127.0.0.1", "proxy_port": 7897})
    assert old.closed and not client.streams
    client.refresh_prices(["BTCUSDT"])
    assert client.streams["BTCUSDT"].socket.proxy.type() == QNetworkProxy.ProxyType.Socks5Proxy
    old = client.streams["BTCUSDT"]
    client.set_proxy({"proxy_enabled": False})
    assert old.closed and not client.streams
    client.refresh_prices(["BTCUSDT"])
    assert client.streams["BTCUSDT"].socket.proxy.type() == QNetworkProxy.ProxyType.NoProxy
    old = client.streams["BTCUSDT"]
    client.set_source("okx")
    assert old.closed and not client.streams
    client.refresh_prices(["BTCUSDT"])
    assert client.streams["BTCUSDT"].source == "okx"
    client.close()
    assert not client.streams and not client.pending


def test_okx_heartbeat():
    now = [100.0]
    stream = PriceStream("BTCUSDT", "okx", QNetworkProxy(), socket_factory=Socket, clock=lambda: now[0])
    stream.start()
    require(stream.socket).connected.emit()
    now[0] += 15
    stream._check()
    assert isinstance(stream.socket, Socket)
    assert stream.socket.sent[-1] == "ping"
    assert stream_subscription("okx", "BTCUSDT")[0].startswith("wss://")
    stream.close()
