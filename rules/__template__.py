"""新规则模板（不会被自动导入，仅作扩展参考；可用 /sc rule scaffold <名称> 输出）。

新增一个地图来源只需三步：
    1. 复制本文件为 rules/<vendor>.py，修改类名与 name；
    2. 填好 match()（快速判断）与 parse()（返回 Intent 或 None）；
    3. 重启/热重载插件（或在聊天中发送 /sc rule reload），rules/ 下带 @register_rule 的模块会被自动发现。

注意：
    - 坐标系必须如实标注（gcj02 / bd09 / wgs84）；
    - 解析不到坐标但有 name/addr 时返回 type="loc" 且 to=None；
    - 所有网络请求必须通过 ctx.resolve()（内置超时、白名单、缓存），不要自己裸发请求。
"""

from __future__ import annotations

from ..core.intent import Coord, Intent
from .base import (
    ParseContext,
    Rule,
    clean_text,
    extract_urls,
    host_in,
    parse_text_intent,
    register_rule,
)

# 该来源的分享短链域名（需要跟随重定向）与可直接解析的域名
TEMPLATE_SHORT_HOSTS = ("short.example.com",)
TEMPLATE_DIRECT_HOSTS = ("share.example.com",)
TEMPLATE_KEYWORDS = ("示例地图", "examplemap")


@register_rule
class TemplateRule(Rule):
    """示例规则：接入一个新地图来源。"""

    name = "template_example"  # 唯一名称；改为你的厂商名
    priority = 120  # 数值越小越先匹配；代码规则默认 100，声明式规则 300
    short_link_hosts = TEMPLATE_SHORT_HOSTS
    direct_hosts = TEMPLATE_DIRECT_HOSTS

    def match(self, text: str) -> bool:
        """快速判断：是否可能是本规则处理的文本/链接。"""
        if not text:
            return False
        for url in extract_urls(text):
            if host_in(url, self.short_link_hosts + self.direct_hosts):
                return True
        return any(k in text for k in TEMPLATE_KEYWORDS)

    async def parse(self, text: str, ctx: ParseContext) -> Intent | None:
        """解析为 Intent；无法解析返回 None。"""
        body = clean_text(text)
        if not body:
            return None
        for url in extract_urls(body):
            if host_in(url, self.short_link_hosts):
                # 短链：必须走 ctx.resolve（超时/白名单/1 小时缓存）
                resolved = await ctx.resolve(url)
                # 示例：假设最终链接形如 https://share.example.com/poi?lat=..&lng=..&name=..
                intent = parse_template_url(resolved.url, body)
                if intent:
                    return intent
            elif host_in(url, self.direct_hosts):
                intent = parse_template_url(url, body)
                if intent:
                    return intent
        # 文本分享兜底（含坐标/名称/路线语义）
        return parse_text_intent(
            body,
            app="auto",  # 可改为 amap / baidu / qqmap
            sys_name="gcj02",  # 必须如实填写坐标系
            keywords=TEMPLATE_KEYWORDS,
            default_mode=ctx.default_mode,
        )


def parse_template_url(url: str, raw: str) -> Intent | None:
    """示例：解析普通 URL 参数（请按实际链接结构调整）。"""
    from urllib.parse import parse_qs, urlsplit

    query = parse_qs(urlsplit(url).query)
    try:
        lat = float(query["lat"][0])
        lng = float(query["lng"][0])
    except (KeyError, IndexError, ValueError):
        return None
    name = query.get("name", [None])[0]
    return Intent(
        type="loc",
        app="auto",
        name=name,
        to=Coord(lat, lng, "gcj02"),
        raw=raw,
    )


# ---------------- 对应测试模板（复制到 tests/test_rules.py 后按需修改） ----------------
TEST_TEMPLATE = """
import pytest
from astrbot_plugin_ios_shortcuts.rules import ParseContext, ResolvedLink, ShortLinkError
from astrbot_plugin_ios_shortcuts.rules.template_example import TemplateRule


class FakeResolver:
    def __init__(self, mapping=None):
        self.mapping = mapping or {}
        self.calls = []

    async def resolve(self, url):
        self.calls.append(url)
        item = self.mapping.get(url)
        if item is None:
            raise ShortLinkError("未配置的测试短链")
        return item if isinstance(item, ResolvedLink) else ResolvedLink(url=item)


@pytest.mark.asyncio
async def test_template_rule_positive_url():
    rule = TemplateRule()
    url = "https://share.example.com/poi?lat=30.247&lng=120.149&name=%E8%A5%BF%E6%B9%96"
    assert rule.match(url)
    intent = await rule.parse(url, ParseContext())
    assert intent is not None and intent.type == "loc"
    assert intent.to.lat == pytest.approx(30.247) and intent.to.lng == pytest.approx(120.149)
    assert intent.to.sys == "gcj02" and intent.name == "西湖"


@pytest.mark.asyncio
async def test_template_rule_positive_short_link():
    rule = TemplateRule()
    final = "https://share.example.com/poi?lat=30.247&lng=120.149&name=test"
    resolver = FakeResolver({"https://short.example.com/abc": final})
    intent = await rule.parse("https://short.example.com/abc", ParseContext(resolver=resolver))
    assert intent is not None and resolver.calls == ["https://short.example.com/abc"]


@pytest.mark.asyncio
async def test_template_rule_text_and_negative():
    rule = TemplateRule()
    loc = await rule.parse("示例地图 我在西湖", ParseContext())
    assert loc is not None and loc.type == "loc" and loc.name == "西湖"
    assert not rule.match("无关文本 https://other.example.com/x")
    assert await rule.parse("无关文本", ParseContext()) is None
"""
