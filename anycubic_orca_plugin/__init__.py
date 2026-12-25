"""Anycubic Native Printer Plugin for OrcaSlicer 2.5+.

Provides three native OrcaSlicer plugin capabilities in a single isolated wheel:
  1. PrinterAgentBase: LAN SSDP discovery, encrypted HTTP/MQTT, Dual-ACE Pro & Cloud printing
  2. PagesPluginCapabilityBase: Native "Anycubic Workbench" tab in OrcaSlicer's main window
  3. ResourcePrinterAssetPluginCapabilityBase: Buildplate STL models & SVG textures (Kobra 4/X/S1/3)
"""

from __future__ import annotations

import os
import tempfile
from typing import Any, Dict

__version__ = "2.0.15"

from .cloud import (
    CAMERA_SNAPSHOT_HOST,
    CAMERA_SNAPSHOT_PORT,
    OAUTH_CALLBACK_HOST,
    OAUTH_CALLBACK_PORT,
    browser_launcher_executable,
)
from .cloud_login_script import AnycubicCloudLoginScript, HAS_NATIVE_SCRIPT
from .printer_agent import AnycubicPrinterAgent, get_active_agent
from .printer_assets import AnycubicPrinterAssets, HAS_NATIVE_PRINTER_ASSET
from .protocol import discover_printers_ssdp
from .workbench_page import AnycubicWorkbenchPage

try:
    import orca

    def _op_discover_printers(args: Dict[str, Any]) -> Dict[str, Any]:
        timeout = float((args or {}).get("timeout", 2.5))
        return {"printers": discover_printers_ssdp(timeout=timeout)}

    def _op_get_status(args: Dict[str, Any]) -> Dict[str, Any]:
        agent = get_active_agent()
        session = agent.get_session() if agent else None
        if not session:
            return {"connected": False}
        return session.public_telemetry()

    def _op_set_ace_drying(args: Dict[str, Any]) -> Dict[str, Any]:
        agent = get_active_agent()
        session = agent.get_session() if agent else None
        if not session:
            return {"ok": False, "error": "No Anycubic LAN printer connected"}
        ok = session.set_ace_drying(
            box_id=int(args.get("box_id", 0)),
            enabled=bool(args.get("enabled", True)),
            target_temp=int(args.get("target_temp", 45)),
            duration_min=int(args.get("duration_min", 240)),
        )
        return {"ok": ok}

    @orca.plugin
    class AnycubicOrcaPlugin(orca.base):
        def register_capabilities(self) -> None:
            temp_tree_grant = os.path.join(os.path.abspath(tempfile.gettempdir()), "*")
            orca.request_permissions(
                threading=True,
                fs_read=[
                    temp_tree_grant,
                ],
                network=[
                    "https://cloud-universe.anycubic.com",
                    "https://cloud-platform.anycubicloud.com",
                    "https://uc.makeronline.com",
                    "https://workbentch.s3.us-east-2.amazonaws.com",
                    "https://anycubic-1307326732.cos.ap-guangzhou.myqcloud.com",
                ],
                network_socket=[
                    "239.255.255.250:1900",
                    f"{OAUTH_CALLBACK_HOST}:{OAUTH_CALLBACK_PORT}",
                    f"{CAMERA_SNAPSHOT_HOST}:{CAMERA_SNAPSHOT_PORT}",
                ],
                process=[
                    browser_launcher_executable(),
                ],
            )
            orca.register_capability(AnycubicPrinterAgent)
            orca.register_capability(AnycubicWorkbenchPage)
            if HAS_NATIVE_SCRIPT:
                orca.register_capability(AnycubicCloudLoginScript)
            if HAS_NATIVE_PRINTER_ASSET:
                orca.register_capability(AnycubicPrinterAssets)

            if hasattr(orca, "register_operation"):
                orca.register_operation(
                    name="discover_printers",
                    description="Discover Anycubic LAN printers via SSDP multicast",
                    schema={
                        "type": "object",
                        "properties": {"timeout": {"type": "number", "default": 2.5}},
                    },
                    handler=_op_discover_printers,
                    changes=False,
                )
                orca.register_operation(
                    name="get_status",
                    description="Return live telemetry for the active Anycubic LAN printer",
                    handler=_op_get_status,
                    changes=False,
                )
                orca.register_operation(
                    name="set_ace_drying",
                    description="Start or stop filament drying on an Anycubic ACE Pro box",
                    schema={
                        "type": "object",
                        "properties": {
                            "box_id": {"type": "integer", "default": 0},
                            "enabled": {"type": "boolean", "default": True},
                            "target_temp": {"type": "integer", "default": 45},
                            "duration_min": {"type": "integer", "default": 240},
                        },
                    },
                    handler=_op_set_ace_drying,
                    changes=True,
                )

except ImportError:
    # Standalone import outside embedded OrcaSlicer runtime (unit tests / CLI tools)
    AnycubicOrcaPlugin = None  # type: ignore
