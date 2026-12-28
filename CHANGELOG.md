# 更新日志

## v0.2.0（2026-12-28）

### 新增

- 新增 AI 兜底解析：非高德/百度/腾讯地图的分享或地址文本，由当前对话模型解析并转写为默认导航 App 的路线规划链接。
- 配置新增 `navigation.default_app`（默认 `amap`）与 `navigation.ai_fallback`（默认开启）相关说明。

### 变更

- 默认导航 App 取消“自动”策略：缺省使用高德；高德/百度/腾讯地图分享仍按来源 App 生成对应 Deep Link。
- 管理台状态接口与页面副标题同步显示插件版本号。

### 升级说明

- 升级后默认导航 App 为高德，如需其它默认 App 请在管理台或配置中调整 `navigation.default_app`。
- 依赖未变更：`httpx>=0.27`、`aiosmtplib>=3.0`、`qrcode>=7.4`。
