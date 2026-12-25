#!/usr/bin/env python3
"""Comprehensive verification suite for AnycubicOrcaPlugin (.whl, mock Orca 2.5 runtime, protocol, profiles)."""

from __future__ import annotations

import base64
import hashlib
import importlib
import json
import pathlib
import subprocess
import sys
import tempfile
import types
import unittest
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
WHEEL_PATH = ROOT / "dist" / "anycubic_orca_plugin-2.0.15-py3-none-any.whl"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from unittest import mock

from anycubic_orca_plugin.cloud import (
    AnycubicCloudClient,
    AnycubicCloudError,
    build_oauth_login_url,
    cloud_telemetry_to_orca_push_status,
    extract_cloud_file_id,
    extract_oauth_code,
    normalize_cloud_telemetry,
)
from anycubic_orca_plugin.cloud_login_script import AnycubicCloudLoginScript
from anycubic_orca_plugin.printer_agent import AnycubicPrinterAgent, build_anycubic_ams_mapping_from_params
from anycubic_orca_plugin.printer_assets import AnycubicPrinterAssets
from anycubic_orca_plugin.protocol import AnycubicLanSession, map_model_id_to_orca
from anycubic_orca_plugin.workbench_page import AnycubicWorkbenchPage


def _build_mock_orca_module():
    """Build a mock `orca` module matching PythonPluginBridge.cpp / PluginCapability bindings."""
    orca_mod = types.ModuleType("orca")
    captured = {"plugin_cls": None, "capabilities": [], "permissions": None, "operations": []}

    class _Base:
        pass

    class _CapBase:
        def __init__(self):
            self._cfg = "{}"

        def get_config(self):
            return self._cfg

        def save_config(self, s):
            json.loads(s)
            self._cfg = s
            return True

    def _plugin(cls):
        assert issubclass(cls, _Base), "@orca.plugin must decorate orca.base subclass"
        assert captured["plugin_cls"] is None, "only one @orca.plugin allowed"
        captured["plugin_cls"] = cls
        return cls

    def _register_capability(cls):
        assert issubclass(cls, _CapBase), "capability must derive from capability base"
        captured["capabilities"].append(cls)

    def _request_permissions(**kwargs):
        captured["permissions"] = kwargs

    def _register_operation(name, description, schema=None, handler=None, changes=True):
        assert callable(handler)
        captured["operations"].append({"name": name, "description": description, "schema": schema, "handler": handler, "changes": changes})

    orca_mod.base = _Base
    orca_mod.plugin = _plugin
    orca_mod.register_capability = _register_capability
    orca_mod.request_permissions = _request_permissions
    orca_mod.register_operation = _register_operation

    pa_mod = types.ModuleType("orca.printer_agent")
    pa_mod.FilamentSyncMode = type("FilamentSyncMode", (), {"None_": 0, "Subscription": 1, "Pull": 2})
    pa_mod.CameraStreamMode = type("CameraStreamMode", (), {"None_": 0, "HTTP": 1, "HTTPS": 2, "HTTP_SNAPSHOT": 3, "RTSP": 4})

    class _AgentInfo:
        def __init__(self, id="", name="", version="", description=""):
            self.id, self.name, self.version, self.description = id, name, version, description

    pa_mod.AgentInfo = _AgentInfo
    pa_mod.PrinterAgentBase = type("PrinterAgentBase", (_CapBase,), {})

    pages_mod = types.ModuleType("orca.pages")

    class _PagesBase(_CapBase):
        def __init__(self):
            super().__init__()
            self._posted = []

        def post_message(self, data):
            self._posted.append(data)

    pages_mod.PagesPluginCapabilityBase = _PagesBase

    rpa_mod = types.ModuleType("orca.resource_printer_asset")
    rpa_mod.ResourcePrinterAssetPluginCapabilityBase = type("ResourcePrinterAssetPluginCapabilityBase", (_CapBase,), {})

    script_mod = types.ModuleType("orca.script")
    script_mod.ScriptPluginCapabilityBase = type("ScriptPluginCapabilityBase", (_CapBase,), {})

    orca_mod.printer_agent = pa_mod
    orca_mod.pages = pages_mod
    orca_mod.resource_printer_asset = rpa_mod
    orca_mod.script = script_mod

    return orca_mod, pa_mod, pages_mod, rpa_mod, script_mod, captured


class TestWheelFormatMatchesPluginFsUtils(unittest.TestCase):
    def test_wheel_structure_and_sha256_records(self):
        self.assertTrue(WHEEL_PATH.is_file(), f"Wheel not found: {WHEEL_PATH}")
        with zipfile.ZipFile(WHEEL_PATH, "r") as zf:
            names = zf.namelist()
            dist_infos = sorted({n.split("/")[0] for n in names if ".dist-info/" in n})
            self.assertEqual(len(dist_infos), 1, "Wheel must have exactly one .dist-info directory")
            di = dist_infos[0]

            meta = zf.read(f"{di}/METADATA").decode("utf-8")
            self.assertIn("Name: anycubic-orca-plugin", meta)
            self.assertIn("Version: 2.0.15", meta)

            wheel = zf.read(f"{di}/WHEEL").decode("utf-8")
            self.assertIn("Wheel-Version: 1.0", wheel)
            self.assertIn("Tag: py3-none-any", wheel)

            top_level = zf.read(f"{di}/top_level.txt").decode("utf-8").strip()
            self.assertEqual(top_level, "anycubic_orca_plugin")

            record_lines = [ln for ln in zf.read(f"{di}/RECORD").decode("utf-8").splitlines() if ln.strip()]
            self.assertGreater(len(record_lines), 10)
            for ln in record_lines:
                rel, digest, size = ln.split(",")
                if rel.endswith("/RECORD"):
                    continue
                data = zf.read(rel)
                self.assertEqual(int(size), len(data))
                expected = "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
                self.assertEqual(digest, expected)


class TestMockOrcaPluginLifecycle(unittest.TestCase):
    def test_load_extracted_wheel_into_mock_orca_runtime(self):
        orca_mod, pa_mod, pages_mod, rpa_mod, script_mod, captured = _build_mock_orca_module()
        with tempfile.TemporaryDirectory() as td:
            with zipfile.ZipFile(WHEEL_PATH, "r") as zf:
                zf.extractall(td)

            saved_modules = {k: sys.modules[k] for k in list(sys.modules) if k == "orca" or k.startswith("orca.") or k.startswith("anycubic_orca_plugin")}
            for k in list(saved_modules):
                sys.modules.pop(k, None)

            sys.modules["orca"] = orca_mod
            sys.modules["orca.printer_agent"] = pa_mod
            sys.modules["orca.pages"] = pages_mod
            sys.modules["orca.resource_printer_asset"] = rpa_mod
            sys.modules["orca.script"] = script_mod
            sys.path.insert(0, td)
            try:
                mod = importlib.import_module("anycubic_orca_plugin")
                self.assertIsNotNone(captured["plugin_cls"])
                pkg_instance = captured["plugin_cls"]()
                pkg_instance.register_capabilities()

                self.assertEqual(len(captured["capabilities"]), 4)
                self.assertTrue(captured["permissions"]["threading"])
                self.assertIn("239.255.255.250:1900", captured["permissions"]["network_socket"])
                self.assertIn("https://uc.makeronline.com", captured["permissions"]["network"])
                self.assertEqual({op["name"] for op in captured["operations"]}, {"discover_printers", "get_status", "set_ace_drying"})

                # Instantiate all 4 capabilities just like PluginLoader does
                instances = [cls() for cls in captured["capabilities"]]
                for inst in instances:
                    name = inst.get_name()
                    self.assertTrue(name and ";" not in name)

                agent, page, login_script, assets = instances
                agent._snapshot_server.preferred_port = 0
                agent.on_load()
                page.on_load()
                self.assertEqual(agent.get_agent_info().id, "anycubic")
                self.assertEqual(login_script.get_name(), "Anycubic Cloud Login")
                ui_html = page.get_ui()
                if "/workbench.html" in ui_html:
                    import re as _re, urllib.request as _urlreq
                    m_wb = _re.search(r"http://127\.0\.0\.1:\d+/workbench\.html", ui_html)
                    self.assertIsNotNone(m_wb)
                    with _urlreq.urlopen(m_wb.group(0), timeout=3.0) as _r:
                        ui_html = _r.read().decode("utf-8")
                self.assertIn("window.orca.postMessage", ui_html)
                self.assertIn("html.ac-wb", ui_html)
                self.assertIn("camStage" if False else "cam-stage", ui_html)
                asset_dir = pathlib.Path(assets.get_asset_dir())
                self.assertTrue(asset_dir.is_dir())
                files = [p for p in asset_dir.iterdir() if p.is_file()]
                self.assertGreaterEqual(len(files), 10)
                self.assertLessEqual(len(files), 16)
                for f in files:
                    self.assertIn(f.suffix.lower(), (".stl", ".svg", ".png"))

                page.on_unload()
                agent.on_unload()
            finally:
                sys.path.remove(td)
                for k in list(sys.modules):
                    if k == "orca" or k.startswith("orca.") or k.startswith("anycubic_orca_plugin"):
                        sys.modules.pop(k, None)
                sys.modules.update(saved_modules)

    def test_load_extracted_wheel_into_orca_253_runtime_without_printer_asset_or_operations(self):
        orca_mod, pa_mod, pages_mod, _rpa_mod, script_mod, captured = _build_mock_orca_module()
        delattr(orca_mod, "resource_printer_asset")
        delattr(orca_mod, "register_operation")
        with tempfile.TemporaryDirectory() as td:
            with zipfile.ZipFile(WHEEL_PATH, "r") as zf:
                zf.extractall(td)

            saved_modules = {k: sys.modules[k] for k in list(sys.modules) if k == "orca" or k.startswith("orca.") or k.startswith("anycubic_orca_plugin")}
            for k in list(saved_modules):
                sys.modules.pop(k, None)

            sys.modules["orca"] = orca_mod
            sys.modules["orca.printer_agent"] = pa_mod
            sys.modules["orca.pages"] = pages_mod
            sys.modules["orca.script"] = script_mod
            sys.path.insert(0, td)
            try:
                importlib.import_module("anycubic_orca_plugin")
                self.assertIsNotNone(captured["plugin_cls"])
                pkg_instance = captured["plugin_cls"]()
                pkg_instance.register_capabilities()

                self.assertEqual(len(captured["capabilities"]), 3)
                self.assertEqual(len(captured["operations"]), 0)
                instances = [cls() for cls in captured["capabilities"]]
                self.assertEqual([i.get_name() for i in instances], ["Anycubic Printer Agent", "Anycubic Workbench", "Anycubic Cloud Login"])
                instances[0].on_load()
                instances[1].on_load()
                instances[1].on_unload()
                instances[0].on_unload()
            finally:
                sys.path.remove(td)
                for k in list(sys.modules):
                    if k == "orca" or k.startswith("orca.") or k.startswith("anycubic_orca_plugin"):
                        sys.modules.pop(k, None)
                sys.modules.update(saved_modules)


