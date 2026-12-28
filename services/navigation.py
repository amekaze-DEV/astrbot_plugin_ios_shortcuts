"""导航模块：地图分享解析 → 统一 Intent → iOS 导航 Deep Link → 导航邮件内容。

解析策略：
    - 受支持应用（高德 / 百度 / 腾讯地图）分享：由对应内置规则解析，并按「分享来源 App」
      自动分配目标 App，不受 navigation.default_app 影响；
    - 非受支持来源（其它地图 App 分享链接、地址文本等）或规则解析失败：若启用
      navigation.ai_fallback，则交给当前对话模型（AI）兜底提取目的地，并转写为
      navigation.default_app（默认高德）的「路线规划」Deep Link。

本模块只负责「导航地址解析与导航邮件内容构建」，不感知邮件通道、凭证、绑定与投递；
邮件发送由 services/mail_service.py 负责，Dispatcher 仅做编排。
"""

from __future__ import annotations

import logging
import re
import uuid
from urllib.parse import urlsplit

from ..channels.base import Message, render_email_html
from ..core import contract
from ..core.intent import (
    APP_LABELS,
    MODE_LABELS,
    NAV_APPS,
    TYPE_LABELS,
    Coord,
    Intent,
    display_name,
)
from ..core.redact import redact_text
from ..rules.base import ParseContext, RuleRegistry, ShortLinkError, ShortLinkResolver
from .ai_fallback import AI_RULE_NAME, AiLocationParser
from .binder import Contact
from .config_manager import ConfigManager

DEFAULT_LABEL = "地图直达"
DEFAULT_APP = "amap"

# 非受支持来源（其它地图/地址分享）判定：仅匹配地图链接、明确导航语义或结构化地址，
# 避免普通聊天（如“我在市中心等你”“我想去学校”）被误判为位置分享而拦截默认对话流程。
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_NAV_HINT_RE = re.compile(
    r"(?:导航(?:到|去|至)?\s*\S+|(?:怎么|如何)(?:去|到|走)\S*|前往\s*\S+|"
    r"路线规划|目的地\s*[:：]|地址\s*[:：]|位置\s*[:：]|定位\s*[:：]|"
    r"途经\s*\S+|顺路\s*\S+|分享.{0,6}位置)"
)
_ADDRESS_RE = re.compile(
    # 行政区划 + 道路 + 门牌号（如 杭州市西湖区文三路90号）
    r"(?:[\u4e00-\u9fa5]{2,}(?:省|自治区|市)[\u4e00-\u9fa5]{0,8}(?:区|县|市)?"
    r"[\u4e00-\u9fa5]{0,8}(?:路|街|大道|巷|弄|胡同|大街)[\u4e00-\u9fa5\d\-]{0,12}\d+\s*号)"
    # 道路 + 门牌/楼栋号（如 文三路90号）
    r"|(?:[\u4e00-\u9fa5]{2,}(?:路|街|大道|巷|弄|胡同|大街)\s*\d+\s*(?:号|弄|栋|幢|单元))"
    # 小区/大厦/广场 + 楼栋号
    r"|(?:[\u4e00-\u9fa5]{2,}(?:小区|大厦|广场)\s*\d+\s*(?:栋|幢|单元|号))"
    # 省市区县 + 道路名（无门牌号）
    r"|(?:[\u4e00-\u9fa5]{2,}(?:省|市)[\u4e00-\u9fa5]{0,8}(?:区|县)[\u4e00-\u9fa5]{0,8}"
    r"(?:路|街|大道|巷|弄|胡同|大街)[\u4e00-\u9fa5]{0,10})"
)


def _is_map_url(url: str) -> bool:
    """判断 URL 是否属于地图/位置分享链接（而非任意普通网页链接）。"""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    if not host:
        return False
    if host == "maps.apple.com" or host.endswith(".maps.apple.com"):
        return True
    if host.startswith(("maps.", "ditu.", "map.")):
        return True
    if host == "goo.gl" and "/maps" in path:
        return True
    if (host.endswith("google.com") or ".google." in host) and "/maps" in path:
        return True
    if host.endswith(("amap.com", "gaode.com", "autonavi.com")):
        return True
    return bool(host.endswith("baidu.com") and "/map" in path)


