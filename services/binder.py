"""用户绑定服务：IM 用户 ID → 手机号 / 邮箱（验证码确认归属，10 分钟有效，最多 5 次尝试）。"""

from __future__ import annotations

import asyncio
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

from ..core.redact import mask_email, mask_phone
from .store import JsonStore

PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")

BIND_CHANNELS = ("phone", "email")


class BindError(Exception):
    """绑定流程错误（提示文本可直接展示给用户）。"""


def normalize_phone(raw: str | None) -> str | None:
    """归一化中国大陆手机号：去空格/横线/+86，校验 11 位。"""
    if not raw:
        return None
    s = re.sub(r"[\s\-()]", "", str(raw))
    if s.startswith("+86"):
        s = s[3:]
    elif s.startswith("86") and len(s) == 13:
        s = s[2:]
    return s if PHONE_RE.fullmatch(s) else None


def normalize_email(raw: str | None) -> str | None:
    if not raw:
        return None
    s = str(raw).strip().lower()
    if len(s) > 254 or not EMAIL_RE.fullmatch(s):
        return None
    return s


def detect_channel(value: str) -> str | None:
    """根据输入自动判断是手机号还是邮箱。"""
    v = (value or "").strip()
    if "@" in v:
        return "email" if normalize_email(v) else None
    if normalize_phone(v):
        return "phone"
    return None


@dataclass
class Contact:
    """投递目标（由绑定关系生成）。"""

    identity: str = ""
    phone: str | None = None
    email: str | None = None
    shortcut_name: str | None = None
    preferred_channel: str | None = None

    def target(self, kind: str) -> str | None:
        if kind == "email":
            return self.email or None
        if kind == "sms":
            return self.phone or None
        if kind == "push":
            return self.identity or "default"
        return None

    def describe(self, kind: str) -> str:
        if kind == "sms":
            return mask_phone(self.phone)
        if kind == "email":
            return mask_email(self.email)
        return self.identity or "Bark 设备"


@dataclass
class Binding:
    identity: str
    phone: str | None = None
    email: str | None = None
    phone_verified: bool = False
    email_verified: bool = False
    shortcut_name: str | None = None
    preferences: dict[str, Any] = field(default_factory=dict)
    created_at: int = 0
    updated_at: int = 0

    @property
    def is_bound(self) -> bool:
        return bool(
            (self.email and self.email_verified) or (self.phone and self.phone_verified)
        )

    def masked_summary(self) -> str:
        parts = []
        if self.email and self.email_verified:
            parts.append(f"邮箱 {mask_email(self.email)}")
        if self.phone and self.phone_verified:
            parts.append(f"手机 {mask_phone(self.phone)}")
        return " / ".join(parts) if parts else "未绑定"

    def to_contact(self) -> Contact:
        return Contact(
            identity=self.identity,
            phone=self.phone if self.phone_verified else None,
            email=self.email if self.email_verified else None,
            shortcut_name=self.shortcut_name,
            preferred_channel=self.preferences.get("channel"),
        )


