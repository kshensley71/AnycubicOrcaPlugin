"""OrcaSlicer 2.5+ native PrinterAgentBase capability for Anycubic LAN & Cloud printers."""

from __future__ import annotations

import base64
import hashlib
import http.server
import io
import json
import re
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import orca
    from orca.printer_agent import (
        AgentInfo,
        CameraStreamMode,
        FilamentSyncMode,
        PrinterAgentBase,
    )
except ImportError:  # Allows importing & unit-testing outside embedded OrcaSlicer runtime
    orca = None

    class FilamentSyncMode:
        None_ = 0
        Subscription = 1
        Pull = 2

    class CameraStreamMode:
        None_ = 0
        HTTP = 1
        HTTPS = 2
        HTTP_SNAPSHOT = 3
        RTSP = 4

    class AgentInfo:
        def __init__(self, id: str = "", name: str = "", version: str = "", description: str = ""):
            self.id = id
            self.name = name
            self.version = version
            self.description = description

    class PrinterAgentBase:
        def __init__(self):
            self._cfg = "{}"

        def get_config(self) -> str:
            return self._cfg

        def save_config(self, cfg: str) -> bool:
            self._cfg = cfg
            return True

from .camera_player import CAMERA_PLAYER_HTML
from .cloud import (
    CLOUD_COMMANDS,
    add_paint_info,
    assist_option,
    valid_calibrations,
    FAN_FIELDS,
    CAMERA_SNAPSHOT_HOST,
    CAMERA_SNAPSHOT_PORT,
    AnycubicCloudClient,
    AnycubicCloudError,
    AnycubicCloudSession,
    OAuthCallbackServer,
    build_oauth_login_url,
    build_orca_get_version_payload,
    cloud_log,
    cloud_telemetry_to_orca_push_status,
    normalize_cloud_telemetry,
    open_url_in_browser,
)
from .protocol import (
    AnycubicLanSession,
    discover_printers_ssdp,
    hex_to_rgb,
    map_model_id_to_orca,
    probe_printer_info,
    rgb_to_hex,
    sanitize_filename,
)

# Shared reference so AnycubicWorkbenchPage and plugin operations share the live session.
_ACTIVE_AGENT_LOCK = threading.Lock()
_ACTIVE_AGENT: Optional["AnycubicPrinterAgent"] = None


def get_active_agent() -> Optional["AnycubicPrinterAgent"]:
    with _ACTIVE_AGENT_LOCK:
        return _ACTIVE_AGENT


_IDLE_CAMERA_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQEASABIAAD/2wBDABALChAYKDM9DAwOExo6PDcODRAYKDlFOA4RFh0zV1A+"
    "EhYlOERtZ00YIzdAUWhxXDFATldneXhlSFxfYnBkZ2P/wAALCAABAAEBAREA/8QAFAABAAAAAAAA"
    "AAAAAAAAAAAACP/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AH//Z"
)


CLOUD_HOST = "cloud.anycubic.com"  # what OrcaSlicer gets as the "address" of a Cloud printer


class CameraSnapshotServer:
    """Lightweight loopback HTTP server serving the latest camera JPEG frame to OrcaSlicer's Device tab."""

    def __init__(
        self,
        host: str = CAMERA_SNAPSHOT_HOST,
        port: int = CAMERA_SNAPSHOT_PORT,
        on_snapshot_poll: Optional[Callable[[], None]] = None,
    ) -> None:
        self.host = host
        self.preferred_port = int(port)
        self.bound_port = 0
        self.on_snapshot_poll = on_snapshot_poll
        self._lock = threading.Lock()
        self._latest_jpeg: bytes = _IDLE_CAMERA_JPEG
        self._last_frame_ts: float = 0.0
        self._last_poll_trigger_ts: float = 0.0
        self._logged_first_frame: bool = False
        self._stop = threading.Event()
        self._httpd: Optional[http.server.HTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def set_frame(self, jpeg_bytes: bytes) -> None:
        if not jpeg_bytes or not jpeg_bytes.startswith(b"\xff\xd8"):
            return
        log_first = False
        with self._lock:
            self._latest_jpeg = jpeg_bytes
            self._last_frame_ts = time.monotonic()
            if not self._logged_first_frame:
                self._logged_first_frame = True
                log_first = True
        if log_first:
            cloud_log(f"CameraSnapshotServer receiving live frames ({len(jpeg_bytes)} bytes)")

    def clear_frame(self) -> None:
        with self._lock:
            self._latest_jpeg = _IDLE_CAMERA_JPEG
            self._last_frame_ts = 0.0
            self._logged_first_frame = False

    def get_frame(self) -> bytes:
        with self._lock:
            return self._latest_jpeg

    def url(self) -> str:
        return f"http://{self.host}:{self.bound_port}/snapshot.jpg" if self.bound_port > 0 else ""

    def start(self) -> int:
        if self._httpd is not None and self.bound_port > 0:
            return self.bound_port
        parent = self

        class _ReuseServer(http.server.HTTPServer):
            allow_reuse_address = True

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                if path == "/workbench.html":
                    from .workbench_page import WORKBENCH_HTML
                    body = WORKBENCH_HTML.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    try:
                        self.wfile.write(body)
                    except Exception:
                        pass
                    return
                if path == "/player.html":
                    body = CAMERA_PLAYER_HTML.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    try:
                        self.wfile.write(body)
                    except Exception:
                        pass
                    return
                if "_orca_frame=" in self.path and parent.on_snapshot_poll is not None:
                    should_trigger = False
                    now = time.monotonic()
                    with parent._lock:
                        if (now - parent._last_frame_ts) > 4.0 and (now - parent._last_poll_trigger_ts) > 15.0:
                            parent._last_poll_trigger_ts = now
                            should_trigger = True
                    if should_trigger:
                        try:
                            parent.on_snapshot_poll()
                        except Exception:
                            pass
                frame = parent.get_frame()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(frame)))
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                try:
                    self.wfile.write(frame)
                except Exception:
                    pass

            def do_POST(self) -> None:
                path = self.path.split("?", 1)[0]
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(min(max(length, 0), 2 * 1024 * 1024))
                if path == "/frame" and body:
                    parent.set_frame(body)
                    self.send_response(204)
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    return
                self.send_response(404)
                self.end_headers()

        self._stop.clear()
        try:
            self._httpd = _ReuseServer((self.host, self.preferred_port), _Handler)
        except OSError:
            self._httpd = _ReuseServer((self.host, 0), _Handler)
        self._httpd.timeout = 0.5
        self.bound_port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._serve, name="anycubic-cam-snap", daemon=True)
        self._thread.start()
        return self.bound_port

    def _serve(self) -> None:
        try:
            while not self._stop.is_set() and self._httpd is not None:
                self._httpd.handle_request()
        except Exception:
            pass

    def stop(self) -> None:
        self._stop.set()
        srv = self._httpd
        self._httpd = None
        self.bound_port = 0
        if srv is not None:
            try:
                srv.server_close()
            except Exception:
                pass


def extract_printable_gcode(path: Path, project_name: str = "", plate_index: int = 0) -> Tuple[str, bytes]:
    """Read raw .gcode directly or extract Metadata/plate_<N>.gcode from an OrcaSlicer .3mf bundle."""
    raw = path.read_bytes()
    stem = sanitize_filename(project_name or path.stem)
    for suffix in (".gcode.3mf", ".3mf", ".gcode"):
        if stem.lower().endswith(suffix):
            stem = stem[: -len(suffix)]
    stem = stem.strip("._ ") or "print"

    is_zip = path.suffix.lower() == ".3mf" or raw[:2] == b"PK"
    if is_zip:
        try:
            with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
                names = zf.namelist()
                target_entry = ""
                if int(plate_index or 0) > 0:
                    cand = f"Metadata/plate_{int(plate_index)}.gcode"
                    if cand in names:
                        target_entry = cand
                if not target_entry:
                    for n in names:
                        low = n.lower()
                        if low.startswith("metadata/plate_") and low.endswith(".gcode"):
                            target_entry = n
                            break
                if not target_entry:
                    for n in names:
                        if n.lower().endswith(".gcode"):
                            target_entry = n
                            break
                if target_entry:
                    gcode_bytes = zf.read(target_entry)
                    if gcode_bytes:
                        return f"{stem}.gcode", gcode_bytes
        except zipfile.BadZipFile:
            pass

    if path.suffix.lower() == ".gcode":
        return f"{stem}.gcode", raw
    return f"{stem}{path.suffix or '.gcode'}", raw


def _is_lan_host(host: str) -> bool:
    return host != CLOUD_HOST and ("." in host or ":" in host)


