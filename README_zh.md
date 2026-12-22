# Agent-Android & Phone-Bridge

**面向 AI Agent 的语义化 Android 手机控制框架** —— 融合无障碍控件树短引用（`@e1`/`@e2`...）、SoM（Set-of-Marks）编号红框视觉兜底、原生中文语义输入、MCP Server，以及基于 Go 的免 ADB 无线桥接守护进程（`Phone-Bridge`），支持 **USB ADB ↔ Tailscale SSH 自动故障转移** 与 **本机 TUN 代理冲突自检**。

[English](README.md) | [简体中文](README_zh.md)

---

## 核心特性

1. **极速语义控件树（`@eN` 短引用）**：将 30~50KB 的原始 Android UI XML 压缩为约 30 行（1~2KB）精简树，支持 `--diff` 增量输出，大幅降低 LLM Token 消耗，告别盲目截屏猜像素坐标。
2. **SoM 红框视觉兜底（`som`）**：遇到 Flutter、游戏、WebView 自绘层或无标签纯图标时，自动在截屏上叠加高对比度编号红框（`e1`/`e2`...），便于多模态模型精准指代。
3. **三级中文语义输入（`set-value`）**：按 `ACTION_SET_TEXT` → 系统剪贴板 `KEYCODE_PASTE` → ASCII 回退三级兜底，原生支持中文、Emoji 与特殊符号。
4. **USB 优先 + Tailscale 无线自动故障转移**：插线时直走 USB ADB；拔线或传输中断时自动切换到手机端 `Phone-Bridge`（Tailscale SSH），对上层 MCP 工具调用完全透明。
5. **本机 TUN 代理冲突自检（`net-check`）**：无线调用超时或断连时，自动检测 Clash / Mihomo / Sing-box 等代理软件的虚拟 TUN 网卡是否劫持了 Tailscale `100.64.0.0/10` 路由，并直接给出排查建议。
6. **手机端免 ADB 静态 Go 网关（`phone-bridge/`）**：交叉编译为纯静态 ARM64 单二进制，部署在 Root 设备的 `/data/adb/phone-bridge/`：
   - **无需安装 Termux**，零新增桌面 App 包名。
   - **可关闭“USB 调试 / 无线调试”**：按需在手机本地拉起 `u2.jar`（`127.0.0.1:9008`），空闲休眠省电。
   - **强安全边界**：`iptables` 锁死仅放行 `tailscale0` 网卡入站、仅公钥鉴权、严格命令白名单（禁止任意 root shell）、输入与剪贴板日志自动脱敏、内置 `5x7` 像素字模（零外部字体依赖即可在手机本地绘制 SoM 红框图）。

---

## 整体架构

```text
   AI Agent（Claude / Cursor / Antigravity / 任意 MCP 或 CLI 客户端）
                          │
               MCP (stdio) / CLI (agent-android)
                          │
         ┌────────────────┴────────────────┐
         │    双通道自动路由 (-t auto)       │
         └───────┬─────────────────┬───────┘
                 │                 │
           [USB 在线]        [USB 离线 / 远程]
                 │                 │ (Tailscale SSH :8022, 公钥 + 白名单)
                 ▼                 ▼
        ADB + uiautomator2   Phone-Bridge（Go ARM64 静态守护进程）
                                   │
                             按需本地拉起
                          127.0.0.1:9008 (u2.jar)
```

---

## 快速开始（USB 模式，无需 Root）

### 环境要求
- Python 3.10+
- 已安装 `adb` 并加入 `PATH`（或通过环境变量 `AGENT_ANDROID_ADB` 指定路径）
- Android 手机开启 USB 调试

### 安装

```bash
git clone https://github.com/ziyelan/agent-android.git
cd agent-android
pip install -e .
```

### 常用 CLI 示例

```bash
# 查看在线 USB 设备与已配置的无线设备
agent-android devices

# 查询当前前台应用、Activity、系统语言与亮屏状态
agent-android current

# 获取精简无障碍控件树（-i 仅保留可交互控件）
agent-android snapshot -i

# 点击（支持 @eN 短引用、文本、id:xxx 或像素坐标）
agent-android click @e3
agent-android click "设置"

# 中文语义输入（自动清空并回车）
agent-android set-value "你好世界" -t @e5 --enter

# SoM 编号红框视觉兜底截图
agent-android som -o som.png
```

---

## 接入 MCP 客户端

本项目通过 `stdio` 提供 **15 个标准 MCP 工具**：

| 分类 | 工具列表 |
| :--- | :--- |
| **感知与诊断** | `android_devices`、`android_net_check`、`android_current`、`android_snapshot`、`android_som_screenshot` |
| **界面交互** | `android_click`、`android_set_value`、`android_scroll`、`android_swipe`、`android_press_key` |
| **流程与系统** | `android_wait`、`android_launch`、`android_clipboard`、`android_phone_remote`、`android_shell` |

参考 [`mcp_config.example.json`](mcp_config.example.json) 写入你的 MCP 客户端配置：

