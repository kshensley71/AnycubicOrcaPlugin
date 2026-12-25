#!/usr/bin/env python3
"""Installer / uninstaller of the Anycubic plugin for OrcaSlicer 2.5+ (Linux).

Install:
  - copies the plugin (.whl) to <OrcaDataDir>/orca_plugins/
  - registers the Anycubic Cloud sign-in bridge (acnext:// and acnextcn://)
    via XDG desktop entry & mimeapps.list
  - installs the Anycubic printer profiles to <OrcaDataDir>/system/
  - enables 'use_printer_agents' in OrcaSlicer.conf
Before the first change a backup is made (URI handler, profiles, settings).
An update keeps the plugin settings and the Anycubic Cloud sign-in.
Later installs do NOT overwrite that backup, so it always holds the state
from before the first install.

Uninstall (--uninstall) restores the backed-up state and deletes the backup.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

PLUGIN_VERSION = "2.0.15"
PLUGIN_PREFIX = "anycubic_orca_plugin-"
# For releases that change the meaning or format of a saved setting: set this to that release (e.g. "2.1.0")
# and leave it there. Settings saved by older versions are then reset. New settings alone do not need it.
RESET_SETTINGS_OLDER_THAN = ""
WHEEL_NAME = f"{PLUGIN_PREFIX}{PLUGIN_VERSION}-py3-none-any.whl"

SCHEMES = ("acnext", "acnextcn")
DESKTOP_ID = "anycubic-orca-oauth-bridge.desktop"
BRIDGE_FILENAME = "anycubic_oauth_bridge.py"

CONF_SETTINGS = (
    ("use_printer_agents", r'"use_printer_agents"\s*:\s*', "false", "true"),
    ("last_print_action", r'"last_print_action"\s*:\s*', '"export_gcode"', '"print_plate"'),
)

FLATPAK_IDS = (
    "com.orcaslicer.OrcaSlicer",
    "io.github.softfever.OrcaSlicer",
)


def _use_color() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _write_colored(prefix: str, msg: str, color_code: str) -> None:
    if _use_color():
        print(f"\033[{color_code}m{prefix}\033[0m {msg}")
    else:
        print(f"{prefix} {msg}")


def write_ok(msg: str) -> None:
    _write_colored("[OK]  ", msg, "32")


def write_info(msg: str) -> None:
    _write_colored("[INFO]", msg, "33")


def write_header(msg: str) -> None:
    if _use_color():
        print(f"\033[36m{msg}\033[0m")
    else:
        print(msg)


def write_error(msg: str) -> None:
    if _use_color():
        print(f"\n\033[31m[ERROR] {msg}\033[0m", file=sys.stderr)
    else:
        print(f"\n[ERROR] {msg}", file=sys.stderr)


# ---------------------------------------------------------------- paths & detection


def default_xdg_config_home(override: str = "") -> pathlib.Path:
    if override:
        return pathlib.Path(override).expanduser()
    env = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if env:
        return pathlib.Path(env).expanduser()
    return pathlib.Path.home() / ".config"


def default_xdg_data_home(override: str = "") -> pathlib.Path:
    if override:
        return pathlib.Path(override).expanduser()
    env = os.environ.get("XDG_DATA_HOME", "").strip()
    if env:
        return pathlib.Path(env).expanduser()
    return pathlib.Path.home() / ".local" / "share"


def flatpak_orca_dirs(home: Optional[pathlib.Path] = None) -> List[pathlib.Path]:
    base = home if home is not None else pathlib.Path.home()
    return [base / ".var" / "app" / app_id / "config" / "OrcaSlicer" for app_id in FLATPAK_IDS]


def detect_orca_data_dir(
    explicit_dir: str = "",
    use_flatpak: bool = False,
    xdg_config_home: Optional[pathlib.Path] = None,
    home: Optional[pathlib.Path] = None,
) -> Tuple[pathlib.Path, List[pathlib.Path]]:
    """Resolve OrcaSlicer's Linux data directory and return (chosen_dir, other_existing_dirs)."""
    if explicit_dir:
        return pathlib.Path(explicit_dir).expanduser(), []

    fp_dirs = flatpak_orca_dirs(home=home)
    if use_flatpak:
        existing_fp = [d for d in fp_dirs if d.is_dir()]
        if existing_fp:
            chosen = next((d for d in existing_fp if (d / "OrcaSlicer.conf").is_file()), existing_fp[0])
            return chosen, [d for d in existing_fp if d != chosen]
        return fp_dirs[0], []

    cfg_home = xdg_config_home if xdg_config_home is not None else default_xdg_config_home()
    std_dir = cfg_home / "OrcaSlicer"
    candidates = [std_dir, *fp_dirs]
    existing = [d for d in candidates if d.is_dir()]
    if not existing:
        return std_dir, []
    if len(existing) == 1:
        return existing[0], []
    with_conf = [d for d in existing if (d / "OrcaSlicer.conf").is_file()]
    chosen = with_conf[0] if with_conf else existing[0]
    others = [d for d in existing if d != chosen]
    return chosen, others


