"""规则基类、规则注册表、短链解析器与文本解析公共工具。"""

from __future__ import annotations

import asyncio
import importlib
import pkgutil
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..core.intent import MODES, Coord, Intent
from ..core.redact import redact_text

DEFAULT_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)

# 文本里的 URL 提取（排除中文标点与常见包裹符号）
_URL_RE = re.compile(r"https?://[^\s<>\"'，。；！？、）】》]+")
# 文本里的经纬度对
_COORD_PAIR_RE = re.compile(r"(-?\d{1,3}\.\d{2,})\s*[,，]\s*(-?\d{1,3}\.\d{2,})")


class ShortLinkError(Exception):
    """短链解析失败（网络、超时、白名单等原因）。"""


@dataclass
class ResolvedLink:
    url: str
    html: str | None = None
    status_code: int = 200
    # 重定向过程中经过的 URL（按时间顺序，不含最终落地 URL）；用于从中间跳转链接提取更完整参数
    hops: tuple[str, ...] = ()


def extract_urls(text: str) -> list[str]:
    """提取文本中的所有 http(s) 链接，去掉尾部标点。"""
    if not text:
        return []
    urls: list[str] = []
    for raw in _URL_RE.findall(text):
        url = raw.rstrip(".,;:!?)'\"")
        if url:
            urls.append(url)
    return urls


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def host_matches(host: str, suffixes: Iterable[str]) -> bool:
    host = (host or "").lower()
    for suffix in suffixes:
        s = suffix.lower().lstrip(".")
        if host == s or host.endswith("." + s):
            return True
    return False


def host_in(url: str, hosts: Iterable[str]) -> bool:
    return host_matches(host_of(url), hosts)


def q1(query: dict[str, list[str]], key: str) -> str:
    """取 query 参数首个值，不存在返回空串。"""
    values = query.get(key)
    if not values:
        return ""
    return values[0] if values[0] is not None else ""


def to_float(value: Any) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def is_number(token: str) -> bool:
    if token is None or token == "":
        return False
    try:
        float(token)
        return True
    except ValueError:
        return False


def truncate(text: str | None, limit: int) -> str:
    s = (text or "").strip()
    if limit <= 0:
        return ""
    return s if len(s) <= limit else s[:limit]


def clean_text(text: str) -> str:
    """归一化空白（保留换行），限制最大长度。"""
    if not text:
        return ""
    s = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    return s[:4000]


class ShortLinkResolver:
    """统一短链解析器：httpx 跟随重定向 + 白名单 + 超时 + TTL 缓存。"""

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        timeout: float = 8.0,
        cache_ttl: float = 3600.0,
        max_redirects: int = 5,
        allowed_hosts: Iterable[str] = (),
        clock=time.monotonic,
        max_html_bytes: int = 2 * 1024 * 1024,
        max_cache_entries: int = 256,
    ) -> None:
        self._client = client
        self._owns_client = False
        self._timeout = float(timeout)
        self._cache_ttl = float(cache_ttl)
        self._max_redirects = int(max_redirects)
        self._allowed_hosts = tuple(allowed_hosts)
        self._clock = clock
        self._max_html_bytes = int(max_html_bytes)
        self._max_cache_entries = int(max_cache_entries)
        self._cache: dict[str, tuple[float, ResolvedLink]] = {}

    def set_allowed_hosts(self, hosts: Iterable[str]) -> None:
        self._allowed_hosts = tuple(hosts)

    def set_timeout(self, timeout: float) -> None:
        """运行时更新超时时间（秒）。"""
        self._timeout = max(0.5, float(timeout))

    def _host_allowed(self, url: str) -> bool:
        host = host_of(url)
        if not host:
            return False
        return host_matches(host, self._allowed_hosts)

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout),
                follow_redirects=True,
                max_redirects=self._max_redirects,
                headers={"User-Agent": DEFAULT_UA},
            )
            self._owns_client = True
        return self._client

    def cache_clear(self) -> None:
        self._cache.clear()

    async def resolve(self, url: str) -> ResolvedLink:
        """跟随重定向解析短链，返回最终 URL 与页面文本（截断）。"""
        url = (url or "").strip()
        if not url:
            raise ShortLinkError("短链为空")
        now = self._clock()
        cached = self._cache.get(url)
        if cached is not None and cached[0] > now:
            return cached[1]
        if not url.startswith(("http://", "https://")):
            raise ShortLinkError("仅支持 http/https 短链")
        if not self._host_allowed(url):
            raise ShortLinkError(f"域名不在短链白名单内: {host_of(url) or '未知'}")
        client = self._get_client()
        try:
            resp = await asyncio.wait_for(
                client.get(url, headers={"User-Agent": DEFAULT_UA}),
                timeout=self._timeout,
            )
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise ShortLinkError("短链解析超时") from exc
        except httpx.TooManyRedirects as exc:
            raise ShortLinkError("短链重定向次数过多") from exc
        except httpx.HTTPError as exc:
            raise ShortLinkError(
                f"短链请求失败: {redact_text(str(exc))[:120]}"
            ) from exc
        final_url = str(resp.url)
        if not self._host_allowed(final_url):
            raise ShortLinkError(
                f"跳转后的域名不在白名单内: {host_of(final_url) or '未知'}"
            )
        if resp.status_code >= 400:
            raise ShortLinkError(f"短链返回 HTTP {resp.status_code}")
        text = resp.text or ""
        html = text[: self._max_html_bytes] if text else None
        hops = tuple(str(h.url) for h in resp.history)
        resolved = ResolvedLink(
            url=final_url, html=html, status_code=resp.status_code, hops=hops
        )
        if self._cache_ttl > 0:
            if len(self._cache) >= self._max_cache_entries:
                # 简单淘汰：清理过期项，仍满则丢弃最早插入的一个
                for key in [k for k, (exp, _) in self._cache.items() if exp <= now]:
                    self._cache.pop(key, None)
                if len(self._cache) >= self._max_cache_entries:
                    self._cache.pop(next(iter(self._cache)), None)
            self._cache[url] = (now + self._cache_ttl, resolved)
        return resolved

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
        self._client = None
        self._owns_client = False