class Binder:
    """绑定关系管理 + 内存验证码。"""

    def __init__(
        self,
        store: JsonStore,
        *,
        clock=time.time,
        code_ttl: int = 600,
        max_attempts: int = 5,
    ) -> None:
        self._store = store
        self._clock = clock
        self.code_ttl = int(code_ttl)
        self.max_attempts = int(max_attempts)
        self._data: dict[str, Any] = {"version": 1, "users": {}}
        self._loaded = False
        self._codes: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    async def load(self) -> None:
        async with self._lock:
            data = await self._store.load()
            users = data.get("users")
            self._data = {
                "version": 1,
                "users": users if isinstance(users, dict) else {},
            }
            self._loaded = True

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self._data = {"version": 1, "users": {}}
            self._loaded = True

    async def _persist(self) -> None:
        await self._store.save(self._data)

    # ---------- 验证码 ----------
    async def request_code(self, identity: str, channel: str, value: str) -> str:
        """发起绑定：校验目标格式并生成 6 位验证码（由调用方负责发送给该目标）。"""
        if channel not in BIND_CHANNELS:
            raise BindError("绑定类型仅支持手机号(phone)或邮箱(email)")
        if channel == "phone":
            normalized = normalize_phone(value)
            if not normalized:
                raise BindError(
                    "手机号格式不正确，请发送 11 位中国大陆手机号（如 13800001111）"
                )
        else:
            normalized = normalize_email(value)
            if not normalized:
                raise BindError("邮箱格式不正确，请检查后重试（如 name@example.com）")
        code = f"{secrets.randbelow(1000000):06d}"
        self._codes[identity] = {
            "channel": channel,
            "value": normalized,
            "code": code,
            "expires_at": self._clock() + self.code_ttl,
            "attempts": 0,
        }
        return code

    def pending_target(self, identity: str) -> tuple[str, str] | None:
        """返回当前待确认的 (channel, value)，无或已过期返回 None。

        注意：过期记录不在此处删除，留给 confirm_code 返回明确的“验证码已过期”提示。
        """
        rec = self._codes.get(identity)
        if not rec:
            return None
        if self._clock() > rec["expires_at"]:
            return None
        return rec["channel"], rec["value"]

    async def confirm_code(self, identity: str, code: str) -> tuple[str, str]:
        """校验验证码并写入绑定，返回 (channel, value)。"""
        rec = self._codes.get(identity)
        if not rec:
            raise BindError("没有待确认的绑定请求，请先发送 /sc bind <手机号或邮箱>")
        if self._clock() > rec["expires_at"]:
            self._codes.pop(identity, None)
            raise BindError(
                f"验证码已过期（有效期 {self.code_ttl // 60} 分钟），请重新发起绑定"
            )
        if rec["attempts"] >= self.max_attempts:
            self._codes.pop(identity, None)
            raise BindError("验证码尝试次数过多，请重新发起绑定")
        if str(code or "").strip() != rec["code"]:
            rec["attempts"] += 1
            remaining = max(0, self.max_attempts - rec["attempts"])
            if remaining <= 0:
                self._codes.pop(identity, None)
                raise BindError("验证码错误次数过多，请重新发起绑定")
            raise BindError(f"验证码不正确（还可尝试 {remaining} 次）")
        channel = rec["channel"]
        value = rec["value"]
        self._codes.pop(identity, None)
        await self.bind_verified(identity, channel, value)
        return channel, value

    # ---------- 绑定管理 ----------
    async def bind_verified(self, identity: str, channel: str, value: str) -> None:
        """直接写入已验证的绑定（验证码通过后 / 测试用）。"""
        self._ensure_loaded()
        async with self._lock:
            await self._bind_verified_locked(identity, channel, value)

    async def _bind_verified_locked(
        self, identity: str, channel: str, value: str
    ) -> None:
        now = int(self._clock())
        users = self._data.setdefault("users", {})
        user = users.get(identity)
        if not isinstance(user, dict):
            user = {"created_at": now}
            users[identity] = user
        if channel == "phone":
            user["phone"] = normalize_phone(value) or value
            user["phone_verified"] = True
        elif channel == "email":
            user["email"] = normalize_email(value) or value
            user["email_verified"] = True
        else:
            raise BindError("不支持的绑定类型")
        user["updated_at"] = now
        await self._persist()

    async def unbind(self, identity: str, channel: str = "all") -> list[str]:
        """解绑指定通道；返回被移除的通道列表。"""
        self._ensure_loaded()
        removed: list[str] = []
        async with self._lock:
            user = self._data.get("users", {}).get(identity)
            if not isinstance(user, dict):
                return []
            targets = BIND_CHANNELS if channel == "all" else (channel,)
            for ch in targets:
                if ch == "phone" and user.get("phone"):
                    user.pop("phone", None)
                    user["phone_verified"] = False
                    removed.append("phone")
                elif ch == "email" and user.get("email"):
                    user.pop("email", None)
                    user["email_verified"] = False
                    removed.append("email")
            user["updated_at"] = int(self._clock())
            if removed:
                await self._persist()
        return removed

    async def get_binding(self, identity: str) -> Binding | None:
        self._ensure_loaded()
        user = self._data.get("users", {}).get(identity)
        if not isinstance(user, dict):
            return None
        return self._to_binding(identity, user)

    @staticmethod
    def _to_binding(identity: str, user: dict[str, Any]) -> Binding:
        return Binding(
            identity=identity,
            phone=user.get("phone"),
            email=user.get("email"),
            phone_verified=bool(user.get("phone_verified")),
            email_verified=bool(user.get("email_verified")),
            shortcut_name=user.get("shortcut_name"),
            preferences=dict(user.get("preferences") or {}),
            created_at=int(user.get("created_at") or 0),
            updated_at=int(user.get("updated_at") or 0),
        )

    async def set_shortcut_name(self, identity: str, name: str | None) -> None:
        self._ensure_loaded()
        async with self._lock:
            user = self._ensure_user_locked(identity)
            user["shortcut_name"] = (name or "").strip() or None
            user["updated_at"] = int(self._clock())
            await self._persist()

    async def set_preference(self, identity: str, key: str, value: Any) -> None:
        self._ensure_loaded()
        async with self._lock:
            user = self._ensure_user_locked(identity)
            prefs = user.get("preferences")
            if not isinstance(prefs, dict):
                prefs = {}
                user["preferences"] = prefs
            prefs[key] = value
            user["updated_at"] = int(self._clock())
            await self._persist()

    def _ensure_user_locked(self, identity: str) -> dict[str, Any]:
        users = self._data.setdefault("users", {})
        user = users.get(identity)
        if not isinstance(user, dict):
            user = {"created_at": int(self._clock())}
            users[identity] = user
        return user

    def admin_list_users(self) -> list[str]:
        self._ensure_loaded()
        return sorted(self._data.get("users", {}).keys())
