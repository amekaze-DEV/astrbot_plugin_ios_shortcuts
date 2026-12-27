"""pytest 公共夹具：把插件父目录加入 sys.path，提供配置/事件/假通道等工具。"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from astrbot_plugin_ios_shortcuts.channels.base import Channel, Message, SendResult
from astrbot_plugin_ios_shortcuts.core.intent import Coord, Intent
from astrbot_plugin_ios_shortcuts.services.config_manager import ConfigManager


def make_config(**overrides: Any) -> dict[str, Any]:
    """返回一份可通过校验的完整配置（deep copy 后按点路径覆盖）。"""
    cfg: dict[str, Any] = {
        "shortcut": {
            "name": "地图直达",
            "default_app": "auto",
            "default_mode": "car",
            "include_raw": True,
            "max_raw_chars": 256,
        },
        "channels": {
            "enabled": ["email"],
            "mail_provider": "aliyun",
            "sms_provider": "none",
            "smtp": {
                "host": "",
                "port": 465,
                "username": "",
                "password": "",
                "from_addr": "",
                "from_name": "地图直达",
                "security": "ssl",
            },
            "mail_aliyun": {
                "access_key_id": "LTAI-test-id",
                "access_key_secret": "super-secret-value",
                "account_name": "noreply@example.com",
                "address_type": 1,
                "from_alias": "地图直达",
                "reply_to_address": True,
                "region": "cn-hangzhou",
                "endpoint": "dm.aliyuncs.com",
            },
            "mail_tencent": {
                "secret_id": "AKID-test",
                "secret_key": "tencent-secret-value",
                "region": "ap-guangzhou",
                "from_email_address": "noreply@example.com",
                "template_id": "",
            },
            "sms_common": {
                "sign_name": "",
                "template_id": "",
                "template_params": "app,type,name",
                "name_max_len": 20,
            },
            "sms_aliyun": {
                "access_key_id": "",
                "access_key_secret": "",
                "region": "cn-hangzhou",
                "endpoint": "dysmsapi.aliyuncs.com",
            },
            "sms_tencent": {
                "secret_id": "",
                "secret_key": "",
                "sdk_app_id": "",
                "region": "ap-guangzhou",
            },
            "sms_baidu": {
                "access_key_id": "",
                "secret_access_key": "",
                "signature_id": "",
                "endpoint": "https://smsv3.bj.baidubce.com",
            },
            "bark": {
                "server_url": "https://api.day.app",
                "key": "",
                "group": "地图直达",
            },
        },
        "security": {
            "admin_ids": ["admin-1"],
            "daily_limit": 200,
            "user_daily_limit": 30,
            "cooldown_seconds": 10,
            "per_minute_limit": 5,
            "auto_trigger": True,
            "group_enabled": False,
            "group_require_at": True,
            "bind_code_ttl_seconds": 600,
            "bind_code_max_attempts": 5,
        },
        "advanced": {
            "http_timeout_seconds": 8.0,
            "retry_count": 2,
            "circuit_fail_threshold": 5,
            "circuit_cooldown_seconds": 120,
            "short_link_cache_ttl_seconds": 3600,
            "dedup_ttl_seconds": 300,
            "log_level": "INFO",
            "disabled_rules": [],
            "declarative_rules": "[]",
        },
    }
    for path, value in overrides.items():
        _set_dotted(cfg, path, value)
    return cfg


def _set_dotted(data: dict[str, Any], path: str, value: Any) -> None:
    parts = path.split("__")
    cur = data
    for p in parts[:-1]:
        cur = cur.setdefault(p, {})
    cur[parts[-1]] = value


@pytest.fixture
def config_dict() -> dict[str, Any]:
    return make_config()


@pytest.fixture
def cfg_mgr(config_dict) -> ConfigManager:
    return ConfigManager(config_dict)


class FakeChannel(Channel):
    """脚本化通道：按顺序返回预设结果/抛预设异常，并记录调用。"""

    def __init__(
        self,
        name="fake",
        provider="fake_provider",
        kind="email",
        script=None,
        supports_url=True,
    ):
        self.name = name
        self.provider = provider
        self.kind = kind
        self.supports_url = supports_url
        self.script: list[Any] = list(script or [])
        self.calls: list[tuple[str, Message]] = []
        self.closed = False

    async def send(self, to: str, content: Message) -> SendResult:
        self.calls.append((to, content))
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, BaseException):
                raise item
            if callable(item):
                res = item(to, content)
                if isinstance(res, SendResult):
                    return res
            return item
        return SendResult(
            ok=True, provider_msg_id=f"msg-{len(self.calls)}", latency_ms=1
        )

    async def close(self) -> None:
        self.closed = True


class FakeEvent:
    """最小化 AstrMessageEvent 替身（覆盖插件用到的接口）。"""

    def __init__(
        self,
        text: str = "",
        *,
        platform_id: str = "testplat",
        sender_id: str = "user-1",
        private: bool = True,
        admin: bool = False,
        raw: str | None = None,
        mentioned: bool = True,
    ):
        self._text = text
        self._platform = platform_id
        self._sender = sender_id
        self._private = private
        self._admin = admin
        self._mentioned = mentioned
        self.message_str = text
        self.message_obj = type(
            "MsgObj", (), {"message_str": raw if raw is not None else text}
        )()
        self.stopped = False
        self.results: list[str] = []

    def get_platform_id(self):
        return self._platform

    def get_sender_id(self):
        return self._sender

    def get_message_str(self):
        return self._message_str

    @property
    def message_str(self):
        return self._message_str

    @message_str.setter
    def message_str(self, value):
        self._message_str = value

    def is_private_chat(self):
        return self._private

    def is_admin(self):
        return self._admin

    @property
    def is_at_or_wake_command(self):
        return self._mentioned

    def plain_result(self, text: str):
        return text

    def stop_event(self):
        self.stopped = True

    def unified_msg_origin(self):
        return f"{self._platform}:private:{self._sender}"


def sample_intent(intent_type: str = "nav") -> Intent:
    return Intent(
        type=intent_type,
        app="amap",
        name="西湖风景名胜区",
        addr="浙江省杭州市西湖区龙井路1号",
        to=Coord(30.247, 120.149, "gcj02"),
        from_=Coord(30.27, 120.16, "gcj02") if intent_type == "route" else None,
        mode="car",
        raw="高德地图 导航 西湖",
    )


async def collect(agen) -> list[str]:
    """收集异步生成器/普通可迭代的 yield 文本。"""
    out: list[str] = []
    if hasattr(agen, "__aiter__"):
        async for item in agen:
            out.append(str(item))
    else:
        for item in agen or []:
            out.append(str(item))
    return out
