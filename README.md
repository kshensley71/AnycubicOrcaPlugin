# Anycubic Plugin for OrcaSlicer 2.5+

Unofficial native Python plugin (`.whl`, no OrcaSlicer rebuild, no `pip` dependencies) that adds **Anycubic** printer support to the official **OrcaSlicer 2.5+**.

> This is an independent community project. It is not affiliated with or endorsed by Anycubic.

## Features
1. **`PrinterAgent` (`id="anycubic"`)**
   - LAN printer discovery (SSDP `239.255.255.250:1900`, `ST: ac:3dprinter:all` + `:18910/info` probe).
   - LAN connection over HTTP/AES-128-CBC + MQTT-over-TLS (`:9883`), with telemetry translated to OrcaSlicer's `push_status` format (temperatures, progress, layers, fans, light, ACE Pro / Dual-ACE slots, external spool).
   - LAN printing (`POST /gcode_upload` + `print:start`, ACE slot mapping, calibration options).
   - Anycubic Cloud mode (open-source REST API client for the `EN` and `CN` regions).
2. **`Anycubic Workbench` tab**: print preview and control, temperatures, fan, light, axis moves, ACE Pro + filament drying and flush volume, calibration, print assist, printer file manager, Cloud printer list, camera.
   Everything on the Dashboard and Motion tabs works over LAN and Cloud, except functions Anycubic Cloud has no command for (Z-offset, air purifier, G-code console, printer storage). Those are hidden while a Cloud printer is active; AI failure detection is the opposite, a Cloud-only setting. Buttons that make no sense in the current state (Start while running, Stop while stopped, motion during a print) are disabled. Over Cloud, X/Y and Z are homed separately, so the Home button in OrcaSlicer's Device tab homes X/Y only. Extrude and Retract over Cloud run the printer's own routine: it heats the nozzle and sets the length itself.
3. **Build plate models and textures** for Kobra 4 / X / S1 / S1 Max / 3 / 3 V2 / 3 Max.
4. **Anycubic profile pack** (`profiles/`) bound to `"printer_agent": "anycubic"`, including Kobra 3 V2 and Kobra 3 Max V2.

## Anycubic Cloud sign-in
Sign-in works only through the browser ("Sign In with Browser"). After you sign in, Anycubic redirects to an `acnext://login?code=...` link. The installer registers a handler for `acnext://` and `acnextcn://` — in `HKCU\Software\Classes` via [`anycubic_oauth_bridge.vbs`](anycubic_oauth_bridge.vbs) on Windows, or in `~/.local/share/applications/anycubic-orca-oauth-bridge.desktop` + `~/.config/mimeapps.list` via [`anycubic_oauth_bridge.py`](anycubic_oauth_bridge.py) on Linux — which passes the code to the plugin (`127.0.0.1:18923`). Other links go to the previously registered program (e.g. AnycubicSlicer Next).

## Installation (Windows)
Download `AnycubicOrcaPlugin-<version>.zip` from Releases, extract it and follow [INSTALL.txt](INSTALL.txt):
- install: `Install-AnycubicPlugin.bat`
- uninstall: `Uninstall-AnycubicPlugin.bat`

On the first run the installer makes a backup:

| What | Where the backup is kept |
|---|---|
| `HKCU\Software\Classes\acnext`, `acnextcn` | `HKCU\Software\AnycubicOrcaPlugin` (the whole key, or a note that it did not exist) |
| `system\Anycubic.json` + `system\Anycubic\` | `%APPDATA%\OrcaSlicer\anycubic_plugin_backup\` |
| `use_printer_agents`, `last_print_action` in `OrcaSlicer.conf` | `%APPDATA%\OrcaSlicer\anycubic_plugin_backup\conf_*.prev` |

Reinstalling (including updates) never overwrites an existing backup and keeps the plugin settings, including the Cloud sign-in. Uninstalling restores the backup, deletes it, and removes the plugin's entries from `orca_plugins\config.json` (including the Cloud session). A registry key changed in the meantime by another program is left untouched.

`Install-AnycubicPlugin.ps1` options: `-Uninstall`, `-ResetSettings` (install with empty plugin settings; also works with the `.bat`), `-SkipProfiles`, `-SkipUriHandler`, `-Force` (skip the "OrcaSlicer is running" check), `-OrcaDataDir <folder>`.

## Installation (Linux)
Works with **AppImage**, **native packages**, and **Flatpak** (`com.orcaslicer.OrcaSlicer` / `io.github.softfever.OrcaSlicer`) builds of OrcaSlicer 2.5+.

Download `AnycubicOrcaPlugin-<version>-linux.tar.gz` from Releases, extract it and follow [INSTALL-LINUX.txt](INSTALL-LINUX.txt):
- install: `./install-linux.sh`
- uninstall: `./uninstall-linux.sh`

On the first run the installer auto-detects your OrcaSlicer data folder (`~/.config/OrcaSlicer`, or the Flatpak folder `~/.var/app/com.orcaslicer.OrcaSlicer/config/OrcaSlicer`) and makes a backup:

| What | Where the backup is kept |
|---|---|
| `x-scheme-handler/acnext`, `acnextcn` in `~/.config/mimeapps.list` | `<OrcaDataDir>/anycubic_plugin_backup/uri_*.json` |
| `system/Anycubic.json` + `system/Anycubic/` | `<OrcaDataDir>/anycubic_plugin_backup/` |
| `use_printer_agents`, `last_print_action` in `OrcaSlicer.conf` | `<OrcaDataDir>/anycubic_plugin_backup/conf_*.prev` |

Just like on Windows, reinstalling or updating never overwrites an existing backup and preserves plugin settings and Cloud sign-in. Uninstalling restores the backup, removes `anycubic-orca-oauth-bridge.desktop`, deletes the backup, and clears the plugin's entries from `orca_plugins/config.json`. A URI handler changed in the meantime by another program is left untouched.

`install-linux.sh` / `install_linux.py` options: `--uninstall`, `--reset-settings` (install with empty plugin settings), `--flatpak` (target the Flatpak data folder), `--skip-profiles`, `--skip-uri-handler`, `--register-uri-handler`, `--force` (skip the "OrcaSlicer is running" check), `--orca-data-dir <folder>`.

The `.whl` alone can also be installed from OrcaSlicer's plugin manager, but then Cloud sign-in does not work (the `acnext://` handler is not registered).

## Development

```bash
python3 build_wheel.py                      # dist/*.whl + Windows .zip + Linux .tar.gz
python3 -m unittest discover -s tests -v    # unit tests (platform-specific installer tests run on their OS)
```

- The version is defined in `anycubic_orca_plugin/__init__.py` (`__version__`). When changing it, also update `$PluginVersion` in `Install-AnycubicPlugin.ps1`, `PLUGIN_VERSION` in `install_linux.py`, `pyproject.toml` and `AGENT_VERSION` in `printer_agent.py`; `build_wheel.py` stops if either installer version does not match.
- The profiles in `profiles/` can be refreshed from an OrcaSlicer source tree:
  `ANYCUBIC_PROFILES_SRC=<OrcaSlicer>/resources/profiles python3 build_wheel.py`
- Vendored libraries in `anycubic_orca_plugin/_vendor/` (paho-mqtt, pyaes) keep their own licenses in `_vendor/LICENSES/`.

License: AGPL-3.0-or-later.
