"""Tailscale SSH (phone-remote) 无线传输适配层 + 失败自动附着 TUN 代理冲突自检。"""
from __future__ import annotations

import base64
import json
import os
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

from .net_diag import diagnose_tailscale_route

BASE_DIR = Path(__file__).resolve().parent
REPO_ROOT = BASE_DIR.parent
PHONE_REMOTE_BIN = "/data/adb/phone-bridge/phone-remote"


def _default_key_file() -> str:
    ssh_dir = Path.home() / ".ssh"
    for name in ("id_ed25519", "id_rsa"):
        cand = ssh_dir / name
        if cand.exists():
            return str(cand)
    return str(ssh_dir / "id_ed25519")


def _resolve_config_path(config_path: Optional[Path] = None) -> Path:
    if config_path is not None:
        return Path(config_path).expanduser()
    env_cfg = os.environ.get("AGENT_ANDROID_REMOTE_CONFIG", "").strip()
    if env_cfg:
        return Path(env_cfg).expanduser()
    candidates = [
        Path.cwd() / "remote_devices.json",
        REPO_ROOT / "remote_devices.json",
        Path.home() / ".agent-android" / "remote_devices.json",
    ]
    for cand in candidates:
        if cand.exists():
            return cand
    return candidates[0]


DEFAULT_CONFIG_PATH = REPO_ROOT / "remote_devices.json"
DEFAULT_KEY_FILE = _default_key_file()


@dataclass
class RemoteDeviceConfig:
    serial: str
    host: str
    port: int = 8022
    user: str = "root"
    key_file: str = DEFAULT_KEY_FILE
    model: str = ""
    aliases: list[str] = field(default_factory=list)
    connect_timeout: int = 6
    default: bool = False

    def endpoint(self) -> str:
        return f"{self.user}@{self.host}:{self.port}"

    def matches(self, query: str) -> bool:
        q = query.strip().lower()
        if not q:
            return False
        if self.serial.lower() == q or self.host.lower() == q:
            return True
        if q in self.serial.lower() or (self.model and q in self.model.lower()):
            return True
        return any(q == a.lower() or q in a.lower() for a in self.aliases)