def build_anycubic_ams_mapping_from_params(params: Any, filaments: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Translate OrcaSlicer PrintParams ams_mapping / ams_mapping2 / ams_mapping_info into Anycubic ams_box_mapping."""
    raw_info = getattr(params, "ams_mapping_info", "") or ""
    raw_idx2 = getattr(params, "ams_mapping2", "") or ""
    raw_idx = getattr(params, "ams_mapping", "") or ""

    # Parse ams_mapping2 ([{\"ams_id\": 0, \"slot_id\": 2}, ...]) as authoritative multi-box slot resolver
    resolved_from_v2: Dict[int, int] = {}
    if raw_idx2:
        try:
            v2_items = json.loads(raw_idx2)
            if isinstance(v2_items, list):
                for paint_idx, item in enumerate(v2_items):
                    if not isinstance(item, dict):
                        continue
                    ams_id = int(item.get("ams_id", 255))
                    slot_id = int(item.get("slot_id", 255))
                    if 0 <= ams_id < 4 and 0 <= slot_id < 4:
                        resolved_from_v2[paint_idx] = ams_id * 4 + slot_id
        except Exception:
            pass

    by_slot = {int(f.get("slot", -1)): f for f in filaments or [] if int(f.get("slot", -1)) >= 0}

    mapping: List[Dict[str, Any]] = []
    if raw_info:
        try:
            items = json.loads(raw_info)
            if isinstance(items, list):
                for paint_idx, item in enumerate(items):
                    if not isinstance(item, dict):
                        continue
                    ams_idx = resolved_from_v2.get(paint_idx, int(item.get("ams", -1)))
                    # Skip unused (-1) or virtual external spool (254/255)
                    if ams_idx < 0 or ams_idx >= 16:
                        continue
                    slot_info = by_slot.get(ams_idx, {})
                    src_col = hex_to_rgb(item.get("sourceColor") or slot_info.get("color") or "#23a3c7")
                    tgt_col = hex_to_rgb(item.get("targetColor") or slot_info.get("color") or item.get("sourceColor") or "#23a3c7")
                    mat_type = str(item.get("filamentType") or slot_info.get("type") or "PLA").strip() or "PLA"
                    mapping.append({
                        "ams_index": ams_idx,
                        "paint_index": paint_idx,
                        "material_type": mat_type,
                        "ams_color": tgt_col + [255],
                        "paint_color": src_col + [255],
                    })
        except Exception:
            pass

    if not mapping and (resolved_from_v2 or raw_idx):
        try:
            if resolved_from_v2:
                pairs = sorted(resolved_from_v2.items())
            else:
                indices = json.loads(raw_idx)
                pairs = [(i, int(v)) for i, v in enumerate(indices)] if isinstance(indices, list) else []
            for paint_idx, idx_i in pairs:
                if idx_i < 0 or idx_i >= 16:
                    continue
                slot = by_slot.get(idx_i, {})
                rgb = hex_to_rgb(slot.get("color", "#23a3c7"))
                mapping.append({
                    "ams_index": idx_i,
                    "paint_index": paint_idx,
                    "material_type": str(slot.get("type") or "PLA"),
                    "ams_color": rgb + [255],
                    "paint_color": rgb + [255],
                })
        except Exception:
            pass

    cloud_log(
        f"AMS mapping resolved: raw_idx={raw_idx!r} raw_v2={raw_idx2!r} -> count={len(mapping)} {mapping}"
    )
    return mapping


class AnycubicPrinterAgent(PrinterAgentBase):
    """Native OrcaSlicer 2.5+ PrinterAgent for Anycubic LAN & Cloud printers."""

    AGENT_ID = "anycubic"
    AGENT_NAME = "Anycubic (LAN & Cloud)"
    AGENT_VERSION = "2.0.15"
    AGENT_DESC = "Native Anycubic Kobra 4 / X / S1 / S1 Max / Kobra 3 LAN (SSDP+MQTT+ACE Pro) & Cloud agent"

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.RLock()
        self._selected_dev_id: str = ""
        self._selected_cloud_printer_id: int = 0
        self._selected_cloud_printer_name: str = ""
        self._cloud_user_name: str = ""
        self._custom_camera_url: str = ""
        self._default_vibration_comp: bool = False
        self._default_ai_detect: bool = False
        self._oauth_server: Optional[OAuthCallbackServer] = None
        self._device_tab_play_requested_ts: float = 0.0
        self._snapshot_server: CameraSnapshotServer = CameraSnapshotServer(
            on_snapshot_poll=self._on_device_tab_snapshot_poll
        )
        self._session: Optional[AnycubicLanSession] = None
        self._lan_dev_id: str = ""  # the id OrcaSlicer uses for the printer of the LAN session
        self._cloud_session: Optional[AnycubicCloudSession] = None
        self._cached_cloud_printers: List[Dict[str, Any]] = []
        self._cloud_client: Optional[AnycubicCloudClient] = None
        self._discovery_stop = threading.Event()
        self._discovery_thread: Optional[threading.Thread] = None
        self._page_listeners: List[Callable[[Dict[str, Any]], None]] = []
        self._version_pushed_for: Dict[str, str] = {}
        self._status_fetches: set[int] = set()  # Cloud printers whose status is being fetched for OrcaSlicer

        # OrcaSlicer host callbacks
        self._on_ssdp_msg_fn: Optional[Callable[[str], None]] = None
        self._on_local_connect_fn: Optional[Callable[[int, str, str], None]] = None
        self._on_local_message_fn: Optional[Callable[[str, str], None]] = None
        self._on_message_fn: Optional[Callable[[str, str], None]] = None
        self._on_user_message_fn: Optional[Callable[[str, str], None]] = None
        self._on_printer_connected_fn: Optional[Callable[[str], None]] = None
        self._on_subscribe_failure_fn: Optional[Callable[[str], None]] = None
        self._queue_on_main_fn: Optional[Callable[[Callable[[], None]], None]] = None
        self._server_callback_fn: Optional[Callable[[str, int], None]] = None

    # --- PluginCapabilityInterface lifecycle ---

    def get_name(self) -> str:
        return "Anycubic Printer Agent"

    def on_load(self) -> None:
        global _ACTIVE_AGENT
        with _ACTIVE_AGENT_LOCK:
            _ACTIVE_AGENT = self
        try:
            self._snapshot_server.start()
        except Exception:
            pass
        self._load_cloud_from_config()
        if self._cloud_client is not None and self._selected_cloud_printer_id > 0:
            self.connect_cloud_printer(self._selected_cloud_printer_id, self._selected_cloud_printer_name)

    def on_unload(self) -> None:
        global _ACTIVE_AGENT
        self.cancel_browser_oauth_login()
        self._snapshot_server.stop()
        self.start_discovery(False, False)
        self.disconnect_printer()
        with _ACTIVE_AGENT_LOCK:
            if _ACTIVE_AGENT is self:
                _ACTIVE_AGENT = None

    def get_default_config(self) -> Dict[str, Any]:
        return {
            "last_printer_ip": "",
            "cloud_region": "en",
            "cloud_token": "",
            "cloud_user_name": "",
            "cloud_printer_id": 0,
            "cloud_printer_name": "",
            "custom_camera_url": "",
            "default_vibration_comp": False,
            "default_ai_detect": False,
        }

    def _read_config(self) -> Dict[str, Any]:
        """Saved settings. They may come from another plugin version, so any key can be missing or unknown."""
        try:
            cfg = json.loads(self.get_config() or "{}")
        except Exception:
            return {}
        return cfg if isinstance(cfg, dict) else {}

    def _load_cloud_from_config(self) -> None:
        cfg = self._read_config()
        token = str(cfg.get("cloud_token") or "").strip()
        region = str(cfg.get("cloud_region") or "en").strip()
        try:
            pid = int(cfg.get("cloud_printer_id") or 0)
        except (TypeError, ValueError):
            pid = 0
        pname = str(cfg.get("cloud_printer_name") or "").strip()
        uname = str(cfg.get("cloud_user_name") or "").strip()
        cam_url = str(cfg.get("custom_camera_url") or "").strip()
        with self._lock:
            self._cloud_client = AnycubicCloudClient(token=token, region=region) if token else None
            self._selected_cloud_printer_id = pid
            self._selected_cloud_printer_name = pname
            self._cloud_user_name = uname
            self._custom_camera_url = cam_url
            self._default_vibration_comp = bool(cfg.get("default_vibration_comp", False))
            self._default_ai_detect = bool(cfg.get("default_ai_detect", False))

    def configure_cloud(self, token: str, region: str = "en", user_name: str = "") -> Dict[str, Any]:
        token = (token or "").strip()
        region = "cn" if str(region).strip().lower() == "cn" else "en"
        uname = str(user_name or "").strip()
        cfg = self._read_config()
        cfg["cloud_token"] = token
        cfg["cloud_region"] = region
        cfg["cloud_user_name"] = uname if token else ""
        if not token:
            cfg["cloud_printer_id"] = 0
            cfg["cloud_printer_name"] = ""
        self.save_config(json.dumps(cfg))
        with self._lock:
            self._cloud_client = AnycubicCloudClient(token=token, region=region) if token else None
            self._cloud_user_name = uname if token else ""
            if not token:
                self._selected_cloud_printer_id = 0
                self._selected_cloud_printer_name = ""
        state = self.get_cloud_state()
        self._notify_pages({"type": "cloud_state", **state})
        return state

    def login_cloud_oauth(self, code_or_url: str, region: str = "en") -> Dict[str, Any]:
        """Exchange an Anycubic/Makeronline OAuth callback URL or code into a stored XX-Token."""
        reg = "cn" if str(region).strip().lower() == "cn" else "en"
        client = AnycubicCloudClient(token="", region=reg)
        res = client.exchange_oauth_code(code_or_url)
        return self.configure_cloud(res["token"], region=reg, user_name=res.get("user_name", ""))

    def cancel_browser_oauth_login(self) -> None:
        with self._lock:
            srv = self._oauth_server
            self._oauth_server = None
        if srv is not None:
            srv.stop()

    def start_browser_oauth_login(
        self,
        region: str = "en",
        on_status: Optional[Callable[[Dict[str, Any]], None]] = None,
        open_browser: bool = True,
        port: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Start local callback listener and launch user's browser for 1-click Anycubic Cloud login."""
        self.cancel_browser_oauth_login()
        reg = "cn" if str(region).strip().lower() == "cn" else "en"
        # Use AnycubicSlicerNext's standard state value so Casdoor/Anycubic backend accepts the grant
        state_val = "ac_slicer_next"
        login_url = build_oauth_login_url(reg, state=state_val)

        def _emit(payload: Dict[str, Any]) -> None:
            self._notify_pages(payload)
            if on_status:
                try:
                    on_status(payload)
                except Exception:
                    pass

        def _on_code(raw_url: str) -> None:
            with self._lock:
                self._oauth_server = None
            _emit({"type": "oauth_status", "waiting": True, "message": "Authorization received! Signing in to Anycubic Cloud..."})
            try:
                st = self.login_cloud_oauth(raw_url, region=reg)
                who = st.get("user_name") or st.get("region", "en").upper()
                _emit({"type": "cloud_state", **st})
                _emit({"type": "oauth_status", "waiting": False, "success": True, "message": f"Signed in to Anycubic Cloud ({who})!"})
                # Automatically fetch Cloud printers after sign-in
                client = self.get_cloud_client()
                if client is not None:
                    try:
                        printers = client.list_printers()
                        self.update_cached_cloud_printers(printers)
                        _emit({"type": "cloud_printers", "printers": printers})
                        if printers:
                            # Auto-select saved printer if still present, else first online (or first) printer
                            chosen = None
                            if self._selected_cloud_printer_id > 0:
                                for p in printers:
                                    if int(p.get("id") or p.get("printer_id") or 0) == self._selected_cloud_printer_id:
                                        chosen = p
                                        break
                            if chosen is None:
                                online_list = [p for p in printers if p.get("online") or p.get("device_status") == 1]
                                chosen = online_list[0] if online_list else printers[0]
                            pid = int(chosen.get("id") or chosen.get("printer_id") or 0)
                            pname = str(chosen.get("name") or chosen.get("printer_name") or chosen.get("model") or f"Printer #{pid}")
                            if pid > 0:
                                self.select_cloud_printer(pid, pname)
                    except Exception:
                        pass
            except Exception as exc:
                _emit({"type": "oauth_status", "waiting": False, "success": False, "message": f"Cloud sign-in failed: {exc}"})

        def _on_timeout() -> None:
            with self._lock:
                self._oauth_server = None
            _emit({"type": "oauth_status", "waiting": False, "success": False, "message": "Browser sign-in timed out. Click 'Sign In with Browser' to try again."})

        srv_kwargs: Dict[str, Any] = {
            "expected_state": state_val,
            "on_code": _on_code,
            "on_timeout": _on_timeout,
        }
        if port is not None:
            srv_kwargs["port"] = int(port)

        srv = OAuthCallbackServer(**srv_kwargs)
        bound_port = srv.start()
        with self._lock:
            self._oauth_server = srv
        cloud_log(f"Started browser OAuth login: region={reg} port={bound_port} url={login_url}")

        browser_opened = False
        browser_error = ""
        if open_browser:
            try:
                open_url_in_browser(login_url)
                browser_opened = True
                cloud_log("Launched default system browser for Anycubic OAuth login")
            except Exception as exc:
                browser_error = str(exc)
                cloud_log(f"Browser auto-launch failed: {browser_error}")

        msg = (
            "Browser opened! Complete sign-in and allow opening the Anycubic link — OrcaSlicer will capture the token automatically."
            if browser_opened
            else f"Could not auto-open browser ({browser_error or 'disabled'}). Copy the link below and open it in your browser."
        )
        _emit({"type": "oauth_url", "url": login_url})
        _emit({"type": "oauth_status", "waiting": True, "message": msg})
        return {"url": login_url, "port": bound_port, "browser_opened": browser_opened, "error": browser_error}

    def logout_cloud(self) -> Dict[str, Any]:
        self.disconnect_cloud_printer()
        with self._lock:
            self._cached_cloud_printers = []
        return self.configure_cloud("", region=self.get_cloud_state().get("region", "en"), user_name="")

    def select_cloud_printer(self, printer_id: int, printer_name: str = "") -> Dict[str, Any]:
        pid = int(printer_id or 0)
        pname = str(printer_name or "").strip()
        cfg = self._read_config()
        cfg["cloud_printer_id"] = pid
        cfg["cloud_printer_name"] = pname
        self.save_config(json.dumps(cfg))
        with self._lock:
            self._selected_cloud_printer_id = pid
            self._selected_cloud_printer_name = pname
            if pid > 0:
                self._selected_dev_id = str(pid)
        state = self.get_cloud_state()
        self._notify_pages({"type": "cloud_state", **state})
        if pid > 0 and self.get_cloud_client() is not None:
            self.connect_cloud_printer(pid, pname)
        return state

    def update_cached_cloud_printers(self, printers: List[Dict[str, Any]]) -> None:
        with self._lock:
            self._cached_cloud_printers = list(printers or [])
        self._announce_cloud_printers_to_orca(printers or [])

    def _announce_cloud_printers_to_orca(self, printers: List[Dict[str, Any]]) -> None:
        cb = self._on_ssdp_msg_fn
        if not cb:
            return
        for p in printers:
            if not isinstance(p, dict):
                continue
            pid = int(p.get("id") or p.get("printer_id") or 0)
            if pid <= 0:
                continue
            raw_name = str(p.get("name") or p.get("printer_name") or p.get("model") or f"Anycubic #{pid}").strip()
            dev_name = raw_name if "(cloud)" in raw_name.lower() else f"{raw_name} (Cloud)"
            model_name = str(p.get("model") or p.get("machine_name") or raw_name)
            mid = str(p.get("machine_type") or p.get("model_id") or "")
            online = bool(p.get("online") or p.get("device_status") == 1 or p.get("status") == 1)
            msg = {
                "dev_id": str(pid),
                "dev_name": dev_name,
                "dev_ip": CLOUD_HOST,
                "dev_type": map_model_id_to_orca(mid, model_name),
                "dev_signal": "-40" if online else "-90",
                "connect_type": "lan",
                "bind_state": "free",
                "sec_link": "secure",
                "ssdp_version": "1",
                "connection_name": dev_name,
            }
            try:
                cb(json.dumps(msg))
            except Exception:
                pass

    def _dispatch_orca_message(self, dev_id: str, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload)
        if self._on_local_message_fn:
            try:
                self._on_local_message_fn(dev_id, raw)
            except Exception:
                pass
        if self._on_message_fn:
            try:
                self._on_message_fn(dev_id, raw)
            except Exception:
                pass

    def _push_version_info(self, dev_id: str, firmware: str = "", product_name: str = "", force: bool = False) -> None:
        did = str(dev_id or "").strip()
        if not did:
            return
        fw = (firmware or "").strip() or "1.0.0.0"
        prod = (product_name or "").strip() or "Anycubic Printer"
        sig = f"{fw}|{prod}"
        if not force and self._version_pushed_for.get(did) == sig:
            return
        self._version_pushed_for[did] = sig
        self._dispatch_orca_message(did, build_orca_get_version_payload(fw, prod))

    def connect_cloud_printer(self, printer_id: int, printer_name: str = "") -> int:
        client = self.get_cloud_client()
        pid = int(printer_id or 0)
        if client is None or pid <= 0:
            return -1
        # One active printer at a time: switching to a Cloud printer drops the previous LAN or Cloud session
        self.disconnect_printer()

        target_id = str(pid)
        printer_name = printer_name or self._cloud_printer_name(pid)
        self._version_pushed_for.pop(target_id, None)

        def _on_conn(ok: bool, resolved_dev_id: str, msg: str) -> None:
            if self.get_cloud_session() is not csess:
                return  # late answer from a printer that is no longer active
            with self._lock:
                if ok:
                    self._selected_dev_id = target_id
            if self._on_local_connect_fn:
                self._on_local_connect_fn(0 if ok else 1, target_id, msg)
            if ok and self._on_printer_connected_fn:
                self._on_printer_connected_fn(target_id)
            if ok:
                snap = csess.public_telemetry()
                self._push_version_info(
                    target_id,
                    firmware=str(snap.get("firmware") or ""),
                    product_name=str(snap.get("model") or printer_name or "Anycubic Printer"),
                    force=True,
                )
            self._notify_pages({"type": "connection", "connected": ok, "ip": f"Cloud #{pid}", "dev_id": target_id, "message": msg})

        def _on_telem(snap: Dict[str, Any]) -> None:
            if self.get_cloud_session() is not csess:
                return
            # Announce to OrcaSlicer Device tab with full model info if not yet cached
            if self._on_ssdp_msg_fn:
                self._announce_cloud_printers_to_orca([{
                    "id": pid,
                    "name": snap.get("device_name") or printer_name or f"Anycubic #{pid}",
                    "model": snap.get("model") or "",
                    "machine_type": snap.get("model_id") or "",
                    "online": bool(snap.get("connected")),
                }])
            # Push get_version once firmware/model is populated so MachineObject::is_info_ready() is True
            self._push_version_info(
                target_id,
                firmware=str(snap.get("firmware") or ""),
                product_name=str(snap.get("model") or printer_name or "Anycubic Printer"),
            )
            # Push Bambu-compatible telemetry to OrcaSlicer native Device tab
            self._dispatch_orca_message(target_id, csess.to_orca_push_status())
            self._notify_pages({"type": "telemetry", "data": snap})

        csess = AnycubicCloudSession(
            client=client,
            printer_id=pid,
            printer_name=printer_name,
            poll_interval=5.0,
            on_connect_cb=_on_conn,
            on_telemetry_cb=_on_telem,
        )
        with self._lock:
            self._cloud_session = csess
        csess.start()
        return 0

    def disconnect_cloud_printer(self) -> int:
        with self._lock:
            csess = self._cloud_session
            self._cloud_session = None
        if csess is not None:
            csess.stop()
        return 0

    def get_cloud_session(self) -> Optional[AnycubicCloudSession]:
        with self._lock:
            return self._cloud_session

    def get_active_telemetry(self) -> Optional[Dict[str, Any]]:
        lan = self.get_session()
        if lan is not None:
            t = lan.public_telemetry()
            if t.get("connected"):
                return t
        csess = self.get_cloud_session()
        if csess is not None:
            return csess.public_telemetry()
        return lan.public_telemetry() if lan is not None else None

    def set_custom_camera_url(self, url: str) -> str:
        clean = str(url or "").strip()
        cfg = self._read_config()
        cfg["custom_camera_url"] = clean
        self.save_config(json.dumps(cfg))
        with self._lock:
            self._custom_camera_url = clean
        return clean

    def get_print_defaults(self) -> Dict[str, bool]:
        with self._lock:
            return {
                "vibration_compensation": bool(self._default_vibration_comp),
                "ai_detect": bool(self._default_ai_detect),
            }

    def set_print_defaults(self, vibration_compensation: bool = False, ai_detect: bool = False) -> Dict[str, bool]:
        vib = bool(vibration_compensation)
        ai = bool(ai_detect)
        cfg = self._read_config()
        cfg["default_vibration_comp"] = vib
        cfg["default_ai_detect"] = ai
        self.save_config(json.dumps(cfg))
        with self._lock:
            self._default_vibration_comp = vib
            self._default_ai_detect = ai
        res = self.get_print_defaults()
        self._notify_pages({"type": "print_defaults", **res})
        return res

    def get_custom_camera_url(self) -> str:
        with self._lock:
            return self._custom_camera_url

    def get_cloud_state(self) -> Dict[str, Any]:
        with self._lock:
            client = self._cloud_client
            return {
                "configured": client is not None,
                "region": client.region if client is not None else "en",
                "user_name": self._cloud_user_name,
                "printer_id": self._selected_cloud_printer_id,
                "printer_name": self._selected_cloud_printer_name,
            }

    def get_cloud_client(self) -> Optional[AnycubicCloudClient]:
        with self._lock:
            return self._cloud_client

    def get_session(self) -> Optional[AnycubicLanSession]:
        with self._lock:
            return self._session

    def add_page_listener(self, cb: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            if cb not in self._page_listeners:
                self._page_listeners.append(cb)

    def remove_page_listener(self, cb: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            if cb in self._page_listeners:
                self._page_listeners.remove(cb)

    def _notify_pages(self, event: Dict[str, Any]) -> None:
        with self._lock:
            listeners = list(self._page_listeners)
        for cb in listeners:
            try:
                cb(event)
            except Exception:
                pass

    # --- Agent identity & capabilities ---

    def get_agent_info(self) -> AgentInfo:
        return AgentInfo(self.AGENT_ID, self.AGENT_NAME, self.AGENT_VERSION, self.AGENT_DESC)

    def get_filament_sync_mode(self) -> int:
        return FilamentSyncMode.Subscription

    def get_camera_stream_mode(self) -> int:
        custom = self.get_custom_camera_url().lower()
        if custom:
            if custom.startswith("rtsp://"):
                return CameraStreamMode.RTSP
            if custom.startswith("https://"):
                return CameraStreamMode.HTTPS
            if custom.startswith("http://"):
                return CameraStreamMode.HTTP
        session = self.get_session()
        if session:
            lan_url = str(session.public_telemetry().get("camera_url") or "").lower()
            if lan_url and not (lan_url.endswith(".flv") or "/flv" in lan_url):
                if lan_url.startswith("rtsp://"):
                    return CameraStreamMode.RTSP
                if lan_url.startswith("https://"):
                    return CameraStreamMode.HTTPS
                if lan_url.startswith("http://"):
                    return CameraStreamMode.HTTP
        if session is not None or self.get_cloud_session() is not None or self._selected_cloud_printer_id > 0:
            try:
                self._snapshot_server.start()
            except Exception:
                return CameraStreamMode.None_
            return CameraStreamMode.HTTP_SNAPSHOT
        return CameraStreamMode.None_

    def get_camera_url(self) -> str:
        custom = self.get_custom_camera_url()
        if custom:
            return custom
        session = self.get_session()
        if session:
            lan_url = str(session.public_telemetry().get("camera_url") or "")
            low = lan_url.lower()
            if lan_url and not (low.endswith(".flv") or "/flv" in low):
                return lan_url
        if session is not None or self.get_cloud_session() is not None or self._selected_cloud_printer_id > 0:
            try:
                self._snapshot_server.start()
                return self._snapshot_server.url()
            except Exception:
                return ""
        return ""

    def update_camera_snapshot(self, jpeg_bytes: bytes) -> None:
        self._snapshot_server.set_frame(jpeg_bytes)

    def clear_camera_snapshot(self) -> None:
        self._snapshot_server.clear_frame()

    def get_snapshot_server_url(self) -> str:
        try:
            self._snapshot_server.start()
            return self._snapshot_server.url()
        except Exception:
            return ""

    def get_workbench_server_url(self) -> str:
        snap_url = self.get_snapshot_server_url()
        return snap_url.replace("/snapshot.jpg", "/workbench.html") if snap_url else ""

    def fetch_filament_info(self, dev_id: str, sync_mode: int) -> bool:
        return self._push_printer_state(dev_id)

    # --- Which printer is meant: only one is connected at a time, but OrcaSlicer may ask about any of them ---

    def _lan_session_of(self, dev_id: str) -> Optional[AnycubicLanSession]:
        """The LAN session, if it belongs to this printer (or no printer is named)."""
        with self._lock:
            session, lan_dev_id = self._session, self._lan_dev_id
        did = str(dev_id or "").strip()
        if session is None or not did:
            return session
        known = {lan_dev_id, session.ip, session.device_id, str(session.telemetry.get("cn") or ""),
                 f"anycubic-{session.ip.replace('.', '-')}"}
        return session if did in known else None

    def _cloud_session_of(self, dev_id: str) -> Optional[AnycubicCloudSession]:
        """The Cloud session, if it is the active one and belongs to this printer (or no printer is named)."""
        csess = self.get_cloud_session()
        did = str(dev_id or "").strip()
        if csess is None or self.get_session() is not None or (did and did != str(csess.printer_id)):
            return None
        return csess

    def _cloud_printer_name(self, printer_id: int) -> str:
        with self._lock:
            if printer_id == self._selected_cloud_printer_id and self._selected_cloud_printer_name:
                return self._selected_cloud_printer_name
            for p in self._cached_cloud_printers:
                if int(p.get("id") or p.get("printer_id") or 0) == printer_id:
                    return str(p.get("name") or p.get("printer_name") or p.get("model") or "")
        return ""

    def _fetch_cloud_snapshot(self, client: AnycubicCloudClient, printer_id: int) -> Dict[str, Any]:
        name = self._cloud_printer_name(printer_id)
        return normalize_cloud_telemetry(printer_id, client.get_printer_detail(printer_id), fallback_name=name)

    def _push_printer_state(self, dev_id: str) -> bool:
        """Send OrcaSlicer the version, status and filaments of exactly this printer, never those of another one."""
        did = str(dev_id or "").strip()
        session = self._lan_session_of(did)
        csess = self._cloud_session_of(did)
        active = session or csess
        if active is not None:
            snap = active.public_telemetry()
            target = did or str(csess.printer_id if csess is not None else self._lan_dev_id or snap.get("device_id") or "")
            self._push_version_info(target, firmware=str(snap.get("firmware") or ""), product_name=str(snap.get("model") or ""), force=True)
            self._dispatch_orca_message(target, active.to_orca_push_status())
            if session is not None:
                session.query_all()
            else:
                csess.refresh_async()
            return True

        # Another printer of the Cloud account: ask the Cloud about it instead of using the active one
        client = self.get_cloud_client()
        if client is None or not did.isdigit() or int(did) <= 0:
            return False
        pid = int(did)
        with self._lock:
            if pid in self._status_fetches:
                return True
            self._status_fetches.add(pid)

        def _run() -> None:
            try:
                snap = self._fetch_cloud_snapshot(client, pid)
                self._push_version_info(did, firmware=str(snap.get("firmware") or ""), product_name=str(snap.get("model") or ""), force=True)
                self._dispatch_orca_message(did, cloud_telemetry_to_orca_push_status(snap))
            except Exception as exc:
                cloud_log(f"Cloud status of printer #{pid} failed: {exc}")
            finally:
                with self._lock:
                    self._status_fetches.discard(pid)

        threading.Thread(target=_run, daemon=True).start()
        return True

    def _push_printer_version(self, dev_id: str) -> None:
        active = self._lan_session_of(dev_id) or self._cloud_session_of(dev_id)
        if active is None:
            self._push_printer_state(dev_id)
            return
        snap = active.public_telemetry()
        self._push_version_info(dev_id, firmware=str(snap.get("firmware") or ""), product_name=str(snap.get("model") or ""), force=True)

    # --- Callback setters ---

    def set_on_ssdp_msg_fn(self, fn: Any) -> int:
        self._on_ssdp_msg_fn = fn
        return 0

    def set_on_local_connect_fn(self, fn: Any) -> int:
        self._on_local_connect_fn = fn
        return 0

    def set_on_local_message_fn(self, fn: Any) -> int:
        self._on_local_message_fn = fn
        return 0

    def set_on_message_fn(self, fn: Any) -> int:
        self._on_message_fn = fn
        return 0

    def set_on_user_message_fn(self, fn: Any) -> int:
        self._on_user_message_fn = fn
        return 0

    def set_on_printer_connected_fn(self, fn: Any) -> int:
        self._on_printer_connected_fn = fn
        return 0

    def set_on_subscribe_failure_fn(self, fn: Any) -> int:
        self._on_subscribe_failure_fn = fn
        return 0

    def set_queue_on_main_fn(self, fn: Any) -> int:
        self._queue_on_main_fn = fn
        return 0

    def set_server_callback(self, fn: Any) -> int:
        self._server_callback_fn = fn
        return 0

    # --- Discovery & detection ---

    def start_discovery(self, start: bool, sending: bool) -> bool:
        if not start:
            self._discovery_stop.set()
            return True
        if self._discovery_thread and self._discovery_thread.is_alive():
            return True
        self._discovery_stop.clear()
        self._discovery_thread = threading.Thread(target=self._discovery_worker, name="anycubic-ssdp", daemon=True)
        self._discovery_thread.start()
        return True

    def _discovery_worker(self) -> None:
        cloud_poll_tick = 0
        while not self._discovery_stop.is_set():
            try:
                found = discover_printers_ssdp(timeout=2.0)
                for p in found:
                    if self._on_ssdp_msg_fn:
                        msg = {
                            "dev_id": p["dev_id"],
                            "dev_name": p["dev_name"],
                            "dev_ip": p["dev_ip"],
                            "dev_type": p["dev_type"],
                            "dev_signal": "-50",
                            "connect_type": "lan",
                            "bind_state": "free",
                            "sec_link": "secure",
                            "ssdp_version": "1",
                            "connection_name": p["dev_name"],
                        }
                        self._on_ssdp_msg_fn(json.dumps(msg))
                self._notify_pages({"type": "discovered", "printers": found})
            except Exception:
                pass

            # Keep Anycubic Cloud printers visible & alive in OrcaSlicer's Device tab
            try:
                client = self.get_cloud_client()
                if client is not None:
                    with self._lock:
                        cached = list(self._cached_cloud_printers)
                    if not cached or (cloud_poll_tick % 5 == 0):
                        cached = client.list_printers()
                        self.update_cached_cloud_printers(cached)
                    else:
                        self._announce_cloud_printers_to_orca(cached)
                    cloud_poll_tick += 1
            except Exception:
                pass

            self._discovery_stop.wait(6.0)

    def bind_detect(self, dev_ip: str, sec_link: str, detect: Any) -> int:
        ip_clean = (dev_ip or "").strip()
        if ip_clean == CLOUD_HOST or ip_clean.isdigit():
            pid = int(ip_clean) if ip_clean.isdigit() else self._selected_cloud_printer_id
            if pid > 0:
                csess = self.get_cloud_session()
                snap = csess.public_telemetry() if csess is not None and csess.printer_id == pid else {}
                name = self._cloud_printer_name(pid)
                if not snap:
                    with self._lock:
                        cached = next((p for p in self._cached_cloud_printers if int(p.get("id") or p.get("printer_id") or 0) == pid), {})
                    snap = {"model": cached.get("model") or cached.get("machine_name"), "model_id": cached.get("machine_type") or cached.get("model_id")}
                model_name = str(snap.get("model") or name or "Anycubic Printer")
                detect.dev_id = str(pid)
                detect.model_id = map_model_id_to_orca(str(snap.get("model_id") or ""), model_name)
                detect.dev_name = f"{snap.get('device_name') or name or model_name} (Cloud)"
                detect.version = str(snap.get("firmware") or "1.0.0")
                detect.bind_state = "free"
                detect.connect_type = "lan"
                detect.result_msg = "ok"
                return 0
        try:
            info = probe_printer_info(ip_clean, timeout=3.0)
            mid = str(info.get("modelId") or "")
            name = str(info.get("deviceName") or info.get("modelName") or "Anycubic Printer")
            cn = str(info.get("cn") or f"anycubic-{ip_clean.replace('.', '-')}")
            detect.dev_id = cn
            detect.model_id = map_model_id_to_orca(mid, name)
            detect.dev_name = name
            detect.version = str(info.get("firmwareVersion") or info.get("version") or "1.0.0")
            detect.bind_state = "free"
            detect.connect_type = "lan"
            detect.result_msg = "ok"
            return 0
        except Exception as exc:
            try:
                detect.result_msg = str(exc)
            except Exception:
                pass
            return -1

    # --- Connection management ---

    def get_user_selected_machine(self) -> str:
        with self._lock:
            return self._selected_dev_id

    def set_user_selected_machine(self, dev_id: str) -> int:
        with self._lock:
            self._selected_dev_id = str(dev_id or "")
        return 0

    def connect_printer(self, params: Any) -> int:
        host = str(getattr(params, "host", "") or "").strip()
        dev_id = str(getattr(params, "dev_id", "") or "").strip()
        if host == CLOUD_HOST or (dev_id.isdigit() and self.get_cloud_client() is not None):
            pid = int(dev_id) if dev_id.isdigit() else self._selected_cloud_printer_id
            if pid > 0:
                return self.connect_cloud_printer(pid)
            return -1
        if not host:
            return -1
        return self.connect_lan_ip(host, dev_id=dev_id)

    def connect_lan_ip(self, ip: str, dev_id: str = "") -> int:
        self.disconnect_printer()
        ip = ip.strip()
        if not ip:
            return -1

        try:
            cfg = self._read_config()
            cfg["last_printer_ip"] = ip
            self.save_config(json.dumps(cfg))
        except Exception:
            pass

        def _on_conn(ok: bool, resolved_dev_id: str, msg: str) -> None:
            if self.get_session() is not session:
                return  # late answer from a printer that is no longer active
            target_id = dev_id or resolved_dev_id or ip
            with self._lock:
                if ok and not self._selected_dev_id:
                    self._selected_dev_id = target_id
            if self._on_local_connect_fn:
                self._on_local_connect_fn(0 if ok else 1, target_id, msg)
            if ok and self._on_printer_connected_fn:
                self._on_printer_connected_fn(target_id)
            if ok:
                snap = session.public_telemetry()
                self._push_version_info(
                    target_id,
                    firmware=str(snap.get("firmware") or ""),
                    product_name=str(snap.get("model") or "Anycubic Printer"),
                    force=True,
                )
            self._notify_pages({"type": "connection", "connected": ok, "ip": ip, "dev_id": target_id, "message": msg})

        def _on_telem(snap: Dict[str, Any]) -> None:
            if self.get_session() is not session:
                return
            target_id = dev_id or snap.get("device_id") or ip
            self._push_version_info(
                target_id,
                firmware=str(snap.get("firmware") or ""),
                product_name=str(snap.get("model") or "Anycubic Printer"),
            )
            self._dispatch_orca_message(target_id, session.to_orca_push_status())
            self._notify_pages({"type": "telemetry", "data": snap})

        session = AnycubicLanSession(ip, on_connect_cb=_on_conn, on_telemetry_cb=_on_telem)
        with self._lock:
            self._session = session
            self._lan_dev_id = dev_id
        session.start()
        return 0

    def disconnect_printer(self) -> int:
        with self._lock:
            session = self._session
            self._session = None
            csess = self._cloud_session
            self._cloud_session = None
        if session is not None:
            session.stop()
        if csess is not None:
            csess.stop()
        return 0

    # --- Printer commands (shared by the Workbench page and the native Device tab) ---

    def run_command(self, command: str, params: Optional[Dict[str, Any]] = None) -> Tuple[bool, str]:
        """Run a control command on the active printer, over LAN or Cloud. Returns (ok, error message)."""
        p = params or {}
        session = self.get_session()
        csess = self.get_cloud_session()
        try:
            if session is not None:
                if not session.public_telemetry().get("connected"):
                    return False, "The LAN printer is not connected."
                return self._run_lan_command(session, command, p)
            if csess is not None:
                csess.control(command, p)
                return True, ""
        except AnycubicCloudError as exc:
            cloud_log(f"Cloud command {command!r} failed: {exc}")
            return False, str(exc)
        except (TypeError, ValueError):
            return False, "Invalid value."
        except OSError as exc:
            return False, str(exc)
        return False, "No printer connected."

    @staticmethod
    def _run_lan_command(session: AnycubicLanSession, cmd: str, p: Dict[str, Any]) -> Tuple[bool, str]:
        box_id, slot = int(p.get("box_id", 0)), int(p.get("slot", 0))
        if cmd in ("pause", "resume", "stop"):
            ok = session.control_print(cmd)
        elif cmd == "speed":
            ok = session.set_speed_mode(int(p.get("mode", 2)))
        elif cmd == "temp":
            ok = session.set_temp(str(p.get("heater", "nozzle")), int(p.get("value", 0)))
        elif cmd == "preheat":
            ok = session.set_temp("nozzle", int(p.get("nozzle", 0))) and session.set_temp("bed", int(p.get("bed", 0)))
        elif cmd in FAN_FIELDS:
            ok = session.set_fan(int(p.get("value", 0)), FAN_FIELDS[cmd])
        elif cmd == "auto_feed":
            ok = session.set_auto_feed(box_id, bool(p.get("status", 1)))
        elif cmd == "light":
            ok = session.set_light(bool(p.get("status", 1)))
        elif cmd == "home":
            ok = session.home(str(p.get("axis", "XYZ")))
        elif cmd == "jog":
            ok = session.jog(str(p.get("axis", "X")), float(p.get("delta", 10.0)))
        elif cmd == "motor_off":
            ok = session.motor_off()
        elif cmd == "auto_level":
            ok = session.auto_level()
        elif cmd == "calibrate":
            items = valid_calibrations(p.get("items"))
            if not items:
                return False, "Select at least one calibration."
            ok = session.calibrate(items)
        elif cmd == "assist":
            ok = session.set_assist(assist_option(p.get("option")), bool(p.get("status")))
            session.publish("properties", "read", ["assistant_settings"], scope="web")
        elif cmd == "flush_volume":
            ok = session.set_flush_volume(int(p.get("value", 0)))
        elif cmd == "z_offset":
            ok = session.set_z_offset(float(p.get("offset", 0.0)))
        elif cmd == "airpure":
            ok = session.set_airpure(bool(p.get("status", 1)))
        elif cmd == "feed":
            ok = session.feed_filament(box_id, slot, str(p.get("type") or "PLA"))
        elif cmd == "unfeed":
            ok = session.unfeed_filament(box_id, slot)
        elif cmd == "set_slot":
            ok = session.set_slot_material(box_id, slot, str(p.get("type") or "PLA"), rgb_to_hex(*p["color"]))
        elif cmd == "set_dry":
            ok = session.set_ace_drying(box_id, bool(p.get("status", 1)), int(p.get("target_temp", 45)), int(p.get("duration", 240)))
        elif cmd == "list_files":
            ok = session.list_files(str(p.get("source", "local")))
        elif cmd == "delete_file":
            ok = session.delete_file(str(p.get("filename", "")), str(p.get("source", "local")))
        elif cmd == "print_file":
            ok = session.start_local_print_task(str(p.get("filename", "")), source=str(p.get("source", "local")))
        elif cmd == "extrude":
            dist = abs(float(p.get("dist", 15.0))) * (-1 if str(p.get("dir", "extrude")) == "retract" else 1)
            return session.run_gcode_snippet(f"M83\nG1 E{dist:.1f} F{max(60, int(p.get('speed', 150)))}\n")
        elif cmd == "gcode":
            return session.run_gcode_snippet(str(p.get("gcode", "")))
        else:
            return False, f"Unknown command: {cmd}"
        return (True, "") if ok else (False, "The command could not be sent to the printer.")

    def _run_native(self, dev_id: str, command: str, params: Optional[Dict[str, Any]] = None) -> int:
        """Run a Device tab command. Cloud requests go to the background so they never block OrcaSlicer's UI."""
        # A command meant for another printer must never reach the active one
        if self._lan_session_of(dev_id) is not None:
            return 0 if self.run_command(command, params)[0] else -1
        if command not in CLOUD_COMMANDS or self._cloud_session_of(dev_id) is None:
            return -1

        def _run() -> None:
            ok, err = self.run_command(command, params)
            if not ok:
                self._notify_pages({"type": "toast", "message": err})

        threading.Thread(target=_run, daemon=True).start()
        return 0

    # --- Message translation (OrcaSlicer Bambu JSON -> Anycubic MQTT / Cloud) ---

    def send_message_to_printer(self, dev_id: str, json_str: str, qos: int, flag: int) -> int:
        try:
            msg = json.loads(json_str)
        except Exception:
            return -7010

        info_obj = msg.get("info") if isinstance(msg.get("info"), dict) else {}
        if str(info_obj.get("command") or "") == "get_version":
            self._push_printer_version(dev_id)
            return 0

        sys_obj = msg.get("system") if isinstance(msg.get("system"), dict) else {}
        if str(sys_obj.get("command") or "") == "get_access_code":
            self._dispatch_orca_message(
                dev_id,
                {"system": {"command": "get_access_code", "access_code": "00000000"}},
            )
            return 0

        push_obj = msg.get("pushing") if isinstance(msg.get("pushing"), dict) else {}
        if str(push_obj.get("command") or "") == "pushall":
            self._push_printer_state(dev_id)
            return 0

        session = self.get_session()
        if not session:
            if self.get_cloud_client() is not None:
                return self.send_message(dev_id, json_str, qos, flag)
            return -1

        p = msg.get("print") or msg.get("system") or msg.get("pushing") or {}
        cmd = str(p.get("command") or "")

        if cmd == "pushall":
            self._push_printer_state(dev_id)
            return 0
        return self._dispatch_print_command(dev_id, cmd, p)

    def _dispatch_print_command(self, dev_id: str, cmd: str, p: Dict[str, Any]) -> int:
        """Translate the Bambu-style commands that work the same over LAN and Cloud."""
        try:
            if cmd in ("pause", "resume", "stop"):
                if self._lan_session_of(dev_id) is None and self._cloud_session_of(dev_id) is None:
                    return -1
                return 0 if self.run_command(cmd)[0] else -1
            if cmd == "print_speed":
                return self._run_native(dev_id, "speed", {"mode": int(p.get("param", 2))})
            if cmd == "ledctrl":
                return self._run_native(dev_id, "light", {"status": str(p.get("led_mode") or "on").lower() == "on"})
            if cmd == "gcode_line":
                return self._dispatch_gcode_line(dev_id, str(p.get("param") or ""))
            if cmd == "ams_filament_setting":
                ams_id = int(p.get("ams_id", 0))
                external = ams_id >= 254
                return self._run_native(dev_id, "set_slot", {
                    "box_id": -1 if external else ams_id,
                    "slot": 0 if external else int(p.get("tray_id", 0)),
                    "type": str(p.get("tray_type") or "PLA"),
                    "color": hex_to_rgb(f"#{str(p.get('tray_color') or 'FFFFFF')[:6]}"),
                })
        except (TypeError, ValueError):
            return -1
        return -7010

    def send_message(self, dev_id: str, json_str: str, qos: int, flag: int) -> int:
        # Cloud path fallback when printer is not in LAN mode
        client = self.get_cloud_client()
        if client is None:
            return self.send_message_to_printer(dev_id, json_str, qos, flag)
        try:
            msg = json.loads(json_str)
            info_obj = msg.get("info") if isinstance(msg.get("info"), dict) else {}
            if str(info_obj.get("command") or "") == "get_version":
                self._push_printer_version(dev_id)
                return 0
            sys_obj = msg.get("system") if isinstance(msg.get("system"), dict) else {}
            if str(sys_obj.get("command") or "") == "get_access_code":
                self._dispatch_orca_message(
                    dev_id,
                    {"system": {"command": "get_access_code", "access_code": "00000000"}},
                )
                return 0
            p = msg.get("print") or msg.get("pushing") or msg.get("system") or {}
            cmd = str(p.get("command") or "")
            if cmd == "pushall":
                self._push_printer_state(dev_id)
                return 0
            return self._dispatch_print_command(dev_id, cmd, p)
        except Exception:
            return -1

    def _dispatch_gcode_line(self, dev_id: str, param: str) -> int:
        results: List[int] = []
        for ln in param.splitlines():
            u = ln.strip().upper()
            m_nozzle = re.match(r"^M10[49]\s+S(\d+(?:\.\d+)?)", u)
            m_bed = re.match(r"^M1[49]0\s+S(\d+(?:\.\d+)?)", u)
            m_fan = re.match(r"^M106(?:\s+P\d+)?\s+S(\d+)", u)
            if m_nozzle:
                results.append(self._run_native(dev_id, "temp", {"heater": "nozzle", "value": int(float(m_nozzle.group(1)))}))
            elif m_bed:
                results.append(self._run_native(dev_id, "temp", {"heater": "bed", "value": int(float(m_bed.group(1)))}))
            elif m_fan:
                results.append(self._run_native(dev_id, "fan", {"value": int(round(int(m_fan.group(1)) * 100 / 255.0))}))
            elif u.startswith("M107"):
                results.append(self._run_native(dev_id, "fan", {"value": 0}))
            elif u.startswith("G28"):
                axis = "X" if "X" in u and "Y" not in u and "Z" not in u else ("Z" if "Z" in u and "X" not in u else "XYZ")
                results.append(self._native_home(dev_id, axis))
            elif u.startswith("G29"):
                results.append(self._run_native(dev_id, "auto_level"))
            elif u.startswith(("M84", "M18")):
                results.append(self._run_native(dev_id, "motor_off"))
        if results:
            return min(results)
        return self._run_native(dev_id, "gcode", {"gcode": param})

    def _native_home(self, dev_id: str, axis: str) -> int:
        # The cloud has no single "home everything" order; Z has its own button in the Workbench
        if axis == "XYZ" and self.get_session() is None:
            axis = "XY"
        return self._run_native(dev_id, "home", {"axis": axis})

    # --- Direct command_* overrides ---

    def command_set_nozzle(self, dev_id: str, temp: int, sequence_id: int, lan_mode: bool) -> int:
        return self._run_native(dev_id, "temp", {"heater": "nozzle", "value": temp})

    def command_set_bed(self, dev_id: str, temp: int, supports_mqtt_bed_ctrl: bool, sequence_id: int, lan_mode: bool) -> int:
        return self._run_native(dev_id, "temp", {"heater": "bed", "value": temp})

    def command_go_home(self, dev_id: str, is_printing: bool, supports_mqtt_homing: bool, sequence_id: int, lan_mode: bool) -> int:
        return self._native_home(dev_id, "X" if is_printing else "XYZ")

    def command_auto_leveling(self, dev_id: str, sequence_id: int, lan_mode: bool) -> int:
        return self._run_native(dev_id, "auto_level")

    def command_xyz_abs(self, dev_id: str, sequence_id: int, lan_mode: bool) -> int:
        return 0

    def command_axis_control(
        self,
        dev_id: str,
        axis: str,
        unit: float,
        input_val: float,
        speed: int,
        is_core_xy: bool,
        supports_mqtt_axis_control: bool,
        sequence_id: int,
        lan_mode: bool,
    ) -> int:
        dist = float(unit) * float(input_val)
        ax = axis.upper()
        if ax in ("X", "Y", "Z"):
            return self._run_native(dev_id, "jog", {"axis": ax, "delta": dist})
        if ax == "E":
            if self.get_session() is None:
                return -1  # over Cloud the length cannot be set, so an exact Device tab move is not possible
            return self._run_native(dev_id, "extrude", {"dir": "retract" if dist < 0 else "extrude", "dist": abs(dist), "speed": speed})
        return -1

    def command_ams_select_tray(self, dev_id: str, tray_id: str, sequence_id: int, lan_mode: bool) -> int:
        idx = int(tray_id)
        if idx == 255:  # unload
            slots = (self.get_active_telemetry() or {}).get("filaments") or []
            loaded = next((f for f in slots if f.get("loaded") and int(f.get("box_id", -1)) >= 0), {})
            return self._run_native(dev_id, "unfeed", {"box_id": loaded.get("box_id", 0), "slot": loaded.get("box_slot", 0)})
        if not 0 <= idx < 16:
            return -1
        return self._run_native(dev_id, "feed", {"box_id": idx // 4, "slot": idx % 4})

    def command_ams_refresh_rfid(self, dev_id: str, ams_id: int, slot_id: int, sequence_id: int, lan_mode: bool) -> int:
        session = self._lan_session_of(dev_id)
        if session is not None:
            return 0 if session.publish("multiColorBox", "getInfo", None, scope="slicer") else -1
        return 0 if self._push_printer_state(dev_id) else -1

    def command_ams_calibrate(self, dev_id: str, ams_id: int, sequence_id: int, lan_mode: bool) -> int:
        return -7020

    def _on_device_tab_snapshot_poll(self) -> None:
        self._device_tab_play_requested_ts = time.monotonic()
        cloud_log("Device tab requested snapshot; triggering camera play in Workbench")
        self._notify_pages({"type": "camera_command", "command": "play"})

    def consume_pending_device_play(self) -> bool:
        ts = self._device_tab_play_requested_ts
        if ts > 0 and (time.monotonic() - ts) < 20.0:
            self._device_tab_play_requested_ts = 0.0
            return True
        return False

    def command_start_camera(self, dev_id: str) -> int:
        session = self.get_session()
        if session:
            session.start_camera()
            self._notify_pages({"type": "camera_command", "command": "play"})
            return 0
        if self.get_cloud_client() is not None and (self._selected_cloud_printer_id > 0 or str(dev_id or "").isdigit()):
            self._notify_pages({"type": "camera_command", "command": "play"})
            return 0
        return -1

    # --- Upload & Print execution ---

    def _lan_session_for_job(self, dev_id: str, dev_ip: str) -> Optional[AnycubicLanSession]:
        """The LAN session of the printer chosen for this job; connects to it when another one is active."""
        session = self.get_session()
        if _is_lan_host(dev_ip):
            if session is None or session.ip != dev_ip:
                self.connect_lan_ip(dev_ip, dev_id=dev_id)
                session = self.get_session()
                deadline = time.monotonic() + 8.0
                while session is not None and not session.public_telemetry().get("connected") and time.monotonic() < deadline:
                    time.sleep(0.1)
            return session
        return self._lan_session_of(dev_id)

    def _upload_and_maybe_print(
        self,
        params: Any,
        start_after: bool,
        update_fn: Any,
        cancel_fn: Any,
    ) -> int:
        filename = str(getattr(params, "filename", "") or "")
        project_name = str(getattr(params, "project_name", "") or "")
        dev_ip = str(getattr(params, "dev_ip", "") or "").strip()
        dev_id = str(getattr(params, "dev_id", "") or "").strip()

        # Route Cloud printers transparently through AnycubicCloudClient
        is_cloud_target = (
            dev_ip == CLOUD_HOST
            or (
                self.get_cloud_client() is not None
                and not _is_lan_host(dev_ip)
                and self._lan_session_of(dev_id) is None
                and (dev_id.isdigit() or (not dev_id and self._selected_cloud_printer_id > 0))
            )
        )
        if is_cloud_target:
            if project_name == "verify_job":
                return 0 if self.get_cloud_client() is not None else -5010
            if start_after:
                return self.start_print(params, update_fn, cancel_fn, None)
            # Upload-only to Cloud storage
            client = self.get_cloud_client()
            if client is None:
                return -5010
            path = Path(filename)
            if not path.is_file():
                return -14
            try:
                plate_idx = int(getattr(params, "plate_index", 0) or 0)
                remote_name, gcode_bytes = extract_printable_gcode(path, project_name=project_name, plate_index=plate_idx)
                cloud_log(f"Cloud upload-only: source={path.name!r} -> {remote_name!r} ({len(gcode_bytes)} bytes)")
                if update_fn:
                    update_fn(4, 30, f"Uploading {remote_name} to Anycubic Cloud...")
                client.upload_bytes(remote_name, gcode_bytes)
                if update_fn:
                    update_fn(6, 100, "3")
                return 0
            except (AnycubicCloudError, PermissionError, OSError) as exc:
                cloud_log(f"Cloud upload-only failed: {exc}")
                if update_fn:
                    update_fn(7, -5010, str(exc))
                return -5010

        # OrcaSlicer connection check before LAN print
        if project_name == "verify_job":
            active = self._lan_session_of(dev_id)
            host = dev_ip if _is_lan_host(dev_ip) else (active.ip if active is not None else "")
            try:
                if not host:
                    return -4020
                probe_printer_info(host, timeout=3.0)
                return 0
            except Exception:
                return -4020

        path = Path(filename)
        if not path.is_file():
            return -14
        if cancel_fn and cancel_fn():
            return -18
        session = self._lan_session_for_job(dev_id, dev_ip)
        if session is None:
            return -4020

        content = add_paint_info(path.read_bytes())
        remote_name = sanitize_filename(project_name or path.name)
        if not (remote_name.lower().endswith(".gcode") or remote_name.lower().endswith(".3mf")):
            remote_name += path.suffix or ".gcode.3mf"

        def _prog(pct: int) -> None:
            if update_fn:
                update_fn(1, pct, f"Uploading {remote_name}...")

        if update_fn:
            update_fn(0, 0, "Preparing upload...")
        try:
            ok, err = session.upload_file_bytes(content, remote_name, progress_cb=_prog)
        except Exception as exc:
            if update_fn:
                update_fn(7, -4020, str(exc))
            return -4020

        if not ok:
            if update_fn:
                update_fn(7, -4020, err)
            return -4020

        if cancel_fn and cancel_fn():
            return -18

        if start_after:
            if update_fn:
                update_fn(3, 100, "Starting print on Anycubic printer...")
            ams_mapping = build_anycubic_ams_mapping_from_params(params, session.public_telemetry().get("filaments"))
            use_ams = bool(getattr(params, "task_use_ams", bool(ams_mapping)))
            pdef = self.get_print_defaults()
            started = session.start_local_print_task(
                filename=remote_name,
                filesize=len(content),
                file_md5=hashlib.md5(content).hexdigest().lower(),
                use_ams=use_ams,
                ams_box_mapping=ams_mapping,
                auto_leveling=bool(getattr(params, "task_bed_leveling", True)),
                vibration_compensation=bool(getattr(params, "task_vibration_cali", False)) or pdef["vibration_compensation"],
                flow_calibration=bool(getattr(params, "task_flow_cali", False)),
                timelapse=bool(getattr(params, "task_record_timelapse", False)),
            )
            if not started:
                if update_fn:
                    update_fn(7, -4020, "Failed to publish print:start over MQTT")
                return -4020

        if update_fn:
            update_fn(6, 100, "3")
        return 0

    def start_send_gcode_to_sdcard(self, params: Any, update_fn: Any, cancel_fn: Any, wait_fn: Any) -> int:
        return self._upload_and_maybe_print(params, start_after=False, update_fn=update_fn, cancel_fn=cancel_fn)

    def start_local_print(self, params: Any, update_fn: Any, cancel_fn: Any) -> int:
        return self._upload_and_maybe_print(params, start_after=True, update_fn=update_fn, cancel_fn=cancel_fn)

    def start_local_print_with_record(self, params: Any, update_fn: Any, cancel_fn: Any, wait_fn: Any) -> int:
        return self._upload_and_maybe_print(params, start_after=True, update_fn=update_fn, cancel_fn=cancel_fn)

    def start_sdcard_print(self, params: Any, update_fn: Any, cancel_fn: Any) -> int:
        session = self._lan_session_for_job(
            str(getattr(params, "dev_id", "") or "").strip(), str(getattr(params, "dev_ip", "") or "").strip()
        )
        if not session:
            return -4020
        dst_file = str(getattr(params, "dst_file", "") or getattr(params, "filename", "") or "")
        if not dst_file:
            return -14
        ok = session.start_local_print_task(
            filename=dst_file,
            use_ams=bool(getattr(params, "task_use_ams", True)),
            ams_box_mapping=build_anycubic_ams_mapping_from_params(params, session.public_telemetry().get("filaments")),
            auto_leveling=bool(getattr(params, "task_bed_leveling", True)),
            vibration_compensation=bool(getattr(params, "task_vibration_cali", False)),
            flow_calibration=bool(getattr(params, "task_flow_cali", False)),
            timelapse=bool(getattr(params, "task_record_timelapse", False)),
        )
        if update_fn:
            update_fn(6 if ok else 7, 100 if ok else -4020, "Started" if ok else "Failed")
        return 0 if ok else -4020

    def start_print(self, params: Any, update_fn: Any, cancel_fn: Any, wait_fn: Any) -> int:
        """Cloud print path using AnycubicCloudClient."""
        client = self.get_cloud_client()
        if client is None:
            # Fallback to LAN if IP is provided
            if getattr(params, "dev_ip", ""):
                return self.start_local_print(params, update_fn, cancel_fn)
            if update_fn:
                update_fn(7, -5010, "Anycubic Cloud token not configured")
            return -5010

        dev_id = str(getattr(params, "dev_id", "") or "").strip()
        if dev_id and not dev_id.isdigit():
            # A LAN printer: never fall back to whichever Cloud printer is selected in the Workbench
            if _is_lan_host(str(getattr(params, "dev_ip", "") or "").strip()):
                return self.start_local_print(params, update_fn, cancel_fn)
            if update_fn:
                update_fn(7, -5010, "This printer is not an Anycubic Cloud printer")
            return -5010

        path = Path(str(getattr(params, "filename", "") or ""))
        if not path.is_file():
            return -14
        try:
            project_name = str(getattr(params, "project_name", "") or "")
            plate_idx = int(getattr(params, "plate_index", 0) or 0)
            remote_name, gcode_bytes = extract_printable_gcode(path, project_name=project_name, plate_index=plate_idx)
            printer_id = int(dev_id or 0) or self._selected_cloud_printer_id
            if printer_id <= 0:
                if update_fn:
                    update_fn(7, -5010, "No Anycubic Cloud printer selected")
                return -5010

            def _on_prog(pct: int, msg: str) -> None:
                if update_fn:
                    # Use stage 4 (PrintingStageRecord -> "Sending print configuration") so OrcaSlicer's
                    # C++ PrintJob does not overwrite Cloud progress with hardcoded "Sending print job over LAN".
                    update_fn(4, min(90, max(5, int(pct))), msg)

            cloud_log(f"Cloud print job: printer=#{printer_id} source={path.name!r} plate={plate_idx} -> {remote_name!r} ({len(gcode_bytes)} bytes)")
            if update_fn:
                update_fn(4, 10, f"Uploading {remote_name} to Anycubic Cloud...")
            uploaded = client.upload_bytes(remote_name, gcode_bytes, progress_cb=_on_prog)
            if cancel_fn and cancel_fn():
                return -18
            if update_fn:
                update_fn(4, 95, "Submitting cloud print job...")
            file_id = uploaded.get("file_id")
            if file_id is None:
                if update_fn:
                    update_fn(7, -5010, "Cloud upload did not return a file_id")
                return -5010
            csess = self._cloud_session_of(str(printer_id))
            filaments = csess.public_telemetry().get("filaments") if csess is not None else None
            if not filaments:
                try:
                    filaments = self._fetch_cloud_snapshot(client, printer_id).get("filaments")
                except (AnycubicCloudError, OSError) as exc:
                    cloud_log(f"Cloud filaments of printer #{printer_id} unavailable: {exc}")
            ams_mapping = build_anycubic_ams_mapping_from_params(params, filaments)
            pdef = self.get_print_defaults()
            task_settings = {
                "auto_leveling": bool(getattr(params, "task_bed_leveling", True)),
                "vibration_compensation": bool(getattr(params, "task_vibration_cali", False)) or pdef["vibration_compensation"],
                "flow_calibration": bool(getattr(params, "task_flow_cali", False)),
                "timelapse": bool(getattr(params, "task_record_timelapse", False)),
                "ai_detect": pdef["ai_detect"],
            }
            cloud_log(f"Cloud sendFile: printer=#{printer_id} file_id={file_id} ams_mapping={ams_mapping} settings={task_settings}")
            client.start_print(
                printer_id=printer_id,
                file_id=file_id,
                ams_box_mapping=ams_mapping,
                task_settings=task_settings,
            )
            if update_fn:
                # PrintJob.cpp formats stage 6 info as "... jump to the device page in %ss"
                update_fn(6, 100, "3")
            return 0
        except (AnycubicCloudError, PermissionError, OSError) as exc:
            cloud_log(f"Cloud print failed: {exc}")
            if update_fn:
                update_fn(7, -5010, str(exc))
            return -5010

    # --- Required account/cert stubs ---

    def check_cert(self) -> int:
        return 0

    def install_device_cert(self, dev_id: str, lan_only: bool) -> None:
        return None

    def ping_bind(self, ping_code: str) -> int:
        return 0

    def bind(self, dev_ip: str, dev_id: str, dev_model: str, sec_link: str, timezone: str, improved: bool, update_fn: Any) -> int:
        if update_fn:
            update_fn(5, 0, "Bound in LAN mode")
        return 0

    def unbind(self, dev_id: str) -> int:
        if dev_id == self._selected_dev_id:
            self.disconnect_printer()
            self._selected_dev_id = ""
        return 0