# ---------------------------------------------------------------- process check


def assert_orca_not_running(force: bool = False) -> None:
    if force:
        return
    proc_root = pathlib.Path("/proc")
    if not proc_root.is_dir():
        return
    my_pids = {os.getpid(), os.getppid()}
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid in my_pids:
            continue
        try:
            comm = (entry / "comm").read_text(encoding="utf-8", errors="ignore").strip().lower()
        except OSError:
            continue
        if comm in ("orca-slicer", "orcaslicer"):
            raise RuntimeError("OrcaSlicer is running. Close it and run this script again (or pass --force).")
        try:
            raw_cmd = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw_cmd:
            continue
        argv0 = raw_cmd.split(b"\x00", 1)[0].decode("utf-8", errors="ignore")
        base = os.path.basename(argv0).lower()
        if base in ("orca-slicer", "orcaslicer") or (base.startswith("orcaslicer") and base.endswith(".appimage")):
            raise RuntimeError("OrcaSlicer is running. Close it and run this script again (or pass --force).")


# ---------------------------------------------------------------- XDG URI handler


def _quote_desktop_arg(value: str) -> str:
    """Escape and quote a single Desktop Entry Exec= argument per Freedesktop spec."""
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("`", "\\`")
        .replace("$", "\\$")
        .replace("%", "%%")
    )
    return f'"{escaped}"'


def _read_mimeapps_default(mimeapps_path: pathlib.Path, mime_type: str) -> Optional[str]:
    if not mimeapps_path.is_file():
        return None
    in_default = False
    for raw_line in mimeapps_path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            in_default = stripped == "[Default Applications]"
            continue
        if in_default and "=" in raw_line:
            key, val = raw_line.split("=", 1)
            if key.strip() == mime_type:
                return val.strip()
    return None


def _write_mimeapps_default(mimeapps_path: pathlib.Path, mime_type: str, value: Optional[str]) -> None:
    """Set or remove a key under [Default Applications] while preserving all other lines."""
    lines: List[str] = []
    if mimeapps_path.is_file():
        lines = mimeapps_path.read_text(encoding="utf-8", errors="replace").splitlines()

    sec_start = -1
    sec_end = len(lines)
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if stripped == "[Default Applications]":
                sec_start = i
            elif sec_start != -1:
                sec_end = i
                break

    if sec_start == -1:
        if value is None:
            return
        if lines and lines[-1].strip():
            lines.append("")
        lines.append("[Default Applications]")
        lines.append(f"{mime_type}={value}")
    else:
        body = lines[sec_start + 1 : sec_end]
        new_body: List[str] = []
        replaced = False
        for line in body:
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in line:
                key = line.split("=", 1)[0].strip()
                if key == mime_type:
                    if value is not None and not replaced:
                        new_body.append(f"{mime_type}={value}")
                        replaced = True
                    continue
            new_body.append(line)
        if value is not None and not replaced:
            # Insert before trailing blank lines of the section
            insert_at = len(new_body)
            while insert_at > 0 and not new_body[insert_at - 1].strip():
                insert_at -= 1
            new_body.insert(insert_at, f"{mime_type}={value}")
        lines = lines[: sec_start + 1] + new_body + lines[sec_end:]

        # If [Default Applications] is now empty and nothing else meaningful exists, clean up
        if value is None:
            remaining_in_sec = [
                ln for ln in new_body if ln.strip() and not ln.strip().startswith("#")
            ]
            if not remaining_in_sec:
                other_non_empty = [
                    ln for ln in (lines[:sec_start] + lines[sec_start + 1 + len(new_body) :]) if ln.strip()
                ]
                if not other_non_empty:
                    if mimeapps_path.is_file():
                        mimeapps_path.unlink()
                    return

    mimeapps_path.parent.mkdir(parents=True, exist_ok=True)
    mimeapps_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _first_external_desktop_id(value: Optional[str]) -> str:
    if not value:
        return ""
    for part in value.split(";"):
        cand = part.strip()
        if cand and cand != DESKTOP_ID:
            return cand
    return ""


