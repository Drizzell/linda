"""Tier 2 E2E tests (boundary, corner, error cases) for Features F1 and F2."""

from __future__ import annotations

import json
import os
import re
import socket
import struct
import subprocess
import time
from pathlib import Path
from typing import Any

import harness
import pytest

from . import build_apps, wine_session

SESSION_CONFIG = harness.HERE / "fixtures" / "sessionConfig" / "nvda.ini"
STARTUP_BOUND = 60.0
FREEZE_RECORD = "Recovered from freeze"
FORBIDDEN_DLL_PREFIXES = ("libgcc", "libmcfgthread", "libstdc++", "libwinpthread")
ALLOWED_SYSTEM_DLLS = frozenset(
	{
		"ADVAPI32.dll",
		"KERNEL32.dll",
		"OLE32.dll",
		"OLEACC.dll",
		"OLEAUT32.dll",
		"RPCRT4.dll",
		"USER32.dll",
		"WS2_32.dll",
		"msvcrt.dll",
	}
)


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


def _read_frame(sock: socket.socket) -> dict[str, Any] | None:
	chunks: list[bytes] = []
	remaining = 4
	while remaining > 0:
		chunk = sock.recv(remaining)
		if not chunk:
			if not chunks:
				return None
			raise EOFError("Truncated frame header")
		chunks.append(chunk)
		remaining -= len(chunk)
	(length,) = struct.unpack("<I", b"".join(chunks))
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


def _assert_system_dlls_only(objdump: str, binary: Path) -> None:
	proc = subprocess.run(
		[objdump, "-p", str(binary)],
		capture_output=True,
		text=True,
		timeout=20,
		check=True,
	)
	dlls = re.findall(r"DLL Name:\s+(\S+)", proc.stdout)
	assert dlls, f"No DLL imports parsed from {binary}"
	for dll in dlls:
		assert not dll.lower().startswith(FORBIDDEN_DLL_PREFIXES), f"{binary} imports runtime DLL {dll}"
		assert dll in ALLOWED_SYSTEM_DLLS, f"{binary} imports unexpected DLL {dll}"


# T2-F1-01
def test_peBuildHasZeroExternalRuntimeDllDeps(
	wine_bins: build_apps.WineBins,
	tmp_path: Path,
) -> None:
	wine_build = _build_wine_ipc_bins(tmp_path / "wine_build")
	checks = [
		("i686-w64-mingw32-objdump", wine_bins.controller_dll_32),
		("x86_64-w64-mingw32-objdump", wine_bins.controller_dll_64),
		("i686-w64-mingw32-objdump", wine_build / "bin" / "linda_ipc_test32.exe"),
		("x86_64-w64-mingw32-objdump", wine_build / "bin" / "linda_ipc_test64.exe"),
	]
	if env_dir := os.environ.get("LINDA_WINE_BRIDGE_DIR"):
		bridge_root = Path(env_dir)
		for pat, dump in (
			("*32*.dll", "i686-w64-mingw32-objdump"),
			("*64*.dll", "x86_64-w64-mingw32-objdump"),
		):
			for dll in bridge_root.rglob(pat):
				checks.append((dump, dll))
	for objdump, binary in checks:
		assert binary.is_file(), f"Missing PE artifact {binary}"
		_assert_system_dlls_only(objdump, binary)


# T2-F1-02
def test_stockWineRequirements(wine_toolchain: build_apps.Toolchain) -> None:
	ver = subprocess.run(
		[str(wine_toolchain.wine), "--version"],
		capture_output=True,
		text=True,
		timeout=15,
		check=True,
	).stdout.strip()
	match = re.search(r"wine-(\d+)\.(\d+)", ver)
	assert match is not None and int(match.group(1)) >= 11, f"Unexpected Wine version: {ver!r}"

	wine_patches = list((build_apps.ROOT / "wine").rglob("*.patch"))
	assert not wine_patches, f"Unexpected Wine source patches in repo: {wine_patches}"
	assert not (build_apps.ROOT / "patches").exists()


