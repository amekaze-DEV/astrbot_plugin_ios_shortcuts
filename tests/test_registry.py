"""规则注册 / 启停 / 热重载测试（P6）。"""

from __future__ import annotations

import pytest
from astrbot_plugin_ios_shortcuts.core.intent import Coord, Intent
from astrbot_plugin_ios_shortcuts.rules import (
    ParseContext,
    Rule,
    build_default_registry,
    register_rule,
)
from astrbot_plugin_ios_shortcuts.rules.base import (
    _REGISTERED_RULE_CLASSES,
    RuleRegistry,
)


def _cleanup(name: str) -> None:
    _REGISTERED_RULE_CLASSES.pop(name, None)


@pytest.mark.asyncio
async def test_register_decorator_and_priority_order():
    @register_rule(name="test_low", priority=500)
    class LowRule(Rule):
        def match(self, text: str) -> bool:
            return "测试地图" in text

        async def parse(self, text: str, ctx: ParseContext):
            return Intent("loc", "auto", name="low")

    @register_rule(name="test_high", priority=10)
    class HighRule(Rule):
        def match(self, text: str) -> bool:
            return "测试地图" in text

        async def parse(self, text: str, ctx: ParseContext):
            return Intent("loc", "auto", name="high")

    try:
        registry = RuleRegistry(package="astrbot_plugin_ios_shortcuts.rules")
        registry.register(HighRule())
        registry.register(LowRule())
        picked = registry.pick("测试地图 分享")
        assert picked.name == "test_high"
        names = [r.name for r in registry.candidates("测试地图 分享")]
        assert names == ["test_high", "test_low"]
        intent = await picked.parse("测试地图 分享", ParseContext())
        assert intent.name == "high"
    finally:
        _cleanup("test_low")
        _cleanup("test_high")


@pytest.mark.asyncio
async def test_enable_disable_and_disabled_names():
    registry = build_default_registry()
    assert (
        registry.pick("https://uri.amap.com/marker?position=120.149,30.247").name
        == "amap"
    )
    registry.disable("amap")
    assert registry.pick("https://uri.amap.com/marker?position=120.149,30.247") is None
    assert "amap" in registry.disabled_names
    assert any(
        i["name"] == "amap" and i["enabled"] is False for i in registry.list_info()
    )
    registry.enable("amap")
    assert (
        registry.pick("https://uri.amap.com/marker?position=120.149,30.247").name
        == "amap"
    )
    with pytest.raises(KeyError):
        registry.disable("no_such_rule")
    with pytest.raises(KeyError):
        registry.enable("no_such_rule")

    registry.set_disabled(["baidu", "not_exist"])
    assert registry.get("baidu").enabled is False
    assert registry.get("amap").enabled is True
    assert registry.disabled_names == ["baidu"]


def test_hot_discovery_of_new_decorated_rule():
    """未改核心代码：新规则只要带 @register_rule，load_builtin/reload 即可自动发现。"""
    registry = build_default_registry()
    assert registry.get("dyn_auto_rule") is None

    @register_rule(name="dyn_auto_rule", priority=90)
    class DynAutoRule(Rule):
        direct_hosts = ("dyn.example.com",)

        def match(self, text: str) -> bool:
            return "dyn.example.com" in text

        async def parse(self, text: str, ctx: ParseContext):
            return Intent(
                "loc", "amap", name="动态规则", to=Coord(30.0, 120.0, "gcj02"), raw=text
            )

    try:
        added = registry.load_builtin()
        assert "dyn_auto_rule" in added
        assert registry.get("dyn_auto_rule") is not None
        assert registry.pick("https://dyn.example.com/x").name == "dyn_auto_rule"
        assert registry.pick("高德地图 导航到灵隐寺 120.149,30.247").name == "amap"
        # 新规则域名自动并入短链/直链白名单
        assert "dyn.example.com" in registry.allowed_short_link_hosts()
        # reload 同样可重新发现
        registry.reload()
        assert registry.get("dyn_auto_rule") is not None
    finally:
        _cleanup("dyn_auto_rule")


def test_reload_preserves_disabled_state_and_returns_names():
    registry = build_default_registry()
    registry.disable("qqmap")
    names = registry.reload()
    assert {"amap", "baidu", "qqmap"} <= set(names)
    assert registry.get("qqmap").enabled is False
    assert registry.get("amap").enabled is True
    # 调用方（插件）在 reload 后会按配置重新同步停用列表
    registry.set_disabled([])
    assert registry.get("qqmap").enabled is True


def test_registry_register_requires_name():
    class NoName(Rule):
        name = ""

        def match(self, text: str) -> bool:
            return False

        async def parse(self, text: str, ctx: ParseContext):
            return None

    registry = RuleRegistry(package="astrbot_plugin_ios_shortcuts.rules")
    with pytest.raises(ValueError):
        registry.register(NoName())
