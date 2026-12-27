"""rules 包：规则注册机制与三家地图解析规则。"""

from .base import (
    ParseContext,
    ResolvedLink,
    Rule,
    RuleRegistry,
    ShortLinkError,
    ShortLinkResolver,
    clear_registered_rule_classes,
    register_rule,
    registered_rule_classes,
)
from .declarative import DeclarativeRule


def build_default_registry() -> RuleRegistry:
    """创建并加载内置规则的注册表（自动发现 rules/ 下的 @register_rule 模块）。"""
    registry = RuleRegistry(package=__name__)
    registry.load_builtin()
    return registry


__all__ = [
    "DeclarativeRule",
    "ParseContext",
    "ResolvedLink",
    "Rule",
    "RuleRegistry",
    "ShortLinkError",
    "ShortLinkResolver",
    "build_default_registry",
    "clear_registered_rule_classes",
    "register_rule",
    "registered_rule_classes",
]
