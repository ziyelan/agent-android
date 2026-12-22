from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

from lxml import etree
from PIL import Image, ImageDraw, ImageFont

from .net_diag import diagnose_tailscale_route
from .remote_transport import (
    PHONE_REMOTE_BIN,
    RemoteDeviceConfig,
    RemoteTransportError,
    TailscaleRemoteClient,
    load_remote_devices,
    resolve_remote_device,
)

# 默认路径与状态目录
BASE_DIR = Path(__file__).resolve().parent
STATE_DIR = Path(
    os.environ.get("AGENT_ANDROID_HOME", str(Path.home() / ".agent-android" / "state"))
).expanduser()
STATE_DIR.mkdir(parents=True, exist_ok=True)


def get_adb_path() -> str:
    env_adb = os.environ.get("AGENT_ANDROID_ADB") or os.environ.get("ADBUTILS_ADB_PATH")
    if env_adb and Path(env_adb).expanduser().exists():
        return str(Path(env_adb).expanduser())
    which_adb = shutil.which("adb")
    if which_adb:
        return which_adb
    candidates = [
        Path.home() / "AppData" / "Local" / "Android" / "Sdk" / "platform-tools" / "adb.exe",
        Path.home() / "Library" / "Android" / "sdk" / "platform-tools" / "adb",
        Path.home() / "Android" / "Sdk" / "platform-tools" / "adb",
    ]
    for cand in candidates:
        if cand.exists():
            return str(cand)
    return "adb"


ADB_BIN = get_adb_path()
os.environ.setdefault("ADBUTILS_ADB_PATH", ADB_BIN)


@dataclass
class DeviceInfo:
    serial: str
    state: str
    model: str = ""
    product: str = ""
    device: str = ""
    transport: str = "usb"
    endpoint: str = ""
    remote_fallback: str = ""


@dataclass
class UiNode:
    ref: str
    role: str
    label: str
    res_id: str
    class_name: str
    package: str
    bounds: list[int]  # [x1, y1, x2, y2]
    center: list[int]  # [cx, cy]
    flags: list[str] = field(default_factory=list)
    clickable: bool = False
    editable: bool = False
    scrollable: bool = False
    checkable: bool = False
    checked: bool = False
    enabled: bool = True

    def compact_line(self) -> str:
        parts = [f"{self.ref} [{self.role}]"]
        if self.label:
            clean = self.label.replace("\n", " ").strip()
            if len(clean) > 64:
                clean = clean[:61] + "..."
            parts.append(f'"{clean}"')
        if self.res_id:
            parts.append(f"id={self.res_id}")
        if self.flags:
            parts.append(f"({','.join(self.flags)})")
        parts.append(f"@({self.center[0]},{self.center[1]})")
        return " ".join(parts)


@dataclass
class SnapshotResult:
    serial: str
    model: str
    locale: str
    screen_size: list[int]
    package: str
    activity: str
    backend: str
    elapsed_ms: int
    raw_node_count: int
    nodes: list[UiNode]
    timestamp: float
    diff_lines: list[str] = field(default_factory=list)
    transport: str = "usb"

    def format_text(self, include_diff: bool = False) -> str:
        header = (
            f"Device: {self.serial}"
            + (f" ({self.model})" if self.model else "")
            + (f" | Locale: {self.locale}" if self.locale else "")
            + f" | Screen: {self.screen_size[0]}x{self.screen_size[1]}"
            + f" | Transport: {self.transport}"
            + f" | Backend: {self.backend} ({self.elapsed_ms}ms)\n"
            f"App: {self.package or 'unknown'} / {self.activity or 'unknown'}\n"
            f"Nodes: {len(self.nodes)} kept / {self.raw_node_count} raw"
        )
        if include_diff and self.diff_lines:
            body = "\n".join(self.diff_lines)
            return f"{header}\n--- DIFF vs previous snapshot ---\n{body}"
        if not self.nodes:
            return f"{header}\n(无可用无障碍控件，请调用 som/screenshot 走带红框视觉兜底)"
        body = "\n".join(n.compact_line() for n in self.nodes)
        return f"{header}\n{body}"


BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
KEY_MAP = {
    "home": "3",
    "back": "4",
    "call": "5",
    "endcall": "6",
    "up": "19",
    "down": "20",
    "left": "21",
    "right": "22",
    "center": "23",
    "volume_up": "24",
    "volume_down": "25",
    "power": "26",
    "camera": "27",
    "clear": "28",
    "tab": "61",
    "space": "62",
    "enter": "66",
    "delete": "67",
    "backspace": "67",
    "menu": "82",
    "search": "84",
    "recent": "187",
    "app_switch": "187",
    "wakeup": "224",
    "sleep": "223",
    "paste": "279",
    "copy": "278",
    "cut": "277",
}

ROLE_MAP = {
    "EditText": "input",
    "AutoCompleteTextView": "input",
    "MultiAutoCompleteTextView": "input",
    "Button": "button",
    "MaterialButton": "button",
    "ImageButton": "icon_btn",
    "FloatingActionButton": "fab",
    "Switch": "switch",
    "SwitchCompat": "switch",
    "MaterialSwitch": "switch",
    "CheckBox": "checkbox",
    "RadioButton": "radio",
    "ToggleButton": "toggle",
    "SeekBar": "slider",
    "TextView": "text",
    "ImageView": "icon",
    "RecyclerView": "list",
    "ListView": "list",
    "ScrollView": "scroll",
    "NestedScrollView": "scroll",
    "HorizontalScrollView": "hscroll",
    "WebView": "webview",
    "Tab": "tab",
}


