"""配置管理：读取/校验/写入/脱敏展示 _conf_schema.json 定义的插件配置。"""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.intent import APPS, MODES
from ..core.redact import is_secret_key, mask_secret, redact_text

# 支持的邮件服务商（与 _conf_schema.json 的 channels.mail_providers 选项一致）
MAIL_PROVIDERS = ("aliyun", "tencent", "agently", "smtp")

_SCHEMA_CACHE: dict[str, Any] | None = None


def load_schema() -> dict[str, Any]:
    """读取插件根目录的 _conf_schema.json（带缓存）。"""
    global _SCHEMA_CACHE
    if _SCHEMA_CACHE is not None:
        return _SCHEMA_CACHE
    path = Path(__file__).resolve().parent.parent / "_conf_schema.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        _SCHEMA_CACHE = data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        _SCHEMA_CACHE = {}
    return _SCHEMA_CACHE


def flatten_schema(
    schema: dict[str, Any], prefix: str = ""
) -> dict[str, dict[str, Any]]:
    """把嵌套的 schema 拍平成 path -> 叶子字段定义。"""
    out: dict[str, dict[str, Any]] = {}
    for key, field in (schema or {}).items():
        if not isinstance(field, dict):
            continue
        path = f"{prefix}.{key}" if prefix else str(key)
        ftype = field.get("type")
        if ftype == "object":
            items = field.get("items")
            if isinstance(items, dict):
                out.update(flatten_schema(items, path))
            continue
        out[path] = field
    return out


@dataclass
class ConfigIssue:
    level: str  # error | warning
    path: str
    message: str

    def __str__(self) -> str:
        return f"[{self.level}] {self.path}: {self.message}"


def default_for_field(field: dict[str, Any]) -> Any:
    if "default" in field:
        return copy.deepcopy(field["default"])
    ftype = field.get("type", "string")
    if ftype in ("int",):
        return 0
    if ftype in ("float",):
        return 0.0
    if ftype in ("bool",):
        return False
    if ftype in ("list",):
        return []
    if ftype in ("dict", "object"):
        return {}
    return ""