@dataclass
class ParseContext:
    """规则解析上下文：注入解析器与默认偏好，便于测试。"""

    resolver: ShortLinkResolver | None = None
    default_app: str = "auto"
    default_mode: str = "car"

    async def resolve(self, url: str) -> ResolvedLink:
        if self.resolver is None:
            raise ShortLinkError("未配置短链解析器")
        return await self.resolver.resolve(url)


class Rule(ABC):
    """解析规则基类（优先级数值越小越先匹配）。"""

    name: str = "base"
    priority: int = 100
    enabled: bool = True
    short_link_hosts: tuple[str, ...] = ()
    direct_hosts: tuple[str, ...] = ()
    declarative: bool = False

    def match(self, text: str) -> bool:  # pragma: no cover - 子类实现
        raise NotImplementedError

    @abstractmethod
    async def parse(self, text: str, ctx: ParseContext) -> Intent | None:
        """解析文本/链接为 Intent；失败返回 None。"""

    def info(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "priority": self.priority,
            "enabled": bool(self.enabled),
            "declarative": bool(self.declarative),
        }


# 全局规则类注册表：@register_rule 装饰器写入，RuleRegistry 实例化
_REGISTERED_RULE_CLASSES: dict[str, type[Rule]] = {}


def register_rule(
    cls: type[Rule] | None = None,
    *,
    name: str | None = None,
    priority: int | None = None,
):
    """规则注册装饰器。

    用法：
        @register_rule
        class MyRule(Rule): ...

        @register_rule(priority=50)
        class FastRule(Rule): ...
    """

    def _wrap(target: type[Rule]) -> type[Rule]:
        if priority is not None:
            target.priority = int(priority)
        if name:
            target.name = str(name)
        if not getattr(target, "name", "") or target.name == "base":
            target.name = target.__name__.lower()
        _REGISTERED_RULE_CLASSES[target.name] = target
        return target

    if cls is not None:
        return _wrap(cls)
    return _wrap


def registered_rule_classes() -> list[type[Rule]]:
    return list(_REGISTERED_RULE_CLASSES.values())


def clear_registered_rule_classes() -> None:
    _REGISTERED_RULE_CLASSES.clear()


