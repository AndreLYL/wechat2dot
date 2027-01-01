# 原生桥运行指南

## 接入与核对

`wechat2dot setup` 会绑定本人的微信和一个已有的 DOT 主房间，在本机记录起点，安装用户服务，最后等待微信发来的 `/status` 及其发送回执。在手机上看到这条回复才算完成收件验收。同一主对话里的云端任务和各设备发起的对话共用房间消息 ID。只在其他房间出现的内容不在此绑定范围内。

安装脚本使用 uv；开发者可从本地目录运行 `uv run --frozen wechat2dot setup`。桌面使用系统凭据库；Linux 无钥匙串的服务器可显式选择 `setup --file-credentials --no-browser`。Docker 默认用私有卷。在 macOS 可用 `--bot-chat '会话的精确名称'` 指明 ClawBot 的会话标题，或者用 `--no-auto-ping` 关闭辅助功能操作。Mac 保活助手的编译需要 Xcode Command Line Tools。无法确认目标会话、存在未发草稿或屏幕锁定时会跳过。

向导的 `--no-service` 适用于前台试运行，随后执行 `wechat2dot run`，另开终端看 `wechat2dot status`。后台安装使用 launchd、systemd 用户服务或 Windows 登录计划任务。原生进程读取同一份 `config.toml`，状态保存在 `state/bridge.sqlite3`，运行期间每隔几秒更新 `status.json`。Mac 默认数据目录是 `~/Library/Application Support/wechat2dot`。可通过 `wechat2dot --home "/私有目录" setup` 指定另一位置；之后每条管理命令也要指定该位置。备份整个目录时使用私有存储，系统钥匙串内的凭据需另外保留或重新登录。

DOT 实时连接在线时，漏掉房间事件会在下一轮房间补查发现，空闲补查间隔为 15 秒。回复还要经过正文稳定性确认和微信发送，可在手机上核对实际收件时间。

微信引用能匹配到同一绑定会话的原消息时，会同步为 DOT 原生引用。选中的摘录会随回复一起发送。找不到原消息时，桥接会尽量附上短摘录或附件名。

微信传往 DOT 的附件默认最多 20 MiB。可在 `config.toml` 将 `inbound_file_mib` 设置为 1 至 64。普通文件可用更高上限，图片、视频和语音仍受 20 MiB 或更低配置值限制。微信和 DOT 服务也可能有自己的上限。回滚到不支持此选项的版本前，先从 `config.toml` 去掉显式设置的 `inbound_file_mib`。

<a id="latency"></a>

## 发送确认、耗时和推送额度（开发版）