# T2-F1-03
def test_32BitPeRunsUnderWow64WithoutWine32OnlyEnv(
	wine_toolchain: build_apps.Toolchain,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	assert (wine_prefix / "drive_c" / "Program Files (x86)").is_dir()
	assert (wine_prefix / "drive_c" / "windows" / "syswow64").is_dir()

	assert wine_toolchain.mingw32 is not None
	src = tmp_path / "wow64_32.c"
	src.write_text(
		"#include <windows.h>\n#include <stdio.h>\n"
		"int main(void) { BOOL wow = FALSE; IsWow64Process(GetCurrentProcess(), &wow); "
		'printf("WOW64=%d\\n", wow ? 1 : 0); return 0; }\n',
		encoding="utf-8",
	)
	exe = tmp_path / "wow64_32.exe"
	compile_proc = subprocess.run(
		[
			str(wine_toolchain.mingw32.gcc),
			"-O2",
			"-Wall",
			"-Wextra",
			"-mconsole",
			"-static",
			*wine_toolchain.mingw32.mcfgthread_flags,
			str(src),
			"-o",
			str(exe),
		],
		capture_output=True,
		text=True,
		timeout=60,
		check=False,
	)
	assert compile_proc.returncode == 0, f"{compile_proc.stdout}\n{compile_proc.stderr}"

	env = wine_session.build_wine_env(wine_prefix, arch="win64")
	run_proc = subprocess.run(
		[str(wine_toolchain.wine), str(exe)],
		env=env,
		capture_output=True,
		text=True,
		timeout=30,
		check=False,
	)
	assert run_proc.returncode == 0, f"{run_proc.stdout}\n{run_proc.stderr}"
	assert "WOW64=1" in run_proc.stdout, f"32-bit binary did not run under WoW64: {run_proc.stdout!r}"


# T2-F1-04
def test_offlineBuildReproducibility(
	wine_toolchain: build_apps.Toolchain,
	tmp_path: Path,
) -> None:
	assert not os.environ.get("LINDA_RIG_NET"), "Offline test requires LINDA_RIG_NET unset"

	build_a = _build_wine_ipc_bins(tmp_path / "wine_a")
	build_b = _build_wine_ipc_bins(tmp_path / "wine_b")
	for rel in (
		"lib64/liblinda_ipc.a",
		"lib32/liblinda_ipc.a",
		"bin/linda_ipc_test64.exe",
		"bin/linda_ipc_test32.exe",
	):
		assert (build_a / rel).is_file() and (build_b / rel).is_file()
		assert (build_a / rel).stat().st_size == (build_b / rel).stat().st_size

	apps_out = tmp_path / "apps_out"
	bins = build_apps.ensure_apps(apps_out, toolchain=wine_toolchain)
	assert bins.controller_dll_32.is_file() and bins.controller_dll_64.is_file()


# T2-F1-05
def test_unsupportedHostArchFailsExplicitlyNotSilently(
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	missing_dir = tmp_path / "nonexistent_fixtures"
	monkeypatch.setenv("LINDA_WINE_FIXTURES_DIR", str(missing_dir))
	with pytest.raises(build_apps.ToolchainError, match="Incomplete Wine PE fixtures"):
		build_apps.ensure_apps(tmp_path / "unused")

	corrupt_dir = tmp_path / "corrupt_fixtures"
	(corrupt_dir / "bin").mkdir(parents=True)
	(corrupt_dir / "dlls").mkdir()
	(corrupt_dir / "dlls" / "nvdaControllerClient64.dll").write_bytes(b"")
	monkeypatch.setenv("LINDA_WINE_FIXTURES_DIR", str(corrupt_dir))
	with pytest.raises(build_apps.ToolchainError, match="Incomplete Wine PE fixtures"):
		build_apps.ensure_apps(tmp_path / "unused2")

	monkeypatch.setenv("LINDA_WINE", str(tmp_path / "missing_wine"))
	with pytest.raises(build_apps.ToolchainError, match="LINDA_WINE"):
		build_apps.discover_toolchain(require_mingw=False)


@pytest.mark.parametrize("configured_runtime", [False, True])
def test_mingwUsesCompilerDefaultsOrConfiguredRuntime(
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
	configured_runtime: bool,
) -> None:
	triple = "i686-w64-mingw32"
	for name in tuple(os.environ):
		if name.startswith("LINDA_MINGW32_"):
			monkeypatch.delenv(name)
	monkeypatch.setenv("PATH", str(tmp_path))
	for program in ("gcc", "g++", "dlltool"):
		executable = tmp_path / f"{triple}-{program}"
		executable.write_text("#!/bin/sh\nprintf '%s\\n' libmcfgthread.a\n", encoding="ascii")
		executable.chmod(0o755)

	libraries = tmp_path / "lib"
	headers = tmp_path / "include"
	if configured_runtime:
		libraries.mkdir()
		(libraries / "libmcfgthread.a").touch()
		(headers / "mcfgthread").mkdir(parents=True)
		(headers / "mcfgthread" / "gthr.h").touch()
		monkeypatch.setenv("LINDA_MINGW32_MCFGTHREAD_LIB", str(libraries))
		monkeypatch.setenv("LINDA_MINGW32_MCFGTHREAD_INC", str(headers))

	arch = build_apps._resolve_mingw_arch(32, triple)
	assert arch.gcc == tmp_path / f"{triple}-gcc"
	expected = ["-isystem", str(headers), f"-L{libraries}"] if configured_runtime else []
	assert arch.mcfgthread_flags == expected


# T2-F2-01
def test_ipcRejectsUnauthenticatedOrBadTokenHello(
	wine_desktop: wine_session.WineDesktop,
	tmp_path: Path,
) -> None:
	xdg_run = tmp_path / "xdg"
	xdg_run.mkdir(mode=0o700)
	info_path = xdg_run / "linda" / "wine-bridge.json"

	launch = wine_desktop.start_nvda(SESSION_CONFIG, env={"XDG_RUNTIME_DIR": str(xdg_run)})
	meta = _wait_for_bridge_info(info_path, launch)

	for bad_token in ("", "0" * len(meta["token"])):
		with socket.create_connection(("127.0.0.1", meta["port"]), timeout=3.0) as sock:
			sock.settimeout(3.0)
			sock.sendall(
				_encode_frame(
					{
						"type": "hello",
						"id": 1,
						"protocolVersion": 1,
						"token": bad_token,
						"prefixId": "bad-auth",
						"arch": "x64",
						"winePid": os.getpid(),
						"exeName": "rogue.exe",
						"desktopNamespace": "0.Default",
					}
				)
			)
			resp = _read_frame(sock)
			if resp is not None:
				assert resp.get("ok") is False
				assert resp.get("error", {}).get("code") == 401
			assert sock.recv(16) == b""

	# Legitimate client still connects and pings cleanly.
	with socket.create_connection(("127.0.0.1", meta["port"]), timeout=3.0) as valid_sock:
		valid_sock.sendall(
			_encode_frame(
				{
					"type": "hello",
					"id": 1,
					"protocolVersion": 1,
					"token": meta["token"],
					"prefixId": "good-auth",
					"arch": "x64",
					"winePid": os.getpid(),
					"exeName": "valid.exe",
					"desktopNamespace": "0.Default",
				}
			)
		)
		ack = _read_frame(valid_sock)
		assert ack is not None and ack.get("ok") is True
		valid_sock.sendall(_encode_frame({"type": "request", "id": 2, "method": "ping", "params": {}}))
		pong = _read_frame(valid_sock)
		assert pong is not None and pong.get("result", {}).get("pong") is True

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T2-F2-02
def test_ipcHandlesMalformedOrOversizedFrame(
	wine_desktop: wine_session.WineDesktop,
	tmp_path: Path,
) -> None:
	xdg_run = tmp_path / "xdg"
	xdg_run.mkdir(mode=0o700)
	info_path = xdg_run / "linda" / "wine-bridge.json"

	launch = wine_desktop.start_nvda(SESSION_CONFIG, env={"XDG_RUNTIME_DIR": str(xdg_run)})
	meta = _wait_for_bridge_info(info_path, launch)

	# 1. Truncated length header.
	with socket.create_connection(("127.0.0.1", meta["port"]), timeout=3.0) as s_trunc:
		s_trunc.sendall(b"\x10\x00")
		s_trunc.shutdown(socket.SHUT_WR)
		assert s_trunc.recv(16) == b""

	# 2. Oversized length header (> 16 MiB limit) after auth.
	with socket.create_connection(("127.0.0.1", meta["port"]), timeout=3.0) as s_big:
		s_big.settimeout(3.0)
		s_big.sendall(
			_encode_frame(
				{
					"type": "hello",
					"id": 1,
					"protocolVersion": 1,
					"token": meta["token"],
					"prefixId": "oversized",
					"arch": "x64",
					"winePid": os.getpid(),
					"exeName": "oversized.exe",
					"desktopNamespace": "0.Default",
				}
			)
		)
		ack = _read_frame(s_big)
		assert ack is not None and ack.get("ok") is True
		s_big.sendall(struct.pack("<I", 64 * 1024 * 1024))
		try:
			tail = s_big.recv(16)
		except ConnectionResetError:
			tail = b""
		assert tail == b""

	# 3. Server remains healthy and responsive.
	with socket.create_connection(("127.0.0.1", meta["port"]), timeout=3.0) as s_ok:
		s_ok.sendall(
			_encode_frame(
				{
					"type": "hello",
					"id": 1,
					"protocolVersion": 1,
					"token": meta["token"],
					"prefixId": "after-bad",
					"arch": "x64",
					"winePid": os.getpid(),
					"exeName": "healthy.exe",
					"desktopNamespace": "0.Default",
				}
			)
		)
		assert (_read_frame(s_ok) or {}).get("ok") is True
		s_ok.sendall(_encode_frame({"type": "request", "id": 2, "method": "ping", "params": {}}))
		assert (_read_frame(s_ok) or {}).get("result", {}).get("pong") is True

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T2-F2-03
def test_ipcHandlesWineBridgeAbruptSigkill(
	wine_desktop: wine_session.WineDesktop,
	wine_toolchain: build_apps.Toolchain,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	wine_build = _build_wine_ipc_bins(tmp_path / "wine_build")
	xdg_run = tmp_path / "xdg"
	xdg_run.mkdir(mode=0o700)
	info_path = xdg_run / "linda" / "wine-bridge.json"

	launch = wine_desktop.start_nvda(SESSION_CONFIG, env={"XDG_RUNTIME_DIR": str(xdg_run)})
	_wait_for_bridge_info(info_path, launch)

	exe64 = wine_build / "bin" / "linda_ipc_test64.exe"
	env = wine_session.build_wine_env(wine_prefix, extra={"XDG_RUNTIME_DIR": str(xdg_run)})
	proc = subprocess.Popen(
		[str(wine_toolchain.wine), str(exe64), "bidir-serve"],
		env=env,
		stdout=subprocess.PIPE,
		stderr=subprocess.PIPE,
		text=True,
	)
	try:
		deadline = time.monotonic() + 15.0
		while "Wine bridge connected:" not in launch.text("nvda.log"):
			assert proc.poll() is None, "Wine client exited before connecting"
			assert time.monotonic() < deadline, "Wine client never registered in nvda.log"
			time.sleep(0.05)

		proc.kill()
		proc.wait(timeout=5.0)
	finally:
		if proc.poll() is None:
			proc.kill()
			proc.wait(timeout=5.0)

	# Subsequent Wine client connects cleanly and Linda main loop is unblocked.
	recheck = subprocess.run(
		[str(wine_toolchain.wine), str(exe64), "hello"],
		env=env,
		capture_output=True,
		text=True,
		timeout=30,
		check=False,
	)
	assert recheck.returncode == 0, f"{recheck.stdout}\n{recheck.stderr}"
	assert json.loads(recheck.stdout)["ok"] is True

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	assert FREEZE_RECORD not in launch.text("nvda.log")
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T2-F2-04
def test_ipcConcurrentFloodFromMultipleClients(
	wine_desktop: wine_session.WineDesktop,
	wine_toolchain: build_apps.Toolchain,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	wine_build = _build_wine_ipc_bins(tmp_path / "wine_build")
	plugin_path = tmp_path / "flood_plugin.py"
	plugin_code = """\
import threading
import globalPluginHandler
from linuxPlatform.wine import server as wineServer


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
\tdef __init__(self):
\t\tsuper().__init__()
\t\tself._lock = threading.Lock()
\t\tself._counts = {}
\t\twineServer.registerEventListener("test.tick", self._on_tick)
\t\twineServer.registerRequestHandler("test.burstDone", self._on_done)

\tdef terminate(self):
\t\twineServer.unregisterEventListener("test.tick", self._on_tick)
\t\twineServer.unregisterRequestHandler("test.burstDone")
\t\tsuper().terminate()

\tdef _on_tick(self, session, method, params):
\t\twith self._lock:
\t\t\tself._counts[session.sessionId] = self._counts.get(session.sessionId, 0) + 1

\tdef _on_done(self, session, method, params, respond):
\t\tserver = wineServer.getServer()
\t\tif server is not None:
\t\t\tserver.pumpAll()
\t\twith self._lock:
\t\t\tcount = self._counts.get(session.sessionId, 0)
\t\trespond(True, {"received": count}, 0, "")
"""
	plugin_path.write_text(plugin_code, encoding="utf-8")

	xdg_run = tmp_path / "xdg"
	xdg_run.mkdir(mode=0o700)
	info_path = xdg_run / "linda" / "wine-bridge.json"
	launch = wine_desktop.start_nvda(
		SESSION_CONFIG,
		env={"XDG_RUNTIME_DIR": str(xdg_run)},
		extra_plugins=[plugin_path],
	)
	_wait_for_bridge_info(info_path, launch)

	env = wine_session.build_wine_env(wine_prefix, extra={"XDG_RUNTIME_DIR": str(xdg_run)})
	exes = (
		wine_build / "bin" / "linda_ipc_test64.exe",
		wine_build / "bin" / "linda_ipc_test64.exe",
		wine_build / "bin" / "linda_ipc_test32.exe",
		wine_build / "bin" / "linda_ipc_test32.exe",
	)
	procs = [
		subprocess.Popen(
			[str(wine_toolchain.wine), str(exe), "event-burst", "50"],
			env=env,
			stdout=subprocess.PIPE,
			stderr=subprocess.PIPE,
			text=True,
		)
		for exe in exes
	]
	try:
		for proc in procs:
			stdout, stderr = proc.communicate(timeout=45.0)
			assert proc.returncode == 0, f"{stdout}\n{stderr}"
			assert json.loads(stdout) == {"received": 50}
	finally:
		for proc in procs:
			if proc.poll() is None:
				proc.kill()
				proc.wait(timeout=5.0)

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	assert FREEZE_RECORD not in launch.text("nvda.log")
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


@pytest.mark.parametrize("with_dependencies", [False, True])
def test_protonCommandUsesConfiguredDependencyMounts(
	tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_dependencies: bool
) -> None:
	dependency = tmp_path / "dependency"
	monkeypatch.delenv("DISPLAY", raising=False)
	monkeypatch.setenv("LINDA_RIG_RO_BIND_DIRS", str(dependency) if with_dependencies else "")
	wine = tmp_path / "bin" / "wine"
	toolchain = build_apps.Toolchain(
		wine=wine,
		wineserver=wine.with_name("wineserver"),
		wineboot=wine.with_name("wineboot"),
		mingw64=None,
		mingw32=None,
	)
	compat_data = tmp_path / "compatdata"
	proton = wine_session.ProtonPrefix(
		compat_data=compat_data,
		pfx=compat_data / "pfx",
		home=tmp_path / "home",
		steam_root=tmp_path,
		toolchain=toolchain,
	)
	exe = tmp_path / "bin" / "fixture.exe"
	command = proton.launch_command(exe, bins_root=exe.parent)
	mounts = {
		command[index + 1]: command[index + 2] for index, arg in enumerate(command) if arg == "--ro-bind"
	}
	system = ("/etc", "/sys", "/bin", "/sbin", "/usr", "/lib", "/lib32", "/lib64")
	expected = {directory: directory for directory in system if Path(directory).is_dir()}
	expected[str(exe.parent)] = str(exe.parent)
	if with_dependencies:
		expected[str(dependency)] = str(dependency)
	assert mounts == expected
	assert command[-3:] == ["--", str(wine), str(exe)]


# T2-F2-05
def test_ipcWorksWithIsolatedTmpSharedXdgRuntimeDir(
	wine_desktop: wine_session.WineDesktop,
	proton_prefix: wine_session.ProtonPrefix,
	tmp_path: Path,
) -> None:
	wine_build = _build_wine_ipc_bins(tmp_path / "wine_build")
	xdg_run = Path(os.environ["XDG_RUNTIME_DIR"])
	info_path = xdg_run / "linda" / "wine-bridge.json"

	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_for_bridge_info(info_path, launch)

	exe64 = wine_build / "bin" / "linda_ipc_test64.exe"
	cmd = proton_prefix.launch_command(
		exe64,
		"hello",
		bins_root=wine_build,
	)
	proc = subprocess.run(
		cmd,
		env=proton_prefix.env(),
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

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))
