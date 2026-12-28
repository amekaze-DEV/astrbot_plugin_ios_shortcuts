"""配置校验、读写、脱敏与声明式规则校验测试（P2 + 模块化配置重构）。"""

from __future__ import annotations

import json

import pytest
from astrbot_plugin_ios_shortcuts.services.config_manager import (
    ConfigManager,
    flatten_schema,
    load_schema,
)

from tests.conftest import make_config


def test_schema_order_and_key_fields():
    schema = load_schema()
    # 顶层顺序：邮件服务在前，导航模块在后，安全/高级在后
    assert list(schema.keys()) == ["mail", "navigation", "security", "advanced"]

    flat = flatten_schema(schema)
    assert "mail.providers" in flat
    assert flat["mail.providers"]["options"] == ["agently", "smtp"]
    assert "mail.agently.timeout_seconds" in flat
    assert flat["mail.smtp.password"].get("secret") is True
    assert "navigation.name" in flat
    assert flat["navigation.default_app"]["default"] == "amap"
    assert flat["navigation.default_app"]["options"] == ["amap", "baidu", "qqmap"]
    assert "auto" not in flat["navigation.default_app"]["options"]
    assert flat["navigation.ai_fallback"]["type"] == "bool"
    assert flat["navigation.ai_fallback"]["default"] is True
    assert "navigation.default_mode" in flat
    assert "navigation.auto_trigger" in flat
    assert "navigation.disabled_rules" in flat
    assert flat["navigation.declarative_rules"]["type"] == "text"
    assert flat["security.admin_ids"]["type"] == "list"
    assert "advanced.http_timeout_seconds" in flat
    # 已移除：旧渠道配置、阿里云 DirectMail、腾讯云 SES、旧 shortcut/advanced 规则路径
    for removed in (
        "channels.mail_providers",
        "channels.mail_provider",
        "channels.enabled",
        "channels.mail_aliyun.access_key_secret",
        "channels.mail_tencent.template_id",
        "channels.mail_agently.timeout_seconds",
        "channels.smtp.password",
        "shortcut.name",
        "advanced.declarative_rules",
        "advanced.disabled_rules",
        "advanced.dedup_ttl_seconds",
    ):
        assert removed not in flat, f"旧配置路径应已移除: {removed}"
    dumped = json.dumps(schema, ensure_ascii=False).lower()
    assert "aliyun" not in dumped and "tencent" not in dumped
    assert "阿里云" not in dumped and "腾讯云" not in dumped
    # 所有叶子必须有 type
    for path, field in flat.items():
        assert field.get("type"), f"{path} 缺少 type"


def test_valid_default_config_passes(cfg_mgr):
    issues = cfg_mgr.validate()
    assert [i for i in issues if i.level == "error"] == []


def test_smtp_missing_fields_point_to_exact_path():
    cfg = make_config(mail__providers=["smtp"])
    mgr = ConfigManager(cfg)
    errors = [i for i in mgr.validate() if i.level == "error"]
    paths = {i.path for i in errors}
    assert "mail.smtp.host" in paths
    assert "mail.smtp.from_addr" in paths
    # 错误信息里绝不能出现密钥值
    text = "\n".join(str(i) for i in errors)
    assert "super-secret-value" not in text


def test_agently_provider_validation():
    cfg = make_config(mail__providers=["agently"])
    assert [i for i in ConfigManager(cfg).validate() if i.level == "error"] == []
    bad = make_config(
        mail__providers=["agently"],
        mail__agently__timeout_seconds=1,
    )
    errors = [i for i in ConfigManager(bad).validate() if i.level == "error"]
    assert any(i.path == "mail.agently.timeout_seconds" for i in errors)


