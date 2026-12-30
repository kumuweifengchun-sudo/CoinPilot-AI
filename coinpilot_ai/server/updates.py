"""云端 GitHub Releases 更新中转（纯 Python + httpx，无 PyQt6 依赖）。

仅中转固定仓库的正式发行版元数据、.sha256 校验文件及 Windows 安装包，
不开放任意 URL 代理，也不将服务器 GITHUB_TOKEN 转发到第三方资源域名。
"""
from __future__ import annotations

from collections.abc import AsyncIterator
import os
import re
import time
from urllib.parse import urljoin, urlsplit

import httpx

from coinpilot_ai.core.version import VERSION

UPDATE_REPOSITORY = "kumuweifengchun-sudo/CoinPilot-AI"
GITHUB_RELEASE_API = f"https://api.github.com/repos/{UPDATE_REPOSITORY}/releases/latest"
MAX_INSTALLER_BYTES = 512 * 1024 * 1024
MAX_CHECKSUM_BYTES = 4096
MAX_METADATA_BYTES = 2 * 1024 * 1024
_TAG_RE = re.compile(r"^v(\d+\.\d+\.\d+(?:\.\d+)?)$")
_ASSET_HOSTS = frozenset({"release-assets.githubusercontent.com", "objects.githubusercontent.com"})


class UpdateRelayError(RuntimeError):
    """可安全返回客户端的更新中转错误。"""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def validate_tag(tag: str) -> str:
    """校验发行版 tag 仅包含合法数字版本号（vX.Y.Z 或 vX.Y.Z.W）。"""
    cleaned = tag.strip()
    match = _TAG_RE.fullmatch(cleaned)
    if match is None:
        raise ValueError("发行版标签格式无效")
    parts = [int(part) for part in match.group(1).split(".")]
    if any(part > 65535 for part in parts):
        raise ValueError("发行版版本号超出支持范围")
    return cleaned


def validate_asset_name(tag: str, name: str) -> tuple[str, int]:
    """仅允许固定命名的 Windows 安装包及其 SHA-256 校验文件。"""
    clean_tag = validate_tag(tag)
    version = clean_tag.removeprefix("v")
    installer = f"CoinPilotAI-Setup-{version}-x64.exe"
    checksum = installer + ".sha256"
    clean_name = name.strip()
    if clean_name == installer:
        return clean_name, MAX_INSTALLER_BYTES
    if clean_name == checksum:
        return clean_name, MAX_CHECKSUM_BYTES
    raise ValueError("发行版附件名称不受支持")


def allowed_upstream_url(url: str) -> bool:
    """严格白名单校验上游下载地址，防止 SSRF 与非 HTTPS 重定向。"""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme != "https" or parts.username or parts.password or parts.fragment or parts.port not in (None, 443):
        return False
    if parts.hostname == "github.com":
        return parts.path.startswith(f"/{UPDATE_REPOSITORY}/releases/download/")
    return parts.hostname in _ASSET_HOSTS


