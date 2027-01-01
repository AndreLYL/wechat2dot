# Changelog

## 2.0.0a7

### 云端部署与可靠性

- 修复 POSIX 多连接并行运行时，额外的数据库文件描述符释放 SQLite 进程锁的问题。验证跨进程状态查询、持久化与重开。
- 修正严格权限下构建的 Linux 镜像无法以普通用户读取应用代码的问题。新增独立的[云端原生 Compose 部署方案](docs/NATIVE_CLOUD.md)，保留旧安装的卷名和入口。

### 原生同步

- 原生模式收到已验证的 DOT 新消息事件时优先读取最近 4 条，必须同时确认目标与上次同步位置。未命中时回退至常规分页。只允许中断当前实时首屏 GET，保留认证刷新、发件和历史对账。
- `status --json` 的 `room_scan_stats.priority` 显示上次优先读取的命中状态和耗时。
- 原生同步按本机收信时间和已校正的服务器时间判定回复窗口，避免时钟偏差带来的额外合并等待。新增可选的 `instant_first_push`，默认关闭。
- 新消息优先读取，后台补查历史。独立文字可绕过尚未发出的慢附件下载，保留同一消息的发送顺序、微信限流和未知结果人工核对。

### 发送确认与主动推送

- 收到有效微信消息 ID 后记录接口受理。空回执或仅有 `ret=0` 的消息等待回声核对，结果未知时禁止自动重发。手机实际收件时间需另行观察。
- 原生模式默认不设本地主动推送条数上限。可用 `push_budget` 设置最近 24 小时的额度，仍保留微信 `ret=-2` 暂停保护。新增输入提示、回复耗时统计和可选的正文图片转发。

### Tunnel 与测速

- 私人 Tunnel 模式提前唤醒事件和发送队列，对未完成工作和附件查询建索引。两种模式都可复用同身份、同端点的短 HTTPS 连接。
- 首次交互安装区分两种模式。两种模式均可发送 `/w2d-speed` 测回环。原生模式新增 `status --recent 30 --json`，Tunnel 新增 `--config ./runtime/bridge.json latency --summary --limit 30`，均可核对在线版本及阶段耗时。

## 2.0.0a4

- 原生桥支持可选的积压归档。设置 `backlog_policy = "archive"` 后，微信发送窗口恢复时优先发送新回复，旧内容可在 DOT 主对话查看。默认仍按顺序补发。修复暂停期间积压摘要挡住 `/status` 回执的问题（#20）。
- 原生桥确认微信请求尚未写出时，首次临时网络故障约 1 秒后重试。微信收信与回复可复用已验证的 Google DNS 解析结果，按 DNS 有效期缓存，最长 60 秒。
- 更新中英文使用说明和 AI Native 交流群邀请二维码（12 月 18 日前有效）。

## 2.0.0a3

- 缩短连接正常但漏掉实时事件时的房间补查间隔，保留实时通知及失败退避路径（#12、#15）。
- 支持同一会话消息引用及选中摘录，完善主动通知引用处理，引用命令不进入控制路径（#12、#15）。
- 改进微信回复排版、网页链接及 Codex 会话地址的保留和长消息分段（#12、#13、#14）。
- 修复纯附件和图片组中断的转发问题。回复结束后追加的附件会在连续两次读取确认内容稳定后转发。普通入站文件上限可配置（#12、#15、#17、#19）。
- 支持缺少可选通知表的旧版数据库迁移；加强二进制签名密钥扫描（#11、#9）。
- 增加 AI Native 社区统一入口，更新邀请二维码（#16、#18）。

本版仍为预发布。离线测试、接口受理及真人可见的消息须分别记录；不将已有真人记录扩大为本版的完整真人验收。

## 2.0.0a2

- 微信来信使用稳定的 UUID 作为房间请求标识。在真实主房间验证时，首版的 68 字符标识被接口拒绝。升级保留已尝试消息的原始标识用于对账。
- DNS、建立连接或获取登录凭据阶段失败时，保留来信并退避重试；可能已发送的请求继续核对。状态记录最近一次房间 POST 的 HTTP 状态。

## 2.0.0a1（本地预发布候选）

- 绑定一个已有 DOT 主房间，按成员识别助手消息，并把本人微信来信以本人身份送回该房间。
- 提供持久队列、消息对账、附件、任务状态、显式审批及上下文恢复。Mac 可选通过微信客户端发送保活消息。
- 新增原生安装、服务、迁移和通知专用 MCP 入口。0.2 的官方接入方式保留。见[原生运行指南](docs/NATIVE.md)。


## Unreleased

## 0.2.0a2 — 2026-10-31

- Replaced the overview-only README with a complete first-run guide: prerequisites, credentials, QR binding, private plugin setup, callback verification, event subscription and visible WeChat acceptance.
- Added copyable managed-runtime setup, Windows Task Scheduler settings, Linux systemd and macOS LaunchAgent examples, and maintenance/recovery instructions.
- Updated the current validation status: one Windows deployment has passed text, image, CSV and WeChat-transcription-to-text checks. Raw-audio understanding, generated voice replies and live Linux/macOS validation remain unverified.
- Includes the previously merged transient network recovery, waiting notice, runtime guard and hidden Windows console fixes. These changes were absent from 0.2.0a1 and are included in this release.

## 0.2.0a1

- Native Windows, Linux and macOS runtime with a shared OS boundary.
- Windows owner-only ACLs and handle checks; native process locks across platforms.
- Real engine demo on every platform; native stdio/EOF, login-state, media/backup and configuration tests.
- Product-focused documentation and optional Docker deployment.
- At this release, live WeChat / dot validation was still pending.

## 0.1.0a1

- Introduced iLink messaging, durable queues, media and MCP Events.
- Added wechat2dot onboarding CLI, hidden runtime-key entry, QR login, explicit callback approval and offline diagnostics.
- Added clearly labelled protocol preview and production-engine offline demo.
- Added container deployment, cross-platform onboarding checks and Linux engine CI.
- At this release, live validation of this project's deployment was still pending.
