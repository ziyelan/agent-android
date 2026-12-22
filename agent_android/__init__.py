"""Agent-Android: Semantic Android UI Automation (MCP + CLI) with USB & Tailscale Failover."""
from __future__ import annotations

__version__ = "1.0.0"

from .core import AndroidAgent, DeviceInfo, SnapshotResult, UiNode
from .net_diag import analyze_network_snapshot, diagnose_tailscale_route
from .remote_transport import (
    RemoteDeviceConfig,
    RemoteTransportError,
    TailscaleRemoteClient,
    load_remote_devices,
    resolve_remote_device,
)

__all__ = [
    "__version__",
    "AndroidAgent",
    "DeviceInfo",
    "SnapshotResult",
    "UiNode",
    "RemoteDeviceConfig",
    "RemoteTransportError",
    "TailscaleRemoteClient",
    "load_remote_devices",
    "resolve_remote_device",
    "analyze_network_snapshot",
    "diagnose_tailscale_route",
]
