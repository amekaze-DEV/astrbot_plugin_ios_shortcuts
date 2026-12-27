"""Agent 邮箱插件内 OAuth 设备码授权 / 令牌刷新 / API 请求测试（mock httpx）。"""

from __future__ import annotations

import json
import stat
from urllib.parse import parse_qs

import httpx
import pytest
from astrbot_plugin_ios_shortcuts.services import agent_mail_auth as ama
from astrbot_plugin_ios_shortcuts.services.agent_mail_auth import (
    API_BASE,
    APP_ID,
    AUTH_BASE,
    AgentMailAuth,
    AgentMailAuthError,
    get_agent_mail_auth,
    make_qr_svg,
    reset_agent_mail_auth_instances,
)

DEVICE_RESPONSE = {
    "scan_url": "",
    "poll_url": f"{AUTH_BASE}/oauth/device?func=2&device_code=dc_test",
    "browser_url": "https://agent.qq.com/page/oauth?oauth_type=device&user_code=uc_test",
    "input_code": "ic_123456",
    "expires_in": 600,
}
AUTHORIZED_RESPONSE = {
    "status": "authorized",
    "app_id": APP_ID,
    "access_token": "at_1",
    "refresh_token": "rt_1",
    "expires_in": 3600,
}
ME_RESPONSE = {
    "data": {
        "scopes": ["alias:read", "mail:read", "mail:send"],
        "aliases": [
            {
                "alias_id": "alias_1",
                "email": "carplaybot@agent.qq.com",
                "name": "carplaybot",
                "is_primary": True,
            }
        ],
    }
}


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def build_auth(tmp_path, handler, clock=None):
    """用 httpx.MockTransport 构造 AgentMailAuth，并记录所有请求。"""
    requests: list[dict] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        requests.append(
            {
                "method": request.method,
                "url": str(request.url),
                "headers": dict(request.headers),
                "body": request.content.decode("utf-8", "replace"),
            }
        )
        return handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(wrapped))
    auth = AgentMailAuth(
        tmp_path / "agent_mail_auth.json",
        client=client,
        clock=clock or FakeClock(),
        hostname="test-host",
    )
    return auth, requests


def default_handler(poll_state=None):
    """按路径分发的 Mock 处理器；poll_state 控制 func=2 的返回序列。"""
    state = {"poll": 0, "me": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST" and url.startswith(
            f"{AUTH_BASE}/oauth/device?func=1"
        ):
            return httpx.Response(200, json=DEVICE_RESPONSE)
        if request.method == "GET" and "func=2" in url:
            seq = poll_state or ["pending", "authorized"]
            idx = min(state["poll"], len(seq) - 1)
            state["poll"] += 1
            item = seq[idx]
            if isinstance(item, dict):
                return httpx.Response(200, json=item)
            if item == "authorized":
                return httpx.Response(200, json=AUTHORIZED_RESPONSE)
            return httpx.Response(200, json={"status": item})
        if request.method == "POST" and url == f"{AUTH_BASE}/oauth/token":
            return httpx.Response(
                200,
                json={
                    "access_token": "at_2",
                    "refresh_token": "rt_2",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                },
            )
        if request.method == "GET" and url == f"{API_BASE}/v1/me":
            state["me"] += 1
            return httpx.Response(200, json=ME_RESPONSE)
        return httpx.Response(404, json={"message": "not found"})

    return handler


@pytest.mark.asyncio
async def test_device_flow_login_polls_and_persists_tokens(monkeypatch, tmp_path):
    monkeypatch.setattr(ama, "PENDING_SLEEP", 0.01)
    auth, requests = build_auth(tmp_path, default_handler())
    try:
        info = await auth.start_login()
        assert info["browser_url"].endswith("user_code=uc_test")
        assert info["input_code"] == "ic_123456"
        assert info["expires_in"] == 600
        assert auth.status()["login"]["status"] == "pending"
        assert auth.status()["authorized"] is False

        await auth.wait_login()
        st = auth.status()
        assert st["authorized"] is True
        assert st["email"] == "carplaybot@agent.qq.com"
        assert st["alias_id"] == "alias_1"
        assert st["login"]["status"] == "authorized"

        # 设备码请求格式（与腾讯 Agent 邮箱设备流一致）
        dev = requests[0]
        assert dev["method"] == "POST"
        assert "oauth/device?func=1" in dev["url"]
        body = json.loads(dev["body"])
        assert body["app_id"] == APP_ID
        assert body["cli_hostname"] == "test-host"
        assert body["cli_version"] == "1.0.19"
        assert body["cli_ua"].startswith("agently-cli/")

        # 轮询：先 pending 后 authorized；随后 /v1/me 缓存别名
        polls = [r for r in requests if "func=2" in r["url"]]
        assert len(polls) == 2 and "device_code=dc_test" in polls[0]["url"]
        assert any(r["url"] == f"{API_BASE}/v1/me" for r in requests)

        # 令牌文件：内容完整、权限 600，且 status 不泄露令牌明文
        store = tmp_path / "agent_mail_auth.json"
        raw = json.loads(store.read_text(encoding="utf-8"))
        assert raw["access_token"] == "at_1" and raw["refresh_token"] == "rt_1"
        assert (
            raw["alias_id"] == "alias_1" and raw["email"] == "carplaybot@agent.qq.com"
        )
        assert stat.S_IMODE(store.stat().st_mode) == 0o600
        dumped = json.dumps(st)
        assert "at_1" not in dumped and "rt_1" not in dumped
    finally:
        await auth.close()


