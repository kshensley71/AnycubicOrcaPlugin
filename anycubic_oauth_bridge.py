#!/usr/bin/env python3
"""Silent Linux URI bridge for acnext:// and acnextcn:// OAuth callbacks.

1. When OrcaSlicer's Anycubic plugin is actively waiting on 127.0.0.1:18923,
   delivers acnext://login?code=... straight to OrcaSlicer.
2. Otherwise forwards the URI transparently to any previously registered
   .desktop handler (e.g. AnycubicSlicerNext) backed up by the installer.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import urllib.request
from typing import Dict, List, Optional, Tuple

DEFAULT_CALLBACK_URL = "http://127.0.0.1:18923/callback"
OUR_DESKTOP_ID = "anycubic-orca-oauth-bridge.desktop"
OUR_BRIDGE_NAME = "anycubic_oauth_bridge.py"


def try_deliver_to_orca(raw_url: str, callback_url: str = DEFAULT_CALLBACK_URL, timeout: float = 1.5) -> bool:
    """POST the OAuth callback URL to OrcaSlicer's local loopback listener."""
    req = urllib.request.Request(
        callback_url,
        data=raw_url.encode("utf-8"),
        headers={"Content-Type": "text/plain; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return getattr(resp, "status", 0) == 200
    except Exception:
        return False


def _application_dirs() -> List[pathlib.Path]:
    dirs: List[pathlib.Path] = []
    xdg_data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg_data_home:
        dirs.append(pathlib.Path(xdg_data_home) / "applications")
    else:
        dirs.append(pathlib.Path.home() / ".local" / "share" / "applications")

    xdg_data_dirs = os.environ.get("XDG_DATA_DIRS", "").strip() or "/usr/local/share:/usr/share"
    for entry in xdg_data_dirs.split(":"):
        entry = entry.strip()
        if entry:
            dirs.append(pathlib.Path(entry) / "applications")
    return dirs


def find_desktop_file(desktop_id: str) -> Optional[pathlib.Path]:
    """Locate a .desktop file by ID across standard XDG application directories."""
    clean = (desktop_id or "").strip()
    if not clean or clean == OUR_DESKTOP_ID or "/" in clean or "\\" in clean:
        return None
    for app_dir in _application_dirs():
        candidate = app_dir / clean
        if candidate.is_file():
            return candidate
    return None


def parse_desktop_entry(path: pathlib.Path) -> Dict[str, str]:
    """Read key=value pairs from the [Desktop Entry] section without %-interpolation."""
    in_section = False
    entries: Dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return entries

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            in_section = stripped == "[Desktop Entry]"
            continue
        if in_section and "=" in line:
            key, val = line.split("=", 1)
            entries[key.strip()] = val.strip()
    return entries


def _split_desktop_exec(exec_line: str) -> List[str]:
    """Split a Desktop Entry Exec= line according to the Freedesktop Desktop Entry Spec."""
    tokens: List[str] = []
    buf: List[str] = []
    in_quotes = False
    i = 0
    n = len(exec_line)
    while i < n:
        ch = exec_line[i]
        if in_quotes:
            if ch == "\\" and i + 1 < n and exec_line[i + 1] in ('"', "`", "$", "\\"):
                buf.append(exec_line[i + 1])
                i += 2
                continue
            if ch == '"':
                in_quotes = False
                i += 1
                continue
            buf.append(ch)
            i += 1
        else:
            if ch == '"':
                in_quotes = True
                i += 1
                continue
            if ch.isspace():
                if buf:
                    tokens.append("".join(buf))
                    buf = []
                i += 1
                continue
            if ch == "\\" and i + 1 < n:
                buf.append(exec_line[i + 1])
                i += 2
                continue
            buf.append(ch)
            i += 1
    if buf:
        tokens.append("".join(buf))
    return tokens


def build_desktop_argv(exec_line: str, raw_url: str) -> List[str]:
    """Expand Desktop Entry Exec= field codes for a single URI argument."""
    raw_tokens = _split_desktop_exec(exec_line)
    argv: List[str] = []
    url_inserted = False

    for tok in raw_tokens:
        if tok in ("%u", "%U", "%f", "%F"):
            argv.append(raw_url)
            url_inserted = True
            continue
        if tok in ("%i", "%c", "%k", "%d", "%D", "%n", "%N", "%v", "%m"):
            continue

        out: List[str] = []
        i = 0
        while i < len(tok):
            if tok[i] == "%" and i + 1 < len(tok):
                code = tok[i + 1]
                if code == "%":
                    out.append("%")
                elif code in ("u", "U", "f", "F"):
                    out.append(raw_url)
                    url_inserted = True
                # Ignore other field codes cleanly
                i += 2
                continue
            out.append(tok[i])
            i += 1
        expanded = "".join(out)
        if expanded:
            argv.append(expanded)

    if argv and not url_inserted:
        argv.append(raw_url)
    return argv


def _load_prev_handler(backup_dir: pathlib.Path, scheme: str) -> str:
    marker = backup_dir / f"uri_{scheme}.json"
    if not marker.is_file():
        return ""
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return str(data.get("prev_handler") or "").strip()
    except Exception:
        pass
    return ""


def resolve_fallback_command(scheme: str, raw_url: str, backup_dir: pathlib.Path) -> Optional[Tuple[List[str], Optional[str]]]:
    """Resolve the fallback argv and optional cwd for a previously registered .desktop handler."""
    prev_id = _load_prev_handler(backup_dir, scheme)
    if not prev_id or prev_id == OUR_DESKTOP_ID:
        return None
    desktop_path = find_desktop_file(prev_id)
    if desktop_path is None:
        return None
    entry = parse_desktop_entry(desktop_path)
    exec_line = entry.get("Exec", "").strip()
    if not exec_line:
        return None
    argv = build_desktop_argv(exec_line, raw_url)
    if not argv:
        return None
    # Guard against recursive self-invocation
    if any(OUR_BRIDGE_NAME in part for part in argv):
        return None
    workdir = entry.get("Path", "").strip() or None
    if workdir and not pathlib.Path(workdir).is_dir():
        workdir = None
    return argv, workdir


def forward_to_original_handler(scheme: str, raw_url: str, backup_dir: pathlib.Path) -> bool:
    resolved = resolve_fallback_command(scheme, raw_url, backup_dir)
    if resolved is None:
        return False
    argv, workdir = resolved
    try:
        subprocess.Popen(
            argv,
            cwd=workdir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except OSError:
        return False


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--backup-dir", default="")
    parser.add_argument("--callback-url", default=DEFAULT_CALLBACK_URL)
    parser.add_argument("url", nargs="?")
    args, _unknown = parser.parse_known_args(argv)

    raw_url = (args.url or "").strip()
    if not raw_url:
        return 0
    low_url = raw_url.lower()
    if "://" not in low_url:
        return 0
    scheme = low_url.split("://", 1)[0]
    if not scheme:
        return 0

    if "://login" in low_url:
        if try_deliver_to_orca(raw_url, callback_url=args.callback_url):
            return 0

    if args.backup_dir:
        backup_dir = pathlib.Path(args.backup_dir)
    else:
        backup_dir = pathlib.Path(__file__).resolve().parent.parent / "anycubic_plugin_backup"

    forward_to_original_handler(scheme, raw_url, backup_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
