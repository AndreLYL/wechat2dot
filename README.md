# wechat2dot

**在微信里接着聊你的 ChatGPT DOT 主对话。** 在微信给 ClawBot 发消息，回到 ChatGPT 就能看到这条消息。在手机或电脑上向同一个 DOT 提问，回复也会送到微信。云端任务写入主对话的提醒同样会转发。

[English](docs/README_EN.md) · [原生运行与排错](docs/NATIVE.md) · [Docker](docs/DOCKER.md) · [AI Native 交流群二维码与有效期](docs/COMMUNITY.md) · [反馈问题](https://github.com/AndreLYL/wechat2dot/issues)

## 安装前

准备一台能持续在线的电脑或服务器、可绑定 ClawBot 的本人微信，以及在 ChatGPT 中打开过的 DOT 主对话。原生模式从绑定时开始同步，只同步选定的主对话，不导入历史消息。

| 你想做什么 | 接入方式 |
| --- | --- |
| 在微信和 ChatGPT 之间继续同一段对话 | 按下文安装 2.0 原生模式，NAS 或服务器也可用 [Docker](docs/DOCKER.md) |
| 只按微信消息 ID 回复来信 | 使用 [0.2 官方模式](docs/GETTING_STARTED.md)，需要 MCP Events 和私人 Tunnel |
| 从 0.2 切换到原生模式 | 先按[迁移指南](docs/NATIVE.md#从-02-迁移)停用旧服务并保留数据 |

**同一个微信绑定只能运行一个收信服务。** 原生模式使用非公开的 ChatGPT 接口，接口或使用条款可能变化。设备码登录授予的权限超出所选主对话的范围。桌面端默认将凭据保存在系统钥匙串，待发消息和附件保存在本机私有目录。Docker 使用私有卷。

**没有常开电脑时**，两种模式都可在服务器运行。需要继续同一段对话可以用[原生云端 Docker 包](docs/NATIVE_CLOUD.md)，直接同步已有 DOT 主对话，无需配置模型 API 密钥。已有 MCP Events 订阅时，按[私人 Tunnel 部署](docs/DOCKER_OFFICIAL.md)保留原模式。选择服务器本身不会启用 Tunnel。

首次交互安装会让你选择接入方式。也可以使用 `wechat2dot setup --mode native` 或 `wechat2dot setup --mode official`，后者显示接入步骤并保留原绑定。测速时先单独发 `/w2d-speed`，再发普通短问题，分别核对[原生模式](docs/NATIVE.md#latency)或[Tunnel](docs/CONNECT_DOT.md#latency)的耗时。

## 安装原生模式

下面的命令会在需要时安装 uv，从 GitHub Releases 下载 [2.0.0a7 预发布版](https://github.com/AndreLYL/wechat2dot/releases/tag/v2.0.0a7)，然后启动配置向导。

**macOS / Linux**

```sh
curl -fsSL https://raw.githubusercontent.com/AndreLYL/wechat2dot/main/install.sh | sh
```

**Windows PowerShell**

```powershell
$installer = Join-Path $env:TEMP 'wechat2dot-install.ps1'
Invoke-WebRequest 'https://raw.githubusercontent.com/AndreLYL/wechat2dot/main/install.ps1' -OutFile $installer
& $installer
```

如果已经克隆仓库，在仓库根目录运行 `sh ./install.sh` 或 `.\install.ps1` 会安装本地源码。已有 uv 时也可以直接运行 `uv run --frozen wechat2dot setup`。主干可能包含预发布包中尚未提供的功能。

## 绑定并验证收发

1. **绑定微信。** 用本人微信扫描向导在终端或浏览器中显示的专属二维码，在手机上确认。加入交流群与绑定无关，请勿分享登录二维码。
2. **选择 DOT。** 按向导打开 ChatGPT，登录目标账号并输入设备码。如果登录被拒，检查 ChatGPT 安全设置是否允许设备码登录。有多个 DOT 时，选择要同步的那个。
3. **检查连接。** 在刚绑定的微信机器人会话中发送 `/status`，确认手机收到状态回复。
4. **从 DOT 发到微信。** 在 ChatGPT 的 DOT 主对话中输入「请只回复：桥接验收-37」，确认微信只收到一次 `桥接验收-37`。
5. **从微信发回 DOT。** 在微信里发一句「我在微信里收到了」，回到同一个主对话，确认能看到自己发的这句话。

## 日常使用

- **消息与附件** 支持从微信发送文字、图片、文件和微信提供的语音转写。微信传入的附件默认上限为 20 MiB。
- **回复排版** 短文本直接发送，列表、窄表格和代码块保留结构。宽表格按行展开并标明字段名，长文尽量在段落或列表项之间拆分。在 iPhone 微信中已验证宽表展开和代码复制时的换行、缩进与符号保留。
- **任务与审批** 任务卡片显示开始和结束。需要审批时，请按卡片上的命令明确回复。
- **微信命令** 发送 `/help` 查看命令，`/pause` 暂停同步，`/resume` 恢复同步。

## 微信没收到消息怎么办？

先在运行服务的电脑上执行 `wechat2dot status`。

| 现象 | 下一步 |
| --- | --- |
| 显示 `waiting_context` | 在绑定的微信会话发送 `/ping` 刷新窗口。它本身没有文字回执，需要确认状态时再发 `/status`。 |
| 显示 `uncertain` | 先到接收端核对消息。桥接会保留待核对记录，不会自动重发。 |
| 主对话有新回复，微信仍没收到 | 运行 `wechat2dot status --json` 查看收发队列。用 `wechat2dot doctor --live` 检查网络和房间读取，详见[排错指南](docs/NATIVE.md#排错)。 |

窗口恢复后，默认先发摘要，再按顺序补发保留期内的积压。想优先收到新消息，可以在原生 `config.toml` 中设置 `backlog_policy = "archive"` 并重启服务。旧回复和附件仍可在 DOT 主对话查看。[积压处理设置](docs/NATIVE.md#微信恢复后的积压处理)

macOS 自动保活需要辅助功能权限。它仅在微信已运行、电脑空闲且屏幕解锁时向已绑定的机器人发送 `/ping`。可通过 `wechat2dot setup --no-auto-ping` 关闭。

## 社区与许可

欢迎加入 [AI Native 交流群](docs/COMMUNITY.md)，交流部署、排错和 MCP 集成经验。可复现的 Bug 和功能建议请提交到 [GitHub Issues](https://github.com/AndreLYL/wechat2dot/issues)。

本项目采用 [MIT 许可证](LICENSE)。微信协议、原生房间协议和可选编解码器的来源见[第三方声明](NOTICE.txt)。
