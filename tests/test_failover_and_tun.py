"""Unit tests for USB -> Tailscale SSH failover routing and TUN proxy conflict diagnostics."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent_android.core import AndroidAgent, DeviceInfo
from agent_android.net_diag import analyze_network_snapshot
from agent_android.remote_transport import RemoteDeviceConfig


class TestTunConflictDiag(unittest.TestCase):
    def test_tun_route_hijacked_by_mihomo(self) -> None:
        snap = {
            "adapters": [
                {"name": "Tailscale", "desc": "Tailscale Tunnel", "ipv4": ["100.64.0.2"]},
                {"name": "Meta", "desc": "Mihomo Wintun Adapter", "ipv4": ["198.18.0.1"]},
            ],
            "routes": [
                {"iface": "Meta", "prefix": "0.0.0.0/0", "nextHop": "198.18.0.2", "metric": 0}
            ],
        }
        res = analyze_network_snapshot(
            snap,
            host="100.64.0.10",
            port=8022,
            tcp_result={"reachable": False, "status": "timeout"},
        )
        self.assertTrue(res["tun_route_conflict"])
        self.assertTrue(res["proxy_tun_active"])
        self.assertTrue(res["has_fake_ip"])
        self.assertEqual(res["code"], "tun_route_hijacked")
        self.assertIn("100.64.0.0/10", " ".join(res["hints"]))

    def test_generic_tun_with_fake_ip(self) -> None:
        snap = {
            "adapters": [
                {"name": "Tailscale", "desc": "Tailscale Tunnel", "ipv4": ["100.64.0.2"]},
                {"name": "utun3", "desc": "Generic TUN", "ipv4": ["198.18.0.1"]},
            ],
            "routes": [
                {"iface": "WLAN", "prefix": "0.0.0.0/0", "nextHop": "192.168.1.1", "metric": 25}
            ],
        }
        res = analyze_network_snapshot(
            snap,
            host="100.64.0.10",
            port=8022,
            tcp_result={"reachable": False, "status": "timeout"},
        )
        self.assertTrue(res["tun_route_conflict"])
        self.assertEqual(res["code"], "tun_route_conflict_suspected")

    def test_local_tailscale_down(self) -> None:
        snap = {
            "adapters": [{"name": "WLAN", "desc": "Wi-Fi Adapter", "ipv4": ["192.168.1.10"]}],
            "routes": [{"iface": "WLAN", "prefix": "0.0.0.0/0", "nextHop": "192.168.1.1", "metric": 25}],
        }
        res = analyze_network_snapshot(
            snap,
            host="100.64.0.10",
            port=8022,
            tcp_result={"reachable": False, "status": "timeout"},
        )
        self.assertFalse(res["tailscale_up"])
        self.assertEqual(res["code"], "local_tailscale_down")

    def test_clean_route_remote_timeout(self) -> None:
        snap = {
            "adapters": [{"name": "Tailscale", "desc": "Tailscale Tunnel", "ipv4": ["100.64.0.2"]}],
            "routes": [{"iface": "Tailscale", "prefix": "100.64.0.10/32", "nextHop": "0.0.0.0", "metric": 0}],
        }
        res = analyze_network_snapshot(
            snap,
            host="100.64.0.10",
            port=8022,
            tcp_result={"reachable": False, "status": "timeout"},
        )
        self.assertFalse(res["tun_route_conflict"])
        self.assertTrue(res["route_hits_tailscale"])
        self.assertEqual(res["code"], "remote_host_timeout")

    def test_reachable_ok(self) -> None:
        snap = {
            "adapters": [{"name": "Tailscale", "desc": "Tailscale Tunnel", "ipv4": ["100.64.0.2"]}],
            "routes": [{"iface": "Tailscale", "prefix": "100.64.0.10/32", "nextHop": "0.0.0.0", "metric": 0}],
        }
        res = analyze_network_snapshot(
            snap,
            host="100.64.0.10",
            port=8022,
            tcp_result={"reachable": True, "status": "reachable", "elapsed_ms": 18},
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["code"], "ok")


class TestAutoFailoverRouting(unittest.TestCase):
    def test_failover_when_no_usb_device(self) -> None:
        agent = AndroidAgent()
        fake_remote = RemoteDeviceConfig(
            serial="EXAMPLE_SERIAL_001",
            model="Pixel_Demo",
            aliases=["pixel"],
            host="100.64.0.10",
            port=8022,
            default=True,
        )
        with patch.object(agent, "list_devices", return_value=[]), patch(
            "agent_android.core.resolve_remote_device", return_value=fake_remote
        ), patch(
            "agent_android.core.TailscaleRemoteClient.exec_json",
            return_value={"ok": True, "package": "com.android.settings", "transport": "tailscale_ssh"},
        ):
            res = agent.get_current_info(device="pixel", transport="auto")
            self.assertEqual(res["transport"], "tailscale_ssh")
            self.assertEqual(res.get("failover_from"), "usb")
            self.assertEqual(res["package"], "com.android.settings")

    def test_failover_when_usb_drops_mid_call(self) -> None:
        agent = AndroidAgent()
        usb_dev = DeviceInfo(serial="EXAMPLE_SERIAL_001", state="device", model="Pixel_Demo")
        fake_remote = RemoteDeviceConfig(
            serial="EXAMPLE_SERIAL_001",
            model="Pixel_Demo",
            aliases=["pixel"],
            host="100.64.0.10",
            port=8022,
            default=True,
        )
        with patch.object(agent, "resolve_device", return_value=usb_dev), patch.object(
            agent, "get_current_app", side_effect=RuntimeError("device 'EXAMPLE_SERIAL_001' not found")
        ), patch("agent_android.core.resolve_remote_device", return_value=fake_remote), patch(
            "agent_android.core.TailscaleRemoteClient.exec_json",
            return_value={"ok": True, "package": "com.test.app", "transport": "tailscale_ssh"},
        ):
            res = agent.get_current_info(device="pixel", transport="auto")
            self.assertEqual(res["transport"], "tailscale_ssh")
            self.assertEqual(res.get("failover_from"), "usb")
            self.assertIn("not found", res.get("failover_reason", ""))


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
