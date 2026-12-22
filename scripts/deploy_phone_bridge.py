"""Generic build & deploy script for Phone-Bridge (Go ARM64 static binary on rooted Android).

Usage:
    python scripts/deploy_phone_bridge.py --serial <ADB_SERIAL> --pubkey ~/.ssh/id_ed25519.pub
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BRIDGE_SRC = REPO_ROOT / "phone-bridge"
REMOTE_DIR = "/data/adb/phone-bridge"
SERVICE_D = "/data/adb/service.d/phone-bridge.sh"


def resolve_adb(explicit: str | None) -> str:
    if explicit:
        return explicit
    return os.environ.get("AGENT_ANDROID_ADB") or shutil.which("adb") or "adb"


def adb_cmd(adb: str, serial: str | None, args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    cmd = [adb]
    if serial:
        cmd += ["-s", serial]
    cmd += args
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)


def build_arm64(out_bin: Path, goarch: str = "arm64") -> None:
    env = dict(os.environ)
    env.update({"GOOS": "linux", "GOARCH": goarch, "CGO_ENABLED": "0"})
    print(f"[1/4] Building static phone-remote (linux/{goarch})...")
    proc = subprocess.run(
        ["go", "build", "-trimpath", "-ldflags", "-s -w", "-o", str(out_bin), "."],
        cwd=str(BRIDGE_SRC),
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"go build failed:\n{proc.stderr or proc.stdout}")
    print(f"      Built {out_bin} ({out_bin.stat().st_size / 1024 / 1024:.2f} MB)")


def deploy(args: argparse.Namespace) -> int:
    adb = resolve_adb(args.adb)
    with tempfile.TemporaryDirectory() as td:
        tmp_dir = Path(td)
        out_bin = tmp_dir / "phone-remote"
        build_arm64(out_bin, goarch=args.arch)

        if args.build_only:
            target = BRIDGE_SRC / "phone-remote"
            shutil.copy2(out_bin, target)
            print(f"[done] Binary saved to {target}")
            return 0

        print("[2/4] Pushing binary & boot script via ADB...")
        for src_path, dst_tmp in [
            (out_bin, "/data/local/tmp/phone-remote.new"),
            (BRIDGE_SRC / "phone-bridge.sh", "/data/local/tmp/phone-bridge.sh"),
        ]:
            p = adb_cmd(adb, args.serial, ["push", str(src_path), dst_tmp], timeout=60)
            if p.returncode != 0:
                raise RuntimeError(f"adb push {src_path.name} failed: {p.stderr or p.stdout}")

        pubkey_push = ""
        if args.pubkey:
            new_keys: list[str] = []
            for kp in args.pubkey:
                content = Path(kp).expanduser().read_text(encoding="utf-8").strip()
                for line in content.splitlines():
                    line = line.strip()
                    if line and not line.startswith("#") and line not in new_keys:
                        new_keys.append(line)
            if not new_keys:
                raise RuntimeError("No valid public keys found in --pubkey input")

            merged_keys: list[str] = []
            if not args.replace_keys:
                existing = adb_cmd(
                    adb,
                    args.serial,
                    ["shell", "su", "-c", f"cat {REMOTE_DIR}/authorized_keys 2>/dev/null || true"],
                    timeout=15,
                )
                if existing.returncode == 0 and existing.stdout.strip():
                    for line in existing.stdout.splitlines():
                        line = line.strip()
                        if line and not line.startswith("#") and line not in merged_keys:
                            merged_keys.append(line)
                    print(f"      Preserving {len(merged_keys)} existing key(s) from device (use --replace-keys to overwrite).")
            else:
                print("      --replace-keys enabled: replacing device authorized_keys with provided --pubkey list.")

            for k in new_keys:
                if k not in merged_keys:
                    merged_keys.append(k)

            ak_file = tmp_dir / "authorized_keys"
            ak_file.write_bytes(("\n".join(merged_keys) + "\n").encode("utf-8"))
            p = adb_cmd(adb, args.serial, ["push", str(ak_file), "/data/local/tmp/authorized_keys.new"])
            if p.returncode != 0:
                raise RuntimeError(f"adb push authorized_keys failed: {p.stderr or p.stdout}")
            pubkey_push = (
                f"cp /data/local/tmp/authorized_keys.new {REMOTE_DIR}/authorized_keys && "
                f"chmod 600 {REMOTE_DIR}/authorized_keys && "
                "rm -f /data/local/tmp/authorized_keys.new && "
            )

        print(f"[3/4] Installing into {REMOTE_DIR} (requires root)...")
        install_sh = (
            f"mkdir -p {REMOTE_DIR}/state /data/adb/service.d && "
            f"chmod 700 {REMOTE_DIR} {REMOTE_DIR}/state && "
            f"(if [ -f {REMOTE_DIR}/daemon.pid ]; then kill $(cat {REMOTE_DIR}/daemon.pid) 2>/dev/null; fi; "
            f"pkill -f '{REMOTE_DIR}/phone-remote serve' 2>/dev/null || true) && "
            "sleep 0.5 && "
            f"cp /data/local/tmp/phone-remote.new {REMOTE_DIR}/phone-remote && "
            f"chmod 755 {REMOTE_DIR}/phone-remote && "
            "rm -f /data/local/tmp/phone-remote.new && "
            f"{pubkey_push}"
            f"tr -d '\\r' < /data/local/tmp/phone-bridge.sh > {SERVICE_D} && "
            f"chmod 755 {SERVICE_D} && "
            "rm -f /data/local/tmp/phone-bridge.sh && "
            f"sh {SERVICE_D}"
        )
        p = adb_cmd(adb, args.serial, ["shell", "su", "-c", install_sh], timeout=30)
        if p.returncode != 0:
            raise RuntimeError(f"Root installation failed: {p.stderr or p.stdout}")

        time.sleep(1.0)
        print("[4/4] Verifying daemon health...")
        chk = adb_cmd(adb, args.serial, ["shell", "su", "-c", f"{REMOTE_DIR}/phone-remote health"], timeout=20)
        print(chk.stdout.strip() or chk.stderr.strip())
        return 0 if chk.returncode == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Build and deploy Phone-Bridge to a rooted Android device.")
    parser.add_argument("-s", "--serial", default=None, help="Target ADB device serial")
    parser.add_argument("--adb", default=None, help="Path to adb binary (default: auto-detect)")
    parser.add_argument("--arch", default="arm64", choices=["arm64", "arm", "amd64"], help="Target Go architecture")
    parser.add_argument("--pubkey", action="append", help="SSH public key file(s) to merge into authorized_keys")
    parser.add_argument(
        "--replace-keys",
        action="store_true",
        help="Replace existing authorized_keys on device instead of merging/appending",
    )
    parser.add_argument("--build-only", action="store_true", help="Only cross-compile phone-bridge/phone-remote without ADB push")
    args = parser.parse_args()
    try:
        return deploy(args)
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
