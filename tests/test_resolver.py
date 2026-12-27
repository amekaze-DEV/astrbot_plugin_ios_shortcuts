"""短链解析器测试（P3）：重定向、白名单、超时、缓存。"""

from __future__ import annotations

import httpx
import pytest
from astrbot_plugin_ios_shortcuts.rules.base import (
    ResolvedLink,
    ShortLinkError,
    ShortLinkResolver,
)

ALLOWED = ["surl.amap.com", "wb.amap.com", "j.map.baidu.com", "map.baidu.com"]


def _client(handler):
    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
        max_redirects=5,
        timeout=httpx.Timeout(2.0),
    )


@pytest.mark.asyncio
async def test_resolve_follows_redirect_and_caches():
    calls: list[str] = []
    clock = [100.0]

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if str(request.url) == "https://surl.amap.com/abc":
            return httpx.Response(
                302,
                headers={
                    "Location": "https://wb.amap.com/?p=B0,30.247,120.149,%E8%A5%BF%E6%B9%96"
                },
            )
        return httpx.Response(200, text="ok")

    client = _client(handler)
    resolver = ShortLinkResolver(
        client=client,
        timeout=2.0,
        cache_ttl=3600.0,
        allowed_hosts=ALLOWED,
        clock=lambda: clock[0],
    )
    try:
        res = await resolver.resolve("https://surl.amap.com/abc")
        assert isinstance(res, ResolvedLink)
        assert res.url.startswith("https://wb.amap.com/?p=B0")
        assert res.status_code == 200
        # 记录重定向经过的 URL（供规则从中提取更完整参数）
        assert res.hops == ("https://surl.amap.com/abc",)
        assert len(calls) == 2  # 302 + 落地页

        # 同一短链命中缓存，不再发请求
        res2 = await resolver.resolve("https://surl.amap.com/abc")
        assert res2.url == res.url
        assert len(calls) == 2

        # 缓存 1 小时后过期
        clock[0] += 3601
        await resolver.resolve("https://surl.amap.com/abc")
        assert len(calls) == 4
    finally:
        await resolver.aclose()


@pytest.mark.asyncio
async def test_resolve_rejects_host_outside_allowlist():
    called = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(1)
        return httpx.Response(200, text="x")

    client = _client(handler)
    resolver = ShortLinkResolver(client=client, allowed_hosts=ALLOWED)
    try:
        with pytest.raises(ShortLinkError) as exc:
            await resolver.resolve("https://evil.example.com/short")
        assert "白名单" in str(exc.value)
        assert called == []  # 未发出任何请求

        with pytest.raises(ShortLinkError):
            await resolver.resolve("ftp://surl.amap.com/abc")
    finally:
        await resolver.aclose()


@pytest.mark.asyncio
async def test_resolve_rejects_final_host_outside_allowlist():
    def handler(request: httpx.Request) -> httpx.Response:
        if "evil.example.com" in str(request.url):
            return httpx.Response(200, text="landing")
        return httpx.Response(
            302, headers={"Location": "https://evil.example.com/landing"}
        )

    client = _client(handler)
    resolver = ShortLinkResolver(client=client, allowed_hosts=ALLOWED)
    try:
        with pytest.raises(ShortLinkError) as exc:
            await resolver.resolve("https://surl.amap.com/redirect-evil")
        assert "跳转后的域名" in str(exc.value)
    finally:
        await resolver.aclose()


@pytest.mark.asyncio
async def test_resolve_timeout_and_too_many_redirects_and_http_error():
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    client = _client(timeout_handler)
    resolver = ShortLinkResolver(client=client, timeout=1.0, allowed_hosts=ALLOWED)
    try:
        with pytest.raises(ShortLinkError) as exc:
            await resolver.resolve("https://surl.amap.com/slow")
        assert "超时" in str(exc.value)
    finally:
        await resolver.aclose()

    def loop_handler(request: httpx.Request) -> httpx.Response:
        n = int(str(request.url).rstrip("/").split("/")[-1].replace("hop", "") or 0)
        return httpx.Response(
            302, headers={"Location": f"https://surl.amap.com/hop{n + 1}"}
        )

    client = _client(loop_handler)
    resolver = ShortLinkResolver(client=client, timeout=1.0, allowed_hosts=ALLOWED)
    try:
        with pytest.raises(ShortLinkError) as exc:
            await resolver.resolve("https://surl.amap.com/hop0")
        assert "重定向" in str(exc.value)
    finally:
        await resolver.aclose()

    def e500_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="unavailable")

    client = _client(e500_handler)
    resolver = ShortLinkResolver(client=client, timeout=1.0, allowed_hosts=ALLOWED)
    try:
        with pytest.raises(ShortLinkError) as exc:
            await resolver.resolve("https://surl.amap.com/err")
        assert "503" in str(exc.value)
    finally:
        await resolver.aclose()


@pytest.mark.asyncio
async def test_resolve_html_truncation_and_cache_eviction():
    big = "x" * 100

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=big)

    client = _client(handler)
    resolver = ShortLinkResolver(
        client=client,
        allowed_hosts=ALLOWED,
        max_html_bytes=10,
        max_cache_entries=2,
        cache_ttl=60.0,
    )
    try:
        res = await resolver.resolve("https://j.map.baidu.com/a")
        assert res.html == "x" * 10
        await resolver.resolve("https://j.map.baidu.com/b")
        await resolver.resolve("https://j.map.baidu.com/c")
        assert len(resolver._cache) <= 2
    finally:
        await resolver.aclose()
