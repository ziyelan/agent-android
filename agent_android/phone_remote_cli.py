"""phone-remote.bat 智能包装：读取 remote_devices.json，保留原参数与 --stdin 透传，并在 SSH 失败时自动附带 TUN 代理冲突自检。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if __package__ in (None, ""):
    sys.path.insert(0, str(BASE_DIR.parent))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from agent_android.core import AndroidAgent
from agent_android.net_diag import diagnose_tailscale_route
from agent_android.remote_transport import RemoteTransportError, TailscaleRemoteClient, resolve_remote_device


def _print_help() -> None:
    print(
        "Usage: phone-remote <subcommand> [args...]\n"
        "       phone-remote net-check\n"
        "       phone-remote --auto <subcommand> [args...]   (USB 在线优先走机内网关，否则走 Tailscale SSH)\n"
        "       phone-remote --help\n\n"
        "Common subcommands:\n"
        "  health | version | current | snapshot | som | click | set-value | scroll | swipe | key\n"
        "  wait | launch | clipboard | modules | crashlog | ls | stat | cat | find"
    )


def main() -> int:
    argv = sys.argv[1:]
    if not argv or argv[0] in ("-h", "--help", "help"):
        _print_help()
        return 0

    if argv[0] == "net-check":
        rcfg = resolve_remote_device()
        if rcfg is None:
            print("[phone-remote] 未找到无线设备配置 (remote_devices.json)", file=sys.stderr)
            return 1
        print(json.dumps(diagnose_tailscale_route(rcfg.host, rcfg.port), ensure_ascii=False, indent=2))
        return 0

    stdin_text: str | None = None
    if "--stdin" in argv:
        stdin_text = sys.stdin.buffer.read().decode("utf-8", errors="replace")

    if argv[0] == "--auto":
        if len(argv) < 2:
            print("[phone-remote] --auto 需要指定子命令", file=sys.stderr)
            return 2
        agent = AndroidAgent()
        try:
            res = agent.phone_remote_cmd(argv[1], argv[2:], transport="auto", stdin_text=stdin_text)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok", True) else 1
        except Exception as e:
            print(f"[phone-remote] {e}", file=sys.stderr)
            return 1

    rcfg = resolve_remote_device()
    if rcfg is None:
        print("[phone-remote] 未找到无线设备配置 (remote_devices.json)", file=sys.stderr)
        return 1

    client = TailscaleRemoteClient(rcfg)
    try:
        rc, out, err = client.exec_raw(argv, stdin_text=stdin_text)
        if out:
            sys.stdout.write(out)
        if err:
            sys.stderr.write(err)
        return rc
    except RemoteTransportError as e:
        print(f"[phone-remote] {e}", file=sys.stderr)
        return 255


if __name__ == "__main__":
    raise SystemExit(main())
