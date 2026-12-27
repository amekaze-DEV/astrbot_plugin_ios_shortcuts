"""`/sc setup` 分步配置向导（对话式）：

    选择邮件通道 → 填凭证 → 发送测试 → 绑定收件邮箱 → 开启自动触发

向导只在管理员发起后、且存在会话时拦截该管理员的非指令文本消息。
"""

from __future__ import annotations

from ..core.redact import mask_email, redact_text
from .binder import BindError, normalize_email

_PROVIDER_CHOICES = {
    "1": "aliyun",
    "2": "tencent",
    "3": "smtp",
    "4": "agently",
    "0": None,
}


def _activate_mail_provider(cfg, provider: str) -> None:
    """把向导选中的服务商设为首选（保留其它已配置服务商作为备用）并启用邮件通道。"""
    existing = [p for p in cfg.get_list("channels.mail_providers", []) if p != provider]
    cfg.set("channels.mail_providers", [provider] + existing)
    enabled = cfg.get_list("channels.enabled", ["email"])
    if "email" not in enabled:
        cfg.set("channels.enabled", ["email"] + enabled)


_FIELD_SPECS: dict[str, list[tuple[str, str, bool]]] = {
    # (配置路径, 提示, 是否可留空)
    "aliyun": [
        ("channels.mail_aliyun.access_key_id", "AccessKey ID", False),
        ("channels.mail_aliyun.access_key_secret", "AccessKey Secret", False),
        (
            "channels.mail_aliyun.account_name",
            "发信地址 AccountName（如 noreply@yourdomain.com）",
            False,
        ),
        (
            "channels.mail_aliyun.from_alias",
            "发件人昵称（可留空，直接回复 - 跳过）",
            True,
        ),
    ],
    "tencent": [
        ("channels.mail_tencent.secret_id", "SecretId", False),
        ("channels.mail_tencent.secret_key", "SecretKey", False),
        ("channels.mail_tencent.region", "地域 region（如 ap-guangzhou）", False),
        (
            "channels.mail_tencent.from_email_address",
            "发信地址（如 noreply@yourdomain.com）",
            False,
        ),
        (
            "channels.mail_tencent.template_id",
            "邮件模板 ID（SES 默认模板制，需先在控制台申请模板）",
            False,
        ),
    ],
    "smtp": [
        (
            "channels.smtp.host",
            "SMTP 服务器地址（如 smtpdm.aliyun.com / smtp.sendcloud.net）",
            False,
        ),
        ("channels.smtp.port", "SMTP 端口（如 465 / 587 / 2525）", False),
        ("channels.smtp.security", "加密方式（ssl / starttls / none）", False),
        ("channels.smtp.username", "SMTP 用户名（可留空，回复 - 跳过）", True),
        ("channels.smtp.password", "SMTP 密码/授权码（可留空，回复 - 跳过）", True),
        ("channels.smtp.from_addr", "发件人邮箱地址", False),
    ],
}

_PROVIDER_LABELS = {
    "aliyun": "阿里云 DirectMail",
    "tencent": "腾讯云 SES",
    "smtp": "通用 SMTP",
    "agently": "QQ Agent 邮箱（agent.qq.com）",
}

_YES = {"y", "yes", "是", "1", "好", "ok", "确认"}
_NO = {"n", "no", "否", "0", "取消"}
_SKIP = {"跳过", "skip", "-", "不", "跳过测试"}


