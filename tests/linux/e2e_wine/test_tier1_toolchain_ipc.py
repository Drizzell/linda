"""Tier 1 E2E tests for Features F1 (Wine/MinGW toolchain) and F2 (Wine <-> Linux IPC)."""

from __future__ import annotations

import json
import mmap
import os
import re
import shutil
import socket
import stat
import struct
import subprocess
import time
from pathlib import Path
from typing import Any

import harness

from . import build_apps, wine_session

SESSION_CONFIG = harness.HERE / "fixtures" / "sessionConfig" / "nvda.ini"
STARTUP_BOUND = 60.0
WINE_VERSION_RE = re.compile(r"wine-(\d+)\.(\d+)")
CONTROLLER_EXPORTS = (
	"nvdaController_testIfRunning",
	"nvdaController_speakText",
	"nvdaController_cancelSpeech",
	"nvdaController_brailleMessage",
	"nvdaController_speakSsml",
	"nvdaController_setOnSsmlMarkReachedCallback",
	"nvdaController_getProcessId",
	"nvdaController_isSpeaking",
)
SOUND_PROGRAMS = (
	"pactl",
	"pacat",
	"paplay",
	"aplay",
	"arecord",
	"espeak",
	"espeak-ng",
	"spd-say",
	"speech-dispatcher",
	"orca",
)


def _make_temp_xdg_runtime(tmp_path: Path) -> Path:
	xdg_run = tmp_path / "xdg"
	xdg_run.mkdir(mode=0o700, exist_ok=True)
	host_xdg = os.environ.get("XDG_RUNTIME_DIR", "")
	wayland_display = os.environ.get("WAYLAND_DISPLAY", "")
	if host_xdg and wayland_display and not os.path.isabs(wayland_display):
		host_sock = Path(host_xdg) / wayland_display
		dst_sock = xdg_run / wayland_display
		if host_sock.exists() and not dst_sock.exists():
			dst_sock.symlink_to(host_sock)
	return xdg_run


def _wait_for_bridge_info(
	info_path: Path, launch: harness.Launch, timeout: float = STARTUP_BOUND
) -> dict[str, Any]:
	deadline = time.monotonic() + timeout
	while not info_path.is_file():
		assert launch.process.poll() is None, f"Linda exited early:\n{launch.describe()}"
		assert time.monotonic() < deadline, f"Timed out waiting for {info_path}\n{launch.describe()}"
		time.sleep(0.05)
	return json.loads(info_path.read_text(encoding="utf-8"))


def _encode_frame(msg: dict[str, Any]) -> bytes:
	payload = json.dumps(msg, allow_nan=False).encode("utf-8")
	return struct.pack("<I", len(payload)) + payload


def _read_exact(sock: socket.socket, size: int) -> bytes:
	chunks: list[bytes] = []
	remaining = size
	while remaining > 0:
		chunk = sock.recv(remaining)
		if not chunk:
			raise EOFError("Socket closed while reading frame")
		chunks.append(chunk)
		remaining -= len(chunk)
	return b"".join(chunks)


def _read_frame(sock: socket.socket) -> dict[str, Any]:
	header = _read_exact(sock, 4)
	(length,) = struct.unpack("<I", header)
	body = _read_exact(sock, length)
	return json.loads(body.decode("utf-8"))


def _build_wine_ipc_bins(out_dir: Path) -> Path:
	proc = subprocess.run(
		["make", "-C", str(build_apps.ROOT / "wine"), f"BUILD_DIR={out_dir}", "all"],
		capture_output=True,
		text=True,
		timeout=120,
		check=False,
	)
	assert proc.returncode == 0, f"wine/Makefile build failed:\n{proc.stdout}\n{proc.stderr}"
	return out_dir


