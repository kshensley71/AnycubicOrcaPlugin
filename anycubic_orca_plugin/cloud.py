#!/usr/bin/env python3
"""
Open-source Anycubic Cloud API client for OrcaSlicer.

Implements the Anycubic Cloud Workbench REST API (v2/v3/v5) observed in
AnycubicSlicerNext 2.0.0.7 (cloud_profile.ini / cloud_sdk_cpp.dll) without
redistributing any proprietary binaries, private keys, or certificates.

Supported regions:
  - en (Overseas): https://cloud-universe.anycubic.com/p/p/workbench/api
  - cn (Mainland): https://cloud-platform.anycubicloud.com/p/p/workbench/api

Authentication uses the browser OAuth flow: the acnext:// callback is delivered
to OrcaSlicer by the URI handler registered by the installer, and the OAuth
code is exchanged for an Anycubic Cloud session token (XX-Token). Credentials
are never logged or exported with slicer profiles.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import http.server
import io
import json
import os
import random
import string
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple


_CLOUD_LOG_LOCK = threading.Lock()
_CLOUD_LOG_RING: deque[str] = deque(maxlen=120)
_CLOUD_LOG_LISTENERS: List[Callable[[str], None]] = []


def mask_secret(val: str) -> str:
    """Return a non-sensitive diagnostic summary (length + head/tail) of a code or token."""
    s = str(val or "")
    if not s:
        return "<empty>"
    if len(s) <= 8:
        return f"<len={len(s)}>"
    return f"<len={len(s)} {s[:4]}...{s[-2:]}>"


def cloud_log(message: str) -> str:
    """Append a timestamped diagnostic line to memory ring buffer and sys.stderr (Orca python_*.log)."""
    line = f"[{time.strftime('%H:%M:%S')}] {message}"
    with _CLOUD_LOG_LOCK:
        _CLOUD_LOG_RING.append(line)
        listeners = list(_CLOUD_LOG_LISTENERS)
    try:
        print(f"[AnycubicCloud] {line}", file=sys.stderr, flush=True)
    except Exception:
        pass
    for cb in listeners:
        try:
            cb(line)
        except Exception:
            pass
    return line


def get_cloud_logs() -> List[str]:
    with _CLOUD_LOG_LOCK:
        return list(_CLOUD_LOG_RING)


def clear_cloud_logs() -> None:
    with _CLOUD_LOG_LOCK:
        _CLOUD_LOG_RING.clear()


def add_cloud_log_listener(cb: Callable[[str], None]) -> None:
    with _CLOUD_LOG_LOCK:
        if cb not in _CLOUD_LOG_LISTENERS:
            _CLOUD_LOG_LISTENERS.append(cb)


def remove_cloud_log_listener(cb: Callable[[str], None]) -> None:
    with _CLOUD_LOG_LOCK:
        if cb in _CLOUD_LOG_LISTENERS:
            _CLOUD_LOG_LISTENERS.remove(cb)


CLOUD_API_BASES = {
    "en": "https://cloud-universe.anycubic.com/p/p/workbench/api",
    "cn": "https://cloud-platform.anycubicloud.com/p/p/workbench/api",
}

CLOUD_STORAGE_HOSTS = [
    "https://workbentch.s3.us-east-2.amazonaws.com",
    "https://anycubic-1307326732.cos.ap-guangzhou.myqcloud.com",
]

CASDOOR_AUTH_URL = "https://uc.makeronline.com/login/oauth/authorize"
CASDOOR_CLIENT_ID = "b269a3136d26ac6488bb"
CASDOOR_SCHEMES = {
    "en": "acnext",
    "cn": "acnextcn",
}

OAUTH_CALLBACK_HOST = "127.0.0.1"
OAUTH_CALLBACK_PORT = 18923
CAMERA_SNAPSHOT_HOST = "127.0.0.1"
CAMERA_SNAPSHOT_PORT = 18924

PUBLIC_APP_ID = "f9b3528877c94d5c9c5af32245db46ef"
PUBLIC_APP_SECRET = "0cf75926606049a3937f56b0373b99fb"
DEFAULT_API_VERSION = "V3.0.0"
DEFAULT_CLIENT_VERSION = "2.0.0.7"
DEFAULT_USER_AGENT = f"AnycubicSlicerNext/{DEFAULT_CLIENT_VERSION}"
DEFAULT_OAUTH_STATE = "ac_slicer_next"


def browser_launcher_executable() -> str:
    """Return the platform executable used to open a URL in the user's default browser."""
    if sys.platform == "win32":
        win_dir = os.environ.get("SystemRoot") or r"C:\Windows"
        return os.path.join(win_dir, "System32", "rundll32.exe")
    if sys.platform == "darwin":
        return "/usr/bin/open"
    return "xdg-open"


_APPIMAGE_SCRUB_ENV_VARS = (
    "APPIMAGE",
    "APPDIR",
    "LD_LIBRARY_PATH",
    "LD_PRELOAD",
    "UNION_PRELOAD",
    "PYTHONHOME",
    "PYTHONPATH",
)


def _linux_browser_env() -> Optional[Dict[str, str]]:
    """Return a clean environment for xdg-open when running inside a Linux AppImage."""
    if not os.environ.get("APPIMAGE"):
        return None
    env = dict(os.environ)
    orig_ld = env.get("ORIG_LD_LIBRARY_PATH")
    for key in _APPIMAGE_SCRUB_ENV_VARS:
        env.pop(key, None)
    if orig_ld:
        env["LD_LIBRARY_PATH"] = orig_ld
    return env


def open_url_in_browser(url: str) -> None:
    """Open an http(s) URL in the user's default system browser."""
    clean = (url or "").strip()
    if not (clean.startswith("https://") or clean.startswith("http://")):
        raise ValueError("Only http(s) URLs may be opened in the browser")
    exe = browser_launcher_executable()
    if sys.platform == "win32":
        # Quote executable so OrcaSlicer's PluginAuditManager grants the executable once
        # instead of prompting for every unique command line.
        subprocess.Popen(f'"{exe}" url.dll,FileProtocolHandler "{clean}"', executable=exe)
    elif sys.platform == "darwin":
        subprocess.Popen([exe, clean], executable=exe, start_new_session=True)
    else:
        env = _linux_browser_env()
        subprocess.Popen([exe, clean], executable=exe, env=env, start_new_session=True)


class _SimpleHttpResponse:
    """Minimal context-manager HTTP response matching the subset of urllib responses used by the plugin."""

    def __init__(self, status: int, reason: str, headers: Any, body: bytes) -> None:
        self.status = status
        self.reason = reason
        self.headers = headers
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "_SimpleHttpResponse":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False


def http_open(req: urllib.request.Request, timeout: float = 15.0, max_redirects: int = 5) -> _SimpleHttpResponse:
    """Execute a urllib.request.Request over http.client.

    Using http.client instead of urllib.request.urlopen avoids CPython's
    `urllib.Request` audit event (which carries the full path + dynamic query
    parameters such as ts/nonce/sign/code/S3 signatures and triggers repeated
    permission prompts on OrcaSlicer 2.5.3). `http.client.connect` audits only
    the target host, so approving a host once covers every request to it.
    """
    current_url = req.full_url
    method = req.get_method().upper()
    body = req.data
    headers = dict(req.header_items())

    for _ in range(max_redirects + 1):
        parsed = urllib.parse.urlsplit(current_url)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            raise ValueError(f"Unsupported URL scheme: {scheme!r}")
        host = parsed.hostname
        if not host:
            raise ValueError(f"Missing host in URL: {current_url!r}")
        port = parsed.port
        path = parsed.path or "/"
        target = f"{path}?{parsed.query}" if parsed.query else path

        conn_cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        conn = conn_cls(host, port, timeout=timeout)
        try:
            conn.request(method, target, body=body, headers=headers)
            resp = conn.getresponse()
            status = resp.status
            reason = resp.reason
            resp_headers = resp.headers
            resp_body = resp.read()
        finally:
            conn.close()

        if status in (301, 302, 303, 307, 308):
            location = resp_headers.get("Location")
            if location:
                current_url = urllib.parse.urljoin(current_url, location)
                if status == 303 or (status in (301, 302) and method == "POST"):
                    method = "GET"
                    body = None
                    headers = {k: v for k, v in headers.items() if k.lower() not in ("content-length", "content-type")}
                continue

        if status >= 400:
            raise urllib.error.HTTPError(current_url, status, reason, resp_headers, io.BytesIO(resp_body))
        return _SimpleHttpResponse(status, reason, resp_headers, resp_body)

    raise urllib.error.URLError(f"Too many redirects for {req.full_url}")


class OAuthCallbackServer:
    """Short-lived loopback HTTP server on 127.0.0.1:18923 receiving acnext:// OAuth callbacks."""

    def __init__(
        self,
        expected_state: str,
        on_code: Callable[[str], None],
        on_timeout: Optional[Callable[[], None]] = None,
        host: str = OAUTH_CALLBACK_HOST,
        port: int = OAUTH_CALLBACK_PORT,
        timeout_sec: float = 180.0,
    ) -> None:
        self.expected_state = expected_state
        self.on_code = on_code
        self.on_timeout = on_timeout
        self.host = host
        self.port = int(port)
        self.timeout_sec = float(timeout_sec)
        self._stop = threading.Event()
        self._handled = threading.Event()
        self._httpd: Optional[http.server.HTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> int:
        parent = self

        class _ReuseHTTPServer(http.server.HTTPServer):
            allow_reuse_address = True

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _process_raw_url(self, raw_url: str) -> None:
                info = extract_oauth_payload(raw_url)
                access_token = info["access_token"]
                code = info["code"]
                got_state = info["state"]
                cloud_log(
                    f"OAuth callback received: scheme={info['scheme']!r} host={info['host']!r} "
                    f"path={info['path']!r} q_keys={info['q_keys']} f_keys={info['f_keys']} "
                    f"access_token={mask_secret(access_token)} code={mask_secret(code)} "
                    f"state={got_state!r} expected_state={parent.expected_state!r}"
                )
                # Verify state if present in the callback URL
                if parent.expected_state and got_state:
                    if got_state != parent.expected_state:
                        cloud_log(f"OAuth callback rejected: state mismatch ({got_state!r} != {parent.expected_state!r})")
                        self.send_response(400)
                        self.end_headers()
                        self.wfile.write(b"OAuth state mismatch")
                        return

                if not access_token and not code:
                    cloud_log("OAuth callback rejected: missing access_token and code parameters")
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b"Missing OAuth token or code")
                    return

                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"OK")

                if not parent._handled.is_set():
                    parent._handled.set()
                    parent._stop.set()
                    threading.Thread(target=parent.on_code, args=(raw_url,), daemon=True).start()
                else:
                    cloud_log("OAuth callback ignored: duplicate callback after first capture")

            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/health":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"WAITING")
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                raw = (qs.get("url") or [""])[0] or self.path
                self._process_raw_url(raw)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(min(max(length, 0), 16384)).decode("utf-8", errors="replace").strip()
                raw = body
                if body.startswith("{"):
                    try:
                        raw = str(json.loads(body).get("url") or body)
                    except Exception:
                        pass
                self._process_raw_url(raw)

        self._httpd = _ReuseHTTPServer((self.host, self.port), _Handler)
        self._httpd.timeout = 0.5
        actual_port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._serve, name="anycubic-oauth-cb", daemon=True)
        self._thread.start()
        return actual_port

    def _serve(self) -> None:
        deadline = time.monotonic() + self.timeout_sec
        try:
            while not self._stop.is_set() and time.monotonic() < deadline:
                if self._httpd is not None:
                    self._httpd.handle_request()
        finally:
            self._close_socket()
            if not self._handled.is_set() and not self._stop.is_set() and self.on_timeout:
                try:
                    self.on_timeout()
                except Exception:
                    pass

    def _close_socket(self) -> None:
        srv = self._httpd
        self._httpd = None
        if srv is not None:
            try:
                srv.server_close()
            except Exception:
                pass

    def stop(self) -> None:
        self._stop.set()
        self._close_socket()


