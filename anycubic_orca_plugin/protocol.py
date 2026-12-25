"""Anycubic LAN protocol engine (SSDP, HTTP /info + signed /ctrl + AES-CBC, MQTT-over-TLS :9883)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import socket
import ssl
import string
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

_VENDOR_DIR = str(Path(__file__).resolve().parent / "_vendor")
if _VENDOR_DIR not in sys.path:
    sys.path.insert(0, _VENDOR_DIR)

import pyaes  # noqa: E402
import paho.mqtt.client as mqtt  # noqa: E402

from .cloud import CALIBRATIONS, http_open, parse_assist_settings  # noqa: E402

PRINTER_HTTP_PORT = 18910
PRINTER_MQTT_PORT = 9883
CLIENT_USER_AGENT = "AnycubicSlicerNext/2.0.0.7"
CLIENT_BBL_VERSION = "01.03.09.04"

# Known Anycubic modelId -> human-friendly model name + OrcaSlicer model_id slug
# Numbers as in the machine table of the official slicer
MODEL_ID_MAP: Dict[str, Tuple[str, str]] = {
    "20021": ("Anycubic Kobra 2 Pro", "anycubic-anycubic-kobra-2-pro"),
    "20022": ("Anycubic Kobra 2 Plus", "anycubic-anycubic-kobra-2-plus"),
    "20023": ("Anycubic Kobra 2 Max", "anycubic-anycubic-kobra-2-max"),
    "20024": ("Anycubic Kobra 3", "anycubic-anycubic-kobra-3"),
    "20025": ("Anycubic Kobra S1", "anycubic-anycubic-kobra-s1"),
    "20026": ("Anycubic Kobra 3 Max", "anycubic-anycubic-kobra-3-max"),
    "20027": ("Anycubic Kobra 3 V2", "anycubic-anycubic-kobra-3-v2"),
    "20028": ("Anycubic Kobra 4", "anycubic-anycubic-kobra-4"),
    "20029": ("Anycubic Kobra S1 Max", "anycubic-anycubic-kobra-s1-max"),
    "20030": ("Anycubic Kobra X", "anycubic-anycubic-kobra-x"),
    "20031": ("Anycubic Kobra S1 V2", "anycubic-anycubic-kobra-s1"),  # OrcaSlicer has no S1 V2 profile yet
    "20032": ("Anycubic Kobra 3 Max V2", "anycubic-anycubic-kobra-3-max-v2"),
}


def _as_int(value: Any, fallback: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _as_float(value: Any, fallback: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


def _msgid() -> str:
    return "".join(random.choices(string.hexdigits.lower(), k=32))


def rgb_to_hex(r: int, g: int, b: int) -> str:
    return f"#{max(0, min(255, r)):02x}{max(0, min(255, g)):02x}{max(0, min(255, b)):02x}"


def hex_to_rgb(hex_str: str, fallback: Tuple[int, int, int] = (35, 163, 199)) -> List[int]:
    if isinstance(hex_str, (list, tuple)) and len(hex_str) >= 3:
        return [max(0, min(255, _as_int(hex_str[i], fallback[i]))) for i in range(3)]
    s = str(hex_str or "").strip().lstrip("#")
    if len(s) >= 6:
        try:
            return [int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)]
        except ValueError:
            pass
    return list(fallback)


def sanitize_filename(raw_name: str) -> str:
    base = (raw_name or "").replace("\\", "/").split("/")[-1].strip()
    return base or "print.gcode"


def start_filename_for_print(filename: str) -> str:
    target = filename
    if target.lower().endswith(".3mf"):
        target = target[:-4]
    if not target.lower().endswith(".gcode"):
        target += ".gcode"
    return target


def map_model_id_to_orca(model_id: str, device_name: str = "") -> str:
    mid = str(model_id or "").strip()
    if mid in MODEL_ID_MAP:
        return MODEL_ID_MAP[mid][1]
    name_low = (device_name or "").lower()
    # Longest name first, so that "Kobra S1 Max" is not taken for a "Kobra S1"
    for friendly, slug in sorted(MODEL_ID_MAP.values(), key=lambda m: -len(m[0])):
        if friendly.lower().replace("anycubic ", "") in name_low:
            return slug
    return f"anycubic-model-{mid}" if mid else "anycubic-anycubic-kobra-3"


def probe_printer_info(ip: str, timeout: float = 3.0) -> Dict[str, Any]:
    """Query GET http://<ip>:18910/info."""
    req = urllib.request.Request(
        f"http://{ip}:{PRINTER_HTTP_PORT}/info",
        headers={"User-Agent": CLIENT_USER_AGENT},
    )
    with http_open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))


