"""QQ Agent 邮箱（agently-cli）邮件通道。

通过腾讯 QQ 邮箱团队的 ``agently-cli`` 命令行发信（OAuth 设备码授权，无需域名 / SMTP 授权码）：
先由管理员在服务器上一次性执行 ``agently-cli auth login`` 完成授权，插件随后以子进程调用：

    agently-cli message +send --to <收件人> --subject <主题> \\
        --body-file ./body.html --body-format html --confirmed

凭据由 agently-cli 自行保存在运行用户主目录（~/.agently-cli、~/.local/share/agently-cli），
本通道只解析 CLI 的 JSON 输出信封（成功 data.queued=true；失败 error.type/error.message）。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

from ..core.redact import redact_text
from .base import (
    Channel,
    ChannelError,
    Message,
    SendResult,
    classify_message,
    dig_config,
    elapsed_ms,
    register_channel,
    render_email_html,
)

# agently-cli 约定的退出码 → (error_kind, retryable, 用户提示)
_EXIT_CODE_MAP: dict[int, tuple[str, bool, str]] = {
    1: ("network", True, "agently-cli 服务端异常或网络抖动，请稍后重试"),
    2: ("config", False, "agently-cli 参数不合规，请检查收件地址/主题/正文"),
    3: (
        "auth",
        False,
        "Agent 邮箱授权失效或过期：请在服务器执行 agently-cli auth login 重新授权",
    ),
    4: ("network", True, "agently-cli 本地网络异常，请稍后重试"),
    6: ("unknown", False, "Agent 邮箱拒绝发送（收件人被退订/黑名单/不存在等）"),
    7: ("rate_limit", True, "Agent 邮箱触发限频（每分钟/每小时/每日额度），请稍后重试"),
    8: ("config", False, "agently-cli 提示需要确认令牌（内部错误，请检查 CLI 版本）"),
}

_ERR_TYPE_MAP: dict[str, tuple[str, bool, str]] = {
    "auth": (
        "auth",
        False,
        "Agent 邮箱授权失效或过期：请在服务器执行 agently-cli auth login 重新授权",
    ),
    "expired_token": (
        "auth",
        False,
        "Agent 邮箱授权失效或过期：请在服务器执行 agently-cli auth login 重新授权",
    ),
    "rate_limit": ("rate_limit", True, "Agent 邮箱触发限频，请稍后重试"),
    "rate_limited": ("rate_limit", True, "Agent 邮箱触发限频，请稍后重试"),
    "network": ("network", True, "agently-cli 网络异常，请稍后重试"),
}


class MailAgentlyChannel(Channel):
    name = "mail_agently"
    provider = "agently"
    kind = "email"
    supports_url = True

    def __init__(self, cfg: dict, *, timeout: float = 12.0) -> None:
        self.cfg = dict(cfg or {})
        self.cli_path = (
            str(self.cfg.get("cli_path") or "agently-cli").strip() or "agently-cli"
        )
        try:
            override = float(self.cfg.get("timeout_seconds") or 0)
        except (TypeError, ValueError):
            override = 0.0
        self.timeout = override if override > 0 else float(timeout)

    # ---------- 可执行文件定位 ----------
    def _find_cli(self) -> str | None:
        """定位 agently-cli：显式路径 → PATH → 常见安装位置（~/.local/bin 等）。"""
        path = self.cli_path
        if os.sep in path or (os.altsep and os.altsep in path):
            p = Path(path).expanduser()
            return str(p) if p.is_file() else None
        found = shutil.which(path)
        if found:
            return found
        home = Path.home()
        for candidate in (
            home / ".local" / "bin" / path,
            home / ".local" / "opt" / "agently-cli" / "package" / "bin" / path,
        ):
            if candidate.is_file():
                return str(candidate)
        return None

    async def _run_cli(
        self,
        cli: str,
        args: list[str],
        *,
        timeout: float,
        cwd: str | None = None,
    ) -> tuple[int, str, str]:
        """执行 agently-cli，返回 (退出码, stdout, stderr)；超时抛 TimeoutError。"""
        try:
            proc = await asyncio.create_subprocess_exec(
                cli,
                *args,
                cwd=cwd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise ChannelError(
                f"未找到 agently-cli 可执行文件（{cli}）", kind="config"
            ) from exc
        except OSError as exc:
            raise ChannelError(
                f"无法启动 agently-cli：{redact_text(str(exc))[:120]}", kind="config"
            ) from exc
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            proc.kill()
            try:
                await proc.wait()
            except Exception:  # noqa: BLE001, S110 - 进程可能已退出
                pass
            raise
        return (
            int(proc.returncode or 0),
            out.decode("utf-8", "replace"),
            err.decode("utf-8", "replace"),
        )

    # ---------- 自检 ----------
    async def health_check(self) -> tuple[bool, str]:
        cli = self._find_cli()
        if not cli:
            return False, (
                f"未找到 agently-cli 可执行文件（{self.cli_path}）：请在服务器安装 "
                "@tencent-qqmail/agently-cli 并执行 agently-cli auth login 完成授权"
            )
        try:
            _rc, out, _err = await self._run_cli(
                cli, ["auth", "status"], timeout=min(self.timeout, 8.0)
            )
        except (TimeoutError, ChannelError, OSError) as exc:
            return False, f"agently-cli 自检失败: {redact_text(str(exc))[:120]}"
        try:
            envelope = json.loads((out or "").strip())
        except ValueError:
            return False, "agently-cli auth status 输出无法解析"
        data = envelope.get("data") if isinstance(envelope, dict) else None
        if isinstance(data, dict) and data.get("logged_in"):
            return True, "QQ Agent 邮箱已授权（agently-cli 凭据有效）"
        return (
            False,
            "agently-cli 未授权或凭据已过期：请在服务器执行 agently-cli auth login 重新授权",
        )

    # ---------- 发送 ----------
    def _build_send_args(self, to: str, subject: str) -> list[str]:
        return [
            "message",
            "+send",
            "--to",
            to,
            "--subject",
            subject,
            "--body-file",
            "./body.html",
            "--body-format",
            "html",
            "--confirmed",
        ]

    def _parse_send_result(
        self, rc: int, out: str, err: str, start: float
    ) -> SendResult:
        """把 CLI 的退出码 + JSON 信封映射为统一 SendResult。"""
        latency = elapsed_ms(start)
        try:
            loaded = json.loads((out or "").strip() or "{}")
        except ValueError:
            loaded = None
        envelope = loaded if isinstance(loaded, dict) else None
        data = envelope.get("data") if envelope else None

        if rc == 0 and envelope and envelope.get("ok") is True:
            if isinstance(data, dict) and data.get("confirmation_required"):
                return SendResult(
                    ok=False,
                    error="agently-cli 仍要求二次确认（--confirmed 未生效），请检查 CLI 版本",
                    error_kind="config",
                    retryable=False,
                    latency_ms=latency,
                )
            msg_id = None
            if isinstance(data, dict):
                msg_id = data.get("message_id") or data.get("msg_id") or data.get("id")
            return SendResult(
                ok=True,
                provider_msg_id=str(msg_id) if msg_id else None,
                latency_ms=latency,
            )

        error_obj = envelope.get("error") if envelope else None
        err_type = ""
        err_msg = ""
        if isinstance(error_obj, dict):
            err_type = str(error_obj.get("type") or "")
            err_msg = str(error_obj.get("message") or "")
        detail = redact_text((err_msg or err or out or "未知错误").strip())[:200]

        mapped = _EXIT_CODE_MAP.get(rc) or _ERR_TYPE_MAP.get(err_type.lower())
        if mapped:
            kind, retryable, hint = mapped
        else:
            kind, retryable, hint = classify_message(err_type or str(rc), detail)
        return SendResult(
            ok=False,
            error=f"{hint}（{detail}）",
            error_kind=kind,
            retryable=retryable,
            latency_ms=latency,
            code=err_type or (str(rc) if rc else None),
        )

    async def send(self, to: str, content: Message) -> SendResult:
        start = time.monotonic()
        target = (to or "").strip()
        if not target:
            return SendResult(
                ok=False, error="收件人邮箱为空", error_kind="config", retryable=False
            )
        cli = self._find_cli()
        if not cli:
            return SendResult(
                ok=False,
                error=(
                    "未找到 agently-cli：请在服务器安装 @tencent-qqmail/agently-cli "
                    "并执行 agently-cli auth login 完成授权"
                ),
                error_kind="config",
                retryable=False,
            )
        subject = (content.subject or "[iOS 快捷指令]")[:500]
        html = content.html or render_email_html(content)
        try:
            with tempfile.TemporaryDirectory(prefix="agently_mail_") as tmp:
                Path(tmp, "body.html").write_text(html, encoding="utf-8")
                rc, out, err = await self._run_cli(
                    cli,
                    self._build_send_args(target, subject),
                    timeout=self.timeout,
                    cwd=tmp,
                )
        except TimeoutError:
            return SendResult(
                ok=False,
                error="agently-cli 发送超时",
                error_kind="network",
                retryable=True,
                latency_ms=elapsed_ms(start),
            )
        except ChannelError as exc:
            return SendResult(
                ok=False,
                error=str(exc),
                error_kind=exc.kind or "config",
                retryable=exc.retryable,
                latency_ms=elapsed_ms(start),
            )
        except OSError as exc:
            return SendResult(
                ok=False,
                error=f"agently-cli 调用失败：{redact_text(str(exc))[:120]}",
                error_kind="config",
                retryable=False,
                latency_ms=elapsed_ms(start),
            )
        return self._parse_send_result(rc, out, err, start)

    def describe(self) -> str:
        return "agently_cli(agent mail)"


@register_channel("email", "agently")
def _build_mail_agently(config, *, timeout: float = 12.0):
    return MailAgentlyChannel(
        dig_config(config, "channels", "mail_agently", default={}) or {},
        timeout=timeout,
    )