def test_mail_providers_validation_unknown_and_duplicate():
    cfg = make_config(mail__providers=["smtp", "gmail", "smtp"])
    errors = [i for i in ConfigManager(cfg).validate() if i.level == "error"]
    texts = "\n".join(str(i) for i in errors)
    assert "未知邮件服务商" in texts and "gmail" in texts
    assert "不能重复" in texts
    # 已移除的 aliyun/tencent 不再被识别
    for removed in ("aliyun", "tencent"):
        bad = make_config(mail__providers=[removed])
        errs = [i for i in ConfigManager(bad).validate() if i.level == "error"]
        assert any(i.path == "mail.providers" and removed in i.message for i in errs), (
            removed
        )


def test_mail_providers_multi_with_backup_incomplete_downgrades_to_warning():
    # 首选 agently 配置完整，备用 smtp 未填凭证 → 插件不应被禁用，smtp 仅提示为不可用备用
    cfg = make_config(
        mail__providers=["agently", "smtp"],
        mail__smtp__host="",
    )
    issues = ConfigManager(cfg).validate()
    assert [i for i in issues if i.level == "error"] == []
    warns = [i for i in issues if i.level != "error"]
    assert any(
        i.path == "mail.smtp.host" and "自动跳到下一个" in i.message for i in warns
    )
    # 列表顺序即优先级：mail_providers() 保持顺序
    assert ConfigManager(cfg).mail_providers() == ["agently", "smtp"]
    # 只有一个服务商且不完整 → 仍为错误（禁用态），与旧行为一致
    only_smtp = make_config(mail__providers=["smtp"], mail__smtp__host="")
    assert any(
        i.level == "error" and i.path == "mail.smtp.host"
        for i in ConfigManager(only_smtp).validate()
    )
    # 空列表仅提醒，不禁用
    empty = make_config(mail__providers=[])
    issues = ConfigManager(empty).validate()
    assert [i for i in issues if i.level == "error"] == []
    assert any(i.path == "mail.providers" for i in issues)


def test_legacy_paths_fallback_for_old_config():
    # 旧版配置（channels.* / shortcut.* / security.auto_trigger / advanced.*）仍可读取
    cfg = make_config()
    nav = cfg.pop("navigation")
    cfg["shortcut"] = {
        "name": "旧标签",
        "default_app": "baidu",
        "default_mode": "walk",
    }
    cfg["mail"]["providers"] = ["agently"]
    cfg["channels"] = {
        "mail_providers": cfg["mail"].pop("providers"),
        "smtp": cfg["mail"].pop("smtp"),
        "mail_agently": cfg["mail"].pop("agently"),
    }
    cfg.pop("mail")
    sec = cfg["security"]
    sec["auto_trigger"] = False
    sec["group_enabled"] = nav.pop("group_enabled")
    sec["group_require_at"] = nav.pop("group_require_at")
    cfg["advanced"]["disabled_rules"] = ["amap"]
    cfg["advanced"]["declarative_rules"] = "[]"

    mgr = ConfigManager(cfg)
    assert mgr.get("navigation.name") == "旧标签"
    assert mgr.get("navigation.default_app") == "baidu"
    assert mgr.get("navigation.default_mode") == "walk"
    assert mgr.get("mail.providers") == ["agently"]
    assert mgr.mail_providers() == ["agently"]
    assert mgr.get_bool("navigation.auto_trigger") is False
    assert mgr.get_list("navigation.disabled_rules") == ["amap"]
    assert mgr.declarative_valid_specs() == []
    assert [i for i in mgr.validate() if i.level == "error"] == []

    # 更旧的单值 channels.mail_provider 兼容；none 视为空
    legacy_single = make_config()
    legacy_single.pop("mail")
    legacy_single["channels"] = {"mail_provider": "agently"}
    assert ConfigManager(legacy_single).mail_providers() == ["agently"]
    legacy_none = make_config()
    legacy_none.pop("mail")
    legacy_none["channels"] = {"mail_provider": "none"}
    assert ConfigManager(legacy_none).mail_providers() == []


