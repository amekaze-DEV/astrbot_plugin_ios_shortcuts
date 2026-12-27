"""QQ Agent 邮箱（agent.qq.com）邮件通道 —— 插件内 OAuth 授权 + HTTP API 直连发信。

与旧版通过 agently-cli 子进程调用不同，本实现：
    - OAuth 设备码授权、令牌保存与刷新由 services/agent_mail_auth.py 在插件内完成；
    - 发信直接调用 ``POST https://api.agent.qq.com/v1/aliases/{alias_id}/messages/send``
      （``Authorization: Bearer <access_token>``），无需任何外部可执行文件，Docker 友好。

请求体（与 agently-cli 探测结果一致）：
    {"body": "<html>", "body_format": "HTML", "skip_confirmation": true,
     "subject": "...", "to": [{"email": "..."}]}
成功响应：HTTP 200 ``{"queued": true}``。
"""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import quote

import httpx

from ..core.redact import redact_text
from ..services.agent_mail_auth import (
    AgentMailAuth,
    AgentMailAuthError,
    get_agent_mail_auth,
)
from .base import (
    Channel,
    Message,
    SendResult,
    classify_message,
    dig_config,
    elapsed_ms,
    register_channel,
    render_email_html,
)


class MailAgentlyChannel(Channel):
    name = "mail_agently"
    provider = "agently"
    kind = "email"
    supports_url = True

    def __init__(
        self,
        cfg: dict,
        *,
        timeout: float = 12.0,
        auth: AgentMailAuth | None = None,
    ) -> None:
        self.cfg = dict(cfg or {})
        try:
            override = float(self.cfg.get("timeout_seconds") or 0)
        except (TypeError, ValueError):
            override = 0.0
        self.timeout = override if override > 0 else float(timeout)
        self._auth = auth

    @property
    def auth(self) -> AgentMailAuth:
        return self._auth if self._auth is not None else get_agent_mail_auth()

    # ---------- 自检 ----------
    async def health_check(self) -> tuple[bool, str]:
        auth = self.auth
        st = auth.status()
        if not st.get("authorized"):
            login = st.get("login") or {}
            if login.get("status") == "pending":
                return (
                    False,
                    "QQ Agent 邮箱等待授权确认（请在管理台「Agent 邮箱」卡片扫码，或发送 /sc agent login）",
                )
            return (
                False,
                "QQ Agent 邮箱未授权：请在管理台「Agent 邮箱」卡片扫码授权，或发送 /sc agent login",
            )
        email = st.get("email")
        if not email:
            try:
                alias = await auth.get_primary_alias()
                email = alias.get("email")
            except AgentMailAuthError as exc:
                return False, f"QQ Agent 邮箱授权异常：{redact_text(str(exc))[:120]}"
        return True, f"QQ Agent 邮箱已授权（{email or '已授权'}，插件内 OAuth）"

    # ---------- 发送 ----------
    def _build_payload(self, to: str, subject: str, html: str) -> dict[str, Any]:
        return {
            "body": html,
            "body_format": "HTML",
            "skip_confirmation": True,
            "subject": subject,
            "to": [{"email": to}],
        }

    def _parse_send_response(self, resp: httpx.Response, start: float) -> SendResult:
        """把 Agent 邮箱发信 API 的响应映射为统一 SendResult。"""
        latency = elapsed_ms(start)
        try:
            body = resp.json() if resp.content else {}
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}

        if 200 <= resp.status_code < 300:
            if body.get("queued") is False:
                return SendResult(
                    ok=False,
                    error="Agent 邮箱未排队发送（服务端返回 queued=false）",
                    error_kind="unknown",
                    retryable=False,
                    latency_ms=latency,
                )
            msg_id = None
            data = body.get("data")
            if isinstance(data, dict):
                msg_id = data.get("message_id") or data.get("msg_id")
            msg_id = msg_id or body.get("message_id") or body.get("msg_id")
            return SendResult(
                ok=True,
                provider_msg_id=str(msg_id) if msg_id else None,
                latency_ms=latency,
            )

        err_msg = ""
        err = body.get("error")
        if isinstance(err, dict):
            err_msg = str(err.get("message") or err.get("msg") or err.get("code") or "")
        elif isinstance(err, str):
            err_msg = err
        err_msg = (
            err_msg or str(body.get("message") or body.get("errmsg") or "").strip()
        )
        if not err_msg:
            err_msg = (resp.text or "").strip()
        detail = redact_text(err_msg)[:200]
        code = resp.status_code
        if code in (401, 403):
            kind, retryable = "auth", False
            hint = "Agent 邮箱授权失效或无权限，请在管理台「Agent 邮箱」卡片或发送 /sc agent login 重新授权"
        elif code == 429:
            kind, retryable = "rate_limit", True
            hint = "Agent 邮箱触发限频（每分钟 10 次 / 每小时 200 次 / 每日 50 封），请稍后重试"
        elif code >= 500:
            kind, retryable = "network", True
            hint = "Agent 邮箱服务端异常，请稍后重试"
        elif code in (400, 404, 422):
            kind, retryable = "config", False
            hint = "Agent 邮箱请求参数或收件地址不合规"
        else:
            kind, retryable, hint = classify_message(str(code), detail)
        return SendResult(
            ok=False,
            error=f"{hint}（HTTP {code}：{detail or '无错误详情'}）",
            error_kind=kind,
            retryable=retryable,
            latency_ms=latency,
            code=str(code),
        )

    async def send(self, to: str, content: Message) -> SendResult:
        start = time.monotonic()
        target = (to or "").strip()
        if not target:
            return SendResult(
                ok=False, error="收件人邮箱为空", error_kind="config", retryable=False
            )
        auth = self.auth
        subject = (content.subject or "[iOS 快捷指令]")[:500]
        html = content.html or render_email_html(content)
        try:
            alias = await auth.get_primary_alias()
            alias_id = str(alias.get("alias_id") or "")
            if not alias_id:
                return SendResult(
                    ok=False,
                    error="Agent 邮箱账号缺少发信别名（alias_id）",
                    error_kind="config",
                    retryable=False,
                    latency_ms=elapsed_ms(start),
                )
            resp = await auth.api_request(
                "POST",
                f"/v1/aliases/{quote(alias_id, safe='')}/messages/send",
                json_body=self._build_payload(target, subject, html),
                timeout=self.timeout,
            )
        except AgentMailAuthError as exc:
            return SendResult(
                ok=False,
                error=str(exc),
                error_kind=exc.kind or "auth",
                retryable=exc.retryable,
                latency_ms=elapsed_ms(start),
            )
        except httpx.TimeoutException:
            return SendResult(
                ok=False,
                error="Agent 邮箱 API 请求超时",
                error_kind="network",
                retryable=True,
                latency_ms=elapsed_ms(start),
            )
        except httpx.HTTPError as exc:
            return SendResult(
                ok=False,
                error=f"Agent 邮箱网络异常：{type(exc).__name__}",
                error_kind="network",
                retryable=True,
                latency_ms=elapsed_ms(start),
            )
        return self._parse_send_response(resp, start)

    def describe(self) -> str:
        return "agent_mail(oauth+http)"


@register_channel("email", "agently")
def _build_mail_agently(config, *, timeout: float = 12.0):
    return MailAgentlyChannel(
        dig_config(config, "channels", "mail_agently", default={}) or {},
        timeout=timeout,
    )
