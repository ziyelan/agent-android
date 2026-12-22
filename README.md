# Agent-Android & Phone-Bridge

**Semantic Android UI automation for AI Agents** — combining Accessibility Tree short references (`@e1`, `@e2`...), Set-of-Marks (SoM) visual fallback, native CJK semantic input, an MCP server, and a zero-ADB wireless Go SSH bridge (`Phone-Bridge`) with automatic USB ↔ Tailscale failover.

[English](README.md) | [简体中文](README_zh.md)

---

## Why Agent-Android?

Most mobile agent frameworks rely heavily on taking raw screenshots and guessing pixel coordinates (`tap x y`), which is slow, token-expensive, fragile across resolutions, and breaks on CJK text input.

**Agent-Android** flips the workflow into a fast, token-efficient **semantic loop**:

1. **Compact Accessibility Tree (`@eN` refs)**: Compresses a 30–50 KB Android UI XML hierarchy into ~30 concise lines (~1–2 KB) with stable short refs (`@e1`, `@e2`...) and incremental `--diff` output.
2. **SoM Visual Fallback (`som`)**: When encountering custom-drawn views, Flutter/WebView canvases, or unlabeled icons, automatically renders high-contrast numbered bounding boxes (`e1`, `e2`...) so multimodal LLMs can pick exact targets without coordinate guessing.
3. **Native CJK & Symbol Input (`set-value`)**: 3-tier semantic input (`ACTION_SET_TEXT` → Clipboard `KEYCODE_PASTE` → ASCII fallback), avoiding the classic `adb shell input text` Unicode failure.
4. **Dual-Transport Auto-Failover (`USB ADB` ↔ `Tailscale SSH`)**: Uses USB ADB when plugged in and seamlessly fails over to `Phone-Bridge` over Tailscale SSH when unplugged or when USB drops mid-session.
5. **TUN Proxy Conflict Self-Diagnosis (`net-check`)**: Detects when local Clash / Mihomo / Sing-box TUN adapters hijack Tailscale's `100.64.0.0/10` CGNAT routing and provides concrete remediation hints.
6. **Zero-ADB On-Device Go Bridge (`phone-bridge/`)**: A single static ARM64 Go binary running under `/data/adb/phone-bridge` on rooted devices (KernelSU / Magisk):
   - No Termux installation required (zero extra app package name).
   - Launches `u2.jar` locally on demand (`127.0.0.1:9008`) — **USB Debugging and Wireless Debugging can stay completely OFF**.
   - Built-in SSH server locked to `tailscale0` via `iptables`, public-key-only auth, strict subcommand allowlist, argument redaction in audit logs, and zero-font-dependency `5x7` pixel bitmap rendering for on-device SoM screenshots.

---

## Architecture

```text
  AI Agent (Claude / Cursor / Antigravity / Any MCP or CLI Client)
                         │
              MCP (stdio) / CLI (agent-android)
                         │
        ┌────────────────┴────────────────┐
        │   Auto-Failover Transport (-t)  │
        └───────┬─────────────────┬───────┘
                │                 │
         [USB Connected]    [USB Offline / Remote]
                │                 │ (Tailscale SSH :8022, pubkey + allowlist)
                ▼                 ▼
       ADB + uiautomator2   Phone-Bridge (Go ARM64 static daemon)
                                  │
                            On-demand local
                         127.0.0.1:9008 (u2.jar)
```

---

## Quick Start (USB Mode — No Root Required)

### Prerequisites
- Python 3.10+
- Android `adb` in `PATH` (or set `AGENT_ANDROID_ADB=/path/to/adb`)
- Android device with USB Debugging enabled

### Install

```bash
git clone https://github.com/ziyelan/agent-android.git
cd agent-android
pip install -e .
```

### Verify via CLI

```bash
# List connected USB and configured remote devices
agent-android devices

# Inspect foreground app, activity, locale, and screen state
agent-android current

# Dump compact accessibility tree with @eN refs
agent-android snapshot -i

# Click by ref, text, resource-id, or coordinates
agent-android click @e3
agent-android click "Settings"

# Semantic text input (supports Chinese / Unicode / emoji)
agent-android set-value "Hello 世界" -t @e5 --enter

# Visual fallback with numbered Set-of-Marks (SoM) boxes
agent-android som -o som.png
```

---

## MCP Server Setup

Agent-Android exposes **15 MCP tools** over `stdio`:

| Category | Tools |
| :--- | :--- |
| **Perception** | `android_devices`, `android_net_check`, `android_current`, `android_snapshot`, `android_som_screenshot` |
| **Interaction** | `android_click`, `android_set_value`, `android_scroll`, `android_swipe`, `android_press_key` |
| **Workflow & System** | `android_wait`, `android_launch`, `android_clipboard`, `android_phone_remote`, `android_shell` |

Add the following to your MCP client configuration (see [`mcp_config.example.json`](mcp_config.example.json)):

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

## Wireless Zero-ADB Mode (`Phone-Bridge`, Optional — Root Required)

If you have a rooted Android device (KernelSU / Magisk) connected to your [Tailscale](https://tailscale.com/) tailnet, you can deploy `phone-bridge/` so your AI agent can control the phone remotely **without USB cables, without Termux, and without leaving Wireless Debugging enabled**.

### 1. Prepare `u2.jar` on device
Initialize `uiautomator2` once over USB (`python -m uiautomator2 init`) or place `u2.jar` at `/data/adb/phone-bridge/u2.jar` (the boot script automatically syncs it to `/data/local/tmp/u2.jar`).

> Note: Third-party `u2.jar` binaries are **not** bundled in this repository. Please obtain them via the official `openatx/uiautomator2` package.

### 2. Cross-compile & Deploy `phone-remote`

```bash
# Requires Go toolchain installed on host and device connected via USB for initial install
python scripts/deploy_phone_bridge.py \
  --serial YOUR_DEVICE_SERIAL \
  --pubkey ~/.ssh/id_ed25519.pub
```

Or build the static ARM64 binary manually:

```bash
cd phone-bridge
make build-arm64
```

### 3. Configure Remote Device Mapping

Copy [`remote_devices.example.json`](remote_devices.example.json) to `remote_devices.json` (ignored by Git):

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

### 4. Verify Routing & TUN Conflict Check

```bash
agent-android net-check
agent-android -t remote current
phone-remote health
```

---

## Security & Safety Boundaries

- **Privilege Disclosure (Important)**: Any client possessing an authorized private key in `/data/adb/phone-bridge/authorized_keys` can perform **full UI automation** as well as **root-level read-only filesystem/module diagnostics** (`ls`, `stat`, `cat`, `find`, `modules`, `crashlog`). Treat authorized SSH private keys with the same security level as root credentials.
- **Sensitive Path Blocking**: Built-in guards in `phone-bridge/fsread.go` block `cat`, `stat`, and `find` from reading the bridge's own SSH host private keys (`host_ed25519_key`), `authorized_keys`, common SSH private keys (`id_rsa`, `id_ed25519`, etc.), and keystore/key files under `/data/adb/` or `.ssh/` (including symlink and `..` traversal resolution).
- **Tailscale-only Firewall**: `phone-bridge.sh` applies `iptables` rules dropping all inbound traffic to TCP `:8022` except on `tailscale0`, and blocks IPv6 `:8022`.
- **No Arbitrary Shell over SSH**: The built-in Go SSH daemon only accepts Ed25519/RSA public keys from `/data/adb/phone-bridge/authorized_keys` and enforces a strict subcommand allowlist (`dispatch.go`).
- **SSH Host Key Verification (TOFU)**: The client uses `StrictHostKeyChecking=accept-new` by default. Complete the first connection inside your trusted Tailscale tailnet, or pre-populate `~/.ssh/known_hosts` with the device's host key fingerprint.
- **Audit Log Redaction**: Values passed to `set-value` and `clipboard` are redacted (`<redacted:Nchars>`) before being written to `bridge.log`.
- **OS Boundaries Respected**: Cannot bypass PIN/biometric lock screens or `FLAG_SECURE` protected screens.

---

## Running Tests

```bash
# Unit tests (failover routing + TUN conflict diagnostics)
python -m unittest discover -s tests -p "test_*.py" -v

# MCP stdio protocol smoke test
python tests/mcp_smoke.py

# Go vet & security unit tests (allowlist, redaction, sensitive path blocking)
cd phone-bridge && go vet ./... && go test -v ./...
```

---

## Acknowledgements & Credits

- Interaction model and `@eN` accessibility snapshot-ref workflow inspired by [vercel-labs/agent-desktop](https://github.com/vercel-labs/agent-desktop) (Apache-2.0).
- Local proxy TUN interface conflict detection pattern (`hasActiveTunInterface`) adapted from common local-MCP networking diagnostics practices.
- Powered on Android by [openatx/uiautomator2](https://github.com/openatx/uiautomator2) and Go ecosystem libraries (`golang.org/x/crypto/ssh`, `modernc.org/sqlite`, `shogo82148/androidbinary`).

## License

[MIT](LICENSE)