def test_legacy_config_prunes_removed_keys_and_keeps_compat_paths():
    cfg = make_config()
    cfg.pop("navigation")
    cfg["advanced"]["dedup_ttl_seconds"] = 300
    cfg["security"]["auto_trigger"] = False
    cfg["shortcut"] = {"name": "旧标签"}
    cfg["channels"] = {
        "mail_provider": "agently",
        "enabled": True,
        "mail_aliyun": {"access_key_id": "old-key"},
    }

    mgr = ConfigManager(cfg)
    # 旧版兼容路径仍可读取
    assert mgr.mail_providers() == ["agently"]
    assert mgr.get("navigation.name") == "旧标签"
    assert mgr.get_bool("navigation.auto_trigger") is False
    # 已移除路径在加载时被清理
    assert "dedup_ttl_seconds" not in cfg["advanced"]
    assert "enabled" not in cfg["channels"]
    assert "mail_aliyun" not in cfg["channels"]
    masked = mgr.masked_dict()
    assert "dedup_ttl_seconds" not in masked["advanced"]
    assert "mail_aliyun" not in masked["channels"]
    assert "dedup_ttl_seconds" not in mgr.masked_json()
    assert [i for i in mgr.validate() if i.level == "error"] == []


def test_masked_dict_filters_invalid_keys_added_later():
    cfg = make_config()
    mgr = ConfigManager(cfg)
    mgr.raw["advanced"]["dedup_ttl_seconds"] = 300
    mgr.raw["channels"] = {"enabled": True}
    assert "dedup_ttl_seconds" not in mgr.masked_dict()["advanced"]
    assert "channels" not in mgr.masked_dict()


def test_default_app_amap_and_legacy_auto_normalized():
    # 缺省默认导航 App 为高德；旧的 auto 值读取时统一按高德处理且不报错
    mgr = ConfigManager(make_config())
    assert mgr.get("navigation.default_app") == "amap"
    legacy = ConfigManager(make_config(navigation__default_app="auto"))
    assert legacy.get("navigation.default_app") == "amap"
    assert [i for i in legacy.validate() if i.level == "error"] == []
    with pytest.raises(ValueError):
        legacy.set("navigation.default_app", "auto")
    assert legacy.set("navigation.default_app", "qqmap") == "qqmap"


def test_invalid_options_and_numbers():
    cfg = make_config(
        navigation__default_app="google",
        navigation__default_mode="fly",
        security__daily_limit=-1,
        advanced__http_timeout_seconds=0.1,
        advanced__retry_count=99,
        advanced__log_level="TRACE",
    )
    errors = [i for i in ConfigManager(cfg).validate() if i.level == "error"]
    paths = {i.path for i in errors}
    assert {
        "navigation.default_app",
        "navigation.default_mode",
        "security.daily_limit",
        "advanced.http_timeout_seconds",
        "advanced.retry_count",
        "advanced.log_level",
    } <= paths


def test_removed_config_paths_are_unknown():
    mgr = ConfigManager(make_config())
    for old in (
        "channels.enabled",
        "channels.mail_providers",
        "channels.smtp.host",
        "channels.mail_aliyun.access_key_id",
        "channels.mail_tencent.secret_id",
        "shortcut.name",
        "advanced.declarative_rules",
        "advanced.dedup_ttl_seconds",
    ):
        assert not mgr.is_known_path(old), old
    with pytest.raises(ValueError):
        mgr.set("mail.providers", ["aliyun"])
    with pytest.raises(ValueError):
        mgr.set("mail.providers", ["tencent"])


