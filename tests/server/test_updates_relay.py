"""云端 GitHub Releases 更新中转接口离线测试（使用 httpx.MockTransport，不联网）。"""
from __future__ import annotations

import hashlib
import json

from fastapi.testclient import TestClient
import httpx
import pytest

from coinpilot_ai.server.app import create_app
from coinpilot_ai.server.config import ServerConfig
from coinpilot_ai.server.okx_public import OkxPublicClient
from coinpilot_ai.server.updates import (
    GITHUB_RELEASE_API,
    UPDATE_REPOSITORY,
    UpdateRelay,
    allowed_upstream_url,
    validate_asset_name,
    validate_tag,
)
from tests.server.test_server_api import _MemoryStore

TOKEN = "updates-test-token-123456"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
TAG = "v0.2.0"
INSTALLER_NAME = "CoinPilotAI-Setup-0.2.0-x64.exe"
CHECKSUM_NAME = INSTALLER_NAME + ".sha256"
INSTALLER_BYTES = b"MZ" + b"cloud-relay-installer" * 100
INSTALLER_SHA = hashlib.sha256(INSTALLER_BYTES).hexdigest()


def _release_payload() -> dict[str, object]:
    base = f"https://github.com/{UPDATE_REPOSITORY}/releases/download/{TAG}/"
    return {
        "tag_name": TAG,
        "draft": False,
        "prerelease": False,
        "body": "cloud relay release",
        "assets": [
            {"name": INSTALLER_NAME, "size": len(INSTALLER_BYTES), "browser_download_url": base + INSTALLER_NAME},
            {"name": CHECKSUM_NAME, "size": 100, "browser_download_url": base + CHECKSUM_NAME},
        ],
    }


def _make_client(handler, *, cache_ttl: float = 300.0, github_token: str = "gh-secret") -> tuple[TestClient, UpdateRelay]:
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    relay = UpdateRelay(client=http_client, cache_ttl=cache_ttl, github_token=github_token)
    cfg = ServerConfig(
        database_url="postgresql://unused",
        api_token=TOKEN,
        okx_base_url="https://example.invalid",
        default_symbols=("BTC-USDT-SWAP",),
        sync_bars=("1H",),
        sync_enabled=False,
        execution_enabled=False,
    )
    app = create_app(
        cfg,
        store=_MemoryStore(),
        okx=OkxPublicClient("https://example.invalid"),
        update_relay=relay,
    )
    return TestClient(app), relay


def test_tag_asset_and_upstream_url_validation() -> None:
    assert validate_tag("v1.2.3") == "v1.2.3"
    assert validate_tag("v1.2.3.4") == "v1.2.3.4"
    for bad_tag in ("1.2.3", "v1.2.3-beta", "../v1.0.0", "v65536.0.0"):
        with pytest.raises(ValueError):
            validate_tag(bad_tag)

    name, max_bytes = validate_asset_name(TAG, INSTALLER_NAME)
    assert name == INSTALLER_NAME and max_bytes == 512 * 1024 * 1024
    sha_name, sha_max = validate_asset_name(TAG, CHECKSUM_NAME)
    assert sha_name == CHECKSUM_NAME and sha_max == 4096
    for bad_name in ("other.exe", "../" + INSTALLER_NAME, "CoinPilotAI-Setup-0.9.9-x64.exe"):
        with pytest.raises(ValueError):
            validate_asset_name(TAG, bad_name)

    assert allowed_upstream_url(f"https://github.com/{UPDATE_REPOSITORY}/releases/download/{TAG}/{INSTALLER_NAME}")
    assert allowed_upstream_url("https://objects.githubusercontent.com/pkg?sig=1")
    assert allowed_upstream_url("https://release-assets.githubusercontent.com/pkg?sig=1")
    for bad_url in (
        "http://github.com/x",
        "https://evil.invalid/setup.exe",
        "https://user:pass@github.com/x",
        "https://github.com/other/repo/releases/download/v1/setup.exe",
        "https://objects.githubusercontent.com:444/pkg",
    ):
        assert not allowed_upstream_url(bad_url)