@pytest.mark.asyncio
async def test_start_login_reuses_pending_and_logout_cancels(monkeypatch, tmp_path):
    monkeypatch.setattr(ama, "PENDING_SLEEP", 0.05)
    auth, requests = build_auth(tmp_path, default_handler(poll_state=["pending"]))
    try:
        info1 = await auth.start_login()
        info2 = await auth.start_login()
        assert info1["browser_url"] == info2["browser_url"]
        # 待授权期间重复点击不会重复申请设备码
        dev_calls = [r for r in requests if "func=1" in r["url"]]
        assert len(dev_calls) == 1

        await auth.logout()
        st = auth.status()
        assert st["authorized"] is False
        assert st["login"]["status"] == "idle"
        assert not (tmp_path / "agent_mail_auth.json").exists()
    finally:
        await auth.close()


@pytest.mark.asyncio
async def test_poll_expired_marks_login_expired(monkeypatch, tmp_path):
    monkeypatch.setattr(ama, "PENDING_SLEEP", 0.01)
    auth, _requests = build_auth(
        tmp_path,
        default_handler(
            poll_state=[{"status": "expired", "errmsg": "authorization expired"}]
        ),
    )
    try:
        await auth.start_login()
        await auth.wait_login()
        st = auth.status()
        assert st["authorized"] is False
        assert st["login"]["status"] == "expired"
        assert "expired" in st["login"]["error"]
        assert not (tmp_path / "agent_mail_auth.json").exists()
    finally:
        await auth.close()


@pytest.mark.asyncio
async def test_ensure_access_token_refreshes_before_expiry(monkeypatch, tmp_path):
    monkeypatch.setattr(ama, "PENDING_SLEEP", 0.01)
    clock = FakeClock()
    auth, requests = build_auth(tmp_path, default_handler(), clock=clock)
    try:
        await auth.start_login()
        await auth.wait_login()

        # 未过期：直接返回当前令牌，不触发刷新
        assert await auth.ensure_access_token() == "at_1"
        assert not [r for r in requests if r["url"] == f"{AUTH_BASE}/oauth/token"]

        # 临近过期：自动刷新并写回新令牌
        clock.advance(3600)
        assert await auth.ensure_access_token() == "at_2"
        refresh = [r for r in requests if r["url"] == f"{AUTH_BASE}/oauth/token"]
        assert len(refresh) == 1
        req = refresh[0]
        assert req["method"] == "POST"
        assert "application/x-www-form-urlencoded" in req["headers"]["content-type"]
        form = parse_qs(req["body"])
        assert form["client_id"] == [APP_ID]
        assert form["grant_type"] == ["refresh_token"]
        assert form["refresh_token"] == ["rt_1"]

        raw = json.loads(
            (tmp_path / "agent_mail_auth.json").read_text(encoding="utf-8")
        )
        assert raw["access_token"] == "at_2" and raw["refresh_token"] == "rt_2"
        assert raw["expires_at"] == clock() + 3600
    finally:
        await auth.close()