class UpdateRelay:
    """带短期内存缓存与流式转发的 GitHub Release 只读中转器。"""

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        cache_ttl: float = 300.0,
        github_token: str | None = None,
    ) -> None:
        self._owns_client = client is None
        self._client = client if client is not None else httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=60.0, write=15.0, pool=10.0),
            follow_redirects=False,
        )
        self._cache_ttl = max(0.0, float(cache_ttl))
        raw_token = os.getenv("GITHUB_TOKEN", "") if github_token is None else github_token
        self._github_token = raw_token.strip()
        self._cached_release: dict[str, object] | None = None
        self._cached_at = 0.0

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _base_headers(self, accept: str, *, include_auth: bool = False) -> dict[str, str]:
        headers = {
            "User-Agent": f"CoinPilotAI-Server/{VERSION}",
            "Accept": accept,
        }
        if include_auth and self._github_token:
            headers["Authorization"] = f"Bearer {self._github_token}"
        return headers

    async def latest_release(self, *, refresh: bool = False) -> dict[str, object]:
        now = time.monotonic()
        if (
            not refresh
            and self._cached_release is not None
            and self._cache_ttl > 0
            and (now - self._cached_at) < self._cache_ttl
        ):
            return self._cached_release
        try:
            response = await self._client.get(
                GITHUB_RELEASE_API,
                headers=self._base_headers("application/vnd.github+json", include_auth=True),
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise UpdateRelayError(502, "云端无法连接 GitHub 发行源") from exc

        status = response.status_code
        if status == 404:
            raise UpdateRelayError(404, "未找到可用的公开正式发行版")
        if status in (403, 429):
            raise UpdateRelayError(429 if status == 429 else 403, "GitHub 发行源暂时限制请求，请稍后再试")
        if status != 200:
            raise UpdateRelayError(502, f"GitHub 发行源返回异常状态（HTTP {status}）")
        if len(response.content) > MAX_METADATA_BYTES:
            raise UpdateRelayError(502, "GitHub 发行版元数据超出允许大小")
        try:
            parsed: object = response.json()
        except ValueError as exc:
            raise UpdateRelayError(502, "GitHub 发行版元数据格式无效") from exc
        if not isinstance(parsed, dict):
            raise UpdateRelayError(502, "GitHub 发行版元数据不是 JSON 对象")
        result = {str(key): value for key, value in parsed.items()}
        self._cached_release = result
        self._cached_at = time.monotonic()
        return result

    async def open_asset_stream(self, tag: str, name: str) -> tuple[int | None, AsyncIterator[bytes]]:
        clean_tag = validate_tag(tag)
        clean_name, max_bytes = validate_asset_name(clean_tag, name)
        url = f"https://github.com/{UPDATE_REPOSITORY}/releases/download/{clean_tag}/{clean_name}"

        response: httpx.Response | None = None
        for redirects in range(6):
            if not allowed_upstream_url(url):
                raise UpdateRelayError(502, "发行版上游下载地址不受信任")
            include_auth = urlsplit(url).hostname == "github.com"
            request = self._client.build_request(
                "GET",
                url,
                headers=self._base_headers("application/octet-stream", include_auth=include_auth),
            )
            try:
                current = await self._client.send(request, stream=True, follow_redirects=False)
            except httpx.HTTPError as exc:
                raise UpdateRelayError(502, "云端下载发行版附件失败") from exc

            if current.status_code in (301, 302, 303, 307, 308):
                location = current.headers.get("location", "").strip()
                await current.aclose()
                if not location or redirects >= 5:
                    raise UpdateRelayError(502, "发行版重定向地址无效或次数过多")
                next_url = urljoin(url, location)
                if not allowed_upstream_url(next_url):
                    raise UpdateRelayError(502, "发行版重定向目标不受信任")
                url = next_url
                continue

            if current.status_code == 404:
                await current.aclose()
                raise UpdateRelayError(404, "未找到指定的发行版附件")
            if current.status_code in (403, 429):
                status = current.status_code
                await current.aclose()
                raise UpdateRelayError(status, "GitHub 发行源暂时限制下载，请稍后再试")
            if current.status_code != 200:
                status = current.status_code
                await current.aclose()
                raise UpdateRelayError(502, f"GitHub 下载接口返回异常状态（HTTP {status}）")
            response = current
            break

        if response is None:
            raise UpdateRelayError(502, "发行版重定向次数过多")

        content_length: int | None = None
        raw_len = response.headers.get("content-length")
        if raw_len:
            try:
                parsed_len = int(raw_len)
            except ValueError:
                await response.aclose()
                raise UpdateRelayError(502, "上游响应 Content-Length 无效") from None
            if parsed_len <= 0 or parsed_len > max_bytes:
                await response.aclose()
                raise UpdateRelayError(502, "发行版附件大小超出允许上限")
            content_length = parsed_len

        stream_resp = response

        async def _iter_chunks() -> AsyncIterator[bytes]:
            received = 0
            try:
                async for chunk in stream_resp.aiter_bytes(65536):
                    if not chunk:
                        continue
                    received += len(chunk)
                    if received > max_bytes:
                        raise UpdateRelayError(502, "发行版附件实际大小超出允许上限")
                    yield chunk
            finally:
                await stream_resp.aclose()

        return content_length, _iter_chunks()


MAX_ICON_BYTES = 512 * 1024
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{1,12}$")
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class AssetIconRelay:
    """云端币种 PNG 图标代理与内存缓存（消除桌面端对 bin.bnbstatic.com 的直连依赖）。"""

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        cache_ttl: float = 86400.0,
        max_entries: int = 256,
    ) -> None:
        self._owns_client = client is None
        self._client = client if client is not None else httpx.AsyncClient(
            timeout=httpx.Timeout(connect=6.0, read=10.0, write=10.0, pool=6.0),
            follow_redirects=False,
        )
        self._cache_ttl = max(0.0, float(cache_ttl))
        self._max_entries = max(16, int(max_entries))
        self._cache: dict[str, tuple[float, bytes]] = {}

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    @staticmethod
    def validate_symbol(symbol: str) -> str:
        clean = symbol.strip().upper()
        if not _SYMBOL_RE.fullmatch(clean):
            raise ValueError("币种代码格式无效，仅允许 1—12 位大写字母或数字")
        return clean

    async def fetch_icon(self, symbol: str) -> bytes:
        base = self.validate_symbol(symbol)
        now = time.monotonic()
        cached = self._cache.get(base)
        if cached is not None and self._cache_ttl > 0 and (now - cached[0]) < self._cache_ttl:
            return cached[1]
        url = f"https://bin.bnbstatic.com/static/assets/logos/{base}.png"
        try:
            response = await self._client.get(
                url,
                headers={"User-Agent": f"CoinPilotAI-Server/{VERSION}", "Accept": "image/png"},
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise UpdateRelayError(502, "云端拉取币种图标失败") from exc
        if response.status_code == 404:
            raise UpdateRelayError(404, f"未找到 {base} 的图标资源")
        if response.status_code != 200:
            raise UpdateRelayError(502, f"图标源返回异常状态（HTTP {response.status_code}）")
        data = response.content
        if len(data) > MAX_ICON_BYTES or not data.startswith(_PNG_MAGIC):
            raise UpdateRelayError(502, "图标源返回的不是有效 PNG 图片")
        if len(self._cache) >= self._max_entries:
            oldest = min(self._cache.items(), key=lambda item: item[1][0])[0]
            self._cache.pop(oldest, None)
        self._cache[base] = (now, data)
        return data