def _compile_minimal_pe(gcc: Path, mcf_lib: Path, src_path: Path, out_exe: Path) -> None:
	proc = subprocess.run(
		[
			str(gcc),
			"-O2",
			"-Wall",
			"-Wextra",
			"-mconsole",
			"-static",
			f"-L{mcf_lib}",
			str(src_path),
			"-o",
			str(out_exe),
		],
		capture_output=True,
		text=True,
		timeout=60,
		check=False,
	)
	assert proc.returncode == 0, f"MinGW compile failed:\n{proc.stdout}\n{proc.stderr}"


def _parse_pe_exports(objdump: str, dll_path: Path) -> list[str]:
	proc = subprocess.run(
		[objdump, "-p", str(dll_path)],
		capture_output=True,
		text=True,
		timeout=20,
		check=True,
	)
	exports: list[str] = []
	in_table = False
	for line in proc.stdout.splitlines():
		stripped = line.strip()
		if "[Ordinal/Name Pointer] Table" in stripped:
			in_table = True
			continue
		if in_table:
			if not stripped:
				break
			if stripped.startswith("["):
				name = stripped.split()[-1]
				if name:
					exports.append(name)
	return exports


def _fnv1a_64(data: bytes) -> str:
	h = 14695981039346656037
	for byte in data:
		h ^= byte
		h = (h * 1099511628211) & 0xFFFFFFFFFFFFFFFF
	return f"{h:016x}"


# T1-F1-01
def test_devShellProvidesWineAndMingwToolchains(wine_toolchain: build_apps.Toolchain) -> None:
	assert wine_toolchain.wine.is_file() and os.access(wine_toolchain.wine, os.X_OK)
	assert wine_toolchain.wineserver.is_file() and os.access(wine_toolchain.wineserver, os.X_OK)
	assert wine_toolchain.wineboot.is_file() and os.access(wine_toolchain.wineboot, os.X_OK)
	assert wine_toolchain.mingw64 is not None
	assert wine_toolchain.mingw32 is not None
	assert wine_toolchain.mingw64.gcc.is_file() and os.access(wine_toolchain.mingw64.gcc, os.X_OK)
	assert wine_toolchain.mingw32.gcc.is_file() and os.access(wine_toolchain.mingw32.gcc, os.X_OK)

	for tool in (
		"wine",
		"wineserver",
		"wineboot",
		"x86_64-w64-mingw32-gcc",
		"i686-w64-mingw32-gcc",
		"x86_64-w64-mingw32-objdump",
		"i686-w64-mingw32-objdump",
		"make",
	):
		assert shutil.which(tool), f"Required tool {tool!r} missing from PATH"

	ver = subprocess.run(
		[str(wine_toolchain.wine), "--version"],
		capture_output=True,
		text=True,
		timeout=15,
		check=True,
	)
	match = WINE_VERSION_RE.search(ver.stdout)
	assert match is not None, f"Unexpected wine --version output: {ver.stdout!r}"
	major = int(match.group(1))
	assert major >= 11, f"Expected Wine >= 11.0 WoW64, got {ver.stdout.strip()!r}"

	leaked_sound = [prog for prog in SOUND_PROGRAMS if shutil.which(prog)]
	assert not leaked_sound, f"Sound/speech programs leaked onto PATH: {leaked_sound}"