class AndroidAgent:
    """Android 语义控制核心：无障碍控件树 @eN 引用 + 中文语义输入 + 带编号红框 SoM 截图兜底。"""

    def __init__(self) -> None:
        self._u2_cache: dict[str, Any] = {}
        self._locale_cache: dict[str, str] = {}
        self._u2_timers: dict[str, threading.Timer] = {}
        self._u2_lock = threading.Lock()

    # ---------------- ADB & 设备路由 ----------------

    def _adb(
        self,
        args: list[str],
        serial: Optional[str] = None,
        timeout: float = 15.0,
        binary: bool = False,
    ) -> subprocess.CompletedProcess:
        cmd = [ADB_BIN]
        if serial:
            cmd += ["-s", serial]
        cmd += args
        return subprocess.run(
            cmd,
            capture_output=True,
            text=not binary,
            encoding=None if binary else "utf-8",
            errors=None if binary else "replace",
            timeout=timeout,
        )

    def list_devices(self, include_remote: bool = True) -> list[DeviceInfo]:
        res = self._adb(["devices", "-l"], timeout=8.0)
        devices: list[DeviceInfo] = []
        remote_cfgs = load_remote_devices() if include_remote else []
        usb_serials: set[str] = set()

        for line in res.stdout.splitlines()[1:]:
            line = line.strip()
            if not line:
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            serial, state = parts[0], parts[1]
            meta: dict[str, str] = {}
            for tok in parts[2:]:
                if ":" in tok:
                    k, v = tok.split(":", 1)
                    meta[k] = v
            matched_remote = next((r for r in remote_cfgs if r.serial.lower() == serial.lower()), None)
            usb_serials.add(serial.lower())
            devices.append(
                DeviceInfo(
                    serial=serial,
                    state=state,
                    model=meta.get("model", ""),
                    product=meta.get("product", ""),
                    device=meta.get("device", ""),
                    transport="usb",
                    endpoint=f"adb:{serial}",
                    remote_fallback=matched_remote.endpoint() if matched_remote else "",
                )
            )

        if include_remote:
            for r in remote_cfgs:
                if r.serial.lower() not in usb_serials:
                    devices.append(
                        DeviceInfo(
                            serial=r.serial,
                            state="remote_configured",
                            model=r.model,
                            product="",
                            device=",".join(r.aliases[:2]),
                            transport="tailscale_ssh",
                            endpoint=r.endpoint(),
                            remote_fallback=r.endpoint(),
                        )
                    )
        return devices

    @staticmethod
    def _normalize_transport(transport: Optional[str]) -> str:
        t = (transport or os.environ.get("AGENT_ANDROID_TRANSPORT") or "auto").strip().lower()
        if t in ("remote", "tailscale", "tailscale_ssh", "wireless", "ssh"):
            return "remote"
        if t == "usb":
            return "usb"
        return "auto"

    @staticmethod
    def _is_usb_disconnect_error(err: Exception) -> bool:
        msg = str(err).lower()
        markers = (
            "not found",
            "offline",
            "closed",
            "broken pipe",
            "unauthorized",
            "no devices",
            "未检测到在线的 android 设备",
        )
        return any(m in msg for m in markers)

    def resolve_device(self, device: Optional[str] = None) -> DeviceInfo:
        devices = self.list_devices(include_remote=False)
        online = [d for d in devices if d.state == "device"]
        if not online:
            raise RuntimeError(
                f"未检测到在线的 USB Android 设备（adb={ADB_BIN}）。当前列表: {[asdict(d) for d in devices]}"
            )
        target = device or os.environ.get("AGENT_ANDROID_DEVICE")
        if target:
            t_low = target.lower()
            for d in online:
                if d.serial.lower() == t_low:
                    return d
            matches = [
                d
                for d in online
                if t_low in d.serial.lower()
                or t_low in d.model.lower()
                or t_low in d.product.lower()
                or t_low in d.device.lower()
            ]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise RuntimeError(
                    f"设备标识 '{target}' 匹配到多台 USB 设备，请指定完整 serial: {[d.serial for d in matches]}"
                )
            raise RuntimeError(
                f"未找到匹配 '{target}' 的在线 USB 设备。可用设备: {[(d.serial, d.model) for d in online]}"
            )
        if len(online) == 1:
            return online[0]
        raise RuntimeError(
            "检测到多台在线 USB 设备，请传入 device 参数（serial 或型号关键词，如 pixel / samsung）或设置 AGENT_ANDROID_DEVICE: "
            + ", ".join(f"{d.serial}({d.model})" for d in online)
        )

    def resolve_route(
        self,
        device: Optional[str] = None,
        transport: Optional[str] = None,
    ) -> tuple[str, DeviceInfo | RemoteDeviceConfig, Optional[str]]:
        """统一路由决策：auto 模式下优先 USB，USB 不可用时自动故障转移到 Tailscale SSH。"""
        mode = self._normalize_transport(transport)
        if mode == "usb":
            return "usb", self.resolve_device(device), None

        if mode == "remote":
            rcfg = resolve_remote_device(device)
            if rcfg is None:
                raise RuntimeError(f"未找到匹配 '{device or 'default'}' 的 Tailscale 无线设备配置（remote_devices.json）。")
            return "tailscale_ssh", rcfg, None

        # auto 模式：先试 USB，失败则自动故障转移到 Tailscale SSH
        try:
            usb_dev = self.resolve_device(device)
            return "usb", usb_dev, None
        except RuntimeError as usb_err:
            rcfg = resolve_remote_device(device)
            if rcfg is not None:
                return "tailscale_ssh", rcfg, f"usb_unavailable: {usb_err}"
            raise usb_err

    def _dispatch(
        self,
        *,
        device: Optional[str],
        transport: Optional[str],
        usb_fn,
        remote_fn,
    ):
        mode = self._normalize_transport(transport)
        route, target_obj, failover_reason = self.resolve_route(device=device, transport=mode)
        if route == "tailscale_ssh":
            assert isinstance(target_obj, RemoteDeviceConfig)
            res = remote_fn(target_obj)
            if isinstance(res, dict):
                res.setdefault("transport", "tailscale_ssh")
                res.setdefault("endpoint", target_obj.endpoint())
                if failover_reason:
                    res["failover_from"] = "usb"
            return res

        assert isinstance(target_obj, DeviceInfo)
        try:
            res = usb_fn(target_obj)
            if isinstance(res, dict):
                res.setdefault("transport", "usb")
            return res
        except Exception as e:
            if mode == "auto" and self._is_usb_disconnect_error(e):
                rcfg = resolve_remote_device(device or target_obj.serial)
                if rcfg is not None:
                    res = remote_fn(rcfg)
                    if isinstance(res, dict):
                        res.setdefault("transport", "tailscale_ssh")
                        res.setdefault("endpoint", rcfg.endpoint())
                        res["failover_from"] = "usb"
                        res["failover_reason"] = str(e)[:200]
                    return res
            raise

    def get_current_info(
        self,
        device: Optional[str] = None,
        transport: Optional[str] = None,
    ) -> dict[str, Any]:
        """统一获取前台状态（支持 USB / Tailscale 无线自动路由）。"""
        def _usb(d: DeviceInfo) -> dict[str, Any]:
            pkg, act = self.get_current_app(d.serial)
            w, h = self.get_screen_size(d.serial)
            return {
                "serial": d.serial,
                "model": d.model,
                "locale": self.get_locale(d.serial),
                "package": pkg,
                "activity": act,
                "screen_size": [w, h],
                "wakefulness": self.get_wakefulness(d.serial),
                "transport": "usb",
            }

        def _remote(rcfg: RemoteDeviceConfig) -> dict[str, Any]:
            client = TailscaleRemoteClient(rcfg)
            data = client.exec_json(["current"])
            data.setdefault("serial", rcfg.serial)
            data.setdefault("model", rcfg.model)
            return data

        return self._dispatch(device=device, transport=transport, usb_fn=_usb, remote_fn=_remote)

    def net_check(
        self,
        device: Optional[str] = None,
        skip_tcp_probe: bool = False,
    ) -> dict[str, Any]:
        """检查 USB 在线状态、Tailscale 路由与本机 TUN 代理冲突自检。"""
        usb_devices = [asdict(d) for d in self.list_devices(include_remote=False) if d.state == "device"]
        rcfg = resolve_remote_device(device)
        if rcfg is None:
            return {
                "ok": False,
                "error": f"未找到匹配 '{device or 'default'}' 的无线设备配置",
                "usb_online_count": len(usb_devices),
                "usb_devices": usb_devices,
            }
        diag = diagnose_tailscale_route(rcfg.host, rcfg.port, skip_tcp_probe=skip_tcp_probe)
        return {
            "device": {
                "serial": rcfg.serial,
                "model": rcfg.model,
                "endpoint": rcfg.endpoint(),
                "key_exists": Path(rcfg.key_file).exists() if rcfg.key_file else False,
            },
            "usb_online_count": len(usb_devices),
            "usb_online_serials": [d["serial"] for d in usb_devices],
            "recommended_transport": "usb" if any(d["serial"] == rcfg.serial for d in usb_devices) else ("tailscale_ssh" if diag["ok"] else "unavailable"),
            **diag,
        }

    def phone_remote_cmd(
        self,
        command: str,
        args: Optional[list[str]] = None,
        *,
        device: Optional[str] = None,
        transport: Optional[str] = None,
        stdin_text: Optional[str] = None,
        timeout: float = 25.0,
    ) -> dict[str, Any]:
        """双通道统一执行 phone-remote 诊断/只读子命令（USB 走 su -c 直调机内网关，无线走 Tailscale SSH）。"""
        cmd_tokens = [command, *(args or [])]

        def _usb(d: DeviceInfo) -> dict[str, Any]:
            import shlex
            inner = f"{PHONE_REMOTE_BIN} " + " ".join(shlex.quote(str(a)) for a in cmd_tokens)
            escaped = inner.replace("'", "'\\''")
            proc = subprocess.run(
                [ADB_BIN, "-s", d.serial, "shell", f"su -c '{escaped}'"],
                input=stdin_text.encode("utf-8") if stdin_text is not None else None,
                capture_output=True,
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            stdout = proc.stdout.decode("utf-8", errors="replace").strip()
            stderr = proc.stderr.decode("utf-8", errors="replace").strip()
            if stdout:
                try:
                    parsed = json.loads(stdout)
                    if isinstance(parsed, dict):
                        parsed.setdefault("transport", "usb_phone_remote")
                        return parsed
                except json.JSONDecodeError:
                    pass
            return {
                "ok": proc.returncode == 0,
                "returncode": proc.returncode,
                "transport": "usb_phone_remote",
                "output": stdout,
                "stderr": stderr,
            }

        def _remote(rcfg: RemoteDeviceConfig) -> dict[str, Any]:
            client = TailscaleRemoteClient(rcfg)
            return client.exec_json(cmd_tokens, stdin_text=stdin_text, timeout=timeout)

        return self._dispatch(device=device, transport=transport, usb_fn=_usb, remote_fn=_remote)

    def _schedule_u2_idle_release(self, serial: str, delay: float = 20.0) -> None:
        """20 秒无操作自动停止手机端 u2.jar，释放 UiAutomation（避免常驻导致硬件音量键被 A11yInputFilter 拦截）。"""
        with self._u2_lock:
            old = self._u2_timers.pop(serial, None)
            if old is not None:
                old.cancel()

            def _release() -> None:
                with self._u2_lock:
                    self._u2_timers.pop(serial, None)
                    self._u2_cache.pop(serial, None)
                try:
                    self._adb(["shell", "pkill -f com.wetest.uia2.Main 2>/dev/null || true"], serial=serial, timeout=5.0)
                except Exception:
                    pass

            t = threading.Timer(delay, _release)
            t.daemon = True
            self._u2_timers[serial] = t
            t.start()

    def _get_u2(self, serial: str):
        self._schedule_u2_idle_release(serial)
        if serial in self._u2_cache:
            return self._u2_cache[serial]
        import uiautomator2 as u2

        d = u2.connect(serial)
        self._u2_cache[serial] = d
        return d

    def _drop_u2(self, serial: str) -> None:
        self._u2_cache.pop(serial, None)

    # ---------------- 状态与系统信息（绕开 Android 17 d.info 崩溃） ----------------

    def get_screen_size(self, serial: str) -> list[int]:
        try:
            d = self._get_u2(serial)
            w, h = d.window_size()
            if w > 0 and h > 0:
                return [int(w), int(h)]
        except Exception:
            pass
        res = self._adb(["shell", "wm", "size"], serial=serial, timeout=5.0)
        matches = re.findall(r"(\d+)x(\d+)", res.stdout)
        if matches:
            w, h = matches[-1]
            return [int(w), int(h)]
        return [1080, 2400]

    def get_current_app(self, serial: str) -> tuple[str, str]:
        """毫秒级获取前台包名与 Activity（实测 Android 17 ~0.16s，比 u2.app_current() 快 60 倍）。"""
        res = self._adb(["shell", "dumpsys", "activity", "activities"], serial=serial, timeout=5.0)
        text = res.stdout
        patterns = [
            r"topResumedActivity=ActivityRecord\{[^ ]+ [^ ]+ ([^/]+)/([^ }]+)",
            r"mResumedActivity:\s*ActivityRecord\{[^ ]+ [^ ]+ ([^/]+)/([^ }]+)",
            r"ResumedActivity:\s*ActivityRecord\{[^ ]+ [^ ]+ ([^/]+)/([^ }]+)",
        ]
        for pat in patterns:
            m = re.search(pat, text)
            if m:
                return m.group(1), m.group(2)
        res2 = self._adb(["shell", "dumpsys", "window", "windows"], serial=serial, timeout=5.0)
        m2 = re.search(r"mCurrentFocus=Window\{[^ ]+ [^ ]+ ([^/]+)/([^ }]+)", res2.stdout)
        if m2:
            return m2.group(1), m2.group(2)
        return "", ""

    def get_wakefulness(self, serial: str) -> str:
        res = self._adb(["shell", "dumpsys", "power"], serial=serial, timeout=5.0)
        m = re.search(r"mWakefulness=(\w+)", res.stdout)
        return m.group(1) if m else "Unknown"

    def get_locale(self, serial: str) -> str:
        if serial in self._locale_cache:
            return self._locale_cache[serial]
        res = self._adb(["shell", "getprop", "persist.sys.locale"], serial=serial, timeout=4.0)
        loc = res.stdout.strip()
        if not loc:
            res2 = self._adb(["shell", "getprop", "ro.product.locale"], serial=serial, timeout=4.0)
            loc = res2.stdout.strip()
        self._locale_cache[serial] = loc
        return loc

    def ensure_awake(self, serial: str) -> None:
        if self.get_wakefulness(serial).lower() in ("asleep", "dozing"):
            self._adb(["shell", "input", "keyevent", "224"], serial=serial, timeout=5.0)
            time.sleep(0.3)

    # ---------------- 控件树抓取与精简解析 ----------------

    def _dump_xml(self, serial: str) -> tuple[str, str]:
        """优先 uiautomator2 毫秒级抓取，失败自动降级 adb 原生 uiautomator dump。"""
        try:
            d = self._get_u2(serial)
            xml = d.dump_hierarchy(compressed=False)
            if xml and "<hierarchy" in xml:
                return xml, "uiautomator2"
        except Exception:
            self._drop_u2(serial)
            try:
                d = self._get_u2(serial)
                xml = d.dump_hierarchy(compressed=False)
                if xml and "<hierarchy" in xml:
                    return xml, "uiautomator2"
            except Exception:
                pass

        # 二级降级：原生 adb shell uiautomator dump
        remote = "/data/local/tmp/_agent_android_dump.xml"
        self._adb(["shell", f"uiautomator dump {remote}"], serial=serial, timeout=15.0)
        res = self._adb(["shell", f"cat {remote} && rm -f {remote}"], serial=serial, timeout=10.0)
        if "<hierarchy" in res.stdout:
            return res.stdout, "adb_fallback"
        raise RuntimeError(f"控件树抓取失败（u2 与原生 dump 均未返回有效 XML）: {res.stderr[:200]}")

    @staticmethod
    def _parse_bounds(raw: str) -> Optional[list[int]]:
        m = BOUNDS_RE.match(raw or "")
        if not m:
            return None
        x1, y1, x2, y2 = (int(m.group(i)) for i in range(1, 5))
        if x2 <= x1 or y2 <= y1:
            return None
        return [x1, y1, x2, y2]

    @staticmethod
    def _short_res_id(res_id: str) -> str:
        if not res_id:
            return ""
        if ":id/" in res_id:
            return res_id.split(":id/", 1)[1]
        if "/" in res_id:
            return res_id.split("/", 1)[1]
        return res_id

    @staticmethod
    def _short_role(class_name: str, editable: bool, checkable: bool, scrollable: bool) -> str:
        short = class_name.rsplit(".", 1)[-1] if class_name else "View"
        if editable:
            return "input"
        if short in ROLE_MAP:
            return ROLE_MAP[short]
        if checkable:
            return "toggle"
        if scrollable:
            return "scroll"
        return short.lower()

    @staticmethod
    def _collect_descendant_text(elem: etree._Element, limit: int = 3) -> str:
        texts: list[str] = []
        for sub in elem.iter():
            if sub is elem:
                continue
            t = (sub.get("text") or "").strip()
            cd = (sub.get("content-desc") or "").strip()
            val = t or cd
            if val and val not in texts:
                texts.append(val)
                if len(texts) >= limit:
                    break
        return " | ".join(texts)

    def _parse_nodes(
        self,
        xml_str: str,
        screen_w: int,
        screen_h: int,
        interactive_only: bool = False,
        include_systemui: bool = False,
    ) -> tuple[list[UiNode], int]:
        parser = etree.XMLParser(recover=True)
        root = etree.fromstring(xml_str.encode("utf-8", errors="ignore"), parser=parser)
        all_elems = root.findall(".//node")
        raw_count = len(all_elems)

        kept: list[UiNode] = []
        seen_signatures: set[tuple[int, int, int, int, str]] = set()
        consumed_by_clickable_parent: set[int] = set()

        for elem in all_elems:
            if id(elem) in consumed_by_clickable_parent:
                continue

            pkg = elem.get("package") or ""
            if not include_systemui and pkg == "com.android.systemui":
                # 若整个屏幕只有 systemui（如通知栏/锁屏/快捷开关），后面会自动放开
                continue

            bounds = self._parse_bounds(elem.get("bounds") or "")
            if not bounds:
                continue
            x1, y1, x2, y2 = bounds
            # 过滤完全在屏幕外的元素
            if x2 <= 0 or y2 <= 0 or x1 >= screen_w or y1 >= screen_h:
                continue
            bw, bh = x2 - x1, y2 - y1
            # 过滤覆盖全屏的无文本背景容器
            is_fullscreen = bw >= screen_w * 0.96 and bh >= screen_h * 0.92

            text = (elem.get("text") or "").strip()
            desc = (elem.get("content-desc") or "").strip()
            res_id = self._short_res_id(elem.get("resource-id") or "")
            cls = elem.get("class") or ""

            clickable = elem.get("clickable") == "true"
            long_clickable = elem.get("long-clickable") == "true"
            checkable = elem.get("checkable") == "true"
            checked = elem.get("checked") == "true"
            scrollable = elem.get("scrollable") == "true"
            enabled = elem.get("enabled") != "false"
            focused = elem.get("focused") == "true"
            selected = elem.get("selected") == "true"
            password = elem.get("password") == "true"
            editable = (
                "EditText" in cls
                or "AutoCompleteTextView" in cls
                or elem.get("editable") == "true"
            )

            label = text or desc
            is_interactive = clickable or long_clickable or checkable or editable

            # 如果这是可点击容器且自身没有文本，但子孙里没有独立可点击控件，则把子孙文本聚合上来并折叠子孙
            if clickable and not label and not is_fullscreen:
                has_clickable_child = any(
                    (c.get("clickable") == "true" or "EditText" in (c.get("class") or "") or c.get("checkable") == "true")
                    for c in elem.iter()
                    if c is not elem
                )
                if not has_clickable_child:
                    agg = self._collect_descendant_text(elem)
                    if agg:
                        label = agg
                        for c in elem.iter():
                            if c is not elem:
                                consumed_by_clickable_parent.add(id(c))

            if is_fullscreen and not label and not editable:
                continue

            if interactive_only:
                if not (is_interactive or scrollable):
                    continue
            else:
                if not (is_interactive or label or scrollable):
                    continue

            # 避免滚动容器吞掉太多无意义条目：只保留有 id 或确实需要标注的 scroll 容器
            if scrollable and not is_interactive and not label and not res_id:
                continue

            sig = (x1, y1, x2, y2, label)
            if sig in seen_signatures:
                continue
            seen_signatures.add(sig)

            flags: list[str] = []
            if clickable:
                flags.append("click")
            if long_clickable and not clickable:
                flags.append("long")
            if editable:
                flags.append("edit")
            if checkable:
                flags.append("checked" if checked else "unchecked")
            if scrollable:
                flags.append("scroll")
            if focused:
                flags.append("focused")
            if selected:
                flags.append("selected")
            if password:
                flags.append("pwd")
            if not enabled:
                flags.append("disabled")

            cx = max(0, min(screen_w - 1, (x1 + x2) // 2))
            cy = max(0, min(screen_h - 1, (y1 + y2) // 2))
            role = self._short_role(cls, editable, checkable, scrollable)
            kept.append(
                UiNode(
                    ref=f"@e{len(kept) + 1}",
                    role=role,
                    label=label,
                    res_id=res_id,
                    class_name=cls,
                    package=pkg,
                    bounds=bounds,
                    center=[cx, cy],
                    flags=flags,
                    clickable=clickable,
                    editable=editable,
                    scrollable=scrollable,
                    checkable=checkable,
                    checked=checked,
                    enabled=enabled,
                )
            )

        # 若过滤掉 systemui 后完全没有节点（如正在拉下通知栏/锁屏），自动包含 systemui 再解析一次
        if not kept and not include_systemui and raw_count > 0:
            return self._parse_nodes(
                xml_str, screen_w, screen_h, interactive_only=interactive_only, include_systemui=True
            )
        return kept, raw_count

    # ---------------- 状态持久化与 Diff ----------------

    def _state_file(self, serial: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", serial)
        return STATE_DIR / f"state_{safe}.json"

    def _load_state(self, serial: str) -> Optional[dict[str, Any]]:
        fp = self._state_file(serial)
        if not fp.exists():
            return None
        try:
            return json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            return None

    def _save_state(self, snap: SnapshotResult) -> None:
        fp = self._state_file(snap.serial)
        prev = self._load_state(snap.serial)
        payload = {
            "serial": snap.serial,
            "model": snap.model,
            "screen_size": snap.screen_size,
            "package": snap.package,
            "activity": snap.activity,
            "timestamp": snap.timestamp,
            "nodes": [asdict(n) for n in snap.nodes],
            "prev_lines": prev.get("current_lines", []) if prev else [],
            "current_lines": [n.compact_line() for n in snap.nodes],
        }
        fp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def _remote_snapshot(
        self,
        rcfg: RemoteDeviceConfig,
        *,
        interactive_only: bool = False,
        include_systemui: bool = False,
        diff: bool = False,
    ) -> SnapshotResult:
        client = TailscaleRemoteClient(rcfg)
        cmd = ["snapshot", "--json"]
        if interactive_only:
            cmd.append("-i")
        if include_systemui:
            cmd.append("--systemui")
        if diff:
            cmd.append("--diff")
        data = client.exec_json(cmd, timeout=25.0)
        nodes: list[UiNode] = []
        for item in data.get("nodes") or []:
            nodes.append(
                UiNode(
                    ref=str(item.get("ref", "")),
                    role=str(item.get("role", "view")),
                    label=str(item.get("label", "")),
                    res_id=str(item.get("res_id", "")),
                    class_name=str(item.get("class_name", "")),
                    package=str(item.get("package", "")),
                    bounds=list(item.get("bounds") or [0, 0, 0, 0]),
                    center=list(item.get("center") or [0, 0]),
                    flags=list(item.get("flags") or []),
                    clickable=bool(item.get("clickable", False)),
                    editable=bool(item.get("editable", False)),
                    scrollable=bool(item.get("scrollable", False)),
                    checkable=bool(item.get("checkable", False)),
                    checked=bool(item.get("checked", False)),
                    enabled=bool(item.get("enabled", True)),
                )
            )
        snap = SnapshotResult(
            serial=str(data.get("serial") or rcfg.serial),
            model=str(data.get("model") or rcfg.model),
            locale=str(data.get("locale") or ""),
            screen_size=list(data.get("screen_size") or [1080, 2404]),
            package=str(data.get("package") or ""),
            activity=str(data.get("activity") or ""),
            backend=str(data.get("backend") or "phone-remote"),
            elapsed_ms=int(data.get("elapsed_ms") or 0),
            raw_node_count=int(data.get("raw_node_count") or len(nodes)),
            nodes=nodes,
            timestamp=time.time(),
            diff_lines=list(data.get("diff_lines") or []),
            transport="tailscale_ssh",
        )
        self._save_state(snap)
        return snap

    def snapshot(
        self,
        device: Optional[str] = None,
        interactive_only: bool = False,
        include_systemui: bool = False,
        diff: bool = False,
        transport: Optional[str] = None,
    ) -> SnapshotResult:
        def _usb(dev: DeviceInfo) -> SnapshotResult:
            t0 = time.perf_counter()
            screen_w, screen_h = self.get_screen_size(dev.serial)
            locale = self.get_locale(dev.serial)
            pkg, act = self.get_current_app(dev.serial)
            xml_str, backend = self._dump_xml(dev.serial)
            nodes, raw_count = self._parse_nodes(
                xml_str,
                screen_w,
                screen_h,
                interactive_only=interactive_only,
                include_systemui=include_systemui,
            )
            elapsed_ms = int((time.perf_counter() - t0) * 1000)

            diff_lines: list[str] = []
            if diff:
                def _strip_ref(line: str) -> str:
                    return line.split(" ", 1)[1] if line.startswith("@e") and " " in line else line

                prev = self._load_state(dev.serial)
                prev_lines = prev.get("current_lines", []) if prev else []
                prev_sigs = {_strip_ref(l) for l in prev_lines}
                curr_lines = [n.compact_line() for n in nodes]
                curr_sigs = {_strip_ref(l) for l in curr_lines}
                for line in curr_lines:
                    if _strip_ref(line) not in prev_sigs:
                        diff_lines.append(f"+ {line}")
                for line in prev_lines:
                    if _strip_ref(line) not in curr_sigs:
                        diff_lines.append(f"- {line}")
                if not diff_lines:
                    diff_lines.append("(页面无控件变化)")

            snap = SnapshotResult(
                serial=dev.serial,
                model=dev.model,
                locale=locale,
                screen_size=[screen_w, screen_h],
                package=pkg,
                activity=act,
                backend=backend,
                elapsed_ms=elapsed_ms,
                raw_node_count=raw_count,
                nodes=nodes,
                timestamp=time.time(),
                diff_lines=diff_lines,
                transport="usb",
            )
            self._save_state(snap)
            return snap

        return self._dispatch(
            device=device,
            transport=transport,
            usb_fn=_usb,
            remote_fn=lambda rcfg: self._remote_snapshot(
                rcfg,
                interactive_only=interactive_only,
                include_systemui=include_systemui,
                diff=diff,
            ),
        )

    # ---------------- 截图与带编号红框 SoM 兜底 ----------------

    def _capture_image(self, serial: str) -> Image.Image:
        try:
            d = self._get_u2(serial)
            img = d.screenshot()
            if img is not None:
                return img.convert("RGB")
        except Exception:
            pass
        res = self._adb(["exec-out", "screencap", "-p"], serial=serial, timeout=10.0, binary=True)
        if not res.stdout:
            raise RuntimeError(f"截图失败: {res.stderr}")
        from io import BytesIO

        return Image.open(BytesIO(res.stdout)).convert("RGB")

    @staticmethod
    def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        candidates = [
            r"C:\Windows\Fonts\arialbd.ttf",
            r"C:\Windows\Fonts\segoeui.ttf",
            r"C:\Windows\Fonts\msyhbd.ttc",
            r"C:\Windows\Fonts\arial.ttf",
        ]
        for path in candidates:
            if Path(path).exists():
                try:
                    return ImageFont.truetype(path, size=size)
                except Exception:
                    continue
        return ImageFont.load_default()

    def screenshot(
        self,
        device: Optional[str] = None,
        output_path: Optional[str] = None,
        som: bool = True,
        refresh_snapshot: bool = True,
        interactive_only: bool = True,
        max_width: int = 720,
        transport: Optional[str] = None,
    ) -> dict[str, Any]:
        """截图；som=True 时绘制高对比度编号红框（@e1/@e2）作为视觉兜底（支持 USB / Tailscale 无线自动路由）。"""
        def _remote(rcfg: RemoteDeviceConfig) -> dict[str, Any]:
            client = TailscaleRemoteClient(rcfg)
            cmd = ["som", "--base64"]
            if not som:
                cmd.append("--raw")
            data = client.exec_json(cmd, timeout=30.0)
            return client.save_som_png(data, state_dir=STATE_DIR, output_path=output_path, som=som)

        def _usb(dev: DeviceInfo) -> dict[str, Any]:
            t0 = time.perf_counter()
            snap: Optional[SnapshotResult] = None
            nodes: list[UiNode] = []
            if som:
                if refresh_snapshot:
                    snap = self.snapshot(device=dev.serial, interactive_only=interactive_only, transport="usb")
                    nodes = snap.nodes
                else:
                    st = self._load_state(dev.serial)
                    if st and st.get("nodes"):
                        nodes = [UiNode(**n) for n in st["nodes"]]
                    else:
                        snap = self.snapshot(device=dev.serial, interactive_only=interactive_only, transport="usb")
                        nodes = snap.nodes

            img = self._capture_image(dev.serial)
            orig_w, orig_h = img.size

            scale = 1.0
            if max_width and orig_w > max_width:
                scale = max_width / float(orig_w)
                new_h = int(round(orig_h * scale))
                img = img.resize((max_width, new_h), Image.Resampling.LANCZOS)

            if som and nodes:
                draw = ImageDraw.Draw(img)
                font_size = max(13, int(round(img.width * 0.022)))
                font = self._load_font(font_size)
                placed_tags: list[tuple[int, int, int, int]] = []

                for node in nodes:
                    x1, y1, x2, y2 = [int(round(v * scale)) for v in node.bounds]
                    x1 = max(0, min(img.width - 2, x1))
                    y1 = max(0, min(img.height - 2, y1))
                    x2 = max(x1 + 1, min(img.width - 1, x2))
                    y2 = max(y1 + 1, min(img.height - 1, y2))

                    draw.rectangle([x1, y1, x2, y2], outline=(255, 36, 36), width=2)

                    tag = node.ref.lstrip("@")
                    bbox = draw.textbbox((0, 0), tag, font=font)
                    tw = bbox[2] - bbox[0]
                    th = bbox[3] - bbox[1]
                    pad_x, pad_y = 4, 2
                    bw, bh = tw + pad_x * 2, th + pad_y * 2

                    tx = max(0, min(img.width - bw, x1))
                    ty = max(0, y1 - bh) if y1 >= bh else y1

                    for _ in range(4):
                        rect = (tx, ty, tx + bw, ty + bh)
                        overlap = any(
                            not (rect[2] <= r[0] or rect[0] >= r[2] or rect[3] <= r[1] or rect[1] >= r[3])
                            for r in placed_tags
                        )
                        if not overlap:
                            break
                        if tx + bw + 2 < x2 and tx + bw * 2 < img.width:
                            tx += bw + 2
                        elif ty + bh + 2 < img.height:
                            ty += bh + 2
                        else:
                            break
                    placed_tags.append((tx, ty, tx + bw, ty + bh))

                    draw.rectangle([tx, ty, tx + bw, ty + bh], fill=(230, 25, 25))
                    draw.text((tx + pad_x, ty + pad_y - bbox[1]), tag, fill=(255, 255, 255), font=font)

            safe_serial = re.sub(r"[^A-Za-z0-9_.-]", "_", dev.serial)
            prefix = "som" if som else "shot"
            out = Path(output_path) if output_path else (STATE_DIR / f"{prefix}_{safe_serial}.png")
            out.parent.mkdir(parents=True, exist_ok=True)
            img.save(out, format="PNG", optimize=True)
            elapsed_ms = int((time.perf_counter() - t0) * 1000)

            return {
                "path": str(out.resolve()),
                "serial": dev.serial,
                "orig_size": [orig_w, orig_h],
                "image_size": [img.width, img.height],
                "som": som,
                "annotated_count": len(nodes) if som else 0,
                "elapsed_ms": elapsed_ms,
                "snapshot_text": snap.format_text() if snap else "",
                "transport": "usb",
            }

        return self._dispatch(device=device, transport=transport, usb_fn=_usb, remote_fn=_remote)

    # ---------------- 目标解析与语义交互 ----------------

    def _resolve_target(self, serial: str, target: str) -> tuple[Optional[UiNode], int, int]:
        """支持: @e3 | e3 | x,y | id:res_id | 文本模糊匹配。"""
        t = target.strip()
        # 1. 显式像素坐标 "540,1200"
        coord = re.fullmatch(r"(\d+)\s*,\s*(\d+)", t)
        if coord:
            return None, int(coord.group(1)), int(coord.group(2))

        st = self._load_state(serial)
        nodes = [UiNode(**n) for n in st.get("nodes", [])] if st else []

        # 2. 短引用 @e3 或 e3
        ref_m = re.fullmatch(r"@?(e\d+)", t, re.IGNORECASE)
        if ref_m:
            wanted = "@" + ref_m.group(1).lower()
            for n in nodes:
                if n.ref.lower() == wanted:
                    return n, n.center[0], n.center[1]
            # 没找到则自动刷一次最新快照再找（防止未先 snapshot）
            snap = self.snapshot(device=serial)
            for n in snap.nodes:
                if n.ref.lower() == wanted:
                    return n, n.center[0], n.center[1]
            raise ValueError(f"未找到引用 {wanted}，请先执行 snapshot 获取最新控件编号。")

        # 3. id:xxx 或 文本匹配（优先在当前实时快照中查找，确保准确）
        snap = self.snapshot(device=serial)
        if t.startswith("id:"):
            want_id = t[3:].strip().lower()
            for n in snap.nodes:
                if n.res_id.lower() == want_id or want_id in n.res_id.lower():
                    return n, n.center[0], n.center[1]
            raise ValueError(f"当前屏幕未找到 resource-id 匹配 '{want_id}' 的控件。")

        t_low = t.lower()
        # 精确文本优先
        for n in snap.nodes:
            if n.label.lower() == t_low:
                return n, n.center[0], n.center[1]
        # 子串模糊匹配
        for n in snap.nodes:
            if t_low in n.label.lower():
                return n, n.center[0], n.center[1]
        raise ValueError(f"当前屏幕未找到文本包含 '{target}' 的控件。")

    def click(
        self,
        target: str,
        device: Optional[str] = None,
        long_click: bool = False,
        double_click: bool = False,
        transport: Optional[str] = None,
    ) -> dict[str, Any]:
        def _remote(rcfg: RemoteDeviceConfig) -> dict[str, Any]:
            cmd = ["click", target]
            if long_click:
                cmd.append("--long")
            if double_click:
                cmd.append("--double")
            return TailscaleRemoteClient(rcfg).exec_json(cmd)

        def _usb(dev: DeviceInfo) -> dict[str, Any]:
            node, x, y = self._resolve_target(dev.serial, target)
            used = "uiautomator2"
            try:
                d = self._get_u2(dev.serial)
                if double_click:
                    d.double_click(x, y)
                elif long_click:
                    d.long_click(x, y, duration=0.8)
                else:
                    d.click(x, y)
            except Exception:
                used = "adb_input"
                if double_click:
                    self._adb(["shell", "input", "tap", str(x), str(y)], serial=dev.serial)
                    time.sleep(0.08)
                    self._adb(["shell", "input", "tap", str(x), str(y)], serial=dev.serial)
                elif long_click:
                    self._adb(["shell", "input", "swipe", str(x), str(y), str(x), str(y), "800"], serial=dev.serial)
                else:
                    self._adb(["shell", "input", "tap", str(x), str(y)], serial=dev.serial)

            return {
                "ok": True,
                "action": "double_click" if double_click else ("long_click" if long_click else "click"),
                "target": target,
                "matched": node.compact_line() if node else f"coord({x},{y})",
                "coords": [x, y],
                "backend": used,
                "transport": "usb",
            }

        return self._dispatch(device=device, transport=transport, usb_fn=_usb, remote_fn=_remote)

    def set_value(
        self,
        text: str,
        target: Optional[str] = None,
        device: Optional[str] = None,
        clear: bool = True,
        enter: bool = False,
        transport: Optional[str] = None,
    ) -> dict[str, Any]:
        """语义赋值：优先 ACTION_SET_TEXT，失败自动切剪贴板粘贴（原生支持中文，支持 USB/无线自动路由）。"""
        def _remote(rcfg: RemoteDeviceConfig) -> dict[str, Any]:
            cmd = ["set-value", "--stdin"]
            if target:
                cmd += ["-t", target]
            if not clear:
                cmd.append("--append")
            if enter:
                cmd.append("--enter")
            return TailscaleRemoteClient(rcfg).exec_json(cmd, stdin_text=text)

        def _usb(dev: DeviceInfo) -> dict[str, Any]:
            node: Optional[UiNode] = None
            x = y = -1
            if target:
                node, x, y = self._resolve_target(dev.serial, target)

            method_used = ""
            d = None
            try:
                d = self._get_u2(dev.serial)
            except Exception:
                d = None

            if d is not None and node is not None:
                try:
                    selector = None
                    if node.res_id and node.package:
                        full_id = f"{node.package}:id/{node.res_id}"
                        el = d(resourceId=full_id)
                        if el.exists:
                            selector = el
                    if selector is None and node.editable and node.class_name:
                        el = d(className=node.class_name)
                        if el.count == 1:
                            selector = el
                    if selector is not None:
                        if clear:
                            selector.set_text(text)
                        else:
                            old = selector.get_text() or ""
                            selector.set_text(old + text)
                        method_used = "u2_action_set_text"
                except Exception:
                    method_used = ""

            if not method_used and d is not None:
                try:
                    if x >= 0 and y >= 0:
                        d.click(x, y)
                        time.sleep(0.25)
                    if clear:
                        focused = d(focused=True)
                        if focused.exists:
                            try:
                                focused.set_text(text)
                                method_used = "u2_focused_set_text"
                            except Exception:
                                pass
                    if not method_used:
                        if clear:
                            self._adb(["shell", "input", "keyevent", "123"], serial=dev.serial)
                            self._adb(["shell", "input", "keycombination", "113", "29"], serial=dev.serial)
                            self._adb(["shell", "input", "keyevent", "67"], serial=dev.serial)
                        d.set_clipboard(text)
                        time.sleep(0.1)
                        self._adb(["shell", "input", "keyevent", "279"], serial=dev.serial)
                        method_used = "clipboard_paste"
                except Exception:
                    method_used = ""

            if not method_used:
                if x >= 0 and y >= 0:
                    self._adb(["shell", "input", "tap", str(x), str(y)], serial=dev.serial)
                    time.sleep(0.2)
                escaped = text.replace(" ", "%s")
                self._adb(["shell", "input", "text", escaped], serial=dev.serial)
                method_used = "adb_input_text"

            if enter:
                time.sleep(0.1)
                self._adb(["shell", "input", "keyevent", "66"], serial=dev.serial)

            return {
                "ok": True,
                "target": target or "(focused)",
                "matched": node.compact_line() if node else (f"coord({x},{y})" if x >= 0 else "focused"),
                "text_len": len(text),
                "method": method_used,
                "enter": enter,
                "transport": "usb",
            }

        return self._dispatch(device=device, transport=transport, usb_fn=_usb, remote_fn=_remote)

    def swipe(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        duration: float = 0.3,
        device: Optional[str] = None,
        transport: Optional[str] = None,
    ) -> dict[str, Any]:
        def _remote(rcfg: RemoteDeviceConfig) -> dict[str, Any]:
            cmd = ["swipe", str(x1), str(y1), str(x2), str(y2), "--duration", str(duration)]
            return TailscaleRemoteClient(rcfg).exec_json(cmd)

        def _usb(dev: DeviceInfo) -> dict[str, Any]:
            w, h = self.get_screen_size(dev.serial)
            px1 = int(x1 * w) if 0 <= x1 <= 1 else int(x1)
            py1 = int(y1 * h) if 0 <= y1 <= 1 else int(y1)
            px2 = int(x2 * w) if 0 <= x2 <= 1 else int(x2)
            py2 = int(y2 * h) if 0 <= y2 <= 1 else int(y2)
            ms = max(50, int(duration * 1000))
            self._adb(
                ["shell", "input", "swipe", str(px1), str(py1), str(px2), str(py2), str(ms)],
                serial=dev.serial,
            )
            return {"ok": True, "from": [px1, py1], "to": [px2, py2], "duration_ms": ms, "transport": "usb"}

        return self._dispatch(device=device, transport=transport, usb_fn=_usb, remote_fn=_remote)

    def scroll(
        self,
        direction: str = "down",
        steps: int = 1,
        to_text: Optional[str] = None,
        max_swipes: int = 8,
        device: Optional[str] = None,
        transport: Optional[str] = None,
    ) -> dict[str, Any]:
        """方向滚动；若指定 to_text 则边滚边查控件树直到出现目标文本。"""
        d = direction.lower()
        vectors = {
            "down": (0.5, 0.78, 0.5, 0.25),
            "up": (0.5, 0.25, 0.5, 0.78),
            "right": (0.82, 0.5, 0.18, 0.5),
            "left": (0.18, 0.5, 0.82, 0.5),
        }
        if d not in vectors:
            raise ValueError(f"direction 仅支持 {list(vectors.keys())}")

        def _remote(rcfg: RemoteDeviceConfig) -> dict[str, Any]:
            cmd = ["scroll", d]
            if to_text:
                cmd += ["--to-text", to_text, "--max-swipes", str(max_swipes)]
            elif steps > 1:
                cmd += ["--steps", str(steps)]
            return TailscaleRemoteClient(rcfg).exec_json(cmd, timeout=max(25.0, max_swipes * 4.0))

        def _usb(dev: DeviceInfo) -> dict[str, Any]:
            x1, y1, x2, y2 = vectors[d]
            if to_text:
                want = to_text.lower()
                for i in range(max_swipes + 1):
                    snap = self.snapshot(device=dev.serial, transport="usb")
                    for n in snap.nodes:
                        if want in n.label.lower():
                            return {
                                "ok": True,
                                "found": True,
                                "swipes": i,
                                "matched": n.compact_line(),
                                "ref": n.ref,
                                "transport": "usb",
                            }
                    if i < max_swipes:
                        self.swipe(x1, y1, x2, y2, duration=0.35, device=dev.serial, transport="usb")
                        time.sleep(0.35)
                return {"ok": False, "found": False, "swipes": max_swipes, "to_text": to_text, "transport": "usb"}

            for _ in range(max(1, steps)):
                self.swipe(x1, y1, x2, y2, duration=0.32, device=dev.serial, transport="usb")
                if steps > 1:
                    time.sleep(0.25)
            return {"ok": True, "direction": d, "steps": steps, "transport": "usb"}

        return self._dispatch(device=device, transport=transport, usb_fn=_usb, remote_fn=_remote)

    def press_key(
        self,
        key: str,
        device: Optional[str] = None,
        transport: Optional[str] = None,
    ) -> dict[str, Any]:
        def _remote(rcfg: RemoteDeviceConfig) -> dict[str, Any]:
            return TailscaleRemoteClient(rcfg).exec_json(["key", key])

        def _usb(dev: DeviceInfo) -> dict[str, Any]:
            k = key.strip().lower()
            code = KEY_MAP.get(k, key.strip())
            self._adb(["shell", "input", "keyevent", code], serial=dev.serial)
            return {"ok": True, "key": key, "keycode": code, "transport": "usb"}

        return self._dispatch(device=device, transport=transport, usb_fn=_usb, remote_fn=_remote)

    def wait_for(
        self,
        text: str,
        timeout: float = 10.0,
        gone: bool = False,
        interval: float = 0.35,
        device: Optional[str] = None,
        transport: Optional[str] = None,
    ) -> dict[str, Any]:
        def _remote(rcfg: RemoteDeviceConfig) -> dict[str, Any]:
            cmd = ["wait", text, "--timeout", str(int(max(1, round(timeout))))]
            if gone:
                cmd.append("--gone")
            return TailscaleRemoteClient(rcfg).exec_json(cmd, timeout=timeout + 12.0)

        def _usb(dev: DeviceInfo) -> dict[str, Any]:
            want = text.lower()
            deadline = time.time() + timeout
            attempts = 0
            while True:
                attempts += 1
                snap = self.snapshot(device=dev.serial, transport="usb")
                matched = next((n for n in snap.nodes if want in n.label.lower() or want == n.res_id.lower()), None)
                if not gone and matched is not None:
                    return {
                        "ok": True,
                        "found": True,
                        "attempts": attempts,
                        "matched": matched.compact_line(),
                        "ref": matched.ref,
                        "transport": "usb",
                    }
                if gone and matched is None:
                    return {"ok": True, "gone": True, "attempts": attempts, "transport": "usb"}
                if time.time() >= deadline:
                    return {
                        "ok": False,
                        "timeout": timeout,
                        "attempts": attempts,
                        "text": text,
                        "gone": gone,
                        "transport": "usb",
                    }
                time.sleep(interval)

        return self._dispatch(device=device, transport=transport, usb_fn=_usb, remote_fn=_remote)

    def launch_app(
        self,
        target: str,
        stop_first: bool = False,
        device: Optional[str] = None,
        transport: Optional[str] = None,
    ) -> dict[str, Any]:
        def _remote(rcfg: RemoteDeviceConfig) -> dict[str, Any]:
            cmd = ["launch", target]
            if stop_first:
                cmd.append("--stop")
            return TailscaleRemoteClient(rcfg).exec_json(cmd)

        def _usb(dev: DeviceInfo) -> dict[str, Any]:
            pkg = target.split("/", 1)[0]
            if stop_first:
                self._adb(["shell", "am", "force-stop", pkg], serial=dev.serial)
                time.sleep(0.2)
            if "/" in target:
                res = self._adb(["shell", "am", "start", "-n", target], serial=dev.serial)
            else:
                res = self._adb(
                    ["shell", "monkey", "-p", target, "-c", "android.intent.category.LAUNCHER", "1"],
                    serial=dev.serial,
                )
            return {
                "ok": res.returncode == 0,
                "target": target,
                "stdout": res.stdout.strip()[:300],
                "stderr": res.stderr.strip()[:300],
                "transport": "usb",
            }

        return self._dispatch(device=device, transport=transport, usb_fn=_usb, remote_fn=_remote)

    def clipboard(
        self,
        action: str = "get",
        text: Optional[str] = None,
        device: Optional[str] = None,
        transport: Optional[str] = None,
    ) -> dict[str, Any]:
        def _remote(rcfg: RemoteDeviceConfig) -> dict[str, Any]:
            client = TailscaleRemoteClient(rcfg)
            if action == "set":
                if text is None:
                    raise ValueError("clipboard set 必须提供 text")
                return client.exec_json(["clipboard", "set", "--stdin"], stdin_text=text)
            return client.exec_json(["clipboard", "get"])

        def _usb(dev: DeviceInfo) -> dict[str, Any]:
            last_err: Optional[Exception] = None
            for attempt in range(2):
                try:
                    d = self._get_u2(dev.serial)
                    if action == "set":
                        if text is None:
                            raise ValueError("clipboard set 必须提供 text")
                        d.set_clipboard(text)
                        return {"ok": True, "action": "set", "len": len(text), "transport": "usb"}
                    val = d.clipboard
                    return {"ok": True, "action": "get", "text": val or "", "transport": "usb"}
                except Exception as e:
                    last_err = e
                    self._drop_u2(dev.serial)
                    if attempt == 0:
                        time.sleep(0.25)
            raise RuntimeError(f"剪贴板操作失败: {last_err}")

        return self._dispatch(device=device, transport=transport, usb_fn=_usb, remote_fn=_remote)

    def shell(
        self,
        command: str,
        as_root: bool = False,
        timeout: float = 15.0,
        device: Optional[str] = None,
    ) -> dict[str, Any]:
        try:
            dev = self.resolve_device(device)
        except RuntimeError as e:
            raise RuntimeError(
                f"{e}（说明：任意 shell 仅支持 USB ADB 模式；无线模式出于安全策略仅允许受控子命令，请改用 remote/android_phone_remote 的 modules/crashlog/ls/stat/cat/find）"
            ) from e
        if as_root:
            escaped = command.replace("'", "'\\''")
            args = ["shell", f"su -c '{escaped}'"]
        else:
            args = ["shell", command]
        res = self._adb(args, serial=dev.serial, timeout=timeout)
        return {
            "ok": res.returncode == 0,
            "returncode": res.returncode,
            "stdout": res.stdout[:8000],
            "stderr": res.stderr[:2000],
            "transport": "usb",
        }