def _find_system_default_handler(mime_type: str) -> str:
    """Check system-wide mimeapps.list files for an existing default handler."""
    candidates: List[pathlib.Path] = []
    xdg_cfg_dirs = os.environ.get("XDG_CONFIG_DIRS", "").strip() or "/etc/xdg"
    for d in xdg_cfg_dirs.split(":"):
        if d.strip():
            candidates.append(pathlib.Path(d.strip()) / "mimeapps.list")
    xdg_data_dirs = os.environ.get("XDG_DATA_DIRS", "").strip() or "/usr/local/share:/usr/share"
    for d in xdg_data_dirs.split(":"):
        if d.strip():
            candidates.append(pathlib.Path(d.strip()) / "applications" / "mimeapps.list")
    for path in candidates:
        val = _read_mimeapps_default(path, mime_type)
        ext = _first_external_desktop_id(val)
        if ext:
            return ext
    return ""


def _is_our_handler(value: Optional[str]) -> bool:
    if not value:
        return False
    parts = [p.strip() for p in value.split(";") if p.strip()]
    return bool(parts) and parts[0] == DESKTOP_ID


def _refresh_desktop_database(apps_dir: pathlib.Path) -> None:
    tool = shutil.which("update-desktop-database")
    if not tool or not apps_dir.is_dir():
        return
    try:
        subprocess.run(
            [tool, str(apps_dir)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=10,
        )
    except Exception:
        pass


def backup_uri_handler(
    scheme: str,
    backup_dir: pathlib.Path,
    mimeapps_path: pathlib.Path,
    check_system_defaults: bool = True,
) -> None:
    marker = backup_dir / f"uri_{scheme}.json"
    if marker.is_file():
        write_info(f"Backup of the {scheme}:// handler already exists - keeping it unchanged")
        return

    backup_dir.mkdir(parents=True, exist_ok=True)
    mime_type = f"x-scheme-handler/{scheme}"
    current = _read_mimeapps_default(mimeapps_path, mime_type)

    had_entry = False
    orig_value = ""
    prev_handler = ""

    if current is not None and not _is_our_handler(current):
        had_entry = True
        orig_value = current
        prev_handler = _first_external_desktop_id(current)
    elif check_system_defaults:
        prev_handler = _find_system_default_handler(mime_type)

    record = {
        "scheme": scheme,
        "had_mimeapps_entry": had_entry,
        "mimeapps_value": orig_value,
        "prev_handler": prev_handler,
    }
    marker.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    if had_entry:
        write_ok(f"Backed up {scheme}:// handler from {mimeapps_path} ({orig_value})")
    else:
        write_ok(f"Recorded that {scheme}:// had no user handler in {mimeapps_path}")


def register_uri_handlers(
    bridge_dst: pathlib.Path,
    backup_dir: pathlib.Path,
    apps_dir: pathlib.Path,
    mimeapps_path: pathlib.Path,
) -> None:
    apps_dir.mkdir(parents=True, exist_ok=True)
    desktop_path = apps_dir / DESKTOP_ID
    exec_line = f"{_quote_desktop_arg(str(bridge_dst))} --backup-dir {_quote_desktop_arg(str(backup_dir))} %u"
    mime_list = ";".join(f"x-scheme-handler/{s}" for s in SCHEMES) + ";"
    desktop_text = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Anycubic OrcaSlicer OAuth Bridge\n"
        "Comment=Routes acnext:// and acnextcn:// sign-in links to OrcaSlicer\n"
        f"Exec={exec_line}\n"
        "Terminal=false\n"
        "NoDisplay=true\n"
        f"MimeType={mime_list}\n"
    )
    desktop_path.write_text(desktop_text, encoding="utf-8")
    for scheme in SCHEMES:
        _write_mimeapps_default(mimeapps_path, f"x-scheme-handler/{scheme}", DESKTOP_ID)
    _refresh_desktop_database(apps_dir)