def fetch_lan_credentials(ip: str, timeout: float = 4.0) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Run /info -> signed /ctrl -> AES-128-CBC decrypt handshake. Returns (info, creds)."""
    info = probe_printer_info(ip, timeout=timeout)
    token = str(info.get("token") or "")
    if len(token) < 32:
        raise RuntimeError("Printer /info did not return a valid 32-character LAN token")

    ts = int(time.time() * 1000)
    nonce = "".join(random.choices(string.ascii_letters + string.digits, k=6))
    k1 = token[:16]
    k2 = token[16:32]
    sign = hashlib.md5((hashlib.md5(k1.encode()).hexdigest() + str(ts) + nonce).encode()).hexdigest()

    ctrl_base = info.get("ctrlInfoUrl") or f"http://{ip}:{PRINTER_HTTP_PORT}/ctrl"
    url = f"{ctrl_base}?ts={ts}&nonce={nonce}&sign={sign}&did=orca-plugin"

    req = urllib.request.Request(
        url,
        data=b"",
        headers={"Content-Length": "0", "User-Agent": CLIENT_USER_AGENT},
        method="POST",
    )
    with http_open(req, timeout=timeout) as resp:
        res = json.loads(resp.read().decode("utf-8", errors="ignore"))

    data = res.get("data") or {}
    iv = str(data.get("token") or "").encode("utf-8")
    raw = base64.b64decode(data.get("info") or "")
    decrypter = pyaes.Decrypter(pyaes.AESModeOfOperationCBC(k2.encode("utf-8"), iv=iv))
    plain = decrypter.feed(raw) + decrypter.feed()
    creds = json.loads(plain.decode("utf-8"))
    return info, creds


def discover_printers_ssdp(timeout: float = 2.5) -> List[Dict[str, Any]]:
    """Discover Anycubic LAN printers via SSDP multicast (239.255.255.250:1900, ST: ac:3dprinter:all)."""
    found_ips: List[str] = []
    seen = set()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        except OSError:
            pass
        sock.settimeout(0.25)

        for st in ("ac:3dprinter:all", "ssdp:all"):
            packet = (
                "M-SEARCH * HTTP/1.1\r\n"
                "Host: 239.255.255.250:1900\r\n"
                f"ST: {st}\r\n"
                'Man: "ssdp:discover"\r\n'
                "MX: 3\r\n\r\n"
            ).encode("ascii")
            try:
                sock.sendto(packet, ("239.255.255.250", 1900))
            except OSError:
                pass

        deadline = time.monotonic() + max(0.4, float(timeout))
        while time.monotonic() < deadline:
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            text = data.decode("utf-8", errors="ignore").lower()
            ip = addr[0]
            if ip not in seen and ("ac:3dprinter" in text or "anycubic" in text or "18910" in text):
                seen.add(ip)
                found_ips.append(ip)
    finally:
        sock.close()

    printers: List[Dict[str, Any]] = []
    for ip in found_ips:
        entry = {
            "ip": ip,
            "dev_ip": ip,
            "dev_id": f"anycubic-{ip.replace('.', '-')}",
            "dev_name": "Anycubic Printer",
            "model_id": "",
            "dev_type": "anycubic-anycubic-kobra-3",
            "firmware": "",
            "cn": "",
        }
        try:
            info = probe_printer_info(ip, timeout=2.0)
            mid = str(info.get("modelId") or "")
            name = info.get("deviceName") or info.get("modelName") or MODEL_ID_MAP.get(mid, ("Anycubic Printer", ""))[0]
            cn = str(info.get("cn") or "")
            entry["dev_name"] = name
            entry["model_id"] = mid
            entry["dev_type"] = map_model_id_to_orca(mid, name)
            entry["firmware"] = str(info.get("firmwareVersion") or info.get("firmware") or info.get("version") or "")
            entry["cn"] = cn
            if cn:
                entry["dev_id"] = cn
        except Exception:
            pass
        printers.append(entry)
    return printers


class AnycubicLanSession:
    """Thread-safe LAN MQTT + HTTP session for a single Anycubic printer."""

    def __init__(
        self,
        ip: str,
        on_connect_cb: Optional[Callable[[bool, str, str], None]] = None,
        on_telemetry_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.ip = ip.strip()
        self.on_connect_cb = on_connect_cb
        self.on_telemetry_cb = on_telemetry_cb

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        self._mqtt: Optional[mqtt.Client] = None

        self.model_id: str = ""
        self.device_id: str = ""
        self.creds: Dict[str, Any] = {}
        self.telemetry: Dict[str, Any] = {
            "connected": False,
            "ip": self.ip,
            "model": "Anycubic Printer",
            "model_id": "",
            "device_id": "",
            "firmware": "",
            "cn": "",
            "state": "idle",
            "progress": 0,
            "job_name": "",
            "curr_layer": 0,
            "total_layers": 0,
            "print_time": 0,
            "remain_time": 0,
            "nozzle_temp": 0.0,
            "target_nozzle_temp": 0.0,
            "bed_temp": 0.0,
            "target_bed_temp": 0.0,
            "camera_url": "",
            "camera_active": False,
            "upload_url": f"http://{self.ip}:{PRINTER_HTTP_PORT}/gcode_upload",
            "light": 1,
            "fan": 0,
            "speed_mode": 2,
            "has_multi_color_box": False,
            "max_box_num": 0,
            "material_boxes": [],
            "external_spool": None,
            "filaments": [],
            "drying_status": [],
            "ace_boxes": [],
            "files": {"local": [], "udisk": [], "video": []},
            "skipped_objects": [],
            # Stay None on firmware without the "properties" topic; the page then hides these controls
            "assist": None,
            "calibrations": None,
            "flush_volume": None,
            "last_error": "",
            "last_error_code": 0,
        }

    def start(self) -> None:
        self._stop_event.clear()
        self._worker_thread = threading.Thread(target=self._run_loop, name=f"anycubic-lan-{self.ip}", daemon=True)
        self._worker_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            client = self._mqtt
            self._mqtt = None
        if client is not None:
            try:
                client.disconnect()
                client.loop_stop()
            except Exception:
                pass
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=2.0)

    def public_telemetry(self) -> Dict[str, Any]:
        with self._lock:
            snap = dict(self.telemetry)
        snap.pop("upload_url", None)
        return snap

    def _emit_telemetry(self) -> None:
        if self.on_telemetry_cb:
            try:
                self.on_telemetry_cb(self.public_telemetry())
            except Exception:
                pass

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                info, creds = fetch_lan_credentials(self.ip, timeout=4.0)
                with self._lock:
                    self.creds = creds
                    self.model_id = str(creds.get("modelId") or info.get("modelId") or "")
                    self.device_id = str(creds.get("deviceId") or info.get("cn") or "")
                    self.telemetry["model"] = info.get("deviceName") or info.get("modelName") or MODEL_ID_MAP.get(self.model_id, ("Anycubic Printer", ""))[0]
                    self.telemetry["model_id"] = self.model_id
                    self.telemetry["device_id"] = self.device_id
                    self.telemetry["firmware"] = str(info.get("firmwareVersion") or info.get("version") or "")
                    self.telemetry["cn"] = str(info.get("cn") or "")
            except PermissionError as exc:
                if self.on_connect_cb:
                    self.on_connect_cb(False, self.device_id or self.ip, str(exc))
                self._stop_event.wait(12.0)
                continue
            except Exception as exc:
                if self.on_connect_cb:
                    self.on_connect_cb(False, self.device_id or self.ip, str(exc))
                self._stop_event.wait(3.0)
                continue

            if not self.model_id or not self.device_id:
                self._stop_event.wait(3.0)
                continue

            try:
                nonce = "".join(random.choices(string.ascii_letters + string.digits, k=6))
                client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"orca-ac-{nonce}")
                client.username_pw_set(self.creds.get("username"), self.creds.get("password"))
                client.tls_set(cert_reqs=ssl.CERT_NONE)
                client.tls_insecure_set(True)
                client.on_connect = self._on_mqtt_connect
                client.on_disconnect = self._on_mqtt_disconnect
                client.on_message = self._on_mqtt_message
                with self._lock:
                    self._mqtt = client
                client.connect(self.ip, PRINTER_MQTT_PORT, 60)
                client.loop_start()

                while not self._stop_event.wait(2.5):
                    self.query_all()
            except PermissionError as exc:
                with self._lock:
                    self.telemetry["connected"] = False
                if self.on_connect_cb:
                    self.on_connect_cb(False, self.device_id, str(exc))
                self._stop_event.wait(12.0)
            except Exception as exc:
                with self._lock:
                    self.telemetry["connected"] = False
                if self.on_connect_cb:
                    self.on_connect_cb(False, self.device_id, str(exc))
                self._stop_event.wait(3.0)

    def _on_mqtt_connect(self, client: Any, userdata: Any, flags: Any, rc: Any, properties: Any = None) -> None:
        with self._lock:
            self.telemetry["connected"] = True
            topic = f"anycubic/anycubicCloud/v1/printer/public/{self.model_id}/{self.device_id}/#"
        client.subscribe(topic)
        self.query_all()
        if self.on_connect_cb:
            self.on_connect_cb(True, self.device_id, "connected")
        self._emit_telemetry()

    def _on_mqtt_disconnect(self, client: Any, userdata: Any, *args: Any) -> None:
        with self._lock:
            self.telemetry["connected"] = False
        if not self._stop_event.is_set():
            if self.on_connect_cb:
                self.on_connect_cb(False, self.device_id, "disconnected")
            self._emit_telemetry()

    def publish(self, topic_type: str, action: str, data: Any = None, scope: str = "slicer") -> bool:
        with self._lock:
            client = self._mqtt
            mid = self.model_id
            did = self.device_id
        if not client or not mid or not did:
            return False
        topic = f"anycubic/anycubicCloud/v1/{scope}/printer/{mid}/{did}/{topic_type}"
        payload = {
            "type": topic_type,
            "action": action,
            "msgid": _msgid(),
            "timestamp": int(time.time() * 1000),
            "data": data,
        }
        try:
            client.publish(topic, json.dumps(payload))
            return True
        except Exception:
            return False

    def query_all(self) -> None:
        for q_type in ("tempature", "fan", "status", "peripherie", "multiColorBox", "extfilbox", "info", "light", "extrudeControl"):
            action = "getInfo" if q_type in ("multiColorBox", "extfilbox", "extrudeControl") else "query"
            self.publish(q_type, action, None, scope="slicer")
        self.publish("properties", "read", ["assistant_settings"], scope="web")

    def _on_mqtt_message(self, client: Any, userdata: Any, msg: Any) -> None:
        try:
            payload = json.loads(msg.payload.decode("utf-8", errors="ignore"))
            parts = msg.topic.split("/")
            topic_type = parts[-2] if len(parts) >= 2 else ""
            self.apply_mqtt_report(topic_type, payload)
            self._emit_telemetry()
        except Exception:
            pass

    def apply_mqtt_report(self, topic_type: str, payload: Dict[str, Any]) -> None:
        """Apply an incoming Anycubic MQTT report to internal telemetry."""
        code = _as_int(payload.get("code"), 200)
        msg_str = str(payload.get("msg") or "")
        state_str = str(payload.get("state") or "")
        data = payload.get("data")

        if topic_type == "properties":
            assist = parse_assist_settings(data) if code in (0, 200) else None
            if assist is not None:
                with self._lock:  # reports may carry only the changed options
                    self.telemetry["assist"] = {**(self.telemetry["assist"] or {}), **assist}
                    self.telemetry["calibrations"] = {name: None for name in CALIBRATIONS}
            return

        with self._lock:
            if (code not in (0, 200) or state_str in ("failed", "abnormal")) and msg_str:
                self.telemetry["last_error"] = msg_str
                self.telemetry["last_error_code"] = code

            if topic_type in ("tempature", "temp") and isinstance(data, dict):
                self.telemetry["nozzle_temp"] = _as_float(data.get("curr_nozzle_temp"), self.telemetry["nozzle_temp"])
                self.telemetry["target_nozzle_temp"] = _as_float(data.get("target_nozzle_temp"), self.telemetry["target_nozzle_temp"])
                self.telemetry["bed_temp"] = _as_float(data.get("curr_hotbed_temp"), self.telemetry["bed_temp"])
                self.telemetry["target_bed_temp"] = _as_float(data.get("target_hotbed_temp"), self.telemetry["target_bed_temp"])

            elif topic_type == "info" and isinstance(data, dict):
                temp = data.get("temp") or {}
                if isinstance(temp, dict):
                    self.telemetry["nozzle_temp"] = _as_float(temp.get("curr_nozzle_temp"), self.telemetry["nozzle_temp"])
                    self.telemetry["target_nozzle_temp"] = _as_float(temp.get("target_nozzle_temp"), self.telemetry["target_nozzle_temp"])
                    self.telemetry["bed_temp"] = _as_float(temp.get("curr_hotbed_temp"), self.telemetry["bed_temp"])
                    self.telemetry["target_bed_temp"] = _as_float(temp.get("target_hotbed_temp"), self.telemetry["target_bed_temp"])
                proj = data.get("project") or {}
                if isinstance(proj, dict):
                    if "state" in proj:
                        self.telemetry["state"] = str(proj.get("state") or self.telemetry["state"])
                    self.telemetry["progress"] = _as_int(proj.get("progress"), self.telemetry["progress"])
                    if proj.get("filename"):
                        self.telemetry["job_name"] = str(proj["filename"])
                    self.telemetry["curr_layer"] = _as_int(proj.get("curr_layer"), self.telemetry["curr_layer"])
                    self.telemetry["total_layers"] = _as_int(proj.get("total_layers"), self.telemetry["total_layers"])
                    # The printer counts both in minutes; telemetry uses seconds
                    if proj.get("remain_time") is not None:
                        self.telemetry["remain_time"] = 60 * _as_int(proj["remain_time"], 0)
                    if proj.get("print_time") is not None:
                        self.telemetry["print_time"] = 60 * _as_int(proj["print_time"], 0)
                    self.telemetry["speed_mode"] = _as_int(proj.get("print_speed_mode"), self.telemetry["speed_mode"])
                urls = data.get("urls") or {}
                if isinstance(urls, dict):
                    if urls.get("rtspUrl"):
                        self.telemetry["camera_url"] = str(urls["rtspUrl"])
                    if urls.get("fileUploadurl"):
                        self.telemetry["upload_url"] = str(urls["fileUploadurl"])

            elif topic_type == "status" and state_str:
                # "busy" is coarser than the job state from info/report and must not hide e.g. "paused"
                if state_str != "busy" or str(self.telemetry["state"]).lower() in ("", "idle", "free", "finished", "complete", "completed", "stoped", "stopped", "failed"):
                    self.telemetry["state"] = state_str

            elif topic_type == "fan" and isinstance(data, dict):
                self.telemetry["fan"] = _as_int(data.get("fan_speed_pct", data.get("speed")), self.telemetry["fan"])

            elif topic_type == "light" and isinstance(data, dict):
                lights = data.get("lights") or []
                if isinstance(lights, list) and lights:
                    self.telemetry["light"] = _as_int(lights[0].get("status"), self.telemetry["light"])
                    self.telemetry["light_known"] = True

            elif topic_type == "multiColorBox" and isinstance(data, dict):
                self._apply_multi_color_box(data)

            elif topic_type == "extfilbox" and isinstance(data, dict):
                self._apply_external_spool(data)

            elif topic_type == "file" and isinstance(data, dict):
                action = str(payload.get("action") or "")
                records = data.get("records") or data.get("list") or data.get("files") or []
                if isinstance(records, list):
                    if action == "listLocal":
                        self.telemetry["files"]["local"] = records
                    elif action == "listUdisk":
                        self.telemetry["files"]["udisk"] = records
                    elif action == "listVideo":
                        self.telemetry["files"]["video"] = records

            elif topic_type == "skip" and isinstance(data, dict):
                skipped = data.get("skip_objs") or data.get("model_objects_skip_parts") or []
                if isinstance(skipped, list):
                    self.telemetry["skipped_objects"] = skipped

            elif topic_type == "video" and isinstance(data, dict):
                for key in ("flvUrl", "httpUrl", "mjpegUrl", "streamUrl", "rtspUrl", "url"):
                    val = data.get(key)
                    if val and isinstance(val, str) and val.strip():
                        self.telemetry["camera_url"] = val.strip()
                        self.telemetry["camera_active"] = True
                        break
                action = str(payload.get("action") or "")
                if action == "stopCapture":
                    self.telemetry["camera_active"] = False
                elif action == "startCapture":
                    self.telemetry["camera_active"] = True

    def _apply_multi_color_box(self, data: Dict[str, Any]) -> None:
        box_list = data.get("multi_color_box") or []
        if not isinstance(box_list, list):
            return
        self.telemetry["has_multi_color_box"] = len(box_list) > 0
        self.telemetry["max_box_num"] = _as_int(data.get("max_box_num"), max(len(box_list), self.telemetry["max_box_num"]))

        boxes = []
        drying = []
        ace_boxes = []
        from .cloud import ace_box_summary

        has_ace = any(_as_int(b.get("id"), -1) >= 0 for b in box_list if isinstance(b, dict))
        has_rack = any(_as_int(b.get("id"), -1) < 0 and len(b.get("slots") or []) > 1 for b in box_list if isinstance(b, dict))

        for reported in box_list:
            if not isinstance(reported, dict):
                continue
            box_id = _as_int(reported.get("id"), 0)
            loaded_slot = _as_int(reported.get("loaded_slot"), -1)
            raw_slots = reported.get("slots") or []
            if box_id < 0:
                source = "external_mcb" if (has_ace and len(raw_slots) <= 1) else "rack"
                offset = 0
            else:
                source = "ace"
                offset = (4 if has_rack else 0) + box_id * 4

            norm_slots = []
            for s in sorted(raw_slots, key=lambda x: _as_int(x.get("index"), 0)):
                idx = max(0, _as_int(s.get("index"), 0))
                rgb = hex_to_rgb(s.get("color", [175, 175, 175]))
                mat = str(s.get("type") or "?").strip() or "?"
                available = mat not in ("", "?") and _as_int(s.get("status"), 6) not in (0, 4)
                norm_slots.append({
                    "slot": (offset + idx) if source not in ("external", "external_mcb") else -1,
                    "box_id": box_id,
                    "box_slot": idx,
                    "source": source,
                    "type": mat,
                    "color": rgb_to_hex(*rgb),
                    "rgb": rgb,
                    "brand": str(s.get("brand") or s.get("brand_name") or "Anycubic"),
                    "loaded": bool(s.get("loaded")) or idx == loaded_slot or _as_int(s.get("status"), -1) == 5,
                    "available": available,
                    "remain": _as_int(s.get("remain"), 100 if available else 0),
                })

            if source == "ace":
                ace_boxes.append(ace_box_summary(box_id, reported))
            boxes.append({"id": box_id, "source": source, "loaded_slot": loaded_slot, "slots": norm_slots})

            dry_info = reported.get("drying_status") or reported.get("drying_settings")
            if isinstance(dry_info, dict):
                drying.append({
                    "box_id": box_id,
                    "status": _as_int(dry_info.get("status"), 0),
                    "target_temp": _as_int(dry_info.get("target_temp"), 0),
                    "duration": _as_int(dry_info.get("duration"), 0),
                    "remain_time": _as_int(dry_info.get("remain_time"), 0),
                    "temp": _as_int(reported.get("temp", dry_info.get("temp")), 0),
                })

        self.telemetry["material_boxes"] = boxes
        self.telemetry["drying_status"] = drying
        self.telemetry["ace_boxes"] = ace_boxes
        self.telemetry["filaments"] = [slot for box in boxes for slot in box["slots"]]

    def _apply_external_spool(self, data: Dict[str, Any]) -> None:
        rgb = hex_to_rgb(data.get("color", [175, 175, 175]))
        mat = str(data.get("type") or "PLA").strip() or "PLA"
        self.telemetry["external_spool"] = {
            "slot": -1,
            "box_id": -1,
            "box_slot": 0,
            "source": "external",
            "type": mat,
            "color": rgb_to_hex(*rgb),
            "rgb": rgb,
            "brand": str(data.get("brand_name") or "Generic"),
            "loaded": bool(data.get("loaded", True)),
            "available": mat not in ("", "?"),
        }

    def to_orca_push_status(self) -> Dict[str, Any]:
        """Translate Anycubic telemetry into OrcaSlicer's native Bambu-style push_status JSON."""
        with self._lock:
            t = self.telemetry
            raw_state = str(t.get("state") or "idle").lower()
            if raw_state in ("printing", "busy", "auto_leveling", "heating"):
                gcode_state = "RUNNING"
            elif raw_state in ("paused", "pause"):
                gcode_state = "PAUSE"
            elif raw_state in ("failed", "error", "abnormal"):
                gcode_state = "FAILED"
            elif raw_state in ("finished", "complete", "completed"):
                gcode_state = "FINISH"
            else:
                gcode_state = "IDLE"

            from .cloud import orca_filament

            ams_units = []
            tray_exist_mask = 0
            for box in t.get("material_boxes", []):
                if box.get("source") in ("external", "external_mcb"):
                    continue
                bid = max(0, _as_int(box.get("id"), 0))
                trays = []
                for slot in box.get("slots", []):
                    hex_rgba = slot["color"].lstrip("#").upper() + "FF"
                    avail = bool(slot.get("available"))
                    mat = str(slot.get("type") or "").strip()
                    slot_idx = max(0, _as_int(slot.get("box_slot"), 0))
                    if avail and mat and mat != "?":
                        tray_exist_mask |= 1 << (bid * 4 + slot_idx)
                    bed_t = "75" if "PETG" in mat.upper() else ("100" if ("ABS" in mat.upper() or "ASA" in mat.upper()) else "60")
                    trays.append({
                        "id": str(slot_idx),
                        "tray_info_idx": orca_filament(mat)[1] if (avail and mat and mat != "?") else "",
                        "tray_type": orca_filament(mat)[0] if (avail and mat != "?") else "",
                        "tray_color": hex_rgba,
                        "cols": [hex_rgba],
                        "ctype": 0,
                        "tray_sub_brands": slot.get("brand", "Anycubic"),
                        "tray_diameter": "1.75",
                        "bed_temp": bed_t,
                        "nozzle_temp_min": "190",
                        "nozzle_temp_max": "250",
                        "remain": slot.get("remain", 100),
                        "tag_uid": "0",
                    })
                ams_units.append({
                    "id": str(bid),
                    "humidity": "3",
                    "temp": "25.0",
                    "tray": trays,
                })

            mc_stage = {
                "RUNNING": 1,
                "PAUSE": 2,
                "FINISH": 3,
                "FAILED": 4,
            }.get(gcode_state, 0)

            print_obj: Dict[str, Any] = {
                "command": "push_status",
                "msg": 0,
                "support_mqtt_alive": True,
                "mc_print_stage": mc_stage,
                "mc_print_error_code": 0,
                "print_error": 0,
                "sdcard": True,
                "home_flag": (1 << 8) | 7 | (1 << 15) | (1 << 16),
                "nozzle_diameter": "0.4",
                "nozzle_type": "hardened_steel",
                "nozzle_temp_range": [0, 320],
                "bed_temp_range": [0, 120],
                "support_send_to_sd": True,
                "support_bed_leveling": 1,
                "support_flow_calibration": True,
                "support_timelapse": True,
                "support_filament_backup": True,
                "nozzle_temper": t["nozzle_temp"],
                "nozzle_target_temper": t["target_nozzle_temp"],
                "bed_temper": t["bed_temp"],
                "bed_target_temper": t["target_bed_temp"],
                "mc_percent": t["progress"],
                "layer_num": t["curr_layer"],
                "total_layer_num": t["total_layers"],
                "mc_remaining_time": max(0, int(t["remain_time"]) // 60),
                "gcode_state": gcode_state,
                "subtask_name": t["job_name"],
                "gcode_file": t["job_name"],
                "cooling_fan_speed": str(int(round(t["fan"] * 15 / 100.0))),
                "spd_lvl": t["speed_mode"],
                "lights_report": [{"node": "chamber_light", "mode": "on" if t["light"] else "off"}],
            }

            if ams_units:
                tray_bits_hex = f"{tray_exist_mask:x}"
                print_obj["ams"] = {
                    "ams": ams_units,
                    "ams_exist_bits": f"{((1 << len(ams_units)) - 1):x}",
                    "tray_exist_bits": tray_bits_hex,
                    "tray_read_done_bits": tray_bits_hex,
                    "tray_reading_bits": "0",
                    "tray_is_bbl_bits": "0",
                    "version": 3,
                    "tray_now": "0",
                }
            if t.get("external_spool"):
                ext = t["external_spool"]
                ext_col = ext["color"].lstrip("#").upper() + "FF"
                ext_mat = str(ext.get("type") or "PLA").strip() or "PLA"
                print_obj["vt_tray"] = {
                    "id": "254",
                    "tray_info_idx": orca_filament(ext_mat)[1],
                    "tray_type": orca_filament(ext_mat)[0],
                    "tray_color": ext_col,
                    "cols": [ext_col],
                    "ctype": 0,
                    "tray_sub_brands": ext.get("brand", "Generic"),
                    "tray_diameter": "1.75",
                    "bed_temp": "75" if "PETG" in ext_mat.upper() else "60",
                    "nozzle_temp_min": "190",
                    "nozzle_temp_max": "250",
                    "remain": 100,
                    "tag_uid": "0",
                }

            return {"print": print_obj}

    # --- High-level printer control actions ---

    def set_temp(self, heater: str, temp: int) -> bool:
        t_type = 0 if heater == "nozzle" else 1
        data = {
            "type": t_type,
            "target_nozzle_temp": int(temp) if heater == "nozzle" else 0,
            "target_hotbed_temp": int(temp) if heater != "nozzle" else 0,
        }
        return self.publish("tempature", "set", data, scope="web")

    def set_fan(self, pct: int, field: str = "fan_speed_pct") -> bool:
        return self.publish("fan", "setSpeed", {field: max(0, min(100, int(pct)))}, scope="web")

    def set_auto_feed(self, box_id: int, enabled: bool) -> bool:
        """Continue a print from another ACE slot with the same material when a spool runs out."""
        return self.publish(
            "multiColorBox", "setAutoFeed",
            {"multi_color_box": [{"id": int(box_id), "auto_feed": 1 if enabled else 0}]},
            scope="web",
        )

    def set_light(self, on: bool) -> bool:
        status = 1 if on else 0
        return self.publish("light", "control", {"type": 3, "status": status, "brightness": 100 if on else 0}, scope="web")

    def set_speed_mode(self, mode: int) -> bool:
        return self.publish("print", "setSpeedMode", {"print_speed_mode": max(1, min(4, int(mode)))}, scope="slicer")

    def control_print(self, action: str) -> bool:
        if action not in ("pause", "resume", "stop"):
            return False
        return self.publish("print", action, None, scope="slicer")

    def home(self, axis: str = "XYZ") -> bool:
        ax = {"XYZ": 5, "XY": 4, "Z": 3, "Y": 2, "X": 1}.get(axis.upper(), 5)
        return self.publish("axis", "move", {"axis": ax, "move_type": 2, "distance": 0}, scope="web")

    def jog(self, axis: str, delta_mm: float) -> bool:
        ax = {"X": 1, "Y": 2, "Z": 3}.get(axis.upper(), 1)
        move_type = 1 if delta_mm >= 0 else 0
        return self.publish("axis", "move", {"axis": ax, "move_type": move_type, "distance": abs(float(delta_mm))}, scope="web")

    def motor_off(self) -> bool:
        return self.publish("axis", "turnOff", None, scope="web")

    def auto_level(self) -> bool:
        return self.publish("levelling", "auto", None, scope="web")

    def calibrate(self, items: List[str]) -> bool:
        if items == ["auto_leveling"]:
            return self.auto_level()
        return bool(items) and self.publish("calibration", "start", {"target_items": items}, scope="web")

    def set_assist(self, option: int, on: bool) -> bool:
        data = {"assistant_settings": [{"option": option, "value": 1 if on else 0}]}
        return self.publish("properties", "write", data, scope="web")

    def set_flush_volume(self, volume: int) -> bool:
        return self.publish("multiColorBox", "setFlushVolume", {"flush_volume": max(0, min(600, volume))}, scope="web")

    def set_z_offset(self, offset_mm: float) -> bool:
        return self.publish("zoff", "set", {"zoff": float(offset_mm)}, scope="web")

    def set_airpure(self, on: bool) -> bool:
        return self.publish("airpure", "set", {"status": 1 if on else 0}, scope="web")

    def start_camera(self) -> bool:
        ok = self.publish("video", "startCapture", None, scope="web")
        if ok:
            with self._lock:
                self.telemetry["camera_active"] = True
            self.publish("info", "get", None, scope="slicer")
        return ok

    def stop_camera(self) -> bool:
        ok = self.publish("video", "stopCapture", None, scope="web")
        if ok:
            with self._lock:
                self.telemetry["camera_active"] = False
        return ok

    def set_ace_drying(self, box_id: int, enabled: bool, target_temp: int = 45, duration_min: int = 240) -> bool:
        return self.publish(
            "multiColorBox",
            "setDry",
            {
                "multi_color_box": [{
                    "id": int(box_id),
                    "drying_status": {
                        "status": 1 if enabled else 0,
                        "target_temp": int(target_temp),
                        "duration": int(duration_min),
                    },
                }]
            },
            scope="web",
        )

    def feed_filament(self, box_id: int, slot_idx: int, material_type: str = "PLA") -> bool:
        ok1 = self.publish(
            "multiColorBox",
            "feedFilament",
            {"multi_color_box": [{"id": int(box_id), "feed_status": {"slot_index": int(slot_idx), "type": 1, "material_type": material_type}}]},
            scope="web",
        )
        ok2 = self.publish("extrudeControl", "switchChannel", {"index": max(0, min(15, int(slot_idx)))}, scope="web")
        return ok1 or ok2

    def unfeed_filament(self, box_id: int, slot_idx: int) -> bool:
        return self.publish(
            "multiColorBox",
            "feedFilament",
            {"multi_color_box": [{"id": int(box_id), "feed_status": {"slot_index": int(slot_idx), "type": 2}}]},
            scope="web",
        )

    def set_slot_material(self, box_id: int, slot_idx: int, material_type: str, color_hex: str, brand: str = "Anycubic") -> bool:
        rgb = hex_to_rgb(color_hex)
        if box_id < 0:
            return self.publish("extfilbox", "setInfo", {"type": material_type, "color": rgb}, scope="web")
        return self.publish(
            "multiColorBox",
            "setInfo",
            {
                "multi_color_box": [{
                    "id": int(box_id),
                    "slots": [{
                        "index": int(slot_idx),
                        "type": material_type,
                        "brand": brand,
                        "color": rgb,
                        "color_group": [rgb + [255]],
                        "icon_type": 0,
                    }],
                }]
            },
            scope="web",
        )

    def list_files(self, source: str = "local", path: str = "/") -> bool:
        act = {"local": "listLocal", "udisk": "listUdisk", "video": "listVideo"}.get(source.lower(), "listLocal")
        return self.publish("file", act, {"path": path}, scope="slicer")

    def delete_file(self, filename: str, source: str = "local", path: str = "/") -> bool:
        act = {"local": "deleteLocal", "udisk": "deleteUdisk", "video": "deleteVideo"}.get(source.lower(), "deleteLocal")
        return self.publish("file", act, {"filename": sanitize_filename(filename), "path": path}, scope="slicer")

    def skip_objects(self, object_names: List[str]) -> bool:
        return self.publish("skip", "set", {"model_objects_skip_parts": list(object_names)}, scope="slicer")

    def upload_file_bytes(
        self,
        content_bytes: bytes,
        filename: str,
        progress_cb: Optional[Callable[[int], None]] = None,
    ) -> Tuple[bool, str]:
        fname = sanitize_filename(filename)
        fsize = len(content_bytes)
        with self._lock:
            upload_url = self.telemetry.get("upload_url") or f"http://{self.ip}:{PRINTER_HTTP_PORT}/gcode_upload"

        boundary = "----WebKitFormBoundary" + "".join(random.choices(string.ascii_letters + string.digits, k=16))
        part1 = f'--{boundary}\r\nContent-Disposition: form-data; name="filename"\r\n\r\n{fname}\r\n'
        part2 = f'--{boundary}\r\nContent-Disposition: form-data; name="gcode"; filename="{fname}"\r\nContent-Type: application/octet-stream\r\n\r\n'
        part3 = f"\r\n--{boundary}--\r\n"
        body = part1.encode("utf-8") + part2.encode("utf-8") + content_bytes + part3.encode("utf-8")

        headers = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
            "X-File-Length": str(fsize),
            "X-BBL-Client-Name": "AnycubicSlicerNext",
            "X-BBL-Client-Type": "slicer",
            "X-BBL-Client-Version": CLIENT_BBL_VERSION,
            "User-Agent": CLIENT_USER_AGENT,
        }
        if progress_cb:
            progress_cb(15)
        req = urllib.request.Request(upload_url, data=body, headers=headers, method="POST")
        with http_open(req, timeout=120) as resp:
            resp_text = resp.read().decode("utf-8", errors="ignore")
        if progress_cb:
            progress_cb(100)
        try:
            parsed = json.loads(resp_text)
            if _as_int(parsed.get("code"), 200) not in (0, 200):
                return False, str(parsed.get("message") or parsed.get("msg") or "Upload rejected")
        except Exception:
            pass
        return True, resp_text

    def start_local_print_task(
        self,
        filename: str,
        filesize: int = 0,
        file_md5: str = "",
        use_ams: bool = True,
        ams_box_mapping: Optional[List[Dict[str, Any]]] = None,
        auto_leveling: bool = True,
        vibration_compensation: bool = False,
        flow_calibration: bool = False,
        timelapse: bool = False,
        source: str = "local",
    ) -> bool:
        start_name = start_filename_for_print(sanitize_filename(filename))
        data = {
            "taskid": "-1",
            "filename": start_name,
            "url": "",
            "md5": file_md5,
            "filepath": None,
            "filetype": 2 if source == "udisk" else 1,
            "project_type": 1,
            "filesize": int(filesize),
            "ams_settings": {
                "use_ams": bool(use_ams),
                "ams_box_mapping": ams_box_mapping or [],
            },
            "task_settings": {
                "auto_leveling": 1 if auto_leveling else 0,
                "vibration_compensation": 1 if vibration_compensation else 0,
                "flow_calibration": 1 if flow_calibration else 0,
                "dry_mode": 0,
                "ai_settings": {"status": 0, "count": 0, "type": 0},
                "timelapse": {"status": 1 if timelapse else 0, "count": 0, "type": 0},
                "drying_settings": {"status": 0, "target_temp": 0, "duration": 0, "remain_time": 0},
                "model_objects_skip_parts": [],
            },
        }
        return self.publish("print", "start", data, scope="slicer")

    def run_gcode_snippet(self, gcode_text: str) -> Tuple[bool, str]:
        ts = int(time.time())
        rid = "".join(random.choices(string.ascii_lowercase + string.digits, k=4))
        fname = f"_orca_ac_cmd_{ts}_{rid}.gcode"
        content = (
            "; HEADER_BLOCK_START\n"
            "; generated by AnycubicSlicerNext 2.0.0.7\n"
            "; total layer number: 1\n"
            "; filament_density: 1.24\n"
            "; filament_diameter: 1.75\n"
            "; max_z_height: 10.0\n"
            "; HEADER_BLOCK_END\n\n"
            f"{gcode_text.strip()}\n"
            "M400\n"
        ).encode("utf-8")
        ok, msg = self.upload_file_bytes(content, fname)
        if not ok:
            return False, msg
        time.sleep(0.3)
        started = self.start_local_print_task(
            fname,
            filesize=len(content),
            file_md5=hashlib.md5(content).hexdigest().lower(),
            use_ams=False,
            auto_leveling=False,
        )
        return started, fname
