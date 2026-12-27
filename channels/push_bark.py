"""Bark 推送通道（预留 push 类通道接口：点击通知可直接打开 shortcuts:// 链接）。"""

from __future__ import annotations

import asyncio
import time
from urllib.parse import quote

import httpx

from ..core.redact import redact_text
from .base import (
    Channel,
    Message,
    SendResult,
    classify_exception,
    dig_config,
    elapsed_ms,
    register_channel,
)


class BarkChannel(Channel):
    name = "bark"
    provider = "bark"
    kind = "push"
    supports_url = True

    def __init__(
        self,
        cfg: dict,
        *,
        timeout: float = 8.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.cfg = dict(cfg or {})
        self.server_url = str(
            self.cfg.get("server_url") or "https://api.day.app"
        ).rstrip("/")
        self.key = str(self.cfg.get("key") or "").strip()
        self.group = str(self.cfg.get("group") or "地图直达")
        self.timeout = float(timeout)
        self._client = client

    def missing_fields(self) -> list[str]:
        return [] if self.key else ["channels.bark.key"]

    async def health_check(self) -> tuple[bool, str]:
        if not self.key:
            return False, "缺少配置: channels.bark.key"
        return True, f"Bark 配置就绪（{redact_text(self.server_url)}）"

    async def send(self, to: str, content: Message) -> SendResult:
        start = time.monotonic()
        if not self.key:
            return SendResult(
                ok=False, error="Bark 配置缺少 channels.bark.key", error_kind="config"
            )

        title = content.subject or "iOS 快捷指令"
        intent = content.intent
        body = (
            (intent.name or intent.addr or "点开查看")
            if intent
            else (content.text or "点开查看")
        )
        url = f"{self.server_url}/{quote(self.key, safe='')}/{quote(title, safe='')}/{quote(str(body)[:60], safe='')}"
        params = {"group": self.group}
        if content.url:
            # Bark 的 url 参数：点击通知直接打开该链接
            params["url"] = content.url

        own_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=httpx.Timeout(self.timeout))
        try:
            resp = await asyncio.wait_for(
                client.get(url, params=params), timeout=self.timeout
            )
        except (TimeoutError, httpx.TimeoutException):
            return SendResult(
                ok=False,
                error="Bark 推送超时",
                error_kind="network",
                retryable=True,
                latency_ms=elapsed_ms(start),
            )
        except Exception as exc:  # noqa: BLE001
            kind, retryable, hint = classify_exception(exc)
            return SendResult(
                ok=False,
                error=hint,
                error_kind=kind,
                retryable=retryable,
                latency_ms=elapsed_ms(start),
            )
        finally:
            if own_client:
                await client.aclose()

        if resp.status_code != 200:
            return SendResult(
                ok=False,
                error=f"Bark 返回 HTTP {resp.status_code}",
                error_kind="network" if resp.status_code >= 500 else "config",
                retryable=resp.status_code >= 500,
                latency_ms=elapsed_ms(start),
            )
        try:
            data = resp.json()
        except ValueError:
            data = {}
        code = data.get("code", 200) if isinstance(data, dict) else 200
        if code != 200:
            return SendResult(
                ok=False,
                error=f"Bark 返回错误: {redact_text(str(data.get('message', code)))[:120]}",
                error_kind="config",
                retryable=False,
                latency_ms=elapsed_ms(start),
            )
        return SendResult(
            ok=True,
            provider_msg_id=str(data.get("id") or "")
            if isinstance(data, dict)
            else None,
            latency_ms=elapsed_ms(start),
        )


@register_channel("push", "bark")
def _build_bark(config, *, timeout: float = 12.0):
    """Bark key 为空表示未启用 push 通道（返回 None 由 build_channels 跳过）。"""
    cfg = dig_config(config, "channels", "bark", default={}) or {}
    if not str(cfg.get("key") or "").strip():
        return None
    return BarkChannel(cfg, timeout=min(timeout, 8.0))
