# wechat2dot

**Continue your primary ChatGPT DOT conversation in WeChat.** Send a message to ClawBot in WeChat and it appears in your DOT room under your account. Replies from that room reach WeChat, including replies to prompts from other devices and scheduled updates posted to the same room.

[中文](../README.md) · [Native operations and troubleshooting](NATIVE.md) · [Docker](DOCKER.md) · [AI Native WeChat group invitation and expiry](COMMUNITY.md) · [GitHub Issues](https://github.com/AndreLYL/wechat2dot/issues)

## Before you install

You need a computer or server that stays online, a personal WeChat account that can bind ClawBot and a DOT room you have already opened in ChatGPT. Native mode syncs new messages in the selected primary room from the time you link it. It skips earlier history.

| Goal | Setup |
| --- | --- |
| Continue the same conversation across WeChat and ChatGPT | Follow the native 2.0 instructions below or use [Docker](DOCKER.md) on a NAS or server. |
| Reply only to incoming WeChat messages by message ID | Use [official mode (0.2)](GETTING_STARTED.md) with MCP Events and a private Tunnel. |
| Switch from 0.2 to native mode | Follow the [migration guide](NATIVE.md#从-02-迁移) to stop the old receiver and preserve its data first. |

**Run only one receiver per WeChat binding.** Native mode uses an undocumented ChatGPT interface. The interface or terms of use may change. Device authorization grants access beyond the selected room. Desktop installations use the system keyring by default and keep queued messages and attachments in a private local directory. Docker uses a private volume.

Both modes can run on a server without a personal computer. Use [native Docker](DOCKER.md) for primary-room sync or [private Tunnel Docker](DOCKER_OFFICIAL.md) for MCP Events. In the local 2.0.0a5 candidate, use `setup --mode native` to bind the primary room or `setup --mode official` to see Tunnel instructions. Send `/w2d-speed` on its own to test WeChat and the bridge, then time a separate DOT question. See [native timing](NATIVE.md#latency) or [Tunnel timing](CONNECT_DOT.md#latency). Public installers below still target a4.

## Install native mode

These commands install uv if needed, download the [2.0.0a4 prerelease](https://github.com/AndreLYL/wechat2dot/releases/tag/v2.0.0a4) from GitHub Releases and start the setup wizard.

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

To install from a local checkout, run `sh ./install.sh` or `.\install.ps1` at the repository root. With uv installed, you can also run `uv run --frozen wechat2dot setup` directly. The main branch may include features that have yet to ship in a release.

## Link your accounts and test both directions

1. **Bind WeChat.** Scan the private QR code shown by the wizard in your terminal or browser and confirm on your phone. Keep this code private. The community invitation is separate and optional.
2. **Select your DOT.** Open ChatGPT as directed, sign in to the account that owns the room and enter the device code. If sign-in fails, check whether device-code login is enabled in ChatGPT security settings. Select the DOT you want to sync.
3. **Check the connection.** Send `/status` to the bound bot in WeChat. Confirm the status reply arrives on your phone.
4. **DOT to WeChat.** In the primary room, ask DOT to reply with only `bridge-test-37`. Check that it appears exactly once in WeChat.
5. **WeChat to DOT.** Send “Received in WeChat” to the bot. Check that your message appears in the same ChatGPT room.

## Everyday use

- **Messages and attachments.** Send text, images, files and WeChat-provided voice transcripts. The default limit for incoming attachments is 20 MiB.
- **Formatting.** Short replies stay intact. Lists, compact tables and code blocks keep their structure. Wide tables become labeled entries, one per row. Long replies split at paragraph or list boundaries where possible. Tests in WeChat for iPhone verified wide tables and copying code with line breaks, indentation and literal symbols intact.
- **Tasks and approvals.** Task cards show when work starts and ends. To approve a request, reply with the command on its card.
- **Controls.** Send `/help` in WeChat to see available commands. Use `/pause` and `/resume` to control syncing.

## Missing a reply?

Run `wechat2dot status` on the computer hosting the bridge.

| Symptom | Next step |
| --- | --- |
| `waiting_context` | Send `/ping` in the bound chat to reopen the delivery window. This command has no text reply. Use `/status` to check the connection. |
| `uncertain` | Check the destination for the message. The bridge keeps a record for review and avoids automatic resends. |
| A reply appears only in ChatGPT | Inspect the queues with `wechat2dot status --json`. Run `wechat2dot doctor --live` to test connectivity and room access. See [troubleshooting](NATIVE.md#排错). |

By default, a summary precedes retained messages when delivery resumes. To prioritize new replies, set `backlog_policy = "archive"` in the native `config.toml` and restart the service. Earlier replies and attachments remain available in DOT. See [backlog settings](NATIVE.md#微信恢复后的积压处理).

The macOS keepalive helper needs Accessibility permission. It sends `/ping` to the bound bot only when WeChat is running and the Mac is idle and unlocked. Disable it with `wechat2dot setup --no-auto-ping`.

## Community and license

Join the [AI Native WeChat group](COMMUNITY.md) to discuss deployments, troubleshooting and MCP integrations. Use [GitHub Issues](https://github.com/AndreLYL/wechat2dot/issues) for reproducible bugs and feature requests.

Released under the [MIT License](../LICENSE). See [third-party notices](../NOTICE.txt) for protocol and codec credits.