class TestProtocolAndAgentLogic(unittest.TestCase):
    def test_dual_ace_push_status_translation(self):
        session = AnycubicLanSession("192.168.1.50")
        session.apply_mqtt_report("info", {
            "code": 200,
            "data": {
                "temp": {"curr_nozzle_temp": 215.5, "target_nozzle_temp": 220, "curr_hotbed_temp": 60.0, "target_hotbed_temp": 60},
                "project": {"state": "printing", "progress": 42, "filename": "benchy.gcode", "curr_layer": 55, "total_layers": 130, "remain_time": 1200, "print_speed_mode": 3},
                "urls": {"rtspUrl": "http://192.168.1.50:18088/flv?t=secret", "fileUploadurl": "http://192.168.1.50:18910/gcode_upload?s=secret"},
            },
        })
        session.apply_mqtt_report("multiColorBox", {
            "code": 200,
            "data": {
                "max_box_num": 2,
                "multi_color_box": [
                    {
                        "id": 0,
                        "loaded_slot": 0,
                        "drying_status": {"status": 1, "target_temp": 45, "duration": 240, "remain_time": 200},
                        "slots": [{"index": i, "type": "PLA", "color": [255, 0, 0], "status": 6} for i in range(4)],
                    },
                    {
                        "id": 1,
                        "loaded_slot": -1,
                        "slots": [{"index": i, "type": "PETG", "color": [0, 255, 0], "status": 6} for i in range(4)],
                    },
                ],
            },
        })
        self.assertNotIn("upload_url", session.public_telemetry())
        self.assertEqual(len(session.public_telemetry()["filaments"]), 8)

        push = session.to_orca_push_status()["print"]
        self.assertEqual(push["gcode_state"], "RUNNING")
        self.assertEqual(push["mc_percent"], 42)
        self.assertEqual(push["nozzle_temper"], 215.5)
        self.assertEqual(push["spd_lvl"], 3)
        self.assertEqual(len(push["ams"]["ams"]), 2)
        self.assertEqual(len(push["ams"]["ams"][0]["tray"]), 4)
        self.assertEqual(len(push["ams"]["ams"][1]["tray"]), 4)

    def test_model_mapping_and_ams_params(self):
        self.assertEqual(map_model_id_to_orca("20028"), "anycubic-anycubic-kobra-4")
        self.assertEqual(map_model_id_to_orca("20029"), "anycubic-anycubic-kobra-s1-max")
        self.assertEqual(map_model_id_to_orca("20032"), "anycubic-anycubic-kobra-3-max-v2")
        self.assertEqual(map_model_id_to_orca("", "Anycubic Kobra S1 Max"), "anycubic-anycubic-kobra-s1-max")
        self.assertEqual(map_model_id_to_orca("", "Anycubic Kobra S1"), "anycubic-anycubic-kobra-s1")
        self.assertEqual(map_model_id_to_orca("20030"), "anycubic-anycubic-kobra-x")

        params = types.SimpleNamespace(
            ams_mapping_info=json.dumps([
                {"ams": 2, "sourceColor": "#ff0000", "targetColor": "#ff0000", "filamentType": "PLA"},
                {"ams": 5, "sourceColor": "#00ff00", "targetColor": "#00ff00", "filamentType": "PETG"},
            ]),
            ams_mapping="",
        )
        mapped = build_anycubic_ams_mapping_from_params(params, None)
        self.assertEqual(len(mapped), 2)
        self.assertEqual(mapped[0]["ams_index"], 2)
        self.assertEqual(mapped[1]["ams_index"], 5)

    @staticmethod
    def _run_installer(*args):
        ps1 = ROOT / "Install-AnycubicPlugin.ps1"
        return subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1), "-Force", *args],
            capture_output=True, text=True, check=False,
        )

    @unittest.skipUnless(sys.platform == "win32", "PowerShell installer")
    def test_powershell_installer_and_uninstaller_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            fake_orca = pathlib.Path(td) / "OrcaSlicer"
            (fake_orca / "system" / "Anycubic").mkdir(parents=True)
            orig_json = fake_orca / "system" / "Anycubic.json"
            orig_json.write_text('{"version":"old"}', encoding="utf-8")
            orig_marker = fake_orca / "system" / "Anycubic" / "original.txt"
            orig_marker.write_text("stock", encoding="utf-8")
            conf = fake_orca / "OrcaSlicer.conf"
            orig_conf = '{\n    "app": {\n        "use_printer_agents": false,\n        "last_print_action": "export_gcode"\n    }\n}\n'
            conf.write_text(orig_conf, encoding="utf-8")
            # Leftover of an older plugin version must be replaced, not duplicated
            old_dir = fake_orca / "orca_plugins" / "anycubic_orca_plugin-2.0.7-py3-none-any.whl"
            old_dir.mkdir(parents=True)
            (old_dir / ".install_state.json").write_text(json.dumps({"permissions": {"threading": True}}), encoding="utf-8")

            # Install twice: the second run must not overwrite the first backup
            for _ in range(2):
                r1 = self._run_installer("-OrcaDataDir", str(fake_orca))
                self.assertEqual(r1.returncode, 0, f"Install failed: {r1.stdout}\n{r1.stderr}")

            plug_dir = fake_orca / "orca_plugins" / WHEEL_PATH.name
            self.assertTrue((plug_dir / WHEEL_PATH.name).is_file())
            self.assertFalse(old_dir.exists())
            state = json.loads((plug_dir / ".install_state.json").read_text(encoding="utf-8"))
            self.assertTrue(state["enabled"])
            self.assertEqual(state["plugin_name"], "anycubic-orca-plugin")
            self.assertTrue(state["permissions"]["threading"])
            self.assertIn('"use_printer_agents": true', conf.read_text(encoding="utf-8"))

            # Verify Kobra 4 profile uses printer_agent='anycubic' and stock-safe host_type
            k4 = json.loads((fake_orca / "system" / "Anycubic" / "machine" / "Anycubic Kobra 4 0.4 nozzle.json").read_text(encoding="utf-8"))
            self.assertEqual(k4["printer_agent"], "anycubic")
            self.assertEqual(k4["host_type"], "octoprint")
            self.assertFalse(orig_marker.exists())

            # Uninstall and verify cleanup + backup restore
            r2 = self._run_installer("-Uninstall", "-OrcaDataDir", str(fake_orca))
            self.assertEqual(r2.returncode, 0, f"Uninstall failed: {r2.stdout}\n{r2.stderr}")
            self.assertFalse(plug_dir.exists())
            self.assertEqual(orig_json.read_text(encoding="utf-8"), '{"version":"old"}')
            self.assertEqual(orig_marker.read_text(encoding="utf-8"), "stock")
            self.assertFalse((fake_orca / "system" / "Anycubic" / "machine").exists())
            self.assertEqual(conf.read_text(encoding="utf-8"), orig_conf)
            self.assertFalse((fake_orca / "anycubic_plugin_backup").exists())

    @unittest.skipUnless(sys.platform == "win32", "PowerShell installer")
    def test_installer_can_reset_settings(self):
        def saved(version):
            return {"plugin_key": f"anycubic_orca_plugin-{version}-py3-none-any", "plugin_version": version,
                    "capability": "Agent", "cap_config": {"cloud_token": "t"}}

        other = {"plugin_key": "some_other_plugin-1.0", "cap_config": {}}
        current = WHEEL_PATH.name.split("-")[1]
        with tempfile.TemporaryDirectory() as td:
            pkg = pathlib.Path(td) / "pkg"
            (pkg / "dist").mkdir(parents=True)
            for rel in (f"dist/{WHEEL_PATH.name}", "anycubic_oauth_bridge.vbs"):
                (pkg / rel).write_bytes((ROOT / rel).read_bytes())
            script = (ROOT / "Install-AnycubicPlugin.ps1").read_text(encoding="utf-8")
            line = '$ResetSettingsOlderThan = ""'
            self.assertEqual(script.count(line), 1)
            cases = [  # (limit set in the release, extra arguments, version that saved the settings, settings kept)
                ("2.0.10", [], "2.0.9", False),
                ("2.0.10", [], "2.0.10", True),
                ("2.0.10", [], "2.0.11", True),
                ("", ["-ResetSettings"], "2.0.11", False),
                ("", ["-ResetSettings"], current, False),
            ]
            for i, (limit, extra, version, kept) in enumerate(cases):
                with self.subTest(limit=limit, extra=extra, version=version):
                    ps1 = pkg / "install.ps1"
                    ps1.write_text(script.replace(line, f'$ResetSettingsOlderThan = "{limit}"'), encoding="utf-8")
                    cfg = pathlib.Path(td) / f"orca{i}" / "orca_plugins" / "config.json"
                    cfg.parent.mkdir(parents=True)
                    cfg.write_text(json.dumps({"config": [saved(version), other]}), encoding="utf-8")
                    res = subprocess.run(
                        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1), "-Force",
                         "-SkipProfiles", "-OrcaDataDir", str(cfg.parent.parent), *extra],
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                    after = json.loads(cfg.read_text(encoding="utf-8"))["config"]
                    self.assertIn(other, after)
                    self.assertEqual(len(after), 2 if kept else 1)

    def test_settings_of_another_version_are_safe_to_load(self):
        for saved, signed_in in (
            ({"cloud_token": "t"}, True),  # options added later are missing
            ({"cloud_token": "t", "removed_option": [1], "cloud_printer_id": "x", "cloud_region": None}, True),
            ([1], False),
            (None, False),
        ):
            agent = AnycubicPrinterAgent()
            with self.subTest(saved=saved), mock.patch.object(agent, "get_config", return_value=json.dumps(saved)):
                agent._load_cloud_from_config()
                self.assertEqual(agent.get_cloud_state()["configured"], signed_in)
                self.assertEqual(agent.get_cloud_state()["region"], "en")
                self.assertEqual(agent.get_print_defaults(), {"vibration_compensation": False, "ai_detect": False})

    @unittest.skipUnless(sys.platform == "win32", "PowerShell installer")
    def test_update_keeps_cloud_sign_in(self):
        new_key = WHEEL_PATH.name[: -len(".whl")]

        def entry(version, token, prefix="anycubic_orca_plugin-"):
            return {"plugin_key": f"{prefix}{version}-py3-none-any", "plugin_version": version, "capability": "Agent",
                    "capability_type": "printer-connection", "cap_config": {"cloud_token": token, "name": "Ż <S1> & 'x'", "list": []}}

        other = entry("1.0", "other", prefix="some_other_plugin-")
        cases = [  # (installed version, stored entries, token expected afterwards)
            ("2.0.9", [entry("2.0.10", "newer"), other, entry("2.0.9", "installed")], "installed"),
            (None, [entry("2.0.8", "old"), entry("2.0.10", "newest"), other, entry("2.0.9", "mid")], "newest"),
            (new_key.split("-")[1], [entry(new_key.split("-")[1], "same"), other], "same"),
        ]
        for installed, entries, expected in cases:
            with self.subTest(installed=installed), tempfile.TemporaryDirectory() as td:
                root = pathlib.Path(td) / "OrcaSlicer"
                plugins = root / "orca_plugins"
                plugins.mkdir(parents=True)
                if installed:
                    (plugins / f"anycubic_orca_plugin-{installed}-py3-none-any.whl").mkdir()
                cfg = plugins / "config.json"
                cfg.write_text(json.dumps({"config": entries}, ensure_ascii=False), encoding="utf-8")
                res = self._run_installer("-OrcaDataDir", str(root), "-SkipProfiles")
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                after = json.loads(cfg.read_text(encoding="utf-8"))["config"]
                source = next(e for e in entries if e["cap_config"]["cloud_token"] == expected)
                want = {**source, "plugin_key": new_key}
                self.assertEqual(len(after), 2)
                self.assertIn(other, after)
                self.assertIn(want, after)

    @unittest.skipUnless(sys.platform == "win32", "Windows registry")
    def test_installer_registry_backup_restore_is_idempotent(self):
        import winreg

        test_root = r"Software\AnycubicOrcaPluginTest"
        reg_root = "HKEY_CURRENT_USER\\" + test_root
        classes = test_root + r"\Classes"

        def read_cmd(scheme):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, classes + "\\" + scheme + r"\shell\open\command") as k:
                    return winreg.QueryValueEx(k, "")[0]
            except FileNotFoundError:
                return None

        def delete_tree(path):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as k:
                    while True:
                        try:
                            sub = winreg.EnumKey(k, 0)
                        except OSError:
                            break
                        delete_tree(path + "\\" + sub)
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
            except FileNotFoundError:
                pass

        delete_tree(test_root)
        try:
            # acnext has a pre-existing handler; acnextcn does not exist at all
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, classes + r"\acnext") as k:
                winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "URL:Original")
                winreg.SetValueEx(k, "EditFlags", 0, winreg.REG_DWORD, 2)
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, classes + r"\acnext\shell\open\command") as k:
                winreg.SetValueEx(k, "", 0, winreg.REG_SZ, '"C:\\Original\\App.exe" "%1"')

            with tempfile.TemporaryDirectory() as td:
                fake_orca = pathlib.Path(td) / "OrcaSlicer"
                plugins = fake_orca / "orca_plugins"
                plugins.mkdir(parents=True)
                (plugins / "config.json").write_text(json.dumps({"config": [
                    {"plugin_key": "anycubic_orca_plugin-2.0.7-py3-none-any", "capability": "Anycubic Printer Agent",
                     "cap_config": {"cloud_token": "secret"}},
                    {"plugin_key": "other_plugin-1.0", "capability": "Other", "cap_config": {"a": [1]}},
                ]}), encoding="utf-8")

                for _ in range(3):
                    r = self._run_installer("-OrcaDataDir", str(fake_orca), "-SkipProfiles", "-RegistryRoot", reg_root)
                    self.assertEqual(r.returncode, 0, f"Install failed: {r.stdout}\n{r.stderr}")
                    for scheme in ("acnext", "acnextcn"):
                        self.assertIn("anycubic_oauth_bridge.vbs", read_cmd(scheme) or "")

                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, test_root + r"\AnycubicOrcaPlugin") as k:
                    self.assertEqual(winreg.QueryValueEx(k, "PrevHandler_acnext")[0], '"C:\\Original\\App.exe" "%1"')
                    self.assertEqual(winreg.QueryValueEx(k, "State_acnextcn")[0], "absent")

                r = self._run_installer("-Uninstall", "-OrcaDataDir", str(fake_orca), "-SkipProfiles", "-RegistryRoot", reg_root)
                self.assertEqual(r.returncode, 0, f"Uninstall failed: {r.stdout}\n{r.stderr}")

                self.assertEqual(read_cmd("acnext"), '"C:\\Original\\App.exe" "%1"')
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, classes + r"\acnext") as k:
                    self.assertEqual(winreg.QueryValueEx(k, "")[0], "URL:Original")
                    self.assertEqual(winreg.QueryValueEx(k, "EditFlags")[0], 2)
                with self.assertRaises(FileNotFoundError):
                    winreg.OpenKey(winreg.HKEY_CURRENT_USER, classes + r"\acnextcn")
                with self.assertRaises(FileNotFoundError):
                    winreg.OpenKey(winreg.HKEY_CURRENT_USER, test_root + r"\AnycubicOrcaPlugin")

                cfg = json.loads((plugins / "config.json").read_text(encoding="utf-8-sig"))
                keys = [e["plugin_key"] for e in cfg["config"]]
                self.assertEqual(keys, ["other_plugin-1.0"])

                # Second uninstall is a harmless no-op
                r = self._run_installer("-Uninstall", "-OrcaDataDir", str(fake_orca), "-SkipProfiles", "-RegistryRoot", reg_root)
                self.assertEqual(r.returncode, 0, f"Uninstall #2 failed: {r.stdout}\n{r.stderr}")
                self.assertEqual(read_cmd("acnext"), '"C:\\Original\\App.exe" "%1"')
        finally:
            delete_tree(test_root)

    def test_no_manual_token_entry_in_ui(self):
        from anycubic_orca_plugin import cloud_login_script, workbench_page
        for html in (cloud_login_script.LOGIN_DIALOG_HTML, workbench_page.WORKBENCH_HTML):
            for needle in ("tokenInput", "cloudToken", "save_token", "cloud_configure",
                           "codeInput", "cloudOauthCode", "oauth_exchange", "Paste acnext://"):
                self.assertNotIn(needle, html)