def test_declarative_rules_validation():
    cfg = make_config()
    mgr = ConfigManager(cfg)
    # 非法 JSON
    mgr.set("navigation.declarative_rules", "not-json")
    errs = mgr.declarative_rule_errors()
    assert errs and "JSON" in errs[0][1]

    # 非法正则
    mgr.set(
        "navigation.declarative_rules", json.dumps([{"name": "bad", "pattern": "(("}])
    )
    assert mgr.declarative_rule_errors()

    # 非法捕获组
    mgr.set(
        "navigation.declarative_rules",
        json.dumps([{"name": "badgroup", "pattern": r"lat=(?P<evil>\d+)"}]),
    )
    errs = mgr.declarative_rule_errors()
    assert errs and "不支持的命名捕获组" in errs[0][1]
    assert any(
        i.path == "navigation.declarative_rules"
        for i in mgr.validate()
        if i.level == "error"
    )

    # 合法规则
    spec = {
        "name": "demo_map",
        "pattern": r"https://m\.demo\.com/p\?lat=(?P<to_lat>-?\d+\.\d+)&lng=(?P<to_lng>-?\d+\.\d+)&n=(?P<name>[^&\s]+)",
        "app": "amap",
        "type": "loc",
        "sys": "gcj02",
    }
    mgr.set("navigation.declarative_rules", json.dumps([spec], ensure_ascii=False))
    assert mgr.declarative_rule_errors() == []
    assert len(mgr.declarative_valid_specs()) == 1
    assert [i for i in mgr.validate() if i.level == "error"] == []


def test_masked_show_hides_secrets_and_contacts():
    cfg = make_config(
        mail__smtp__password="smtp-plain-password",
        security__admin_ids=["13800001111"],
        navigation__name="高德直达",
    )
    mgr = ConfigManager(cfg)
    masked = mgr.masked_json()
    assert "smtp-plain-password" not in masked
    assert '"***"' in masked
    # 手机号等敏感文本脱敏
    assert "13800001111" not in masked
    data = json.loads(masked)
    assert data["mail"]["smtp"]["password"] == "***"
    assert data["navigation"]["name"] == "高德直达"
    # 单项脱敏值
    assert mgr.masked_value("mail.smtp.password") == "***"


def test_set_get_unset_and_coercion():
    mgr = ConfigManager(make_config())
    assert mgr.get("navigation.name") == "地图直达"
    assert mgr.get("not.exist.path", "fallback") == "fallback"

    assert mgr.set("security.daily_limit", "50") == 50
    assert mgr.set("advanced.http_timeout_seconds", "6.5") == 6.5
    assert mgr.set("navigation.auto_trigger", "false") is False
    assert mgr.set("mail.providers", "agently,smtp") == ["agently", "smtp"]
    assert mgr.set("mail.providers", '["smtp"]') == ["smtp"]
    assert mgr.set("mail.agently.timeout_seconds", "30") == 30

    with pytest.raises(ValueError):
        mgr.set("security.daily_limit", "abc")
    with pytest.raises(ValueError):
        mgr.set("mail.providers", "gmail")
    with pytest.raises(ValueError):
        mgr.set("mail.smtp.security", "tls")
    with pytest.raises(ValueError):
        mgr.set("no.such.key", "x")

    # unset 恢复默认值
    mgr.set("navigation.name", "临时名")
    assert mgr.unset("navigation.name") == "地图直达"
    assert mgr.get("navigation.name") == "地图直达"


def test_preview_change_masks_and_does_not_mutate():
    mgr = ConfigManager(make_config(mail__smtp__password="super-secret-value"))
    old, new, converted = mgr.preview_change("mail.smtp.password", "new-secret-123")
    assert old == "***" and new == "***"
    assert converted == "new-secret-123"
    assert mgr.get("mail.smtp.password") == "super-secret-value"
    with pytest.raises(ValueError):
        mgr.preview_change("mail.providers", "unknown")


@pytest.mark.asyncio
async def test_save_uses_callback():
    calls = []

    async def saver():
        calls.append(1)

    mgr = ConfigManager(make_config(), save_cb=saver)
    mgr.set("navigation.name", "回家")
    await mgr.save()
    assert calls == [1]


@pytest.mark.asyncio
async def test_save_prunes_invalid_keys():
    cfg = make_config()
    mgr = ConfigManager(cfg)
    mgr.raw["advanced"]["dedup_ttl_seconds"] = 300
    mgr.raw["channels"] = {"enabled": True}
    await mgr.save()
    assert "dedup_ttl_seconds" not in mgr.raw["advanced"]
    assert "channels" not in mgr.raw
