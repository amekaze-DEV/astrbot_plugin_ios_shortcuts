"""导航模块：地图分享解析 → 统一 Intent → iOS 导航 Deep Link → 导航邮件内容。

本模块只负责「导航地址解析与导航邮件内容构建」，不感知邮件通道、凭证、绑定与投递；
邮件发送由 services/mail_service.py 负责，Dispatcher 仅做编排。
"""

from __future__ import annotations

import hashlib
import logging

from ..channels.base import Message, render_email_html
from ..core import contract
from ..core.intent import (
    APP_LABELS,
    MODE_LABELS,
    TYPE_LABELS,
    Coord,
    Intent,
    display_name,
)
from ..core.redact import redact_text
from ..rules.base import ParseContext, RuleRegistry, ShortLinkError, ShortLinkResolver
from .binder import Contact
from .config_manager import ConfigManager

DEFAULT_LABEL = "地图直达"


class NavigationService:
    """导航地址解析（规则匹配 / 短链解析 / 深链生成）与导航邮件内容构建。"""

    def __init__(
        self,
        registry: RuleRegistry,
        resolver: ShortLinkResolver | None,
        config: ConfigManager,
        *,
        logger: logging.Logger | None = None,
    ) -> None:
        self.registry = registry
        self.resolver = resolver
        self.config = config
        self._logger = logger or logging.getLogger(__name__)

    # ---------- 导航配置 ----------
    def apply_rules_config(self) -> None:
        """按配置应用声明式规则与停用规则（启动 / 配置变更时调用）。"""
        self.registry.set_declarative_rules(self.config.declarative_valid_specs())
        self.registry.set_disabled(
            self.config.get_list("navigation.disabled_rules", [])
        )

    def parse_context(self) -> ParseContext:
        return ParseContext(
            resolver=self.resolver,
            default_app=str(
                self.config.get("navigation.default_app", "auto") or "auto"
            ),
            default_mode=str(
                self.config.get("navigation.default_mode", "car") or "car"
            ),
        )

    def shortcut_name(self, shortcut_name: str | None = None) -> str:
        name = (shortcut_name or "").strip() or str(
            self.config.get("navigation.name", DEFAULT_LABEL) or DEFAULT_LABEL
        ).strip()
        return name or DEFAULT_LABEL

    # ---------- 地址解析 ----------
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
        ctx = self.parse_context()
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
                    self.config.get("navigation.default_mode", "car") or "car"
                )
                intent.mode = default_mode if default_mode in MODE_LABELS else "car"
            errors = intent.validate()
            if errors:
                last_error = "解析结果校验失败：" + "；".join(errors)
                continue
            return intent, None, rule.name
        return None, last_error or "未能从分享内容中提取有效位置", candidates[0].name

    def build_url(self, intent: Intent) -> str:
        """生成分享来源 App 对应的 iOS 功能 URL（Deep Link，如 iosamap://…）。"""
        errors = intent.validate()
        if errors:
            raise ValueError("Intent 校验失败: " + "; ".join(errors))
        return contract.primary_deep_link(intent)

    async def parse_only(
        self, text: str
    ) -> tuple[Intent | None, str | None, str | None]:
        """仅解析并生成 iOS 功能 URL，不发送（/sc parse 用）。"""
        intent, error, _rule = await self.parse_text(text)
        if intent is None:
            return None, None, error or "未匹配任何地图分享规则"
        try:
            url = self.build_url(intent)
        except ValueError as exc:
            return intent, None, f"生成 URL 失败：{exc}"
        return intent, url, None

    # ---------- 导航邮件内容 ----------
    def build_message(
        self, intent: Intent, contact: Contact, shortcut_name: str | None = None
    ) -> Message:
        """把解析后的导航 Intent 组装成待发送邮件（主题 + 同一行「导航到 URL」正文）。"""
        name = self.shortcut_name(shortcut_name or contact.shortcut_name)
        app = contract.resolve_primary_app(intent)
        url = contract.build_deep_links(intent)[app]
        app_label = APP_LABELS.get(app, app)
        type_label = TYPE_LABELS.get(intent.type, intent.type)
        dest = display_name(intent)
        subject = f"[{name}] {app_label}·{type_label} → {dest}"
        seed = f"{url}|{contact.email or ''}|{contact.identity or ''}"
        dedup_key = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]
        # 邮件正文精简为同一行「导航到 URL」，不放任何其他字符
        message = Message(
            subject=subject,
            text=f"导航到 {url}",
            url=url,
            url_label="导航到",
            intent=intent,
            dedup_key=dedup_key,
        )
        message.html = render_email_html(message)
        return message

    @staticmethod
    def sample_intent() -> Intent:
        """通道测试用的示例导航 Intent（杭州西湖）。"""
        return Intent(
            type="nav",
            app="amap",
            name="西湖风景名胜区",
            addr="浙江省杭州市西湖区龙井路1号",
            to=Coord(30.247, 120.149, "gcj02"),
            mode="car",
            raw="通道测试",
        )

    def build_test_message(
        self, contact: Contact, shortcut_name: str | None = None
    ) -> Message:
        """构建通道测试邮件（示例导航链接，不参与去重）。"""
        message = self.build_message(self.sample_intent(), contact, shortcut_name)
        message.subject = f"[{self.shortcut_name(shortcut_name)}] 通道测试（示例链接）"
        message.dedup_key = None
        return message