# T1-F1-02
def test_compileAndRun32BitPeBinaryInWine(
	wine_toolchain: build_apps.Toolchain,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	assert wine_toolchain.mingw32 is not None
	src = tmp_path / "hello32.c"
	src.write_text(
		'#include <stdio.h>\nint main(void) { puts("LINDA_PE32_OK"); return 0; }\n',
		encoding="utf-8",
	)
	exe = tmp_path / "hello32.exe"
	_compile_minimal_pe(wine_toolchain.mingw32.gcc, wine_toolchain.mingw32.mcf_lib, src, exe)

	header = subprocess.run(
		["i686-w64-mingw32-objdump", "-f", str(exe)],
		capture_output=True,
		text=True,
		timeout=15,
		check=True,
	).stdout
	assert "pei-i386" in header, f"Expected PE32 (pei-i386), got:\n{header}"

	env = wine_session.build_wine_env(wine_prefix)
	proc = subprocess.run(
		[str(wine_toolchain.wine), str(exe)],
		env=env,
		capture_output=True,
		text=True,
		timeout=30,
		check=False,
	)
	assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
	assert "LINDA_PE32_OK" in proc.stdout


# T1-F1-03
def test_compileAndRun64BitPeBinaryInWine(
	wine_toolchain: build_apps.Toolchain,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	assert wine_toolchain.mingw64 is not None
	src = tmp_path / "hello64.c"
	src.write_text(
		'#include <stdio.h>\nint main(void) { puts("LINDA_PE64_OK"); return 0; }\n',
		encoding="utf-8",
	)
	exe = tmp_path / "hello64.exe"
	_compile_minimal_pe(wine_toolchain.mingw64.gcc, wine_toolchain.mingw64.mcf_lib, src, exe)

	header = subprocess.run(
		["x86_64-w64-mingw32-objdump", "-f", str(exe)],
		capture_output=True,
		text=True,
		timeout=15,
		check=True,
	).stdout
	assert "pei-x86-64" in header, f"Expected PE32+ (pei-x86-64), got:\n{header}"

	env = wine_session.build_wine_env(wine_prefix)
	proc = subprocess.run(
		[str(wine_toolchain.wine), str(exe)],
		env=env,
		capture_output=True,
		text=True,
		timeout=30,
		check=False,
	)
	assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
	assert "LINDA_PE64_OK" in proc.stdout


# T1-F1-04
def test_buildRulesProduceBridgeAndControllerArtifacts(
	wine_bins: build_apps.WineBins,
	tmp_path: Path,
) -> None:
	for artifact in (
		wine_bins.win32_msaa_32,
		wine_bins.win32_msaa_64,
		wine_bins.uia_controls_32,
		wine_bins.uia_controls_64,
		wine_bins.uia_document_32,
		wine_bins.uia_document_64,
		wine_bins.controller_app_32,
		wine_bins.controller_app_64,
		wine_bins.controller_linked_32,
		wine_bins.controller_linked_64,
		wine_bins.controller_dll_32,
		wine_bins.controller_dll_64,
	):
		assert artifact.is_file() and artifact.stat().st_size > 0, f"Missing E2E PE: {artifact}"

	wine_build = _build_wine_ipc_bins(tmp_path / "wine_build")
	assert (wine_build / "lib64" / "liblinda_ipc.a").is_file()
	assert (wine_build / "lib32" / "liblinda_ipc.a").is_file()
	assert (wine_build / "bin" / "linda_ipc_test64.exe").is_file()
	assert (wine_build / "bin" / "linda_ipc_test32.exe").is_file()

	# Production Wine bridge, controller, and browse PE sources & build rules required by PROJECT.md.
	wine_src = build_apps.ROOT / "wine"
	for subdir in ("common", "controller", "bridge", "browse"):
		assert (wine_src / subdir).is_dir(), f"Missing production Wine source directory: {wine_src / subdir}"

	search_roots = [wine_build]
	if env_dir := os.environ.get("LINDA_WINE_BRIDGE_DIR"):
		search_roots.insert(0, Path(env_dir))

	for dll_name in ("nvdaControllerClient32.dll", "nvdaControllerClient64.dll"):
		found_dll = [
			cand
			for root in search_roots
			for cand in root.rglob(dll_name)
			if cand.is_file() and cand.stat().st_size > 0
		]
		assert found_dll, f"Production {dll_name} not produced by wine/ build rules in {search_roots}"

	bridge_pes = [
		cand
		for root in search_roots
		for cand in root.rglob("*.exe")
		if cand.is_file() and "bridge" in cand.name.lower() and cand.stat().st_size > 0
	]
	assert bridge_pes, f"Production Wine bridge PE executable not produced in {search_roots}"

	meson_text = (build_apps.ROOT / "meson.build").read_text(encoding="utf-8")
	assert "wine" in meson_text.lower(), "meson.build does not wire production Wine PE build/packaging"


# T1-F1-05
def test_peExportsMatchUndecoratedCAbi(wine_bins: build_apps.WineBins) -> None:
	for objdump, dll in (
		("i686-w64-mingw32-objdump", wine_bins.controller_dll_32),
		("x86_64-w64-mingw32-objdump", wine_bins.controller_dll_64),
	):
		exports = _parse_pe_exports(objdump, dll)
		for symbol in CONTROLLER_EXPORTS:
			assert symbol in exports, f"{dll} missing undecorated export {symbol!r}; got {exports}"
		decorated = [name for name in exports if "@" in name or name.startswith("_")]
		assert not decorated, f"{dll} has decorated exports: {decorated}"


# T1-F2-01
def test_lindaStartsBridgeServerAndWritesDiscoveryJson(
	wine_desktop: wine_session.WineDesktop,
	tmp_path: Path,
) -> None:
	xdg_run = _make_temp_xdg_runtime(tmp_path)
	info_path = xdg_run / "linda" / "wine-bridge.json"

	launch = wine_desktop.start_nvda(SESSION_CONFIG, env={"XDG_RUNTIME_DIR": str(xdg_run)})
	meta = _wait_for_bridge_info(info_path, launch)

	assert stat.S_IMODE((xdg_run / "linda").stat().st_mode) == 0o700
	assert stat.S_IMODE(info_path.stat().st_mode) == 0o600
	assert isinstance(meta.get("port"), int) and 1 <= meta["port"] <= 65535
	assert isinstance(meta.get("token"), str) and len(meta["token"]) >= 32
	assert meta.get("pid") == launch.process.pid
	assert meta.get("protocolVersion") == 1

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))
	assert not info_path.exists(), "wine-bridge.json lingered after Linda shutdown"