class RuleRegistry:
    """规则注册表：支持启停、热重载、声明式规则与按优先级匹配。"""

    BUILTIN_SKIP = frozenset({"base", "declarative", "__template__"})

    def __init__(self, *, package: str | None = None) -> None:
        self._package = package or __package__ or "rules"
        self._rules: dict[str, Rule] = {}
        self._disabled: set[str] = set()
        self._declarative_names: set[str] = set()

    # ---------- 注册与发现 ----------
    def register(self, rule: Rule, *, replace: bool = True) -> None:
        if not getattr(rule, "name", ""):
            raise ValueError("规则缺少 name")
        if rule.name in self._rules and not replace:
            return
        if not rule.enabled:
            self._disabled.add(rule.name)
        self._rules[rule.name] = rule

    def _discover_modules(self) -> list[str]:
        """导入 rules/ 包下所有规则模块（新增模块自动生效）。"""
        pkg = importlib.import_module(self._package)
        loaded: list[str] = []
        for mod in pkgutil.iter_modules(pkg.__path__):
            if mod.name in self.BUILTIN_SKIP or mod.name.startswith("_"):
                continue
            full = f"{self._package}.{mod.name}"
            if full in __import__("sys").modules:
                importlib.reload(__import__("sys").modules[full])
            else:
                importlib.import_module(full)
            loaded.append(mod.name)
        return loaded

    def load_builtin(self) -> list[str]:
        self._discover_modules()
        added: list[str] = []
        for cls in sorted(
            registered_rule_classes(), key=lambda c: (c.priority, c.name)
        ):
            if cls.name in self._rules:
                continue
            rule = cls()
            if cls.name in self._disabled:
                rule.enabled = False
            self.register(rule)
            added.append(cls.name)
        return added

    def reload(self) -> list[str]:
        """重新扫描 rules/ 目录并重建代码规则（保留启停状态与声明式规则）。"""
        names = self._discover_modules()
        # 移除旧的代码规则（保留声明式规则）
        for rname in [n for n in self._rules if n not in self._declarative_names]:
            self._rules.pop(rname, None)
        for cls in sorted(
            registered_rule_classes(), key=lambda c: (c.priority, c.name)
        ):
            rule = cls()
            rule.enabled = cls.name not in self._disabled
            self.register(rule, replace=True)
        return [r.name for r in self.all()] or names

    def set_declarative_rules(self, specs: list[dict[str, Any]]) -> None:
        """载入声明式规则（先清空旧声明式规则）。"""
        from .declarative import DeclarativeRule

        for old in self._declarative_names:
            self._rules.pop(old, None)
        self._declarative_names.clear()
        for spec in specs or []:
            rule = DeclarativeRule(spec)
            name = rule.name
            if name in self._rules and name not in self._declarative_names:
                rule.name = f"decl:{name}"
            rule.enabled = rule.name not in self._disabled
            self._rules[rule.name] = rule
            self._declarative_names.add(rule.name)
            if not rule.enabled:
                self._disabled.add(rule.name)

    # ---------- 启停 ----------
    def enable(self, name: str) -> None:
        if name not in self._rules:
            raise KeyError(f"规则不存在: {name}")
        self._rules[name].enabled = True
        self._disabled.discard(name)

    def disable(self, name: str) -> None:
        if name not in self._rules:
            raise KeyError(f"规则不存在: {name}")
        self._rules[name].enabled = False
        self._disabled.add(name)

    def set_disabled(self, names: Iterable[str]) -> None:
        wanted = {str(n) for n in names}
        for rname, rule in self._rules.items():
            rule.enabled = rname not in wanted
        self._disabled = {n for n in wanted if n in self._rules}

    @property
    def disabled_names(self) -> list[str]:
        return sorted(n for n, r in self._rules.items() if not r.enabled)

    # ---------- 查询 ----------
    def all(self) -> list[Rule]:
        return sorted(self._rules.values(), key=lambda r: (r.priority, r.name))

    def get(self, name: str) -> Rule | None:
        return self._rules.get(name)

    def candidates(self, text: str) -> list[Rule]:
        """返回所有命中的启用规则（按优先级升序）。"""
        if not text:
            return []
        result = []
        for rule in self.all():
            if not rule.enabled or rule.declarative:
                continue
            try:
                if rule.match(text):
                    result.append(rule)
            except Exception:  # noqa: BLE001, S112
                continue
        # 声明式规则兜底（代码规则优先级更高）
        for rule in self.all():
            if not rule.enabled or not rule.declarative:
                continue
            try:
                if rule.match(text):
                    result.append(rule)
            except Exception:  # noqa: BLE001, S112
                continue
        return result

    def pick(self, text: str) -> Rule | None:
        found = self.candidates(text)
        return found[0] if found else None

    def allowed_short_link_hosts(self) -> tuple[str, ...]:
        hosts: list[str] = []
        for rule in self.all():
            if not rule.enabled:
                continue
            hosts.extend(rule.short_link_hosts)
            hosts.extend(rule.direct_hosts)
        # 去重保序
        return tuple(dict.fromkeys(hosts))

    def list_info(self) -> list[dict[str, Any]]:
        return [r.info() for r in self.all()]


# ---------- 文本解析公共工具（三家规则共用） ----------