首次交互安装可选择原生模式或查看私人 Tunnel 指引。脚本部署可显式指定 `setup --mode native`。已有安装和无交互模式不增加提问。私人 Tunnel 的服务器部署和测速分别见 [Docker](DOCKER_OFFICIAL.md) 和[分段耗时](CONNECT_DOT.md#latency)。

在本人微信单独发 `/w2d-speed` 测微信与桥接回环。等收到回复，再发「只回复 测试37」，从手机发送计到手机显示正文。每轮换一个标记，逐条记录失败与超时。不要把回环、输入状态、进度通知或服务端受理时间当成完整答案到达时间。

```sh
wechat2dot status --recent 30 --json
```

- `running_build` 显示在线进程版本和代码指纹。核对 `socket`、`room_scan_stats`、`outbox_block` 与 `connection_stats`。发件连接复用率看 `send_reused / send_requests`，长轮询独立。重启后连接计数重置。
- `recent` 只含脱敏阶段信息，按收、发方向分别统计最近 1–200 条，单位为秒。来信看收信到提交及 POST 耗时，回信看事件到观察、完成到冻结、排队、接口往返与分段受理。按时间相邻不能确认问答关系，只有 DOT 给出唯一明确引用才记录 `linked_received_to_first_accept`。旧记录、缺失的阶段和逆序时间差显示为 null。
- `reply_window` 与 `push` 是发送时的窗口分类。老版本缺少分类时标为 `unknown`。窗口同时校验本机收到的时间和按服务器偏差换算的原消息时间。历史对账让出实时读取机会，未完成的前序回复、同一消息的分段顺序和全局限流继续生效。


发送后拿到有效的微信消息 ID，桥接才会记录接口受理。HTTP 200 的空包体以及只有 `ret=0` 的回执会进入待核对。原生服务在 120 秒内从轮询匹配到机器人回声时会更新该条记录。超过期限只记一次 `no_echo`，结果不明的消息在重启后也不会自动重发。手机收件时间需要另行观察。

在手机发 `/debug` 可切换回复末尾的耗时说明，并查看此前“完成 → 首段受理”的 p50 和 p95。电脑运行 `wechat2dot status --latency` 可查看每一段的耗时和样本数，加 `--json` 可供程序读取。“完成”采用服务首次读到非生成状态的本机时间；空回执靠回声确认时，受理时间采用首次确认时刻。文字发送 RTT 单独统计到 HTTP 响应的时间。服务状态退出码为 0（正常）、1（降级或有投递待核对）、2（离线、暂停或需重新登录等中断状态）。

| 原生配置项 | 默认值 | 行为 |
| --- | --- | --- |
| `typing` | `true` | 有有效上下文时，收到本人消息即异步取票并点亮输入状态，连续失败 3 次后暂停提示 10 分钟。 |
| `reply_window_seconds` | `600` | 此期限内产生于最近本人来信之后的回复走回复路径。 |
| `instant_first_push` | `false` | 可选设为 `true`。本机不限额度、无其他待发正文且最近 5 秒无推送时，新近完成的独立单段文字推送可先发。可能增加突发时的微信调用次数。旧内容、时钟不明、重试和有额度限制时保留合并等待。回退至旧版前移除此项。 |
| `push_budget` | 省略，本地不限条数 | 微信对主动推送返回 `ret=-2` 时暂停，等本人再次来信。可显式设为正整数，限制最近 24 小时的推送次数，最后一次发汇总。设为 0 可暂停主动推送。附件计一次，短推送最多合并等待 3 秒。 |
| `channel_version` | `2.4.10/wechat2dot-<版本>` | 如需回退协议身份，可设置为字符串 `"0.1.0"`。 |
| `stream_blocks` | `false` | 预留开关。此版本按完整回复发送，提前分段开发取决于 P4 的真机数据。 |

微信或 DOT 登录失效时服务记录告警，持续故障每小时最多提醒一次。网络轮询连续失败 10 分钟才告警，已告警的故障恢复时会记录恢复并排队通知。回滚到旧版前，先移除旧版无法识别的新配置项。

## 回复排版和媒体（开发版）

原生桥对普通回复和审批卡采用相同的分块排版。中文斜体去掉标记，公式用行内代码或代码块显示。Markdown 图片保留链接，图片标题显示一次。来自 DOT 的图片和视频附件分别走微信原生图片和视频接口。

如需在微信中直接收到正文所链接的图片，可在私有 `config.toml` 中设置 `inline_images = true` 并重启服务。每条回复最多补发 4 张不同的 HTTPS 图片。桥接直接访问图片服务器，每一跳都重新解析并检查公网地址，单张上限 10 MiB，含重定向的总时限 15 秒。下载失败会留下 `inline_image_unavailable` 事件，正文仍然可以阅读。

## 交互探针（开发版）

在本版本源码目录使用相同的 Python 环境执行 `python scripts/probe_interaction.py`，可以添加 `--home "/私有目录"`。默认只读现有服务的数据库，输出 JSON 汇总。探针和原生服务共用已有观测，微信收件仍由原生服务独占。

| 探针 | 核对方法 |
| --- | --- |
| P1 回声 | 比较 `both_ids`、`client_id_only`、`message_id_only` 和 `matched`。前几项统计最近 24 小时轮询中观察到的回声字段，`matched` 统计命中发送记录的条数。 |
| P2 协议身份 | `default_channel`、`legacy_channel`、`custom_channel` 标明本次服务启动使用的身份。发一条普通来信和一条回复，比较前后 `inbound`、`accepted`、`uncertain` 的增量，在手机查看排版。 |
| P3 正在输入 | 从手机向机器人发消息，在手机记录“正在输入”出现的耗时；对照前后 `typing_on_ok`、`typing_failed`、`typing_rate_limited` 计数。 |
| P4 正文增长 | `growing_prefix` 统计 REST 冻结前两次读取之间，非空正文保持前缀并且变长的次数。`growing_while_streaming` 进一步要求后一次读取带生成中状态。服务只在内存保留最多 64 个候选的长度和摘要。 |
| P5 响应心跳 | 在一次用户提问和一次单独的 DOT 主动回复前后各读一次。记录 `count` 变化、`fields` 和 `interval_seconds`。没有其他同时生成的回复时，增量才有助于判断主动回复的行为。 |
| P6 时钟与更新 | `updated_minus_created_seconds` 给出消息修改间隔分布。`clock_offset_seconds` 是最近最多 10 个 DOT HTTP 日期样本相对本机的中位偏移。 |

要实际发一条固定的格式测试消息，先在手机发 `/ping` 并等队列清空，再运行 `python scripts/probe_interaction.py --send`。探针通过已有发件队列发送，在排队后最多 15 秒内开始一次尝试。默认最多等 125 秒来收集回声，也可以用 `--wait` 指定 1–130 秒。`send.http_receipt` 是接口返回有效消息 ID 的次数，`send.matched` 是匹配回声次数。手机可见性、排版、视频播放以及“正在输入”仍需在对应设备上单独核对。

返回码 0 表示读取成功，或测试消息已有接口回执或匹配回声。2 表示私有数据库不可用、权限或版本不匹配，3 表示新版服务未在线，4 表示暂停、冷却或近期回复窗口不可用，5 表示已有任务或消息在排队，6 表示在等待期限内未确认受理。

## 微信恢复后的积压处理

默认会先发摘要，再按顺序补发保留期内的积压。希望把恢复后的微信发送机会留给新回复时，在原生桥的私有 `config.toml` 中设置 `backlog_policy = "archive"`，然后运行 `wechat2dot service stop` 和 `wechat2dot service start` 使设置生效。

当桥接已检测到微信发送窗口关闭，收到新的有效来信后，积压的普通 DOT 回复及附件会归档，微信直接接收新回复。旧内容可在 DOT 主对话中查看。`wechat2dot status` 和微信的 `/status` 显示累计归档的分段数，一条长回复或一组附件可能占多个分段。已发送的分段保留原回执，发送结果不明的分段仍列在待核对中。微信限流时，新回复也要等冷却结束。

移除该配置或设为 `"replay"` 后重启，后续窗口恢复时会按默认规则补发。已归档的内容继续留在 DOT。回滚至 a3 或更早版本前，请先移除 `backlog_policy` 配置项。

## 排错

| 现象 | 怎么确认或恢复 |
| --- | --- |
| 主对话里有回复，微信里没有 | 运行 `wechat2dot status --json`，核对 `last_dot_read`、`last_weixin_poll`、`outbox` 及历史。用 `wechat2dot doctor --live` 检查域名解析及对已绑定房间的一次实际读取。 |
| `waiting_context` | 在本人微信发一句话或 `/ping`。窗口默认约 24 小时，平台可能提前拒绝。默认补发最近 7 天内的积压。 |
| 微信限流 | 桥接尊重发送冷却。`ret=-2` 同时结合最近来信年龄诊断，年龄超过 1 小时会等待新上下文。JSON 中 `last_send` 可核对业务码和年龄。 |
| DOT 要求重新登录 | 运行 `wechat2dot login`，使用原账号。 |
| 微信登录失效 | 执行 `wechat2dot service stop`、`wechat2dot login --weixin`、`wechat2dot service start`，再从已绑定会话发送 `/status`。扫码身份须与原绑定一致。 |
| `dot_protocol_changed` | 查看 `status --json`，保留队列，升级到适配接口的版本后重启。微信本地 `/status` 仍可用。 |
| `uncertain` | 先到接收端核对。发往 DOT 的来信还会通过原 request ID 在房间中查证。无法确认时保留待核对记录，避免重复发送。长消息中结果不明的分段会单独列入 JSON 的 `pending_review`，后续确定未发的段继续发送。 |
| 多个本地进程抢同一账号 | 检查旧 guard、Tunnel 和其他主机上使用同一绑定的服务；完成交接后只运行一个收信进程。 |

`/pause` 和 `/resume` 暂停或恢复对话同步。`/help` 查看微信可用命令。只有原请求明确提供的选项会在审批卡上出现。服务发出的 `/ping` 要收到本人微信回传的新上下文才算成功。

## 从 0.2 迁移

1. 记下原安装的固定版本、服务名、Tunnel 及订阅配置。保留原私有运行目录。选择可中断收信的切换时段。
2. 停止旧微信消费者以及能把它再次拉起的 guard。Mac 旧部署还有 keepawake、message-mirror 和受管 Tunnel；逐个核对实际注册的服务。取消该 DOT 的旧 `weixin.message` 订阅。
3. 运行 `wechat2dot migrate --from ~/.local/share/wechat2dot/runtime`，再运行 `wechat2dot setup`。迁移复制 SQLite 快照、绑定、通知策略和去重记录；旧目录作为回滚起点。新进程持有旧消费者互斥锁。迁移后若旧库继续收发，需重新核对交接点。
4. 手机和 Mac 分别在主对话请求不同的短回复，从微信核对正文各出现一次。再从微信向主对话发一条，在 ChatGPT 核对自己的消息、在微信核对 DOT 的回复。验证云端任务时分别记录任务开始、结束、正文和手机收件。
5. 回滚前先停止 `wechat2dot service stop`，保存新队列及待核对记录，然后恢复旧订阅、旧 Tunnel 和旧服务。旧库的游标停在切换时，回滚时先核对切换区间的收发记录。两个库的运行后状态不会自动合并。

生产安装使用经过验收的固定标签。通过安装管理器安装时，`wechat2dot upgrade` 会在升级前备份数据库；pipx 或 Homebrew 安装分别加 `--manager pipx` 或 `--manager brew`。卸载服务用 `wechat2dot uninstall`，数据继续保留。`--purge` 会删除原生运行数据。

## 可选的通知插件与官方模式

云端任务正文已写进主房间时，原生桥直接同步。需要显式投递的任务可以另外配置私人 Tunnel，把 stdio 命令指向同一个安装的 `wechat2dot --home … notification-stdio`。这个进程只提供发送通知、查询状态和暂停通知三个工具。它负责把请求写入同一数据库，原生服务负责发送。前后 10 分钟内，普通镜像与已受理通知正文完全一致时去重；通知字段和幂等键沿用[通知指南](NOTIFICATIONS.md)。迁移保留原有通知开关。

采用完整旧版 MCP Events 路径时使用 `wechat2dot official --config /绝对路径/bridge.json status` 等命令，部署见[官方模式接入](GETTING_STARTED.md)。原生服务与官方消费者不能同时运行在同一绑定上。

## 分发和真机验收

当前预发布版为 `2.0.0a7`，安装脚本从 GitHub Release 下载。云服务器用户可使用[原生 Docker 部署包](NATIVE_CLOUD.md)。从源码可以构建 wheel、源码包及 Docker 镜像。发布工作流使用已存在的对应标签，构建、测试并分别发布至 PyPI、GHCR、GitHub Release 和 Homebrew tap。PyPI 需要账号配置 trusted publishing 并在仓库变量中开启 `PUBLISH_PYPI=true`。Homebrew 可由发布者将同一份校验过的 formula 推送至 tap，也可配置专用写入凭据。可直接使用安装脚本，或从 [a7 发布页](https://github.com/AndreLYL/wechat2dot/releases/tag/v2.0.0a7) 获取 wheel、源码包和 Homebrew formula。

本地证据见[候选版验收记录](NATIVE_VALIDATION.md)。上线验收还需记录两端可见的实际结果，尤其是 30 小时自动保活、关闭保活 26 小时后的补发、进程在发送期间退出、重启登录、10 分钟断网、首次安装计时，以及 7 天连续运行中每条消息的去向。接口受理与手机实际出现分别记录。