class RemoteTransportError(RuntimeError):
    def __init__(self, message: str, *, diag: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.diag = diag


def load_remote_devices(config_path: Optional[Path] = None) -> list[RemoteDeviceConfig]:
    """从 remote_devices.json 与环境变量加载无线设备列表。"""
    cfg_file = _resolve_config_path(config_path)
    items: list[RemoteDeviceConfig] = []
    if cfg_file.exists():
        try:
            raw = json.loads(cfg_file.read_text(encoding="utf-8"))
            for d in raw.get("devices") or []:
                if not d.get("host"):
                    continue
                raw_key = str(d.get("key_file") or DEFAULT_KEY_FILE)
                items.append(
                    RemoteDeviceConfig(
                        serial=str(d.get("serial") or d["host"]),
                        host=str(d["host"]),
                        port=int(d.get("port", 8022)),
                        user=str(d.get("user", "root")),
                        key_file=str(Path(raw_key).expanduser()) if raw_key else "",
                        model=str(d.get("model", "")),
                        aliases=[str(a) for a in (d.get("aliases") or [])],
                        connect_timeout=int(d.get("connect_timeout", 6)),
                        default=bool(d.get("default", False)),
                    )
                )
        except Exception:
            pass

    # 环境变量覆盖（支持临时指定主机/端口/密钥）
    env_host = os.environ.get("AGENT_ANDROID_REMOTE_HOST", "").strip()
    if env_host:
        env_port = int(os.environ.get("AGENT_ANDROID_REMOTE_PORT", "8022"))
        env_user = os.environ.get("AGENT_ANDROID_REMOTE_USER", "root").strip() or "root"
        env_key_raw = os.environ.get("AGENT_ANDROID_REMOTE_KEY", DEFAULT_KEY_FILE).strip() or DEFAULT_KEY_FILE
        env_key = str(Path(env_key_raw).expanduser())
        env_serial = os.environ.get("AGENT_ANDROID_REMOTE_SERIAL", "").strip()
        env_model = os.environ.get("AGENT_ANDROID_REMOTE_MODEL", "").strip()
        env_aliases = [
            a.strip()
            for a in os.environ.get("AGENT_ANDROID_REMOTE_ALIASES", "").split(",")
            if a.strip()
        ]
        if items:
            items[0].host = env_host
            items[0].port = env_port
            items[0].user = env_user
            items[0].key_file = env_key
            if env_serial:
                items[0].serial = env_serial
            if env_model:
                items[0].model = env_model
            if env_aliases:
                items[0].aliases = env_aliases
        else:
            items.append(
                RemoteDeviceConfig(
                    serial=env_serial or env_host,
                    host=env_host,
                    port=env_port,
                    user=env_user,
                    key_file=env_key,
                    model=env_model,
                    aliases=env_aliases,
                    default=True,
                )
            )
    return items


def resolve_remote_device(
    device: Optional[str] = None,
    configs: Optional[list[RemoteDeviceConfig]] = None,
) -> Optional[RemoteDeviceConfig]:
    items = configs if configs is not None else load_remote_devices()
    if not items:
        return None
    target = (device or os.environ.get("AGENT_ANDROID_DEVICE") or "").strip()
    if target:
        for cfg in items:
            if cfg.matches(target):
                return cfg
        return None
    for cfg in items:
        if cfg.default:
            return cfg
    return items[0]


def _resolve_ssh_bin() -> str:
    which_ssh = shutil.which("ssh")
    if which_ssh:
        return which_ssh
    win_ssh = Path(r"C:\Windows\System32\OpenSSH\ssh.exe")
    if win_ssh.exists():
        return str(win_ssh)
    return "ssh"


def _quote_remote_cmd(args: list[str]) -> str:
    """将子命令参数安全拼接为 phone-remote SSH 命令行字符串。"""
    return " ".join(shlex.quote(str(a)) for a in args)


class TailscaleRemoteClient:
    """封装经 Tailscale SSH 对手机端 phone-remote 网关的受控调用。"""

    def __init__(self, cfg: RemoteDeviceConfig) -> None:
        self.cfg = cfg
        self.ssh_bin = _resolve_ssh_bin()

    def exec_raw(
        self,
        args: list[str],
        *,
        stdin_text: Optional[str] = None,
        timeout: float = 25.0,
    ) -> tuple[int, str, str]:
        remote_cmd = _quote_remote_cmd(args)
        ssh_cmd = [
            self.ssh_bin,
            "-p",
            str(self.cfg.port),
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            f"ConnectTimeout={self.cfg.connect_timeout}",
        ]
        if self.cfg.key_file and Path(self.cfg.key_file).exists():
            ssh_cmd += ["-i", self.cfg.key_file]
        ssh_cmd += [f"{self.cfg.user}@{self.cfg.host}", remote_cmd]

        stdin_bytes = stdin_text.encode("utf-8") if stdin_text is not None else None
        try:
            proc = subprocess.run(
                ssh_cmd,
                input=stdin_bytes,
                capture_output=True,
                timeout=max(timeout, self.cfg.connect_timeout + 4),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            stdout = proc.stdout.decode("utf-8", errors="replace")
            stderr = proc.stderr.decode("utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            diag = diagnose_tailscale_route(self.cfg.host, self.cfg.port, probe_timeout=2.0)
            hints = "；".join(diag.get("hints") or [])
            raise RemoteTransportError(
                f"Tailscale 无线调用超时 ({self.cfg.endpoint()} cmd={remote_cmd})。"
                f"【网络/TUN自检】{diag['summary']}" + (f" 建议：{hints}" if hints else ""),
                diag=diag,
            )

        if proc.returncode == 255:
            # SSH 传输层错误（连接超时、拒绝、路由不通、密钥失败等）
            diag = diagnose_tailscale_route(self.cfg.host, self.cfg.port, probe_timeout=2.0)
            hints = "；".join(diag.get("hints") or [])
            err_tail = stderr.strip()[:260]
            raise RemoteTransportError(
                f"Tailscale SSH 连接失败 ({self.cfg.endpoint()}): {err_tail}。"
                f"【网络/TUN自检】{diag['summary']}" + (f" 建议：{hints}" if hints else ""),
                diag=diag,
            )
        return proc.returncode, stdout, stderr

    def exec_json(
        self,
        args: list[str],
        *,
        stdin_text: Optional[str] = None,
        timeout: float = 25.0,
    ) -> dict[str, Any]:
        rc, out, err = self.exec_raw(args, stdin_text=stdin_text, timeout=timeout)
        text = out.strip()
        if text:
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    parsed.setdefault("transport", "tailscale_ssh")
                    parsed.setdefault("endpoint", self.cfg.endpoint())
                    if rc != 0 and "ok" not in parsed:
                        parsed["ok"] = False
                    return parsed
            except json.JSONDecodeError:
                pass
        if rc != 0:
            raise RemoteTransportError(
                f"phone-remote 执行失败 (exit={rc}, cmd={args}): {(err or out).strip()[:300]}"
            )
        return {
            "ok": True,
            "transport": "tailscale_ssh",
            "endpoint": self.cfg.endpoint(),
            "output": text,
        }

    def save_som_png(
        self,
        data: dict[str, Any],
        *,
        state_dir: Path,
        output_path: Optional[str] = None,
        som: bool = True,
    ) -> dict[str, Any]:
        """将 phone-remote som --base64 返回的 base64_png 落盘到本地 PNG 并对齐返回字段。"""
        b64 = data.get("base64_png") or data.get("png_base64") or ""
        safe_serial = re.sub(r"[^A-Za-z0-9_.-]", "_", self.cfg.serial)
        prefix = "som" if som else "shot"
        out = Path(output_path) if output_path else (state_dir / f"{prefix}_{safe_serial}.png")
        out.parent.mkdir(parents=True, exist_ok=True)
        if b64:
            out.write_bytes(base64.b64decode(b64))
        return {
            "path": str(out.resolve()),
            "serial": data.get("serial") or self.cfg.serial,
            "orig_size": data.get("orig_size") or [1080, 2404],
            "image_size": data.get("image_size") or data.get("size") or [720, 1603],
            "som": som,
            "annotated_count": int(data.get("annotated_count") or data.get("boxes") or 0),
            "elapsed_ms": int(data.get("elapsed_ms") or 0),
            "snapshot_text": str(data.get("snapshot_text") or ""),
            "transport": "tailscale_ssh",
            "endpoint": self.cfg.endpoint(),
        }