_NAME_PATTERNS = (
    r"(?:导航到|导航去|导航至|去往|前往|目的地[:：]?|终点[:：]?)\s*([^\s，。,;；!！?？]{1,30})",
    r"(?:导航|去)\s+([^\s，。,;；!！?？]{1,30})",
)
_PLACE_PATTERNS = (
    r"(?:我在|当前位置[:：]?|位置[:：]?|定位[:：]?)\s*([^\s，。,;；!！?？]{1,30})",
)
_ADDR_PATTERN = r"地址[:：]?\s*([^\n，。,;；!！?？]{2,60})"
_ROUTE_PATTERN = (
    r"从\s*([^\s，。,;；\n]{1,30}?)\s*(?:到|至|去)\s*([^\s，。,;；!！?？\n]{1,30})"
)


def extract_coord_pairs(text: str) -> list[tuple[float, float]]:
    """从文本提取 (lat, lng) 坐标对，自动识别经纬度顺序。"""
    pairs: list[tuple[float, float]] = []
    for m in _COORD_PAIR_RE.finditer(text or ""):
        a, b = float(m.group(1)), float(m.group(2))
        if 73.0 <= a <= 136.0 and 3.0 <= b <= 54.0:
            # 前经度后纬度
            pairs.append((b, a))
        elif 3.0 <= a <= 54.0 and 73.0 <= b <= 136.0:
            # 前纬度后经度
            pairs.append((a, b))
        elif (
            -90.0 <= a <= 90.0
            and -180.0 <= b <= 180.0
            and abs(a) <= 54.0
            and abs(b) >= 60.0
        ):
            pairs.append((a, b))
    return pairs


def parse_text_intent(
    text: str,
    *,
    app: str,
    sys_name: str,
    keywords: tuple[str, ...],
    default_mode: str = "car",
) -> Intent | None:
    """通用中文分享文本解析：坐标 + 关键词 → Intent。

    - 含坐标且同时有"路线/导航"语义 → route(两个坐标) / nav(一个坐标)
    - 含坐标无路线语义 → loc
    - 无坐标但能提取名称/地址 → loc（只有 name/addr，保留 raw）
    """
    if not text:
        return None
    lowered = text.lower()
    if not any(k.lower() in lowered for k in keywords):
        return None
    body = text[:2000]

    mode = default_mode if default_mode in MODES else "car"
    if any(k in body for k in ("驾车", "开车", "自驾")):
        mode = "car"
    elif "步行" in body:
        mode = "walk"
    elif any(k in body for k in ("骑行", "骑车")):
        mode = "ride"
    elif any(k in body for k in ("公交", "地铁", "乘车")):
        mode = "bus"

    pairs = extract_coord_pairs(body)
    is_route = any(
        k in body for k in ("路线", "规划", "怎么走", "途经", "途径", "全程")
    )
    is_nav = any(k in body for k in ("导航", "去这里", "到这里", "前往"))

    name: str | None = None
    loc_name: str | None = None
    addr: str | None = None
    start_name: str | None = None

    m_route = re.search(_ROUTE_PATTERN, body)
    if m_route:
        start_name = m_route.group(1).strip() or None
        name = m_route.group(2).strip() or None
    if name is None:
        for pattern in _NAME_PATTERNS:
            m = re.search(pattern, body)
            if m:
                name = m.group(1).strip()
                break
    for pattern in _PLACE_PATTERNS:
        m = re.search(pattern, body)
        if m:
            loc_name = m.group(1).strip()
            break
    m_addr = re.search(_ADDR_PATTERN, body)
    if m_addr:
        addr = m_addr.group(1).strip() or None

    if pairs:
        # 文本中出现两个及以上坐标点：视为起终点路线（即使没有“路线/导航”关键词）
        if len(pairs) >= 2:
            return Intent(
                type="route",
                app=app,
                name=name,
                addr=addr,
                to=Coord(pairs[1][0], pairs[1][1], sys_name),
                from_=Coord(pairs[0][0], pairs[0][1], sys_name),
                mode=mode,
                raw=text,
            )
        if is_route or is_nav:
            return Intent(
                type="nav",
                app=app,
                name=name,
                addr=addr,
                to=Coord(pairs[0][0], pairs[0][1], sys_name),
                mode=mode,
                raw=text,
            )
        return Intent(
            type="loc",
            app=app,
            name=name or loc_name,
            addr=addr,
            to=Coord(pairs[0][0], pairs[0][1], sys_name),
            raw=text,
        )

    # 无坐标：只要有名称/地址就降级为 loc
    if name or loc_name or addr or (is_route and (start_name or name)):
        return Intent(
            type="loc",
            app=app,
            name=name or loc_name,
            addr=addr,
            raw=text,
        )
    return None