class _FakeHttpResponse:
    def __init__(self, body: bytes, status: int = 200):
        self._body = body
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class TestCloudUploadAndWorkbenchFlow(unittest.TestCase):
    def test_cloud_upload_and_print_bytes(self):
        self.assertEqual(extract_cloud_file_id({"id": 991}), 991)
        self.assertEqual(extract_cloud_file_id({"data": {"file_id": "abc"}}), "abc")

        calls = []

        def fake_urlopen(req, timeout=15.0):
            url = req.full_url
            method = req.get_method()
            body = req.data
            calls.append((method, url, body))
            if url.endswith("/v2/cloud_storage/lockStorageSpace"):
                return _FakeHttpResponse(json.dumps({
                    "code": 1,
                    "data": {"id": 55, "preSignUrl": "https://workbentch.s3.us-east-2.amazonaws.com/tmp/test.gcode"},
                }).encode("utf-8"))
            if "workbentch.s3.us-east-2.amazonaws.com" in url:
                self.assertEqual(method, "PUT")
                return _FakeHttpResponse(b"", status=200)
            if url.endswith("/v2/profile/newUploadFile"):
                return _FakeHttpResponse(json.dumps({"code": 1, "data": {"id": 7788}}).encode("utf-8"))
            if url.endswith("/v3/printer/sendFile"):
                payload = json.loads(body.decode("utf-8"))
                self.assertEqual(payload["printer_ids"], [12345])
                self.assertEqual(payload["is_start_print"], 1)
                self.assertEqual(payload["data"]["file_id"], 7788)
                self.assertEqual(payload["data"]["task_settings"]["auto_leveling"], 1)
                self.assertEqual(payload["data"]["task_settings"]["camera_timelapse"], 1)
                return _FakeHttpResponse(json.dumps({"code": 1, "data": {"task_id": 42}}).encode("utf-8"))
            raise AssertionError(f"Unexpected URL: {url}")

        client = AnycubicCloudClient(token="tok-123", region="en")
        progress_events = []
        with mock.patch("anycubic_orca_plugin.cloud.http_open", side_effect=fake_urlopen):
            res = client.upload_and_print_bytes(
                printer_id=12345,
                filename="benchy.gcode",
                content=b";G28\nG1 X10\n",
                task_settings={"auto_leveling": True, "timelapse": True},
                progress_cb=lambda pct, msg: progress_events.append((pct, msg)),
            )

        self.assertEqual(res["uploaded"]["file_id"], 7788)
        self.assertEqual(res["print_result"], {"task_id": 42})
        self.assertEqual(len(calls), 4)
        self.assertEqual(progress_events[-1][0], 100)

    def test_workbench_chunked_cloud_upload_and_selection(self):
        agent = AnycubicPrinterAgent()
        agent.on_load()
        page = AnycubicWorkbenchPage()
        page.on_load()
        try:
            agent.configure_cloud("my-secret-token", "en")
            page.on_message({"action": "cloud_select_printer", "printer_id": 4321, "printer_name": "Kobra 4 Cloud"})

            state = agent.get_cloud_state()
            self.assertTrue(state["configured"])
            self.assertEqual(state["printer_id"], 4321)
            self.assertEqual(state["printer_name"], "Kobra 4 Cloud")

            # Verify config persistence across reload
            saved_cfg = json.loads(agent.get_config())
            self.assertEqual(saved_cfg["cloud_printer_id"], 4321)

            raw_bytes = b";Anycubic Kobra 4 test gcode\n" * 20
            c0 = raw_bytes[:100]
            c1 = raw_bytes[100:]
            done_event = []

            def fake_upload_and_print(**kwargs):
                done_event.append(kwargs)
                if kwargs.get("progress_cb"):
                    kwargs["progress_cb"](50, "Uploading...")
                return {"uploaded": {"file_id": 9001}, "print_result": {"ok": True}}

            client = agent.get_cloud_client()
            with mock.patch.object(client, "upload_and_print_bytes", side_effect=fake_upload_and_print):
                page.on_message({"action": "cloud_upload_begin", "upload_id": "u1", "filename": "cube.gcode", "size": len(raw_bytes), "total_chunks": 2})
                page.on_message({"action": "cloud_upload_chunk", "upload_id": "u1", "index": 0, "b64": base64.b64encode(c0).decode("ascii")})
                page.on_message({"action": "cloud_upload_chunk", "upload_id": "u1", "index": 1, "b64": base64.b64encode(c1).decode("ascii")})
                page.on_message({
                    "action": "cloud_upload_finish",
                    "upload_id": "u1",
                    "printer_id": 4321,
                    "start_after": True,
                    "task_settings": {"auto_leveling": True, "flow_calibration": True},
                })
                # Wait briefly for background thread to post completion message
                import time
                deadline = time.time() + 3.0
                while time.time() < deadline:
                    if any(isinstance(m, dict) and m.get("type") == "cloud_upload_progress" and m.get("done") for m in page._posted):
                        break
                    time.sleep(0.02)

            self.assertEqual(len(done_event), 1)
            self.assertEqual(done_event[0]["printer_id"], 4321)
            self.assertEqual(done_event[0]["filename"], "cube.gcode")
            self.assertEqual(done_event[0]["content"], raw_bytes)
            final_msgs = [m for m in page._posted if isinstance(m, dict) and m.get("type") == "cloud_upload_progress" and m.get("done")]
            self.assertEqual(len(final_msgs), 1)
            self.assertEqual(final_msgs[0]["pct"], 100)
            self.assertNotIn("error", final_msgs[0])
        finally:
            page.on_unload()
            agent.on_unload()

    def test_oauth_exchange_camera_video_topic_and_login_script(self):
        url_en = build_oauth_login_url("en", state="abc")
        self.assertIn("https://uc.makeronline.com/login/oauth/authorize", url_en)
        self.assertIn("redirect_uri=acnext://login", url_en)
        self.assertEqual(extract_oauth_code("acnext://login?code=CODE_987&state=abc"), "CODE_987")
        self.assertEqual(extract_oauth_code("acnext://login?code=CODE_987/"), "CODE_987")
        self.assertEqual(extract_oauth_code("CODE_RAW"), "CODE_RAW")

        def fake_urlopen(req, timeout=15.0):
            self.assertTrue(req.get_header("Xx-signature"))
            self.assertEqual(req.get_header("Xx-is-cn"), "0")
            self.assertEqual(req.get_header("Xx-version"), "V3.0.0")
            if "/v3/public/getoauthToken" in req.full_url:
                self.assertIn("code=CODE_987", req.full_url)
                return _FakeHttpResponse(json.dumps({"code": 1, "data": {"access_token": "AT_555"}}).encode("utf-8"))
            if req.full_url.endswith("/v3/public/loginWithAccessToken"):
                payload = json.loads(req.data.decode("utf-8"))
                self.assertEqual(payload["access_token"], "AT_555")
                return _FakeHttpResponse(json.dumps({
                    "code": 1,
                    "data": {"token": "XX_TOKEN_FINAL", "user": {"user_nickname": "KobraMaker"}},
                }).encode("utf-8"))
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        agent = AnycubicPrinterAgent()
        agent.on_load()
        page = AnycubicWorkbenchPage()
        page.on_load()
        try:
            with mock.patch("anycubic_orca_plugin.cloud.http_open", side_effect=fake_urlopen):
                state = agent.login_cloud_oauth("acnext://login?code=CODE_987&state=abc", region="en")
            self.assertTrue(state["configured"])
            self.assertEqual(state["user_name"], "KobraMaker")
            self.assertEqual(agent.get_cloud_client().token, "XX_TOKEN_FINAL")

            # Custom camera URL persistence & video MQTT topic parsing
            page.on_message({"action": "set_camera_url", "url": "http://192.168.1.50:8080/?action=stream"})
            self.assertEqual(agent.get_camera_url(), "http://192.168.1.50:8080/?action=stream")

            session = AnycubicLanSession("192.168.1.50")
            session.apply_mqtt_report("video", {"code": 200, "action": "startCapture", "data": {"mjpegUrl": "http://192.168.1.50:8080/stream"}})
            self.assertEqual(session.public_telemetry()["camera_url"], "http://192.168.1.50:8080/stream")
            self.assertTrue(session.public_telemetry()["camera_active"])

            # Script capability standalone fallback
            script = AnycubicCloudLoginScript()
            self.assertEqual(script.get_name(), "Anycubic Cloud Login")
            res = script.execute()
            self.assertTrue(res["ok"])
        finally:
            page.on_unload()
            agent.on_unload()

    def test_browser_oauth_loopback_callback_capture_and_csrf_check(self):
        import time
        import urllib.error
        import urllib.parse
        import urllib.request

        agent = AnycubicPrinterAgent()
        agent.on_load()
        events = []

        real_urlopen = urllib.request.urlopen

        def fake_cloud_urlopen(req, timeout=15.0):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "127.0.0.1" in url:
                return real_urlopen(req, timeout=timeout)
            if "/v3/public/getoauthToken" in url:
                self.assertTrue(req.get_header("Xx-signature"))
                self.assertIn("code=AUTO_CODE_777", url)
                return _FakeHttpResponse(json.dumps({"code": 1, "data": {"access_token": "AT_AUTO"}}).encode("utf-8"))
            if url.endswith("/v3/public/loginWithAccessToken"):
                payload = json.loads(req.data.decode("utf-8"))
                self.assertEqual(payload["access_token"], "AT_DIRECT_777")
                return _FakeHttpResponse(json.dumps({
                    "code": 1,
                    "data": {"token": "XX_AUTO_TOKEN", "user": {"user_nickname": "AutoUser"}},
                }).encode("utf-8"))
            if url.endswith("/work/printer/getPrinters"):
                return _FakeHttpResponse(json.dumps({"code": 1, "data": [{"id": 77, "name": "Kobra 4", "online": True}]}).encode("utf-8"))
            raise AssertionError(f"Unexpected URL: {url}")

        try:
            with mock.patch("anycubic_orca_plugin.cloud.http_open", side_effect=fake_cloud_urlopen):
                started = agent.start_browser_oauth_login(
                    region="en",
                    on_status=lambda ev: events.append(ev),
                    open_browser=False,
                    port=0,
                )
                port = started["port"]
                state = urllib.parse.parse_qs(urllib.parse.urlparse(started["url"]).query)["state"][0]

                # Wrong state must be rejected with HTTP 400
                bad_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/callback",
                    data=b"acnext://login?code=AUTO_CODE_777&state=WRONG",
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    real_urlopen(bad_req, timeout=3.0)
                self.assertEqual(ctx.exception.code, 400)

                # Valid acnext://#access_token=... callback must return 200 and complete login directly (no getoauthToken)
                ok_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/callback",
                    data=f"acnext://login#access_token=AT_DIRECT_777&token_type=Bearer&state={state}".encode("utf-8"),
                    method="POST",
                )
                with real_urlopen(ok_req, timeout=3.0) as resp:
                    self.assertEqual(resp.status, 200)

                deadline = time.time() + 3.0
                while time.time() < deadline:
                    if any(ev.get("type") == "cloud_printers" for ev in events):  # the last step of the sign-in
                        break
                    time.sleep(0.02)

            self.assertEqual(agent.get_cloud_state()["user_name"], "AutoUser")
            self.assertEqual(agent.get_cloud_client().token, "XX_AUTO_TOKEN")
            self.assertTrue(any(ev.get("type") == "cloud_printers" for ev in events))
        finally:
            agent.on_unload()

    def test_cloud_telemetry_populates_workbench_and_orca_device_tab(self):
        detail = {
            "printer_id": 100001,
            "info": {
                "id": 100001,
                "name": "Kobra S1 Lab",
                "model": "Anycubic Kobra S1",
                "machine_type": 20025,
                "version": {"firmware_version": "2.7.2.7", "need_update": 0},
                "nozzle_diameter": 0.4,
                "device_status": 1,
                "is_printing": 2,
                "parameter": {
                    "curr_nozzle_temp": 212.5,
                    "target_nozzle_temp": 215,
                    "curr_hotbed_temp": 60.0,
                    "target_hotbed_temp": 60,
                    "fan_speed_pct": 80,
                },
                "project": {
                    "filename": "benchy_s1.gcode.3mf",
                    "progress": 64,
                    "curr_layer": 88,
                    "total_layers": 140,
                    "remain_time": 900,
                    "print_status": "printing",
                },
            },
            "multi_color_box": [
                {
                    "id": 0,
                    "loaded_slot": 1,
                    "drying_status": {"status": 1, "target_temp": 45, "duration": 240, "remain_time": 120},
                    "slots": [
                        {"index": 0, "type": "PLA", "color": [255, 0, 0], "status": 6},
                        {"index": 1, "type": "PETG", "color": [0, 128, 255], "status": 6},
                    ],
                }
            ],
            "external_shelves": {
                "brand_name": "Anycubic",
                "color": "#ffffff",
                "loaded": 1,
                "material_name": "PLA",
                "type": "PLA",
            },
        }
        snap = normalize_cloud_telemetry(100001, detail)
        self.assertTrue(snap["connected"])
        self.assertEqual(snap["connection_mode"], "cloud")
        self.assertEqual(snap["state"], "printing")
        self.assertEqual(snap["progress"], 64)
        self.assertEqual(snap["nozzle_temp"], 212.5)
        self.assertEqual(len(snap["filaments"]), 3)  # 2 ACE + 1 external

        push = cloud_telemetry_to_orca_push_status(snap)["print"]
        self.assertEqual(push["gcode_state"], "RUNNING")
        self.assertEqual(push["msg"], 0)
        self.assertTrue(push["sdcard"])
        self.assertEqual((push["home_flag"] >> 8) & 0x3, 1)
        self.assertEqual((push["home_flag"] >> 15) & 0x1, 1)
        self.assertEqual((push["home_flag"] >> 16) & 0x1, 1)
        self.assertEqual(push["nozzle_diameter"], "0.4")
        self.assertTrue(push["support_flow_calibration"])
        self.assertTrue(push["support_timelapse"])
        self.assertEqual(push["mc_percent"], 64)
        self.assertEqual(push["ams"]["ams_exist_bits"], "1")
        self.assertEqual(push["ams"]["tray_exist_bits"], "3")
        self.assertEqual(push["ams"]["tray_read_done_bits"], "3")
        self.assertEqual(len(push["ams"]["ams"][0]["tray"]), 2)
        self.assertEqual(push["ams"]["ams"][0]["tray"][0]["tray_info_idx"], "OFDSrzZ8")
        self.assertEqual(push["ams"]["ams"][0]["tray"][1]["tray_info_idx"], "OFYPdQJh")
        self.assertEqual(push["ams"]["ams"][0]["tray"][0]["cols"], ["FF0000FF"])
        self.assertIn("vt_tray", push)
        self.assertEqual(push["vt_tray"]["tray_info_idx"], "OFDSrzZ8")

        # Verify Agent announces Cloud printer via SSDP callback, pushes get_version, and passes verify_job
        agent = AnycubicPrinterAgent()
        agent.on_load()
        ssdp_msgs = []
        local_msgs = []
        agent.set_on_ssdp_msg_fn(lambda s: ssdp_msgs.append(json.loads(s)))
        agent.set_on_local_message_fn(lambda dev_id, s: local_msgs.append((dev_id, json.loads(s))))
        try:
            agent.configure_cloud("tok-xyz", region="en", user_name="TestUser")
            client = agent.get_cloud_client()
            with mock.patch.object(client, "get_printer_detail", return_value=detail):
                agent.select_cloud_printer(100001, "Kobra S1 Lab")
                csess = agent.get_cloud_session()
                self.assertIsNotNone(csess)
                csess.poll_once()

            self.assertTrue(any(m["dev_id"] == "100001" and m["dev_type"] == "anycubic-anycubic-kobra-s1" for m in ssdp_msgs))
            self.assertTrue(any(did == "100001" and msg.get("print", {}).get("mc_percent") == 64 for did, msg in local_msgs))
            self.assertTrue(any(
                did == "100001"
                and msg.get("info", {}).get("command") == "get_version"
                and any(mod.get("name") == "ota" and mod.get("sw_ver") == "2.7.2.7" for mod in msg["info"].get("module", []))
                for did, msg in local_msgs
            ))

            # Verify explicit OrcaSlicer get_version, get_access_code, and pushing.pushall requests succeed on Cloud printers
            before_count = len(local_msgs)
            self.assertEqual(agent.send_message_to_printer("100001", json.dumps({"info": {"command": "get_version"}}), 0, 0), 0)
            self.assertGreater(len(local_msgs), before_count)
            self.assertEqual(local_msgs[-1][1]["info"]["command"], "get_version")

            self.assertEqual(agent.send_message_to_printer("100001", json.dumps({"system": {"command": "get_access_code"}}), 0, 0), 0)
            self.assertEqual(local_msgs[-1][1]["system"]["command"], "get_access_code")

            with mock.patch.object(client, "get_printer_detail", return_value=detail):
                before_push = len(local_msgs)
                self.assertEqual(agent.send_message_to_printer("100001", json.dumps({"pushing": {"command": "pushall"}}), 0, 0), 0)
                self.assertGreater(len(local_msgs), before_push)

            verify_params = types.SimpleNamespace(project_name="verify_job", dev_ip="cloud.anycubic.com", dev_id="100001", filename="")
            self.assertEqual(agent.start_send_gcode_to_sdcard(verify_params, None, None, None), 0)
            from anycubic_orca_plugin.workbench_page import WORKBENCH_HTML
            from anycubic_orca_plugin import __version__
            self.assertIn(f"Anycubic plugin v{__version__}</footer>", WORKBENCH_HTML)
            self.assertNotIn("cloudAceSlots", WORKBENCH_HTML)  # status is shown once, in the Dashboard

            # Verify start_local_print extracts Metadata/plate_4.gcode from an OrcaSlicer .3mf temp bundle
            with tempfile.TemporaryDirectory() as td:
                bundle = pathlib.Path(td) / ".35180.0.3mf"
                with zipfile.ZipFile(bundle, "w") as zf:
                    zf.writestr("Metadata/plate_4.gcode", ";Kobra S1 test\nG28\n")
                print_params = types.SimpleNamespace(
                    filename=str(bundle),
                    project_name="kukirin+g4+(1)_plate_4",
                    plate_index=4,
                    dev_ip="cloud.anycubic.com",
                    dev_id="100001",
                    task_bed_leveling=True,
                    task_vibration_cali=False,
                    task_flow_cali=False,
                    task_record_timelapse=False,
                    ams_mapping="[0]",
                    ams_mapping_info=json.dumps([{"ams": 0, "sourceColor": "#212721", "targetColor": "#212721", "filamentType": "PETG"}]),
                )
                agent.set_print_defaults(vibration_compensation=True, ai_detect=True)
                with mock.patch.object(client, "upload_bytes", return_value={"file_id": 9901}) as m_up, \
                     mock.patch.object(client, "start_print", return_value={"task_id": 55}) as m_st:
                    rc = agent.start_local_print(print_params, None, None)
                    self.assertEqual(rc, 0)
                    m_up.assert_called_once()
                    up_name, up_bytes = m_up.call_args[0][0], m_up.call_args[0][1]
                    self.assertTrue(up_name.endswith(".gcode"))
                    self.assertIn("plate_4", up_name)
                    self.assertEqual(up_bytes, b";Kobra S1 test\nG28\n")
                    m_st.assert_called_once()
                    self.assertEqual(m_st.call_args.kwargs["printer_id"], 100001)
                    self.assertEqual(m_st.call_args.kwargs["file_id"], 9901)
                    self.assertEqual(len(m_st.call_args.kwargs["ams_box_mapping"]), 1)
                    self.assertTrue(m_st.call_args.kwargs["task_settings"]["vibration_compensation"])
                    self.assertTrue(m_st.call_args.kwargs["task_settings"]["ai_detect"])
        finally:
            agent.on_unload()

    def test_ams_remapping_v2_and_cloud_target_temperatures(self):
        # 1. Verify ams_mapping2 remapping & skipping external spool (254/255)
        params = types.SimpleNamespace(
            ams_mapping="[-1, 2, 0, -1]",
            ams_mapping2=json.dumps([
                {"ams_id": 255, "slot_id": 255},
                {"ams_id": 0, "slot_id": 2},
                {"ams_id": 0, "slot_id": 0},
                {"ams_id": 254, "slot_id": 254},
            ]),
            ams_mapping_info=json.dumps([
                {"ams": -1, "sourceColor": "", "targetColor": "", "filamentType": ""},
                {"ams": 2, "sourceColor": "#ee00ee", "targetColor": "FF6A14FF", "filamentType": "PETG"},
                {"ams": 0, "sourceColor": "#ff6a14", "targetColor": "212721FF", "filamentType": "PETG"},
                {"ams": 254, "sourceColor": "#ffffff", "targetColor": "FFFFFFFF", "filamentType": "PLA"},
            ]),
        )
        mapped = build_anycubic_ams_mapping_from_params(params, None)
        self.assertEqual(len(mapped), 2)
        self.assertEqual(mapped[0]["paint_index"], 1)
        self.assertEqual(mapped[0]["ams_index"], 2)
        self.assertEqual(mapped[1]["paint_index"], 2)
        self.assertEqual(mapped[1]["ams_index"], 0)

        # 2. Verify /work/operation/sendOrder fallback also carries ams_info + use_ams=1
        seen_urls = []

        def fake_fallback(req, timeout=15.0):
            url = req.full_url
            seen_urls.append(url)
            if url.endswith("/v3/printer/sendFile"):
                return _FakeHttpResponse(json.dumps({"code": 0, "msg": "fallback test"}).encode("utf-8"))
            if url.endswith("/work/operation/sendOrder"):
                pl = json.loads(req.data.decode("utf-8"))
                self.assertEqual(pl["ams_info"]["use_ams"], 1)
                self.assertEqual(len(pl["ams_info"]["ams_box_mapping"]), 2)
                self.assertEqual(pl["data"]["use_ams"], 1)
                self.assertEqual(len(pl["data"]["ams_box_mapping"]), 2)
                return _FakeHttpResponse(json.dumps({"code": 1, "data": {"task_id": 77}}).encode("utf-8"))
            raise AssertionError(f"Unexpected URL: {url}")

        client = AnycubicCloudClient(token="tok-123", region="en")
        with mock.patch("anycubic_orca_plugin.cloud.http_open", side_effect=fake_fallback):
            res = client.start_print(100001, 200002, ams_box_mapping=mapped)
        self.assertEqual(res, {"task_id": 77})
        self.assertEqual(len(seen_urls), 2)

        # 3. Verify target temperatures extracted from JSON-string project.settings & active_project
        detail = {
            "info": {
                "id": 100001,
                "device_status": 1,
                "is_printing": 2,
                "parameter": {"curr_nozzle_temp": 234.5, "curr_hotbed_temp": 79.2},
                "project": {
                    "print_status": "printing",
                    "progress": 55,
                    "settings": json.dumps({"target_nozzle_temp": 235, "target_hotbed_temp": 80, "fan_speed_pct": 40}),
                },
            },
            "printer_status": {"parameter": {"curr_nozzle_temp": 234.5, "curr_hotbed_temp": 79.2}},
            "active_project": {},
            "multi_color_box": [],
        }
        snap = normalize_cloud_telemetry(100001, detail, fallback_name="Kobra S1")
        self.assertEqual(snap["nozzle_temp"], 234.5)
        self.assertEqual(snap["target_nozzle_temp"], 235.0)
        self.assertEqual(snap["bed_temp"], 79.2)
        self.assertEqual(snap["target_bed_temp"], 80.0)
        push = cloud_telemetry_to_orca_push_status(snap)["print"]
        self.assertEqual(push["nozzle_target_temper"], 235.0)
        self.assertEqual(push["bed_target_temper"], 80.0)

    def test_camera_credentials_play_stop_snapshot_bridge_and_cloud_stages(self):
        import urllib.request as urlreq
        from anycubic_orca_plugin.printer_agent import CameraStreamMode, _IDLE_CAMERA_JPEG

        # 1. Verify AWS KVS camera credentials extraction via order_id=1001 + printer.key
        def fake_cam_api(req, timeout=15.0):
            url = req.full_url
            if "/v2/printer/info" in url:
                return _FakeHttpResponse(json.dumps({
                    "code": 1,
                    "data": {"id": 100001, "key": "ac_kvs_channel_abc123", "features": []},
                }).encode("utf-8"))
            if url.endswith("/work/operation/sendOrder"):
                pl = json.loads(req.data.decode("utf-8"))
                self.assertEqual(pl["order_id"], 1001)
                self.assertEqual(pl["printer_id"], 100001)
                return _FakeHttpResponse(json.dumps({
                    "code": 1,
                    "data": {
                        "token": {
                            "region": "us-east-1",
                            "tmpSecretId": "ASIA_TEST_KEY",
                            "tmpSecretKey": "SECRET_TEST_KEY",
                            "sessionToken": "STS_TEST_TOKEN",
                        }
                    },
                }).encode("utf-8"))
            raise AssertionError(f"Unexpected URL: {url}")

        client = AnycubicCloudClient(token="tok-cam", region="en")
        with mock.patch("anycubic_orca_plugin.cloud.http_open", side_effect=fake_cam_api):
            creds = client.get_camera_credentials(100001)
        self.assertEqual(creds["provider"], "aws_kvs")
        self.assertEqual(creds["channel_name"], "ac_kvs_channel_abc123")
        self.assertEqual(creds["region"], "us-east-1")
        self.assertEqual(creds["access_key_id"], "ASIA_TEST_KEY")

        # 2. Verify Play / Frame push / Snapshot HTTP server / Stop lifecycle & Device tab mode
        agent = AnycubicPrinterAgent()
        agent._snapshot_server.preferred_port = 0  # Avoid colliding with a live OrcaSlicer instance on 18924
        agent.on_load()
        page = AnycubicWorkbenchPage()
        page.on_load()
        try:
            agent.configure_cloud("tok-cam", region="en", user_name="Tester")
            with mock.patch.object(agent.get_cloud_client(), "get_printer_detail", return_value={"info": {"id": 100001, "device_status": 1}}):
                agent.select_cloud_printer(100001, "Kobra S1")

            self.assertEqual(agent.get_camera_stream_mode(), CameraStreamMode.HTTP_SNAPSHOT)
            snap_url = agent.get_camera_url()
            self.assertTrue(snap_url.startswith("http://127.0.0.1:"))
            self.assertTrue(snap_url.endswith("/snapshot.jpg"))

            # Push a custom JPEG frame from Workbench WebView and fetch it over HTTP
            live_jpeg = b"\xff\xd8\xff\xe0LIVE_FRAME_BYTES\xff\xd9"
            page.on_message({"action": "camera_frame", "b64": base64.b64encode(live_jpeg).decode("ascii")})
            with urlreq.urlopen(snap_url, timeout=3.0) as resp:
                self.assertEqual(resp.read(), live_jpeg)

            # Verify /player.html is served with Secure Context WebRTC & FLV players and POST /frame works
            player_url = snap_url.replace("/snapshot.jpg", "/player.html")
            with urlreq.urlopen(player_url, timeout=3.0) as resp:
                player_html = resp.read().decode("utf-8")
            self.assertIn("startAwsKvsWebRtc", player_html)
            self.assertIn("startAgoraCloudRtc", player_html)
            self.assertIn("aes-128-gcm2", player_html)

            frame_req = urlreq.Request(snap_url.replace("/snapshot.jpg", "/frame"), data=live_jpeg, method="POST")
            with urlreq.urlopen(frame_req, timeout=3.0) as resp:
                self.assertEqual(resp.status, 204)
            with urlreq.urlopen(snap_url, timeout=3.0) as resp:
                self.assertEqual(resp.read(), live_jpeg)

            # Stop resets frame back to idle placeholder
            page.on_message({"action": "camera_stop"})
            with urlreq.urlopen(snap_url, timeout=3.0) as resp:
                self.assertEqual(resp.read(), _IDLE_CAMERA_JPEG)

            # Polling ?_orca_frame= from OrcaSlicer's Device tab records a pending play trigger
            with urlreq.urlopen(f"{snap_url}?_orca_frame=123456", timeout=3.0) as resp:
                self.assertEqual(resp.status, 200)
            self.assertTrue(agent.consume_pending_device_play())
            self.assertFalse(agent.consume_pending_device_play())

            # UI redirects to Secure-Context 127.0.0.1/workbench.html and serves Play/Stop + iframe player
            ui_html = page.get_ui()
            wb_url = snap_url.replace("/snapshot.jpg", "/workbench.html")
            self.assertIn(wb_url, ui_html)
            with urlreq.urlopen(wb_url, timeout=3.0) as resp:
                wb_html = resp.read().decode("utf-8")
            self.assertIn('id="camPlayBtn"', wb_html)
            self.assertIn('id="camStopBtn"', wb_html)
            self.assertIn('id="camPlayerFrame"', wb_html)
            self.assertIn("function clearSnapshotTimer()", wb_html)
            self.assertNotIn("startFrameForwarder()", wb_html)

            # 3. Verify Cloud print progress uses stage 4 (Record) and stage 6 info='3' (no LAN stage 1/3)
            stages = []
            with tempfile.TemporaryDirectory() as td:
                gfile = pathlib.Path(td) / "part.gcode"
                gfile.write_text("G28\n", encoding="utf-8")
                pp = types.SimpleNamespace(
                    filename=str(gfile),
                    project_name="part",
                    plate_index=1,
                    dev_ip="cloud.anycubic.com",
                    dev_id="100001",
                )
                with mock.patch.object(agent.get_cloud_client(), "upload_bytes", side_effect=lambda fn, b, progress_cb=None: (progress_cb and progress_cb(50, "half"), {"file_id": 123})[1]), \
                     mock.patch.object(agent.get_cloud_client(), "start_print", return_value={"task_id": 9}):
                    rc = agent.start_print(pp, lambda st, cd, msg: stages.append((st, cd, msg)), None, None)
                    self.assertEqual(rc, 0)
            self.assertTrue(all(st in (4, 6) for st, _, _ in stages), f"Unexpected stages: {stages}")
            self.assertEqual(stages[-1], (6, 100, "3"))
        finally:
            page.on_unload()
            agent.on_unload()


