"""声明式规则测试（P6）：JSON 描述正则 → Intent 字段映射，无需改代码。"""

from __future__ import annotations

import json

import pytest
from astrbot_plugin_ios_shortcuts.rules import ParseContext, build_default_registry
from astrbot_plugin_ios_shortcuts.rules.declarative import DeclarativeRule
from astrbot_plugin_ios_shortcuts.services.config_manager import ConfigManager

from tests.conftest import make_config

VALID_SPEC = {
    "name": "demo_map",
    "pattern": (
        r"https://m\.demo\.com/p\?lat=(?P<to_lat>-?\d+\.\d+)&lng=(?P<to_lng>-?\d+\.\d+)"
        r"(?:&n=(?P<name>[^&\s]+))?"
    ),
    "app": "amap",
    "type": "loc",
    "sys": "gcj02",
}


@pytest.mark.asyncio
async def test_declarative_rule_parse_loc():
    rule = DeclarativeRule(VALID_SPEC)
    assert rule.declarative is True and rule.priority == 300
    text = "看看 https://m.demo.com/p?lat=30.2470&lng=120.1490&n=西湖"
    assert rule.match(text)
    intent = await rule.parse(text, ParseContext())
    assert intent.type == "loc" and intent.app == "amap"
    assert intent.name == "西湖"
    assert intent.to.lat == pytest.approx(30.247)
    assert intent.to.lng == pytest.approx(120.149)
    assert intent.to.sys == "gcj02"
    assert intent.raw == text
    assert not rule.match("https://other.example.com/x")


@pytest.mark.asyncio
async def test_declarative_rule_route_and_fallback():
    spec = {
        "name": "demo_route",
        "pattern": (
            r"demo://route\?fl=(?P<from_lat>-?\d+\.\d+),(?P<from_lng>-?\d+\.\d+)"
            r"&tl=(?P<to_lat>-?\d+\.\d+),(?P<to_lng>-?\d+\.\d+)(?:&m=(?P<mode>car|walk|bus|ride))?"
        ),
        "app": "qqmap",
        "type": "route",
        "sys": "wgs84",
        "mode": "car",
    }
    rule = DeclarativeRule(spec)
    intent = await rule.parse(
        "demo://route?fl=30.26,120.15&tl=30.247,120.149&m=walk", ParseContext()
    )
    assert intent.type == "route" and intent.mode == "walk" and intent.app == "qqmap"
    assert intent.from_.sys == "wgs84" and intent.to.lat == pytest.approx(30.247)

    # 没有 from 坐标时 route 自动降级为 nav
    nav_spec = dict(spec)
    nav_spec["pattern"] = (
        r"demo://nav\?tl=(?P<to_lat>-?\d+\.\d+),(?P<to_lng>-?\d+\.\d+)"
    )
    nav = await DeclarativeRule(nav_spec).parse(
        "demo://nav?tl=30.247,120.149", ParseContext()
    )
    assert nav.type == "nav"

    # 无法提取任何字段 → None
    bad = DeclarativeRule(
        {
            "name": "empty_rule",
            "pattern": r"demo://nothing",
            "app": "auto",
            "type": "nav",
            "mode": None,
        }
    )
    assert await bad.parse("demo://nothing", ParseContext()) is None


@pytest.mark.parametrize(
    "patch, keyword",
    [
        ({"name": ""}, "name"),
        ({"pattern": "(("}, "正则"),
        ({"pattern": r"lat=(?P<evil>\d+)"}, "命名捕获组"),
        ({"app": "google"}, "app"),
        ({"sys": "mars"}, "sys"),
        ({"type": "weather"}, "type"),
        ({"mode": "fly"}, "mode"),
        ({"pattern": ""}, "pattern"),
    ],
)
def test_invalid_specs_raise_value_error(patch, keyword):
    spec = dict(VALID_SPEC)
    spec.update(patch)
    with pytest.raises(ValueError) as exc:
        DeclarativeRule(spec)
    assert keyword in str(exc.value)


@pytest.mark.asyncio
async def test_declarative_precedence_below_code_rules():
    registry = build_default_registry()
    # 声明式规则也匹配含“高德”的文本，但代码规则 amap 优先级更高
    spec = {
        "name": "shadow_amap",
        "pattern": r"高德.*?(?P<to_lat>\d+\.\d+),(?P<to_lng>\d+\.\d+)",
        "app": "baidu",
        "type": "loc",
        "sys": "bd09",
    }
    registry.set_declarative_rules([spec])
    text = "高德地图 导航 120.149,30.247"
    picked = registry.pick(text)
    assert picked.name == "amap"
    names = [r.name for r in registry.candidates(text)]
    assert names[0] == "amap" and "shadow_amap" in names


@pytest.mark.asyncio
async def test_declarative_rules_from_config_and_reload():
    cfg = ConfigManager(make_config())
    spec = {
        "name": "cfg_demo",
        "pattern": r"https://m\.demo\.com/p\?lat=(?P<to_lat>-?\d+\.\d+)&lng=(?P<to_lng>-?\d+\.\d+)&n=(?P<name>[^&\s]+)",
        "app": "baidu",
        "type": "loc",
        "sys": "bd09",
    }
    # 混入一条非法规则：只加载合法规则，非法项进入校验错误
    cfg.set(
        "navigation.declarative_rules",
        json.dumps([spec, {"name": "bad", "pattern": "(("}], ensure_ascii=False),
    )
    assert len(cfg.declarative_rule_errors()) == 1
    assert [s["name"] for s in cfg.declarative_valid_specs()] == ["cfg_demo"]

    registry = build_default_registry()
    registry.set_declarative_rules(cfg.declarative_valid_specs())
    rule = registry.get("cfg_demo")
    assert rule is not None and rule.declarative
    intent = await rule.parse(
        "https://m.demo.com/p?lat=39.915&lng=116.404&n=天安门", ParseContext()
    )
    assert (
        intent.app == "baidu"
        and intent.to.sys == "bd09"
        and intent.to.lat == pytest.approx(39.915)
    )

    # 停用后热重载仍保持停用（由配置 navigation.disabled_rules 恢复）
    registry.disable("cfg_demo")
    cfg.set("navigation.disabled_rules", registry.disabled_names)
    registry.reload()
    registry.set_declarative_rules(cfg.declarative_valid_specs())
    registry.set_disabled(cfg.get_list("navigation.disabled_rules", []))
    assert registry.get("cfg_demo").enabled is False
    assert registry.pick("https://m.demo.com/p?lat=39.915&lng=116.404&n=天安门") is None

    # 清空声明式规则
    registry.set_declarative_rules([])
    assert registry.get("cfg_demo") is None
