"""QQ Agent 邮箱（agent.qq.com）插件内 OAuth 设备码授权与令牌管理。

不依赖外挂 agently-cli，插件直接用 httpx 调用（内测）HTTP 接口：

1) 申请设备码：``POST https://auth.agent.qq.com/oauth/device?func=1``
   JSON：``{"app_id", "cli_hostname", "cli_ua", "cli_version"}``
   → ``{"browser_url", "poll_url", "input_code", "expires_in"}``（有效期 600s）
2) 轮询授权：``GET {poll_url}``（服务端长轮询约 25s）
   → ``{"status":"pending"}``，授权成功后
   → ``{"status":"authorized", "access_token", "refresh_token", "expires_in"}``
3) 刷新令牌：``POST https://auth.agent.qq.com/oauth/token``
   form：``client_id=...&grant_type=refresh_token&refresh_token=...``
   → ``{"access_token", "refresh_token", "expires_in", "token_type", "scope"}``
4) 业务 API：``https://api.agent.qq.com``（``Authorization: Bearer <access_token>``）

令牌保存在插件数据目录 ``agent_mail_auth.json``（chmod 600，原子写入），
过期前自动刷新；本模块任何状态/日志输出都不包含 access_token / refresh_token。
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

from ..core.redact import redact_text

AUTH_BASE = "https://auth.agent.qq.com"
API_BASE = "https://api.agent.qq.com"
APP_ID = "cli_002e8cd1e5da3223"
CLI_VERSION = "1.0.19"
CLI_UA = f"agently-cli/{CLI_VERSION} (linux/amd64)"

# 距过期不足该秒数时提前刷新
REFRESH_MARGIN = 60.0
# 轮询状态的长轮询请求超时（服务端约 25s 返回）
POLL_TIMEOUT = 40.0
# 每次轮询返回 pending 后的短暂间隔，避免服务端立即返回时忙等
PENDING_SLEEP = 1.0

_TOKEN_FILE = "agent_mail_auth.json"


class AgentMailAuthError(Exception):
    """Agent 邮箱授权/API 异常（kind 与通道错误分类保持一致）。"""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "auth",
        retryable: bool = False,
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.retryable = retryable
        self.status = status


def _default_hostname() -> str:
    try:
        import socket

        return socket.gethostname() or "astrbot"
    except Exception:  # noqa: BLE001
        return "astrbot"


def _iso(ts: float | None) -> str | None:
    if not ts:
        return None
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(ts)))
    except (ValueError, OSError, TypeError, OverflowError):
        return None


def _json_or_empty(resp: httpx.Response) -> dict[str, Any]:
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _error_detail(resp: httpx.Response) -> str:
    body = _json_or_empty(resp)
    for key in ("errmsg", "message", "error_description", "error"):
        val = body.get(key)
        if isinstance(val, str) and val.strip():
            return redact_text(val.strip())[:160]
        if isinstance(val, dict):
            msg = val.get("message") or val.get("msg")
            if isinstance(msg, str) and msg.strip():
                return redact_text(msg.strip())[:160]
    return redact_text((resp.text or "").strip())[:160] or f"HTTP {resp.status_code}"


class AgentMailAuth:
    """Agent 邮箱 OAuth 设备码授权、令牌持久化与 API 请求封装。"""

    def __init__(
        self,
        store_path: str | Path,
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float = 15.0,
        clock=time.time,
        hostname: str | None = None,
    ) -> None:
        self.store_path = Path(store_path)
        self.timeout = float(timeout)
        self._client = client
        self._owns_client = client is None
        self._clock = clock
        self._hostname = hostname or _default_hostname()

        self._token: dict[str, Any] | None = None
        self._loaded = False
        self._lock = asyncio.Lock()
        self._pending: dict[str, Any] | None = None
        self._poll_task: asyncio.Task | None = None
        self._alias: dict[str, Any] | None = None

    # ---------- 客户端 / 资源 ----------
    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or (
            self._owns_client and getattr(self._client, "is_closed", False)
        ):
            self._client = httpx.AsyncClient(timeout=self.timeout)
            self._owns_client = True
        return self._client

    async def close(self) -> None:
        """插件卸载/重载时取消轮询任务并关闭自建 HTTP 客户端。"""
        task = self._poll_task
        self._poll_task = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self._pending and self._pending.get("status") == "pending":
            # 后台轮询已取消，未完成的授权会话随之失效（重新点击授权即可）
            self._pending = None
        if self._client is not None and self._owns_client:
            try:
                await self._client.aclose()
            except Exception:  # noqa: BLE001, S110
                pass
        self._client = None

    # ---------- 令牌存储 ----------
    def _load_sync(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            raw = self.store_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except FileNotFoundError:
            self._token = None
            return
        except Exception:  # noqa: BLE001 - 损坏文件视为未授权
            self._token = None
            return
        self._token = (
            data if isinstance(data, dict) and data.get("access_token") else None
        )

    def _save_sync(self, data: dict[str, Any]) -> None:
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.store_path.with_name(f".{self.store_path.name}.{os.getpid()}.tmp")
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
        except Exception:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
        os.replace(tmp, self.store_path)
        try:
            os.chmod(self.store_path, 0o600)
        except OSError:  # pragma: no cover - Windows 等平台忽略
            pass

    def _clear_tokens_sync(self) -> None:
        self._token = None
        self._alias = None
        try:
            self.store_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:  # pragma: no cover
            pass

    # ---------- 状态 ----------
    def status(self) -> dict[str, Any]:
        """返回脱敏后的授权状态（绝不包含令牌明文）。"""
        self._load_sync()
        tok = self._token or {}
        pending = self._pending or {}
        return {
            "authorized": bool(tok.get("access_token")),
            "email": tok.get("email"),
            "alias_id": tok.get("alias_id"),
            "expires_at": _iso(tok.get("expires_at")),
            "expires_ts": tok.get("expires_at"),
            "login": {
                "status": str(pending.get("status") or "idle"),
                "browser_url": str(pending.get("browser_url") or ""),
                "input_code": str(pending.get("input_code") or ""),
                "expires_in": int(pending.get("expires_in") or 0),
                "expires_at": _iso(pending.get("expires_at")),
                "error": str(pending.get("error") or ""),
            },
        }

    # ---------- 设备码登录 ----------
    async def start_login(self) -> dict[str, Any]:
        """申请设备码并启动后台轮询；返回授权链接与备用输入码。"""
        pending = self._pending
        if (
            pending
            and pending.get("status") == "pending"
            and float(pending.get("expires_at") or 0) > self._clock()
        ):
            return self._public_pending(pending)

        await self._cancel_poll_task()
        client = self._get_client()
        payload = {
            "app_id": APP_ID,
            "cli_hostname": self._hostname,
            "cli_ua": CLI_UA,
            "cli_version": CLI_VERSION,
        }
        headers = {"Accept": "application/json", "User-Agent": CLI_UA}
        try:
            resp = await client.post(
                f"{AUTH_BASE}/oauth/device?func=1",
                json=payload,
                headers=headers,
                timeout=self.timeout,
            )
        except httpx.TimeoutException as exc:
            raise AgentMailAuthError(
                "申请 Agent 邮箱授权码超时，请稍后重试", kind="network", retryable=True
            ) from exc
        except httpx.HTTPError as exc:
            raise AgentMailAuthError(
                "无法连接 Agent 邮箱授权服务，请检查服务器网络",
                kind="network",
                retryable=True,
            ) from exc
        if resp.status_code != 200:
            raise AgentMailAuthError(
                f"申请 Agent 邮箱授权码失败（HTTP {resp.status_code}）：{_error_detail(resp)}",
                kind="config",
                status=resp.status_code,
            )
        data = _json_or_empty(resp)
        browser_url = str(data.get("browser_url") or "")
        poll_url = str(data.get("poll_url") or "")
        if not browser_url or not poll_url:
            raise AgentMailAuthError("Agent 邮箱授权服务返回数据异常（缺少授权链接）")
        expires_in = int(data.get("expires_in") or 600)
        self._pending = {
            "status": "pending",
            "browser_url": browser_url,
            "poll_url": poll_url,
            "input_code": str(data.get("input_code") or ""),
            "expires_in": expires_in,
            "expires_at": self._clock() + expires_in,
            "error": "",
        }
        self._poll_task = asyncio.create_task(self._poll_loop(poll_url))
        return self._public_pending(self._pending)

    @staticmethod
    def _public_pending(pending: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": pending.get("status"),
            "browser_url": pending.get("browser_url"),
            "input_code": pending.get("input_code"),
            "expires_in": int(pending.get("expires_in") or 0),
            "expires_at": _iso(pending.get("expires_at")),
        }

    async def _cancel_poll_task(self) -> None:
        task = self._poll_task
        self._poll_task = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def wait_login(self) -> None:
        """等待当前后台轮询任务结束（测试/CLI 调试用）。"""
        task = self._poll_task
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)

    async def _poll_loop(self, poll_url: str) -> None:
        """后台轮询授权结果，直到 authorized / expired / 异常。"""
        client = self._get_client()
        headers = {"Accept": "application/json", "User-Agent": CLI_UA}
        try:
            while True:
                pending = self._pending
                if not pending or pending.get("poll_url") != poll_url:
                    return
                if self._clock() >= float(pending.get("expires_at") or 0):
                    pending["status"] = "expired"
                    pending["error"] = "授权已过期，请重新发起授权"
                    return
                try:
                    resp = await client.get(
                        poll_url, headers=headers, timeout=POLL_TIMEOUT
                    )
                except asyncio.CancelledError:
                    raise
                except (httpx.TimeoutException, httpx.HTTPError):
                    await asyncio.sleep(2.0)
                    continue
                if resp.status_code != 200:
                    await asyncio.sleep(2.0)
                    continue
                data = _json_or_empty(resp)
                status = str(data.get("status") or "").lower()
                if status == "pending":
                    await asyncio.sleep(PENDING_SLEEP)
                    continue
                if status == "authorized":
                    try:
                        await self._store_authorized(data)
                    except Exception as exc:  # noqa: BLE001
                        pending["status"] = "error"
                        pending["error"] = (
                            f"保存授权凭据失败：{redact_text(str(exc))[:120]}"
                        )
                        return
                    pending["status"] = "authorized"
                    pending["error"] = ""
                    return
                if status in ("expired", "expired_token"):
                    pending["status"] = "expired"
                    pending["error"] = (
                        str(data.get("errmsg") or "").strip()
                        or "授权已过期，请重新发起授权"
                    )
                    return
                if status in ("denied", "access_denied", "rejected"):
                    pending["status"] = "denied"
                    pending["error"] = (
                        str(data.get("errmsg") or "").strip() or "用户拒绝了授权"
                    )
                    return
                pending["status"] = "error"
                pending["error"] = (
                    str(data.get("errmsg") or "").strip()
                    or f"未知授权状态：{status or '空'}"
                )
                return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 后台任务不得把异常抛给事件循环
            pending = self._pending
            if pending and pending.get("poll_url") == poll_url:
                pending["status"] = "error"
                pending["error"] = f"轮询授权状态异常：{type(exc).__name__}"

    async def _store_authorized(self, data: dict[str, Any]) -> None:
        access_token = str(data.get("access_token") or "")
        refresh_token = str(data.get("refresh_token") or "")
        if not access_token:
            raise AgentMailAuthError("授权响应缺少 access_token")
        now = self._clock()
        expires_in = int(data.get("expires_in") or 3600)
        async with self._lock:
            self._loaded = True
            self._token = {
                "app_id": str(data.get("app_id") or APP_ID),
                "access_token": access_token,
                "refresh_token": refresh_token,
                "granted_at": now,
                "updated_at": now,
                "expires_at": now + expires_in,
            }
            self._alias = None
            self._save_sync(self._token)
        # 授权成功后顺手拉取一次 /v1/me 缓存主别名（失败不影响授权本身）
        try:
            await self.get_primary_alias(force=True)
        except Exception:  # noqa: BLE001, S110
            pass

    # ---------- 令牌刷新 ----------
    async def _refresh_locked(self) -> None:
        tok = self._token or {}
        refresh_token = str(tok.get("refresh_token") or "")
        if not refresh_token:
            self._clear_tokens_sync()
            raise AgentMailAuthError(
                "QQ Agent 邮箱授权已失效，请重新授权：打开管理台「Agent 邮箱」卡片或发送 /sc agent login",
                kind="auth",
            )
        client = self._get_client()
        headers = {"Accept": "application/json", "User-Agent": CLI_UA}
        form = {
            "client_id": APP_ID,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }
        try:
            resp = await client.post(
                f"{AUTH_BASE}/oauth/token",
                data=form,
                headers=headers,
                timeout=self.timeout,
            )
        except httpx.TimeoutException as exc:
            raise AgentMailAuthError(
                "刷新 Agent 邮箱令牌超时，请稍后重试", kind="network", retryable=True
            ) from exc
        except httpx.HTTPError as exc:
            raise AgentMailAuthError(
                "刷新 Agent 邮箱令牌时网络异常，请稍后重试",
                kind="network",
                retryable=True,
            ) from exc

        if resp.status_code != 200:
            body = _json_or_empty(resp)
            err_code = str(
                body.get("error") or body.get("errmsg") or body.get("message") or ""
            ).lower()
            invalid = resp.status_code in (400, 401) and (
                "invalid_grant" in err_code
                or "expired" in err_code
                or "invalid" in err_code
                or "refresh" in err_code
                or not err_code
            )
            if invalid or resp.status_code in (400, 401, 403):
                self._clear_tokens_sync()
                raise AgentMailAuthError(
                    "QQ Agent 邮箱授权已过期或失效，请重新授权：打开管理台「Agent 邮箱」卡片或发送 /sc agent login",
                    kind="auth",
                    status=resp.status_code,
                )
            raise AgentMailAuthError(
                f"刷新 Agent 邮箱令牌失败（HTTP {resp.status_code}）：{_error_detail(resp)}",
                kind="network" if resp.status_code >= 500 else "auth",
                retryable=resp.status_code >= 500,
                status=resp.status_code,
            )

        data = _json_or_empty(resp)
        new_access = str(data.get("access_token") or "")
        if not new_access:
            raise AgentMailAuthError("刷新 Agent 邮箱令牌响应异常（缺少 access_token）")
        now = self._clock()
        expires_in = int(data.get("expires_in") or 3600)
        tok.update(
            {
                "access_token": new_access,
                "refresh_token": str(data.get("refresh_token") or refresh_token),
                "granted_at": now,
                "updated_at": now,
                "expires_at": now + expires_in,
            }
        )
        self._token = tok
        self._save_sync(tok)

    async def ensure_access_token(self, *, force_refresh: bool = False) -> str:
        """返回有效 access_token；临近过期或 force_refresh 时自动刷新。"""
        async with self._lock:
            self._load_sync()
            tok = self._token
            if not tok or not tok.get("access_token"):
                raise AgentMailAuthError(
                    "QQ Agent 邮箱尚未授权：请在管理台「Agent 邮箱」卡片扫码授权，或发送 /sc agent login",
                    kind="auth",
                )
            if (
                force_refresh
                or self._clock() >= float(tok.get("expires_at") or 0) - REFRESH_MARGIN
            ):
                await self._refresh_locked()
                tok = self._token or tok
            return str(tok["access_token"])

    # ---------- API 请求 ----------
    async def api_request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        """带 Bearer 令牌访问 api.agent.qq.com；遇 401 自动刷新令牌并重试一次。"""
        url = f"{API_BASE}{path}" if path.startswith("/") else f"{API_BASE}/{path}"
        token = await self.ensure_access_token()
        client = self._get_client()
        req_timeout = float(timeout or self.timeout)
        for attempt in (0, 1):
            headers = {
                "Authorization": f"Bearer {token}",
                "User-Agent": CLI_UA,
                "Accept": "application/json",
            }
            try:
                resp = await client.request(
                    method.upper(),
                    url,
                    json=json_body,
                    headers=headers,
                    timeout=req_timeout,
                )
            except httpx.TimeoutException as exc:
                raise AgentMailAuthError(
                    "Agent 邮箱 API 请求超时", kind="network", retryable=True
                ) from exc
            except httpx.HTTPError as exc:
                raise AgentMailAuthError(
                    f"Agent 邮箱网络异常：{type(exc).__name__}",
                    kind="network",
                    retryable=True,
                ) from exc
            if resp.status_code == 401 and attempt == 0:
                token = await self.ensure_access_token(force_refresh=True)
                continue
            return resp
        return resp

    async def get_primary_alias(self, *, force: bool = False) -> dict[str, Any]:
        """获取并缓存主发信别名 {alias_id, email, name}。"""
        self._load_sync()
        if not force:
            if self._alias:
                return dict(self._alias)
            tok = self._token or {}
            if tok.get("alias_id") and tok.get("email"):
                self._alias = {
                    "alias_id": str(tok["alias_id"]),
                    "email": str(tok["email"]),
                    "name": str(tok.get("alias_name") or ""),
                }
                return dict(self._alias)
        resp = await self.api_request("GET", "/v1/me")
        if resp.status_code != 200:
            raise AgentMailAuthError(
                f"获取 Agent 邮箱账号信息失败（HTTP {resp.status_code}）：{_error_detail(resp)}",
                kind="auth" if resp.status_code in (401, 403) else "network",
                retryable=resp.status_code >= 500,
                status=resp.status_code,
            )
        body = _json_or_empty(resp)
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        aliases = data.get("aliases") if isinstance(data.get("aliases"), list) else []
        pick = next(
            (
                a
                for a in aliases
                if isinstance(a, dict) and a.get("is_primary") and a.get("alias_id")
            ),
            None,
        ) or next(
            (a for a in aliases if isinstance(a, dict) and a.get("alias_id")), None
        )
        if not pick:
            raise AgentMailAuthError("Agent 邮箱账号未返回可用发信别名", kind="config")
        alias = {
            "alias_id": str(pick["alias_id"]),
            "email": str(pick.get("email") or ""),
            "name": str(pick.get("name") or ""),
        }
        self._alias = alias
        if self._token is not None:
            async with self._lock:
                if self._token is not None:
                    self._token.update(
                        {
                            "alias_id": alias["alias_id"],
                            "email": alias["email"],
                            "alias_name": alias["name"],
                        }
                    )
                    self._save_sync(self._token)
        return dict(alias)

    # ---------- 解除授权 ----------
    async def logout(self) -> None:
        """解除本地授权：取消待完成的轮询并删除令牌文件。"""
        await self._cancel_poll_task()
        async with self._lock:
            self._loaded = True
            self._pending = None
            self._clear_tokens_sync()


# ---------- 二维码（管理台展示授权链接用；qrcode 缺失时回退为纯链接） ----------
def make_qr_svg(text: str) -> str | None:
    """把文本生成二维码 SVG 字符串；依赖缺失或失败返回 None（页面仍展示链接）。"""
    if not text:
        return None
    try:
        import qrcode
        import qrcode.image.svg
    except Exception:  # noqa: BLE001
        return None
    try:
        img = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, border=2)
        raw = img.to_string()
        return raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
    except Exception:  # noqa: BLE001
        return None


# ---------- 默认数据目录与进程级单例（插件与通道共用同一令牌文件） ----------
def default_data_dir() -> Path:
    """与插件一致的插件数据目录解析规则。"""
    env = os.environ.get("IOS_SHORTCUTS_DATA_DIR")
    if env:
        path = Path(env)
        path.mkdir(parents=True, exist_ok=True)
        return path
    try:
        from astrbot.core.star.star_tools import StarTools

        path = Path(StarTools.get_data_dir("astrbot_plugin_ios_shortcuts"))
        path.mkdir(parents=True, exist_ok=True)
        return path
    except Exception:  # noqa: BLE001
        path = Path(tempfile.gettempdir()) / "astrbot_plugin_ios_shortcuts"
        path.mkdir(parents=True, exist_ok=True)
        return path


_AUTHS: dict[str, AgentMailAuth] = {}


def get_agent_mail_auth(data_dir: str | Path | None = None) -> AgentMailAuth:
    """按数据目录返回共享的 AgentMailAuth 实例（插件、通道、管理台共用）。"""
    base = Path(data_dir) if data_dir is not None else default_data_dir()
    try:
        key = str(base.resolve())
    except OSError:  # pragma: no cover
        key = str(base)
    auth = _AUTHS.get(key)
    if auth is None:
        auth = AgentMailAuth(base / _TOKEN_FILE)
        _AUTHS[key] = auth
    return auth


def reset_agent_mail_auth_instances() -> None:
    """清空单例表（测试用）。"""
    _AUTHS.clear()
