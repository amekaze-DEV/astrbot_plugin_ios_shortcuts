"""短信通道公共实现：模板参数构造 + 变量 URL 合规检查。

背景：阿里云/腾讯云/百度智能云短信均为模板制，且三家都禁止在模板变量中传入链接/URL
（详见《设计说明》§4.2/§4.3）。因此短信通道只承载“固定模板 + 短安全变量”，
渲染前统一检查变量，命中限制时返回明确提示“该模板不允许链接，建议改用邮件通道”。
"""

from __future__ import annotations

from ..core.intent import APP_LABELS, TYPE_LABELS
from .base import Channel, Message, contains_url, truncate


class SmsChannelBase(Channel):
    kind = "sms"
    supports_url = False

    def __init__(
        self,
        cfg: dict,
        common_cfg: dict | None = None,
        *,
        timeout: float = 12.0,
    ) -> None:
        self.cfg = dict(cfg or {})
        self.common = dict(common_cfg or {})
        self.timeout = float(timeout)
        raw_names = str(self.common.get("template_params") or "app,type,name")
        names = [n.strip() for n in raw_names.split(",") if n.strip()]
        self.param_names = names or ["app", "type", "name"]
        try:
            self.name_max_len = int(self.common.get("name_max_len") or 20)
        except (TypeError, ValueError):
            self.name_max_len = 20

    @property
    def sign_name(self) -> str:
        return str(self.common.get("sign_name") or "").strip()

    @property
    def template_id(self) -> str:
        return str(self.common.get("template_id") or "").strip()

    def safe_values(self, content: Message) -> dict[str, str]:
        """构造仅含安全短文本的模板变量池（绝不含 URL）。"""
        intent = content.intent
        app_label = APP_LABELS.get(intent.app if intent else "auto", "地图")
        type_label = TYPE_LABELS.get(intent.type if intent else "loc", "位置")
        raw_name = ""
        if intent is not None:
            raw_name = (intent.name or intent.addr or "").strip()
        dest = truncate(raw_name, self.name_max_len)
        return {"app": app_label, "type": type_label, "name": dest, "dest": dest}

    def build_params(self, content: Message) -> tuple[list[str], list[str]]:
        """按配置的模板变量顺序返回 (变量名列表, 变量值列表)。"""
        values = self.safe_values(content)
        names = list(self.param_names)
        out: list[str] = []
        for name in names:
            if name in ("url", "link"):
                # 用户显式把 url 放进模板变量时也照实填充，后续合规检查会拦截
                out.append(content.url or "")
            else:
                out.append(values.get(name, ""))
        return names, out

    @staticmethod
    def url_violation(values: list[str]) -> str | None:
        """检查模板变量是否违反“变量内不允许链接”的限制。"""
        for value in values:
            if contains_url(value):
                return (
                    "该模板不允许链接：模板变量中检测到 URL/链接，"
                    "三家短信模板均不允许变量内出现链接，建议改用邮件通道"
                )
        return None

    def common_missing(self) -> list[str]:
        missing = []
        if not self.sign_name:
            missing.append("channels.sms_common.sign_name")
        if not self.template_id:
            missing.append("channels.sms_common.template_id")
        return missing