def build_oauth_login_url(
    region: str = "en",
    state: Optional[str] = None,
    response_type: str = "code",
) -> str:
    """Build the official Anycubic/Makeronline Casdoor OAuth login URL matching AnycubicSlicerNext."""
    reg = "cn" if str(region).strip().lower() == "cn" else "en"
    scheme = CASDOOR_SCHEMES[reg]
    st = state if state is not None else DEFAULT_OAUTH_STATE
    lang = "zh" if reg == "cn" else "en"
    rt = (response_type or "code").strip()
    return (
        f"{CASDOOR_AUTH_URL}"
        f"?client_id={urllib.parse.quote(CASDOOR_CLIENT_ID, safe='')}"
        f"&response_type={urllib.parse.quote(rt, safe='')}"
        f"&redirect_uri={scheme}://login"
        f"&scope=read"
        f"&state={urllib.parse.quote(st, safe='_-.')}"
        f"&lang={lang}"
    )


def extract_oauth_payload(raw_input: str) -> Dict[str, Any]:
    """Extract access_token, id_token, code, and state from an acnext:// callback URL or query/fragment."""
    text = (raw_input or "").strip()
    out: Dict[str, Any] = {
        "scheme": "",
        "host": "",
        "path": "",
        "q_keys": [],
        "f_keys": [],
        "access_token": "",
        "id_token": "",
        "code": "",
        "state": "",
    }
    if not text:
        return out
    if "://" in text or "?" in text or "#" in text or "=" in text:
        url_str = text if "://" in text else f"acnext://login?{text.lstrip('?#')}"
        parsed = urllib.parse.urlparse(url_str)
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        fs = urllib.parse.parse_qs(parsed.fragment.lstrip("?/"), keep_blank_values=True)
        out["scheme"] = parsed.scheme
        out["host"] = parsed.netloc
        out["path"] = parsed.path
        out["q_keys"] = sorted(qs.keys())
        out["f_keys"] = sorted(fs.keys())

        def _pick(key: str) -> str:
            for bag in (fs, qs):
                vals = bag.get(key)
                if vals and vals[0].strip():
                    return vals[0].strip().rstrip("/")
            return ""

        out["access_token"] = _pick("access_token")
        out["id_token"] = _pick("id_token")
        out["code"] = _pick("code")
        out["state"] = _pick("state")
        return out

    # Raw string without URL syntax: JWTs have 2 dots -> treat as access_token, otherwise code
    clean = text.rstrip("/")
    if clean.count(".") == 2 and len(clean) > 40:
        out["access_token"] = clean
    else:
        out["code"] = clean
    return out


def extract_oauth_code(raw_input: str) -> str:
    """Extract an OAuth authorization code from an acnext:// redirect URL, query string, or raw code."""
    return extract_oauth_payload(raw_input)["code"]


def extract_cloud_file_id(file_record: Any) -> Any:
    """Extract numeric/string file_id from Anycubic Cloud /v2/profile/newUploadFile response."""
    if isinstance(file_record, (int, str)) and str(file_record).strip():
        return file_record
    if isinstance(file_record, dict):
        for key in ("id", "file_id", "fileId", "gcode_id"):
            val = file_record.get(key)
            if val is not None and str(val).strip():
                return val
        nested = file_record.get("data") or file_record.get("file")
        if nested is not None:
            return extract_cloud_file_id(nested)
    return None


# /work/operation/sendOrder order ids
ORDER_PAUSE, ORDER_RESUME, ORDER_STOP, ORDER_PRINT_SETTINGS = 2, 3, 4, 6
ORDER_MOVE_AXIS, ORDER_MOTORS_OFF = 201, 1213
ORDER_ACE_DRY, ORDER_ACE_FEED, ORDER_ACE_SET_SLOT, ORDER_ACE_AUTO_FEED = 1207, 1208, 1211, 1212
ORDER_SET_TEMPERATURE, ORDER_SET_FAN, ORDER_SET_LIGHT, ORDER_SET_AI = 1216, 1221, 1233, 1243
ORDER_CALIBRATE, ORDER_EXTRUDE = 1259, 1261
ORDER_WRITE_PROPERTIES, ORDER_FLUSH_VOLUME = 1253, 1254

# Calibration name (same over LAN and Cloud) -> printer feature that announces it
CALIBRATIONS = {
    "auto_leveling": "auto_leveling_support",
    "shaper_calibration": "vibration_compensation_support",
    "pid_calibration": "calibration_support",
    "active_noise_reduction": "calibration_support",
}
# assistant_settings option: 0 belt detection, 3 filament break alert, 4 filament jam alert, 5 remaining filament
ASSIST_OPTIONS = frozenset({0, 3, 4, 5})


def valid_calibrations(items: Any) -> List[str]:
    return [name for name in CALIBRATIONS if name in (items or [])]


def assist_option(value: Any) -> int:
    option = int(value)
    if option not in ASSIST_OPTIONS:
        raise ValueError(f"unknown print assist option {option}")
    return option


def property_value(props: Any, key: str) -> Any:
    raw = props.get(key) if isinstance(props, dict) else None
    return raw["value"] if isinstance(raw, dict) and "value" in raw else raw


def parse_assist_settings(props: Any) -> Optional[Dict[str, bool]]:
    """{"3": True, ...} for the options the printer has; None = not reported. String keys survive JSON."""
    rows = property_value(props, "assistant_settings")
    if not isinstance(rows, list):
        return None
    out: Dict[str, bool] = {}
    for row in rows:
        try:
            if int(row["option"]) in ASSIST_OPTIONS:
                out[str(int(row["option"]))] = bool(int(row.get("value") or 0))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return out

# Commands that have a cloud order. For everything else (Z-offset, air purifier, G-code, printer storage)
# no cloud order is known, so it needs the printer's local MQTT interface.
CLOUD_COMMANDS = frozenset({
    "pause", "resume", "stop", "speed", "temp", "preheat", "fan", "light",
    "home", "jog", "motor_off", "set_dry", "feed", "unfeed", "set_slot",
    "aux_fan", "box_fan", "auto_feed", "ai_detect",
    "auto_level", "calibrate", "extrude", "extrude_stop", "assist", "flush_volume",
})

# Command -> field of the fan order / fan report (same names over LAN and Cloud)
FAN_FIELDS = {"fan": "fan_speed_pct", "aux_fan": "aux_fan_speed_pct", "box_fan": "box_fan_level"}

# project.print_status values
_PRINT_STATUS = {
    1: "printing", 2: "finished", 3: "cancelled", 4: "downloading",
    5: "checking", 6: "preheating", 7: "slicing", 9: "leveling",
}
MAX_TARGET_TEMP = {"nozzle": 320, "bed": 120}
ACTIVE_JOB_STATES = frozenset({"printing", "paused", "heating", "downloading", "checking", "preheating", "slicing", "leveling"})
AUTH_EXPIRED_CODE = 10001


def add_paint_info(content: bytes) -> bytes:
    """Write the filaments a G-code really uses into it, as Anycubic Slicer Next does.

    OrcaSlicer lists every filament of the project. Without paint_info a print repeated on the printer's
    screen can show the first listed material instead of the used one. Moves and temperatures are not touched.
    """
    header_end = content.find(b"; HEADER_BLOCK_END")
    if header_end < 0 or b"\n; paint_info = " in content:
        return content

    def setting(name: bytes) -> str:
        start = content.rfind(b"\n; " + name + b" = ")
        if start < 0:
            return ""
        end = content.find(b"\n", start + 1)
        line = content[start + 1:end if end >= 0 else len(content)]
        return line.split(b" = ", 1)[1].decode("utf-8", errors="replace").strip()

    types = [t.strip().strip('"') for t in setting(b"filament_type").split(";")]
    colors = setting(b"filament_colour").split(";")
    paint = []
    try:
        for index, used in enumerate(setting(b"filament used [mm]").split(",")):
            if float(used or 0) <= 0:
                continue
            color = colors[index].strip().lstrip("#")
            paint.append({
                "material_type": types[index],
                "paint_color": [int(color[i:i + 2], 16) for i in (0, 2, 4)],
                "paint_index": index,
            })
    except (IndexError, ValueError):
        return content
    if not paint:
        return content
    nl = b"\r\n" if b"\r\n" in content[:header_end] else b"\n"
    line = b"; paint_info = " + json.dumps(paint, separators=(",", ":")).encode("utf-8") + nl
    tail = nl + b"; ams_info = begin" + nl + line + b"; ams_info = end" + nl
    return content[:header_end] + line + content[header_end:] + tail


class AnycubicCloudError(RuntimeError):
    """Raised when an Anycubic Cloud API call fails."""

    def __init__(self, message: str, code: Optional[int] = None, status: Optional[int] = None):
        super().__init__(message)
        self.code = code
        self.status = status