class ConfigManager:
    """包装 AstrBotConfig（或普通 dict），提供路径读写、校验与脱敏。"""

    def __init__(
        self,
        config: Any = None,
        *,
        schema: dict[str, Any] | None = None,
        save_cb=None,
    ) -> None:
        self._cfg = config if config is not None else {}
        self.schema = schema if schema is not None else load_schema()
        self._flat = flatten_schema(self.schema)
        self._save_cb = save_cb

    @property
    def raw(self) -> Any:
        return self._cfg

    # ---------- 读取 ----------
    def get(self, path: str, default: Any = None) -> Any:
        cur: Any = self._cfg
        for part in str(path).split("."):
            if isinstance(cur, Mapping) and part in cur:
                cur = cur[part]
            else:
                return default
        return default if cur is None else cur

    def get_int(self, path: str, default: int = 0) -> int:
        try:
            val = self.get(path, default)
            return int(val)
        except (TypeError, ValueError):
            return default

    def get_float(self, path: str, default: float = 0.0) -> float:
        try:
            val = self.get(path, default)
            return float(val)
        except (TypeError, ValueError):
            return default

    def get_bool(self, path: str, default: bool = False) -> bool:
        val = self.get(path, default)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)

    def get_list(self, path: str, default: list | None = None) -> list:
        val = self.get(path, default if default is not None else [])
        if isinstance(val, (list, tuple)):
            return list(val)
        if isinstance(val, str):
            text = val.strip()
            if not text:
                return []
            if text.startswith("["):
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, list):
                        return parsed
                except Exception:  # noqa: BLE001
                    return [text]
            return [p.strip() for p in text.replace("，", ",").split(",") if p.strip()]
        return []

    # ---------- 写入 ----------
    def _coerce(self, path: str, value: Any, field: dict[str, Any]) -> Any:
        ftype = field.get("type", "string")
        if isinstance(value, str):
            value = value.strip() if ftype != "text" else value
        if ftype == "int":
            try:
                if isinstance(value, bool):
                    raise ValueError  # noqa: TRY004
                converted = int(float(value))
            except (TypeError, ValueError):
                raise ValueError(f"{path} 需要整数，收到: {value!r}") from None
        elif ftype == "float":
            try:
                converted = float(value)
            except (TypeError, ValueError):
                raise ValueError(f"{path} 需要数字，收到: {value!r}") from None
        elif ftype == "bool":
            if isinstance(value, bool):
                converted = value
            elif str(value).strip().lower() in ("true", "1", "yes", "on", "是"):
                converted = True
            elif str(value).strip().lower() in ("false", "0", "no", "off", "否"):
                converted = False
            else:
                raise ValueError(f"{path} 需要布尔值（true/false），收到: {value!r}")
        elif ftype == "list":
            if isinstance(value, (list, tuple)):
                converted = list(value)
            elif isinstance(value, str):
                text = value.strip()
                if not text:
                    converted = []
                elif text.startswith("["):
                    try:
                        parsed = json.loads(text)
                    except Exception as exc:  # noqa: BLE001
                        raise ValueError(f"{path} 列表 JSON 解析失败: {exc}") from None
                    if not isinstance(parsed, list):
                        raise ValueError(f"{path} 需要列表")
                    converted = parsed
                else:
                    converted = [
                        p.strip()
                        for p in text.replace("，", ",").split(",")
                        if p.strip()
                    ]
            else:
                raise ValueError(f"{path} 需要列表")
            options = field.get("options")
            if options:
                bad = [x for x in converted if x not in options]
                if bad:
                    raise ValueError(
                        f"{path} 存在不在可选项内的值: {bad}（可选 {options}）"
                    )
        elif ftype in ("dict", "object"):
            if isinstance(value, Mapping):
                converted = dict(value)
            elif isinstance(value, str):
                try:
                    parsed = json.loads(value)
                except Exception as exc:  # noqa: BLE001
                    raise ValueError(f"{path} 需要 JSON 对象: {exc}") from None
                if not isinstance(parsed, dict):
                    raise ValueError(f"{path} 需要 JSON 对象")  # noqa: TRY004
                converted = parsed
            else:
                raise ValueError(f"{path} 需要对象")
        else:  # string / text / 其它
            converted = "" if value is None else str(value)
            options = field.get("options")
            if options and converted not in options:
                raise ValueError(
                    f"{path} 的值 {converted!r} 不在可选项内（可选 {options}）"
                )
        return converted

    def set(self, path: str, value: Any) -> Any:
        """设置单项配置（自动按 schema 类型转换与校验）。返回转换后的值。"""
        path = str(path).strip()
        field = self._flat.get(path)
        if field is None:
            raise ValueError(f"未知配置项: {path}")
        converted = self._coerce(path, value, field)
        parts = path.split(".")
        cur: Any = self._cfg
        for part in parts[:-1]:
            nxt = cur.get(part) if isinstance(cur, Mapping) else None
            if not isinstance(nxt, Mapping):
                nxt = {}
                cur[part] = nxt
            elif not isinstance(nxt, dict):
                # AstrBotConfig 子对象可能不可直接赋值，unwrap 为普通 dict 再写回
                nxt = dict(nxt)
                cur[part] = nxt
            cur = nxt
        cur[parts[-1]] = converted
        return converted

    def unset(self, path: str) -> Any:
        """把配置项恢复为 schema 默认值。"""
        path = str(path).strip()
        field = self._flat.get(path)
        if field is None:
            raise ValueError(f"未知配置项: {path}")
        default = default_for_field(field)
        return self.set(path, default)

    def preview_change(self, path: str, value: Any) -> tuple[Any, Any, Any]:
        """校验但不写入，返回 (旧值脱敏, 新值脱敏, 类型转换后的新值)。"""
        path = str(path).strip()
        field = self._flat.get(path)
        if field is None:
            raise ValueError(f"未知配置项: {path}")
        converted = self._coerce(path, value, field)
        old = self.get(path)
        return (
            self._mask_value(path, field, old),
            self._mask_value(path, field, converted),
            converted,
        )

    def is_known_path(self, path: str) -> bool:
        return str(path).strip() in self._flat

    def is_secret_path(self, path: str) -> bool:
        """判断某配置项是否为密钥字段（脱敏回显为 ***，提交 *** 时视为未修改）。"""
        p = str(path).strip()
        field = self._flat.get(p, {})
        leaf = p.split(".")[-1] if p else ""
        return bool(field.get("secret") or is_secret_key(leaf))

    def leaf_paths(self) -> list[str]:
        return sorted(self._flat.keys())

    # ---------- 邮件服务商 ----------
    def mail_providers(self) -> list[str]:
        """返回配置的邮件服务商优先级列表（保持顺序与重复项，供校验使用）。

        新配置项为 channels.mail_providers（有序列表）；缺失时兼容旧单值 channels.mail_provider。
        """
        raw = self.get("channels.mail_providers", None)
        if raw is None:
            legacy = str(self.get("channels.mail_provider", "") or "").strip().lower()
            return [legacy] if legacy and legacy != "none" else []
        vals = self.get_list("channels.mail_providers", [])
        out: list[str] = []
        for item in vals:
            p = str(item or "").strip().lower()
            if p and p != "none":
                out.append(p)
        return out

    def _mail_provider_field_errors(self, provider: str) -> list[tuple[str, str]]:
        """校验单个邮件服务商的必填项/范围，返回 [(配置路径, 提示)]。"""
        errs: list[tuple[str, str]] = []
        if provider == "smtp":
            for key in ("host", "from_addr"):
                if not str(self.get(f"channels.smtp.{key}", "") or "").strip():
                    errs.append((f"channels.smtp.{key}", "通用 SMTP 必需项不能为空"))
            try:
                port = int(self.get("channels.smtp.port", 465))
                if not (1 <= port <= 65535):
                    errs.append(("channels.smtp.port", "端口范围需为 1~65535"))
            except (TypeError, ValueError):
                errs.append(("channels.smtp.port", "端口必须为整数"))
            if self.get("channels.smtp.security", "ssl") not in (
                "ssl",
                "starttls",
                "none",
            ):
                errs.append(("channels.smtp.security", "可选值为 ssl/starttls/none"))
        elif provider == "aliyun":
            for key in ("access_key_id", "access_key_secret", "account_name"):
                if not str(self.get(f"channels.mail_aliyun.{key}", "") or "").strip():
                    errs.append(
                        (
                            f"channels.mail_aliyun.{key}",
                            "阿里云 DirectMail 必需项不能为空",
                        )
                    )
        elif provider == "tencent":
            for key in (
                "secret_id",
                "secret_key",
                "region",
                "from_email_address",
                "template_id",
            ):
                if not str(self.get(f"channels.mail_tencent.{key}", "") or "").strip():
                    msg = "腾讯云 SES 必需项不能为空"
                    if key == "template_id":
                        msg += "（SES 默认仅支持模板发信，请到控制台申请邮件模板）"
                    errs.append((f"channels.mail_tencent.{key}", msg))
        elif provider == "agently":
            try:
                agently_timeout = int(
                    self.get("channels.mail_agently.timeout_seconds", 25)
                )
                if not (5 <= agently_timeout <= 120):
                    errs.append(
                        (
                            "channels.mail_agently.timeout_seconds",
                            "Agent 邮箱发送超时需为 5~120 秒",
                        )
                    )
            except (TypeError, ValueError):
                errs.append(
                    (
                        "channels.mail_agently.timeout_seconds",
                        "Agent 邮箱发送超时必须为整数",
                    )
                )
        return errs

    # ---------- 脱敏 ----------
    @staticmethod
    def _mask_value(path: str, field: dict[str, Any], value: Any) -> Any:
        leaf_key = path.split(".")[-1]
        if field.get("secret") or is_secret_key(leaf_key):
            return mask_secret(value)
        if isinstance(value, str):
            return redact_text(value)
        if isinstance(value, list):
            return [redact_text(v) if isinstance(v, str) else v for v in value]
        return value

    def _mask_tree(self, node: Any, prefix: str = "") -> Any:
        if isinstance(node, Mapping):
            out: dict[str, Any] = {}
            for key, value in node.items():
                path = f"{prefix}.{key}" if prefix else str(key)
                if isinstance(value, Mapping):
                    out[key] = self._mask_tree(value, path)
                else:
                    field = self._flat.get(path, {})
                    out[key] = self._mask_value(path, field, value)
            return out
        return node

    def masked_dict(self) -> dict[str, Any]:
        """返回整个配置的脱敏副本（密钥→***，邮箱等联系方式打码）。"""
        return self._mask_tree(
            copy.deepcopy(dict(self._cfg)) if isinstance(self._cfg, Mapping) else {}
        )

    def masked_json(self) -> str:
        return json.dumps(
            self.masked_dict(), ensure_ascii=False, indent=2, sort_keys=True
        )

    def masked_value(self, path: str) -> Any:
        field = self._flat.get(path, {})
        return self._mask_value(path, field, self.get(path))

    # ---------- 校验 ----------
    def validate(self) -> list[ConfigIssue]:
        issues: list[ConfigIssue] = []

        def err(path: str, msg: str) -> None:
            issues.append(ConfigIssue("error", path, msg))

        def warn(path: str, msg: str) -> None:
            issues.append(ConfigIssue("warning", path, msg))

        # 1) 标签与默认策略
        name = str(self.get("shortcut.name", "") or "").strip()
        if not name:
            err("shortcut.name", "标签名不能为空（用于邮件主题前缀，如 [地图直达]）")
        elif len(name) > 64:
            err("shortcut.name", "标签名不能超过 64 个字符")
        if self.get("shortcut.default_app", "auto") not in APPS:
            err("shortcut.default_app", f"默认地图 App 非法，可选 {APPS}")
        if self.get("shortcut.default_mode", "car") not in MODES:
            err("shortcut.default_mode", f"默认出行方式非法，可选 {MODES}")

        # 2) 通道
        enabled = self.get("channels.enabled", ["email"])
        if not isinstance(enabled, list):
            err("channels.enabled", '必须为列表，例如 ["email"]')
            enabled = []
        else:
            unknown = [x for x in enabled if x != "email"]
            if unknown:
                err(
                    "channels.enabled",
                    f"包含未知通道: {unknown}（当前仅支持 email）",
                )
            if not enabled:
                warn(
                    "channels.enabled",
                    "未启用任何通道，自动发送不可用（/sc parse 仍可用）",
                )

        providers = self.mail_providers()
        unknown = [p for p in providers if p not in MAIL_PROVIDERS]
        if unknown:
            err(
                "channels.mail_providers",
                f"存在未知邮件服务商: {unknown}（可选 {'/'.join(MAIL_PROVIDERS)}）",
            )
        dups = sorted({p for p in providers if providers.count(p) > 1})
        if dups:
            err("channels.mail_providers", f"邮件服务商不能重复: {dups}")
        valid_providers = [p for p in providers if p in MAIL_PROVIDERS]
        if not providers:
            warn(
                "channels.mail_providers",
                "未配置邮件服务商，自动发送不可用（/sc parse 仍可用）",
            )
        elif valid_providers and "email" not in enabled:
            warn(
                "channels.enabled",
                "已配置邮件服务商但 channels.enabled 未包含 email，自动发送不会使用邮件通道",
            )
        # 多服务商：只要有一个服务商配置完整，其余不完整的降级为提醒（发送时自动跳过/降级到下一个）
        per_provider = {p: self._mail_provider_field_errors(p) for p in valid_providers}
        complete = [p for p, errs in per_provider.items() if not errs]
        for p, errs in per_provider.items():
            for path, msg in errs:
                if complete and p not in complete:
                    warn(
                        path,
                        msg
                        + "（该服务商暂不可用，发送时会自动跳到下一个；请补齐凭证或从 mail_providers 移除）",
                    )
                else:
                    err(path, msg)

        # 3) 安全
        admin_ids = self.get("security.admin_ids", [])
        if not isinstance(admin_ids, list):
            err("security.admin_ids", "必须为列表")
        for path, low in (
            ("security.daily_limit", 0),
            ("security.user_daily_limit", 0),
            ("security.cooldown_seconds", 0),
            ("security.bind_code_ttl_seconds", 60),
            ("security.bind_code_max_attempts", 1),
        ):
            try:
                val = int(self.get(path, low))
                if val < low:
                    err(path, f"不能小于 {low}")
            except (TypeError, ValueError):
                err(path, "必须为整数")
        try:
            if int(self.get("security.bind_code_max_attempts", 5)) > 10:
                err("security.bind_code_max_attempts", "不能超过 10")
        except (TypeError, ValueError):
            pass

        # 4) 高级
        try:
            timeout = float(self.get("advanced.http_timeout_seconds", 8.0))
            if not (0.5 <= timeout <= 60):
                err("advanced.http_timeout_seconds", "超时需在 0.5~60 秒之间")
        except (TypeError, ValueError):
            err("advanced.http_timeout_seconds", "必须为数字")
        try:
            retry = int(self.get("advanced.retry_count", 2))
            if not (0 <= retry <= 10):
                err("advanced.retry_count", "重试次数需在 0~10 之间")
        except (TypeError, ValueError):
            err("advanced.retry_count", "必须为整数")
        for path, low in (
            ("advanced.circuit_fail_threshold", 1),
            ("advanced.circuit_cooldown_seconds", 0),
            ("advanced.short_link_cache_ttl_seconds", 0),
            ("advanced.dedup_ttl_seconds", 0),
        ):
            try:
                val = int(self.get(path, low))
                if val < low:
                    err(path, f"不能小于 {low}")
            except (TypeError, ValueError):
                err(path, "必须为整数")
        if str(self.get("advanced.log_level", "INFO")).upper() not in (
            "DEBUG",
            "INFO",
            "WARNING",
            "ERROR",
        ):
            err("advanced.log_level", "可选值为 DEBUG/INFO/WARNING/ERROR")

        # 5) 声明式规则
        for spec, msg in self.declarative_rule_errors():
            err("advanced.declarative_rules", msg)
        return issues

    def declarative_specs(self) -> list[dict[str, Any]]:
        """解析声明式规则 JSON（非法时返回空列表）。"""
        raw = self.get("advanced.declarative_rules", "[]")
        if isinstance(raw, list):
            data = raw
        elif isinstance(raw, str):
            text = raw.strip()
            if not text:
                return []
            try:
                data = json.loads(text)
            except Exception:  # noqa: BLE001
                return []
        else:
            return []
        return (
            [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []
        )

    def declarative_rule_errors(self) -> list[tuple[Any, str]]:
        """逐条校验声明式规则，返回 (spec, 错误信息) 列表。"""
        from ..rules.declarative import DeclarativeRule

        raw = self.get("advanced.declarative_rules", "[]")
        if isinstance(raw, list):
            specs = raw
        elif isinstance(raw, str):
            text = raw.strip()
            if not text:
                return []
            try:
                specs = json.loads(text)
            except Exception as exc:  # noqa: BLE001
                return [(None, f"声明式规则 JSON 解析失败: {exc}")]
        else:
            return [(None, "声明式规则需为 JSON 数组")]
        if not isinstance(specs, list):
            return [(None, "声明式规则需为 JSON 数组")]
        errors: list[tuple[Any, str]] = []
        for i, spec in enumerate(specs):
            try:
                DeclarativeRule(spec)
            except Exception as exc:  # noqa: BLE001
                errors.append((spec, f"第 {i + 1} 条无效: {exc}"))
        return errors

    def declarative_valid_specs(self) -> list[dict[str, Any]]:
        from ..rules.declarative import DeclarativeRule

        out: list[dict[str, Any]] = []
        for spec in self.declarative_specs():
            try:
                DeclarativeRule(spec)
                out.append(spec)
            except Exception:  # noqa: BLE001, S112
                continue
        return out

    # ---------- 保存 ----------
    async def save(self) -> None:
        if self._save_cb is not None:
            res = self._save_cb()
            if asyncio.iscoroutine(res):
                await res
            return
        save_async = getattr(self._cfg, "save_config_async", None)
        save_sync = getattr(self._cfg, "save_config", None)
        if callable(save_async):
            await save_async()
        elif callable(save_sync):
            await asyncio.to_thread(save_sync)
