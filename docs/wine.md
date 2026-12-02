# Windows Applications under Wine and Proton

Linda supports running 32-bit and 64-bit Windows applications under unmodified upstream Wine (11.0+ WoW64), Steam Proton, Lutris, Heroic, Bottles, and custom Wine runners on both X11 and Wayland.

All Wine integration is implemented externally to Wine (zero Wine source patches) using cross-compiled Windows PE helpers (`linda_wine_bridge64.exe`, `linda_wine_helper32.exe`, `linda_hook{64,32}.dll`, `linda_browse{64,32}.dll`, `linda_ncalrpc_host{64,32}.exe`, and `nvdaControllerClient{64,32}.dll`) communicating with Linda over an authenticated loopback TCP bridge (`127.0.0.1`) discovered via `$XDG_RUNTIME_DIR/linda/wine-bridge.json`.

## Supported Capabilities

- **32-bit and 64-bit Accessibility (MSAA / `IAccessible` / `IAccessible2` / UIA):** Focus tracking, Win32 standard control enrichment, menus, alerts, live regions, text navigation (`TextInfo` char/word/line/paragraph and caret/selection tracking), and per-executable `AppModule` / architecture identification.
- **Browse Mode (`WineBuffer`):** Document and web-view navigation inside Windows applications (UIA `Document`/`TextPattern`, `MSHTML`, and `IAccessible2` documents), quick navigation keys, Elements List, forms/focus mode, and table navigation.
- **NVDA Controller Client (v1–v3, 32-bit and 64-bit):** Full support for `nvdaController_testIfRunning`, `speakText`, `cancelSpeech`, `brailleMessage`, `speakSsml`, `setOnSsmlMarkReachedCallback`, `isSpeaking`, and `getProcessId`. Both application-bundled `nvdaControllerClient{32,64}.dll` (via in-prefix `ncalrpc` endpoint `NvdaCtlr.<session>.<desktop>`) and unbundled applications loading system-installed DLLs are supported. While Linda is running, `linda_ncalrpc_host{64,32}.exe` also exposes NVDA's hidden `wxWindowClassNR` / `"NVDA"` window and sets `SPI_SETSCREENREADER` on the interactive desktop so screen-reader libraries such as Tolk detect Linda automatically.
- **X11 and Wayland:** Works seamlessly on X11 and Wayland (using `linda-keyd` for keyboard input and compositor window tracking).

## Automatic Fresh-Prefix Activation (Zero Configuration)

When Linda is running, its background discovery service automatically detects active Wine prefixes and attaches accessibility and Controller Client support without requiring per-application configuration or prior `wineboot`:

1. Scans same-UID `/proc` processes (`wineserver`, `wine`, `wine64`, `wine-preloader`, Proton/Lutris/Bottles launchers) and verifies live `/tmp/.wine-<uid>/server-*` sockets, prioritizing the currently focused X11 or Wayland window.
2. Matches the exact Wine runner (`WINELOADER`, `WINESERVER`, `LD_LIBRARY_PATH`, `WINEPREFIX`, or `STEAM_COMPAT_DATA_PATH/pfx`) and prefix architecture (`win64` WoW64 vs `win32`).
3. Atomically stages `nvdaControllerClient64.dll`, `nvdaControllerClient32.dll`, and architecture-matched `nvdaControllerClient.dll` into `drive_c/windows/system32` and `drive_c/windows/syswow64` (never overwriting pre-existing third-party DLLs).
4. Spawns `linda_wine_bridge64.exe` (which spawns `linda_wine_helper32.exe` for 32-bit hooks) and `linda_ncalrpc_host{64,32}.exe --stdin-eof` inside the prefix, deduplicating against already-connected sessions.

Both launch orders work automatically: you can start Linda first and then launch your Windows application, or start Linda while a Windows application is already running.

## Single-Step Prefix Setup (`linda --setup-wine`)

For environments where automatic host discovery cannot enter a container mount namespace (such as Steam `pressure-vessel`), or when you want prefix-level `SERVICE_AUTO_START` activation and `system32`/`syswow64` DLL shims pre-installed, run:

```sh
linda --setup-wine /path/to/prefix
```

Or equivalently:

```sh
linda --setup-wine --wine-prefix /path/to/prefix
```

If no prefix is specified, Linda uses `$STEAM_COMPAT_DATA_PATH/pfx`, `$WINEPREFIX`, or `~/.wine`.