class SetupWizard:
    def __init__(self, plugin) -> None:
        self.plugin = plugin
        self.sessions: dict[str, dict] = {}

    # ---------- 入口 ----------
    def has_session(self, identity: str) -> bool:
        return identity in self.sessions

    def cancel(self, identity: str) -> bool:
        return self.sessions.pop(identity, None) is not None

    def start(self, identity: str) -> str:
        self.sessions[identity] = {"step": "choose_mail", "data": {}}
        return (
            "【/sc setup 配置向导】\n"
            "第 1 步 / 5：选择邮件通道（回复数字，随时回复「取消」退出）\n"
            "  1) 阿里云邮件推送 DirectMail（推荐，API 自由正文，2000 封免费额度）\n"
            "  2) 腾讯云邮件推送 SES（模板制，需先申请邮件模板）\n"
            "  3) 通用 SMTP（SendCloud / 企业邮箱 / 阿里云 smtpdm.aliyun.com 等）\n"
            "  4) QQ Agent 邮箱（agent.qq.com，插件内 OAuth 扫码授权，无需填写凭证）\n"
            "  0) 跳过凭证配置（仅配置绑定与自动触发）"
        )

    # ---------- 主流程 ----------
    async def handle(self, identity: str, text: str) -> str | None:
        session = self.sessions.get(identity)
        if session is None:
            return None
        raw = (text or "").strip()
        if raw.lower() in ("取消", "cancel", "退出", "quit"):
            self.sessions.pop(identity, None)
            return "已取消 /sc setup 配置向导。"
        step = session["step"]
        handler = getattr(self, f"_step_{step}", None)
        if handler is None:
            self.sessions.pop(identity, None)
            return "配置向导状态异常，已退出。请重新发送 /sc setup。"
        return await handler(identity, session, raw)

    # ---------- 各步骤 ----------
    async def _step_choose_mail(self, identity: str, session: dict, text: str) -> str:
        if text not in _PROVIDER_CHOICES:
            return "请回复数字：1=阿里云 DirectMail，2=腾讯云 SES，3=通用 SMTP，4=QQ Agent 邮箱，0=跳过凭证配置，或回复「取消」。"
        provider = _PROVIDER_CHOICES[text]
        session["data"]["provider"] = provider
        if provider is None:
            session["step"] = "ask_test"
            return "已跳过凭证配置。\n第 3 步 / 5：是否发送一条测试邮件？回复 y / n（当前通道可能未配置）。"
        if provider == "agently":
            # Agent 邮箱走插件内 OAuth 授权，无需填写凭证：直接启用通道并引导授权
            cfg = self.plugin.cfg
            _activate_mail_provider(cfg, "agently")
            await cfg.save()
            await self.plugin.after_config_change()
            session["step"] = "ask_test"
            return (
                "已选择：QQ Agent 邮箱（agent.qq.com，插件内 OAuth 授权，无需填写凭证）。\n"
                "请先完成授权：发送 /sc agent login 获取授权链接，或到 WebUI 管理台「Agent 邮箱」卡片扫码。\n"
                "第 3 步 / 5：是否发送一条测试邮件？回复 y / n"
            )
        fields = [
            {"path": p, "prompt": prompt, "optional": optional}
            for p, prompt, optional in _FIELD_SPECS[provider]
        ]
        session["data"]["fields"] = fields
        session["data"]["field_idx"] = 0
        session["step"] = "field"
        total = len(fields)
        return (
            f"已选择：{_PROVIDER_LABELS[provider]}（第 2 步 / 5：填写凭证，共 {total} 项）\n"
            f"请回复 {fields[0]['prompt']}："
        )

    async def _step_field(self, identity: str, session: dict, text: str) -> str:
        data = session["data"]
        fields = data["fields"]
        idx = data["field_idx"]
        field = fields[idx]
        cfg = self.plugin.cfg
        value = text
        if value == "-" and field["optional"]:
            value = ""
        if not value and not field["optional"]:
            return f"该项不能为空，请重新回复 {field['prompt']}："
        try:
            converted = cfg.set(field["path"], value)
        except ValueError as exc:
            return f"❌ {exc}\n请重新回复 {field['prompt']}："
        try:
            await cfg.save()
        except Exception as exc:  # noqa: BLE001
            return f"❌ 保存配置失败：{redact_text(str(exc))[:120]}"
        leaf = field["path"].split(".")[-1]
        echo = (
            "***"
            if "secret" in leaf or "password" in leaf
            else redact_text(str(converted))
        )
        idx += 1
        data["field_idx"] = idx
        if idx < len(fields):
            return f"✅ {field['path']} = {echo}\n请回复 {fields[idx]['prompt']}："

        # 全部字段填写完毕：启用邮件通道并校验
        provider = data["provider"]
        _activate_mail_provider(cfg, provider)
        await cfg.save()
        issues = cfg.validate()
        await self.plugin.after_config_change()
        errs = [i for i in issues if i.level == "error"]
        session["step"] = "ask_test"
        note = ""
        if errs:
            note = "\n⚠️ 校验发现问题（请稍后用 /sc config set 修正）：\n" + "\n".join(
                f"- {i}" for i in errs[:5]
            )
        return (
            f"✅ 凭证已保存（{_PROVIDER_LABELS[provider]}）。{note}\n"
            "第 3 步 / 5：是否发送一条测试邮件？回复 y / n"
        )

    async def _step_ask_test(self, identity: str, session: dict, text: str) -> str:
        if text.lower() in _YES:
            session["step"] = "test_email"
            return "请回复接收测试邮件的邮箱地址（回复「跳过」跳过测试）："
        if text.lower() in _NO or text.lower() in _SKIP:
            session["step"] = "bind_email"
            return await self._ask_bind_email()
        return "请回复 y 或 n。"

    async def _step_test_email(self, identity: str, session: dict, text: str) -> str:
        if text.lower() in _SKIP:
            session["step"] = "bind_email"
            return await self._ask_bind_email()
        target = normalize_email(text)
        if not target and "@" not in text:
            binding = await self.plugin.binder.get_binding(identity)
            if binding and binding.email:
                target = binding.email
        if not target:
            return "邮箱格式不正确，请重新回复测试收件邮箱（或回复「跳过」）："
        result = await self.plugin.dispatcher.send_test_message(identity, target)
        session["step"] = "bind_email"
        if result.ok:
            head = f"✅ 测试邮件已发送到 {mask_email(target)}，请查收（若未收到请检查垃圾箱/SPF/DKIM 配置）。"
        else:
            head = f"❌ 测试邮件发送失败：{redact_text(result.error or '未知错误')}"
        return head + "\n" + await self._ask_bind_email()

    async def _ask_bind_email(self) -> str:
        return "第 4 步 / 5：请回复要绑定的收件邮箱（将发送验证码确认归属；回复「跳过」跳过绑定）："

    async def _step_bind_email(self, identity: str, session: dict, text: str) -> str:
        if text.lower() in _SKIP:
            session["step"] = "ask_auto"
            return "第 5 步 / 5：是否开启自动触发（收到地图分享自动发送）？回复 y / n"
        email = normalize_email(text)
        if not email:
            return "邮箱格式不正确，请重新回复（如 name@example.com），或回复「跳过」："
        try:
            code = await self.plugin.binder.request_code(identity, "email", email)
        except BindError as exc:
            return f"❌ {exc}"
        result = await self.plugin.dispatcher.send_verification_code(
            identity, email, code
        )
        if not result.ok:
            session["step"] = "ask_auto"
            return (
                f"❌ 验证码发送失败：{redact_text(result.error or '未知错误')}\n"
                "已跳过邮箱绑定。\n第 5 步 / 5：是否开启自动触发？回复 y / n"
            )
        session["data"]["bind_email"] = email
        session["step"] = "bind_code"
        return f"验证码已发送到 {mask_email(email)}（10 分钟内有效）。请回复 6 位验证码（回复「跳过」跳过绑定）："

    async def _step_bind_code(self, identity: str, session: dict, text: str) -> str:
        if text.lower() in _SKIP:
            session["step"] = "ask_auto"
            return "已跳过绑定。\n第 5 步 / 5：是否开启自动触发（收到地图分享自动发送）？回复 y / n"
        try:
            _channel, value = await self.plugin.binder.confirm_code(identity, text)
        except BindError as exc:
            return f"❌ {exc}\n请重新回复验证码（或回复「跳过」）："
        session["step"] = "ask_auto"
        return (
            f"✅ 绑定成功：{mask_email(value)}\n"
            "第 5 步 / 5：是否开启自动触发（收到地图分享自动发送）？回复 y / n"
        )

    async def _step_ask_auto(self, identity: str, session: dict, text: str) -> str:
        low = text.lower()
        if low in _YES:
            auto = True
        elif low in _NO:
            auto = False
        else:
            return "请回复 y 或 n。"
        cfg = self.plugin.cfg
        cfg.set("security.auto_trigger", auto)
        if auto:
            enabled = cfg.get_list("channels.enabled", ["email"])
            if "email" not in enabled:
                cfg.set("channels.enabled", ["email"] + enabled)
        await cfg.save()
        await self.plugin.after_config_change()
        provider = session["data"].get("provider")
        self.sessions.pop(identity, None)
        binding = await self.plugin.binder.get_binding(identity)
        bound = binding.masked_summary() if binding else "未绑定"
        lines = [
            "🎉 /sc setup 配置向导完成！",
            f"- 邮件通道：{_PROVIDER_LABELS.get(provider, '未变更')}（mail_providers={cfg.get_list('channels.mail_providers', [])}）",
            f"- 绑定状态：{bound}",
            f"- 自动触发：{'已开启' if auto else '已关闭'}",
            "- 后续建议：/sc doctor 自检；/sc test 发测试消息；/sc contract 查看三家地图 iOS URL Scheme 说明",
        ]
        return "\n".join(lines)
