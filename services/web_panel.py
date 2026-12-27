"""插件管理台（AstrBot 插件 View「manager」）后端 Web API。

AstrBot v4.30.5 独立插件页面：metadata.yaml 的 views 声明 + views/<name>/index.html，
页面通过 ``AstrBotPluginView.apiGet/apiPost`` 调用本模块注册的 Web API：

    /api/v1/plugins/extensions/astrbot_plugin_ios_shortcuts/<endpoint>

本模块把 endpoint（status / config / parse / test / rule）映射到插件实例能力，
统一返回 JSON：成功 ``{"status":"ok","data":...}``；失败 ``{"status":"error","message":...,"data":...}``。
所有返回给管理台的配置均脱敏（密钥 → ***，邮箱/手机号打码）。
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from astrbot.api.web import json_response, request

from ..core import contract
from ..core.redact import redact_text
from .binder import normalize_email, normalize_phone

ROUTE_PREFIX = "/astrbot_plugin_ios_shortcuts"
PLUGIN_NAME = "astrbot_plugin_ios_shortcuts"
PLUGIN_VERSION = "0.1.0"

# 路由声明：(route, methods, desc)；具体处理函数在 register_web_apis 内闭包捕获插件实例
ROUTE_SPECS: tuple[tuple[str, list[str], str], ...] = (
    (
        f"{ROUTE_PREFIX}/status",
        ["GET"],
        "管理台：聚合状态（配置/通道/规则/绑定/告警，敏感字段脱敏）",
    ),
    (f"{ROUTE_PREFIX}/config", ["POST"], "管理台：修改单项或批量配置并校验"),
    (f"{ROUTE_PREFIX}/parse", ["POST"], "管理台：预览解析结果与快捷指令 URL（不发送）"),
    (f"{ROUTE_PREFIX}/test", ["POST"], "管理台：向指定地址发送一条测试消息"),
    (f"{ROUTE_PREFIX}/rule", ["POST"], "管理台：规则启停/重载/列表"),
)


def _ok(data: Any):
    return json_response({"status": "ok", "data": data})


def _fail(message: str, data: Any = None):
    # 业务错误也用 HTTP 200 + status=error 信封，前端桥接层会抛出带 message 的错误对象
    return json_response(
        {"status": "error", "message": redact_text(message), "data": data}
    )


def _fmt_ts(ts: float | None) -> str | None:
    if not ts:
        return None
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, OSError):
        return None


def _issues(cfg) -> list[dict[str, str]]:
    return [
        {"level": i.level, "path": i.path, "message": i.message} for i in cfg.validate()
    ]


async def build_status(plugin) -> dict[str, Any]:
    """聚合管理台所需的全部状态（全部脱敏，不包含任何明文密钥/联系方式）。"""
    cfg = plugin.cfg
    delivery = getattr(plugin, "delivery", None)
    stats = delivery.stats() if delivery is not None else {}

    channels: list[dict[str, Any]] = []
    for kind, ch in (getattr(plugin, "channels", {}) or {}).items():
        try:
            healthy, health = await ch.health_check()
        except Exception as exc:  # noqa: BLE001
            healthy, health = False, f"自检异常: {redact_text(str(exc))[:120]}"
        st = stats.get(kind, {})
        channels.append(
            {
                "kind": kind,
                "provider": ch.provider,
                "supports_url": bool(ch.supports_url),
                "healthy": bool(healthy),
                "health": redact_text(str(health))[:200],
                "breaker": delivery.breaker.state(kind)
                if delivery is not None
                else "closed",
                "success": st.get("success", 0),
                "failures": st.get("failures", 0),
                "consecutive_failures": st.get("consecutive_failures", 0),
                "last_success_ts": st.get("last_success_ts"),
                "last_success_at": _fmt_ts(st.get("last_success_ts")),
                "last_failure_ts": st.get("last_failure_ts"),
                "last_failure_at": _fmt_ts(st.get("last_failure_ts")),
                "last_error": st.get("last_error"),
            }
        )

    bindings: list[dict[str, Any]] = []
    try:
        for identity in plugin.binder.admin_list_users():
            binding = await plugin.binder.get_binding(identity)
            if binding is None:
                continue
            bindings.append(
                {
                    "identity": identity,
                    "summary": binding.masked_summary(),
                    "bound": binding.is_bound,
                    "shortcut_name": binding.shortcut_name,
                    "updated_at": _fmt_ts(binding.updated_at),
                }
            )
    except Exception:  # noqa: BLE001, S110
        pass

    alerts = [
        {"ts": ts, "at": _fmt_ts(ts), "message": msg}
        for ts, msg in (getattr(plugin, "_alerts", []) or [])[-5:]
    ]

    return {
        "plugin": {
            "name": PLUGIN_NAME,
            "version": PLUGIN_VERSION,
            "disabled": bool(plugin.disabled),
            "shortcut_name": str(cfg.get("shortcut.name", "") or ""),
            "default_app": str(cfg.get("shortcut.default_app", "auto") or "auto"),
            "default_mode": str(cfg.get("shortcut.default_mode", "car") or "car"),
            "auto_trigger": cfg.get_bool("security.auto_trigger", True),
            "group_enabled": cfg.get_bool("security.group_enabled", False),
            "group_require_at": cfg.get_bool("security.group_require_at", True),
            "mail_provider": str(
                cfg.get("channels.mail_provider", "aliyun") or "aliyun"
            ),
            "sms_provider": str(cfg.get("channels.sms_provider", "none") or "none"),
            "push_provider": str(cfg.get("channels.push_provider", "bark") or "bark"),
        },
        "issues": _issues(cfg),
        "channels": channels,
        "channel_order": cfg.get_list("channels.enabled", ["email"]),
        "rules": plugin.registry.list_info(),
        "bindings": bindings,
        "alerts": alerts,
        "config": cfg.masked_dict(),
        "generated_at": time.time(),
    }


async def apply_config_updates(
    plugin, payload: dict[str, Any]
) -> tuple[bool, str, dict[str, Any]]:
    """校验并写入单/批量配置，保存后热重载通道与规则。"""
    if not isinstance(payload, dict):
        return False, "请求体必须为 JSON 对象", {}
    updates = payload.get("updates")
    if isinstance(updates, dict):
        if not updates:
            return False, "缺少配置项（updates 为空）", {}
        items: list[tuple[Any, Any]] = list(updates.items())
    elif payload.get("path") is not None:
        items = [(payload.get("path"), payload.get("value"))]
    else:
        return False, "缺少配置项（path/value 或 updates）", {}

    cfg = plugin.cfg
    prepared: list[tuple[str, Any]] = []
    skipped: list[str] = []
    for raw_path, value in items:
        path = str(raw_path or "").strip()
        if not path or not cfg.is_known_path(path):
            return False, f"未知配置项: {path}", {"path": path}
        # 密钥字段回显为 ***：原样提交视为“未修改”，避免把掩码写进真实配置
        if cfg.is_secret_path(path) and str(value) == "***":
            skipped.append(path)
            continue
        try:
            cfg.preview_change(path, value)  # 先全量校验，避免半写入
        except ValueError as exc:
            return False, str(exc), {"path": path}
        prepared.append((path, value))

    if not prepared:
        return (
            True,
            "没有需要保存的变更（密钥字段保持原值）",
            {
                "updated": [],
                "skipped": skipped,
                "issues": _issues(cfg),
                "disabled": bool(plugin.disabled),
            },
        )

    for path, value in prepared:
        cfg.set(path, value)
    try:
        await cfg.save()
    except Exception as exc:  # noqa: BLE001
        return False, f"保存配置失败: {redact_text(str(exc))[:150]}", {}
    await plugin.after_config_change()

    updated = [p for p, _ in prepared]
    msg = f"已保存 {len(updated)} 项配置"
    if skipped:
        msg += f"（{len(skipped)} 项密钥保持不变）"
    return (
        True,
        msg,
        {
            "updated": updated,
            "skipped": skipped,
            "issues": _issues(cfg),
            "disabled": bool(plugin.disabled),
        },
    )


async def preview_parse(
    plugin, payload: dict[str, Any]
) -> tuple[bool, str, dict[str, Any]]:
    """只解析并生成 URL + 各平台深链预览，不发送。"""
    if plugin.dispatcher is None:
        return False, "调度器未初始化，请检查插件是否已加载", {}
    text = str(payload.get("text") or "").strip() if isinstance(payload, dict) else ""
    if not text:
        return False, "请输入地图分享文本或链接", {}
    intent, error, rule = await plugin.dispatcher.parse_text(text)
    if intent is None:
        return False, error or "未匹配任何地图规则", {}
    try:
        url = plugin.dispatcher.build_url(intent)
    except ValueError as exc:
        return False, f"生成 URL 失败: {exc}", {}
    return (
        True,
        "解析成功",
        {
            "rule": rule,
            "intent": {
                "type": intent.type,
                "app": intent.app,
                "name": intent.name,
                "addr": intent.addr,
                "to": intent.to.to_dict() if intent.to else None,
                "from": intent.from_.to_dict() if intent.from_ else None,
                "mode": intent.mode,
                "raw": (intent.raw or "")[:200],
            },
            "url": url,
            "deep_links": contract.build_deep_links(intent),
        },
    )


async def send_test(
    plugin, payload: dict[str, Any], username: str | None
) -> tuple[bool, str, dict[str, Any]]:
    """向指定地址发送一条测试消息（管理台手动触发）。"""
    if plugin.dispatcher is None:
        return False, "调度器未初始化，请检查插件是否已加载", {}
    payload = payload if isinstance(payload, dict) else {}
    kind = str(payload.get("kind") or "email").strip().lower()
    if kind not in ("email", "sms", "push"):
        return False, "kind 仅支持 email / sms / push", {}
    raw_target = str(payload.get("target") or "").strip()
    normalized: str | None = None
    if kind == "email":
        normalized = normalize_email(raw_target)
        if not normalized:
            return False, "请填写合法的测试收件邮箱（如 name@example.com）", {}
    elif kind == "sms":
        normalized = normalize_phone(raw_target)
        if not normalized:
            return False, "请填写合法的 11 位中国大陆手机号", {}
    identity = f"webui:{username or 'admin'}"
    result = await plugin.dispatcher.send_test_message(identity, kind, normalized)
    msg = "测试消息已发送" if result.ok else (result.error or "测试消息发送失败")
    return (
        True,
        msg,
        {
            "ok": result.ok,
            "channel": result.channel,
            "provider": result.provider,
            "provider_msg_id": result.provider_msg_id,
            "error": result.error,
            "error_kind": result.error_kind,
            "attempts": result.attempts,
            "latency_ms": result.latency_ms,
        },
    )


async def manage_rule(
    plugin, payload: dict[str, Any]
) -> tuple[bool, str, dict[str, Any]]:
    """规则列表 / 启停 / 热重载。"""
    payload = payload if isinstance(payload, dict) else {}
    action = str(payload.get("action") or "list").strip().lower()
    if action == "list":
        return True, "ok", {"rules": plugin.registry.list_info()}
    if action == "reload":
        try:
            plugin.registry.reload()
            plugin._apply_declarative()
            plugin._apply_disabled_rules()
            plugin.resolver.set_allowed_hosts(
                plugin.registry.allowed_short_link_hosts()
            )
            plugin.resolver.cache_clear()
        except Exception as exc:  # noqa: BLE001
            return False, f"规则重载失败: {redact_text(str(exc))[:150]}", {}
        return True, "规则已重载", {"rules": plugin.registry.list_info()}
    if action in ("enable", "disable"):
        name = str(payload.get("name") or "").strip()
        if not name:
            return False, "缺少规则名称 name", {}
        try:
            if action == "enable":
                plugin.registry.enable(name)
            else:
                plugin.registry.disable(name)
        except KeyError as exc:
            return False, str(exc), {}
        plugin.cfg.set("advanced.disabled_rules", plugin.registry.disabled_names)
        try:
            await plugin.cfg.save()
        except Exception as exc:  # noqa: BLE001
            return False, f"保存配置失败: {redact_text(str(exc))[:150]}", {}
        return (
            True,
            f"规则 {name} 已{'启用' if action == 'enable' else '停用'}",
            {"rules": plugin.registry.list_info()},
        )
    return False, "action 仅支持 list / enable / disable / reload", {}


def register_web_apis(plugin) -> list[str]:
    """向 AstrBot 注册管理台后端 Web API；返回已注册的路由列表。"""
    register = getattr(getattr(plugin, "context", None), "register_web_api", None)
    if not callable(register):
        return []

    async def _status():
        return _ok(await build_status(plugin))

    async def _config():
        payload = await request.json(default={})
        ok, msg, data = await apply_config_updates(
            plugin, payload if isinstance(payload, dict) else {}
        )
        return _ok({"message": msg, **data}) if ok else _fail(msg, data)

    async def _parse():
        payload = await request.json(default={})
        ok, msg, data = await preview_parse(
            plugin, payload if isinstance(payload, dict) else {}
        )
        return _ok({"message": msg, **data}) if ok else _fail(msg, data)

    async def _test():
        payload = await request.json(default={})
        username = getattr(request, "username", None)
        ok, msg, data = await send_test(
            plugin, payload if isinstance(payload, dict) else {}, username
        )
        return _ok({"message": msg, **data}) if ok else _fail(msg, data)

    async def _rule():
        payload = await request.json(default={})
        ok, msg, data = await manage_rule(
            plugin, payload if isinstance(payload, dict) else {}
        )
        return _ok({"message": msg, **data}) if ok else _fail(msg, data)

    handlers = {
        f"{ROUTE_PREFIX}/status": _status,
        f"{ROUTE_PREFIX}/config": _config,
        f"{ROUTE_PREFIX}/parse": _parse,
        f"{ROUTE_PREFIX}/test": _test,
        f"{ROUTE_PREFIX}/rule": _rule,
    }
    registered: list[str] = []
    for route, methods, desc in ROUTE_SPECS:
        register(route, handlers[route], methods, desc)
        registered.append(route)
    return registered
