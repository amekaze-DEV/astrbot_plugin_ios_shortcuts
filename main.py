"""AstrBot 插件 astrbot_plugin_ios_shortcuts（CarPlay助手）入口。

职责：
    - 注册 /sc 指令组（setup / config / bind / confirm / parse / test / doctor / contract / rule / agent）
    - 自动监听消息：导航模块解析地图分享 → 生成 iOS 导航 URL（Deep Link）→ 邮件服务模块发送到绑定邮箱
    - 注册 LLM 工具（Agent 配置助手）
    - 生命周期管理（initialize / terminate）

代码分层：
    - services/navigation.py  导航模块：地址解析与导航邮件内容构建
    - services/mail_service.py 邮件服务：通用邮件发送（验证码/测试/任意邮件）
    - services/dispatcher.py 编排层：串联导航解析与邮件发送
    - channels/ 邮件通道实现（QQ Agent 邮箱 / 通用 SMTP）
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path

from astrbot.api import logger as astrbot_logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.core.star.filter.command import GreedyStr
from astrbot.core.star.filter.event_message_type import EventMessageType

from .agent_tools import config_tools
from .channels import build_channels
from .core import contract
from .core.intent import APP_LABELS, MODE_LABELS, TYPE_LABELS
from .core.redact import mask_email, redact_text
from .rules import ShortLinkResolver, build_default_registry
from .services import (
    AI_RULE_NAME,
    AgentMailAuthError,
    AiLocationParser,
    Binder,
    BindError,
    CircuitBreaker,
    ConfigManager,
    DedupCache,
    DeliveryService,
    Dispatcher,
    JsonStore,
    RateLimiter,
    SetupWizard,
    build_doctor_report,
    get_agent_mail_auth,
    normalize_email,
)


def _chunks(text: str, size: int = 1800) -> list[str]:
    """把长文本按行切块，避免单条 IM 消息过长。"""
    if len(text) <= size:
        return [text]
    out: list[str] = []
    buf: list[str] = []
    cur = 0
    for line in text.splitlines():
        if cur + len(line) + 1 > size and buf:
            out.append("\n".join(buf))
            buf = []
            cur = 0
        buf.append(line)
        cur += len(line) + 1
    if buf:
        out.append("\n".join(buf))
    return out


class IosShortcutsPlugin(Star):
    """CarPlay助手插件：解析地图分享为 iOS 导航 URL（iosamap:// / baidumap:// / qqmap://）并通过邮件发送。"""

    def __init__(self, context: Context, config=None) -> None:
        try:
            super().__init__(context)
        except Exception:  # 测试环境或日志系统未初始化时兜底  # noqa: BLE001 - 测试环境或日志系统未初始化时兜底
            self.context = context
        self._log = getattr(self, "logger", None) or astrbot_logger

        self.raw_config = config if config is not None else {}
        self.cfg = ConfigManager(self.raw_config)
        self.issues = self.cfg.validate()
        self.disabled = any(i.level == "error" for i in self.issues)
        self._log_issues()

        # 数据目录与绑定存储
        self.data_dir = self._resolve_data_dir()
        self.store = JsonStore(self.data_dir / "bindings.json")
        # QQ Agent 邮箱：插件内 OAuth 设备码授权 + 令牌管理（与邮件通道共用同一实例）
        self.agent_auth = get_agent_mail_auth(self.data_dir)
        self.binder = Binder(
            self.store,
            code_ttl=self.cfg.get_int("security.bind_code_ttl_seconds", 600),
            max_attempts=self.cfg.get_int("security.bind_code_max_attempts", 5),
        )

        # 规则与短链解析
        self.registry = build_default_registry()
        self._apply_declarative()
        self._apply_disabled_rules()
        timeout = self.cfg.get_float("advanced.http_timeout_seconds", 8.0)
        self.resolver = ShortLinkResolver(
            client=None,
            timeout=timeout,
            cache_ttl=self.cfg.get_float(
                "advanced.short_link_cache_ttl_seconds", 3600.0
            ),
            allowed_hosts=self.registry.allowed_short_link_hosts(),
        )

        # 通道与调度（在 initialize / after_config_change 中构建）
        self.channels: dict = {}
        self.delivery: DeliveryService | None = None
        self.dispatcher: Dispatcher | None = None
        # AI 兜底解析器：调用 AstrBot 当前对话模型解析非受支持来源的分享/地址
        self.ai_parser = AiLocationParser(self._llm_complete)
        self.wizard = SetupWizard(self)
        self._alerts: list[tuple[float, str]] = []
        # 最近一次管理员会话的 unified_msg_origin（用于熔断告警主动通知管理员）
        self._last_admin_umo: str | None = None
        self._initialized = False

    # ---------- 初始化辅助 ----------
    async def _llm_complete(
        self, system_prompt: str, user_prompt: str, umo: str | None = None
    ) -> str:
        """调用 AstrBot 当前对话模型（LLM Provider）生成文本（AI 兜底解析用）。

        不记录提示词/模型输出内容，避免泄露用户分享文本。
        """
        context = getattr(self, "context", None)
        getter_async = getattr(context, "get_using_provider_async", None)
        getter_sync = getattr(context, "get_using_provider", None)
        provider = None
        if callable(getter_async):
            try:
                provider = await (getter_async(umo) if umo else getter_async())
            except TypeError:
                # 兼容仅接受关键字或旧签名的 context 实现
                provider = await getter_async()
        elif callable(getter_sync):
            provider = getter_sync(umo) if umo else getter_sync()
        if provider is None:
            raise RuntimeError("未配置可用的对话模型（LLM Provider）")
        resp = await provider.text_chat(prompt=user_prompt, system_prompt=system_prompt)
        text = getattr(resp, "completion_text", None)
        if text is None and isinstance(resp, str):
            text = resp
        return str(text or "")

    @staticmethod
    def _unified_origin(event: AstrMessageEvent) -> str | None:
        """提取事件会话来源 umo（用于模型会话隔离与告警推送）。"""
        try:
            umo = event.unified_msg_origin
            if callable(umo):
                umo = umo()
            return str(umo) if umo else None
        except Exception:  # noqa: BLE001
            return None

    def _log_issues(self) -> None:
        for issue in self.issues:
            if issue.level == "error":
                self._log.error("配置问题 %s", issue)
            else:
                self._log.warning("配置提醒 %s", issue)
        if self.disabled:
            self._log.error(
                "插件以禁用状态启动（自动发送不可用），请修复配置后重载，或让管理员运行 /sc doctor 查看"
            )

    def _resolve_data_dir(self) -> Path:
        env = os.environ.get("IOS_SHORTCUTS_DATA_DIR")
        if env:
            path = Path(env)
            path.mkdir(parents=True, exist_ok=True)
            return path
        try:
            from astrbot.core.star.star_tools import StarTools

            path = Path(StarTools.get_data_dir("astrbot_plugin_ios_shortcuts"))
            path.mkdir(parents=True, exist_ok=True)
            return path
        except Exception:  # noqa: BLE001
            path = Path(tempfile.gettempdir()) / "astrbot_plugin_ios_shortcuts"
            path.mkdir(parents=True, exist_ok=True)
            return path

    def _apply_declarative(self) -> None:
        try:
            self.registry.set_declarative_rules(self.cfg.declarative_valid_specs())
        except Exception as exc:  # noqa: BLE001
            self._log.warning("声明式规则加载失败：%s", redact_text(str(exc)))

    def _apply_disabled_rules(self) -> None:
        try:
            self.registry.set_disabled(
                self.cfg.get_list("navigation.disabled_rules", [])
            )
        except Exception as exc:  # noqa: BLE001
            self._log.warning("停用规则加载失败：%s", redact_text(str(exc)))

    def _email_channel_keys(self) -> list[str]:
        """返回当前构建出的邮件通道键（email:<provider>，顺序即优先级）。"""
        return [k for k in self.channels if k.split(":", 1)[0] == "email"]

    async def _alert_admin(self, text: str) -> None:
        """熔断告警：记录日志、保存最近告警（/sc doctor 展示），并尝试主动通知最近交互过的管理员会话。"""
        safe = redact_text(text)
        self._log.error("管理员告警：%s", safe)
        self._alerts.append((time.time(), safe))
        self._alerts = self._alerts[-10:]
        if not self._last_admin_umo:
            return
        try:
            from astrbot.api.event import MessageChain

            send = getattr(self.context, "send_message", None)
            if callable(send):
                res = send(self._last_admin_umo, MessageChain().message(safe))
                if asyncio.iscoroutine(res):
                    await res
        except Exception as exc:  # noqa: BLE001
            self._log.warning("告警通知管理员会话失败：%s", redact_text(str(exc))[:120])

    # ---------- 生命周期 ----------
    async def initialize(self) -> None:
        """插件激活：加载绑定数据并构建通道/调度器；初始化失败不影响 AstrBot 启动。"""
        try:
            await self.binder.load()
        except Exception as exc:  # noqa: BLE001
            self._log.error("加载绑定数据失败：%s", redact_text(str(exc)))
        try:
            await self.after_config_change()
        except Exception as exc:  # noqa: BLE001
            self._log.error(
                "插件初始化失败（不影响 AstrBot 启动）：%s", redact_text(str(exc))
            )
            self.disabled = True
        # 注册管理台 Web API（供 WebUI 插件页面 views/manager 调用）
        try:
            from .services.web_panel import register_web_apis

            routes = register_web_apis(self)
            if routes:
                self._log.info("管理台 Web API 已注册：%s", ", ".join(routes))
        except Exception as exc:  # noqa: BLE001
            self._log.warning(
                "注册管理台 Web API 失败：%s", redact_text(str(exc))[:150]
            )
        self._initialized = True
        self._log.info(
            "CarPlay助手插件初始化完成：通道=%s，规则=%s",
            ",".join(sorted(self.channels.keys())) or "无",
            ",".join(r.name for r in self.registry.all()),
        )

    async def terminate(self) -> None:
        """插件禁用/重载：关闭通道与 HTTP 客户端。"""
        for ch in list(self.channels.values()):
            try:
                await ch.close()
            except Exception:  # noqa: BLE001, S110
                pass
        try:
            await self.resolver.aclose()
        except Exception:  # noqa: BLE001, S110
            pass
        try:
            await self.agent_auth.close()
        except Exception:  # noqa: BLE001, S110
            pass
        self._log.info("CarPlay助手插件已卸载")

    async def after_config_change(self) -> None:
        """配置变化后重新校验配置并重建通道/投递/调度器。"""
        self.binder.code_ttl = self.cfg.get_int("security.bind_code_ttl_seconds", 600)
        self.binder.max_attempts = self.cfg.get_int(
            "security.bind_code_max_attempts", 5
        )

        self.issues = self.cfg.validate()
        self.disabled = any(i.level == "error" for i in self.issues)
        self._apply_declarative()
        self._apply_disabled_rules()

        timeout = self.cfg.get_float("advanced.http_timeout_seconds", 8.0)
        self.resolver.set_timeout(timeout)
        self.resolver.set_allowed_hosts(self.registry.allowed_short_link_hosts())
        self.resolver.cache_clear()

        old_channels = self.channels
        self.channels = build_channels(self.raw_config, timeout=max(3.0, timeout + 4.0))
        for ch in old_channels.values():
            try:
                await ch.close()
            except Exception:  # noqa: BLE001, S110
                pass

        # 邮件通道键为 email:<provider>，mail.providers 的顺序即优先级（靠前先尝试）
        order = list(self.channels)
        limiter = RateLimiter(
            daily_limit=self.cfg.get_int("security.daily_limit", 200),
            user_daily_limit=self.cfg.get_int("security.user_daily_limit", 30),
            cooldown_seconds=self.cfg.get_int("security.cooldown_seconds", 10),
            per_minute_limit=self.cfg.get_int("security.per_minute_limit", 5),
        )
        breaker = CircuitBreaker(
            fail_threshold=self.cfg.get_int("advanced.circuit_fail_threshold", 5),
            cooldown_seconds=self.cfg.get_float(
                "advanced.circuit_cooldown_seconds", 120.0
            ),
        )
        dedup = DedupCache(
            ttl_seconds=self.cfg.get_float("advanced.dedup_ttl_seconds", 300.0)
        )
        # 重载配置时保留累计发送统计（成功/失败次数与最近时间）
        prev_stats = (
            self.delivery.stats()
            if getattr(self, "delivery", None) is not None
            else None
        )
        self.delivery = DeliveryService(
            self.channels,
            order,
            limiter=limiter,
            breaker=breaker,
            dedup=dedup,
            retry_count=self.cfg.get_int("advanced.retry_count", 2),
            send_timeout=max(6.0, timeout * 2 + 4.0),
            on_alert=self._alert_admin,
            initial_stats=prev_stats,
        )
        self.dispatcher = Dispatcher(
            self.registry,
            self.resolver,
            self.binder,
            self.delivery,
            self.cfg,
            logger=self._log,
            ai_parser=self.ai_parser,
        )

    # ---------- 身份与权限 ----------
    @staticmethod
    def _identity(event: AstrMessageEvent) -> str:
        platform = ""
        sender = ""
        try:
            platform = str(event.get_platform_id() or "")
        except Exception:  # noqa: BLE001, S110
            pass
        try:
            sender = str(event.get_sender_id() or "")
        except Exception:  # noqa: BLE001, S110
            pass
        return f"{platform}:{sender}"

    def _remember_admin_session(self, event: AstrMessageEvent) -> None:
        """记录管理员最近一次交互会话，供熔断告警主动推送。"""
        umo = self._unified_origin(event)
        if umo:
            self._last_admin_umo = umo

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        is_admin = False
        try:
            if event.is_admin():
                is_admin = True
        except Exception:  # noqa: BLE001, S110
            pass
        if not is_admin:
            admin_ids = [str(x) for x in self.cfg.get_list("security.admin_ids", [])]
            if admin_ids:
                try:
                    is_admin = str(event.get_sender_id() or "") in admin_ids
                except Exception:  # noqa: BLE001
                    is_admin = False
        if is_admin:
            self._remember_admin_session(event)
        return is_admin

    async def _user_shortcut_name(self, identity: str) -> str:
        binding = await self.binder.get_binding(identity)
        if binding and binding.shortcut_name:
            return binding.shortcut_name
        return str(self.cfg.get("navigation.name", "地图直达") or "地图直达")

    # ---------- /sc 指令组 ----------
    @filter.command_group("sc")
    async def sc(self, event: AstrMessageEvent):
        """CarPlay助手指令组（发送 /sc 查看帮助）"""
        if False:  # pragma: no cover - 使函数成为异步生成器；组帮助由框架输出
            yield event.plain_result("")

    @sc.command("setup")
    async def sc_setup(self, event: AstrMessageEvent):
        """分步配置向导（管理员）：选择邮件通道 → 凭证 → 测试 → 绑定邮箱 → 开启自动触发"""
        if not self._is_admin(event):
            yield event.plain_result("⛔ 仅管理员可使用 /sc setup。")
            return
        yield event.plain_result(self.wizard.start(self._identity(event)))

    @sc.command("bind")
    async def sc_bind(self, event: AstrMessageEvent, target: GreedyStr):
        """绑定收件邮箱：/sc bind <邮箱>，随后用 /sc confirm <验证码> 确认"""
        raw = (target or "").strip()
        if not raw:
            yield event.plain_result(
                "用法：/sc bind 你的邮箱\n例如：/sc bind name@example.com"
            )
            return
        normalized = normalize_email(raw)
        if not normalized:
            yield event.plain_result(
                "邮箱格式不正确：请发送合法的邮箱（name@example.com）。"
            )
            return
        identity = self._identity(event)
        try:
            code = await self.binder.request_code(identity, "email", raw)
        except BindError as exc:
            yield event.plain_result(f"❌ {exc}")
            return
        result = await self.dispatcher.send_verification_code(
            identity, normalized, code
        )
        if not result.ok:
            yield event.plain_result(
                f"❌ 验证码发送失败：{redact_text(result.error or '未知错误')}"
            )
            return
        masked = mask_email(normalized)
        ttl_min = max(1, self.cfg.get_int("security.bind_code_ttl_seconds", 600) // 60)
        yield event.plain_result(
            f"✅ 验证码已发送到 {masked}（{ttl_min} 分钟内有效，最多尝试 {self.binder.max_attempts} 次）。\n"
            "请发送：/sc confirm 6位验证码"
        )

    @sc.command("confirm")
    async def sc_confirm(self, event: AstrMessageEvent, code: GreedyStr):
        """确认绑定验证码：/sc confirm <6位验证码>"""
        c = (code or "").strip()
        if not c:
            yield event.plain_result(
                "用法：/sc confirm 6位验证码（请先发送 /sc bind 你的邮箱）"
            )
            return
        identity = self._identity(event)
        try:
            _channel, value = await self.binder.confirm_code(identity, c)
        except BindError as exc:
            yield event.plain_result(f"❌ {exc}")
            return
        masked = mask_email(value)
        yield event.plain_result(
            f"✅ 绑定成功：{masked}。现在可以把高德/百度/腾讯地图分享发给我了。"
        )

    @sc.command("parse")
    async def sc_parse(self, event: AstrMessageEvent, text: GreedyStr):
        """只解析并展示 Intent 与生成的 iOS 地图功能 URL（Deep Link），不发送：/sc parse <分享文本或链接>"""
        body = (text or "").strip()
        if not body:
            yield event.plain_result(
                "用法：/sc parse <地图分享文本或链接>\n例如：/sc parse https://surl.amap.com/xxxxx"
            )
            return
        intent, rule_name = None, None
        intent, error, rule_name = await self.dispatcher.parse_text(
            body, umo=self._unified_origin(event)
        )
        if intent is None:
            yield event.plain_result(
                f"❌ 未匹配或解析失败：{redact_text(error or '未找到对应的地图分享规则')}"
            )
            return
        try:
            url = self.dispatcher.build_url(intent)
        except ValueError as exc:
            yield event.plain_result(f"❌ 生成 URL 失败：{redact_text(str(exc))}")
            return
        links = contract.build_deep_links(intent)
        primary_app = contract.resolve_primary_app(intent)
        lines = ["【解析结果】（仅预览，未发送）"]
        if rule_name:
            lines.append(
                f"命中规则：{'AI 兜底' if rule_name == AI_RULE_NAME else rule_name}"
            )
        lines.append(
            f"类型：{intent.type}（{TYPE_LABELS.get(intent.type, intent.type)}）"
        )
        lines.append(f"地图：{intent.app}（{APP_LABELS.get(intent.app, intent.app)}）")
        lines.append(f"名称：{intent.name or '—'}")
        lines.append(f"地址：{intent.addr or '—'}")
        if intent.to is not None:
            lines.append(
                f"目的地坐标：{intent.to.lat:.6f},{intent.to.lng:.6f} [{intent.to.sys}]"
            )
        else:
            lines.append("目的地坐标：—（无坐标，将降级为名称搜索）")
        if intent.from_ is not None:
            lines.append(
                f"起点坐标：{intent.from_.lat:.6f},{intent.from_.lng:.6f} [{intent.from_.sys}]"
            )
        if intent.mode:
            lines.append(
                f"出行方式：{intent.mode}（{MODE_LABELS.get(intent.mode, intent.mode)}）"
            )
        raw_preview = (intent.raw or "").replace("\n", " ")[:80]
        if raw_preview:
            lines.append(f"原始文本：{raw_preview}")
        lines.append("")
        lines.append(
            f"iOS 功能 URL（{APP_LABELS.get(primary_app, primary_app)}，点击或复制到 Safari 打开）："
        )
        lines.append(url)
        others = [k for k in contract.APP_ORDER if k != primary_app and links.get(k)]
        if others:
            lines.append("")
            lines.append("其他地图 App：")
            for k in others:
                lines.append(f"{APP_LABELS.get(k, k)}：{links[k]}")
        yield event.plain_result("\n".join(lines))

    @sc.command("test")
    async def sc_test(self, event: AstrMessageEvent):
        """向自己绑定的邮箱发送一条测试消息（示例 iOS 地图功能 URL）"""
        identity = self._identity(event)
        binding = await self.binder.get_binding(identity)
        if binding is None or not binding.is_bound:
            yield event.plain_result("您还未绑定收件邮箱，请先发送：/sc bind 你的邮箱")
            return
        if not self._email_channel_keys():
            yield event.plain_result(
                "当前没有可用邮件通道，请管理员运行 /sc setup 或 /sc doctor 检查。"
            )
            return
        result = await self.dispatcher.send_test_message(identity)
        if result.ok:
            yield event.plain_result(
                f"✅ 测试消息已通过 {result.provider} 发送到 {binding.to_contact().describe('email')}，请查收（若未收到请检查垃圾箱或 SPF/DKIM 配置）。"
            )
        else:
            yield event.plain_result(
                f"❌ 测试发送失败：{redact_text(result.error or '未知错误')}"
            )

    @sc.command("doctor")
    async def sc_doctor(self, event: AstrMessageEvent):
        """自检：配置、通道连通性、标签名、规则与绑定情况"""
        report = await build_doctor_report(self, self._identity(event))
        if self._alerts:
            report += "\n8) 最近告警：\n" + "\n".join(
                f"   - {time.strftime('%m-%d %H:%M:%S', time.localtime(ts))} {msg}"
                for ts, msg in self._alerts[-3:]
            )
        for chunk in _chunks(report):
            yield event.plain_result(chunk)

    @sc.command("contract")
    async def sc_contract(self, event: AstrMessageEvent):
        """输出高德/百度/腾讯地图 iOS 功能 URL（iosamap:// / baidumap:// / qqmap://）写法与参数说明"""
        for chunk in _chunks(contract.build_contract_text()):
            yield event.plain_result(chunk)

    @sc.command("agent")
    async def sc_agent(self, event: AstrMessageEvent, arg: GreedyStr):
        """Agent 邮箱授权管理（管理员）：/sc agent status|login|logout"""
        if not self._is_admin(event):
            yield event.plain_result("⛔ 仅管理员可以管理 Agent 邮箱授权。")
            return
        action = (arg or "status").strip().lower() or "status"
        if action in ("login", "start", "auth"):
            try:
                info = await self.agent_auth.start_login()
            except AgentMailAuthError as exc:
                yield event.plain_result(f"❌ 发起授权失败：{redact_text(str(exc))}")
                return
            ttl_min = max(1, int(info.get("expires_in") or 600) // 60)
            yield event.plain_result(
                "请在浏览器打开以下链接完成 Agent 邮箱授权（微信扫码/确认在腾讯页面完成）：\n"
                f"{info.get('browser_url')}\n"
                f"备用输入码：{info.get('input_code') or '—'}；{ttl_min} 分钟内有效。\n"
                "授权完成后可发送 /sc agent status 查看状态。"
            )
            return
        if action in ("logout", "revoke"):
            await self.agent_auth.logout()
            yield event.plain_result("✅ 已解除 Agent 邮箱授权（本地令牌已清除）。")
            return
        if action in ("status", "info"):
            st = self.agent_auth.status()
            if st.get("authorized") and not st.get("email"):
                try:
                    await self.agent_auth.get_primary_alias(force=True)
                except Exception:  # noqa: BLE001, S110
                    pass
                st = self.agent_auth.status()
            lines = ["【Agent 邮箱授权状态】"]
            if st.get("authorized"):
                lines.append("状态：已授权")
                lines.append(
                    f"发信邮箱：{st.get('email') or '（暂未获取到别名，稍后重试）'}"
                )
                lines.append(f"令牌有效期至：{st.get('expires_at') or '—'}")
            else:
                lines.append("状态：未授权")
                lines.append(
                    "授权方式：管理台「Agent 邮箱」卡片扫码，或发送 /sc agent login"
                )
            login = st.get("login") or {}
            if login.get("status") == "pending" and login.get("browser_url"):
                lines.append(f"待完成授权链接：{login['browser_url']}")
                if login.get("input_code"):
                    lines.append(f"备用输入码：{login['input_code']}")
                lines.append(f"链接过期时间：{login.get('expires_at') or '—'}")
            elif login.get("status") in ("expired", "denied", "error") and login.get(
                "error"
            ):
                lines.append(f"上次授权结果：{login['error']}")
            yield event.plain_result("\n".join(lines))
            return
        yield event.plain_result("用法：/sc agent status | login | logout")

    @sc.command("config")
    async def sc_config(self, event: AstrMessageEvent, rest: GreedyStr):
        """配置管理（管理员）：/sc config show|get <path>|set <path> <value>|unset <path>"""
        if not self._is_admin(event):
            yield event.plain_result("⛔ 仅管理员可管理配置。")
            return
        parts = (rest or "").strip().split(None, 2)
        if not parts:
            yield event.plain_result(
                "用法：\n"
                "  /sc config show\n"
                "  /sc config get <path>\n"
                "  /sc config set <path> <value>\n"
                "  /sc config unset <path>\n"
                "示例：/sc config set navigation.name 地图直达"
            )
            return
        action = parts[0].lower()
        if action == "show":
            for chunk in _chunks(self.cfg.masked_json()):
                yield event.plain_result(chunk)
            return
        if action == "get":
            if len(parts) < 2:
                yield event.plain_result("用法：/sc config get <path>")
                return
            path = parts[1].strip()
            if not self.cfg.is_known_path(path):
                yield event.plain_result(f"❌ 未知配置项: {path}")
                return
            value = self.cfg.masked_value(path)
            yield event.plain_result(
                f"{path} = {json.dumps(value, ensure_ascii=False)}"
            )
            return
        if action == "set":
            if len(parts) < 3:
                yield event.plain_result("用法：/sc config set <path> <value>")
                return
            path, value = parts[1].strip(), parts[2]
            try:
                self.cfg.set(path, value)
            except ValueError as exc:
                yield event.plain_result(f"❌ {exc}")
                return
            try:
                await self.cfg.save()
            except Exception as exc:  # noqa: BLE001
                yield event.plain_result(f"❌ 保存配置失败：{redact_text(str(exc))}")
                return
            await self.after_config_change()
            masked = self.cfg.masked_value(path)
            msg = f"✅ 已更新 {path} = {json.dumps(masked, ensure_ascii=False)}（已保存并重载）"
            errs = [i for i in self.issues if i.level == "error"]
            if errs:
                msg += "\n⚠️ 当前配置仍有错误：\n" + "\n".join(
                    f"- {i}" for i in errs[:6]
                )
            yield event.plain_result(msg)
            return
        if action == "unset":
            if len(parts) < 2:
                yield event.plain_result("用法：/sc config unset <path>")
                return
            path = parts[1].strip()
            try:
                self.cfg.unset(path)
            except ValueError as exc:
                yield event.plain_result(f"❌ {exc}")
                return
            try:
                await self.cfg.save()
            except Exception as exc:  # noqa: BLE001
                yield event.plain_result(f"❌ 保存配置失败：{redact_text(str(exc))}")
                return
            await self.after_config_change()
            yield event.plain_result(
                f"✅ 已恢复默认值：{path} = {json.dumps(self.cfg.masked_value(path), ensure_ascii=False)}"
            )
            return
        yield event.plain_result("未知子命令，可选：show / get / set / unset")

    @sc.command("rule")
    async def sc_rule(self, event: AstrMessageEvent, rest: GreedyStr):
        """规则管理：/sc rule list|enable <name>|disable <name>|reload|scaffold <name>"""
        tokens = (rest or "").strip().split()
        if not tokens:
            yield event.plain_result(
                "用法：\n"
                "  /sc rule list\n"
                "  /sc rule enable <name> / disable <name>（管理员）\n"
                "  /sc rule reload（管理员）\n"
                "  /sc rule scaffold <name>（管理员，输出新规则代码骨架）"
            )
            return
        sub = tokens[0].lower()
        if sub == "list":
            lines = ["【解析规则列表】"]
            for info in self.registry.list_info():
                state = "启用" if info["enabled"] else "停用"
                kind = "声明式" if info.get("declarative") else "代码"
                lines.append(
                    f"- {info['name']}  priority={info['priority']}  {state}  {kind}"
                )
            yield event.plain_result("\n".join(lines))
            return
        if sub == "scaffold":
            if not self._is_admin(event):
                yield event.plain_result("⛔ 仅管理员可生成规则骨架。")
                return
            name = tokens[1] if len(tokens) > 1 else "my_rule"
            for chunk in _chunks(config_tools.rule_scaffold_text(name)):
                yield event.plain_result(chunk)
            return
        if sub in ("enable", "disable"):
            if not self._is_admin(event):
                yield event.plain_result("⛔ 仅管理员可启停规则。")
                return
            if len(tokens) < 2:
                yield event.plain_result(f"用法：/sc rule {sub} <name>")
                return
            name = tokens[1]
            try:
                if sub == "enable":
                    self.registry.enable(name)
                else:
                    self.registry.disable(name)
            except KeyError as exc:
                yield event.plain_result(f"❌ {exc}")
                return
            self.cfg.set("navigation.disabled_rules", self.registry.disabled_names)
            try:
                await self.cfg.save()
            except Exception as exc:  # noqa: BLE001
                yield event.plain_result(f"❌ 保存配置失败：{redact_text(str(exc))}")
                return
            yield event.plain_result(
                f"✅ 规则 {name} 已{'启用' if sub == 'enable' else '停用'}并保存。"
            )
            return
        if sub == "reload":
            if not self._is_admin(event):
                yield event.plain_result("⛔ 仅管理员可重载规则。")
                return
            try:
                self.registry.reload()
                self._apply_declarative()
                self._apply_disabled_rules()
                self.resolver.set_allowed_hosts(
                    self.registry.allowed_short_link_hosts()
                )
                self.resolver.cache_clear()
            except Exception as exc:  # noqa: BLE001
                yield event.plain_result(f"❌ 规则重载失败：{redact_text(str(exc))}")
                return
            names = ", ".join(r.name for r in self.registry.all())
            yield event.plain_result(
                f"✅ 规则已重载（共 {len(self.registry.all())} 条）：{names}"
            )
            return
        yield event.plain_result(
            "未知子命令，可选：list / enable / disable / reload / scaffold"
        )

    # ---------- 自动监听消息 ----------
    @staticmethod
    def _raw_message_text(event: AstrMessageEvent) -> str:
        obj = getattr(event, "message_obj", None)
        return str(getattr(obj, "message_str", "") or "")

    def _is_command_like(self, event: AstrMessageEvent, raw_text: str) -> bool:
        raw = (raw_text or "").lstrip()
        if raw.startswith(("/", "／")):
            return True
        text = (event.get_message_str() or "").strip()
        return text == "sc" or text.startswith("sc ")

    @filter.event_message_type(EventMessageType.ALL)
    async def on_any_message(self, event: AstrMessageEvent):
        """自动监听：命中地图分享则解析并投递；未命中静默忽略。"""
        raw_text = self._raw_message_text(event)
        if self._is_command_like(event, raw_text):
            return
        text = (event.get_message_str() or "").strip()
        if not text:
            return
        identity = self._identity(event)

        # 配置向导优先拦截（仅管理员会话中）
        if self.wizard.has_session(identity) and self._is_admin(event):
            reply = await self.wizard.handle(identity, text)
            if reply is not None:
                yield event.plain_result(reply)
                event.stop_event()
                return

        has_rules = bool(self.registry.candidates(text))
        nav = getattr(self.dispatcher, "navigation", None)
        # 受支持地图分享走规则；其它来源需像分享/地址且启用 AI 兜底才进入处理
        if not has_rules and (nav is None or not nav.ai_eligible(text)):
            return
        if self.dispatcher is None or self.disabled:
            yield event.plain_result(
                "⚠️ 插件配置存在问题，当前处于禁用状态，暂不自动发送。请管理员运行 /sc doctor 查看具体字段。"
            )
            event.stop_event()
            return
        try:
            is_private = bool(event.is_private_chat())
        except Exception:  # noqa: BLE001
            is_private = True
        mentioned = bool(getattr(event, "is_at_or_wake_command", False))
        try:
            outcome = await self.dispatcher.handle_text(
                text,
                identity,
                is_private=is_private,
                mentioned=mentioned,
                is_admin=self._is_admin(event),
                umo=self._unified_origin(event),
            )
        except Exception as exc:  # noqa: BLE001 - 监听器不得抛出导致事件管道异常
            self._log.error("处理消息异常：%s", redact_text(str(exc))[:200])
            return
        if outcome.matched:
            if outcome.user_message:
                yield event.plain_result(outcome.user_message)
            event.stop_event()

    # ---------- LLM 工具（Agent 配置助手） ----------
    @filter.llm_tool(name="ios_shortcuts_get_config")
    async def ios_shortcuts_get_config(
        self, event: AstrMessageEvent, path: str = ""
    ) -> str:
        """查询 CarPlay助手插件的当前配置（敏感字段已脱敏，仅管理员可用）。

        Args:
            path(string): 配置路径，例如 navigation.name、mail.providers、navigation.auto_trigger；留空返回全部脱敏配置
        """
        if not self._is_admin(event):
            return "⛔ 仅管理员可以查询插件配置。"
        p = (path or "").strip()
        if not p:
            text = self.cfg.masked_json()
            return (
                text
                if len(text) <= 3500
                else text[:3500] + "\n…（已截断，可用具体 path 查询）"
            )
        if not self.cfg.is_known_path(p):
            return (
                f"❌ 未知配置项: {p}。常用路径：navigation.name、navigation.default_app、mail.providers、"
                "navigation.auto_trigger、security.daily_limit、advanced.http_timeout_seconds。"
            )
        return f"{p} = {json.dumps(self.cfg.masked_value(p), ensure_ascii=False)}"

    @filter.llm_tool(name="ios_shortcuts_set_config")
    async def ios_shortcuts_set_config(
        self, event: AstrMessageEvent, path: str, value: str, confirm: bool = False
    ) -> str:
        """修改一项 CarPlay助手插件配置（仅管理员）。写入前会校验并回显将被修改的字段（密钥脱敏）；需把回显告诉用户，得到确认后再次调用并传 confirm=true 才会真正写入。

        Args:
            path(string): 配置路径，例如 navigation.name、mail.providers、navigation.auto_trigger、mail.smtp.host
            value(string): 新的值（布尔用 true/false，列表用逗号分隔或 JSON 数组，文本按原样）
            confirm(boolean): 是否确认写入；第一次调用传 false 只做校验与回显，用户确认后第二次调用传 true
        """
        if not self._is_admin(event):
            return "⛔ 仅管理员可以修改插件配置。"
        p = (path or "").strip()
        v = "" if value is None else str(value)
        if not confirm:
            _ok, msg = config_tools.preview_change(self.cfg, p, v)
            return msg
        ok, msg, _converted = await config_tools.apply_change(self.cfg, p, v)
        if not ok:
            return msg
        await self.after_config_change()
        errs = [i for i in self.issues if i.level == "error"]
        if errs:
            tail = "⚠️ 配置已保存但仍有错误需要修正：\n" + "\n".join(
                f"- {i}" for i in errs[:6]
            )
        else:
            tail = "配置校验通过，已重新加载通道与规则。"
        return f"{msg}{tail}"

    @filter.llm_tool(name="ios_shortcuts_test_channel")
    async def ios_shortcuts_test_channel(self, event: AstrMessageEvent) -> str:
        """向管理员自己绑定的邮箱发送一条测试消息，用于验证邮件通道配置是否可用（仅管理员）。"""
        if not self._is_admin(event):
            return "⛔ 仅管理员可以测试通道。"
        if not self._email_channel_keys():
            return f"邮件通道未启用（当前可用：{', '.join(sorted(self.channels)) or '无'}）。可先用 ios_shortcuts_set_config 配置 mail.providers 等。"
        identity = self._identity(event)
        result = await self.dispatcher.send_test_message(identity)
        binding = await self.binder.get_binding(identity)
        target = binding.to_contact().describe("email") if binding else "未绑定"
        if result.ok:
            return f"✅ 测试消息已通过 {result.provider} 发送到 {target}（耗时 {result.latency_ms}ms）。"
        return f"❌ 测试发送失败：{redact_text(result.error or '未知错误')}"

    @filter.llm_tool(name="ios_shortcuts_binding_status")
    async def ios_shortcuts_binding_status(
        self, event: AstrMessageEvent, target_user: str = ""
    ) -> str:
        """查询用户的地图快捷指令收件绑定状态（邮箱脱敏显示）。

        Args:
            target_user(string): 目标用户标识（格式 platform_id:sender_id）；留空查询自己；查询他人需要管理员权限
        """
        identity = (target_user or "").strip() or self._identity(event)
        if identity != self._identity(event) and not self._is_admin(event):
            return "⛔ 仅管理员可以查询他人绑定状态。"
        binding = await self.binder.get_binding(identity)
        if binding is None:
            return f"用户 {identity} 尚未绑定任何收件地址（可发送 /sc bind 你的邮箱 绑定）。"
        return config_tools.binding_status_text(identity, binding)

    @filter.llm_tool(name="ios_shortcuts_rule_scaffold")
    async def ios_shortcuts_rule_scaffold(
        self, event: AstrMessageEvent, name: str = "my_rule"
    ) -> str:
        """生成一条新解析规则的代码骨架，用于接入新的地图来源（仅管理员）。

        Args:
            name(string): 规则名称（英文小写字母/数字/下划线），例如 mymap
        """
        if not self._is_admin(event):
            return "⛔ 仅管理员可以生成规则骨架。"
        return config_tools.rule_scaffold_text(name or "my_rule")
