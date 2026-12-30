from decimal import Decimal

import pytest
from PyQt6.QtCore import QBuffer, QIODevice
from PyQt6.QtGui import QColor, QImage
from PyQt6.QtNetwork import QNetworkReply

from coinpilot_ai.market.client import MarketClient
from coinpilot_ai.market.providers import parse_provider_price

OKX_TICKER = b'{"code":"0","data":[{"instId":"BTC-USDT-SWAP","instType":"SWAP","last":"123.456","ts":"1700000000000"}]}'


class Signal:
    def __init__(self):
        self.callbacks = []

    def connect(self, callback):
        self.callbacks.append(callback)

    def emit(self):
        for callback in self.callbacks:
            callback()


class Reply:
    def __init__(self):
        self.finished = Signal()
        self.aborted = False
        self.deleted = False
        self.data = b""
        self.status = 200
        self.network_error = QNetworkReply.NetworkError.NoError

    def error(self):
        return self.network_error

    def attribute(self, _):
        return self.status

    def readAll(self):
        return self.data

    def abort(self):
        self.aborted = True

    def deleteLater(self):
        self.deleted = True

    def complete(self, data=OKX_TICKER, status=200, error=None):
        self.data, self.status = data, status
        self.network_error = error or QNetworkReply.NetworkError.NoError
        self.finished.emit()


class Manager:
    def __init__(self):
        self.requests = []
        self.replies = []

    def setProxy(self, proxy):
        self.proxy = proxy

    def clearConnectionCache(self):
        pass

    def get(self, request):
        self.requests.append(request)
        reply = Reply()
        self.replies.append(reply)
        return reply


@pytest.fixture
def client(app, tmp_path):
    instance = MarketClient(tmp_path, manager=Manager(), source="okx", streaming=False)
    yield instance
    instance.close()


def test_pending_requests_deduplicate_and_release(client):
    results = []
    client.price_ready.connect(lambda *args: results.append(args))
    client.refresh_prices(["BTCUSDT", "BTCUSDT"])
    client.refresh_prices(["BTCUSDT"])
    assert len(client.manager.requests) == 1
    assert client.manager.requests[0].transferTimeout() == 3000
    assert "www.okx.com" in client.manager.requests[0].url().toString()
    client.manager.replies[0].complete()
    assert results == [("BTCUSDT", Decimal("123.456"), "", "okx")]
    assert not client.pending
    client.refresh_prices(["BTCUSDT"])
    assert len(client.manager.requests) == 2


@pytest.mark.parametrize("data", [
    b"{}", b"[]", b"null", b"bad",
    b'{"code":"0","data":[{"instId":"BTC-USDT-SWAP","instType":"SWAP","last":"NaN"}]}',
    b'{"code":"0","data":[{"instId":"BTC-USDT-SWAP","instType":"SWAP","last":"-3"}]}',
    b'{"code":"0","data":[{"instId":"BTC-USDT-SWAP","instType":"SWAP","last":"0"}]}',
    b'{"code":"0","data":[{"instId":"BTC-USDT-SWAP","instType":"SWAP","last":"1e1000"}]}',
])
def test_invalid_response(data):
    with pytest.raises(ValueError):
        parse_provider_price("okx", "BTCUSDT", data)


@pytest.mark.parametrize("status,error", [
    (400, None),
    (500, None),
    (None, QNetworkReply.NetworkError.TimeoutError),
    (None, QNetworkReply.NetworkError.HostNotFoundError),
])
def test_failure_emits_chinese_status(client, status, error):
    results = []
    client.price_ready.connect(lambda *args: results.append(args))
    client.refresh_prices(["BTCUSDT"])
    client.manager.replies[-1].complete(status=status, error=error)
    assert results[-1][1] is None
    assert results[-1][2] in ("OKX：交易对无效", "OKX：网络请求失败")
    assert not client.pending


def test_old_reply_cannot_replace_new_request(client):
    results = []
    client.price_ready.connect(lambda *args: results.append(args))
    client.refresh_prices(["BTCUSDT"])
    old = client.manager.replies[-1]
    client.cancel("price")
    client.refresh_prices(["BTCUSDT"])
    new = client.manager.replies[-1]
    old.complete(b'{"code":"0","data":[{"instId":"BTC-USDT-SWAP","instType":"SWAP","last":"1"}]}')
    assert results == []
    assert client.pending[("price", "BTCUSDT")] is new
    new.complete(b'{"code":"0","data":[{"instId":"BTC-USDT-SWAP","instType":"SWAP","last":"2"}]}')
    assert results[0][1] == Decimal("2")
    assert old.aborted and old.deleted