class TestCloudControl(unittest.TestCase):
    """Cloud control orders: wrong envelopes are answered with success but ignored by the printer."""

    IDLE = {"id": 7, "model": "Anycubic Kobra S1", "device_status": 1, "is_printing": 1,
            "project": {"id": 90, "print_status": 2, "pause": 0}}
    PRINTING = {**IDLE, "is_printing": 2, "project": {"id": 91, "print_status": 1, "pause": 0}}
    PAUSED = {**IDLE, "is_printing": 2, "project": {"id": 91, "print_status": 1, "pause": 1}}

    def _send(self, info, command, params=None):
        client = AnycubicCloudClient(token="t")
        sent = []

        def fake_request(method, endpoint, payload=None, query=None, require_token=True):
            if endpoint == "/v2/printer/info":
                return info
            self.assertEqual((method, endpoint), ("POST", "/work/operation/sendOrder"))
            sent.append(payload)
            return {"msgid": "x"}

        with mock.patch.object(client, "request", side_effect=fake_request):
            try:
                client.control(7, command, params)
            except AnycubicCloudError as exc:
                self.assertEqual(sent, [])
                return str(exc)
        self.assertEqual(len(sent), 1)
        return sent[0]

    def test_printer_orders_use_string_id_without_project(self):
        cases = [
            ("temp", {"heater": "nozzle", "value": 215}, "1216", {"type": 0, "target_nozzle_temp": 215, "target_hotbed_temp": 0}),
            ("temp", {"heater": "bed", "value": 60}, "1216", {"type": 1, "target_nozzle_temp": 0, "target_hotbed_temp": 60}),
            ("preheat", {"nozzle": 210, "bed": 60}, "1216", {"type": 2, "target_nozzle_temp": 210, "target_hotbed_temp": 60}),
            ("fan", {"value": 40}, "1221", {"fan_speed_pct": 40}),
            ("jog", {"axis": "Y", "delta": -10}, "201", {"axis": 2, "move_type": 0, "distance": 10}),
            ("home", {"axis": "XY"}, "201", {"axis": 4, "move_type": 2, "distance": 0}),
            ("home", {"axis": "Z"}, "201", {"axis": 3, "move_type": 2, "distance": 0}),
            ("motor_off", {}, "1213", None),
            ("auto_level", {}, "1259", {"target_items": ["auto_leveling"]}),
            ("calibrate", {"items": ["pid_calibration", "x", "auto_leveling"]}, "1259", {"target_items": ["auto_leveling", "pid_calibration"]}),
            ("assist", {"option": 4, "status": 0}, "1253", {"assistant_settings": [{"option": 4, "value": 0}]}),
            ("flush_volume", {"value": 250}, "1254", {"flush_volume": 250}),
            ("extrude", {"dir": "extrude", "dist": 15}, "1261", {"operate_type": 1, "move_type": 1}),
            ("extrude", {"dir": "retract"}, "1261", {"operate_type": 1, "move_type": 0}),
            ("extrude_stop", {}, "1261", {"operate_type": 0}),
            ("aux_fan", {"value": 55}, "1221", {"aux_fan_speed_pct": 55}),
            ("box_fan", {"value": 130}, "1221", {"box_fan_level": 100}),
            ("ai_detect", {"status": 0}, "1243", {"ai_settings": {
                "status": 0, "type": 2, "count": 60, "sensitivity_level": [1, 1], "notice_type": [0, 1]}}),
        ]
        for command, params, order_id, data in cases:
            with self.subTest(command=command, params=params):
                self.assertEqual(self._send(self.IDLE, command, params), {"order_id": order_id, "printer_id": 7, "data": data})

    def test_project_orders(self):
        for command, order_id in (("pause", 2), ("resume", 3), ("stop", 4)):
            order = self._send(self.PRINTING, command)
            self.assertEqual((order["order_id"], order["project_id"]), (order_id, 91))
        order = self._send(self.PRINTING, "speed", {"mode": 3})
        self.assertEqual((order["order_id"], order["project_id"], order["data"]), (6, 91, {"settings": {"print_speed_mode": 3}}))
        order = self._send(self.IDLE, "light", {"status": 0})
        self.assertEqual((order["order_id"], order["data"]), (1233, {"type": 2, "status": 0, "brightness": 0}))
        order = self._send(self.PAUSED, "unfeed", {"box_id": 1, "slot": 2})
        self.assertEqual((order["order_id"], order["project_id"]), (1208, 0))
        self.assertEqual(order["data"], {"multi_color_box": [{"id": 1, "feed_status": {"slot_index": -1, "type": 2}}]})
        order = self._send(self.IDLE, "set_dry", {"box_id": 1, "status": 1, "target_temp": 45, "duration": 240})
        self.assertEqual(order["order_id"], 1207)
        self.assertEqual(order["data"]["multi_color_box"][0]["id"], 1)

    def test_spool_auto_switch_over_cloud_and_lan(self):
        order = self._send(self.PRINTING, "auto_feed", {"box_id": 1, "status": 1})
        self.assertEqual((order["order_id"], order["project_id"]), (1212, 0))
        self.assertEqual(order["data"], {"multi_color_box": [{"id": 1, "auto_feed": 1}]})

        session = AnycubicLanSession("10.0.0.2")
        with mock.patch.object(session, "publish", return_value=True) as pub:
            self.assertEqual(AnycubicPrinterAgent._run_lan_command(session, "auto_feed", {"box_id": 0, "status": 0}), (True, ""))
            self.assertEqual(pub.call_args.args, ("multiColorBox", "setAutoFeed", {"multi_color_box": [{"id": 0, "auto_feed": 0}]}))
            AnycubicPrinterAgent._run_lan_command(session, "aux_fan", {"value": 20})
            self.assertEqual(pub.call_args.args, ("fan", "setSpeed", {"aux_fan_speed_pct": 20}))
            self.assertFalse(AnycubicPrinterAgent._run_lan_command(session, "ai_detect", {"status": 1})[0])

        box = {"id": 0, "auto_feed": 1, "loaded_slot": -1, "slots": [{"index": 0, "type": "PLA"}]}
        want = [{"id": 0, "auto_feed": True, "loaded_known": True}]
        session.apply_mqtt_report("multiColorBox", {"data": {"multi_color_box": [box]}})
        self.assertEqual(session.public_telemetry()["ace_boxes"], want)
        self.assertEqual(normalize_cloud_telemetry(1, {"info": self.IDLE, "multi_color_box": [box]})["ace_boxes"], want)

    def test_page_always_reports_command_result(self):
        page, agent = AnycubicWorkbenchPage(), mock.Mock()
        with mock.patch("anycubic_orca_plugin.workbench_page.get_active_agent", return_value=agent):
            for outcome, ok in (((True, ""), True), ((False, "no"), False), (RuntimeError("boom"), False)):
                agent.run_command.side_effect = [outcome]
                page.on_message({"action": "control", "command": "fan", "value": 1, "req": 5})
                done = [m for m in page._posted if m.get("type") == "command_done"][-1]
                self.assertEqual((done["req"], done["ok"]), (5, ok))

    def test_refused_commands_send_nothing(self):
        for info, command, params in (
            (self.PRINTING, "jog", {"axis": "X", "delta": 10}),
            (self.PAUSED, "home", {"axis": "Z"}),
            (self.PRINTING, "motor_off", {}),
            (self.PRINTING, "extrude", {}),
            (self.PRINTING, "auto_level", {}),
            (self.PRINTING, "calibrate", {"items": ["auto_leveling"]}),
            (self.IDLE, "calibrate", {"items": []}),
            (self.PRINTING, "feed", {"box_id": 0, "slot": 0}),
            (self.IDLE, "stop", {}),
            (self.IDLE, "speed", {"mode": 2}),
            (self.IDLE, "z_offset", {"offset": 0.1}),
            ({**self.IDLE, "device_status": 2}, "temp", {"heater": "nozzle", "value": 200}),
        ):
            with self.subTest(command=command):
                self.assertIsInstance(self._send(info, command, params), str)

    def test_job_state_and_minutes(self):
        def state(is_printing, status, pause=0, **extra):
            info = {"device_status": 1, "is_printing": is_printing,
                    "parameter": {"target_nozzle_temp": 0},
                    "project": {"id": 5, "print_status": status, "pause": pause, "remain_time": 90,
                                "settings": json.dumps({"target_nozzle_temp": 220}), **extra}}
            return normalize_cloud_telemetry(1, {"info": info})

        self.assertEqual(state(2, 1)["state"], "printing")
        self.assertEqual(state(2, 1, pause=1)["state"], "paused")
        self.assertEqual(state(1, 2)["state"], "finished")
        self.assertEqual(state(1, 3)["state"], "cancelled")
        self.assertEqual(state(2, 6)["state"], "preheating")
        self.assertEqual(state(1, 1)["state"], "idle")
        self.assertEqual(state(2, 1)["remain_time"], 90 * 60)
        self.assertEqual(cloud_telemetry_to_orca_push_status(state(2, 1))["print"]["mc_remaining_time"], 90)
        self.assertEqual(cloud_telemetry_to_orca_push_status(state(1, 3))["print"]["gcode_state"], "IDLE")
        # Targets of a finished job must not be shown as current ones
        self.assertEqual(state(2, 1)["target_nozzle_temp"], 220.0)
        self.assertEqual(state(1, 2)["target_nozzle_temp"], 0.0)

    def test_lan_time_state_and_usb_print(self):
        session = AnycubicLanSession("10.0.0.2")
        session.apply_mqtt_report("info", {"data": {"project": {"state": "paused", "remain_time": 400}}})
        session.apply_mqtt_report("status", {"state": "busy"})
        self.assertEqual(session.public_telemetry()["state"], "paused")
        self.assertEqual(session.to_orca_push_status()["print"]["mc_remaining_time"], 400)
        session.apply_mqtt_report("status", {"state": "free"})
        self.assertEqual(session.public_telemetry()["state"], "free")
        with mock.patch.object(session, "publish", return_value=True) as pub:
            session.start_local_print_task("a.gcode", source="udisk")
        self.assertEqual(pub.call_args.args[2]["filetype"], 2)

    def test_slot_materials_match_orca_presets(self):
        from anycubic_orca_plugin.cloud import cloud_telemetry_to_orca_push_status, orca_filament

        # Every Anycubic preset of the bundled profiles must match a roll named after it
        folder = ROOT / "profiles" / "Anycubic" / "filament"
        presets = {}
        for path in folder.glob("*.json"):
            data = json.loads(path.read_text(encoding="utf-8"))
            presets[data["name"]] = data

        def preset_type(name):
            while name in presets:
                if presets[name].get("filament_type"):
                    return presets[name]["filament_type"][0]
                name = presets[name].get("inherits", "")
            return ""

        checked = set()
        for name in presets:
            material = name.split(" @")[0].replace("Anycubic ", "")
            if name.startswith("Anycubic ") and preset_type(name):
                self.assertEqual(orca_filament(material)[0], preset_type(name), name)
                checked.add(material)
        self.assertGreaterEqual(checked, {"PLA", "PLA+", "PLA High Speed", "PLA SE", "PLA Silk", "PLA-CF", "PETG", "TPU 95A"})
        self.assertEqual(orca_filament("PLAX")[0], "PLAX")  # unknown names stay as they are

        slots = [{"box_id": 0, "box_slot": i, "type": t, "color": "#ffffff"} for i, t in enumerate(("PLA High Speed", "PETG", "?"))]
        push = cloud_telemetry_to_orca_push_status({"filaments": slots + [{"source": "external", "type": "PLA+"}]})["print"]
        self.assertEqual([t["tray_type"] for t in push["ams"]["ams"][0]["tray"]], ["PLA", "PETG", ""])
        self.assertEqual(push["vt_tray"]["tray_type"], "PLA")

        lan = AnycubicLanSession("10.0.0.9")
        lan.apply_mqtt_report("multiColorBox", {"action": "getInfo", "data": {"multi_color_box": [
            {"id": 0, "slots": [{"index": 0, "type": "PLA SE", "color": [1, 2, 3], "status": 5}]}]}})
        tray = lan.to_orca_push_status()["print"]["ams"]["ams"][0]["tray"][0]
        self.assertEqual((tray["tray_type"], tray["tray_info_idx"]), ("PLA", "OFDSrzZ8"))

    @staticmethod
    def _two_printers():
        def detail(self_client, printer_id):
            kind, model = {7: ("PLA", "Anycubic Kobra S1"), 8: ("PETG", "Anycubic Kobra S1 Max")}[printer_id]
            slots = [{"index": i, "type": kind, "color": [printer_id, 0, 0], "status": 5} for i in range(4)]
            return {"info": {**TestCloudControl.IDLE, "id": printer_id, "model": model, "name": model},
                    "multi_color_box": [{"id": 0, "slots": slots}]}
        return mock.patch.object(AnycubicCloudClient, "get_printer_detail", autospec=True, side_effect=detail)

    @staticmethod
    def _wait(cond):
        import time
        end = time.time() + 3
        while not cond() and time.time() < end:
            time.sleep(0.01)
        return cond()

    def test_two_cloud_printers_never_swap_filaments(self):
        agent = AnycubicPrinterAgent()
        seen = {"7": set(), "8": set()}

        def on_local(dev_id, raw):
            for unit in json.loads(raw).get("print", {}).get("ams", {}).get("ams", []):
                seen[dev_id].update(t["tray_type"] for t in unit["tray"])

        agent.set_on_local_message_fn(on_local)
        pushall = json.dumps({"pushing": {"command": "pushall"}})
        with self._two_printers(), tempfile.TemporaryDirectory() as td:
            agent.configure_cloud("tok", "en")
            agent.connect_cloud_printer(7, "S1")
            try:
                self.assertTrue(self._wait(lambda: seen["7"]))
                # OrcaSlicer asks about the other printer while the S1 is the active one
                for ask in (
                    lambda: agent.fetch_filament_info("8", 0),
                    lambda: agent.send_message_to_printer("8", pushall, 0, 0),
                    lambda: agent.send_message("8", pushall, 0, 0),
                    lambda: agent.command_ams_refresh_rfid("8", 0, 0, 1, True),
                ):
                    seen["8"].clear()
                    ask()
                    self.assertTrue(self._wait(lambda: seen["8"] and not agent._status_fetches))
                    self.assertEqual(seen["8"], {"PETG"})
                # Its model comes from the account's list, not from the active printer
                agent.update_cached_cloud_printers([{"id": 7, "name": "A", "model": "Anycubic Kobra S1"},
                                                    {"id": 8, "name": "B", "model": "Anycubic Kobra S1 Max"}])
                found = types.SimpleNamespace()
                self.assertEqual(agent.bind_detect("8", "", found), 0)
                self.assertEqual(found.dev_name, "B (Cloud)")
                self.assertIn("max", found.model_id)
                # A job for the other printer is described with the rolls of that printer
                gcode = pathlib.Path(td) / "a.gcode"
                gcode.write_text("G28\n")
                job = types.SimpleNamespace(filename=str(gcode), project_name="a", dev_id="8", dev_ip="cloud.anycubic.com",
                                            ams_mapping="[2]")
                with mock.patch.object(AnycubicCloudClient, "upload_bytes", return_value={"file_id": 1}), \
                     mock.patch.object(AnycubicCloudClient, "start_print") as start:
                    self.assertEqual(agent.start_print(job, None, None, None), 0)
                self.assertEqual(start.call_args.kwargs["printer_id"], 8)
                self.assertEqual(start.call_args.kwargs["ams_box_mapping"][0]["material_type"], "PETG")
                # A late answer from the previous printer is dropped after switching
                old = agent.get_cloud_session()
                agent.connect_cloud_printer(8, "S1 Max")
                self.assertTrue(self._wait(lambda: agent.get_cloud_session().public_telemetry()["filaments"]))
                seen["7"].clear()
                old.on_telemetry_cb(old.public_telemetry())
                self.assertEqual(seen, {"7": set(), "8": {"PETG"}})
            finally:
                agent.disconnect_printer()

    def test_two_lan_printers_are_not_mixed_up(self):
        agent = AnycubicPrinterAgent()
        got = []
        agent.set_on_local_message_fn(lambda dev_id, raw: got.append(dev_id))
        started = []

        def start(session):
            session.device_id = "id-" + session.ip
            session.telemetry.update(connected=True, cn="cn-" + session.ip)

        def fake_print(session, **kwargs):
            started.append(session.ip)
            return True

        with mock.patch.object(AnycubicLanSession, "start", start), \
             mock.patch.object(AnycubicLanSession, "publish", return_value=True) as publish, \
             mock.patch.object(AnycubicLanSession, "upload_file_bytes", return_value=(True, "")), \
             mock.patch.object(AnycubicLanSession, "start_local_print_task", autospec=True, side_effect=fake_print), \
             mock.patch.object(AnycubicCloudClient, "start_print") as cloud_print, \
             tempfile.TemporaryDirectory() as td:
            agent.connect_lan_ip("10.0.0.1")
            for own in ("cn-10.0.0.1", "id-10.0.0.1", "anycubic-10-0-0-1", "10.0.0.1"):
                self.assertTrue(agent.fetch_filament_info(own, 0))
                self.assertEqual(set(got), {own})
                got.clear()
            publish.reset_mock()
            self.assertFalse(agent.fetch_filament_info("cn-10.0.0.2", 0))
            self.assertEqual(agent.command_set_nozzle("cn-10.0.0.2", 200, 1, True), -1)
            self.assertEqual(agent.send_message_to_printer("cn-10.0.0.2", json.dumps({"print": {"command": "stop"}}), 0, 0), -1)
            self.assertEqual(got, [])
            publish.assert_not_called()
            self.assertEqual(agent.command_set_nozzle("cn-10.0.0.1", 200, 1, True), 0)

            gcode = pathlib.Path(td) / "a.gcode"
            gcode.write_text("G28\n")
            job = types.SimpleNamespace(filename=str(gcode), project_name="a", dev_id="cn-10.0.0.2", dev_ip="10.0.0.2")
            self.assertEqual(agent.start_local_print(job, None, None), 0)
            # A LAN job never goes to the Cloud printer selected in the Workbench
            agent.disconnect_printer()
            agent.configure_cloud("tok", "en")
            agent._selected_cloud_printer_id = 7
            self.assertEqual(agent.start_local_print(job, None, None), 0)
            self.assertEqual(agent.start_print(job, None, None, None), 0)
            self.assertEqual(started, ["10.0.0.2"] * 3)
            cloud_print.assert_not_called()
            agent.disconnect_printer()

    def test_agent_routes_page_and_device_tab_to_cloud(self):
        import time
        agent = AnycubicPrinterAgent()
        page = AnycubicWorkbenchPage()
        with mock.patch("anycubic_orca_plugin.workbench_page.get_active_agent", return_value=agent), \
             mock.patch.object(AnycubicCloudClient, "get_printer_detail", return_value={"info": self.IDLE}), \
             mock.patch.object(AnycubicCloudClient, "control") as control:
            agent.configure_cloud("tok", "en")
            agent.connect_cloud_printer(7, "S1")
            try:
                def wait(n):
                    end = time.time() + 3
                    while control.call_count < n and time.time() < end:
                        time.sleep(0.01)
                    self.assertEqual(control.call_count, n)
                    return control.call_args.args

                page.on_message({"action": "control", "command": "fan", "value": 30})
                self.assertEqual(wait(1)[:2], (7, "fan"))
                self.assertEqual(agent.command_set_nozzle("7", 200, 1, True), 0)
                self.assertEqual(wait(2), (7, "temp", {"heater": "nozzle", "value": 200}))
                self.assertEqual(agent.command_go_home("7", False, False, 1, True), 0)
                self.assertEqual(wait(3), (7, "home", {"axis": "XY"}))
                led = json.dumps({"system": {"command": "ledctrl", "led_mode": "off"}})
                self.assertEqual(agent.send_message_to_printer("7", led, 0, 0), 0)
                self.assertEqual(wait(4), (7, "light", {"status": False}))
                # Unsupported over Cloud, or addressed to another printer: refused without sending
                self.assertEqual(agent.command_axis_control("7", "E", 1.0, 10.0, 150, False, True, 1, True), -1)
                self.assertEqual(agent.command_set_nozzle("8", 200, 1, True), -1)
                pause = json.dumps({"print": {"command": "pause"}})
                self.assertEqual(agent.send_message_to_printer("8", pause, 0, 0), -1)
                self.assertEqual(control.call_count, 4)
            finally:
                agent.disconnect_printer()

    def test_printer_properties(self):
        client = AnycubicCloudClient(token="t")
        props = {
            "head_channel_count": {"value": 4},
            "assistant_settings": {"value": [{"option": 3, "value": 1}, {"option": 5, "value": 0}, {"option": 1, "value": 1}, "x"]},
        }
        with mock.patch.object(client, "request", return_value=props) as req:
            self.assertEqual([client.get_printer_properties(7), client.get_printer_properties(7)], [props, props])
            self.assertEqual(req.call_count, 1)
            info = {"/v2/printer/info": self.IDLE}
            req.side_effect = lambda method, endpoint, **kw: info.get(endpoint, props)
            client.control(7, "assist", {"option": 5, "status": 1})
            req.reset_mock()
            client.get_printer_properties(7)  # asked again right after a change
            self.assertEqual(req.call_count, 1)
        client._properties[7] = (props, 0.0)
        with mock.patch.object(client, "request", side_effect=AnycubicCloudError("x")):
            self.assertEqual(client.get_printer_properties(7), props)  # an outage keeps the last known values
            self.assertIsNone(client.get_printer_properties(9))

        def snap(properties, *features, **project):
            info = {**self.IDLE, "features": [{"name": n, "value": v} for n, v in features]}
            info["project"] = {**info["project"], **project}
            return normalize_cloud_telemetry(7, {"info": info, "properties": properties})

        full = snap(props, ("calibration_support", 1), ("vibration_compensation_support", 0), flush_volume=250)
        self.assertEqual((full["extrude_supported"], full["assist"], full["flush_volume"]), (True, {"3": True, "5": False}, 250))
        self.assertEqual(full["calibrations"], {
            "auto_leveling": None, "shaper_calibration": False, "pid_calibration": True, "active_noise_reduction": True})
        self.assertFalse(any(snap({"camera": 1}, ("calibration_support", 0))["calibrations"].values()))
        self.assertIs(snap({"camera": 1})["extrude_supported"], False)
        unknown = snap(None)
        self.assertEqual((unknown["extrude_supported"], unknown["assist"], unknown["flush_volume"]), (None, None, None))

    def test_calibration_assist_and_flush_over_lan(self):
        session = AnycubicLanSession("10.0.0.2")
        session.telemetry["connected"] = True
        run = AnycubicPrinterAgent._run_lan_command
        with mock.patch.object(session, "publish", return_value=True) as pub:
            self.assertTrue(run(session, "calibrate", {"items": ["auto_leveling"]})[0])
            self.assertEqual(pub.call_args.args[:2], ("levelling", "auto"))
            self.assertTrue(run(session, "calibrate", {"items": ["pid_calibration", "auto_leveling", "bogus"]})[0])
            self.assertEqual(pub.call_args.args, ("calibration", "start", {"target_items": ["auto_leveling", "pid_calibration"]}))
            self.assertTrue(run(session, "flush_volume", {"value": 900})[0])
            self.assertEqual(pub.call_args.args, ("multiColorBox", "setFlushVolume", {"flush_volume": 600}))
            self.assertTrue(run(session, "assist", {"option": 3, "status": 0})[0])
            self.assertEqual(pub.call_args_list[-2].args, ("properties", "write", {"assistant_settings": [{"option": 3, "value": 0}]}))
            count = pub.call_count
            self.assertFalse(run(session, "calibrate", {"items": []})[0])
            self.assertEqual(pub.call_count, count)
        session.apply_mqtt_report("properties", {"code": 404, "msg": "no such topic"})
        self.assertEqual((session.telemetry["assist"], session.telemetry["last_error"]), (None, ""))
        session.apply_mqtt_report("properties", {"code": 200, "data": {"assistant_settings": [{"option": 3, "value": 1}, {"option": 4, "value": 1}]}})
        session.apply_mqtt_report("properties", {"code": 200, "data": {"assistant_settings": [{"option": 3, "value": 0}]}})
        self.assertEqual(session.telemetry["assist"], {"3": False, "4": True})
        self.assertIn("pid_calibration", session.telemetry["calibrations"])

    def test_paint_info_is_added_like_in_the_official_slicer(self):
        from anycubic_orca_plugin.cloud import add_paint_info
        gcode = (
            "; HEADER_BLOCK_START\n; filament: 4\n; HEADER_BLOCK_END\nT3 ; change extruder\nG1 X1 E1\n"
            "; CONFIG_BLOCK_START\n; filament_colour = #212721;#EE00EE;#FF6A14;#0047BB;#0047BB\n"
            "; filament_type = PETG;PETG;PETG;PLA;PLA\n; CONFIG_BLOCK_END\n"
            "; filament used [mm] = 0.00, 0.00, 0.00, 16410.41, 0.00\n"
        ).encode()
        line = b'; paint_info = [{"material_type":"PLA","paint_color":[0,71,187],"paint_index":3}]\n'
        out = add_paint_info(gcode)
        self.assertIn(line + b"; HEADER_BLOCK_END\n", out)
        self.assertTrue(out.endswith(b"; ams_info = begin\n" + line + b"; ams_info = end\n"))
        self.assertEqual(out.replace(line, b"").replace(b"\n; ams_info = begin\n; ams_info = end\n", b""), gcode)
        self.assertEqual(add_paint_info(out), out)
        two = add_paint_info(gcode.replace(b"= 0.00, 0.00", b"= 5.00, 0.00"))
        self.assertIn(b'"material_type":"PETG","paint_color":[33,39,33],"paint_index":0},{"material_type":"PLA"', two)
        crlf = add_paint_info(gcode.replace(b"\n", b"\r\n"))
        self.assertIn(line[:-1] + b"\r\n; HEADER_BLOCK_END\r\n", crlf)
        for other in (b"PK\x03\x04zip", b"G28\n", b"", gcode.replace(b"16410.41", b"0.00"), gcode.replace(b"PETG;PETG;PETG;PLA;PLA", b"PLA")):
            self.assertEqual(add_paint_info(other), other)

    def test_sent_target_temperature_is_shown_over_cloud(self):
        from anycubic_orca_plugin.cloud import AnycubicCloudSession
        client = AnycubicCloudClient(token="t")
        session = AnycubicCloudSession(client, 7)
        info = {**self.IDLE, "parameter": {"curr_nozzle_temp": 94, "curr_hotbed_temp": 25}}

        def poll(nozzle, base=None, **project):
            detail = {**(base or info), "parameter": {"curr_nozzle_temp": nozzle, "curr_hotbed_temp": 25}}
            if project:
                detail["project"] = {**detail["project"], **project}
            with mock.patch.object(client, "get_printer_detail", return_value={"info": detail}):
                return session.poll_once()["target_nozzle_temp"]

        def send(command, **params):
            with mock.patch.object(client, "control"), mock.patch.object(session, "refresh_async"):
                session.control(command, params)
            return session.public_telemetry()

        self.assertEqual(poll(94), 0.0)
        self.assertEqual(send("temp", heater="nozzle", value=210)["target_nozzle_temp"], 210.0)
        self.assertEqual(session.public_telemetry()["target_bed_temp"], 0.0)
        self.assertEqual(session.to_orca_push_status()["print"]["nozzle_target_temper"], 210.0)
        self.assertEqual([poll(120), poll(209), poll(204)], [210.0] * 3)
        self.assertEqual(poll(150), 0.0)  # switched off on the printer
        both = send("preheat", nozzle=999, bed=60)
        self.assertEqual((both["target_nozzle_temp"], both["target_bed_temp"]), (320.0, 60.0))
        cool = send("preheat", nozzle=0, bed=0)
        self.assertEqual((cool["target_nozzle_temp"], cool["target_bed_temp"]), (0.0, 0.0))
        # A job brings its own targets; a change made during it is shown until the job reports a new one
        send("temp", heater="nozzle", value=200)
        job = {"settings": json.dumps({"target_nozzle_temp": 220})}
        self.assertEqual(poll(200, self.PRINTING, **job), 220.0)
        self.assertEqual(send("temp", heater="nozzle", value=230)["target_nozzle_temp"], 230.0)
        self.assertEqual(poll(221, self.PRINTING, **job), 230.0)
        self.assertEqual(poll(230, self.PRINTING, settings=json.dumps({"target_nozzle_temp": 235})), 235.0)
        self.assertEqual(poll(200), 0.0)

    def test_expired_sign_in_is_not_shown_as_connected(self):
        client = AnycubicCloudClient(token="t")
        seen = []
        from anycubic_orca_plugin.cloud import AnycubicCloudSession
        sess = AnycubicCloudSession(client, 7, on_telemetry_cb=lambda t: (seen.append(t), sess.stop()))
        with mock.patch.object(client, "get_printer_detail", side_effect=AnycubicCloudError("Login expired", code=10001)):
            sess._loop()
        self.assertFalse(seen[0]["connected"])
        self.assertEqual(seen[0]["last_error"], "Login expired")