`linda --setup-wine` is headless-safe (works without an X11/Wayland display and does not disturb a running Linda instance) and idempotent:

- Initializes the prefix with `wineboot --init` if not yet initialized.
- Stages bridge/controller PE binaries into `drive_c/Program Files/Linda/`.
- Stages `nvdaControllerClient{64,32}.dll` and unsuffixed `nvdaControllerClient.dll` into `system32` (64-bit) and `syswow64` (32-bit), or `system32` (32-bit) on `win32` prefixes.
- Registers `LindaNcalrpcHost` (and `LindaWineBridge` on 64-bit/WoW64 prefixes) as `SERVICE_AUTO_START` Windows services so `services.exe` starts them automatically whenever any `.exe` launches in the prefix.
- Records the prefix in `$XDG_STATE_HOME/linda/wine-prefixes.json` so Linda mirrors active `wine-bridge.json` descriptors into `drive_c/ProgramData/Linda/wine-bridge.json` (`0600`) for isolated containers.

> **Note on `services.exe` environment isolation:** Wine's `services.exe` launches `SERVICE_AUTO_START` services (`LindaWineBridge` and `LindaNcalrpcHost`) in a clean environment that does not inherit host environment variables (`LINDA_WINE_BRIDGE_INFO`, `XDG_RUNTIME_DIR`, or `WINE_HOST_XDG_RUNTIME_DIR`). For this reason, `SERVICE_AUTO_START` reads `C:\ProgramData\Linda\wine-bridge.json`, which Linda and `linda --wine-exec` automatically mirror with mode `0600` whenever active bridge info is available.

Additional flags:

- `--wine-loader PATH`: Specify a custom `wine` or Proton executable.
- `--no-shims`: Skip installing `nvdaControllerClient` shims in `system32`/`syswow64`.
- `--no-services`: Skip registering `SERVICE_AUTO_START` registry services.
- `--json`: Print machine-readable JSON status output.
- `--unsetup-wine [PATH]`: Cleanly remove Linda's services, staged binaries, and Linda-owned DLL shims from the prefix.

> **Note on pure `win32` (`WINEARCH=win32`) prefixes:** Pure 32-bit-only prefixes cannot execute 64-bit PE binaries (`linda_wine_bridge64.exe`). In `win32` prefixes, Linda activates 32-bit `linda_ncalrpc_host32.exe` and `nvdaControllerClient32.dll` / `nvdaControllerClient.dll`. Use default 64-bit/WoW64 prefixes (Wine 11.0 default) for full 32-bit + 64-bit UI/MSAA/UIA/Browse Mode coverage.

## Steam Proton and `pressure-vessel`

Steam runs Proton games inside a `pressure-vessel` (`bwrap`) container whose `/tmp` and `$XDG_RUNTIME_DIR` may be isolated from the host. Linda provides two complementary mechanisms:

### Option A: Steam Launch Options (`linda --wine-exec`)

Set the game's Steam Launch Options to:

```sh
linda --wine-exec %command%
```

`linda --wine-exec` runs on the host immediately before `pressure-vessel` enters the container and:

1. Exposes `$XDG_RUNTIME_DIR/linda` read-only inside the container via `PRESSURE_VESSEL_FILESYSTEMS_RO`.
2. Sets `WINE_HOST_XDG_RUNTIME_DIR` so the Wine bridge locates the host's `wine-bridge.json` (and sets `WINELOADER` if `--wine-loader` is passed).
3. Stages Linda's Wine PE binaries (and `nvdaControllerClient` shims if the prefix is initialized) into `drive_c/Program Files/Linda/` (or `$XDG_CACHE_HOME/linda/wine-bin` on a brand-new prefix) without spawning Wine on the host, prepends them to `WINEPATH`, and sets `PROTON_REMOTE_DEBUG_CMD` (unless already set) so Proton launches `linda_wine_bridge64.exe --system --with-ncalrpc` (or `linda_ncalrpc_host32.exe --system` on `win32`) inside the container with its own Wine binary.
4. Mirrors the active `wine-bridge.json` (`LINDA_WINE_BRIDGE_INFO` first, then `$XDG_RUNTIME_DIR/linda/wine-bridge.json`) with mode `0600` into the target prefix's `drive_c/ProgramData/Linda/wine-bridge.json` so both `PROTON_REMOTE_DEBUG_CMD` helpers and `SERVICE_AUTO_START` services connect cleanly inside isolated containers.