class NavigationService:
    """导航地址解析（规则匹配 / 短链解析 / AI 兜底 / 深链生成）与导航邮件内容构建。"""

    def __init__(
        self,
        registry: RuleRegistry,
        resolver: ShortLinkResolver | None,
        config: ConfigManager,
        *,
        logger: logging.Logger | None = None,
        ai_parser: AiLocationParser | None = None,
    ) -> None:
        self.registry = registry
        self.resolver = resolver
        self.config = config
        self._logger = logger or logging.getLogger(__name__)
        self.ai_parser = ai_parser

    # ---------- 导航配置 ----------
    def apply_rules_config(self) -> None:
        """按配置应用声明式规则与停用规则（启动 / 配置变更时调用）。"""
        self.registry.set_declarative_rules(self.config.declarative_valid_specs())
        self.registry.set_disabled(
            self.config.get_list("navigation.disabled_rules", [])
        )

    def default_app(self) -> str:
        """默认导航 App（高德/百度/腾讯，缺省高德；旧值 auto 按高德处理）。"""
        value = (
            str(self.config.get("navigation.default_app", DEFAULT_APP) or "")
            .strip()
            .lower()
        )
        return value if value in NAV_APPS else DEFAULT_APP

    def default_mode(self) -> str:
        value = str(self.config.get("navigation.default_mode", "car") or "car").strip()
        return value if value in MODE_LABELS else "car"

    def parse_context(self) -> ParseContext:
        return ParseContext(
            resolver=self.resolver,
            default_app=self.default_app(),
            default_mode=self.default_mode(),
        )

    def shortcut_name(self, shortcut_name: str | None = None) -> str:
        name = (shortcut_name or "").strip() or str(
            self.config.get("navigation.name", DEFAULT_LABEL) or DEFAULT_LABEL
        ).strip()
        return name or DEFAULT_LABEL

    # ---------- AI 兜底判定 ----------
    @staticmethod
    def looks_like_location_input(text: str) -> bool:
        """粗筛：仅当地图分享链接 / 明确导航语义 / 结构化地址时返回 True。"""
        body = (text or "").strip()
        if not body:
            return False
        if any(_is_map_url(m.group(0)) for m in _URL_RE.finditer(body)):
            return True
        if _NAV_HINT_RE.search(body):
            return True
        return bool(_ADDRESS_RE.search(body))

    def ai_eligible(self, text: str) -> bool:
        """是否进入 AI 兜底：启用 navigation.ai_fallback 且内容像位置分享/地址。"""
        if not self.config.get_bool("navigation.ai_fallback", True):
            return False
        return self.looks_like_location_input(text)

    async def _parse_via_ai(
        self, body: str, *, umo: str | None = None
    ) -> tuple[Intent | None, str | None]:
        """调用 AI 兜底解析，并把目的地转成默认导航 App 的「路线规划」Intent。"""
        parser = self.ai_parser
        if parser is None or not parser.available:
            return None, "AI 兜底不可用：未配置可用的对话模型（LLM Provider）"
        location, error = await parser.parse(body, umo=umo)
        if location is None:
            return None, error or "AI 兜底未能识别出有效目的地"
        app = self.default_app()
        mode = location.mode if location.mode in MODE_LABELS else self.default_mode()
        to = (
            Coord(location.lat, location.lng, location.sys)
            if location.lat is not None and location.lng is not None
            else None
        )
        intent = Intent(
            type="route",
            app=app,
            name=location.name,
            addr=location.addr,
            to=to,
            mode=mode,
            raw=body[:500],
        )
        errors = intent.validate()
        if errors:
            return None, "AI 兜底结果校验失败：" + "；".join(errors)
        return intent, None

    # ---------- 地址解析 ----------
    async def parse_text(
        self, text: str, *, umo: str | None = None
    ) -> tuple[Intent | None, str | None, str | None]:
        """解析文本/链接为 Intent。返回 (intent, error, rule_name)。

        - 受支持应用（高德/百度/腾讯）分享命中内置规则：按分享来源 App 分配（rule=规则名）；
        - 其它来源/地址文本：走 AI 兜底，输出默认 App 的路线规划 Intent（rule="ai"）。
        """
        body = (text or "").strip()
        if not body:
            return None, None, None
        candidates = self.registry.candidates(body)
        default_app = self.default_app()
        default_mode = self.default_mode()
        last_error: str | None = None
        last_rule: str | None = None

        for rule in candidates:
            last_rule = rule.name
            try:
                intent = await rule.parse(body, self.parse_context())
            except ShortLinkError as exc:
                last_error = f"短链解析失败：{exc}"
                continue
            except Exception as exc:  # noqa: BLE001 - 单条规则异常不影响其它规则
                last_error = f"规则 {rule.name} 解析异常：{redact_text(str(exc))[:120]}"
                continue
            if intent is None:
                continue
            # 仅当规则未指定 App（auto）时才使用默认导航 App；受支持分享来源 App 保持不变
            if intent.app == "auto":
                intent.app = default_app
            if intent.type in ("route", "nav") and not intent.mode:
                intent.mode = default_mode
            errors = intent.validate()
            if errors:
                last_error = "解析结果校验失败：" + "；".join(errors)
                continue
            return intent, None, rule.name

        # 无规则命中（非受支持来源）或规则均解析失败 → AI 兜底
        if self.ai_eligible(body):
            ai_intent, ai_error = await self._parse_via_ai(body, umo=umo)
            if ai_intent is not None:
                return ai_intent, None, AI_RULE_NAME
            if not candidates:
                return None, ai_error or "AI 兜底未能识别出有效目的地", None

        if not candidates:
            return None, None, None
        return None, last_error or "未能从分享内容中提取有效位置", last_rule

    def build_url(self, intent: Intent) -> str:
        """生成目标 App 对应的 iOS 功能 URL（Deep Link，如 iosamap://…）。"""
        errors = intent.validate()
        if errors:
            raise ValueError("Intent 校验失败: " + "; ".join(errors))
        return contract.primary_deep_link(intent)

    async def parse_only(
        self, text: str, *, umo: str | None = None
    ) -> tuple[Intent | None, str | None, str | None]:
        """仅解析并生成 iOS 功能 URL，不发送（/sc parse 用）。"""
        intent, error, _rule = await self.parse_text(text, umo=umo)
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
        # 每次独立分享生成唯一幂等键；同一次投递重试复用同一个 Message，键保持不变
        dedup_key = uuid.uuid4().hex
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
        """构建通道测试邮件（示例导航链接，不携带幂等键）。"""
        message = self.build_message(self.sample_intent(), contact, shortcut_name)
        message.subject = f"[{self.shortcut_name(shortcut_name)}] 通道测试（示例链接）"
        message.dedup_key = None
        return message
