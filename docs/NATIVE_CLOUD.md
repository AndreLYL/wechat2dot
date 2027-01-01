# 在本人云服务器运行原生桥

适用于本人独占的 Linux 服务器或 NAS。主机上需要 Docker Engine 和 Docker Compose v2，允许出站 HTTPS、WSS 和正常的域名解析。无需打开入站端口。机器应保持联网、禁止休眠并自动校时。目标是让同一个人的一个原生桥持续运行。

原生桥调用已有 DOT 的主对话，使用该对话的房间消息和实时通知，不创建 MCP Events 任务或私人 Tunnel。向 DOT 发送请求无需配置 OpenAI API key。账号的订阅、使用额度和付费工具仍按各自规则执行。微信与 DOT 的对话内容及会话凭据会进入这台主机。主机管理员和可操作 Docker 的人可以读到它们。只在本人信任的环境中使用，不把账号、运行卷或设备码交给第三方。

**接入边界**　主房间接口没有公开的兼容性保证。项目使用非公开接口，平台变动、账号权限和条款都可能影响可用性。OpenAI [使用条款](https://openai.com/policies/terms-of-use/)对自动提取数据和输出等行为有限制。推广前核实适用范围与授权，不向用户承诺官方支持、无限用量或固定延迟。[Dot 连接电脑的说明](https://learn.chatgpt.com/docs/dots/getting-started)区分云端能力与本机应用。依赖本机浏览器、文件、桌面工具、Apple 服务或其他本机插件的任务仍可能要求原设备在线。

## 试用前

1. 在 ChatGPT 打开一次本人 DOT 主对话。确认允许把该对话的输出转到微信，包括从其他设备发起的任务和主动消息。需要仅按微信来信回复时，保留[官方 Tunnel 模式](DOCKER_OFFICIAL.md)。
2. 测试时使用独立微信绑定和独立 DOT。不要用第二个容器扫描正在日常使用的 ClawBot。不同主机、不同 Docker 卷之间不能共享单实例锁。相同 DOT 主对话会互相看到新消息。
3. 从已有服务正式迁移时，先核对待发、未知结果和待办，记录构建版本，停旧服务及自动拉起机制，安全备份原数据。旧版 Tunnel 还应停用对应订阅。新安装建立新起点，不自动继承旧队列。不要在两台机器同时使用同一组可刷新的登录凭据。
4. 主机上使用本地磁盘的私有 Docker 卷，保留 SQLite 锁语义。不要使用 NFS、多人共享目录或公开挂载。确认微信和 OpenAI 服务在部署地受到支持、且能直接连通。遇到登录限制请使用正常授权流程。

## 预构建包

在服务器运行 `uname -m`，从 [v2.0.0a7 发布页](https://github.com/AndreLYL/wechat2dot/releases/tag/v2.0.0a7) 下载对应的 ZIP 和 `SHA256SUMS`。选择与处理器匹配的文件。

| 服务器输出 | 部署包 |
| --- | --- |
| `x86_64` | `WeChat2Dot-2.0.0a7-linux-amd64.zip` |
| `aarch64` 或 `arm64` | `WeChat2Dot-2.0.0a7-linux-arm64.zip` |

把两个文件放入空目录，运行 `sha256sum -c --ignore-missing SHA256SUMS`，确认所选 ZIP 通过校验。解压到单独目录，按包内 `README.md` 加载镜像并登录。两个包均含镜像、固定架构的 Compose 文件和校验清单。镜像可以离线导入，登录和收发需要联网。

## 源码版

原有 [Docker 启动流程](DOCKER.md)继续可用。已有实例请沿用原卷和原项目名，避免意外建立空绑定。首次测试可选用本目录上级的独立 Compose 文件，使用单独的项目卷和状态文件探针。以下命令在仓库根目录执行，Linux ARM64 把第一行改为 arm64。

```sh
export NATIVE_ARCH=amd64
docker build --platform "linux/$NATIVE_ARCH" -t "wechat2dot-native:2.0.0a7-$NATIVE_ARCH" .
docker compose -f compose.native-cloud.yaml run --rm bridge setup --mode native --no-browser --file-credentials
docker compose -f compose.native-cloud.yaml up -d
docker compose -f compose.native-cloud.yaml exec -T bridge /app/.venv/bin/wechat2dot status --json
```

**注意**　使用预构建包时，只用压缩包内的 compose.yaml 与说明。切勿把两套命令混用。第一次配置在本人终端扫码、确认设备码并选择 DOT，勿把二维码、验证码、设备码或授权链接发给其他人。登录和授权范围需本人核对。设备码授权可能超过一个主房间的权限。标准镜像适合文本，额外音频编解码依赖未在本轮验收。

## 验收与维护

- 先在绑定的微信里发 `/status`。初次出现 `waiting_context` 时需本人发消息来开启会话窗口。再发 `/w2d-speed` 测本地回环，最后发「仅回复 云测01」验证真实 DOT 短答。每次换编号，检查手机与主房间恰好各一条。不要用回环代替正式答复测试。
- 当日常电脑关机后再试一次。跨冷启动和连续会话至少各 10 条，按手机实际显示计时。用 `status --recent 30 --json` 核对处理阶段。没有明确引用的问答可能没有关联计时。
- 容器健康检查读最近状态文件，允许单独的 `waiting_context`。它能反映运行状态，不能证明已登录、手机送达或 DOT 一定会回复。关注 `socket`、`online`、`issues`、发件状态与磁盘空间。系统退出可重启，健康检查异常本身不会自动重启容器。Linux 不提供 macOS 微信界面自动保活，长期无来信后可能需要本人重新发消息。
- `uncertain` 请先查手机与 DOT 主对话，不自动重发。更新前停止容器并备份完整私有卷。回退时保持最新队列及兼容数据格式，必要时重新授权，禁止双开。不要执行删除数据卷的命令，勿把卷打包进镜像。排障参考[原生指南](NATIVE.md)。
