"""Tailscale 无线链路与本机 TUN 代理冲突自检模块（借鉴 local-mcp hasActiveTunInterface 思路）。"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import subprocess
import time
from typing import Any

# 显式代理 TUN 网卡特征（Clash / Mihomo / Sing-box / FlClash / NekoRay / Hiddify / Wintun 等）
EXPLICIT_PROXY_TUN_RE = re.compile(
    r"(?:^|[^a-z0-9])(mihomo|clash|meta|sing-?box|flclash|nekoray|nekobox|hiddify|v2ray|xray|wintun|clash-?verge)(?:$|[^a-z0-9])",
    re.IGNORECASE,
)
GENERIC_TUN_RE = re.compile(r"(?:^|[^a-z0-9])(utun\d*|tun\d*)(?:$|[^a-z0-9])", re.IGNORECASE)
TAILSCALE_RE = re.compile(r"tailscale", re.IGNORECASE)

TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")
FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")


def _is_in_network(ip_str: str, net: ipaddress.IPv4Network) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str.strip())
        return isinstance(ip, ipaddress.IPv4Address) and ip in net
    except ValueError:
        return False


def _collect_windows_iphlpapi(target_ip: str) -> dict[str, Any] | None:
    """直调 Windows 原生 iphlpapi.dll（GetAdaptersAddresses + GetBestInterface），~5ms 零 WMI/PowerShell 开销。"""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    AF_INET = 2
    GAA_FLAG_SKIP_ANYCAST = 0x0002
    GAA_FLAG_SKIP_MULTICAST = 0x0004
    GAA_FLAG_SKIP_DNS_SERVER = 0x0008
    ERROR_BUFFER_OVERFLOW = 111
    IF_OPER_STATUS_UP = 1

    class SOCKADDR_IN(ctypes.Structure):
        _fields_ = [
            ("sin_family", ctypes.c_ushort),
            ("sin_port", ctypes.c_ushort),
            ("sin_addr", ctypes.c_ubyte * 4),
            ("sin_zero", ctypes.c_char * 8),
        ]

    class SOCKET_ADDRESS(ctypes.Structure):
        _fields_ = [
            ("lpSockaddr", ctypes.c_void_p),
            ("iSockaddrLength", ctypes.c_int),
        ]

    class IP_ADAPTER_UNICAST_ADDRESS(ctypes.Structure):
        pass

    IP_ADAPTER_UNICAST_ADDRESS._fields_ = [
        ("Length", wintypes.ULONG),
        ("Flags", wintypes.DWORD),
        ("Next", ctypes.POINTER(IP_ADAPTER_UNICAST_ADDRESS)),
        ("Address", SOCKET_ADDRESS),
    ]

    class IP_ADAPTER_ADDRESSES(ctypes.Structure):
        pass

    IP_ADAPTER_ADDRESSES._fields_ = [
        ("Length", wintypes.ULONG),
        ("IfIndex", wintypes.DWORD),
        ("Next", ctypes.POINTER(IP_ADAPTER_ADDRESSES)),
        ("AdapterName", ctypes.c_char_p),
        ("FirstUnicastAddress", ctypes.POINTER(IP_ADAPTER_UNICAST_ADDRESS)),
        ("FirstAnycastAddress", ctypes.c_void_p),
        ("FirstMulticastAddress", ctypes.c_void_p),
        ("FirstDnsServerAddress", ctypes.c_void_p),
        ("DnsSuffix", wintypes.LPWSTR),
        ("Description", wintypes.LPWSTR),
        ("FriendlyName", wintypes.LPWSTR),
        ("PhysicalAddress", ctypes.c_ubyte * 8),
        ("PhysicalAddressLength", wintypes.DWORD),
        ("Flags", wintypes.DWORD),
        ("Mtu", wintypes.DWORD),
        ("IfType", wintypes.DWORD),
        ("OperStatus", ctypes.c_int),
    ]

    try:
        iphlpapi = ctypes.WinDLL("iphlpapi.dll")
        flags = GAA_FLAG_SKIP_ANYCAST | GAA_FLAG_SKIP_MULTICAST | GAA_FLAG_SKIP_DNS_SERVER
        buf_size = wintypes.ULONG(32768)
        buf = ctypes.create_string_buffer(buf_size.value)
        ret = iphlpapi.GetAdaptersAddresses(AF_INET, flags, None, buf, ctypes.byref(buf_size))
        if ret == ERROR_BUFFER_OVERFLOW:
            buf = ctypes.create_string_buffer(buf_size.value)
            ret = iphlpapi.GetAdaptersAddresses(AF_INET, flags, None, buf, ctypes.byref(buf_size))
        if ret != 0:
            return None

        adapters: list[dict[str, Any]] = []
        by_index: dict[int, str] = {}
        ptr = ctypes.cast(buf, ctypes.POINTER(IP_ADAPTER_ADDRESSES))
        while ptr:
            ad = ptr.contents
            if ad.OperStatus == IF_OPER_STATUS_UP:
                ips: list[str] = []
                uptr = ad.FirstUnicastAddress
                while uptr:
                    u = uptr.contents
                    if u.Address.lpSockaddr and u.Address.iSockaddrLength >= ctypes.sizeof(SOCKADDR_IN):
                        sin = ctypes.cast(u.Address.lpSockaddr, ctypes.POINTER(SOCKADDR_IN)).contents
                        if sin.sin_family == AF_INET:
                            ips.append(".".join(str(b) for b in sin.sin_addr))
                    uptr = u.Next
                name = ad.FriendlyName or ""
                desc = ad.Description or ""
                idx = int(ad.IfIndex)
                by_index[idx] = name
                adapters.append(
                    {
                        "name": name,
                        "desc": desc,
                        "ifIndex": idx,
                        "status": "Up",
                        "ipv4": ips,
                    }
                )
            ptr = ad.Next

        routes: list[dict[str, Any]] = []
        if target_ip:
            try:
                packed = socket.inet_aton(target_ip)
                dest_addr = int.from_bytes(packed, byteorder="little")
                best_idx = wintypes.DWORD(0)
                if iphlpapi.GetBestInterface(wintypes.DWORD(dest_addr), ctypes.byref(best_idx)) == 0:
                    idx = int(best_idx.value)
                    routes.append(
                        {
                            "iface": by_index.get(idx, f"ifIndex:{idx}"),
                            "ifIndex": idx,
                            "prefix": f"{target_ip}/32",
                            "nextHop": "",
                            "metric": 0,
                        }
                    )
            except OSError:
                pass
        return {"adapters": adapters, "routes": routes, "collector": "iphlpapi"}
    except Exception:
        return None


def _collect_windows_network_snapshot(target_ip: str) -> dict[str, Any]:
    """优先走原生 iphlpapi.dll（~5ms），失败时降级 PowerShell 采集。"""
    fast = _collect_windows_iphlpapi(target_ip)
    if fast is not None:
        return fast

    safe_ip = re.sub(r"[^0-9a-fA-F.:]", "", target_ip or "")
    ps_script = (
        "$adapters = @(Get-NetAdapter -ErrorAction SilentlyContinue | Where-Object { $_.Status -eq 'Up' } | ForEach-Object { "
        "  $ips = @(Get-NetIPAddress -InterfaceIndex $_.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | Select-Object -ExpandProperty IPAddress); "
        "  [PSCustomObject]@{ name=$_.Name; desc=$_.InterfaceDescription; ifIndex=$_.ifIndex; status=$_.Status; ipv4=$ips } "
        "}); "
        "$routes = @(); "
        + (
            f"if ('{safe_ip}') {{ "
            f"  $routes = @(Find-NetRoute -RemoteIPAddress '{safe_ip}' -ErrorAction SilentlyContinue | ForEach-Object {{ "
            "    if ($_.DestinationPrefix) { "
            "      [PSCustomObject]@{ iface=$_.InterfaceAlias; ifIndex=$_.InterfaceIndex; prefix=$_.DestinationPrefix; nextHop=$_.NextHop; metric=$_.RouteMetric } "
            "    } "
            "  }) "
            "}; "
            if safe_ip
            else ""
        )
        + "[PSCustomObject]@{ adapters=$adapters; routes=$routes } | ConvertTo-Json -Depth 4 -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=12.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return {"adapters": [], "routes": [], "collect_error": (proc.stderr or "empty output").strip()[:300]}
        data = json.loads(proc.stdout)
        adapters = data.get("adapters") or []
        routes = data.get("routes") or []
        if isinstance(adapters, dict):
            adapters = [adapters]
        if isinstance(routes, dict):
            routes = [routes]
        return {"adapters": adapters, "routes": routes, "collector": "powershell"}
    except Exception as e:
        return {"adapters": [], "routes": [], "collect_error": f"{type(e).__name__}: {e}"}


def probe_tcp(host: str, port: int, timeout: float = 2.5) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return {
                "reachable": True,
                "status": "reachable",
                "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            }
    except socket.timeout:
        return {
            "reachable": False,
            "status": "timeout",
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            "detail": f"TCP {host}:{port} 连接超时 ({timeout}s)",
        }
    except ConnectionRefusedError as e:
        return {
            "reachable": False,
            "status": "refused",
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            "detail": f"TCP {host}:{port} 被目标拒绝 ({e})",
        }
    except OSError as e:
        return {
            "reachable": False,
            "status": "unreachable",
            "elapsed_ms": int((time.perf_counter() - t0) * 1000),
            "detail": f"TCP {host}:{port} 网络不可达 ({e})",
        }


def analyze_network_snapshot(
    snapshot: dict[str, Any],
    *,
    host: str,
    port: int,
    tcp_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """纯函数分析网卡快照 + 路由表 + TCP 探活，给出精准冲突诊断与修复建议（便于单测）。"""
    adapters = snapshot.get("adapters") or []
    routes = snapshot.get("routes") or []

    tailscale_adapters: list[dict[str, Any]] = []
    proxy_tun_adapters: list[dict[str, Any]] = []
    has_fake_ip = False

    for ad in adapters:
        name = str(ad.get("name") or "")
        desc = str(ad.get("desc") or "")
        combined = f"{name} {desc}"
        ipv4_raw = ad.get("ipv4") or []
        if isinstance(ipv4_raw, str):
            ipv4_list = [ipv4_raw]
        else:
            ipv4_list = [str(x) for x in ipv4_raw if x]

        ad_fake_ip = any(_is_in_network(ip, FAKE_IP_NET) for ip in ipv4_list)
        if ad_fake_ip:
            has_fake_ip = True

        if TAILSCALE_RE.search(combined):
            ts_ips = [ip for ip in ipv4_list if _is_in_network(ip, TAILSCALE_CGNAT)]
            tailscale_adapters.append(
                {
                    "name": name,
                    "desc": desc,
                    "ipv4": ipv4_list,
                    "tailscale_ips": ts_ips,
                }
            )
            continue

        is_explicit_proxy = bool(EXPLICIT_PROXY_TUN_RE.search(combined))
        is_generic_tun = bool(GENERIC_TUN_RE.search(combined)) and ad_fake_ip
        if is_explicit_proxy or is_generic_tun:
            proxy_tun_adapters.append(
                {
                    "name": name,
                    "desc": desc,
                    "ipv4": ipv4_list,
                    "has_fake_ip": ad_fake_ip,
                    "reason": "explicit_proxy_tun" if is_explicit_proxy else "generic_tun_fakeip",
                }
            )

    tailscale_up = bool(tailscale_adapters)
    tailscale_has_ip = any(bool(a["tailscale_ips"]) for a in tailscale_adapters)
    proxy_tun_active = bool(proxy_tun_adapters)

    primary_route = routes[0] if routes else None
    route_iface = str((primary_route or {}).get("iface") or "")
    route_prefix = str((primary_route or {}).get("prefix") or "")
    route_hits_tailscale = bool(route_iface and TAILSCALE_RE.search(route_iface))

    proxy_names = {a["name"].lower() for a in proxy_tun_adapters}
    route_hits_proxy = bool(
        route_iface
        and (
            route_iface.lower() in proxy_names
            or EXPLICIT_PROXY_TUN_RE.search(route_iface)
            or (GENERIC_TUN_RE.search(route_iface) and not route_hits_tailscale)
        )
    )

    tcp = tcp_result or {"reachable": None, "status": "skipped"}
    reachable = tcp.get("reachable")

    tun_route_conflict = False
    code = "ok"
    summary = ""
    hints: list[str] = []

    if route_hits_proxy:
        tun_route_conflict = True
        code = "tun_route_hijacked"
        summary = (
            f"检测到 TUN 代理路由冲突：目标 {host} 当前被路由至代理网卡 '{route_iface}' "
            f"(prefix={route_prefix})，而非 Tailscale 网卡。"
        )
        hints.append("在 Clash / Mihomo / Sing-box 的 TUN 配置中将 100.64.0.0/10 加入 route-exclude-address（绕过 Tailscale 网段）。")
        hints.append("或临时关闭代理软件的 TUN 模式后重试。")
    elif not tailscale_up or not tailscale_has_ip:
        code = "local_tailscale_down"
        summary = "本机未检测到活跃的 Tailscale 网卡或未获取 100.64.0.0/10 内网地址。"
        hints.append("请启动 Windows 本机 Tailscale 客户端并确认已登录连接。")
        if proxy_tun_active:
            names = ", ".join(a["name"] for a in proxy_tun_adapters)
            hints.append(f"同时检测到活跃代理 TUN 网卡 ({names})，启动 Tailscale 后请确认未拦截 100.64.0.0/10。")
    elif reachable is True:
        code = "ok"
        summary = f"Tailscale 无线链路可达 ({host}:{port}, {tcp.get('elapsed_ms', 0)}ms)，路由指向 {route_iface or 'Tailscale'}。"
        if proxy_tun_active:
            names = ", ".join(a["name"] for a in proxy_tun_adapters)
            hints.append(f"提示：当前检测到代理 TUN 网卡 ({names}) 同时在线，若后续出现断连请检查 100.64.0.0/10 绕过规则。")
    elif proxy_tun_active and not route_hits_tailscale:
        tun_route_conflict = True
        code = "tun_route_conflict_suspected"
        names = ", ".join(a["name"] for a in proxy_tun_adapters)
        summary = (
            f"疑似 TUN 代理冲突：存在活跃代理网卡 ({names}) 且目标 {host} 未命中 Tailscale 路由"
            f"（当前出口={route_iface or 'unknown'}），TCP 探测失败 ({tcp.get('status')})。"
        )
        hints.append("请检查代理软件 TUN 模式是否接管了全局路由，并在配置中排除 100.64.0.0/10。")
    elif tcp.get("status") == "skipped":
        code = "route_ok_probe_skipped"
        summary = f"本机 Tailscale 网卡与路由正常（指向 {route_iface or 'Tailscale'}，无 TUN 代理冲突；已跳过 TCP 探活）。"
        if proxy_tun_active:
            names = ", ".join(a["name"] for a in proxy_tun_adapters)
            hints.append(f"提示：当前检测到代理 TUN 网卡 ({names}) 同时在线，若后续无线断连请检查 100.64.0.0/10 绕过规则。")
    elif tcp.get("status") == "refused":
        code = "remote_service_refused"
        summary = f"本机 Tailscale 路由正常，但手机端 {host}:{port} 拒绝连接。"
        hints.append("请确认手机端 /data/adb/phone-bridge/phone-remote 守护进程正在监听 8022 端口。")
    elif tcp.get("status") == "timeout":
        code = "remote_host_timeout"
        if proxy_tun_active:
            names = ", ".join(a["name"] for a in proxy_tun_adapters)
            summary = (
                f"本机路由指向 {route_iface or 'Tailscale'}，但 {host}:{port} 连接超时；"
                f"同时检测到活跃代理 TUN 网卡 ({names})，请先确认手机端 Tailscale 已开启，再排查代理 TUN 是否干扰了 DERP/UDP 穿透。"
            )
            hints.append("先确认手机端 Tailscale App 开关已打开且在线。")
            hints.append(f"若手机已在线但仍超时，检查代理 TUN ({names}) 是否拦截了 Tailscale DERP / 100.64.0.0/10 流量。")
        else:
            summary = f"本机 Tailscale 网卡与路由正常（无 TUN 代理冲突），但手机端 {host}:{port} 连接超时。"
            hints.append("请确认手机端 Tailscale 已开启且未休眠，或检查手机端 phone-remote 防火墙/守护进程。")
    else:
        code = "network_unreachable"
        summary = f"无法连通 {host}:{port} ({tcp.get('detail') or tcp.get('status')})。"
        hints.append("请检查本机与手机端 Tailscale 状态及网络连通性。")

    return {
        "ok": (reachable is True) or (code == "route_ok_probe_skipped"),
        "code": code,
        "target": f"{host}:{port}",
        "summary": summary,
        "hints": hints,
        "tun_route_conflict": tun_route_conflict,
        "proxy_tun_active": proxy_tun_active,
        "has_fake_ip": has_fake_ip,
        "proxy_tun_adapters": proxy_tun_adapters,
        "tailscale_up": tailscale_up,
        "tailscale_has_ip": tailscale_has_ip,
        "tailscale_adapters": tailscale_adapters,
        "route_for_target": primary_route,
        "route_hits_tailscale": route_hits_tailscale,
        "tcp_probe": tcp,
        **({"collect_error": snapshot["collect_error"]} if snapshot.get("collect_error") else {}),
    }


def diagnose_tailscale_route(
    host: str,
    port: int = 8022,
    *,
    probe_timeout: float = 2.5,
    skip_tcp_probe: bool = False,
) -> dict[str, Any]:
    """执行完整的 Tailscale 路由与 TUN 代理冲突自检。"""
    snap = _collect_windows_network_snapshot(host) if os.name == "nt" else {"adapters": [], "routes": []}
    tcp = None if skip_tcp_probe else probe_tcp(host, port, timeout=probe_timeout)
    return analyze_network_snapshot(snap, host=host, port=port, tcp_result=tcp)