@pytest.mark.asyncio
async def test_refresh_invalid_grant_clears_tokens(tmp_path):
    store = tmp_path / "agent_mail_auth.json"
    store.write_text(
        json.dumps(
            {"access_token": "at_old", "refresh_token": "rt_old", "expires_at": 100.0}
        ),
        encoding="utf-8",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/token":
            return httpx.Response(
                400,
                json={"error": "invalid_grant", "error_description": "token expired"},
            )
        return httpx.Response(404, json={})

    auth, _requests = build_auth(tmp_path, handler, clock=FakeClock(1000.0))
    try:
        with pytest.raises(AgentMailAuthError) as exc:
            await auth.ensure_access_token()
        assert exc.value.kind == "auth"
        assert "重新授权" in str(exc.value)
        assert not store.exists()
        assert auth.status()["authorized"] is False
    finally:
        await auth.close()


@pytest.mark.asyncio
async def test_api_request_refreshes_on_401_and_retries(tmp_path):
    store = tmp_path / "agent_mail_auth.json"
    store.write_text(
        json.dumps(
            {
                "access_token": "at_old",
                "refresh_token": "rt_old",
                "expires_at": 2_000_000_000.0,
            }
        ),
        encoding="utf-8",
    )
    counts = {"me": 0, "token": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/me":
            counts["me"] += 1
            if counts["me"] == 1:
                return httpx.Response(401, json={"message": "token invalid"})
            return httpx.Response(200, json=ME_RESPONSE)
        if request.url.path == "/oauth/token":
            counts["token"] += 1
            return httpx.Response(
                200,
                json={
                    "access_token": "at_new",
                    "refresh_token": "rt_new",
                    "expires_in": 3600,
                },
            )
        return httpx.Response(404, json={})

    auth, requests = build_auth(tmp_path, handler, clock=FakeClock(1_700_000_000.0))
    try:
        resp = await auth.api_request("GET", "/v1/me")
        assert resp.status_code == 200
        assert counts["me"] == 2 and counts["token"] == 1
        # 首次请求携带旧令牌，刷新后带新令牌重试
        me_reqs = [r for r in requests if r["url"] == f"{API_BASE}/v1/me"]
        assert me_reqs[0]["headers"]["authorization"] == "Bearer at_old"
        assert me_reqs[1]["headers"]["authorization"] == "Bearer at_new"
        raw = json.loads(store.read_text(encoding="utf-8"))
        assert raw["access_token"] == "at_new"
    finally:
        await auth.close()


@pytest.mark.asyncio
async def test_get_primary_alias_caches_and_unauthorized_raises(tmp_path):
    store = tmp_path / "agent_mail_auth.json"
    store.write_text(
        json.dumps(
            {
                "access_token": "at_ok",
                "refresh_token": "rt_ok",
                "expires_at": 2_000_000_000.0,
            }
        ),
        encoding="utf-8",
    )
    auth, requests = build_auth(tmp_path, default_handler())
    try:
        a1 = await auth.get_primary_alias()
        a2 = await auth.get_primary_alias()
        assert (
            a1
            == a2
            == {
                "alias_id": "alias_1",
                "email": "carplaybot@agent.qq.com",
                "name": "carplaybot",
            }
        )
        me_calls = [r for r in requests if r["url"] == f"{API_BASE}/v1/me"]
        assert len(me_calls) == 1  # 第二次命中缓存
        raw = json.loads(store.read_text(encoding="utf-8"))
        assert (
            raw["alias_id"] == "alias_1" and raw["email"] == "carplaybot@agent.qq.com"
        )

        # 未授权：抛 auth 错误
        empty = AgentMailAuth(tmp_path / "missing.json", clock=FakeClock())
        with pytest.raises(AgentMailAuthError) as exc:
            await empty.ensure_access_token()
        assert exc.value.kind == "auth"
        await empty.close()
    finally:
        await auth.close()


@pytest.mark.asyncio
async def test_get_primary_alias_errors_when_api_fails(tmp_path):
    store = tmp_path / "agent_mail_auth.json"
    store.write_text(
        json.dumps(
            {
                "access_token": "at_ok",
                "refresh_token": "rt_ok",
                "expires_at": 2_000_000_000.0,
            }
        ),
        encoding="utf-8",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"message": "service unavailable"})

    auth, _requests = build_auth(tmp_path, handler, clock=FakeClock(1_700_000_000.0))
    try:
        with pytest.raises(AgentMailAuthError) as exc:
            await auth.get_primary_alias()
        assert exc.value.kind == "network" and exc.value.retryable is True
    finally:
        await auth.close()


def test_make_qr_svg_and_singleton(monkeypatch, tmp_path):
    svg = make_qr_svg("https://agent.qq.com/page/oauth")
    assert svg and "<svg" in svg
    assert make_qr_svg("") is None

    monkeypatch.setenv("IOS_SHORTCUTS_DATA_DIR", str(tmp_path / "data"))
    reset_agent_mail_auth_instances()
    try:
        a = get_agent_mail_auth()
        b = get_agent_mail_auth(tmp_path / "data")
        assert a is b
        c = get_agent_mail_auth(tmp_path / "other")
        assert c is not a
        assert a.store_path == (
            tmp_path / "data" / "agent_mail_auth.json"
        ).resolve() or (a.store_path == tmp_path / "data" / "agent_mail_auth.json")
    finally:
        reset_agent_mail_auth_instances()
