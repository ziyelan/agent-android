from __future__ import annotations

import json
from typing import Optional

from mcp.server.fastmcp import FastMCP

from .core import AndroidAgent

mcp = FastMCP("agent-android")
agent = AndroidAgent()


def _json(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
def android_devices() -> str:
    """列出当前通过 USB ADB 连接的所有 Android 设备及已配置的 Tailscale 无线故障转移设备。"""
    devs = agent.list_devices()
    return _json([d.__dict__ for d in devs])


@mcp.tool()
def android_net_check(device: Optional[str] = None, skip_tcp_probe: bool = False) -> str:
    """检查手机 USB 在线态、Tailscale 路由与本机 TUN 代理冲突自检（识别 Clash/Mihomo/Sing-box 路由劫持或手机端离线）。"""
    return _json(agent.net_check(device=device, skip_tcp_probe=skip_tcp_probe))


@mcp.tool()
def android_current(device: Optional[str] = None, transport: str = "auto") -> str:
    """快速查询当前前台 App 包名、Activity、系统语言 Locale、亮屏状态与分辨率。transport 支持 auto(USB优先+无线故障转移)/usb/remote。"""
    return _json(agent.get_current_info(device=device, transport=transport))


@mcp.tool()
def android_snapshot(
    device: Optional[str] = None,
    interactive_only: bool = False,
    include_systemui: bool = False,
    diff: bool = False,
    transport: str = "auto",
) -> str:
    """读取当前屏幕的无障碍控件树，返回精简结构与短引用（@e1/@e2...）。支持 USB 与 Tailscale 无线自动故障转移。"""
    snap = agent.snapshot(
        device=device,
        interactive_only=interactive_only,
        include_systemui=include_systemui,
        diff=diff,
        transport=transport,
    )
    return snap.format_text(include_diff=diff)


@mcp.tool()
def android_som_screenshot(
    device: Optional[str] = None,
    output_path: Optional[str] = None,
    som: bool = True,
    interactive_only: bool = True,
    max_width: int = 720,
    transport: str = "auto",
) -> str:
    """视觉兜底：截屏并在图上为每个控件绘制高对比度编号红框（e1/e2...）。支持 USB 与 Tailscale 无线自动故障转移。"""
    res = agent.screenshot(
        device=device,
        output_path=output_path,
        som=som,
        refresh_snapshot=True,
        interactive_only=interactive_only,
        max_width=max_width,
        transport=transport,
    )
    lines = [
        f"Image: {res['path']}",
        f"Size: {res['image_size'][0]}x{res['image_size'][1]} (orig {res['orig_size'][0]}x{res['orig_size'][1]}) | "
        f"SoM boxes: {res['annotated_count']} | Transport: {res.get('transport', 'usb')} | {res['elapsed_ms']}ms",
    ]
    if res["snapshot_text"]:
        lines.append("")
        lines.append(res["snapshot_text"])
    return "\n".join(lines)


@mcp.tool()
def android_click(
    target: str,
    device: Optional[str] = None,
    long_click: bool = False,
    double_click: bool = False,
    transport: str = "auto",
) -> str:
    """点击目标。target 支持短引用 '@e3'、文本 '确定'、资源ID 'id:btn_ok' 或像素坐标 '540,1200'。支持 USB/无线自动路由。"""
    return _json(
        agent.click(
            target=target,
            device=device,
            long_click=long_click,
            double_click=double_click,
            transport=transport,
        )
    )


@mcp.tool()
def android_set_value(
    text: str,
    target: Optional[str] = None,
    device: Optional[str] = None,
    clear: bool = True,
    enter: bool = False,
    transport: str = "auto",
) -> str:
    """语义输入（优先无障碍 ACTION_SET_TEXT，失败自动剪贴板粘贴），原生支持中文与特殊符号，支持 USB/无线自动路由。"""
    return _json(
        agent.set_value(
            text=text,
            target=target,
            device=device,
            clear=clear,
            enter=enter,
            transport=transport,
        )
    )


@mcp.tool()
def android_scroll(
    direction: str = "down",
    steps: int = 1,
    to_text: Optional[str] = None,
    max_swipes: int = 8,
    device: Optional[str] = None,
    transport: str = "auto",
) -> str:
    """滚动页面（direction: down/up/left/right）。传入 to_text 时自动边滚边找直到出现目标文本。支持 USB/无线自动路由。"""
    return _json(
        agent.scroll(
            direction=direction,
            steps=steps,
            to_text=to_text,
            max_swipes=max_swipes,
            device=device,
            transport=transport,
        )
    )


@mcp.tool()
def android_swipe(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    duration: float = 0.3,
    device: Optional[str] = None,
    transport: str = "auto",
) -> str:
    """自定义滑动手势，坐标支持像素值或 0~1 比例值（如 0.5, 0.8 -> 0.5, 0.2）。支持 USB/无线自动路由。"""
    return _json(agent.swipe(x1=x1, y1=y1, x2=x2, y2=y2, duration=duration, device=device, transport=transport))


@mcp.tool()
def android_press_key(key: str, device: Optional[str] = None, transport: str = "auto") -> str:
    """发送系统按键：home / back / recent / enter / delete / power / wakeup / volume_up / volume_down / paste 或数字 keycode。"""
    return _json(agent.press_key(key=key, device=device, transport=transport))


@mcp.tool()
def android_wait(
    text: str,
    timeout: float = 10.0,
    gone: bool = False,
    device: Optional[str] = None,
    transport: str = "auto",
) -> str:
    """等待包含指定文本或 resource-id 的控件出现（gone=False）或消失（gone=True）。支持 USB/无线自动路由。"""
    return _json(agent.wait_for(text=text, timeout=timeout, gone=gone, device=device, transport=transport))


@mcp.tool()
def android_launch(
    target: str,
    stop_first: bool = False,
    device: Optional[str] = None,
    transport: str = "auto",
) -> str:
    """启动应用或直达深层页面。target 可为包名（com.android.settings）或组件名（pkg/.Activity）。支持 USB/无线自动路由。"""
    return _json(agent.launch_app(target=target, stop_first=stop_first, device=device, transport=transport))


@mcp.tool()
def android_clipboard(
    action: str = "get",
    text: Optional[str] = None,
    device: Optional[str] = None,
    transport: str = "auto",
) -> str:
    """读取（action='get'）或写入（action='set'）手机系统剪贴板。支持 USB/无线自动路由。"""
    return _json(agent.clipboard(action=action, text=text, device=device, transport=transport))


@mcp.tool()
def android_phone_remote(
    command: str,
    args: Optional[list[str]] = None,
    device: Optional[str] = None,
    transport: str = "auto",
) -> str:
    """双通道调用 phone-remote 受控诊断/只读子命令（health / version / modules / crashlog / ls / stat / cat / find）。USB 在线时直调机内网关，离线自动切换 Tailscale SSH。"""
    return _json(agent.phone_remote_cmd(command=command, args=args, device=device, transport=transport))


@mcp.tool()
def android_shell(
    command: str,
    as_root: bool = False,
    timeout: float = 15.0,
    device: Optional[str] = None,
) -> str:
    """在设备上执行 adb shell 命令（仅 USB 模式），支持 as_root=True（su -c）用于 Root 环境配置与诊断联动。"""
    return _json(agent.shell(command=command, as_root=as_root, timeout=timeout, device=device))


def run_mcp() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    run_mcp()