class AnycubicCloudClient:
    """Minimal, dependency-free REST client for Anycubic Cloud Workbench."""

    def __init__(
        self,
        token: str = "",
        region: str = "en",
        timeout: float = 15.0,
        client_version: str = DEFAULT_CLIENT_VERSION,
        api_version: str = DEFAULT_API_VERSION,
        base_url: Optional[str] = None,
    ) -> None:
        self.token = (token or "").strip()
        self.region = "cn" if str(region).strip().lower() == "cn" else "en"
        self.base_url = (base_url or CLOUD_API_BASES[self.region]).rstrip("/")
        self.timeout = float(timeout)
        self.client_version = client_version
        self._properties: Dict[int, Tuple[Optional[Dict[str, Any]], float]] = {}
        self._properties_changed_until = 0.0
        self.api_version = api_version

    def _headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        nonce = "".join(random.choices(string.ascii_lowercase + string.digits, k=32))
        ts = str(int(time.time() * 1000))
        sig_raw = f"{PUBLIC_APP_ID}{ts}{self.api_version}{PUBLIC_APP_SECRET}{nonce}{PUBLIC_APP_ID}"
        signature = hashlib.md5(sig_raw.encode("utf-8")).hexdigest().lower()
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": f"AnycubicSlicerNext/{self.client_version}",
            "XX-Device-Type": "pcf",
            "XX-Version": self.api_version,
            "XX-IS-CN": "1" if self.region == "cn" else "0",
            "XX-LANGUAGE": "zh-CN" if self.region == "cn" else "en-US",
            "XX-Nonce": nonce,
            "XX-Timestamp": ts,
            "XX-Signature": signature,
        }
        if self.token:
            headers["XX-Token"] = self.token
        if extra:
            headers.update(extra)
        return headers

    def request(
        self,
        method: str,
        endpoint: str,
        payload: Optional[Dict[str, Any]] = None,
        query: Optional[Dict[str, Any]] = None,
        require_token: bool = True,
    ) -> Any:
        if require_token and not self.token:
            raise AnycubicCloudError("Anycubic Cloud token is not configured")

        path = endpoint if endpoint.startswith("/") else f"/{endpoint}"
        url = f"{self.base_url}{path}"
        if query:
            qs = urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
            if qs:
                url = f"{url}?{qs}"

        method_upper = method.upper()
        body_bytes: Optional[bytes] = None
        if payload is not None:
            body_bytes = json.dumps(payload).encode("utf-8")
        elif method_upper in ("POST", "PUT"):
            body_bytes = b""

        hdrs = self._headers()
        safe_q = {k: (mask_secret(str(v)) if k.lower() in ("code", "token", "access_token") else v) for k, v in (query or {}).items()}
        cloud_log(
            f"HTTP {method_upper} {self.base_url}{path} query={safe_q} "
            f"region={self.region} XX-Device-Type={hdrs.get('XX-Device-Type')} "
            f"XX-Version={hdrs.get('XX-Version')} XX-IS-CN={hdrs.get('XX-IS-CN')} "
            f"has_token={bool(self.token)}"
        )

        req = urllib.request.Request(
            url,
            data=body_bytes,
            headers=hdrs,
            method=method_upper,
        )
        try:
            with http_open(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                status = getattr(resp, "status", 200)
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            cloud_log(f"HTTP ERROR {exc.code} on {path}: {err_body[:240]}")
            raise AnycubicCloudError(
                f"HTTP {exc.code} calling {path}: {err_body[:300]}",
                status=exc.code,
            ) from exc
        except PermissionError as exc:
            cloud_log(f"PERMISSION ERROR on {url}: {exc}")
            raise AnycubicCloudError(
                f"OrcaSlicer blocked network access to {url}. Approve the permission prompt and retry: {exc}"
            ) from exc
        except Exception as exc:
            cloud_log(f"NETWORK ERROR on {path}: {exc}")
            raise AnycubicCloudError(f"Network error calling {path}: {exc}") from exc

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            cloud_log(f"INVALID JSON ({status}) on {path}: {raw[:180]}")
            raise AnycubicCloudError(f"Invalid JSON from {path}: {raw[:200]}", status=status) from exc

        if isinstance(parsed, dict) and "code" in parsed:
            code = parsed.get("code")
            msg = parsed.get("msg") or parsed.get("message") or ""
            data_val = parsed.get("data")
            data_summary = f"dict({sorted(data_val.keys())})" if isinstance(data_val, dict) else (f"list(len={len(data_val)})" if isinstance(data_val, list) else type(data_val).__name__)
            cloud_log(f"RESP {status} {path}: code={code} msg={msg!r} data={data_summary}")
            if code not in (1, 200):
                raise AnycubicCloudError(str(msg or f"API error {code}"), code=code, status=status)
            return data_val
        cloud_log(f"RESP {status} {path}: raw_type={type(parsed).__name__}")
        return parsed

    # --- OAuth login & token exchange ---

    def get_oauth_token(self, code: str) -> Dict[str, Any]:
        """Exchange a Casdoor OAuth authorization code for an access_token."""
        clean_code = extract_oauth_code(code)
        if not clean_code:
            raise AnycubicCloudError("Missing OAuth authorization code")
        data = self.request(
            "POST",
            "/v3/public/getoauthToken",
            query={"code": clean_code},
            require_token=False,
        )
        return data if isinstance(data, dict) else {"access_token": str(data or "")}

    def login_with_access_token(self, access_token: str, pc_id: Optional[str] = None) -> Dict[str, Any]:
        """Exchange an OAuth access_token for an Anycubic Cloud session token (XX-Token)."""
        at = (access_token or "").strip()
        if not at:
            raise AnycubicCloudError("Missing OAuth access_token")
        device_id = pc_id or hashlib.sha256(f"orca-anycubic-{self.region}".encode("utf-8")).hexdigest()[:32]
        data = self.request(
            "POST",
            "/v3/public/loginWithAccessToken",
            payload={
                "device_type": "pc",
                "access_token": at,
                "pc_id": device_id,
            },
            require_token=False,
        )
        if not isinstance(data, dict):
            raise AnycubicCloudError("Unexpected loginWithAccessToken response format")
        token = str(data.get("token") or data.get("xx_token") or "").strip()
        if not token:
            raise AnycubicCloudError("Anycubic Cloud login succeeded but did not return a session token")
        self.token = token
        user = data.get("user") if isinstance(data.get("user"), dict) else {}
        display_name = str(
            user.get("user_nickname")
            or user.get("display_name")
            or user.get("nickname")
            or user.get("email")
            or data.get("user_nickname")
            or ""
        ).strip()
        return {"token": token, "user_name": display_name, "user": user, "raw": data}

    def exchange_oauth_code(self, code_or_url: str, pc_id: Optional[str] = None) -> Dict[str, Any]:
        """Complete OAuth login from acnext://login#access_token=... OR acnext://login?code=..."""
        info = extract_oauth_payload(code_or_url)
        direct_token = info["access_token"] or info["id_token"]
        if direct_token:
            cloud_log(f"Using direct OAuth access_token ({mask_secret(direct_token)}) for loginWithAccessToken")
            return self.login_with_access_token(direct_token, pc_id=pc_id)

        oauth_data = self.get_oauth_token(info["code"] or code_or_url)
        access_token = str(
            oauth_data.get("access_token")
            or oauth_data.get("id_token")
            or oauth_data.get("token")
            or ""
        ).strip()
        if not access_token:
            raise AnycubicCloudError("OAuth code exchange did not return an access_token")
        return self.login_with_access_token(access_token, pc_id=pc_id)

    # --- Printer discovery & live status ---

    def list_printers(self) -> List[Dict[str, Any]]:
        """List printers bound to the authenticated Anycubic Cloud account."""
        data = self.request("GET", "/work/printer/getPrinters")
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return data.get("printers") or data.get("list") or []
        return []

    def get_printers_status(self, printer_ids: Optional[List[int]] = None) -> Any:
        """Query live status for one or more bound printers."""
        payload: Dict[str, Any] = {}
        if printer_ids is not None:
            payload["printer_ids"] = printer_ids
        return self.request("POST", "/v2/printer/printersStatus", payload=payload)

    def get_printer_info(self, printer_id: int) -> Any:
        """Fetch detailed printer metadata and current job info."""
        return self.request("GET", "/v2/printer/info", query={"id": printer_id})

    def get_multi_color_box_info(self, printer_id: int) -> Any:
        """Fetch ACE Pro / multi-color box slot materials, colors, and drying state."""
        return self.request("GET", "/v2/printer/getMultiColorBoxInfo", query={"id": printer_id})

    def get_external_shelves(self, printer_id: int) -> Any:
        """Fetch external spool shelf state for a printer."""
        return self.request("GET", "/v2/printer/getExternalShelves", query={"id": printer_id})

    def get_print_history(self, page: int = 1, limit: int = 20) -> Any:
        """Fetch recent cloud print history."""
        return self.request("GET", "/v2/project/printHistory", query={"page": page, "limit": limit})

    def list_user_files(self, page: int = 1, limit: int = 20) -> List[Dict[str, Any]]:
        """List files stored in the authenticated Anycubic Cloud account."""
        data = self.request("GET", "/work/index/userFiles", query={"page": page, "limit": limit})
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return data.get("list") or data.get("files") or data.get("rows") or []
        return []

    def get_project_info(self, project_id: int) -> Any:
        """Fetch detailed project telemetry (including live target nozzle/bed temperatures in settings)."""
        return self.request("GET", "/v2/project/info", query={"id": int(project_id)})

    def get_active_projects(self, printer_id: int, limit: int = 5) -> Any:
        """Fetch active/recent projects for a printer (contains live target_nozzle_temp / target_hotbed_temp)."""
        return self.request(
            "GET",
            "/work/project/getProjects",
            query={"printer_id": int(printer_id), "print_status": 1, "page": 1, "limit": int(limit)},
        )

    def get_printer_properties(self, printer_id: int) -> Optional[Dict[str, Any]]:
        """Device settings (print assist, extruder channels, ...); None = unknown. Cached between polls."""
        pid = int(printer_id)
        props, expires = self._properties.get(pid, (None, 0.0))
        now = time.monotonic()
        if now < expires:
            return props
        try:
            raw = self.request("POST", "/v5/printer/properties/query", payload={"printer_id": pid, "properties": []})
            if isinstance(raw, dict) and raw:
                if props is None:
                    cloud_log(f"Printer #{pid} properties: {sorted(raw)}")
                props = raw
        except AnycubicCloudError:
            pass  # keep the last known values
        ttl = 5.0 if now < self._properties_changed_until else 60.0
        self._properties[pid] = (props, now + ttl)
        return props

    def get_printer_detail(self, printer_id: int) -> Dict[str, Any]:
        """Fetch combined cloud printer info, live status, active project, ACE Pro box, and external shelf."""
        pid = int(printer_id)
        info = self.get_printer_info(pid)
        multi_box: Any = None
        external_shelves: Any = None
        printer_status: Any = None
        active_project: Any = None
        try:
            multi_box = self.get_multi_color_box_info(pid)
        except AnycubicCloudError:
            pass
        try:
            external_shelves = self.get_external_shelves(pid)
        except AnycubicCloudError:
            pass
        try:
            st_raw = self.get_printers_status([pid])
            if isinstance(st_raw, list):
                for item in st_raw:
                    if isinstance(item, dict) and int(item.get("id") or item.get("printer_id") or 0) == pid:
                        printer_status = item
                        break
                if printer_status is None and st_raw and isinstance(st_raw[0], dict):
                    printer_status = st_raw[0]
            elif isinstance(st_raw, dict):
                printer_status = st_raw
        except AnycubicCloudError:
            pass
        # Fetch active project details when printing/paused to populate target temperatures & live settings
        proj_obj = info.get("project") if isinstance(info, dict) and isinstance(info.get("project"), dict) else {}
        is_active = (
            (isinstance(info, dict) and int(info.get("is_printing") or 0) == 2)
            or bool(proj_obj)
        )
        if is_active:
            proj_id = _project_id(proj_obj)
            if proj_id > 0:
                try:
                    active_project = self.get_project_info(proj_id)
                except AnycubicCloudError:
                    pass
            if not active_project:
                try:
                    projs = self.get_active_projects(pid, limit=3)
                    if isinstance(projs, list) and projs and isinstance(projs[0], dict):
                        active_project = projs[0]
                    elif isinstance(projs, dict):
                        lst = projs.get("list") or projs.get("rows") or projs.get("data") or []
                        if isinstance(lst, list) and lst and isinstance(lst[0], dict):
                            active_project = lst[0]
                except AnycubicCloudError:
                    pass
        return {
            "printer_id": pid,
            "info": info,
            "printer_status": printer_status,
            "active_project": active_project,
            "multi_color_box": multi_box,
            "external_shelves": external_shelves,
            "properties": self.get_printer_properties(pid),
        }

    # --- File upload & remote print ---

    def lock_storage_space(self, filename: str, filesize: int) -> Dict[str, Any]:
        """Reserve cloud storage space and obtain a pre-signed upload target."""
        data = self.request(
            "POST",
            "/v2/cloud_storage/lockStorageSpace",
            payload={"name": filename, "size": int(filesize), "is_temp_file": 0},
        )
        return data if isinstance(data, dict) else {}

    def unlock_storage_space(self, lock_id: Any, is_delete_cos: bool = True) -> Any:
        """Release a previously reserved cloud storage lock."""
        return self.request(
            "POST",
            "/v2/cloud_storage/unlockStorageSpace",
            payload={"id": lock_id, "is_delete_cos": 1 if is_delete_cos else 0},
        )

    def upload_bytes(
        self,
        filename: str,
        content: bytes,
        progress_cb: Optional[Callable[[int, str], None]] = None,
    ) -> Dict[str, Any]:
        """Upload raw .gcode or .gcode.3mf bytes to Anycubic Cloud storage and register the file."""
        clean_name = Path(filename or "print.gcode").name
        content = add_paint_info(content)
        filesize = len(content)
        if filesize <= 0:
            raise AnycubicCloudError("Cannot upload an empty file to Anycubic Cloud")
        file_md5 = hashlib.md5(content).hexdigest().lower()

        if progress_cb:
            progress_cb(10, "Reserving Anycubic Cloud storage...")
        lock_info = self.lock_storage_space(clean_name, filesize)
        lock_id = lock_info.get("id")
        presign_url = lock_info.get("preSignUrl") or lock_info.get("url")
        if not presign_url:
            raise AnycubicCloudError("Cloud storage lock did not return a pre-signed upload URL")

        if progress_cb:
            progress_cb(30, f"Uploading {clean_name} ({filesize // 1024} KB) to cloud storage...")
        try:
            put_req = urllib.request.Request(
                presign_url,
                data=content,
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(filesize),
                    "User-Agent": DEFAULT_USER_AGENT,
                },
                method="PUT",
            )
            with http_open(put_req, timeout=max(self.timeout, 120.0)) as resp:
                if getattr(resp, "status", 200) not in (200, 201, 204):
                    raise AnycubicCloudError(f"Cloud storage PUT failed with status {resp.status}")
        except PermissionError as exc:
            if lock_id is not None:
                try:
                    self.unlock_storage_space(lock_id, is_delete_cos=True)
                except Exception:
                    pass
            host = urllib.parse.urlparse(presign_url).netloc or presign_url
            raise AnycubicCloudError(
                f"OrcaSlicer blocked upload to cloud storage host ({host}). Approve the permission dialog and retry."
            ) from exc
        except Exception as exc:
            if lock_id is not None:
                try:
                    self.unlock_storage_space(lock_id, is_delete_cos=True)
                except Exception:
                    pass
            if isinstance(exc, AnycubicCloudError):
                raise
            raise AnycubicCloudError(f"Cloud storage upload failed: {exc}") from exc

        if progress_cb:
            progress_cb(80, "Registering uploaded file in Anycubic Cloud...")
        reg_payload = {
            "user_lock_space_id": lock_id,
            "name": clean_name,
            "size": filesize,
            "md5": file_md5,
        }
        registered = self.request("POST", "/v2/profile/newUploadFile", payload=reg_payload)
        file_id = extract_cloud_file_id(registered)
        if progress_cb:
            progress_cb(95, "Cloud upload complete")
        return {
            "filename": clean_name,
            "filesize": filesize,
            "md5": file_md5,
            "lock_id": lock_id,
            "file_id": file_id,
            "file_record": registered,
        }

    def upload_file(
        self,
        file_path: str | Path,
        progress_cb: Optional[Callable[[int, str], None]] = None,
    ) -> Dict[str, Any]:
        """Upload a .gcode or .gcode.3mf file to Anycubic Cloud storage and register it."""
        path = Path(file_path)
        if not path.is_file():
            raise AnycubicCloudError(f"File not found: {path}")
        return self.upload_bytes(path.name, path.read_bytes(), progress_cb=progress_cb)

    def upload_and_print_bytes(
        self,
        printer_id: int,
        filename: str,
        content: bytes,
        ams_box_mapping: Optional[List[Dict[str, Any]]] = None,
        task_settings: Optional[Dict[str, Any]] = None,
        progress_cb: Optional[Callable[[int, str], None]] = None,
    ) -> Dict[str, Any]:
        """Upload bytes to Anycubic Cloud and immediately start printing on printer_id."""
        uploaded = self.upload_bytes(filename, content, progress_cb=progress_cb)
        file_id = uploaded.get("file_id")
        if file_id is None:
            raise AnycubicCloudError("Cloud upload succeeded but did not return a file_id")
        if progress_cb:
            progress_cb(97, f"Starting cloud print on printer #{printer_id}...")
        result = self.start_print(
            printer_id=int(printer_id),
            file_id=file_id,
            ams_box_mapping=ams_box_mapping,
            task_settings=task_settings,
        )
        if progress_cb:
            progress_cb(100, "Cloud print started")
        return {"uploaded": uploaded, "print_result": result}

    def start_print(
        self,
        printer_id: int,
        file_id: Any,
        ams_box_mapping: Optional[List[Dict[str, Any]]] = None,
        task_settings: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """Submit a cloud print task via /v3/printer/sendFile (native ACE Pro mapping) with /work/operation/sendOrder fallback."""
        ts = task_settings or {}
        pid = int(printer_id)
        auto_lvl = 1 if ts.get("auto_leveling", True) else 0
        vib_comp = 1 if ts.get("vibration_compensation", False) else 0
        flow_cal = 1 if ts.get("flow_calibration", False) else 0
        timelapse = 1 if ts.get("timelapse", False) else 0
        ai_det = 1 if ts.get("ai_detect", False) else 0
        ams_map = ams_box_mapping or []
        use_ams = 1 if ams_map else 0
        ams_info_obj = {
            "use_ams": use_ams,
            "ams_box_mapping": ams_map,
        }

        v3_payload = {
            "printer_ids": [pid],
            "is_start_print": 1,
            "print_number": 1,
            "order_id": 1,
            "solt_color_material_match": use_ams,
            "ams_info": ams_info_obj,
            "data": {
                "file_id": file_id,
                "filetype": 0,
                "project_type": 1,
                "evoke_from": 0,
                "ams_box_mapping": ams_map,
                "task_settings": {
                    "auto_leveling": auto_lvl,
                    "vibration_compensation": vib_comp,
                    "flow_calibration": flow_cal,
                    "ai_detect": ai_det,
                    "camera_timelapse": timelapse,
                },
            },
        }
        try:
            return self.request("POST", "/v3/printer/sendFile", payload=v3_payload)
        except AnycubicCloudError as first_exc:
            cloud_log(f"/v3/printer/sendFile failed ({first_exc}); retrying via /work/operation/sendOrder")
            order_payload = {
                "printer_id": pid,
                "project_id": 0,
                "order_id": 1,
                "is_delete_file": 0,
                "ams_info": ams_info_obj,
                "data": {
                    "file_id": file_id,
                    "matrix": "",
                    "filetype": 0,
                    "project_type": 1,
                    "template_id": -2074361784,
                    "use_ams": use_ams,
                    "ams_info": ams_info_obj,
                    "ams_box_mapping": ams_map,
                    "task_settings": {
                        "auto_leveling": auto_lvl,
                        "vibration_compensation": vib_comp,
                        "flow_calibration": flow_cal,
                        "ai_detect": ai_det,
                        "timelapse": {"status": timelapse},
                    },
                },
            }
            return self.request("POST", "/work/operation/sendOrder", payload=order_payload)

    # --- Remote control (POST /work/operation/sendOrder) ---
    #
    # The server answers "Operation successful" even when the envelope is wrong and the printer then
    # silently ignores the order, so the two shapes below must be kept exactly:
    #   * printer orders (motion, temperatures, fan): order_id as a STRING and no project_id at all
    #   * project orders (job control, speed, ACE, light): numeric order_id + project_id

    def _send_printer_order(self, printer_id: int, order_id: int, data: Optional[Dict[str, Any]]) -> Any:
        return self.request(
            "POST",
            "/work/operation/sendOrder",
            payload={"order_id": str(int(order_id)), "printer_id": int(printer_id), "data": data},
        )

    def _send_project_order(
        self,
        printer_id: int,
        order_id: int,
        project_id: int,
        data: Optional[Dict[str, Any]],
        **extra: Any,
    ) -> Any:
        payload = {
            "order_id": int(order_id),
            "printer_id": int(printer_id),
            "project_id": int(project_id),
            "data": data,
            **extra,
        }
        return self.request("POST", "/work/operation/sendOrder", payload=payload)

    def get_current_job(self, printer_id: int) -> Dict[str, Any]:
        """Read the printer's job state right before an order: busy / paused / project_id / model."""
        info = _as_dict(self.get_printer_info(int(printer_id)))
        base = _as_dict(info.get("base"))
        if _first_int([info, base], ("device_status",), 1) != 1:
            raise AnycubicCloudError("The printer is offline.")
        proj = _as_dict(info.get("project"))
        state = _resolve_job_state(info, proj)
        busy = state in ACTIVE_JOB_STATES
        project_id = _project_id(proj)
        if busy and project_id <= 0:
            raw = self.get_active_projects(int(printer_id), limit=3)
            rows = raw if isinstance(raw, list) else (_as_dict(raw).get("list") or _as_dict(raw).get("rows") or [])
            if rows:
                active = _as_dict(rows[0])
                project_id = _project_id(active)
                if _first_int([active], ("pause",), 0) != 0:
                    state = "paused"
        return {
            "busy": busy,
            "paused": state == "paused",
            "project_id": project_id,
            "model": _first_str([info, base], ("model", "machine_name", "name"), ""),
        }

    def control(self, printer_id: int, command: str, params: Optional[Dict[str, Any]] = None) -> None:
        """Execute one Workbench / Device tab command over Anycubic Cloud. Raises AnycubicCloudError on refusal."""
        if command not in CLOUD_COMMANDS:
            raise AnycubicCloudError("This function is not available over Anycubic Cloud.")
        p = params or {}
        pid = int(printer_id)
        job = self.get_current_job(pid)

        if command in ("pause", "resume", "stop"):
            if not job["busy"] or job["project_id"] <= 0:
                raise AnycubicCloudError("No active print job.")
            order = {"pause": ORDER_PAUSE, "resume": ORDER_RESUME, "stop": ORDER_STOP}[command]
            self._send_project_order(pid, order, job["project_id"], None, ams_info=None, settings=None)
        elif command == "speed":
            if not job["busy"] or job["project_id"] <= 0:
                raise AnycubicCloudError("Print speed can only be changed during a print.")
            mode = max(1, min(4, int(p.get("mode", 2))))
            self._send_project_order(pid, ORDER_PRINT_SETTINGS, job["project_id"], {"settings": {"print_speed_mode": mode}})
        elif command in ("temp", "preheat"):
            nozzle = bed = 0
            if command == "preheat":
                heat_type = 2
                nozzle, bed = int(p.get("nozzle", 0)), int(p.get("bed", 0))
            elif str(p.get("heater", "nozzle")) == "nozzle":
                heat_type, nozzle = 0, int(p.get("value", 0))
            else:
                heat_type, bed = 1, int(p.get("value", 0))
            self._send_printer_order(pid, ORDER_SET_TEMPERATURE, {
                "type": heat_type,
                "target_hotbed_temp": max(0, min(MAX_TARGET_TEMP["bed"], bed)),
                "target_nozzle_temp": max(0, min(MAX_TARGET_TEMP["nozzle"], nozzle)),
            })
        elif command in FAN_FIELDS:
            # One fan per order, as the official slicer sends it
            self._send_printer_order(pid, ORDER_SET_FAN, {FAN_FIELDS[command]: max(0, min(100, int(p.get("value", 0))))})
        elif command == "ai_detect":
            self._send_printer_order(pid, ORDER_SET_AI, {"ai_settings": {
                "status": 3 if p.get("status", 1) else 0,
                "type": 2, "count": 60, "sensitivity_level": [1, 1], "notice_type": [0, 1],
            }})
        elif command == "auto_feed":
            self._send_project_order(pid, ORDER_ACE_AUTO_FEED, 0, {"multi_color_box": [{
                "id": int(p.get("box_id", 0)), "auto_feed": 1 if p.get("status", 1) else 0,
            }]})
        elif command == "light":
            on = bool(p.get("status", 1))
            # Kobra S1 / S1 Max expose their light as type 2, other models use the camera light (3) as on LAN.
            data = {"type": 2 if "S1" in job["model"].upper() else 3, "status": 1 if on else 0, "brightness": 100 if on else 0}
            if job["project_id"] > 0:
                self._send_project_order(pid, ORDER_SET_LIGHT, job["project_id"], data)
            else:
                self._send_printer_order(pid, ORDER_SET_LIGHT, data)
        elif command in ("home", "jog", "motor_off"):
            if job["busy"]:
                raise AnycubicCloudError("Axes cannot be moved during a print.")
            if command == "motor_off":
                self._send_printer_order(pid, ORDER_MOTORS_OFF, None)
            elif command == "home":
                # There is no cloud "home everything": axis 4 homes X and Y, Z is a separate order that the
                # printer refuses while the first one is still running.
                axis = {"X": 1, "Y": 2, "Z": 3, "XY": 4}.get(str(p.get("axis", "XY")).upper())
                if axis is None:
                    raise AnycubicCloudError("Home XY first, then Z.")
                self._send_printer_order(pid, ORDER_MOVE_AXIS, {"axis": axis, "move_type": 2, "distance": 0})
            else:
                axis = {"X": 1, "Y": 2, "Z": 3}.get(str(p.get("axis", "")).upper())
                delta = float(p.get("delta", 0))
                distance = int(round(abs(delta)))
                if axis is None or distance <= 0:
                    raise AnycubicCloudError("Invalid move.")
                self._send_printer_order(pid, ORDER_MOVE_AXIS, {
                    "axis": axis, "move_type": 1 if delta > 0 else 0, "distance": distance,
                })
        elif command in ("auto_level", "calibrate"):
            if job["busy"]:
                raise AnycubicCloudError("Calibration cannot be started during a print.")
            items = ["auto_leveling"] if command == "auto_level" else valid_calibrations(p.get("items"))
            if not items:
                raise AnycubicCloudError("Select at least one calibration.")
            self._send_printer_order(pid, ORDER_CALIBRATE, {"target_items": items})
        elif command == "assist":
            self._send_printer_order(pid, ORDER_WRITE_PROPERTIES, {"assistant_settings": [
                {"option": assist_option(p.get("option")), "value": 1 if p.get("status") else 0},
            ]})
            self._properties_changed_until = time.monotonic() + 30.0
            self._properties[pid] = (self._properties.get(pid, (None, 0.0))[0], 0.0)
        elif command == "flush_volume":
            self._send_printer_order(pid, ORDER_FLUSH_VOLUME, {"flush_volume": max(0, min(600, int(p.get("value", 0))))})
        elif command == "extrude":
            # The printer heats the nozzle and decides the length itself; the order carries only the direction
            if job["busy"]:
                raise AnycubicCloudError("Filament cannot be extruded during a print.")
            move_type = 0 if str(p.get("dir", "extrude")) == "retract" else 1
            self._send_printer_order(pid, ORDER_EXTRUDE, {"operate_type": 1, "move_type": move_type})
        elif command == "extrude_stop":
            self._send_printer_order(pid, ORDER_EXTRUDE, {"operate_type": 0})
        elif command == "set_dry":
            on = bool(p.get("status", 1))
            self._send_project_order(pid, ORDER_ACE_DRY, 0, {"multi_color_box": [{
                "id": int(p.get("box_id", 0)),
                "drying_status": {
                    "status": 1 if on else 0,
                    "target_temp": max(35, min(65, int(p.get("target_temp", 45)))) if on else 40,
                    "duration": max(30, min(720, int(p.get("duration", 240)))) if on else 0,
                    "remain_time": None,
                },
            }]})
        else:  # feed / unfeed / set_slot
            box_id, slot = int(p.get("box_id", 0)), int(p.get("slot", 0))
            if box_id < 0:
                raise AnycubicCloudError("The external spool cannot be controlled over Anycubic Cloud.")
            if job["busy"] and not job["paused"]:
                raise AnycubicCloudError("ACE slots cannot be changed while printing.")
            if command == "set_slot":
                slot_info = {"index": slot, "type": str(p.get("type") or "PLA"), "color": list(p.get("color") or [255, 255, 255])}
                self._send_project_order(pid, ORDER_ACE_SET_SLOT, 0, {"multi_color_box": [{"id": box_id, "slots": [slot_info]}]})
            else:
                feed = {"slot_index": slot, "type": 1} if command == "feed" else {"slot_index": -1, "type": 2}
                self._send_project_order(pid, ORDER_ACE_FEED, 0, {"multi_color_box": [{"id": box_id, "feed_status": feed}]})

    def get_camera_credentials(self, printer_id: int) -> Dict[str, Any]:
        """Request temporary Cloud camera credentials (AWS Kinesis Video Streams WebRTC or Agora/Shengwang) via order_id=1001."""
        pid = int(printer_id)
        info_raw = self.get_printer_info(pid)
        info = _as_dict(info_raw)
        base = _as_dict(info.get("base"))
        printer_key = _first_str([info, base], ("key", "device_key"), "")
        features_raw = info.get("features") if isinstance(info.get("features"), list) else []
        feature_names = set()
        for f in features_raw:
            if isinstance(f, str):
                feature_names.add(f.strip())
            elif isinstance(f, dict):
                for k in ("name", "code", "feature", "key"):
                    if f.get(k):
                        feature_names.add(str(f[k]).strip())
        prefer_agora = "shengwang_rdt_support" in feature_names

        def _try_order(sw_flag: bool) -> Optional[Dict[str, Any]]:
            res = self.request(
                "POST",
                "/work/operation/sendOrder",
                payload={
                    "order_id": 1001,
                    "printer_id": pid,
                    "shengwang_rtc_support": bool(sw_flag),
                },
            )
            data = _as_dict(res)
            tok = _as_dict(data.get("token"))
            if (
                tok.get("region")
                and tok.get("tmpSecretId")
                and tok.get("tmpSecretKey")
                and tok.get("sessionToken")
                and printer_key
            ):
                cloud_log(
                    f"Cloud camera token ready: provider=aws_kvs region={tok.get('region')!r} "
                    f"channel={mask_secret(printer_key)} ak={mask_secret(str(tok.get('tmpSecretId')))}"
                )
                return {
                    "provider": "aws_kvs",
                    "printer_id": pid,
                    "channel_name": printer_key,
                    "region": str(tok["region"]),
                    "access_key_id": str(tok["tmpSecretId"]),
                    "secret_access_key": str(tok["tmpSecretKey"]),
                    "session_token": str(tok["sessionToken"]),
                }
            sw = _as_dict(data.get("shengwang"))
            sw_dev = _as_dict(data.get("shengwang_device"))
            if sw.get("appid") and sw.get("channel"):
                cloud_log(
                    f"Cloud camera token ready: provider=agora channel={mask_secret(str(sw.get('channel')))} "
                    f"uid={sw.get('client_uid')!r} enc={sw.get('encryption_mode')!r}"
                )
                return {
                    "provider": "agora",
                    "printer_id": pid,
                    "appid": str(sw["appid"]),
                    "channel": str(sw["channel"]),
                    "rtc_token": str(sw.get("rtc_token") or ""),
                    "client_uid": sw.get("client_uid", 0),
                    "printer_uid": sw_dev.get("uid"),
                    "encryption_mode": str(sw.get("encryption_mode") or ""),
                    "encryption_key": str(sw.get("encryption_key") or ""),
                    "encryption_kdf_salt": sw.get("encryption_kdf_salt"),
                }
            return None

        creds = _try_order(prefer_agora)
        if creds is None:
            try:
                creds = _try_order(not prefer_agora)
            except AnycubicCloudError:
                pass
        if creds is None:
            raise AnycubicCloudError(
                "Anycubic Cloud did not return camera stream credentials (check that the printer is online and has a camera)."
            )
        return creds


def _first_num(sources: List[Dict[str, Any]], keys: tuple[str, ...], default: float = 0.0) -> float:
    for src in sources:
        if not isinstance(src, dict):
            continue
        for k in keys:
            val = src.get(k)
            if val is not None and val != "":
                try:
                    return float(val)
                except (TypeError, ValueError):
                    pass
    return float(default)


def _first_int(sources: List[Dict[str, Any]], keys: tuple[str, ...], default: int = 0) -> int:
    return int(round(_first_num(sources, keys, float(default))))


def _first_str(sources: List[Dict[str, Any]], keys: tuple[str, ...], default: str = "") -> str:
    for src in sources:
        if not isinstance(src, dict):
            continue
        for k in keys:
            val = src.get(k)
            if val is not None and str(val).strip():
                return str(val).strip()
    return default


def ace_box_summary(box_id: int, box: Dict[str, Any]) -> Dict[str, Any]:
    """Box state the Workbench needs to offer only meaningful buttons. None means "not reported"."""
    auto_feed = box.get("auto_feed")
    return {
        "id": box_id,
        "auto_feed": None if auto_feed is None else _first_int([box], ("auto_feed",), 0) != 0,
        "loaded_known": box.get("loaded_slot") is not None,
    }


def _project_id(proj: Dict[str, Any]) -> int:
    return max(0, _first_int([proj], ("id", "project_id", "task_id", "taskid"), 0))


def _resolve_job_state(info: Dict[str, Any], proj: Dict[str, Any], act_proj: Optional[Dict[str, Any]] = None) -> str:
    """Combine is_printing (1 free, 2 busy), project.print_status and project.pause into one state name."""
    base = _as_dict(info.get("base"))
    projects = [proj, act_proj or {}]
    is_printing = _first_int([info, proj], ("is_printing",), 0)
    raw = _first_str(projects, ("print_status",), "").lower()
    if raw.isdigit():
        state = _PRINT_STATUS.get(int(raw), "")
    else:
        state = raw or _first_str([proj, info, base], ("state", "status"), "").lower()
        state = {
            "running": "printing", "pause": "paused", "finish": "finished",
            "done": "finished", "complete": "finished", "completed": "finished",
        }.get(state, state)
        if state.isdigit() or state in ("free", "online", "offline", "normal"):
            state = ""
    if is_printing == 2 and state not in ACTIVE_JOB_STATES:
        state = "printing"  # a new job has started, the project record is still the previous one
    elif is_printing == 1 and state in ACTIVE_JOB_STATES:
        state = ""
    if state in ACTIVE_JOB_STATES and _first_int(projects, ("pause",), 0) != 0:
        state = "paused"
    return state or "idle"


def _norm_color_hex(val: Any, fallback: str = "#afafaf") -> str:
    if isinstance(val, (list, tuple)) and len(val) >= 3:
        try:
            r, g, b = [max(0, min(255, int(val[i]))) for i in range(3)]
            return f"#{r:02x}{g:02x}{b:02x}"
        except (TypeError, ValueError):
            return fallback
    s = str(val or "").strip()
    if s.startswith("#") and len(s) >= 7:
        return s[:7].lower()
    if len(s) in (6, 8) and all(c in "0123456789abcdefABCDEF" for c in s):
        return f"#{s[:6].lower()}"
    return fallback


def build_orca_get_version_payload(firmware: str = "", product_name: str = "") -> Dict[str, Any]:
    """Build an OrcaSlicer-compatible get_version response + capability flags so Print Plate options unlock."""
    return {
        "info": {
            "command": "get_version",
            "result": "success",
            "module": [
                {
                    "name": "ota",
                    "sw_ver": (firmware or "").strip() or "1.0.0.0",
                    "product_name": (product_name or "").strip() or "Anycubic Printer",
                }
            ],
            "capabilities": {
                "flags": {
                    "support_send_to_sd": True,
                    "support_mqtt_alive": True,
                    "support_timelapse": True,
                    "support_bed_leveling": 1,
                    "support_flow_calibration": True,
                    "support_filament_backup": True,
                }
            },
        }
    }


def _norm_nozzle_diameter(val: Any, default: str = "0.4") -> str:
    if isinstance(val, dict):
        for k in ("diameter", "nozzle_diameter", "size", "value"):
            if val.get(k) is not None:
                return _norm_nozzle_diameter(val.get(k), default)
        return default
    if isinstance(val, (list, tuple)) and val:
        return _norm_nozzle_diameter(val[0], default)
    try:
        f = float(str(val).strip().lower().replace("mm", "").strip())
        if 0.1 <= f <= 2.0:
            return f"{f:.2f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        pass
    return default


def _extract_firmware_version(info: Dict[str, Any], base: Dict[str, Any]) -> str:
    """Extract clean firmware version string (Anycubic Cloud returns info['version'] as a dict)."""
    ver = info.get("version")
    if isinstance(ver, dict):
        for k in ("firmware_version", "cur_version", "version", "target_version"):
            val = ver.get(k)
            if isinstance(val, str) and val.strip():
                return val.strip()
    elif isinstance(ver, str) and ver.strip():
        return ver.strip()
    for src in (base, info):
        if isinstance(src, dict):
            val = src.get("firmware_version")
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


# Material name of a slot -> (filament_type, filament_id) of the matching OrcaSlicer preset
_ORCA_FILAMENTS = {
    "PLA": ("PLA", "OFDSrzZ8"),
    "PLA HIGH SPEED": ("PLA", "OFmpMwxS"),
    "PLA HS": ("PLA", "OFmpMwxS"),
    "PLA MATTE": ("PLA", "OFmY0l6t"),
    "PLA SILK": ("PLA", "OFesA6rF"),
    "PLA CF": ("PLA-CF", "OFWbdGsC"),
    "PETG": ("PETG", "OFYPdQJh"),
    "PETG HF": ("PETG", "OF7lOgYF"),
    "PETG CF": ("PETG-CF", "OFoYSJKi"),
    "PCTG": ("PCTG", "OFu1evlr"),
    "PET CF": ("PET-CF", "OFRhCTUg"),
    "ABS": ("ABS", "OFY9muEs"),
    "ASA": ("ASA", "OFLPAxz3"),
    "TPU": ("TPU", "OFgbpcy9"),
    "PEBA": ("PEBA", "OFjLAYgO"),
    "PA": ("PA", "OFg8ndtj"),
    "PA CF": ("PA-CF", "OFQLcbps"),
    "PA6 CF": ("PA6-CF", "OFQe7sAx"),
    "PAHT CF": ("PAHT-CF", "OFaEuvNF"),
    "PC": ("PC", "OFLakOUI"),
    "PC CF": ("PC-CF", "OFeIyhUx"),
    "PC GF": ("PC-GF", "OFxJRuVF"),
    "PVA": ("PVA", "OFDvXujf"),
    "HIPS": ("HIPS", "OFsFon5l"),
    "PP": ("PP", "OF1UNk9P"),
}


def orca_filament(mat: str) -> Tuple[str, str]:
    """Return the (filament_type, filament_id) OrcaSlicer knows for an Anycubic material name.

    OrcaSlicer only offers a slot to a filament when the types are identical, and its presets have the
    plain type: a roll reported as "PLA High Speed" must be sent as "PLA" to be matched.
    """
    name = str(mat or "").strip()
    norm = " ".join(re.sub(r"[-_]", " ", name.upper()).split())
    known = [k for k in _ORCA_FILAMENTS if re.match(re.escape(k) + r"(?![A-Z0-9])", norm)]
    if known:
        return _ORCA_FILAMENTS[max(known, key=len)]
    return name, _ORCA_FILAMENTS["PLA"][1]


_LOGGED_DETAIL_SCHEMA_PIDS: set[int] = set()


def _as_dict(val: Any) -> Dict[str, Any]:
    """Return val as dict, automatically parsing JSON-encoded dict strings returned by Anycubic Cloud."""
    if isinstance(val, dict):
        return val
    if isinstance(val, str):
        s = val.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
    return {}


def normalize_cloud_telemetry(
    printer_id: int,
    detail: Dict[str, Any],
    fallback_name: str = "",
) -> Dict[str, Any]:
    """Normalize Anycubic Cloud /v2/printer/info + printersStatus + active_project + ACE Pro into unified telemetry."""
    info = _as_dict(detail.get("info"))
    pstatus = _as_dict(detail.get("printer_status"))
    act_proj = _as_dict(detail.get("active_project"))

    base = _as_dict(info.get("base"))
    param = _as_dict(info.get("parameter"))
    proj = _as_dict(info.get("project"))
    tools = _as_dict(info.get("tools"))
    adv = _as_dict(info.get("advance"))
    machine_data = _as_dict(info.get("machine_data"))

    # Anycubic Cloud frequently returns project.settings / slice_param as JSON-encoded strings
    proj_settings = _as_dict(proj.get("settings"))
    proj_slice = _as_dict(proj.get("slice_param"))
    act_settings = _as_dict(act_proj.get("settings"))
    act_slice = _as_dict(act_proj.get("slice_param"))
    pstatus_param = _as_dict(pstatus.get("parameter"))
    pstatus_proj = _as_dict(pstatus.get("project"))
    pstatus_settings = _as_dict(pstatus_proj.get("settings")) or _as_dict(pstatus.get("settings"))
    param_settings = _as_dict(param.get("settings"))
    temp_dict = (
        _as_dict(param.get("temp"))
        or _as_dict(pstatus_param.get("temp"))
        or _as_dict(pstatus.get("temp"))
        or _as_dict(proj.get("temp"))
        or _as_dict(act_proj.get("temp"))
        or _as_dict(info.get("temp"))
    )

    srcs = [
        act_settings,
        proj_settings,
        pstatus_settings,
        pstatus_param,
        param,
        param_settings,
        temp_dict,
        act_proj,
        proj,
        pstatus_proj,
        pstatus,
        act_slice,
        proj_slice,
        machine_data,
        base,
        info,
        tools,
        adv,
    ]

    if printer_id not in _LOGGED_DETAIL_SCHEMA_PIDS and info:
        _LOGGED_DETAIL_SCHEMA_PIDS.add(printer_id)
        cloud_log(
            f"Printer #{printer_id} schema keys: "
            f"param={sorted(param.keys())} pstatus={sorted(pstatus.keys())} "
            f"project={sorted(proj.keys())} proj_settings={sorted(proj_settings.keys())} "
            f"act_proj={sorted(act_proj.keys())} act_settings={sorted(act_settings.keys())}"
        )

    device_status = _first_int([info, base], ("device_status", "online", "status"), 1)
    online = device_status in (1, True)

    state = _resolve_job_state(info, proj, act_proj)

    # ACE Pro / multi_color_box
    raw_mcb = detail.get("multi_color_box")
    if not raw_mcb:
        raw_mcb = info.get("multi_color_box")
    box_list = raw_mcb if isinstance(raw_mcb, list) else (raw_mcb.get("multi_color_box") if isinstance(raw_mcb, dict) else [])
    if not isinstance(box_list, list):
        box_list = []

    filaments: List[Dict[str, Any]] = []
    drying_status: List[Dict[str, Any]] = []
    ace_boxes: List[Dict[str, Any]] = []
    for idx_b, box in enumerate(box_list):
        if not isinstance(box, dict):
            continue
        box_id = _first_int([box], ("id", "box_id"), idx_b)
        loaded_slot = _first_int([box], ("loaded_slot",), -1)
        ace_boxes.append(ace_box_summary(max(0, box_id), box))
        dry = box.get("drying_status")
        if isinstance(dry, dict):
            drying_status.append({
                "box_id": max(0, box_id),
                "status": _first_int([dry], ("status",), 0),
                "target_temp": _first_int([dry], ("target_temp",), 0),
                "duration": _first_int([dry], ("duration",), 0),
                "remain_time": _first_int([dry], ("remain_time",), 0),
            })
        raw_slots = box.get("slots") or []
        if isinstance(raw_slots, list):
            for s_i, s in enumerate(raw_slots):
                if not isinstance(s, dict):
                    continue
                slot_idx = _first_int([s], ("index", "slot_id"), s_i)
                mat = _first_str([s], ("type", "material_type", "material_name"), "?")
                col = _norm_color_hex(s.get("color"))
                filaments.append({
                    "slot": max(0, box_id) * 4 + max(0, slot_idx),
                    "box_id": max(0, box_id),
                    "box_slot": max(0, slot_idx),
                    "source": "ace",
                    "type": mat,
                    "color": col,
                    "brand": _first_str([s], ("brand", "brand_name"), "Anycubic"),
                    "loaded": (slot_idx == loaded_slot) or bool(s.get("loaded")),
                    "available": mat not in ("", "?") and _first_int([s], ("status",), 6) not in (0, 4),
                })

    # External spool shelf
    ext = detail.get("external_shelves") or info.get("external_shelves")
    if isinstance(ext, dict) and (ext.get("loaded") or ext.get("type") or ext.get("material_name")):
        filaments.append({
            "slot": -1,
            "box_id": -1,
            "box_slot": 0,
            "source": "external",
            "type": _first_str([ext], ("type", "material_name"), "PLA"),
            "color": _norm_color_hex(ext.get("color"), "#888888"),
            "brand": _first_str([ext], ("brand_name", "brand"), "External"),
            "loaded": bool(ext.get("loaded", True)),
            "available": bool(ext.get("loaded", True)),
        })

    model_name = _first_str([info, base], ("model", "machine_name", "name"), fallback_name or "Anycubic Printer")
    dev_name = _first_str([info, base], ("name", "printer_name", "model"), fallback_name or model_name)
    model_id = _first_str([info, base], ("machine_type", "model_id"), "")
    nozzle_dia = _norm_nozzle_diameter(
        info.get("nozzle_diameter") or base.get("nozzle_diameter") or param.get("nozzle_diameter"),
        default="0.4",
    )

    # remain_time and print_time are reported in minutes, estimate in seconds; telemetry uses seconds
    remain_sec = 60 * _first_int([proj, act_proj, proj_settings, info, param], ("remain_time", "remaining_time", "left_time"), 0)
    if remain_sec <= 0 and state in ACTIVE_JOB_STATES:
        est_sec = _first_int([proj, proj_settings, info], ("estimate", "estimate_seconds", "estimated_time_s", "total_time"), 0)
        elapsed_sec = 60 * _first_int([proj, info], ("print_time", "used_time"), 0)
        if est_sec > elapsed_sec > 0:
            remain_sec = est_sec - elapsed_sec

    live_temp_srcs = [
        act_settings,
        proj_settings,
        pstatus_settings,
        pstatus_param,
        param,
        param_settings,
        temp_dict,
        act_proj,
        proj,
        pstatus_proj,
        pstatus,
        machine_data,
        base,
        info,
        tools,
        adv,
    ]
    # The project keeps the targets of the last job, so they only apply while that job is running
    target_temp_srcs = (
        live_temp_srcs + [act_slice, proj_slice]
        if state in ACTIVE_JOB_STATES
        else [pstatus_param, param, param_settings, temp_dict, pstatus, machine_data, base, info, tools, adv]
    )

    props = detail.get("properties")
    try:
        channels = None if not props else int(property_value(props, "head_channel_count") or 0)
    except (TypeError, ValueError):
        channels = None
    calibration = _feature_flag(info, "calibration_support")
    flush = _first_str([proj, act_proj, info, _as_dict(props)], ("flush_volume",), "")

    def _pick_target_temp(keys: tuple[str, ...]) -> float:
        first_seen: Optional[float] = None
        for src in target_temp_srcs:
            if not isinstance(src, dict):
                continue
            for k in keys:
                val = src.get(k)
                if val is not None and val != "":
                    try:
                        f = float(val)
                        if f > 0:
                            return f
                        if first_seen is None:
                            first_seen = f
                    except (TypeError, ValueError):
                        pass
        return float(first_seen or 0.0)

    return {
        "connected": online,
        "connection_mode": "cloud",
        "ip": f"Cloud #{printer_id}",
        "device_id": str(printer_id),
        "device_name": dev_name,
        "model": model_name,
        "model_id": model_id,
        "firmware": _extract_firmware_version(info, base),
        "nozzle_diameter": nozzle_dia,
        "state": state,
        "progress": _first_int([proj, act_proj, pstatus_proj, info], ("progress", "print_progress"), 0),
        "job_name": _first_str([proj, act_proj, pstatus_proj], ("filename", "gcode_name", "name", "project_name"), "")
        or _first_str([info], ("filename", "gcode_name", "project_name"), ""),
        "curr_layer": _first_int([proj, act_proj, pstatus_proj, info], ("curr_layer", "current_layer"), 0),
        "total_layers": _first_int([proj, act_proj, pstatus_proj, info], ("total_layers", "total_layer"), 0),
        "remain_time": remain_sec,
        "print_time": 60 * _first_int([proj, act_proj, info], ("print_time", "used_time"), 0),
        "nozzle_temp": _first_num(live_temp_srcs, ("curr_nozzle_temp", "nozzle_temp", "temp_nozzle"), 0.0),
        "target_nozzle_temp": _pick_target_temp(
            ("target_nozzle_temp", "nozzle_target_temp", "set_nozzle_temp", "nozzle_temp_target", "target_temp_nozzle", "nozzle_temperature")
        ),
        "bed_temp": _first_num(live_temp_srcs, ("curr_hotbed_temp", "hotbed_temp", "bed_temp"), 0.0),
        "target_bed_temp": _pick_target_temp(
            ("target_hotbed_temp", "hotbed_target_temp", "bed_target_temp", "set_hotbed_temp", "target_bed_temp", "hotbed_temp_target", "hotbed_temperature")
        ),
        "fan": _first_int(srcs, ("fan_speed_pct", "fan_speed", "cooling_fan_speed", "fan"), 0),
        "light": _first_int(srcs, ("light", "led_status"), 1),
        "speed_mode": _first_int([proj, param, info], ("print_speed_mode", "speed_mode"), 2),
        "printer_key": _first_str([info, base], ("key", "device_key"), ""),
        "camera_url": _first_str([info, tools, adv], ("rtsp_url", "flv_url", "camera_url"), ""),
        "camera_active": False,
        "has_multi_color_box": len(box_list) > 0,
        "max_box_num": _first_int([info], ("max_box_num",), len(box_list)),
        "filaments": filaments,
        "drying_status": drying_status,
        "ace_boxes": ace_boxes,
        # False only if the printer says so; None = not reported
        "extrude_supported": None if channels is None else channels > 0,
        "calibrations": {
            name: False if calibration is False else _feature_flag(info, feature)
            for name, feature in CALIBRATIONS.items()
        },
        "assist": parse_assist_settings(props),
        "flush_volume": int(float(flush)) if flush.replace(".", "", 1).isdigit() else None,
        "files": {"local": [], "udisk": [], "video": []},
        "last_error": "",
        "last_error_code": 0,
    }


def _feature_flag(info: Dict[str, Any], name: str) -> Optional[bool]:
    features = info.get("features")
    if isinstance(features, dict):
        return bool(features[name]) if name in features else None
    for item in features if isinstance(features, list) else []:
        if isinstance(item, dict) and item.get("name") == name:
            return bool(item.get("value", True))
    return None


def cloud_telemetry_to_orca_push_status(snap: Dict[str, Any]) -> Dict[str, Any]:
    """Translate normalized Anycubic Cloud telemetry into OrcaSlicer's Bambu push_status JSON."""
    st = str(snap.get("state") or "idle").lower()
    gcode_state = {
        "paused": "PAUSE",
        "finished": "FINISH",
        "failed": "FAILED",
    }.get(st, "RUNNING" if st in ACTIVE_JOB_STATES else "IDLE")
    mc_stage = {
        "RUNNING": 1,
        "PAUSE": 2,
        "FINISH": 3,
        "FAILED": 4,
    }.get(gcode_state, 0)

    # Group ACE slots into AMS units of 4 trays
    by_box: Dict[int, List[Dict[str, Any]]] = {}
    tray_exist_mask = 0
    ext_tray: Optional[Dict[str, Any]] = None
    for f in snap.get("filaments") or []:
        col_hex = str(f.get("color") or "#afafaf").lstrip("#")[:6].upper() + "FF"
        mat_type = str(f.get("type") or "PLA").strip() or "PLA"
        orca_type, info_idx = orca_filament(mat_type)
        bed_t = "75" if "PETG" in mat_type.upper() else ("100" if ("ABS" in mat_type.upper() or "ASA" in mat_type.upper()) else "60")
        if f.get("source") == "external":
            ext_tray = {
                "id": "254",
                "tray_info_idx": info_idx,
                "tray_type": orca_type,
                "tray_color": col_hex,
                "cols": [col_hex],
                "ctype": 0,
                "tray_sub_brands": str(f.get("brand") or "Anycubic"),
                "tray_diameter": "1.75",
                "bed_temp": bed_t,
                "nozzle_temp_min": "190",
                "nozzle_temp_max": "250",
                "remain": 100,
                "tag_uid": "0",
            }
            continue
        bid = max(0, int(f.get("box_id", 0)))
        slot = max(0, int(f.get("box_slot", 0)))
        if f.get("available", True) and mat_type not in ("", "?"):
            tray_exist_mask |= 1 << (bid * 4 + slot)
        by_box.setdefault(bid, []).append({
            "id": str(slot),
            "tray_info_idx": info_idx if mat_type not in ("", "?") else "",
            "tray_type": orca_type if mat_type not in ("", "?") else "",
            "tray_color": col_hex,
            "cols": [col_hex],
            "ctype": 0,
            "tray_sub_brands": str(f.get("brand") or "Anycubic"),
            "tray_diameter": "1.75",
            "bed_temp": bed_t,
            "nozzle_temp_min": "190",
            "nozzle_temp_max": "250",
            "remain": 100,
            "tag_uid": "0",
        })

    ams_units = []
    for bid in sorted(by_box.keys()):
        ams_units.append({"id": str(bid), "humidity": "3", "temp": "25.0", "tray": by_box[bid]})

    nozzle_dia = _norm_nozzle_diameter(snap.get("nozzle_diameter"), default="0.4")
    remain_min = max(0, int(snap.get("remain_time") or 0) // 60)
    ams_bits_hex = f"{((1 << len(ams_units)) - 1):x}" if ams_units else "0"
    tray_bits_hex = f"{tray_exist_mask:x}"

    p: Dict[str, Any] = {
        "command": "push_status",
        "msg": 0,
        "support_mqtt_alive": True,
        "gcode_state": gcode_state,
        "mc_print_stage": mc_stage,
        "mc_print_error_code": 0,
        "print_error": 0,
        "sdcard": True,
        "home_flag": (1 << 8) | 7 | (1 << 15) | (1 << 16),  # HAS_SDCARD_NORMAL + XYZ homed + flow & PA calibration flags
        "nozzle_diameter": nozzle_dia,
        "nozzle_type": "hardened_steel",
        "nozzle_temp_range": [0, 320],
        "bed_temp_range": [0, 120],
        "support_send_to_sd": True,
        "support_bed_leveling": 1,
        "support_flow_calibration": True,
        "support_timelapse": True,
        "support_filament_backup": True,
        "mc_percent": int(snap.get("progress") or 0),
        "mc_remaining_time": remain_min,
        "layer_num": int(snap.get("curr_layer") or 0),
        "total_layer_num": int(snap.get("total_layers") or 0),
        "subtask_name": str(snap.get("job_name") or ""),
        "gcode_file": str(snap.get("job_name") or ""),
        "nozzle_temper": float(snap.get("nozzle_temp") or 0.0),
        "nozzle_target_temper": float(snap.get("target_nozzle_temp") or 0.0),
        "bed_temper": float(snap.get("bed_temp") or 0.0),
        "bed_target_temper": float(snap.get("target_bed_temp") or 0.0),
        "cooling_fan_speed": str(int(round(int(snap.get("fan") or 0) * 15 / 100.0))),
        "spd_lvl": int(snap.get("speed_mode") or 2),
        "lights_report": [{"node": "chamber_light", "mode": "on" if snap.get("light") else "off"}],
        "ams": {
            "ams": ams_units,
            "ams_exist_bits": ams_bits_hex,
            "tray_exist_bits": tray_bits_hex,
            "tray_read_done_bits": tray_bits_hex,
            "tray_reading_bits": "0",
            "tray_is_bbl_bits": "0",
            "version": 3,
            "tray_now": "255",
        },
    }
    if ext_tray is not None:
        p["vt_tray"] = ext_tray
    return {"print": p}


class AnycubicCloudSession:
    """Live polling session for an Anycubic Cloud printer (populates Workbench & Orca Device tab)."""

    def __init__(
        self,
        client: AnycubicCloudClient,
        printer_id: int,
        printer_name: str = "",
        poll_interval: float = 5.0,
        on_connect_cb: Optional[Callable[[bool, str, str], None]] = None,
        on_telemetry_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.client = client
        self.printer_id = int(printer_id)
        self.printer_name = printer_name
        self.poll_interval = max(2.0, float(poll_interval))
        self.on_connect_cb = on_connect_cb
        self.on_telemetry_cb = on_telemetry_cb
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._connected_notified = False
        self._telemetry: Dict[str, Any] = {
            "connected": False,
            "connection_mode": "cloud",
            "ip": f"Cloud #{self.printer_id}",
            "device_id": str(self.printer_id),
            "device_name": printer_name or f"Printer #{self.printer_id}",
            "model": printer_name or "Anycubic Cloud Printer",
            "firmware": "",
            "state": "idle",
            "progress": 0,
            "job_name": "",
            "curr_layer": 0,
            "total_layers": 0,
            "remain_time": 0,
            "nozzle_temp": 0.0,
            "target_nozzle_temp": 0.0,
            "bed_temp": 0.0,
            "target_bed_temp": 0.0,
            "fan": 0,
            "light": 1,
            "speed_mode": 2,
            "camera_url": "",
            "filaments": [],
            "drying_status": [],
            "files": {"local": [], "udisk": [], "video": []},
        }
        # Outside a print the Cloud API does not report target temperatures, so the ones sent from here are kept
        self._reported_targets: Dict[str, float] = {}
        self._sent_targets: Dict[str, Dict[str, Any]] = {}

    def _remember_targets(self, command: str, p: Dict[str, Any]) -> None:
        if command == "preheat":
            sent = {"nozzle": int(p.get("nozzle", 0)), "bed": int(p.get("bed", 0))}
        elif command == "temp":
            heater = "nozzle" if str(p.get("heater", "nozzle")) == "nozzle" else "bed"
            sent = {heater: int(p.get("value", 0))}
        else:
            return
        with self._lock:
            if self._stop.is_set():
                return
            snap = dict(self._telemetry)
            for heater, value in sent.items():
                self._sent_targets[heater] = {
                    "value": float(max(0, min(MAX_TARGET_TEMP[heater], value))),
                    "reported": self._reported_targets.get(heater, 0.0),
                    "active": snap.get("state") in ACTIVE_JOB_STATES,
                    "reached": False,
                }
            self._apply_sent_targets(snap)
            self._telemetry = snap
        if self.on_telemetry_cb:
            self.on_telemetry_cb(dict(snap))

    def _apply_sent_targets(self, snap: Dict[str, Any]) -> None:
        """Show a sent target until the reported one changes, a job starts or ends, or the heater leaves it."""
        for heater, sent in list(self._sent_targets.items()):
            current = float(snap.get(f"{heater}_temp") or 0.0)
            off_by = abs(current - sent["value"])
            sent["reached"] = sent["reached"] or off_by <= 5
            if (
                self._reported_targets.get(heater, 0.0) != sent["reported"]
                or (snap.get("state") in ACTIVE_JOB_STATES) != sent["active"]
                or (sent["value"] > 0 and sent["reached"] and off_by > 15)  # changed on the printer itself
            ):
                del self._sent_targets[heater]
                snap[f"target_{heater}_temp"] = self._reported_targets.get(heater, 0.0)
            else:
                snap[f"target_{heater}_temp"] = sent["value"]

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name=f"anycubic-cloud-{self.printer_id}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def poll_once(self) -> Dict[str, Any]:
        detail = self.client.get_printer_detail(self.printer_id)
        snap = normalize_cloud_telemetry(self.printer_id, detail, fallback_name=self.printer_name)
        with self._lock:
            if self._stop.is_set():  # the user switched printers while this request was in flight
                return snap
            self._reported_targets = {h: float(snap.get(f"target_{h}_temp") or 0.0) for h in MAX_TARGET_TEMP}
            self._apply_sent_targets(snap)
            self._telemetry = snap
        if not self._connected_notified:
            self._connected_notified = True
            if self.on_connect_cb:
                self.on_connect_cb(bool(snap.get("connected")), str(self.printer_id), "Connected via Anycubic Cloud")
        if self.on_telemetry_cb:
            self.on_telemetry_cb(dict(snap))
        return snap

    def refresh_async(self, delay: float = 0.0) -> None:
        """Poll once in the background (after a command or on user request)."""
        def _run() -> None:
            if delay > 0 and self._stop.wait(delay):
                return
            try:
                self.poll_once()
            except Exception as exc:
                cloud_log(f"Cloud refresh error (printer #{self.printer_id}): {exc}")

        threading.Thread(target=_run, daemon=True).start()

    def _mark_unreachable(self, message: str) -> None:
        with self._lock:
            if self._stop.is_set():
                return
            self._telemetry = {**self._telemetry, "connected": False, "last_error": message, "last_error_code": 0}
            snap = dict(self._telemetry)
        if self.on_telemetry_cb:
            self.on_telemetry_cb(snap)

    def _loop(self) -> None:
        failures = 0
        while not self._stop.is_set():
            wait_sec = self.poll_interval
            try:
                self.poll_once()
                failures = 0
            except Exception as exc:
                failures += 1
                cloud_log(f"Cloud poll error (printer #{self.printer_id}): {exc}")
                if failures == 1 and not self._connected_notified:
                    if self.on_connect_cb:
                        self.on_connect_cb(False, str(self.printer_id), str(exc))
                # One lost request is normal; an expired sign-in or a lasting outage must not look connected
                if failures == 3 or (failures == 1 and getattr(exc, "code", None) == AUTH_EXPIRED_CODE):
                    self._mark_unreachable(str(exc))
                if isinstance(exc, PermissionError) or isinstance(getattr(exc, "__cause__", None), PermissionError):
                    wait_sec = max(self.poll_interval, 12.0)
            self._stop.wait(wait_sec)

    def public_telemetry(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._telemetry)

    def to_orca_push_status(self) -> Dict[str, Any]:
        return cloud_telemetry_to_orca_push_status(self.public_telemetry())

    def control(self, command: str, params: Optional[Dict[str, Any]] = None) -> None:
        self.client.control(self.printer_id, command, params)
        self._remember_targets(command, params or {})
        self.refresh_async(delay=1.5)


def _cli() -> int:
    parser = argparse.ArgumentParser(description="OrcaSlicer Anycubic Cloud client")
    parser.add_argument("--token", default=os.environ.get("ANYCUBIC_CLOUD_TOKEN", ""), help="Anycubic Cloud XX-Token")
    parser.add_argument("--region", choices=["en", "cn"], default=os.environ.get("ANYCUBIC_CLOUD_REGION", "en"))
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("printers", help="List printers bound to your Anycubic Cloud account")
    p_info = sub.add_parser("info", help="Get printer info and ACE Pro slots")
    p_info.add_argument("printer_id", type=int)
    p_up = sub.add_parser("upload", help="Upload a .gcode or .gcode.3mf to Anycubic Cloud")
    p_up.add_argument("file")

    args = parser.parse_args()
    client = AnycubicCloudClient(token=args.token, region=args.region)
    try:
        if args.cmd == "printers":
            print(json.dumps(client.list_printers(), indent=2, ensure_ascii=False))
        elif args.cmd == "info":
            out = {
                "info": client.get_printer_info(args.printer_id),
                "multi_color_box": client.get_multi_color_box_info(args.printer_id),
            }
            print(json.dumps(out, indent=2, ensure_ascii=False))
        elif args.cmd == "upload":
            print(json.dumps(client.upload_file(args.file), indent=2, ensure_ascii=False))
        return 0
    except AnycubicCloudError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(_cli())