class TestLinuxSupport(unittest.TestCase):
    @staticmethod
    def _run_linux_installer(*args):
        sh = ROOT / "install-linux.sh"
        return subprocess.run(
            [str(sh), "--force", *args],
            capture_output=True, text=True, check=False,
        )

    @staticmethod
    def _run_linux_uninstaller(*args):
        sh = ROOT / "uninstall-linux.sh"
        return subprocess.run(
            [str(sh), "--force", *args],
            capture_output=True, text=True, check=False,
        )

    def test_linux_appimage_browser_env_scrubbing(self):
        import os
        from anycubic_orca_plugin import cloud

        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(cloud._linux_browser_env())

        appimage_env = {
            "PATH": "/usr/bin:/bin",
            "APPIMAGE": "/home/user/OrcaSlicer.AppImage",
            "APPDIR": "/tmp/.mount_Orca123",
            "LD_LIBRARY_PATH": "/tmp/.mount_Orca123/usr/lib",
            "LD_PRELOAD": "/tmp/.mount_Orca123/preload.so",
            "UNION_PRELOAD": "/tmp/.mount_Orca123",
            "PYTHONHOME": "/tmp/.mount_Orca123/usr",
            "PYTHONPATH": "/tmp/.mount_Orca123/usr/lib/python3.12",
            "ORIG_LD_LIBRARY_PATH": "/opt/custom/lib",
        }
        with mock.patch.dict(os.environ, appimage_env, clear=True):
            cleaned = cloud._linux_browser_env()
            self.assertIsNotNone(cleaned)
            for key in ("APPIMAGE", "APPDIR", "LD_PRELOAD", "UNION_PRELOAD", "PYTHONHOME", "PYTHONPATH"):
                self.assertNotIn(key, cleaned)
            self.assertEqual(cleaned["LD_LIBRARY_PATH"], "/opt/custom/lib")

            with mock.patch.object(cloud.sys, "platform", "linux"), mock.patch("subprocess.Popen") as popen_mock:
                cloud.open_url_in_browser("https://uc.makeronline.com/login/oauth/authorize")
                popen_mock.assert_called_once()
                pos_args, kwargs = popen_mock.call_args
                self.assertEqual(pos_args[0], ["xdg-open", "https://uc.makeronline.com/login/oauth/authorize"])
                self.assertEqual(kwargs["executable"], "xdg-open")
                self.assertTrue(kwargs["start_new_session"])
                self.assertNotIn("APPIMAGE", kwargs["env"])
                self.assertEqual(kwargs["env"]["LD_LIBRARY_PATH"], "/opt/custom/lib")

    def test_linux_flatpak_and_datadir_detection(self):
        import install_linux

        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            xdg_cfg = home / ".config"

            # Neither exists -> defaults to XDG config dir
            chosen, others = install_linux.detect_orca_data_dir(xdg_config_home=xdg_cfg, home=home)
            self.assertEqual(chosen, xdg_cfg / "OrcaSlicer")
            self.assertEqual(others, [])

            # Only Flatpak exists -> auto-detected
            fp_dir = home / ".var" / "app" / "com.orcaslicer.OrcaSlicer" / "config" / "OrcaSlicer"
            fp_dir.mkdir(parents=True)
            chosen, others = install_linux.detect_orca_data_dir(xdg_config_home=xdg_cfg, home=home)
            self.assertEqual(chosen, fp_dir)
            self.assertEqual(others, [])

            # Both exist; Flatpak has OrcaSlicer.conf, native does not -> Flatpak chosen
            std_dir = xdg_cfg / "OrcaSlicer"
            std_dir.mkdir(parents=True)
            (fp_dir / "OrcaSlicer.conf").write_text("{}", encoding="utf-8")
            chosen, others = install_linux.detect_orca_data_dir(xdg_config_home=xdg_cfg, home=home)
            self.assertEqual(chosen, fp_dir)
            self.assertEqual(others, [std_dir])

            # Both have OrcaSlicer.conf -> native preferred, --flatpak selects Flatpak
            (std_dir / "OrcaSlicer.conf").write_text("{}", encoding="utf-8")
            chosen, others = install_linux.detect_orca_data_dir(xdg_config_home=xdg_cfg, home=home)
            self.assertEqual(chosen, std_dir)
            self.assertEqual(others, [fp_dir])

            chosen_fp, _ = install_linux.detect_orca_data_dir(use_flatpak=True, xdg_config_home=xdg_cfg, home=home)
            self.assertEqual(chosen_fp, fp_dir)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux installer")
    def test_linux_installer_and_uninstaller_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            fake_orca = pathlib.Path(td) / "OrcaSlicer"
            (fake_orca / "system" / "Anycubic").mkdir(parents=True)
            orig_json = fake_orca / "system" / "Anycubic.json"
            orig_json.write_text('{"version":"old"}', encoding="utf-8")
            orig_marker = fake_orca / "system" / "Anycubic" / "original.txt"
            orig_marker.write_text("stock", encoding="utf-8")
            conf = fake_orca / "OrcaSlicer.conf"
            orig_conf = '{\n    "app": {\n        "use_printer_agents": false,\n        "last_print_action": "export_gcode"\n    }\n}\n'
            conf.write_text(orig_conf, encoding="utf-8")

            # Leftover of an older plugin version must be replaced, keeping granted permissions
            old_dir = fake_orca / "orca_plugins" / "anycubic_orca_plugin-2.0.7-py3-none-any.whl"
            old_dir.mkdir(parents=True)
            (old_dir / ".install_state.json").write_text(json.dumps({"permissions": {"threading": True}}), encoding="utf-8")

            # Install twice: second run must not overwrite the first backup
            for _ in range(2):
                r1 = self._run_linux_installer("--orca-data-dir", str(fake_orca))
                self.assertEqual(r1.returncode, 0, f"Install failed: {r1.stdout}\n{r1.stderr}")

            plug_dir = fake_orca / "orca_plugins" / WHEEL_PATH.name
            self.assertTrue((plug_dir / WHEEL_PATH.name).is_file())
            self.assertFalse(old_dir.exists())
            state = json.loads((plug_dir / ".install_state.json").read_text(encoding="utf-8"))
            self.assertTrue(state["enabled"])
            self.assertEqual(state["plugin_name"], "anycubic-orca-plugin")
            self.assertTrue(state["permissions"]["threading"])
            self.assertIn('"use_printer_agents": true', conf.read_text(encoding="utf-8"))
            self.assertIn('"last_print_action": "print_plate"', conf.read_text(encoding="utf-8"))

            k4 = json.loads((fake_orca / "system" / "Anycubic" / "machine" / "Anycubic Kobra 4 0.4 nozzle.json").read_text(encoding="utf-8"))
            self.assertEqual(k4["printer_agent"], "anycubic")
            self.assertEqual(k4["host_type"], "octoprint")
            self.assertFalse(orig_marker.exists())

            # Uninstall and verify cleanup + backup restore
            r2 = self._run_linux_uninstaller("--orca-data-dir", str(fake_orca))
            self.assertEqual(r2.returncode, 0, f"Uninstall failed: {r2.stdout}\n{r2.stderr}")
            self.assertFalse(plug_dir.exists())
            self.assertFalse((fake_orca / "orca_plugins" / "anycubic_oauth_bridge.py").exists())
            self.assertEqual(orig_json.read_text(encoding="utf-8"), '{"version":"old"}')
            self.assertEqual(orig_marker.read_text(encoding="utf-8"), "stock")
            self.assertFalse((fake_orca / "system" / "Anycubic" / "machine").exists())
            self.assertEqual(conf.read_text(encoding="utf-8"), orig_conf)
            self.assertFalse((fake_orca / "anycubic_plugin_backup").exists())

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux installer")
    def test_linux_update_keeps_cloud_sign_in_and_reset_settings(self):
        new_key = WHEEL_PATH.name[: -len(".whl")]

        def entry(version, token, prefix="anycubic_orca_plugin-"):
            return {
                "plugin_key": f"{prefix}{version}-py3-none-any",
                "plugin_version": version,
                "capability": "Agent",
                "capability_type": "printer-connection",
                "cap_config": {"cloud_token": token, "name": "Ż <S1> & 'x'", "list": []},
            }

        other = entry("1.0", "other", prefix="some_other_plugin-")
        cases = [
            ("2.0.9", [entry("2.0.10", "newer"), other, entry("2.0.9", "installed")], "installed"),
            (None, [entry("2.0.8", "old"), entry("2.0.10", "newest"), other, entry("2.0.9", "mid")], "newest"),
            (new_key.split("-")[1], [entry(new_key.split("-")[1], "same"), other], "same"),
        ]
        for installed, entries, expected in cases:
            with self.subTest(installed=installed), tempfile.TemporaryDirectory() as td:
                root = pathlib.Path(td) / "OrcaSlicer"
                plugins = root / "orca_plugins"
                plugins.mkdir(parents=True)
                if installed:
                    (plugins / f"anycubic_orca_plugin-{installed}-py3-none-any.whl").mkdir()
                cfg = plugins / "config.json"
                cfg.write_text(json.dumps({"config": entries}, ensure_ascii=False), encoding="utf-8")
                res = self._run_linux_installer("--orca-data-dir", str(root), "--skip-profiles")
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                after = json.loads(cfg.read_text(encoding="utf-8"))["config"]
                source = next(e for e in entries if e["cap_config"]["cloud_token"] == expected)
                want = {**source, "plugin_key": new_key}
                self.assertEqual(len(after), 2)
                self.assertIn(other, after)
                self.assertIn(want, after)

        # Verify --reset-settings and RESET_SETTINGS_OLDER_THAN
        with tempfile.TemporaryDirectory() as td:
            pkg = pathlib.Path(td) / "pkg"
            (pkg / "dist").mkdir(parents=True)
            for rel in (f"dist/{WHEEL_PATH.name}", "anycubic_oauth_bridge.py"):
                (pkg / rel).write_bytes((ROOT / rel).read_bytes())
            script = (ROOT / "install_linux.py").read_text(encoding="utf-8")
            line = 'RESET_SETTINGS_OLDER_THAN = ""'
            self.assertEqual(script.count(line), 1)
            current = new_key.split("-")[1]
            reset_cases = [
                ("2.0.10", [], "2.0.9", False),
                ("2.0.10", [], "2.0.10", True),
                ("2.0.10", [], "2.0.11", True),
                ("", ["--reset-settings"], "2.0.11", False),
                ("", ["--reset-settings"], current, False),
            ]
            for i, (limit, extra, version, kept) in enumerate(reset_cases):
                with self.subTest(limit=limit, extra=extra, version=version):
                    inst = pkg / "install_linux.py"
                    inst.write_text(script.replace(line, f'RESET_SETTINGS_OLDER_THAN = "{limit}"'), encoding="utf-8")
                    cfg = pathlib.Path(td) / f"orca{i}" / "orca_plugins" / "config.json"
                    cfg.parent.mkdir(parents=True)
                    cfg.write_text(json.dumps({"config": [entry(version, "t"), other]}), encoding="utf-8")
                    res = subprocess.run(
                        [sys.executable, str(inst), "--force", "--skip-profiles", "--orca-data-dir", str(cfg.parent.parent), *extra],
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                    after = json.loads(cfg.read_text(encoding="utf-8"))["config"]
                    self.assertIn(other, after)
                    self.assertEqual(len(after), 2 if kept else 1)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux XDG URI handlers")
    def test_linux_uri_handler_backup_restore_and_third_party_preservation(self):
        import install_linux

        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            fake_orca = base / "OrcaSlicer"
            xdg_cfg = base / "xdg_config"
            xdg_data = base / "xdg_data"
            xdg_cfg.mkdir()
            xdg_data.mkdir()

            # Pre-existing acnext handler + unrelated MIME entry; acnextcn is absent
            mimeapps = xdg_cfg / "mimeapps.list"
            mimeapps.write_text(
                "[Default Applications]\n"
                "text/html=firefox.desktop\n"
                "x-scheme-handler/acnext=anycubic-slicer-next.desktop\n"
                "\n"
                "[Added Associations]\n"
                "text/plain=gedit.desktop;\n",
                encoding="utf-8",
            )

            # Install 3 times -> idempotent and preserves original backup
            for _ in range(3):
                r = self._run_linux_installer(
                    "--orca-data-dir", str(fake_orca),
                    "--skip-profiles",
                    "--xdg-config-home", str(xdg_cfg),
                    "--xdg-data-home", str(xdg_data),
                )
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(
                    install_linux._read_mimeapps_default(mimeapps, "x-scheme-handler/acnext"),
                    "anycubic-orca-oauth-bridge.desktop",
                )
                self.assertEqual(
                    install_linux._read_mimeapps_default(mimeapps, "x-scheme-handler/acnextcn"),
                    "anycubic-orca-oauth-bridge.desktop",
                )

            desktop_file = xdg_data / "applications" / "anycubic-orca-oauth-bridge.desktop"
            self.assertTrue(desktop_file.is_file())
            desktop_text = desktop_file.read_text(encoding="utf-8")
            self.assertIn("anycubic_oauth_bridge.py", desktop_text)
            self.assertIn("%u", desktop_text)

            # Backup records original acnext handler and absent acnextcn
            bak_acnext = json.loads((fake_orca / "anycubic_plugin_backup" / "uri_acnext.json").read_text(encoding="utf-8"))
            self.assertTrue(bak_acnext["had_mimeapps_entry"])
            self.assertEqual(bak_acnext["prev_handler"], "anycubic-slicer-next.desktop")
            bak_cn = json.loads((fake_orca / "anycubic_plugin_backup" / "uri_acnextcn.json").read_text(encoding="utf-8"))
            self.assertFalse(bak_cn["had_mimeapps_entry"])

            # Uninstall restores acnext, removes acnextcn & .desktop, keeps unrelated entries
            r = self._run_linux_uninstaller(
                "--orca-data-dir", str(fake_orca),
                "--skip-profiles",
                "--xdg-config-home", str(xdg_cfg),
                "--xdg-data-home", str(xdg_data),
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(
                install_linux._read_mimeapps_default(mimeapps, "x-scheme-handler/acnext"),
                "anycubic-slicer-next.desktop",
            )
            self.assertIsNone(install_linux._read_mimeapps_default(mimeapps, "x-scheme-handler/acnextcn"))
            self.assertEqual(
                install_linux._read_mimeapps_default(mimeapps, "text/html"),
                "firefox.desktop",
            )
            self.assertIn("[Added Associations]", mimeapps.read_text(encoding="utf-8"))
            self.assertFalse(desktop_file.exists())

            # Second uninstall is a harmless no-op
            r2 = self._run_linux_uninstaller(
                "--orca-data-dir", str(fake_orca),
                "--skip-profiles",
                "--xdg-config-home", str(xdg_cfg),
                "--xdg-data-home", str(xdg_data),
            )
            self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
            self.assertEqual(
                install_linux._read_mimeapps_default(mimeapps, "x-scheme-handler/acnext"),
                "anycubic-slicer-next.desktop",
            )

            # Third-party change after install must be left untouched on uninstall
            self._run_linux_installer(
                "--orca-data-dir", str(fake_orca),
                "--skip-profiles",
                "--xdg-config-home", str(xdg_cfg),
                "--xdg-data-home", str(xdg_data),
            )
            install_linux._write_mimeapps_default(mimeapps, "x-scheme-handler/acnext", "third-party.desktop")
            self._run_linux_uninstaller(
                "--orca-data-dir", str(fake_orca),
                "--skip-profiles",
                "--xdg-config-home", str(xdg_cfg),
                "--xdg-data-home", str(xdg_data),
            )
            self.assertEqual(
                install_linux._read_mimeapps_default(mimeapps, "x-scheme-handler/acnext"),
                "third-party.desktop",
            )

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux OAuth bridge")
    def test_linux_oauth_bridge_delivers_and_forwards(self):
        import os
        import time
        import anycubic_oauth_bridge
        from anycubic_orca_plugin.cloud import OAuthCallbackServer

        received = []
        srv = OAuthCallbackServer(
            expected_state="ac_slicer_next",
            on_code=lambda raw: received.append(raw),
            port=0,
            timeout_sec=10.0,
        )
        port = srv.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                base = pathlib.Path(td)
                backup_dir = base / "backup"
                backup_dir.mkdir()
                xdg_data = base / "xdg_data"
                apps_dir = xdg_data / "applications"
                apps_dir.mkdir(parents=True)

                # Create a mock previous handler script + .desktop entry
                out_file = base / "forwarded.txt"
                mock_handler = base / "prev handler.sh"
                mock_handler.write_text(f'#!/usr/bin/env sh\nprintf "%s" "$1" > "{out_file}"\n', encoding="utf-8")
                mock_handler.chmod(0o755)
                (apps_dir / "prev-app.desktop").write_text(
                    "[Desktop Entry]\n"
                    "Type=Application\n"
                    "Name=Prev App\n"
                    f'Exec="{mock_handler}" %u\n',
                    encoding="utf-8",
                )
                (backup_dir / "uri_acnext.json").write_text(
                    json.dumps({"scheme": "acnext", "prev_handler": "prev-app.desktop"}),
                    encoding="utf-8",
                )

                # 1. Login callback delivered to OrcaSlicer listener -> NOT forwarded
                cb_url = f"http://127.0.0.1:{port}/callback"
                login_uri = "acnext://login?code=LIN_CODE_42&state=ac_slicer_next"
                rc = anycubic_oauth_bridge.main(["--backup-dir", str(backup_dir), "--callback-url", cb_url, login_uri])
                self.assertEqual(rc, 0)
                deadline = time.time() + 3.0
                while time.time() < deadline and not received:
                    time.sleep(0.02)
                self.assertEqual(received, [login_uri])
                self.assertFalse(out_file.exists())

                # 2. Non-login URI forwarded to previous .desktop handler (with spaces in path)
                other_uri = "acnext://open?model=123"
                with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(xdg_data)}):
                    rc2 = anycubic_oauth_bridge.main(["--backup-dir", str(backup_dir), "--callback-url", cb_url, other_uri])
                self.assertEqual(rc2, 0)
                deadline = time.time() + 3.0
                while time.time() < deadline and not out_file.is_file():
                    time.sleep(0.02)
                self.assertTrue(out_file.is_file())
                self.assertEqual(out_file.read_text(encoding="utf-8"), other_uri)
        finally:
            srv.stop()

    def test_linux_release_tarball_contents_and_modes(self):
        import tarfile
        import build_wheel

        tar_path = ROOT / "dist" / f"AnycubicOrcaPlugin-{build_wheel.VERSION}-linux.tar.gz"
        if not tar_path.is_file():
            whl = build_wheel.build_wheel()
            tar_path = build_wheel.build_linux_release_tarball(whl)
        self.assertTrue(tar_path.is_file())

        top = f"AnycubicOrcaPlugin-{build_wheel.VERSION}-linux"
        with tarfile.open(tar_path, "r:gz") as tf:
            members = {m.name: m for m in tf.getmembers()}
            for name in build_wheel.LINUX_RELEASE_FILES:
                key = f"{top}/{name}"
                self.assertIn(key, members)
                if name in build_wheel.LINUX_EXECUTABLE_FILES:
                    self.assertEqual(members[key].mode & 0o777, 0o755, f"{name} must be executable")
            self.assertIn(f"{top}/dist/{WHEEL_PATH.name}", members)
            self.assertIn(f"{top}/profiles/Anycubic.json", members)

    def test_http_open_audits_host_only_not_dynamic_query_urls(self):
        import http.server
        import threading
        import urllib.request
        from anycubic_orca_plugin.cloud import http_open

        class _H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, *args):
                return

        srv = http.server.HTTPServer(("127.0.0.1", 0), _H)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.handle_request, daemon=True)
        t.start()

        seen_urllib = []
        seen_hosts = []

        def _hook(event, args):
            if event == "urllib.Request":
                seen_urllib.append(args)
            elif event == "http.client.connect":
                seen_hosts.append(args[1])

        # Audit hooks cannot be removed, so gate recording on a local flag
        active = True

        def _guarded_hook(event, args):
            if active:
                _hook(event, args)

        sys.addaudithook(_guarded_hook)
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/ctrl?ts=1798164278484&nonce=CBUVON&sign=deadbeef&did=orca-plugin",
                data=b"",
                headers={"Content-Length": "0"},
                method="POST",
            )
            with http_open(req, timeout=3.0) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(json.loads(resp.read().decode("utf-8")), {"ok": True})
        finally:
            active = False
            srv.server_close()

        self.assertEqual(seen_urllib, [], "http_open must never trigger urllib.Request with full query URLs")
        self.assertEqual(seen_hosts, ["127.0.0.1"])

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux installer")
    def test_linux_upgrade_collapses_stale_ctrl_url_grants(self):
        with tempfile.TemporaryDirectory() as td:
            fake_orca = pathlib.Path(td) / "OrcaSlicer"
            old_dir = fake_orca / "orca_plugins" / "anycubic_orca_plugin-2.0.14-py3-none-any.whl"
            old_dir.mkdir(parents=True)
            (old_dir / ".install_state.json").write_text(
                json.dumps({
                    "permissions": {
                        "network_http": [
                            "https://cloud-universe.anycubic.com",
                            "http://192.168.86.45:18910/info",
                            "http://192.168.86.45:18910/ctrl?ts=1&nonce=a&sign=x&did=orca-plugin",
                            "http://192.168.86.45:18910/ctrl?ts=2&nonce=b&sign=y&did=orca-plugin",
                        ],
                        "threading": True,
                    }
                }),
                encoding="utf-8",
            )
            r = self._run_linux_installer("--orca-data-dir", str(fake_orca), "--skip-profiles")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            state = json.loads(
                (fake_orca / "orca_plugins" / WHEEL_PATH.name / ".install_state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(
                state["permissions"]["network_http"],
                ["https://cloud-universe.anycubic.com", "192.168.86.45"],
            )


if __name__ == "__main__":
    unittest.main()