def test_removed_sources_rejected_by_client(client):
    for removed in ("binance", "bybit"):
        with pytest.raises(ValueError, match="不支持"):
            client.set_source(removed)


def png_bytes():
    image = QImage(16, 16, QImage.Format.Format_ARGB32)
    image.fill(QColor("#ff9900"))
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    return buffer.data().data()


def test_icons_validate_cache_and_report_fallback(client, tmp_path):
    icons, finished = [], []
    client.icon_ready.connect(lambda *args: icons.append(args))
    client.icons_finished.connect(lambda *args: finished.append(args))
    (tmp_path / "BTC.png").write_bytes(b"broken")
    client.reload_icons(["BTCUSDT", "SOLUSDT"])
    client.manager.replies[0].complete(png_bytes())
    client.manager.replies[1].complete(b"not an image")
    assert len(icons) == 1
    assert not QImage(str(tmp_path / "BTC.png")).isNull()
    assert not (tmp_path / "SOL.png").exists()
    assert finished == [(1, 1)]
    count = len(client.manager.requests)
    client.reload_icons(["BTCUSDT"])
    assert len(client.manager.requests) == count


def test_icon_reload_invalidates_inflight_download(client, tmp_path):
    client.reload_icons(["BTCUSDT"])
    old = client.manager.replies[-1]
    client.reload_icons(["BTCUSDT"], clear=True)
    old.complete(png_bytes())
    assert not (tmp_path / "BTC.png").exists()
    assert old.aborted


def test_shutdown_aborts_all_and_ignores_late_results(client):
    results = []
    client.price_ready.connect(lambda *args: results.append(args))
    client.refresh_prices(["BTCUSDT", "ETHUSDT"])
    client.reload_icons(["BTCUSDT"])
    client.close()
    assert not client.pending
    for reply in client.manager.replies:
        assert reply.aborted and reply.deleted
        reply.complete()
    assert results == []
    count = len(client.manager.requests)
    client.refresh_prices(["SOLUSDT"])
    assert len(client.manager.requests) == count


def test_auto_mode_uses_okx_and_reports_failure_for_retry(client):
    client.set_source("auto")
    results = []
    client.price_ready.connect(lambda *args: results.append(args))
    client.refresh_prices(["BTCUSDT"])
    assert "www.okx.com" in client.manager.requests[0].url().toString()
    client.manager.replies[0].complete(status=503)
    assert len(results) == 1
    assert results[0][1] is None and results[0][3] == ""
    assert "OKX" in results[0][2]
    assert not client.price_jobs
    client.refresh_prices(["BTCUSDT"])
    assert len(client.manager.requests) == 2


def test_proxy_change_cancels_both_request_types_and_ignores_old_results(client):
    from PyQt6.QtNetwork import QNetworkProxy
    assert client.manager.proxy.type() == QNetworkProxy.ProxyType.NoProxy
    results = []
    client.price_ready.connect(lambda *args: results.append(args))
    client.refresh_prices(["BTCUSDT"])
    client.reload_icons(["BTCUSDT"])
    old = client.manager.replies.copy()
    client.set_proxy({"proxy_enabled": True, "proxy_type": "http", "proxy_host": "localhost", "proxy_port": 8080})
    assert all(reply.aborted for reply in old)
    assert not client.pending and not client.price_jobs
    assert client.manager.proxy.type() == QNetworkProxy.ProxyType.HttpProxy
    assert client.manager.proxy.port() == 8080
    client.refresh_prices(["BTCUSDT"])
    for reply in old:
        reply.complete()
    assert not results
    client.manager.replies[-1].complete()
    assert results == [("BTCUSDT", Decimal("123.456"), "", "okx")]


def test_icons_prefer_cloud_relay_when_configured(client):
    class _Relay:
        configured = True

        def icon_target(self, base):
            return f"https://cloud.example.invalid/api/v1/assets/icon/{base}", {
                "Accept": "image/png",
                "Authorization": "Bearer icon-token",
            }

    client.set_cloud_relay(_Relay())
    icons = []
    client.icon_ready.connect(lambda *args: icons.append(args))
    client.reload_icons(["BTCUSDT"])
    req = client.manager.requests[-1]
    assert req.url().toString() == "https://cloud.example.invalid/api/v1/assets/icon/BTC"
    assert bytes(req.rawHeader(b"Authorization")) == b"Bearer icon-token"
    client.manager.replies[-1].complete(png_bytes())
    assert len(icons) == 1