```json
{
  "mcpServers": {
    "agent-android": {
      "command": "python",
      "args": ["-m", "agent_android", "mcp"],
      "env": {
        "PYTHONUTF8": "1",
        "AGENT_ANDROID_ADB": "/path/to/adb",
        "AGENT_ANDROID_REMOTE_CONFIG": "/path/to/remote_devices.json"
      }
    }
  }
}
```

---

## 无线免 ADB 模式（`Phone-Bridge`，可选，需 Root）

如果你的手机已 Root（KernelSU / Magisk）并接入了 [Tailscale](https://tailscale.com/) 组网，可部署 `phone-bridge/` 实现全天候无线控制，日常出门可彻底关闭系统 USB/无线调试开关。

### 1. 准备 `u2.jar`
首次通过 USB 执行一次 `python -m uiautomator2 init`，或将官方 `u2.jar` 放到 `/data/adb/phone-bridge/u2.jar`（开机脚本会自动同步到 `/data/local/tmp/u2.jar`）。

> 说明：本仓库**不包含**第三方 `u2.jar` 二进制，请从官方 `openatx/uiautomator2` 获取。

### 2. 交叉编译并一键部署到手机

```bash
# 需要本机已安装 Go，并暂时插线执行首次部署
python scripts/deploy_phone_bridge.py \
  --serial YOUR_DEVICE_SERIAL \
  --pubkey ~/.ssh/id_ed25519.pub
```

也可以手动编译静态 ARM64 二进制：

```bash
cd phone-bridge
make build-arm64
```

### 3. 配置无线设备映射

将 [`remote_devices.example.json`](remote_devices.example.json) 复制为 `remote_devices.json`（已被 `.gitignore` 忽略），填入你自己的 Tailscale IP 与私钥路径：

```json
{
  "devices": [
    {
      "serial": "YOUR_DEVICE_SERIAL",
      "model": "Pixel_Demo",
      "aliases": ["pixel"],
      "host": "100.64.0.10",
      "port": 8022,
      "user": "root",
      "key_file": "~/.ssh/id_ed25519",
      "connect_timeout": 6,
      "default": true
    }
  ]
}
```

### 4. 验证链路与 TUN 冲突自检

```bash
agent-android net-check
agent-android -t remote current
phone-remote health
```

---

## 安全机制与权限边界

- **权限范围披露（重要）**：持有设备 `/data/adb/phone-bridge/authorized_keys` 对应私钥的客户端，不仅具备 **UI 全控能力**，还可通过白名单子命令执行 **Root 权限的只读文件与模块诊断**（`ls`、`stat`、`cat`、`find`、`modules`、`crashlog`）。请按 **Root 凭据同等安全级别** 严格保管授权私钥。
- **敏感路径内置拦截**：`phone-bridge/fsread.go` 已对 `cat`、`stat`、`find` 内置敏感路径防护（含软链接与 `..` 路径遍历解析），默认拒绝读取桥接自身主机私钥（`host_ed25519_key`）、`authorized_keys`、常见 SSH 私钥文件（`id_rsa`/`id_ed25519` 等）以及 `/data/adb/` 和 `.ssh/` 下的密钥/证书文件。
- **仅限 Tailscale 入站**：`phone-bridge.sh` 通过 `iptables` 丢弃除 `tailscale0` 外所有对 TCP `:8022` 的入站流量，并阻断 IPv6 `:8022`。
- **禁止任意远程 Shell**：内置 Go SSH 守护仅支持公钥认证，所有远程命令必须命中 `dispatch.go` 白名单，拒绝 `sh`/`su` 等任意命令。
- **SSH 主机密钥信任模型（TOFU）**：客户端默认使用 `StrictHostKeyChecking=accept-new`。首次连接请在可信 Tailscale 私网内完成，或提前将设备主机公钥指纹写入 `~/.ssh/known_hosts`。
- **日志脱敏与系统边界**：`set-value` 与 `clipboard` 参数在写入 `bridge.log` 前自动脱敏为 `<redacted:Nchars>`；无法绕过系统锁屏（PIN/指纹）或受 `FLAG_SECURE` 保护的页面。

---

## 运行测试

```bash
# 运行故障转移路由与 TUN 冲突诊断单元测试
python -m unittest discover -s tests -p "test_*.py" -v

# 运行 MCP stdio 协议冒烟测试
python tests/mcp_smoke.py

# Go 静态检查与安全单元测试（命令白名单、日志脱敏、敏感路径拦截）
cd phone-bridge && go vet ./... && go test -v ./...
```

---

## 致谢与参考（Acknowledgements）

- 无障碍控件树 `@eN` 短引用交互范式与 `snapshot` → `click` / `set-value` 闭环设计受 [vercel-labs/agent-desktop](https://github.com/vercel-labs/agent-desktop)（Apache-2.0）启发。
- 本机代理 TUN 网卡路由冲突检测采用业界常见的 `hasActiveTunInterface` 诊断模式。
- Android 设备端 UI 抓取依赖 [openatx/uiautomator2](https://github.com/openatx/uiautomator2)，Go 桥接层依赖 `golang.org/x/crypto/ssh`、`modernc.org/sqlite`、`shogo82148/androidbinary`。

## 开源协议

[MIT License](LICENSE)