### Option B: Prefix Setup (`linda --setup-wine`)

Run single-step setup once against the game's `compatdata/<appid>/pfx` prefix:

```sh
linda --setup-wine \
  --wine-prefix ~/.local/share/Steam/steamapps/compatdata/<APPID>/pfx \
  --wine-loader ~/.local/share/Steam/steamapps/common/"Proton - Experimental"/files/bin/wine
```

When Linda runs on the host, it mirrors `wine-bridge.json` into `drive_c/ProgramData/Linda/wine-bridge.json` (`0600`), and the prefix's `SERVICE_AUTO_START` services automatically start the bridge and fall back to `C:\ProgramData\Linda\wine-bridge.json` inside the container if `$XDG_RUNTIME_DIR` is not shared.

## Lutris, Heroic, Bottles, and Custom Runners

- **Host-managed prefixes:** Automatic discovery reads the live `wineserver` and runner environment (`WINELOADER`, `WINESERVER`, `LD_LIBRARY_PATH`, `WINEPREFIX`), so Lutris, Heroic, Bottles, and custom Wine builds work automatically without launching a conflicting `wineserver` version.
- **Explicit setup:** Pass `--wine-prefix` and `--wine-loader` to `linda --setup-wine`, or wrap the launcher command with `linda --wine-exec --wine-prefix <PREFIX> -- <COMMAND>`.

## Environment Variables

- `LINDA_WINE_DIR` / `LINDA_WINE_BIN_DIR`: Override the directory containing Linda's Wine PE binaries (`bin/`, `bin64/`, `bin32/`). Setting either to an empty string (`""`) disables Wine PE asset resolution.
- `LINDA_WINE_BRIDGE=off`: Disable Linda's Wine bridge TCP server and discovery completely.
- `LINDA_WINE_BRIDGE_INFO`: Explicit path to `wine-bridge.json` (used for isolated test sessions; automatically disables host prefix discovery unless `LINDA_WINE_FORCE_DISCOVERY=1`).
- `LINDA_WINE_DISABLE_DISCOVERY=1`: Disable automatic host-side prefix discovery while keeping the Wine bridge server active (useful when testing `--setup-wine` `SERVICE_AUTO_START` in isolation).
- `LINDA_WINE_FORCE_DISCOVERY=1`: Force automatic prefix discovery even when `LINDA_WINE_BRIDGE_INFO` is set.
- `WINE_HOST_XDG_RUNTIME_DIR`: Host `$XDG_RUNTIME_DIR` forwarded into containerized Wine/Proton environments.

## Troubleshooting

- **Check discovery logs:** Run Linda with `--debug-logging` and inspect `~/.local/state/linda/nvda.log` for `"Wine discovery:"` or `"Wine bridge"` entries. (User keystrokes and auth tokens are never logged.)
- **Verify PE assets:** Ensure `build/wine/bin/` (in a source checkout, built via `make -C wine all`) or `$LINDA_WINE_DIR/bin/` contains `linda_wine_bridge64.exe`, `linda_wine_helper32.exe`, `linda_hook{64,32}.dll`, `linda_browse{64,32}.dll`, `linda_ncalrpc_host{64,32}.exe`, and `nvdaControllerClient{64,32}.dll`.
- **Container mount isolation:** If `nvda.log` notes `"runs in an isolated mount namespace"`, use `linda --wine-exec %command%` or `linda --setup-wine <prefix>`.
- **Stale prefix services:** Run `linda --unsetup-wine <prefix>` and then `linda --setup-wine <prefix>` to refresh staged binaries and service entries.

## Developer Reference

- Cross-compile PE artifacts: `nix develop . -c make -C wine all`
- Host Python integration: `source/linuxPlatform/wine/` (`paths.py`, `discovery.py`, `setup.py`, `server.py`, `controller.py`, `manager.py`, `arbitrator.py`, `vbuf.py`, `protocol.py`)
- `NVDAObject` backend: `source/NVDAObjects/Wine/`
- Test suites: `tests/linux/test_wine_ipc.py`, `tests/linux/test_wine_controller.py`, `tests/linux/test_wine_a11y.py`, `tests/linux/test_wine_browse.py`, `tests/linux/test_wine_seamless.py`
