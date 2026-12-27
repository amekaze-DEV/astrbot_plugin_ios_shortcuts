"""消息调度：解析 → 绑定检查 → 构建快捷指令 URL → 投递 → 回执。"""

from __future__ import annotations

import hashlib
import logging
import time
import uuid
from dataclasses import dataclass

from ..channels.base import Message, render_email_html
from ..core.intent import (
    APP_LABELS,
    MODE_LABELS,
    TYPE_LABELS,
    Coord,
    Intent,
    display_name,
)
from ..core.redact import redact_text
from ..core.shortcut_url import build_shortcut_url
from ..rules.base import ParseContext, RuleRegistry, ShortLinkError, ShortLinkResolver
from .binder import Binder, Contact
from .config_manager import ConfigManager
from .delivery import DeliveryResult, DeliveryService


@dataclass
class HandleOutcome:
    matched: bool = False
    rule: str | None = None
    intent: Intent | None = None
    shortcut_url: str | None = None
    delivery: DeliveryResult | None = None
    user_message: str = ""
    needs_bind: bool = False
    error: str | None = None
    trace_id: str = ""


class Dispatcher:
    def __init__(
        self,
        registry: RuleRegistry,
        resolver: ShortLinkResolver | None,
        binder: Binder,
        delivery: DeliveryService,
        config: ConfigManager,
        *,
        clock=time.time,
        logger: logging.Logger | None = None,
    ) -> None:
        self.registry = registry
        self.resolver = resolver
        self.binder = binder
        self.delivery = delivery
        self.config = config
        self._clock = clock
        self._logger = logger or logging.getLogger(__name__)

    # ---------- 解析 ----------
    def _parse_context(self) -> ParseContext:
        return ParseContext(
            resolver=self.resolver,
            default_app=str(self.config.get("shortcut.default_app", "auto") or "auto"),
            default_mode=str(self.config.get("shortcut.default_mode", "car") or "car"),
        )

    def _shortcut_name(self, shortcut_name: str | None = None) -> str:
        name = (shortcut_name or "").strip() or str(
            self.config.get("shortcut.name", "地图直达") or "地图直达"
        ).strip()
        return name or "地图直达"

    async def parse_text(
        self, text: str
    ) -> tuple[Intent | None, str | None, str | None]:
        """解析文本/链接为 Intent。返回 (intent, error, rule_name)。"""
        body = (text or "").strip()
        if not body:
            return None, None, None
        candidates = self.registry.candidates(body)
        if not candidates:
            return None, None, None
        ctx = self._parse_context()
        default_app = ctx.default_app
        last_error: str | None = None
        for rule in candidates:
            try:
                intent = await rule.parse(body, ctx)
            except ShortLinkError as exc:
                last_error = f"短链解析失败：{exc}"
                continue
            except Exception as exc:  # noqa: BLE001 - 单条规则异常不影响其它规则
                last_error = f"规则 {rule.name} 解析异常：{redact_text(str(exc))[:120]}"
                continue
            if intent is None:
                continue
            if intent.app == "auto" and default_app in ("amap", "baidu", "qqmap"):
                intent.app = default_app
            if intent.type in ("route", "nav") and not intent.mode:
                default_mode = str(
                    self.config.get("shortcut.default_mode", "car") or "car"
                )
                intent.mode = default_mode if default_mode in MODE_LABELS else "car"
            errors = intent.validate()
            if errors:
                last_error = "解析结果校验失败：" + "；".join(errors)
                continue
            return intent, None, rule.name
        return None, last_error or "未能从分享内容中提取有效位置", candidates[0].name

    def build_url(self, intent: Intent, shortcut_name: str | None = None) -> str:
        include_raw = self.config.get_bool("shortcut.include_raw", True)
        max_raw = self.config.get_int("shortcut.max_raw_chars", 256)
        return build_shortcut_url(
            intent,
            self._shortcut_name(shortcut_name),
            include_raw=include_raw,
            max_raw=max_raw,
        )

    async def parse_only(
        self, text: str, shortcut_name: str | None = None
    ) -> tuple[Intent | None, str | None, str | None]:
        """仅解析并生成 URL，不发送（/sc parse 用）。"""
        intent, error, _rule = await self.parse_text(text)
        if intent is None:
            return None, None, error or "未匹配任何地图分享规则"
        try:
            url = self.build_url(intent, shortcut_name)
        except ValueError as exc:
            return intent, None, f"生成 URL 失败：{exc}"
        return intent, url, None

    # ---------- 消息构建 ----------
    def build_message(
        self, intent: Intent, contact: Contact, shortcut_name: str | None = None
    ) -> Message:
        name = self._shortcut_name(shortcut_name or contact.shortcut_name)
        url = self.build_url(intent, name)
        app_label = APP_LABELS.get(intent.app, intent.app)
        type_label = TYPE_LABELS.get(intent.type, intent.type)
        mode_label = MODE_LABELS.get(intent.mode or "", "")
        dest = display_name(intent)
        subject = f"[{name}] {app_label}·{type_label} → {dest}"
        lines = [f"目的地：{dest}"]
        if intent.addr and intent.addr != dest:
            lines.append(f"地址：{intent.addr}")
        if mode_label and intent.type in ("route", "nav"):
            lines.append(f"出行方式：{mode_label}")
        lines.append(f"点击下方链接，在 iPhone 上触发「{name}」快捷指令。")
        text_body = "\n".join(lines)
        seed = f"{url}|{contact.email or ''}|{contact.phone or ''}|{contact.identity or ''}"
        dedup_key = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]
        html = render_email_html(
            Message(subject=subject, text=text_body, url=url, intent=intent)
        )
        return Message(
            subject=subject,
            text=text_body,
            html=html,
            url=url,
            intent=intent,
            dedup_key=dedup_key,
        )

    # ---------- 自动处理 ----------
    async def handle_text(
        self,
        text: str,
        identity: str,
        *,
        is_private: bool = True,
        mentioned: bool = False,
        is_admin: bool = False,
    ) -> HandleOutcome:
        """处理一条 IM 消息（非指令）。未命中规则返回 matched=False，调用方应静默忽略。"""
        trace_id = uuid.uuid4().hex[:8]
        body = (text or "").strip()
        if not body:
            return HandleOutcome(trace_id=trace_id)
        if not self.registry.candidates(body):
            return HandleOutcome(trace_id=trace_id)

        # 群聊限制
        if not is_private:
            if not self.config.get_bool("security.group_enabled", False):
                return HandleOutcome(trace_id=trace_id)
            if (
                self.config.get_bool("security.group_require_at", True)
                and not mentioned
            ):
                return HandleOutcome(trace_id=trace_id)

        intent, error, rule_name = await self.parse_text(body)
        if intent is None:
            self._logger.info(
                "trace=%s rule=%s parse_failed error=%s",
                trace_id,
                rule_name,
                redact_text(error or ""),
            )
            return HandleOutcome(
                matched=True,
                rule=rule_name,
                error=error,
                user_message=f"未能解析这条分享（{redact_text(error or '未知原因')}）。请发送地图 App 里的完整分享链接或文本。",
                trace_id=trace_id,
            )

        binding = await self.binder.get_binding(identity)
        if binding is None or not binding.is_bound:
            return HandleOutcome(
                matched=True,
                rule=rule_name,
                intent=intent,
                needs_bind=True,
                user_message=(
                    "您还未绑定收件邮箱。请先发送：/sc bind 你的邮箱\n"
                    "（例如 /sc bind name@example.com，按提示输入验证码完成绑定）"
                ),
                trace_id=trace_id,
            )

        if not self.config.get_bool("security.auto_trigger", True) and not is_admin:
            return HandleOutcome(
                matched=True,
                rule=rule_name,
                intent=intent,
                user_message="自动触发已关闭（管理员可执行 /sc config set security.auto_trigger true 开启），本次未发送。可用 /sc parse 手动解析。",
                trace_id=trace_id,
            )

        contact = binding.to_contact()
        shortcut_name = binding.shortcut_name or self._shortcut_name()
        try:
            message = self.build_message(intent, contact, shortcut_name)
        except ValueError as exc:
            return HandleOutcome(
                matched=True,
                rule=rule_name,
                intent=intent,
                error=str(exc),
                user_message=f"生成快捷指令 URL 失败：{redact_text(str(exc))}",
                trace_id=trace_id,
            )
        result = await self.delivery.deliver(contact, message, user_key=identity)
        target_kind = result.channel or (
            self.delivery.order[0] if self.delivery.order else "email"
        )
        if result.ok:
            masked = contact.describe(target_kind)
            msg = f"已解析为「{APP_LABELS.get(intent.app, intent.app)}·{TYPE_LABELS.get(intent.type, intent.type)} → {display_name(intent)}」，并已发送到 {masked}，请在 iPhone 上查收并点击链接触发捷径。"
        elif result.duplicate:
            msg = "这条分享刚刚已经发送过，已跳过重复发送（去重窗口内不会重复扣费）。"
        else:
            msg = f"解析成功但发送失败：{redact_text(result.error or '未知错误')}"
        self._logger.info(
            "trace=%s rule=%s app=%s type=%s channel=%s ok=%s attempts=%s latency_ms=%s error=%s",
            trace_id,
            rule_name,
            intent.app,
            intent.type,
            result.channel or "-",
            result.ok,
            result.attempts,
            result.latency_ms,
            redact_text(result.error or "") if not result.ok else "",
        )
        return HandleOutcome(
            matched=True,
            rule=rule_name,
            intent=intent,
            shortcut_url=message.url,
            delivery=result,
            user_message=msg,
            error=None if result.ok else result.error,
            trace_id=trace_id,
        )

    # ---------- 验证码 / 测试消息 ----------
    async def send_verification_code(
        self, identity: str, kind: str, target: str, code: str
    ) -> DeliveryResult:
        ttl_min = max(
            1, self.config.get_int("security.bind_code_ttl_seconds", 600) // 60
        )
        subject = "[iOS 快捷指令] 绑定验证码"
        text = (
            f"您的绑定验证码是 {code}，{ttl_min} 分钟内有效。\n"
            "如非本人操作请忽略本邮件，切勿将验证码泄露给他人。"
        )
        html = (
            '<div style="font-family:-apple-system,sans-serif;font-size:15px;line-height:1.6">'
            f"<h3>{subject}</h3><p>{text.replace(chr(10), '<br>')}</p>"
            f'<p style="font-size:26px;font-weight:700;letter-spacing:4px">{code}</p></div>'
        )
        message = Message(
            subject=subject, text=text, html=html, url=None, intent=None, dedup_key=None
        )
        contact = Contact(
            identity=identity,
            email=target if kind == "email" else None,
            phone=target if kind == "sms" else None,
        )
        return await self.delivery.deliver(
            contact,
            message,
            user_key=f"bind:{identity}",
            order=[kind],
            bypass_dedup=True,
        )

    async def send_test_message(
        self, identity: str, kind: str, target: str | None = None
    ) -> DeliveryResult:
        """向自己绑定的地址（或指定 target）发送一条测试消息。"""
        binding = await self.binder.get_binding(identity)
        email = target if kind == "email" and target else None
        phone = target if kind == "sms" and target else None
        if binding is not None:
            email = email or binding.email
            phone = phone or binding.phone
        contact = Contact(identity=identity, email=email, phone=phone)
        sample = Intent(
            type="nav",
            app="amap",
            name="西湖风景名胜区",
            addr="浙江省杭州市西湖区龙井路1号",
            to=Coord(30.247, 120.149, "gcj02"),
            mode="car",
            raw="通道测试",
        )
        message = self.build_message(
            sample, contact, binding.shortcut_name if binding else None
        )
        message.subject = "[地图直达] 通道测试（示例链接）"
        message.text = (
            "这是一条通道测试消息，下方链接为示例快捷指令 URL，可验证邮件渲染与点击是否正常。\n"
            + message.text
        )
        message.html = render_email_html(message)
        message.dedup_key = None
        return await self.delivery.deliver(
            contact,
            message,
            user_key=f"test:{identity}",
            order=[kind],
            bypass_dedup=True,
        )
