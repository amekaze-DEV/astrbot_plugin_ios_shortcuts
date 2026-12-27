"""`/sc doctor` 自检报告：配置校验、通道连通性/统计、规则状态、捷径名与安全开关。"""

from __future__ import annotations

import time
from datetime import datetime


def _fmt_ts(ts: float | None) -> str:
    if not ts:
        return "—"
    try:
        return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M:%S")
    except (ValueError, OSError):
        return "—"


async def build_doctor_report(plugin, identity: str | None = None) -> str:
    lines: list[str] = ["【/sc doctor 自检报告】"]

    # 1) 配置校验
    issues = plugin.cfg.validate()
    errors = [i for i in issues if i.level == "error"]
    warns = [i for i in issues if i.level == "warning"]
    if not issues:
        lines.append("1) 配置校验：✅ 通过")
    else:
        lines.append(
            f"1) 配置校验：{'❌' if errors else '⚠️'} {len(errors)} 个错误 / {len(warns)} 个提醒"
        )
        for issue in issues[:12]:
            lines.append(f"   - {issue}")

    # 2) 通道状态
    lines.append("2) 通道状态：")
    delivery = getattr(plugin, "delivery", None)
    channels = getattr(plugin, "channels", {}) or {}
    if not channels:
        lines.append(
            "   （未构建任何通道：请运行 /sc setup 或检查 channels.mail_provider）"
        )
    stats = delivery.stats() if delivery is not None else {}
    for kind, ch in channels.items():
        try:
            ok, msg = await ch.health_check()
        except Exception as exc:  # noqa: BLE001
            ok, msg = False, f"自检异常: {exc}"
        st = stats.get(kind, {})
        state = delivery.breaker.state(kind) if delivery is not None else "closed"
        state_cn = {"closed": "正常", "open": "熔断中", "half_open": "半开试探"}.get(
            state, state
        )
        lines.append(f"   - [{kind}] {ch.provider}: {'✅' if ok else '❌'} {msg}")
        lines.append(
            f"     熔断:{state_cn} 成功:{st.get('success', 0)} 失败:{st.get('failures', 0)} "
            f"最近成功:{_fmt_ts(st.get('last_success_ts'))} 最近失败:{_fmt_ts(st.get('last_failure_ts'))}"
        )
        if st.get("last_error"):
            lines.append(f"     最近错误:{st.get('last_error')}")
    lines.append(
        f"   投递顺序：{' → '.join(plugin.cfg.get_list('channels.enabled', ['email'])) or '（空）'}"
    )

    # 3) 规则
    infos = plugin.registry.list_info()
    enabled = [i["name"] for i in infos if i["enabled"]]
    disabled = [i["name"] for i in infos if not i["enabled"]]
    lines.append(
        f"3) 解析规则：共 {len(infos)} 条，启用 {len(enabled)} 条"
        + (f"，停用 {disabled}" if disabled else "")
    )
    lines.append("   启用：" + (", ".join(enabled) if enabled else "（无）"))

    # 4) 捷径名
    short_name = str(plugin.cfg.get("shortcut.name", "") or "").strip()
    lines.append(
        f"4) 捷径名称：{short_name or '❌ 未配置'}（需与 iPhone 快捷指令 App 中名称完全一致）"
    )

    # 5) 安全开关
    lines.append(
        "5) 安全开关："
        f"自动触发={'开启' if plugin.cfg.get_bool('security.auto_trigger', True) else '关闭'}，"
        f"群聊={'开启' if plugin.cfg.get_bool('security.group_enabled', False) else '关闭'}，"
        f"每日上限={plugin.cfg.get_int('security.daily_limit', 200)}，"
        f"单用户日限={plugin.cfg.get_int('security.user_daily_limit', 30)}，"
        f"冷却={plugin.cfg.get_int('security.cooldown_seconds', 10)}s"
    )

    # 6) 通道限制提示
    sms_provider = str(plugin.cfg.get("channels.sms_provider", "none") or "none")
    lines.append(
        "6) 短信通道："
        + (
            "未启用（默认主通道为邮件；三家短信模板均不允许模板变量包含链接）"
            if sms_provider == "none"
            else f"{sms_provider}（仅发送固定模板+短变量；该模板不允许链接，建议改用邮件通道；变量含链接会被拦截并给出提示）"
        )
    )

    # 7) 当前用户绑定状态（脱敏）
    binding_line = "7) 绑定状态："
    if identity:
        try:
            binding = await plugin.binder.get_binding(identity)
        except Exception as exc:  # noqa: BLE001
            binding = None
            binding_line += f"读取失败（{exc}）"
        else:
            if binding is None:
                binding_line += "未绑定（发送 /sc bind 你的邮箱 进行绑定）"
            else:
                binding_line += binding.masked_summary()
                if not binding.is_bound:
                    binding_line += "（尚无已验证的收件地址）"
    else:
        binding_line += "（未提供用户标识）"
    lines.append(binding_line)
    lines.append(f"8) 生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}")
    return "\n".join(lines)