# T1-F2-02
def test_wineBridgeHelloAuthAndHeartbeat(
	wine_desktop: wine_session.WineDesktop,
	wine_toolchain: build_apps.Toolchain,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	wine_build = _build_wine_ipc_bins(tmp_path / "wine_build")
	xdg_run = _make_temp_xdg_runtime(tmp_path)
	info_path = xdg_run / "linda" / "wine-bridge.json"

	launch = wine_desktop.start_nvda(SESSION_CONFIG, env={"XDG_RUNTIME_DIR": str(xdg_run)})
	meta = _wait_for_bridge_info(info_path, launch)

	exe64 = wine_build / "bin" / "linda_ipc_test64.exe"
	env = wine_session.build_wine_env(wine_prefix, extra={"XDG_RUNTIME_DIR": str(xdg_run)})
	proc = subprocess.run(
		[str(wine_toolchain.wine), str(exe64), "hello"],
		env=env,
		capture_output=True,
		text=True,
		timeout=30,
		check=False,
	)
	assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
	hello_out = json.loads(proc.stdout)
	assert hello_out["ok"] is True
	assert hello_out["arch"] == "x64"
	assert hello_out["sessionId"] >= 1
	assert hello_out["winePid"] > 0

	with socket.create_connection(("127.0.0.1", meta["port"]), timeout=3.0) as sock:
		sock.sendall(
			_encode_frame(
				{
					"type": "hello",
					"id": 1,
					"protocolVersion": 1,
					"token": meta["token"],
					"prefixId": "t1-f2-02",
					"arch": "x64",
					"winePid": os.getpid(),
					"exeName": "heartbeat_probe.exe",
					"desktopNamespace": "0.Default",
				}
			)
		)
		hello_resp = _read_frame(sock)
		assert hello_resp.get("ok") is True, hello_resp
		sock.sendall(_encode_frame({"type": "request", "id": 2, "method": "ping", "params": {}}))
		pong = _read_frame(sock)
		assert pong.get("ok") is True and pong.get("result", {}).get("pong") is True, pong

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))
	nvda_log = launch.text("nvda.log")
	assert "Wine bridge connected:" in nvda_log
	assert "heartbeat_probe.exe" in nvda_log


