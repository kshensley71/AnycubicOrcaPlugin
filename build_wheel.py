#!/usr/bin/env python3
"""Build the OrcaSlicer 2.5+ plugin wheel (.whl) and the Windows & Linux release archives.

Usage:
    python build_wheel.py                 # dist/<wheel>.whl + Windows .zip + Linux .tar.gz
    python build_wheel.py --wheel-only    # only the wheel
    python build_wheel.py --linux-only    # wheel + Linux .tar.gz
    python build_wheel.py --windows-only  # wheel + Windows .zip

Optional: set ANYCUBIC_PROFILES_SRC to an OrcaSlicer `resources/profiles` folder to
re-export the Anycubic profile pack into ./profiles before building.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import pathlib
import re
import shutil
import sys
import tarfile
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent
PKG_NAME = "anycubic_orca_plugin"
DIST_NAME = "anycubic-orca-plugin"
VERSION = re.search(
    r'^__version__\s*=\s*"([^"]+)"',
    (ROOT / PKG_NAME / "__init__.py").read_text(encoding="utf-8"),
    re.M,
).group(1)
WHEEL_FILENAME = f"{PKG_NAME}-{VERSION}-py3-none-any.whl"
DIST_INFO = f"{PKG_NAME}-{VERSION}.dist-info"
SUMMARY = (
    "Native Anycubic printer support (LAN SSDP/MQTT, Dual-ACE Pro, Drying, Cloud API, "
    "Workbench UI, Kobra 4/X/S1/3 assets) for OrcaSlicer 2.5+"
)

LAN_PREFIXES = (
    "Anycubic Kobra 4",
    "Anycubic Kobra X",
    "Anycubic Kobra S1",
    "Anycubic Kobra 3",
)

RELEASE_FILES = (
    "Install-AnycubicPlugin.bat",
    "Uninstall-AnycubicPlugin.bat",
    "Install-AnycubicPlugin.ps1",
    "anycubic_oauth_bridge.vbs",
    "INSTALL.txt",
)

LINUX_RELEASE_FILES = (
    "install-linux.sh",
    "uninstall-linux.sh",
    "install_linux.py",
    "anycubic_oauth_bridge.py",
    "INSTALL-LINUX.txt",
)

LINUX_EXECUTABLE_FILES = frozenset({
    "install-linux.sh",
    "uninstall-linux.sh",
    "install_linux.py",
    "anycubic_oauth_bridge.py",
})


def sha256_record(data: bytes) -> str:
    digest = hashlib.sha256(data).digest()
    b64 = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return f"sha256={b64}"


def build_wheel() -> pathlib.Path:
    dist_dir = ROOT / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    whl_path = dist_dir / WHEEL_FILENAME

    pkg_dir = ROOT / PKG_NAME
    records = []

    metadata_text = (
        "Metadata-Version: 2.1\n"
        f"Name: {DIST_NAME}\n"
        f"Version: {VERSION}\n"
        f"Summary: {SUMMARY}\n"
        "Author: Anycubic OrcaSlicer Plugin\n"
        "License: AGPL-3.0-or-later\n"
        "Requires-Python: >=3.10\n"
    )
    wheel_text = (
        "Wheel-Version: 1.0\n"
        f"Generator: anycubic-orca-plugin-builder {VERSION}\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    )
    top_level_text = f"{PKG_NAME}\n"

    with zipfile.ZipFile(whl_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(pkg_dir.rglob("*")):
            if not path.is_file():
                continue
            if "__pycache__" in path.parts or path.suffix in (".pyc", ".pyo"):
                continue
            rel = path.relative_to(ROOT).as_posix()
            data = path.read_bytes()
            zf.writestr(rel, data)
            records.append(f"{rel},{sha256_record(data)},{len(data)}")

        for name, text in (
            (f"{DIST_INFO}/METADATA", metadata_text),
            (f"{DIST_INFO}/WHEEL", wheel_text),
            (f"{DIST_INFO}/top_level.txt", top_level_text),
        ):
            data = text.encode("utf-8")
            zf.writestr(name, data)
            records.append(f"{name},{sha256_record(data)},{len(data)}")

        record_rel = f"{DIST_INFO}/RECORD"
        records.append(f"{record_rel},,")
        zf.writestr(record_rel, ("\n".join(records) + "\n").encode("utf-8"))

    return whl_path


def export_stock_compatible_profiles() -> int:
    """Export Anycubic profiles configured for stock OrcaSlicer 2.5 (printer_agent='anycubic').

    Runs only when ANYCUBIC_PROFILES_SRC points to an OrcaSlicer `resources/profiles` folder.
    Returns the number of LAN machines bound to the agent, or -1 when skipped.
    """
    src = os.environ.get("ANYCUBIC_PROFILES_SRC", "").strip()
    if not src:
        return -1
    src_root = pathlib.Path(src)
    if not (src_root / "Anycubic.json").is_file():
        raise SystemExit(f"ANYCUBIC_PROFILES_SRC does not contain Anycubic.json: {src_root}")

    dst_root = ROOT / "profiles"
    if dst_root.exists():
        shutil.rmtree(dst_root)
    dst_root.mkdir(parents=True, exist_ok=True)

    shutil.copy2(src_root / "Anycubic.json", dst_root / "Anycubic.json")
    shutil.copytree(src_root / "Anycubic", dst_root / "Anycubic")

    updated = 0
    for f in sorted((dst_root / "Anycubic" / "machine").glob("*.json")):
        d = json.loads(f.read_text(encoding="utf-8"))
        if d.get("type") == "machine":
            name = d.get("name", "")
            # Stock OrcaSlicer 2.5 has no 'anycubic' PrintHostType enum value.
            if d.get("host_type") == "anycubic":
                d["host_type"] = "octoprint"
            if any(name.startswith(pref) for pref in LAN_PREFIXES):
                d["printer_agent"] = "anycubic"
                updated += 1
            f.write_text(json.dumps(d, indent=4, ensure_ascii=False) + "\n", encoding="utf-8")
    return updated


def check_installer_version() -> None:
    ps1 = (ROOT / "Install-AnycubicPlugin.ps1").read_text(encoding="utf-8")
    m = re.search(r'^\$PluginVersion\s*=\s*"([^"]+)"', ps1, re.M)
    if not m or m.group(1) != VERSION:
        found = m.group(1) if m else "?"
        raise SystemExit(
            f"Install-AnycubicPlugin.ps1 has $PluginVersion={found}, but the package version is {VERSION}."
        )
    linux_inst = (ROOT / "install_linux.py").read_text(encoding="utf-8")
    m_lin = re.search(r'^PLUGIN_VERSION\s*=\s*"([^"]+)"', linux_inst, re.M)
    if not m_lin or m_lin.group(1) != VERSION:
        found = m_lin.group(1) if m_lin else "?"
        raise SystemExit(
            f"install_linux.py has PLUGIN_VERSION={found}, but the package version is {VERSION}."
        )


def build_release_zip(whl: pathlib.Path) -> pathlib.Path:
    """Windows release archive: installers + wheel + profile pack under one top-level folder."""
    top = f"AnycubicOrcaPlugin-{VERSION}"
    zip_path = ROOT / "dist" / f"{top}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name in RELEASE_FILES:
            zf.write(ROOT / name, f"{top}/{name}")
        zf.write(whl, f"{top}/dist/{whl.name}")
        for path in sorted((ROOT / "profiles").rglob("*")):
            if path.is_file():
                zf.write(path, f"{top}/{path.relative_to(ROOT).as_posix()}")
    return zip_path


def build_linux_release_tarball(whl: pathlib.Path) -> pathlib.Path:
    """Linux release archive (.tar.gz): Linux installers + wheel + profile pack with executable modes."""
    top = f"AnycubicOrcaPlugin-{VERSION}-linux"
    tar_path = ROOT / "dist" / f"{top}.tar.gz"

    def _add_file(tf: tarfile.TarFile, src: pathlib.Path, arcname: str, executable: bool = False, force_lf: bool = False) -> None:
        data = src.read_bytes()
        if force_lf and b"\r\n" in data:
            data = data.replace(b"\r\n", b"\n")
        info = tf.gettarinfo(str(src), arcname=arcname)
        info.size = len(data)
        info.uid = 0
        info.gid = 0
        info.uname = ""
        info.gname = ""
        info.mode = 0o755 if executable else 0o644
        tf.addfile(info, io.BytesIO(data))

    with tarfile.open(tar_path, "w:gz") as tf:
        for name in LINUX_RELEASE_FILES:
            _add_file(tf, ROOT / name, f"{top}/{name}", executable=(name in LINUX_EXECUTABLE_FILES), force_lf=True)
        _add_file(tf, whl, f"{top}/dist/{whl.name}", executable=False)
        for path in sorted((ROOT / "profiles").rglob("*")):
            if path.is_file():
                _add_file(tf, path, f"{top}/{path.relative_to(ROOT).as_posix()}", executable=False)
    return tar_path


def main() -> None:
    args = set(sys.argv[1:])
    check_installer_version()
    n_prof = export_stock_compatible_profiles()
    if n_prof >= 0:
        print(f"Exported Anycubic profile pack ({n_prof} LAN machines bound to printer_agent='anycubic')")
    whl = build_wheel()
    print(f"Built wheel: {whl} ({whl.stat().st_size:,} bytes)")
    if "--wheel-only" in args:
        return
    if "--linux-only" not in args:
        z = build_release_zip(whl)
        print(f"Built Windows release: {z} ({z.stat().st_size:,} bytes)")
    if "--windows-only" not in args:
        t = build_linux_release_tarball(whl)
        print(f"Built Linux release: {t} ({t.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