def restore_uri_handlers(
    backup_dir: pathlib.Path,
    apps_dir: pathlib.Path,
    mimeapps_path: pathlib.Path,
) -> None:
    for scheme in SCHEMES:
        mime_type = f"x-scheme-handler/{scheme}"
        marker = backup_dir / f"uri_{scheme}.json"
        record: Dict[str, Any] = {}
        if marker.is_file():
            try:
                loaded = json.loads(marker.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    record = loaded
            except Exception:
                record = {}

        current = _read_mimeapps_default(mimeapps_path, mime_type)
        if current is not None and not _is_our_handler(current):
            write_info(f"The {scheme}:// handler was changed by another program - leaving it unchanged")
        else:
            had_entry = bool(record.get("had_mimeapps_entry"))
            orig_value = str(record.get("mimeapps_value") or "").strip()
            if had_entry and orig_value:
                _write_mimeapps_default(mimeapps_path, mime_type, orig_value)
                write_ok(f"Restored original {scheme}:// handler ({orig_value})")
            elif current is not None or marker.is_file():
                _write_mimeapps_default(mimeapps_path, mime_type, None)
                write_ok(f"Removed {scheme}:// handler (it did not exist before install)")

        if marker.is_file():
            marker.unlink()

    desktop_path = apps_dir / DESKTOP_ID
    if desktop_path.is_file():
        desktop_path.unlink()
        _refresh_desktop_database(apps_dir)


# ---------------------------------------------------------------- profiles


def backup_profiles(system_dir: pathlib.Path, backup_dir: pathlib.Path) -> None:
    marker = backup_dir / "profiles.state"
    if marker.is_file():
        write_info("Backup of the Anycubic profiles already exists - keeping it unchanged")
        return
    backup_dir.mkdir(parents=True, exist_ok=True)
    json_path = system_dir / "Anycubic.json"
    dir_path = system_dir / "Anycubic"
    if json_path.is_file():
        shutil.copy2(json_path, backup_dir / "Anycubic.json")
        if dir_path.is_dir():
            dst = backup_dir / "Anycubic"
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(dir_path, dst)
        state = "saved"
    else:
        state = "absent"
    marker.write_text(state + "\n", encoding="ascii")
    write_ok(f"Recorded pre-install state of the Anycubic profiles ({state})")


def restore_profiles(system_dir: pathlib.Path, backup_dir: pathlib.Path) -> None:
    marker = backup_dir / "profiles.state"
    if not marker.is_file():
        return
    state = marker.read_text(encoding="ascii").strip()
    json_path = system_dir / "Anycubic.json"
    dir_path = system_dir / "Anycubic"
    if dir_path.exists():
        shutil.rmtree(dir_path)
    if json_path.exists():
        json_path.unlink()

    if state == "saved":
        bak_json = backup_dir / "Anycubic.json"
        bak_dir = backup_dir / "Anycubic"
        system_dir.mkdir(parents=True, exist_ok=True)
        if bak_json.is_file():
            shutil.copy2(bak_json, json_path)
        if bak_dir.is_dir():
            shutil.copytree(bak_dir, dir_path)
        write_ok("Restored original Anycubic profiles")
    else:
        write_ok("Removed plugin profiles - OrcaSlicer restores its bundled Anycubic profiles on next start")

    for name in ("profiles.state", "Anycubic.json", "Anycubic"):
        p = backup_dir / name
        if p.is_dir():
            shutil.rmtree(p)
        elif p.exists():
            p.unlink()


# ---------------------------------------------------------------- OrcaSlicer.conf


def update_orca_conf(orca_conf_path: pathlib.Path, backup_dir: pathlib.Path) -> None:
    if not orca_conf_path.is_file():
        return
    text = orca_conf_path.read_text(encoding="utf-8")
    changed = False
    backup_dir.mkdir(parents=True, exist_ok=True)
    for key, pattern, orig, new in CONF_SETTINGS:
        rx = re.compile(pattern + re.escape(orig))
        if rx.search(text):
            marker = backup_dir / f"conf_{key}.prev"
            if not marker.is_file():
                marker.write_text(orig + "\n", encoding="ascii")
            text = rx.sub(f'"{key}": {new}', text)
            changed = True
    if changed:
        orca_conf_path.write_text(text, encoding="utf-8")
        write_ok("Updated OrcaSlicer.conf (use_printer_agents, default action 'Print plate')")


def restore_orca_conf(orca_conf_path: pathlib.Path, backup_dir: pathlib.Path) -> None:
    if not orca_conf_path.is_file():
        if backup_dir.is_dir():
            for p in backup_dir.glob("conf_*.prev"):
                p.unlink()
        return
    text = orca_conf_path.read_text(encoding="utf-8")
    changed = False
    for key, pattern, orig, new in CONF_SETTINGS:
        marker = backup_dir / f"conf_{key}.prev"
        if not marker.is_file():
            continue
        rx = re.compile(pattern + re.escape(new))
        if rx.search(text):
            text = rx.sub(f'"{key}": {orig}', text)
            changed = True
        marker.unlink()
    if changed:
        orca_conf_path.write_text(text, encoding="utf-8")
        write_ok("Restored previous settings in OrcaSlicer.conf")


# ---------------------------------------------------------------- plugin & config.json


def get_installed_plugin_dirs(plugins_root: pathlib.Path) -> List[pathlib.Path]:
    if not plugins_root.is_dir():
        return []
    return sorted(
        p for p in plugins_root.iterdir() if p.is_dir() and p.name.startswith(PLUGIN_PREFIX)
    )


def parse_plugin_version(text: str) -> Tuple[int, ...]:
    nums: List[int] = []
    for part in str(text or "").strip().split("."):
        m = re.match(r"^(\d+)", part)
        if not m:
            break
        nums.append(int(m.group(1)))
    return tuple(nums) if nums else (0, 0)


def remove_plugin_config_entries(plugin_cfg: pathlib.Path) -> None:
    """Remove the plugin's saved configuration (incl. Anycubic Cloud session) from orca_plugins/config.json."""
    if not plugin_cfg.is_file():
        return
    try:
        doc = json.loads(plugin_cfg.read_text(encoding="utf-8-sig"))
    except Exception:
        write_info(f"Cannot read {plugin_cfg} - skipping")
        return
    if not isinstance(doc, dict) or not isinstance(doc.get("config"), list):
        return
    all_entries = doc["config"]
    keep = [
        e for e in all_entries
        if not (isinstance(e, dict) and str(e.get("plugin_key") or "").startswith(PLUGIN_PREFIX))
    ]
    if len(keep) == len(all_entries):
        return
    doc["config"] = keep
    plugin_cfg.write_text(json.dumps(doc, indent=4, ensure_ascii=False) + "\n", encoding="utf-8")
    write_ok("Removed saved plugin configuration (including the Anycubic Cloud session)")


def move_plugin_config_entries(plugin_cfg: pathlib.Path, installed_keys: List[str]) -> None:
    """Carry over saved settings (incl. Anycubic Cloud sign-in) from the previous plugin version."""
    if not plugin_cfg.is_file():
        return
    new_key = WHEEL_NAME[:-4] if WHEEL_NAME.endswith(".whl") else WHEEL_NAME
    try:
        doc = json.loads(plugin_cfg.read_text(encoding="utf-8-sig"))
        if not isinstance(doc, dict) or not isinstance(doc.get("config"), list):
            return
        all_entries = doc["config"]
        ours = [
            e for e in all_entries
            if isinstance(e, dict) and str(e.get("plugin_key") or "").startswith(PLUGIN_PREFIX)
        ]
        if not ours:
            return

        keys = list(dict.fromkeys(str(e.get("plugin_key") or "") for e in ours))
        old_key = next((k for k in keys if k in installed_keys), None)
        if old_key is None:
            old_key = max(
                keys,
                key=lambda k: parse_plugin_version(k[len(PLUGIN_PREFIX) :].split("-", 1)[0]),
            )

        moved = [e for e in ours if str(e.get("plugin_key") or "") == old_key]
        if RESET_SETTINGS_OLDER_THAN:
            limit = parse_plugin_version(RESET_SETTINGS_OLDER_THAN)
            if any(parse_plugin_version(str(e.get("plugin_version") or "")) < limit for e in moved):
                remove_plugin_config_entries(plugin_cfg)
                write_info("This version needs new settings - sign in to Anycubic Cloud again")
                return
        if old_key == new_key:
            return

        # plugin_version stays: it records which version saved these settings (see RESET_SETTINGS_OLDER_THAN)
        for entry in moved:
            entry["plugin_key"] = new_key
        # Drop entries of even older versions: nothing reads them and they hold old sign-in tokens
        others = [
            e for e in all_entries
            if not (isinstance(e, dict) and str(e.get("plugin_key") or "").startswith(PLUGIN_PREFIX))
        ]
        doc["config"] = others + moved
        plugin_cfg.write_text(json.dumps(doc, indent=4, ensure_ascii=False) + "\n", encoding="utf-8")
        write_ok("Kept plugin settings (including the Anycubic Cloud sign-in)")
    except Exception:
        write_info("Could not carry over the plugin settings - sign in to Anycubic Cloud again")


# ---------------------------------------------------------------- install / uninstall


def invoke_uninstall(
    orca_data_dir: pathlib.Path,
    manage_uri_handler: bool,
    skip_profiles: bool,
    force: bool,
    apps_dir: pathlib.Path,
    mimeapps_path: pathlib.Path,
) -> None:
    write_header("=== Uninstalling Anycubic OrcaSlicer Plugin (Linux) ===")
    assert_orca_not_running(force=force)

    plugins_root = orca_data_dir / "orca_plugins"
    bridge_dst = plugins_root / BRIDGE_FILENAME
    plugin_cfg = plugins_root / "config.json"
    system_dir = orca_data_dir / "system"
    orca_conf_path = orca_data_dir / "OrcaSlicer.conf"
    backup_dir = orca_data_dir / "anycubic_plugin_backup"

    dirs = get_installed_plugin_dirs(plugins_root)
    for d in dirs:
        shutil.rmtree(d)
        write_ok(f"Removed plugin: {d}")
    if not dirs:
        write_info(f"Plugin was not installed in: {plugins_root}")
    if bridge_dst.is_file():
        bridge_dst.unlink()
    remove_plugin_config_entries(plugin_cfg)

    if manage_uri_handler:
        restore_uri_handlers(backup_dir, apps_dir, mimeapps_path)
    if not skip_profiles:
        restore_profiles(system_dir, backup_dir)
    restore_orca_conf(orca_conf_path, backup_dir)

    if backup_dir.is_dir() and not any(backup_dir.iterdir()):
        backup_dir.rmdir()

    print("")
    write_ok("Uninstall complete.")


def invoke_install(
    script_dir: pathlib.Path,
    orca_data_dir: pathlib.Path,
    other_orca_dirs: List[pathlib.Path],
    reset_settings: bool,
    skip_profiles: bool,
    manage_uri_handler: bool,
    check_system_uri_defaults: bool,
    force: bool,
    apps_dir: pathlib.Path,
    mimeapps_path: pathlib.Path,
) -> None:
    write_header(f"=== Anycubic plugin {PLUGIN_VERSION} installer for OrcaSlicer 2.5+ (Linux) ===")
    wheel_src = script_dir / "dist" / WHEEL_NAME
    bridge_src = script_dir / BRIDGE_FILENAME
    profiles_src = script_dir / "profiles"

    if not wheel_src.is_file():
        raise FileNotFoundError(f"Plugin file not found: {wheel_src}")
    if not bridge_src.is_file():
        raise FileNotFoundError(f"OAuth bridge script not found: {bridge_src}")
    assert_orca_not_running(force=force)

    write_info(f"Target OrcaSlicer data folder: {orca_data_dir}")
    for other in other_orca_dirs:
        write_info(f"Also detected another OrcaSlicer data folder: {other} (use --orca-data-dir or --flatpak to target it)")

    plugins_root = orca_data_dir / "orca_plugins"
    plugin_dir = plugins_root / WHEEL_NAME
    bridge_dst = plugins_root / BRIDGE_FILENAME
    plugin_cfg = plugins_root / "config.json"
    system_dir = orca_data_dir / "system"
    orca_conf_path = orca_data_dir / "OrcaSlicer.conf"
    backup_dir = orca_data_dir / "anycubic_plugin_backup"

    # Permissions granted earlier (also to an older version) are kept.
    perms: Dict[str, Any] = {
        "fs_read": [],
        "fs_readwrite": [],
        "network_http": [],
        "network_socket": [],
        "process": [],
        "threading": False,
        "events": [],
        "full_access": False,
    }
    installed_keys: List[str] = []
    for d in get_installed_plugin_dirs(plugins_root):
        key = d.name[:-4] if d.name.endswith(".whl") else d.name
        installed_keys.append(key)
        st = d / ".install_state.json"
        if st.is_file():
            try:
                prev_state = json.loads(st.read_text(encoding="utf-8-sig"))
                if isinstance(prev_state, dict) and isinstance(prev_state.get("permissions"), dict):
                    perms = prev_state["permissions"]
            except Exception:
                pass
        shutil.rmtree(d)

    # Collapse stale per-request LAN printer URLs (e.g. http://<ip>:18910/ctrl?ts=... from 2.0.14)
    # into the bare host entry expected by http.client.connect so upgrading cleans up old prompts.
    net_http = perms.get("network_http")
    if isinstance(net_http, list):
        cleaned_http: List[str] = []
        for entry in net_http:
            s = str(entry)
            m = re.match(r"^http://([^/:]+):18910/(?:ctrl\?|info$|gcode_upload)", s)
            target = m.group(1) if m else s
            if target not in cleaned_http:
                cleaned_http.append(target)
        perms["network_http"] = cleaned_http

    plugin_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(wheel_src, plugin_dir / WHEEL_NAME)
    install_state = {
        "installed_from": "local",
        "installed_version": PLUGIN_VERSION,
        "plugin_name": "anycubic-orca-plugin",
        "enabled": True,
        "permissions": perms,
        "capabilities": [
            {"Anycubic Printer Agent": True},
            {"Anycubic Workbench": True},
            {"Anycubic Cloud Login": True},
            {"Anycubic Bed Assets": True},
        ],
    }
    (plugin_dir / ".install_state.json").write_text(
        json.dumps(install_state, indent=4) + "\n", encoding="utf-8"
    )
    write_ok(f"Installed plugin to: {plugin_dir}")

    if reset_settings:
        remove_plugin_config_entries(plugin_cfg)
    else:
        move_plugin_config_entries(plugin_cfg, installed_keys)

    shutil.copy2(bridge_src, bridge_dst)
    bridge_dst.chmod(bridge_dst.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    if manage_uri_handler:
        for scheme in SCHEMES:
            backup_uri_handler(
                scheme,
                backup_dir,
                mimeapps_path,
                check_system_defaults=check_system_uri_defaults,
            )
        register_uri_handlers(bridge_dst, backup_dir, apps_dir, mimeapps_path)
        write_ok("Registered Anycubic Cloud sign-in bridge (acnext:// -> OrcaSlicer)")

    update_orca_conf(orca_conf_path, backup_dir)

    if not skip_profiles and (profiles_src / "Anycubic.json").is_file():
        system_dir.mkdir(parents=True, exist_ok=True)
        backup_profiles(system_dir, backup_dir)
        target_dir = system_dir / "Anycubic"
        if target_dir.exists():
            shutil.rmtree(target_dir)
        shutil.copy2(profiles_src / "Anycubic.json", system_dir / "Anycubic.json")
        shutil.copytree(profiles_src / "Anycubic", target_dir)
        write_ok(f"Installed Anycubic printer profiles to: {system_dir}")

    print("")
    write_ok("Installation completed successfully!")
    print("1. Start OrcaSlicer and accept the plugin permissions.")
    print("2. Select an Anycubic printer (e.g. Kobra S1 / Kobra 3 / Kobra 4 / Kobra X).")
    print("3. 'Anycubic Workbench' tab: 'Sign In with Browser' (Cloud) or 'Scan LAN (SSDP)'.")


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=f"Installer / uninstaller for Anycubic OrcaSlicer Plugin {PLUGIN_VERSION} (Linux)."
    )
    parser.add_argument("--uninstall", action="store_true", help="Remove the plugin and restore backed-up settings.")
    parser.add_argument(
        "--reset-settings",
        action="store_true",
        help="Install with empty plugin settings (you will need to sign in to Anycubic Cloud again).",
    )
    parser.add_argument("--skip-profiles", action="store_true", help="Do not install or restore printer profiles.")
    parser.add_argument(
        "--skip-uri-handler",
        action="store_true",
        help="Do not register or restore the acnext:// and acnextcn:// URI handlers.",
    )
    parser.add_argument(
        "--register-uri-handler",
        action="store_true",
        help="Register or restore URI handlers even when --orca-data-dir is set.",
    )
    parser.add_argument("--force", action="store_true", help="Skip the check for a running OrcaSlicer process.")
    parser.add_argument(
        "--flatpak",
        action="store_true",
        help="Target the Flatpak OrcaSlicer data folder (~/.var/app/com.orcaslicer.OrcaSlicer/config/OrcaSlicer).",
    )
    parser.add_argument(
        "--orca-data-dir",
        default="",
        help="Custom OrcaSlicer data folder. Leaves desktop URI handlers untouched unless --register-uri-handler is set.",
    )
    parser.add_argument(
        "--xdg-config-home",
        default="",
        help="Tests/advanced: override XDG_CONFIG_HOME (used for mimeapps.list).",
    )
    parser.add_argument(
        "--xdg-data-home",
        default="",
        help="Tests/advanced: override XDG_DATA_HOME (used for applications/*.desktop).",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    script_dir = pathlib.Path(__file__).resolve().parent
    xdg_cfg_home = default_xdg_config_home(args.xdg_config_home)
    xdg_data_home = default_xdg_data_home(args.xdg_data_home)

    using_custom_orca_dir = bool(args.orca_data_dir)
    using_xdg_override = bool(args.xdg_config_home or args.xdg_data_home)
    manage_uri_handler = (not args.skip_uri_handler) and (
        (not using_custom_orca_dir) or args.register_uri_handler or using_xdg_override
    )

    orca_data_dir, other_dirs = detect_orca_data_dir(
        explicit_dir=args.orca_data_dir,
        use_flatpak=args.flatpak,
        xdg_config_home=xdg_cfg_home,
    )
    apps_dir = xdg_data_home / "applications"
    mimeapps_path = xdg_cfg_home / "mimeapps.list"

    try:
        if args.uninstall:
            invoke_uninstall(
                orca_data_dir=orca_data_dir,
                manage_uri_handler=manage_uri_handler,
                skip_profiles=args.skip_profiles,
                force=args.force,
                apps_dir=apps_dir,
                mimeapps_path=mimeapps_path,
            )
        else:
            invoke_install(
                script_dir=script_dir,
                orca_data_dir=orca_data_dir,
                other_orca_dirs=other_dirs,
                reset_settings=args.reset_settings,
                skip_profiles=args.skip_profiles,
                manage_uri_handler=manage_uri_handler,
                check_system_uri_defaults=not using_xdg_override,
                force=args.force,
                apps_dir=apps_dir,
                mimeapps_path=mimeapps_path,
            )
        return 0
    except Exception as exc:
        write_error(str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