# T1-F2-03
def test_shmBulkTransferForLargePayloads(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_toolchain: build_apps.Toolchain,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	# Part 1: Verify raw >512 KB SHM bulk transfer round-trip with linda_ipc_test64.exe.
	wine_build = _build_wine_ipc_bins(tmp_path / "wine_build")
	plugin_path = tmp_path / "shm_test_plugin.py"
	shm_result_path = tmp_path / "shm_result.json"
	total_size = 1024 * 1024
	half = total_size // 2
	in_data = bytes((i * 19 + 5) & 0xFF for i in range(half))
	expected_in_hash = _fnv1a_64(in_data)

	plugin_code = f"""\
import json
from pathlib import Path
import globalPluginHandler
from linuxPlatform.wine import server as wineServer


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
\tdef __init__(self):
\t\tsuper().__init__()
\t\twineServer.registerRequestHandler("test.shmDone", self._on_shm_done)

\tdef terminate(self):
\t\twineServer.unregisterRequestHandler("test.shmDone")
\t\tsuper().terminate()

\tdef _on_shm_done(self, session, method, params, respond):
\t\tPath({str(shm_result_path)!r}).write_text(json.dumps(params), encoding="utf-8")
\t\trespond(True, {{"ok": True}}, 0, "")
"""
	plugin_path.write_text(plugin_code, encoding="utf-8")

	xdg_run = _make_temp_xdg_runtime(tmp_path)
	info_path = xdg_run / "linda" / "wine-bridge.json"
	launch = wine_desktop.start_nvda(
		SESSION_CONFIG,
		env={"XDG_RUNTIME_DIR": str(xdg_run)},
		extra_plugins=[plugin_path],
	)
	_wait_for_bridge_info(info_path, launch)

	shm_file = xdg_run / "linda" / "wine-shm-e2e-test.bin"
	with open(shm_file, "wb") as f:
		f.truncate(total_size)
	with open(shm_file, "r+b") as f, mmap.mmap(f.fileno(), total_size) as mm:
		mm[:half] = in_data
		mm.flush()

	exe64 = wine_build / "bin" / "linda_ipc_test64.exe"
	env = wine_session.build_wine_env(wine_prefix, extra={"XDG_RUNTIME_DIR": str(xdg_run)})
	proc = subprocess.run(
		[str(wine_toolchain.wine), str(exe64), "shm-xfer", str(shm_file), str(total_size)],
		env=env,
		capture_output=True,
		text=True,
		timeout=30,
		check=False,
	)
	assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
	assert json.loads(proc.stdout) == {"ok": True}
	reported = json.loads(shm_result_path.read_text(encoding="utf-8"))
	assert reported["inHash"] == expected_in_hash
	assert reported["halfSize"] == half
	with open(shm_file, "rb") as f, mmap.mmap(f.fileno(), total_size, access=mmap.ACCESS_READ) as mm:
		out_data = mm[half:]
	assert out_data == bytes((i * 31 + 7) & 0xFF for i in range(half))
	assert reported["outHash"] == _fnv1a_64(out_data)
	shm_file.unlink()

	# Part 2: Large Wine document (>512 KB vbuf.* stream) over SHM in live Browse Mode.
	doc_app = wine_desktop.start_app(
		wine_bins.uia_document_64,
		"--1000-nodes",
		prefix=wine_prefix,
		env={"XDG_RUNTIME_DIR": str(xdg_run)},
		title="UIA Document Test App",
	)
	doc_app.activate()
	mark = wine_desktop.mark()
	wine_desktop.press("Insert+F5")
	wine_desktop.expect("Large 1000-Node Document", since=mark, timeout=10.0)
	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))
	assert not list((xdg_run / "linda").glob("wine-shm-*.bin"))