def test_updates_latest_auth_cache_refresh_and_error_mapping() -> None:
    calls = 0
    upstream_status = 200

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        assert str(request.url) == GITHUB_RELEASE_API
        assert request.headers.get("authorization") == "Bearer gh-secret"
        calls += 1
        if upstream_status != 200:
            return httpx.Response(upstream_status, json={"message": "upstream error"})
        return httpx.Response(200, json=_release_payload())

    client, _ = _make_client(handler, cache_ttl=300.0)
    with client:
        assert client.get("/api/v1/updates/latest").status_code == 401
        r1 = client.get("/api/v1/updates/latest", headers=HEADERS)
        r2 = client.get("/api/v1/updates/latest", headers=HEADERS)
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json()["tag_name"] == TAG
        assert calls == 1

        r3 = client.get("/api/v1/updates/latest?refresh=true", headers=HEADERS)
        assert r3.status_code == 200 and calls == 2

        upstream_status = 429
        assert client.get("/api/v1/updates/latest?refresh=true", headers=HEADERS).status_code == 429
        upstream_status = 404
        assert client.get("/api/v1/updates/latest?refresh=true", headers=HEADERS).status_code == 404


def test_updates_asset_streams_follows_trusted_redirect_and_strips_token() -> None:
    seen_auth: list[tuple[str, str | None]] = []
    redirect_target = {"url": "https://release-assets.githubusercontent.com/pkg-bin"}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_auth.append((url, request.headers.get("authorization")))
        if url.endswith("/" + CHECKSUM_NAME):
            return httpx.Response(200, content=f"{INSTALLER_SHA}  {INSTALLER_NAME}\n".encode("utf-8"))
        if url.endswith("/" + INSTALLER_NAME):
            return httpx.Response(302, headers={"Location": redirect_target["url"]})
        if url == "https://release-assets.githubusercontent.com/pkg-bin":
            return httpx.Response(200, content=INSTALLER_BYTES, headers={"Content-Length": str(len(INSTALLER_BYTES))})
        return httpx.Response(404)

    client, _ = _make_client(handler)
    with client:
        assert client.get("/api/v1/updates/asset", params={"tag": TAG, "name": CHECKSUM_NAME}).status_code == 401
        assert client.get("/api/v1/updates/asset", params={"tag": "../evil", "name": INSTALLER_NAME}, headers=HEADERS).status_code == 400
        assert client.get("/api/v1/updates/asset", params={"tag": TAG, "name": "evil.exe"}, headers=HEADERS).status_code == 400

        sha_resp = client.get("/api/v1/updates/asset", params={"tag": TAG, "name": CHECKSUM_NAME}, headers=HEADERS)
        assert sha_resp.status_code == 200
        assert sha_resp.content.decode("utf-8").startswith(INSTALLER_SHA)

        exe_resp = client.get("/api/v1/updates/asset", params={"tag": TAG, "name": INSTALLER_NAME}, headers=HEADERS)
        assert exe_resp.status_code == 200
        assert exe_resp.headers.get("content-length") == str(len(INSTALLER_BYTES))
        assert exe_resp.headers.get("cache-control") == "no-store"
        assert exe_resp.content == INSTALLER_BYTES

        # 不得将 GITHUB_TOKEN 转发到第三方 CDN 域名
        cdn_entries = [entry for entry in seen_auth if "githubusercontent.com" in entry[0]]
        assert cdn_entries and all(auth is None for _, auth in cdn_entries)

        # 不受信任的重定向必须拒绝（502）
        redirect_target["url"] = "https://evil.invalid/setup.exe"
        bad_resp = client.get("/api/v1/updates/asset", params={"tag": TAG, "name": INSTALLER_NAME}, headers=HEADERS)
        assert bad_resp.status_code == 502
