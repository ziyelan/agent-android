from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# 兼容直接运行与包模式运行
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from agent_android.core import AndroidAgent


def _print_json(obj: object) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="agent-android",
        description="基于 Android 无障碍控件树 (@eN 引用) + 中文语义输入 + SoM 视觉兜底 + USB/Tailscale 自动故障转移与 TUN 冲突自检",
    )
    p.add_argument("-d", "--device", default=None, help="目标设备 serial 或型号关键词（如 pixel / samsung）")
    p.add_argument(
        "-t",
        "--transport",
        default="auto",
        choices=["auto", "usb", "remote"],
        help="传输通道：auto（默认，USB 优先且不可用时自动故障转移到 Tailscale 无线）/ usb / remote",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("mcp", help="以 stdio 模式启动 MCP Server")
    sub.add_parser("devices", help="列出在线 USB 设备及已配置的 Tailscale 无线设备")
    sub.add_parser("current", help="查看当前前台包名、Activity、分辨率与亮屏状态（自动 USB/无线路由）")

    sp_net = sub.add_parser("net-check", help="检查 USB 在线态、Tailscale 路由与本机 TUN 代理冲突自检")
    sp_net.add_argument("--no-probe", action="store_true", help="仅检查本机网卡与路由，跳过 TCP 端口探活")

    sp_snap = sub.add_parser("snapshot", help="获取精简无障碍控件树并分配 @e1/@e2 短引用")
    sp_snap.add_argument("--interactive", "-i", action="store_true", help="仅保留可交互/可滚动控件")
    sp_snap.add_argument("--systemui", action="store_true", help="包含系统状态栏/通知栏控件")
    sp_snap.add_argument("--diff", action="store_true", help="仅显示相对上一次快照的变化")
    sp_snap.add_argument("--json", dest="as_json", action="store_true", help="输出 JSON 格式")

    sp_som = sub.add_parser("som", help="截取带高对比度编号红框 (e1/e2...) 的 SoM 视觉兜底图")
    sp_som.add_argument("-o", "--out", default=None, help="图片保存路径（默认 state/som_<serial>.png）")
    sp_som.add_argument("--raw", action="store_true", help="不画红框，仅保存原始截图")
    sp_som.add_argument("--all", dest="all_nodes", action="store_true", help="标注所有节点（默认仅标注可交互节点）")
    sp_som.add_argument("--max-width", type=int, default=720, help="输出图片最大宽度（0 表示不缩放）")
    sp_som.add_argument("--no-refresh", action="store_true", help="复用上一次 snapshot 编号，不重新抓取控件树")

    sp_click = sub.add_parser("click", help="点击目标（支持 @e3 / 文本 / id:xxx / x,y）")
    sp_click.add_argument("target", help="目标引用、文本、id:xxx 或像素坐标 x,y")
    sp_click.add_argument("--long", action="store_true", help="长按")
    sp_click.add_argument("--double", action="store_true", help="双击")

    sp_set = sub.add_parser("set-value", help="语义输入（支持中文，优先 ACTION_SET_TEXT，失败走剪贴板粘贴）")
    sp_set.add_argument("text", help="要输入的文本内容")
    sp_set.add_argument("-t", "--target", default=None, help="目标输入框（@eN / id:xxx / 文本 / x,y；省略则写入当前焦点）")
    sp_set.add_argument("--append", action="store_true", help="追加而不是清空原内容")
    sp_set.add_argument("--enter", action="store_true", help="输入完成后发送回车")

    sp_scroll = sub.add_parser("scroll", help="按方向滚动或滚动查找指定文本")
    sp_scroll.add_argument("direction", nargs="?", default="down", choices=["down", "up", "left", "right"])
    sp_scroll.add_argument("--steps", type=int, default=1, help="连续滚动次数")
    sp_scroll.add_argument("--to-text", default=None, help="边滚边找，直到出现该文本")
    sp_scroll.add_argument("--max-swipes", type=int, default=8, help="查找文本时的最大滑动次数")

    sp_swipe = sub.add_parser("swipe", help="自定义坐标滑动（支持像素或 0~1 比例坐标）")
    sp_swipe.add_argument("x1", type=float)
    sp_swipe.add_argument("y1", type=float)
    sp_swipe.add_argument("x2", type=float)
    sp_swipe.add_argument("y2", type=float)
    sp_swipe.add_argument("--duration", type=float, default=0.3)

    sp_key = sub.add_parser("key", help="发送系统按键（home/back/recent/enter/delete/wakeup/paste 或 keycode）")
    sp_key.add_argument("key")

    sp_wait = sub.add_parser("wait", help="等待指定文本或 resource-id 出现或消失")
    sp_wait.add_argument("text")
    sp_wait.add_argument("--timeout", type=float, default=10.0)
    sp_wait.add_argument("--gone", action="store_true", help="等待目标消失")

    sp_launch = sub.add_parser("launch", help="启动包名或 pkg/.Activity")
    sp_launch.add_argument("target")
    sp_launch.add_argument("--stop", action="store_true", help="启动前先 force-stop")

    sp_clip = sub.add_parser("clipboard", help="读取或写入手机剪贴板")
    sp_clip.add_argument("action", choices=["get", "set"], default="get", nargs="?")
    sp_clip.add_argument("text", nargs="?", default=None)

    sp_sh = sub.add_parser("shell", help="执行 adb shell 命令（仅 USB）")
    sp_sh.add_argument("command", help="要在设备执行的 shell 命令")
    sp_sh.add_argument("--root", action="store_true", help="以 su -c 执行")

    sp_rem = sub.add_parser(
        "remote",
        help="统一调用 phone-remote 受控诊断子命令（health/version/modules/crashlog/ls/stat/cat/find），自动 USB/无线路由",
    )
    sp_rem.add_argument("remote_cmd", help="子命令名，如 health / modules / crashlog / ls / stat / cat / find")
    sp_rem.add_argument("remote_args", nargs=argparse.REMAINDER, help="透传给 phone-remote 的其余参数")

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.cmd == "mcp":
        from agent_android.mcp_server import run_mcp

        run_mcp()
        return 0

    agent = AndroidAgent()
    dev = args.device
    tr = args.transport

    try:
        if args.cmd == "devices":
            _print_json([d.__dict__ for d in agent.list_devices()])
        elif args.cmd == "net-check":
            _print_json(agent.net_check(device=dev, skip_tcp_probe=args.no_probe))
        elif args.cmd == "current":
            _print_json(agent.get_current_info(device=dev, transport=tr))
        elif args.cmd == "snapshot":
            snap = agent.snapshot(
                device=dev,
                interactive_only=args.interactive,
                include_systemui=args.systemui,
                diff=args.diff,
                transport=tr,
            )
            if args.as_json:
                _print_json(
                    {
                        "serial": snap.serial,
                        "model": snap.model,
                        "locale": snap.locale,
                        "screen_size": snap.screen_size,
                        "package": snap.package,
                        "activity": snap.activity,
                        "backend": snap.backend,
                        "transport": snap.transport,
                        "elapsed_ms": snap.elapsed_ms,
                        "raw_node_count": snap.raw_node_count,
                        "nodes": [n.__dict__ for n in snap.nodes],
                    }
                )
            else:
                print(snap.format_text(include_diff=args.diff))
        elif args.cmd == "som":
            res = agent.screenshot(
                device=dev,
                output_path=args.out,
                som=not args.raw,
                refresh_snapshot=not args.no_refresh,
                interactive_only=not args.all_nodes,
                max_width=args.max_width,
                transport=tr,
            )
            print(f"Image: {res['path']}")
            print(
                f"Size: {res['image_size'][0]}x{res['image_size'][1]} "
                f"(orig {res['orig_size'][0]}x{res['orig_size'][1]}) | "
                f"SoM boxes: {res['annotated_count']} | Transport: {res.get('transport', 'usb')} | {res['elapsed_ms']}ms"
            )
            if res["snapshot_text"]:
                print()
                print(res["snapshot_text"])
        elif args.cmd == "click":
            _print_json(
                agent.click(
                    target=args.target,
                    device=dev,
                    long_click=args.long,
                    double_click=args.double,
                    transport=tr,
                )
            )
        elif args.cmd == "set-value":
            _print_json(
                agent.set_value(
                    text=args.text,
                    target=args.target,
                    device=dev,
                    clear=not args.append,
                    enter=args.enter,
                    transport=tr,
                )
            )
        elif args.cmd == "scroll":
            _print_json(
                agent.scroll(
                    direction=args.direction,
                    steps=args.steps,
                    to_text=args.to_text,
                    max_swipes=args.max_swipes,
                    device=dev,
                    transport=tr,
                )
            )
        elif args.cmd == "swipe":
            _print_json(agent.swipe(args.x1, args.y1, args.x2, args.y2, duration=args.duration, device=dev, transport=tr))
        elif args.cmd == "key":
            _print_json(agent.press_key(args.key, device=dev, transport=tr))
        elif args.cmd == "wait":
            _print_json(agent.wait_for(args.text, timeout=args.timeout, gone=args.gone, device=dev, transport=tr))
        elif args.cmd == "launch":
            _print_json(agent.launch_app(args.target, stop_first=args.stop, device=dev, transport=tr))
        elif args.cmd == "clipboard":
            _print_json(agent.clipboard(action=args.action, text=args.text, device=dev, transport=tr))
        elif args.cmd == "shell":
            _print_json(agent.shell(args.command, as_root=args.root, device=dev))
        elif args.cmd == "remote":
            extra = [a for a in (args.remote_args or []) if a != "--"]
            _print_json(agent.phone_remote_cmd(args.remote_cmd, extra, device=dev, transport=tr))
        return 0
    except Exception as e:
        print(f"[ERROR] {type(e).__name__}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
