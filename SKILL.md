---
name: agent-android
description: "Control Android devices semantically via Accessibility Tree (@e1/@e2 refs), CJK-safe semantic input (ACTION_SET_TEXT / clipboard paste), Set-of-Marks (SoM) visual fallback, and automatic USB ADB / Tailscale SSH failover."
whenToUse: "When inspecting or interacting with Android UI (clicking, typing, scrolling, launching apps, reading foreground state, or falling back to SoM screenshots for custom-drawn views)."
---

# Agent-Android Skill Guide

Core loop: **`snapshot` (`@eN` refs) -> semantic action (`click` / `set-value` / `scroll`) -> fresh `snapshot` to verify.**  
Never reuse stale `@eN` refs across screen transitions, and only fall back to `som` screenshots when accessibility nodes lack labels or use custom rendering.

## 1. MCP Tools (Preferred when mounted)

| Category | Tools |
| :--- | :--- |
| Perception & Diagnostics | `android_devices`, `android_net_check`, `android_current`, `android_snapshot`, `android_som_screenshot` |
| Interaction | `android_click`, `android_set_value`, `android_scroll`, `android_swipe`, `android_press_key` |
| Workflow & System | `android_wait`, `android_launch`, `android_clipboard`, `android_phone_remote`, `android_shell` |

## 2. CLI Equivalents

```bash
agent-android devices
agent-android net-check
agent-android current
agent-android snapshot -i
agent-android click @e3
agent-android set-value "Hello 世界" -t @e5 --enter
agent-android scroll down --to-text "About phone"
agent-android som -o som.png
```

Use `-d <serial|alias>` to select a specific device and `-t auto|usb|remote` to control transport selection (default: `auto`).

## 3. Safety & Operational Rules

1. **Always check lock screen first**: If `current` shows the device is locked, stop and ask the user to unlock it.
2. **Never use `adb shell input text` for CJK/Unicode**: Always use `android_set_value` / `set-value`.
3. **High-risk UI gates**: Never tap payment, transfer, or system permission/authorization confirmation dialogs without explicit user approval.
4. **Root shell discipline**: `android_shell` with `as_root=True` (USB mode) executes arbitrary root commands and must ONLY be used when explicitly requested by the user.
5. **Network troubleshooting**: If wireless `remote` calls time out, run `android_net_check` to check whether a local proxy TUN adapter is hijacking Tailscale (`100.64.0.0/10`).
