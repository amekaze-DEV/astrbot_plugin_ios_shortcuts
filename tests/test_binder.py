"""用户绑定与持久化测试（P4）：验证码有效期 10 分钟、最多 5 次尝试、落盘与损坏自愈。"""

from __future__ import annotations

import json

import pytest
from astrbot_plugin_ios_shortcuts.core.redact import mask_email, mask_phone
from astrbot_plugin_ios_shortcuts.services.binder import (
    Binder,
    BindError,
    Contact,
    detect_channel,
    normalize_email,
    normalize_phone,
)
from astrbot_plugin_ios_shortcuts.services.store import JsonStore


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_normalize_phone_email_and_detect():
    assert normalize_phone("13800001111") == "13800001111"
    assert normalize_phone("+86 138-0000-1111") == "13800001111"
    assert normalize_phone("8613800001111") == "13800001111"
    assert normalize_phone("12345") is None
    assert normalize_phone("23800001111") is None
    assert normalize_email("  Alice@Example.COM ") == "alice@example.com"
    assert normalize_email("bad@@example.com") is None
    assert normalize_email("") is None
    assert detect_channel("name@example.com") == "email"
    assert detect_channel("13800001111") == "phone"
    assert detect_channel("hello") is None


@pytest.mark.asyncio
async def test_bind_email_with_code_flow(tmp_path):
    store = JsonStore(tmp_path / "bindings.json")
    clock = FakeClock()
    binder = Binder(store, clock=clock, code_ttl=600, max_attempts=5)
    await binder.load()
    identity = "plat:user-1"
    assert await binder.get_binding(identity) is None

    code = await binder.request_code(identity, "email", "Me@Example.com")
    assert len(code) == 6 and code.isdigit()
    assert binder.pending_target(identity) == ("email", "me@example.com")

    # 错误验证码：计数并提示剩余次数
    with pytest.raises(BindError) as exc:
        await binder.confirm_code(identity, "000000" if code != "000000" else "111111")
    assert "还可尝试 4 次" in str(exc.value)
    with pytest.raises(BindError) as exc2:
        await binder.confirm_code(identity, "999999" if code != "999999" else "888888")
    assert "还可尝试 3 次" in str(exc2.value)

    channel, value = await binder.confirm_code(identity, code)
    assert (channel, value) == ("email", "me@example.com")
    assert binder.pending_target(identity) is None  # 验证码已被消费

    binding = await binder.get_binding(identity)
    assert binding is not None and binding.is_bound
    assert binding.email == "me@example.com" and binding.email_verified
    assert binding.phone is None and not binding.phone_verified
    assert binding.masked_summary() == f"邮箱 {mask_email('me@example.com')}"
    # 脱敏摘要不含明文
    assert "me@example.com" not in binding.masked_summary()

    # 数据已落盘：新实例重新加载后仍存在
    raw = json.loads((tmp_path / "bindings.json").read_text(encoding="utf-8"))
    assert raw["users"][identity]["email"] == "me@example.com"
    binder2 = Binder(JsonStore(tmp_path / "bindings.json"), clock=clock)
    await binder2.load()
    again = await binder2.get_binding(identity)
    assert (
        again is not None and again.email == "me@example.com" and again.email_verified
    )


@pytest.mark.asyncio
async def test_bind_code_expires_after_10_minutes(tmp_path):
    clock = FakeClock()
    binder = Binder(
        JsonStore(tmp_path / "b.json"), clock=clock, code_ttl=600, max_attempts=5
    )
    await binder.load()
    code = await binder.request_code("u", "email", "a@b.com")
    clock.advance(601)
    assert binder.pending_target("u") is None
    with pytest.raises(BindError) as exc:
        await binder.confirm_code("u", code)
    assert "过期" in str(exc.value)
    assert await binder.get_binding("u") is None


@pytest.mark.asyncio
async def test_bind_code_max_5_attempts_then_reject(tmp_path):
    clock = FakeClock()
    binder = Binder(
        JsonStore(tmp_path / "b.json"), clock=clock, code_ttl=600, max_attempts=5
    )
    await binder.load()
    real = await binder.request_code("u", "phone", "13800001111")
    wrong = "000000" if real != "000000" else "111111"
    for i in range(4):
        with pytest.raises(BindError) as exc:
            await binder.confirm_code("u", wrong)
        assert f"还可尝试 {4 - i} 次" in str(exc.value)
    # 第 5 次错误：达到上限，记录被清除
    with pytest.raises(BindError) as exc5:
        await binder.confirm_code("u", wrong)
    assert "次数过多" in str(exc5.value)
    assert binder.pending_target("u") is None
    # 即使之后输入正确验证码也已失效，必须重新发起绑定
    with pytest.raises(BindError) as exc6:
        await binder.confirm_code("u", real)
    assert "没有待确认" in str(exc6.value)


@pytest.mark.asyncio
async def test_request_code_validation_and_unbind(tmp_path):
    binder = Binder(JsonStore(tmp_path / "b.json"))
    await binder.load()
    with pytest.raises(BindError):
        await binder.request_code("u", "email", "not-an-email")
    with pytest.raises(BindError):
        await binder.request_code("u", "phone", "12345")
    with pytest.raises(BindError):
        await binder.request_code("u", "fax", "x")

    code_e = await binder.request_code("u", "email", "a@b.com")
    await binder.confirm_code("u", code_e)
    code_p = await binder.request_code("u", "phone", "13800001111")
    await binder.confirm_code("u", code_p)

    binding = await binder.get_binding("u")
    assert binding.email == "a@b.com" and binding.phone == "13800001111"
    assert binding.is_bound
    contact = binding.to_contact()
    assert isinstance(contact, Contact)
    assert (
        contact.target("email") == "a@b.com" and contact.target("sms") == "13800001111"
    )
    assert "13800001111" not in binding.masked_summary()
    assert mask_phone("13800001111") in binding.masked_summary()

    removed = await binder.unbind("u", "email")
    assert removed == ["email"]
    binding2 = await binder.get_binding("u")
    assert binding2.email is None and not binding2.email_verified
    assert binding2.phone == "13800001111"
    assert binding2.to_contact().target("email") is None
    assert (await binder.unbind("u", "all")) == ["phone"]
    assert not (await binder.get_binding("u")).is_bound
    assert await binder.unbind("nobody", "all") == []


@pytest.mark.asyncio
async def test_preferences_shortcut_name_and_persistence(tmp_path):
    binder = Binder(JsonStore(tmp_path / "b.json"))
    await binder.load()
    await binder.set_shortcut_name("u", "回家导航")
    await binder.set_preference("u", "channel", "email")
    binding = await binder.get_binding("u")
    assert binding.shortcut_name == "回家导航"
    assert binding.preferences == {"channel": "email"}
    assert binding.to_contact().shortcut_name == "回家导航"
    assert await binder.set_shortcut_name("u", "  ") is None
    assert (await binder.get_binding("u")).shortcut_name is None


@pytest.mark.asyncio
async def test_store_corrupt_file_backs_up_and_resets(tmp_path):
    path = tmp_path / "bindings.json"
    path.write_text("{not valid json", encoding="utf-8")
    store = JsonStore(path)
    data = await store.load()
    assert data == {}
    backups = list(tmp_path.glob("bindings.json.corrupt.*"))
    assert len(backups) == 1
    # 可以正常保存与再加载
    await store.save({"users": {"u": {"email": "a@b.com"}}})
    assert await store.load() == {"users": {"u": {"email": "a@b.com"}}}
    # 原子替换不残留临时文件
    assert not list(tmp_path.glob("*.tmp"))