# T1-F2-04
def test_bridgeReconnectsAfterLindaRestart(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	xdg_run = _make_temp_xdg_runtime(tmp_path)
	info_path = xdg_run / "linda" / "wine-bridge.json"

	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		env={"XDG_RUNTIME_DIR": str(xdg_run)},
		title="Win32 MSAA Test App",
	)
	app.activate()

	launch1 = wine_desktop.start_nvda(SESSION_CONFIG, env={"XDG_RUNTIME_DIR": str(xdg_run)})
	meta1 = _wait_for_bridge_info(info_path, launch1)
	wine_desktop.expect("Win 32 MSAA Test App", "Push me button", since=0, timeout=STARTUP_BOUND)

	exit_mark = wine_desktop.mark()
	wine_desktop.press("Insert+q")
	wine_desktop.expect("Exit Linda…", since=exit_mark, timeout=5.0)
	wine_desktop.press("Return")
	launch1.waitForExit(10.0)
	assert launch1.process.returncode == 0, launch1.describe()
	wine_desktop.assert_clean(launch1, log_names=("nvda.log",))

	launch2 = wine_desktop.start_nvda(SESSION_CONFIG, env={"XDG_RUNTIME_DIR": str(xdg_run)})
	meta2 = _wait_for_bridge_info(info_path, launch2)
	assert meta2["pid"] != meta1["pid"]

	deadline = time.monotonic() + 15.0
	while "linda_wine_bridge64.exe" not in launch2.text("nvda.log"):
		assert launch2.process.poll() is None, f"Linda exited early:\n{launch2.describe()}"
		assert time.monotonic() < deadline, (
			f"Wine bridge did not reconnect after restart:\n{launch2.describe()}"
		)
		time.sleep(0.05)

	resumed = False
	chords = ("Tab", "shift+Tab")
	idx = 0
	while time.monotonic() < deadline:
		mark = wine_desktop.mark()
		wine_desktop.press(chords[idx % 2])
		idx += 1
		spoken = wine_desktop.spoken_since(mark)
		if any("check box" in s.lower() for s in spoken):
			resumed = True
			break
		time.sleep(0.2)
	assert resumed, "Wine bridge did not reconnect and resume control speech after Linda restart"

	wine_desktop.close()
	assert launch2.process.returncode == 0, launch2.describe()
	wine_desktop.assert_clean(launch2, log_names=("nvda.log",))


# T1-F2-05
def test_cleanShutdownLeavesNoOrphanWineBridgeOrStaleInfo(
	wine_desktop: wine_session.WineDesktop,
	wine_toolchain: build_apps.Toolchain,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	wine_build = _build_wine_ipc_bins(tmp_path / "wine_build")
	xdg_run = _make_temp_xdg_runtime(tmp_path)
	info_path = xdg_run / "linda" / "wine-bridge.json"

	launch = wine_desktop.start_nvda(SESSION_CONFIG, env={"XDG_RUNTIME_DIR": str(xdg_run)})
	meta = _wait_for_bridge_info(info_path, launch)

	exe64 = wine_build / "bin" / "linda_ipc_test64.exe"
	env = wine_session.build_wine_env(wine_prefix, extra={"XDG_RUNTIME_DIR": str(xdg_run)})
	proc = subprocess.run(
		[str(wine_toolchain.wine), str(exe64), "hello"],
		env=env,
		capture_output=True,
		text=True,
		timeout=30,
		check=False,
	)
	assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"

	wine_session.flush_wineserver(wine_toolchain, wine_prefix, timeout=15.0, kill_on_timeout=False)
	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))
	assert not info_path.exists(), "wine-bridge.json remained after clean shutdown"
	assert not list((xdg_run / "linda").glob("wine-shm-*.bin"))
	assert meta["token"] not in launch.text("nvda.log")
	try:
		with socket.create_connection(("127.0.0.1", meta["port"]), timeout=1.0):
			raise AssertionError(f"Wine bridge TCP port {meta['port']} remained open after shutdown")
	except OSError:
		pass
