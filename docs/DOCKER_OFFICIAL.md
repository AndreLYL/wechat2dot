# 0.2 官方模式的 Docker 部署

Windows、Linux、macOS 都可以原生运行，见 [接入指南](CONNECT_DOT.md)。需要隔离部署时可选择 Docker Engine / Docker Desktop 的 Linux 容器。项目不自动安装 Docker，不开放宿主机端口。

## 离线演示

```sh
docker build -t wechat2dot:local .
docker run --rm --network none wechat2dot:local demo
```

容器演示执行生产核心，但微信 / DOT 边界使用合成数据。`real_dot_connected:false` 是预期结果。镜像不带 Node、FFmpeg 或 SILK；可选转码缺失时音频回退为文件。

## 真实接入

先完成 [接入指南第 0 步](CONNECT_DOT.md) 的账号权限核对。从 [官方 Releases](https://github.com/openai/tunnel-client/releases/latest) 下载**适合容器架构的 Linux** tunnel-client，核对官方校验信息，放到仓库下 `tunnel/tunnel-client`。不要使用 Windows 的 .exe。Linux / macOS 宿主机需赋予该文件执行权限；Windows 若容器内不具备执行权限，则需要在 Linux 文件系统 / WSL 存放二进制后重新挂载。

以下命令在仓库目录执行，`YOUR_TUNNEL_ID` 必须替换为控制台返回值：

```sh
docker compose -f compose.official.yaml build
docker compose -f compose.official.yaml run --rm --entrypoint /app/.venv/bin/wechat2dot gateway init --directory /data --tunnel-id YOUR_TUNNEL_ID --tunnel-client /tunnel/tunnel-client
docker compose -f compose.official.yaml run --rm --entrypoint /app/.venv/bin/wechat2dot gateway save-key --directory /data
docker compose -f compose.official.yaml run --rm --entrypoint /app/.venv/bin/wechat2dot gateway doctor
docker compose -f compose.official.yaml run --rm --entrypoint /app/.venv/bin/wechat2dot gateway login
docker compose -f compose.official.yaml up -d
```

命名卷 `runtime` 保存 Linux 的 0700 / 0600 状态，不直接把 Windows 目录当作私人状态目录。镜像和 Compose 均以 UID 10001 运行。`save-key` 使用交互终端隐藏输入；不要通过环境变量或参数传 key。

此时收信仍暂停。在现有 DOT 连接私人插件、尝试订阅并核验回调主机后：

```sh
docker compose -f compose.official.yaml stop
docker compose -f compose.official.yaml run --rm --entrypoint /app/.venv/bin/wechat2dot gateway allow-callback VERIFIED_HOSTNAME
docker compose -f compose.official.yaml up -d
```

在原 DOT 重新订阅并确认有效，然后启用收信：

```sh
docker compose -f compose.official.yaml stop
docker compose -f compose.official.yaml run --rm --entrypoint /app/.venv/bin/wechat2dot gateway resume --confirm-single-consumer
docker compose -f compose.official.yaml up -d
```

继续做 [真人验收](VALIDATION.md)。只有微信端实际出现回复才算闭环。不要同时启动另一个消费者。

## 云主机测速与调优

已有部署升级时，先保留配置和命名卷，确认使用原来的 Compose 项目名与同一卷。停止旧消费者，再从新版源码重建并启动单个 gateway。

```sh
docker compose -f compose.official.yaml build gateway
docker compose -f compose.official.yaml stop gateway
docker compose -f compose.official.yaml up -d gateway
docker compose -f compose.official.yaml ps
docker compose -f compose.official.yaml exec -T gateway /app/.venv/bin/wechat2dot --config /data/bridge.json status
```

在原 DOT 调用一次 `get_weixin_status`，检查 `running_build`、`enabled` 和 `events.active_subscriptions`。保留原订阅，有效订阅为 0 时才排查恢复。随后按[官方模式测速指南](CONNECT_DOT.md#latency)在本人微信分别发 `/w2d-speed` 与普通短问题。汇总可在运行中的容器内查看。

```sh
docker compose -f compose.official.yaml exec -T gateway /app/.venv/bin/wechat2dot --config /data/bridge.json latency --summary --limit 30
docker stats --no-stream "$(docker compose -f compose.official.yaml ps -q gateway)"
```

- 桥接与 Tunnel 使用同一台常驻主机，避免按请求唤醒的冷启动。状态放在低延迟的本机持久卷，观察 CPU、内存、磁盘 I/O 和时钟同步。首次启动会为已有数据建索引，单独记录首次与稳定运行的耗时。
- 比较节点时用相同短问题和相同时段，逐台切换，分别看微信回执和回调耗时。先排查不必要的跨区代理和 DNS 超时。保留精确回调白名单、证书验证、单消费者和发送节流。
- 同一次运行中，`get_weixin_status.weixin_http` 的 `send_reused / send_requests` 反映发送接口连接复用。计数包含收到 HTTP 拒绝响应的请求，连接超时不计入，重启后重置。对端关闭连接、闲置超时或身份变化都会降低复用率。
- 如果主要时间花在回调已确认到读取工具被调用之间，优先核对原 DOT 的订阅、审批和工具调用顺序。增加 gateway 副本会引入重复消费风险。

## 停止

在 DOT 取消订阅，然后：

```sh
docker compose -f compose.official.yaml stop
docker compose -f compose.official.yaml run --rm --entrypoint /app/.venv/bin/wechat2dot gateway pause
```

`docker compose -f compose.official.yaml down` 保留命名卷；不要随意使用 `down -v`，它会删除凭据、消息和去重状态。首次 alpha 的 CI 验证镜像构建与离线演示，不代表某台机器的 Docker/Tunnel/微信真实链路已接通。
