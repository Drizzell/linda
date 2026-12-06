"""Tests for the Wine <-> Linda IPC toolchain, wire protocol, server, C client, and core lifecycle.

Runs inside tests/linux/rig: builds 64-bit and 32-bit PE test binaries out-of-tree via
wine/Makefile, initializes an isolated WoW64 prefix in /tmp, and verifies PE DLL imports,
XDG_RUNTIME_DIR discovery, authenticated hello, bad-token/version rejection, bidirectional RPC
(including UTF-8 and large frames), async CorePump events, 1 MiB file-backed SHM, and disconnect
wakeups.

	LINDA_RIG_WM=marco nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_wine_ipc.py
"""

from __future__ import annotations

import json
import mmap
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import harness
import pytest
from desktopSession import DesktopSession

SESSION_CONFIG = harness.HERE / "fixtures" / "sessionConfig" / "nvda.ini"
STARTUP_BOUND = 60.0
WINE_ENV_DEFAULTS = {
	"WINEDLLOVERRIDES": "mscoree,mshtml=",
	"WINEDEBUG": "-all",
}
SYSTEM_DLLS = frozenset(
	{
		"KERNEL32.dll",
		"msvcrt.dll",
		"WS2_32.dll",
		"USER32.dll",
		"ADVAPI32.dll",
	}
)
FORBIDDEN_DLL_PREFIXES = ("libgcc", "libmcfgthread", "libstdc++", "libwinpthread")

E2E_PLUGIN = '''\
"""Test globalPlugin verifying wineServer integration with CorePump and queueHandler."""

import threading

import globalPluginHandler
import queueHandler
import ui
from linuxPlatform.wine import server as wineServer


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	def __init__(self):
		super().__init__()
		self._lock = threading.Lock()
		self._handledReady = set()
		wineServer.registerRequestHandler("test.echo", self._onEcho)
		wineServer.registerEventListener("test.ready", self._onWineReady)

	def terminate(self):
		wineServer.unregisterRequestHandler("test.echo")
		wineServer.unregisterEventListener("test.ready", self._onWineReady)
		super().terminate()

	def _onEcho(self, session, method, params, respond):
		respond(True, {"text": params.get("text", ""), "arch": session.arch}, 0, "")

	def _onWineReady(self, session, method, params):
		with self._lock:
			if session.sessionId in self._handledReady:
				return
			self._handledReady.add(session.sessionId)
		ping = session.call("test.ping", {}, timeout=5.0)
		assert ping == {"pong": True}, ping
		session.call("test.shutdown", {}, timeout=5.0)
		label = "sixtyfour" if session.arch == "x64" else "thirtytwo"
		queueHandler.queueFunction(
			queueHandler.eventQueue,
			ui.message,
			f"Wine bridge active {label}",
		)
'''


def _fnv1a64(data: bytes) -> str:
	h = 14695981039346656037
	for byte in data:
		h ^= byte
		h = (h * 1099511628211) & 0xFFFFFFFFFFFFFFFF
	return f"{h:016x}"


def _installLinuxPlatform() -> None:
	sourceStr = str(harness.SOURCE)
	if sourceStr not in sys.path:
		sys.path.insert(0, sourceStr)
	from linuxPlatform import bootstrap

	bootstrap.install()


@pytest.fixture(scope="module")
def wineModules() -> tuple[Any, Any]:
	_installLinuxPlatform()
	from linuxPlatform.wine import protocol, server

	return protocol, server


@pytest.fixture(scope="module")
def winePeDir(tmp_path_factory: pytest.TempPathFactory) -> Path:
	for tool in ("make", "wine", "x86_64-w64-mingw32-gcc", "i686-w64-mingw32-gcc"):
		assert shutil.which(tool), f"{tool} must be on PATH inside rig"
	buildDir = tmp_path_factory.mktemp("wine-pe")
	result = subprocess.run(
		["make", "-C", str(harness.ROOT / "wine"), f"BUILD_DIR={buildDir}", "all"],
		capture_output=True,
		text=True,
		timeout=120,
		check=False,
	)
	assert result.returncode == 0, f"wine build failed:\n{result.stdout}\n{result.stderr}"
	return buildDir


@pytest.fixture(scope="module")
def winePrefix(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
	prefix = tmp_path_factory.mktemp("wineprefix")
	env = {**os.environ, **WINE_ENV_DEFAULTS, "WINEPREFIX": str(prefix)}
	boot = subprocess.run(
		["wineboot", "--init"],
		env=env,
		capture_output=True,
		text=True,
		timeout=90,
		check=False,
	)
	assert boot.returncode == 0, f"wineboot failed:\n{boot.stdout}\n{boot.stderr}"
	try:
		yield prefix
	finally:
		subprocess.run(
			["wineserver", "-k"],
			env=env,
			capture_output=True,
			timeout=15,
			check=False,
		)


def _exeForArch(winePeDir: Path, arch: str) -> Path:
	suffix = "64" if arch == "x64" else "32"
	return winePeDir / "bin" / f"linda_ipc_test{suffix}.exe"


def _runWine(
	winePrefix: Path,
	exePath: Path,
	*args: str,
	env: dict[str, str | None] | None = None,
	timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
	merged = {**os.environ, **WINE_ENV_DEFAULTS, "WINEPREFIX": str(winePrefix)}
	if env:
		for key, val in env.items():
			if val is None:
				merged.pop(key, None)
			else:
				merged[key] = val
	return subprocess.run(
		["wine", str(exePath), *args],
		env=merged,
		capture_output=True,
		text=True,
		timeout=timeout,
		check=False,
	)


def _spawnWine(
	winePrefix: Path,
	exePath: Path,
	*args: str,
	env: dict[str, str | None] | None = None,
) -> subprocess.Popen[str]:
	merged = {**os.environ, **WINE_ENV_DEFAULTS, "WINEPREFIX": str(winePrefix)}
	if env:
		for key, val in env.items():
			if val is None:
				merged.pop(key, None)
			else:
				merged[key] = val
	return subprocess.Popen(
		["wine", str(exePath), *args],
		env=merged,
		stdout=subprocess.PIPE,
		stderr=subprocess.PIPE,
		text=True,
	)


def test_peBinariesHaveNoNonSystemDllDeps(winePeDir: Path) -> None:
	assert (winePeDir / "lib64" / "liblinda_ipc.a").is_file()
	assert (winePeDir / "lib32" / "liblinda_ipc.a").is_file()
	checks = [
		("x86_64-w64-mingw32-objdump", _exeForArch(winePeDir, "x64")),
		("i686-w64-mingw32-objdump", _exeForArch(winePeDir, "x86")),
	]
	for objdump, exe in checks:
		assert exe.is_file(), f"missing {exe}"
		proc = subprocess.run(
			[objdump, "-p", str(exe)],
			capture_output=True,
			text=True,
			timeout=15,
			check=True,
		)
		dlls = re.findall(r"DLL Name:\s+(\S+)", proc.stdout)
		assert dlls, f"no DLL imports parsed for {exe}"
		for dll in dlls:
			lower = dll.lower()
			assert not lower.startswith(FORBIDDEN_DLL_PREFIXES), f"{exe} imports runtime DLL {dll}"
			assert dll in SYSTEM_DLLS, f"{exe} imports unexpected DLL {dll}"


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_discoveryViaXdgRuntimeDirAndOverrides(
	wineModules: tuple[Any, Any],
	winePeDir: Path,
	winePrefix: Path,
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
	arch: str,
) -> None:
	_protocol, serverMod = wineModules
	xdgRun = tmp_path / f"xdg-{arch}"
	xdgRun.mkdir(mode=0o700)
	monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdgRun))
	monkeypatch.delenv("LINDA_WINE_BRIDGE_INFO", raising=False)
	monkeypatch.delenv("LINDA_WINE_BRIDGE_SOCKET", raising=False)
	monkeypatch.delenv("LINDA_WINE_BRIDGE", raising=False)

	srv = serverMod.WineBridgeServer()
	srv.start()
	try:
		expectedDir = xdgRun / "linda"
		expectedInfo = expectedDir / "wine-bridge.json"
		assert Path(srv.infoPath) == expectedInfo
		assert expectedInfo.is_file()
		assert stat.S_IMODE(expectedDir.stat().st_mode) == 0o700
		assert stat.S_IMODE(expectedInfo.stat().st_mode) == 0o600

		meta = json.loads(expectedInfo.read_text(encoding="utf-8"))
		assert meta["port"] == srv.port
		assert meta["pid"] == os.getpid()
		assert meta["protocolVersion"] == 1
		assert isinstance(meta["token"], str) and len(meta["token"]) >= 32

		res = _runWine(
			winePrefix,
			_exeForArch(winePeDir, arch),
			"hello",
			env={"XDG_RUNTIME_DIR": str(xdgRun), "LINDA_WINE_BRIDGE_INFO": None},
		)
		assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"
		data = json.loads(res.stdout)
		assert data["ok"] is True
		assert data["arch"] == arch
		assert data["sessionId"] >= 1
	finally:
		srv.stop()
	assert not (xdgRun / "linda" / "wine-bridge.json").exists()


def test_bindPortOverrideAndDisableSwitch(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	_protocol, serverMod = wineModules
	with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
		probe.bind(("127.0.0.1", 0))
		freePort = probe.getsockname()[1]

	infoPath = tmp_path / "override-bridge.json"
	monkeypatch.setenv("LINDA_WINE_BRIDGE_INFO", str(infoPath))
	monkeypatch.setenv("LINDA_WINE_BRIDGE_SOCKET", f"127.0.0.1:{freePort}")
	monkeypatch.delenv("LINDA_WINE_BRIDGE", raising=False)

	srv = serverMod.WineBridgeServer()
	srv.start()
	try:
		assert srv.port == freePort
		assert infoPath.is_file()
	finally:
		srv.stop()
	assert not infoPath.exists()

	monkeypatch.setenv("LINDA_WINE_BRIDGE", "off")
	serverMod.start()
	assert not serverMod.isRunning()
	assert not infoPath.exists()
	serverMod.stop()


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_connectAndAuthHelloMetadata(
	wineModules: tuple[Any, Any],
	winePeDir: Path,
	winePrefix: Path,
	tmp_path: Path,
	arch: str,
) -> None:
	_protocol, serverMod = wineModules
	infoPath = tmp_path / f"bridge-{arch}.json"
	captured: list[dict[str, Any]] = []
	doneEvent = threading.Event()

	srv = serverMod.WineBridgeServer(infoPath=str(infoPath))

	def onReady(session: Any, method: str, params: dict[str, Any], respond: Any) -> None:
		captured.append(
			{
				"sessionId": session.sessionId,
				"arch": session.arch,
				"winePid": session.winePid,
				"exeName": session.exeName,
				"prefixId": session.prefixId,
				"desktopNamespace": session.desktopNamespace,
			}
		)
		respond(True, {"text": params.get("text", "")}, 0, "")
		doneEvent.set()

	srv.registerRequestHandler("test.echo", onReady)
	srv.start()
	try:
		res = _runWine(
			winePrefix,
			_exeForArch(winePeDir, arch),
			"rpc-echo",
			"hello-metadata",
			env={"LINDA_WINE_BRIDGE_INFO": str(infoPath)},
		)
		assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"
		assert doneEvent.wait(2.0)
		info = captured[0]
		assert info["arch"] == arch
		assert info["winePid"] > 0
		assert info["exeName"].lower().endswith(".exe")
		assert info["prefixId"]
		assert "." in info["desktopNamespace"]
	finally:
		srv.stop()


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_badTokenAndBadVersionRejected(
	wineModules: tuple[Any, Any],
	winePeDir: Path,
	winePrefix: Path,
	tmp_path: Path,
	arch: str,
) -> None:
	_protocol, serverMod = wineModules
	infoPath = tmp_path / f"bridge-{arch}.json"
	srv = serverMod.WineBridgeServer(infoPath=str(infoPath), authTimeout=20.0)
	srv.start()
	try:
		good = json.loads(infoPath.read_text(encoding="utf-8"))

		badTokenPath = tmp_path / f"bad-token-{arch}.json"
		badToken = {**good, "token": "0" * len(good["token"])}
		badTokenPath.write_text(json.dumps(badToken), encoding="utf-8")

		t0 = time.monotonic()
		resBadToken = _runWine(
			winePrefix,
			_exeForArch(winePeDir, arch),
			"hello",
			env={"LINDA_WINE_BRIDGE_INFO": str(badTokenPath)},
			timeout=20.0,
		)
		assert resBadToken.returncode != 0
		assert "auth failed" in resBadToken.stderr
		assert time.monotonic() - t0 < 15.0
		assert not srv.getSessions()

		badVerPath = tmp_path / f"bad-ver-{arch}.json"
		badVer = {**good, "protocolVersion": 99}
		badVerPath.write_text(json.dumps(badVer), encoding="utf-8")

		resBadVer = _runWine(
			winePrefix,
			_exeForArch(winePeDir, arch),
			"hello",
			env={"LINDA_WINE_BRIDGE_INFO": str(badVerPath)},
			timeout=20.0,
		)
		assert resBadVer.returncode != 0

		# Valid client still succeeds after rejected attempts.
		resOk = _runWine(
			winePrefix,
			_exeForArch(winePeDir, arch),
			"hello",
			env={"LINDA_WINE_BRIDGE_INFO": str(infoPath)},
		)
		assert resOk.returncode == 0, resOk.stderr
	finally:
		srv.stop()


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_bidirectionalRpcWineToLinuxAndLinuxToWine(
	wineModules: tuple[Any, Any],
	winePeDir: Path,
	winePrefix: Path,
	tmp_path: Path,
	arch: str,
) -> None:
	protocol, serverMod = wineModules
	infoPath = tmp_path / f"bridge-{arch}.json"
	readyEvent = threading.Event()
	readySessions: list[Any] = []

	srv = serverMod.WineBridgeServer(infoPath=str(infoPath))
	srv.registerRequestHandler(
		"test.echo",
		lambda session, method, params, respond: respond(True, {"text": params["text"]}, 0, ""),
	)
	srv.registerEventListener(
		"test.ready",
		lambda session, method, params: (readySessions.append(session), readyEvent.set()),
	)
	srv.start()
	try:
		exe = _exeForArch(winePeDir, arch)
		env = {"LINDA_WINE_BRIDGE_INFO": str(infoPath)}

		# Wine -> Linux UTF-8 Polish + emoji RPC.
		utfPayload = "Zażółć gęślą jaźń 😀"
		resUtf = _runWine(winePrefix, exe, "rpc-echo", utfPayload, env=env)
		assert resUtf.returncode == 0, f"{resUtf.stdout}\n{resUtf.stderr}"
		assert json.loads(resUtf.stdout)["text"] == utfPayload

		# Wine -> Linux 128 KiB large multi-chunk frame.
		resBig = _runWine(winePrefix, exe, "rpc-echo-size", "131072", env=env)
		assert resBig.returncode == 0, f"{resBig.stdout}\n{resBig.stderr}"
		assert json.loads(resBig.stdout) == {"ok": True, "bytes": 131072}

		# Linux -> Wine bidirectional RPC + server->Wine async event push.
		proc = _spawnWine(winePrefix, exe, "bidir-serve", env=env)
		try:
			deadline = time.monotonic() + 10.0
			while not readyEvent.is_set() and time.monotonic() < deadline:
				srv.pumpAll()
				time.sleep(0.02)
			assert readyEvent.is_set(), "Wine bidir-serve never sent test.ready"
			session = readySessions[0]

			assert session.call("test.ping", {}) == {"pong": True}
			assert session.call("test.reverse", {"text": "HelloLindaWine123"}) == {
				"text": "321eniWadniLolleH"
			}
			with pytest.raises(protocol.WineRpcError) as excInfo:
				session.call("test.fail", {})
			assert excInfo.value.code == 499

			assert session.sendEvent("test.notify", {"seq": 42, "msg": utfPayload})
			assert session.call("test.shutdown", {}) == {"bye": True}
			stdout, stderr = proc.communicate(timeout=10.0)
			assert proc.returncode == 0, f"{stdout}\n{stderr}"
			summary = json.loads(stdout)
			assert summary["ok"] is True
			assert summary["events"] == [{"method": "test.notify", "params": {"seq": 42, "msg": utfPayload}}]
		finally:
			if proc.poll() is None:
				proc.kill()
				proc.wait(timeout=5.0)
	finally:
		srv.stop()


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_asyncEventBurstOrdering(
	wineModules: tuple[Any, Any],
	winePeDir: Path,
	winePrefix: Path,
	tmp_path: Path,
	arch: str,
) -> None:
	_protocol, serverMod = wineModules
	infoPath = tmp_path / f"bridge-{arch}.json"
	pumpCount = 0
	seqs: list[int] = []

	def onPump(_immediate: bool) -> None:
		nonlocal pumpCount
		pumpCount += 1

	srv = serverMod.WineBridgeServer(infoPath=str(infoPath), requestPump=onPump)
	srv.registerEventListener(
		"test.tick",
		lambda session, method, params: seqs.append(int(params["seq"])),
	)

	def onDone(session: Any, method: str, params: dict[str, Any], respond: Any) -> None:
		srv.pumpAll()
		respond(True, {"received": len(seqs)}, 0, "")

	srv.registerRequestHandler("test.burstDone", onDone)
	srv.start()
	try:
		res = _runWine(
			winePrefix,
			_exeForArch(winePeDir, arch),
			"event-burst",
			"100",
			env={"LINDA_WINE_BRIDGE_INFO": str(infoPath)},
		)
		assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"
		assert json.loads(res.stdout) == {"received": 100}
		assert seqs == list(range(100))
		assert pumpCount >= 1
	finally:
		srv.stop()


def test_lindaCoreLifecycleAndPumpEndToEnd(
	winePeDir: Path,
	winePrefix: Path,
	tmp_path: Path,
) -> None:
	"""Start real Linda (source/linda.py), connect 64-bit & 32-bit Wine clients, verify CorePump
	async event dispatch, bidirectional RPC, clean shutdown, wine-bridge.json removal, and
	assertClean()."""
	hooks = tmp_path / "hooks"
	(hooks / "globalPlugins").mkdir(parents=True)
	(hooks / "synthDrivers").symlink_to(harness.HERE / "synthDrivers")
	(hooks / "globalPlugins" / "wineE2ePlugin.py").write_text(E2E_PLUGIN, encoding="utf-8")

	infoPath = tmp_path / "live-wine-bridge.json"
	with DesktopSession(tmp_path / "desktop") as desktop:
		nvda = desktop.startNVDA(
			SESSION_CONFIG,
			env={
				"LINDA_TEST_HOOKS_DIR": str(hooks),
				"LINDA_WINE_BRIDGE_INFO": str(infoPath),
			},
		)
		deadline = time.monotonic() + STARTUP_BOUND
		while not infoPath.is_file():
			assert time.monotonic() < deadline and nvda.process.poll() is None, nvda.describe()
			time.sleep(0.05)

		bridgeMeta = json.loads(infoPath.read_text(encoding="utf-8"))
		token = bridgeMeta["token"]
		env = {"LINDA_WINE_BRIDGE_INFO": str(infoPath)}

		for arch in ("x64", "x86"):
			exe = _exeForArch(winePeDir, arch)
			echo = _runWine(winePrefix, exe, "rpc-echo", f"live-{arch}", env=env)
			assert echo.returncode == 0, f"{echo.stdout}\n{echo.stderr}"
			assert json.loads(echo.stdout) == {"text": f"live-{arch}", "arch": arch}

			mark = desktop.mark()
			bidir = _runWine(winePrefix, exe, "bidir-serve", env=env)
			assert bidir.returncode == 0, f"{bidir.stdout}\n{bidir.stderr}"
			label = "sixtyfour" if arch == "x64" else "thirtytwo"
			desktop.expect(f"Wine bridge active {label}", since=mark, timeout=10.0)

		desktop.close()
		assert nvda.process.returncode == 0, nvda.describe()
		nvda.assertClean(logNames=("nvda.log",))
		assert not infoPath.exists(), "wine-bridge.json lingered after Linda shutdown"
		assert token not in nvda.text("nvda.log"), "bridge auth token leaked into nvda.log"


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_shmBulkTransfer(
	wineModules: tuple[Any, Any],
	winePeDir: Path,
	winePrefix: Path,
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
	arch: str,
) -> None:
	_protocol, serverMod = wineModules
	xdgRun = tmp_path / f"xdg-shm-{arch}"
	xdgRun.mkdir(mode=0o700)
	monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdgRun))
	infoPath = tmp_path / f"bridge-shm-{arch}.json"

	srv = serverMod.WineBridgeServer(infoPath=str(infoPath))
	reported: list[dict[str, Any]] = []
	srv.registerRequestHandler(
		"test.shmDone",
		lambda session, method, params, respond: (
			reported.append(params),
			respond(True, {"ok": True}, 0, ""),
		),
	)
	srv.start()
	try:
		totalSize = 1024 * 1024
		half = totalSize // 2
		shmPath = srv.createShmFile(totalSize, tag=arch)
		inData = bytes((i * 17 + 3) & 0xFF for i in range(half))
		expectedInHash = _fnv1a64(inData)

		with open(shmPath, "r+b") as f, mmap.mmap(f.fileno(), totalSize) as mm:
			mm[:half] = inData
			mm.flush()

		res = _runWine(
			winePrefix,
			_exeForArch(winePeDir, arch),
			"shm-xfer",
			shmPath,
			str(totalSize),
			env={"LINDA_WINE_BRIDGE_INFO": str(infoPath)},
		)
		assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"
		assert json.loads(res.stdout) == {"ok": True}
		assert len(reported) == 1
		assert reported[0]["inHash"] == expectedInHash
		assert reported[0]["halfSize"] == half

		with open(shmPath, "rb") as f, mmap.mmap(f.fileno(), totalSize, access=mmap.ACCESS_READ) as mm:
			outData = mm[half:]
		expectedOut = bytes((i * 31 + 7) & 0xFF for i in range(half))
		assert outData == expectedOut
		assert reported[0]["outHash"] == _fnv1a64(outData)
	finally:
		srv.stop()


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_disconnectWakesPendingWaiters(
	wineModules: tuple[Any, Any],
	winePeDir: Path,
	winePrefix: Path,
	tmp_path: Path,
	arch: str,
) -> None:
	_protocol, serverMod = wineModules
	infoPath = tmp_path / f"bridge-disc-{arch}.json"
	srv = serverMod.WineBridgeServer(infoPath=str(infoPath))
	blocked = threading.Event()
	srv.registerRequestHandler(
		"test.block",
		lambda session, method, params, respond: blocked.set(),
	)
	srv.start()
	try:
		proc = _spawnWine(
			winePrefix,
			_exeForArch(winePeDir, arch),
			"wait-disconnect",
			env={"LINDA_WINE_BRIDGE_INFO": str(infoPath)},
		)
		try:
			assert blocked.wait(10.0), "Wine client did not reach test.block"
			t0 = time.monotonic()
			srv.stop()
			stdout, stderr = proc.communicate(timeout=10.0)
			assert time.monotonic() - t0 < 5.0
			assert proc.returncode == 0, f"{stdout}\n{stderr}"
			assert json.loads(stdout) == {"disconnected": True}
		finally:
			if proc.poll() is None:
				proc.kill()
				proc.wait(timeout=5.0)
	finally:
		srv.stop()


def _helloPayload(token: str, **overrides: Any) -> dict[str, Any]:
	msg: dict[str, Any] = {
		"type": "hello",
		"id": 1,
		"protocolVersion": 1,
		"token": token,
		"prefixId": "test-prefix",
		"arch": "x64",
		"winePid": os.getpid(),
		"exeName": "probe.exe",
		"desktopNamespace": "0.Default",
	}
	msg.update(overrides)
	return msg


def _lindaBridgeThreads() -> list[str]:
	return [t.name for t in threading.enumerate() if t.name.startswith("lindaWineBridge.") and t.is_alive()]


def test_unauthenticatedSlowlorisTornDownOnStop(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
) -> None:
	_protocol, serverMod = wineModules
	srv = serverMod.WineBridgeServer(infoPath=str(tmp_path / "slowloris.json"))
	srv.start()
	sock = socket.create_connection(("127.0.0.1", srv.port), timeout=2.0)
	try:
		sock.sendall(b"\x10")
		deadline = time.monotonic() + 1.0
		while not _lindaBridgeThreads() and time.monotonic() < deadline:
			time.sleep(0.01)

		t0 = time.monotonic()
		srv.stop()
		elapsed = time.monotonic() - t0
		assert elapsed < 0.5, f"stop() took {elapsed:.3f}s on unauthenticated Slowloris"
		assert _lindaBridgeThreads() == []

		sock.settimeout(0.5)
		try:
			data = sock.recv(16)
		except ConnectionResetError:
			data = b""
		assert data == b""
	finally:
		sock.close()
		srv.stop()


def test_unauthenticatedFloodCappedByMaxClients(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
) -> None:
	_protocol, serverMod = wineModules
	maxClients = 4
	srv = serverMod.WineBridgeServer(
		infoPath=str(tmp_path / "flood.json"),
		maxClients=maxClients,
		authTimeout=5.0,
	)
	srv.start()
	sockets: list[socket.socket] = []
	try:
		for _ in range(maxClients + 6):
			s = socket.create_connection(("127.0.0.1", srv.port), timeout=1.0)
			s.settimeout(0.05)
			sockets.append(s)
			try:
				s.sendall(b"\x10")
			except OSError:
				pass

		deadline = time.monotonic() + 1.5
		closedCount = 0
		while time.monotonic() < deadline:
			closedCount = 0
			for s in sockets:
				try:
					chunk = s.recv(1, socket.MSG_PEEK)
					if chunk == b"":
						closedCount += 1
				except TimeoutError:
					pass
				except OSError:
					closedCount += 1
			if closedCount >= 6:
				break
			time.sleep(0.02)

		assert closedCount >= 6, f"expected >= 6 excess unauth sockets closed, got {closedCount}"
		readerThreads = [t for t in _lindaBridgeThreads() if t.startswith("lindaWineBridge.read.")]
		assert len(readerThreads) <= maxClients

		t0 = time.monotonic()
		srv.stop()
		assert time.monotonic() - t0 < 0.5
		assert _lindaBridgeThreads() == []
	finally:
		for s in sockets:
			s.close()
		srv.stop()


def _closedSoon(s: socket.socket, within: float) -> bool:
	"""Whether the server closes s within the time, reading nothing from it."""
	deadline = time.monotonic() + within
	s.settimeout(0.05)
	while time.monotonic() < deadline:
		try:
			if s.recv(1, socket.MSG_PEEK) == b"":
				return True
		except TimeoutError:
			pass
		except OSError:
			return True
	return False


def test_unauthenticatedConnectionsArePendingFewAtOnce(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
) -> None:
	"""Connections that have not said hello are taken MAX_PENDING_CLIENTS at a time, below the limit of
	clients, so that a local process cannot hold every slot a bridge needs."""
	_protocol, serverMod = wineModules
	srv = serverMod.WineBridgeServer(infoPath=str(tmp_path / "pending.json"), authTimeout=5.0)
	srv.start()
	sockets: list[socket.socket] = []
	try:
		for _ in range(serverMod.MAX_PENDING_CLIENTS + 4):
			sockets.append(socket.create_connection(("127.0.0.1", srv.port), timeout=1.0))
			time.sleep(0.02)
		closed = sum(_closedSoon(s, 0.3) for s in sockets[serverMod.MAX_PENDING_CLIENTS :])
		assert closed == 4, f"{closed} of the connections past the pending limit were closed"
	finally:
		for s in sockets:
			s.close()
		srv.stop()


def test_anOversizedHelloIsRefusedUnread(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
) -> None:
	"""A hello that says it is larger than MAX_HELLO_SIZE is refused as its header comes, rather than
	the server reading up to the 16 MiB a frame from a bridge may hold."""
	protocol, serverMod = wineModules
	srv = serverMod.WineBridgeServer(infoPath=str(tmp_path / "large.json"), authTimeout=5.0)
	srv.start()
	sock = socket.create_connection(("127.0.0.1", srv.port), timeout=1.0)
	try:
		sock.sendall(protocol.HEADER_STRUCT.pack(serverMod.MAX_HELLO_SIZE + 1))
		assert _closedSoon(sock, 1.0), "the oversized hello was waited for"
	finally:
		sock.close()
		srv.stop()


def test_shmFilesNotTakenGoAndNoneAreMadeWhileStopping(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	"""A shared-memory file the bridge asked for and never sent the update of goes once SHM_MAX_AGE has
	passed, rather than lasting the session in the runtime directory; and none is made once the server
	is stopping, after its files were removed."""
	_protocol, serverMod = wineModules
	xdgRun = tmp_path / "xdg-shm-age"
	xdgRun.mkdir(mode=0o700)
	monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdgRun))
	srv = serverMod.WineBridgeServer(infoPath=str(tmp_path / "age.json"))
	srv.start()
	try:
		old = srv.createShmFile(4096, tag="old")
		srv._shmPaths[old] -= serverMod.SHM_MAX_AGE + 1
		new = srv.createShmFile(4096, tag="new")
		assert not os.path.exists(old) and not srv.hasShmFile(old)
		assert os.path.exists(new) and srv.hasShmFile(new)
	finally:
		srv.stop()
	assert not os.path.exists(new)
	srv._stopping = True
	assert srv.createShmFile(4096, tag="late") == ""


def test_aReusedLinuxPidIsNoLongerTakenForWine(wineModules: tuple[Any, Any]) -> None:
	"""A Linux process ID taken for a Wine process's is forgotten once a process that started at another
	time has it, as a native program the ID was given to again, whose focus would otherwise be taken
	for Wine's and dropped; one still the same process stays known."""
	from linuxPlatform.wine import manager

	child = subprocess.Popen(["sleep", "30"])
	try:
		manager.registerWineLinuxPid(child.pid)
		assert manager.isKnownWineLinuxPid(child.pid)
		assert manager.isKnownWineLinuxPid(child.pid)
		# Another process given the same ID: its start time is not the one the Wine process had.
		manager._pidStartTimes[child.pid] = b"1"
		assert not manager.isKnownWineLinuxPid(child.pid)
		assert child.pid not in manager._knownWineLinuxPids
	finally:
		child.kill()
		child.wait()
		manager._knownWineLinuxPids.discard(child.pid)
		manager._pidStartTimes.pop(child.pid, None)


def test_trickleFeedHelloExceedsAuthTimeout(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
) -> None:
	protocol, serverMod = wineModules
	srv = serverMod.WineBridgeServer(
		infoPath=str(tmp_path / "trickle.json"),
		authTimeout=0.35,
	)
	srv.start()
	sock = socket.create_connection(("127.0.0.1", srv.port), timeout=2.0)
	try:
		frame = protocol.encodeFrame(_helloPayload(srv.token))
		t0 = time.monotonic()
		rejected = False
		for idx in range(len(frame)):
			try:
				sock.sendall(frame[idx : idx + 1])
			except OSError:
				rejected = True
				break
			sock.settimeout(0.01)
			try:
				if sock.recv(1) == b"":
					rejected = True
					break
			except TimeoutError:
				pass
			except OSError:
				rejected = True
				break
			if time.monotonic() - t0 > 1.5:
				break
			time.sleep(0.12)

		assert rejected, "trickle-feed hello was not closed before authTimeout"
		assert time.monotonic() - t0 < 1.5
		assert not srv.getSessions()
	finally:
		sock.close()
		srv.stop()


def test_concurrentMaxClientsBoundaryNeverSendsOkTrueToRejected(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
) -> None:
	protocol, serverMod = wineModules
	srv = serverMod.WineBridgeServer(infoPath=str(tmp_path / "boundary.json"), maxClients=2)
	srv.start()
	heldSock = socket.create_connection(("127.0.0.1", srv.port), timeout=2.0)
	try:
		heldSock.sendall(protocol.encodeFrame(_helloPayload(srv.token)))
		heldAck = protocol.readFrame(heldSock)
		assert heldAck is not None and heldAck.get("ok") is True

		racers = 6
		barrier = threading.Barrier(racers)
		results: list[dict[str, Any]] = []
		openSockets: list[socket.socket] = []
		resLock = threading.Lock()

		def raceOne() -> None:
			entry: dict[str, Any] = {"helloOk": None, "pingOk": False}
			s: socket.socket | None = None
			try:
				barrier.wait(timeout=3.0)
				s = socket.create_connection(("127.0.0.1", srv.port), timeout=2.0)
				s.sendall(protocol.encodeFrame(_helloPayload(srv.token)))
				resp = protocol.readFrame(s)
				if resp is not None:
					entry["helloOk"] = resp.get("ok")
					if entry["helloOk"] is True:
						s.sendall(protocol.encodeFrame(protocol.makeRequest(2, "ping", {})))
						pong = protocol.readFrame(s)
						entry["pingOk"] = bool(
							pong
							and pong.get("ok")
							and pong.get("result") == {"pong": True, "sessionId": resp["result"]["sessionId"]}
						)
			except (OSError, protocol.ProtocolError):
				pass
			finally:
				with resLock:
					if s is not None:
						openSockets.append(s)
					results.append(entry)

		try:
			threads = [threading.Thread(target=raceOne) for _ in range(racers)]
			for t in threads:
				t.start()
			for t in threads:
				t.join(timeout=5.0)
				assert not t.is_alive()

			accepted = [r for r in results if r["helloOk"] is True]
			assert len(accepted) == 1, f"expected exactly 1 accepted racer, got {results}"
			assert accepted[0]["pingOk"] is True, f"accepted racer failed post-hello ping: {accepted[0]}"
			for r in results:
				if r is not accepted[0]:
					assert r["helloOk"] is not True
		finally:
			for rs in openSockets:
				rs.close()
	finally:
		heldSock.close()
		srv.stop()


def test_boolRejectedForProtocolVersionIdAndErrorCode(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
) -> None:
	protocol, serverMod = wineModules
	srv = serverMod.WineBridgeServer(infoPath=str(tmp_path / "bools.json"))
	srv.start()
	try:
		for badVer in (True, False):
			with socket.create_connection(("127.0.0.1", srv.port), timeout=2.0) as s:
				s.sendall(protocol.encodeFrame(_helloPayload(srv.token, protocolVersion=badVer)))
				resp = protocol.readFrame(s)
				assert resp is not None
				assert resp.get("ok") is False
				assert resp.get("error", {}).get("code") == protocol.ERR_BAD_VERSION

		with socket.create_connection(("127.0.0.1", srv.port), timeout=2.0) as s:
			s.sendall(protocol.encodeFrame(_helloPayload(srv.token)))
			ack = protocol.readFrame(s)
			assert ack is not None and ack.get("ok") is True

			# Requests with boolean ids must be ignored; next valid request id=2 arrives first.
			s.sendall(protocol.encodeFrame({"type": "request", "id": True, "method": "ping", "params": {}}))
			s.sendall(protocol.encodeFrame({"type": "request", "id": False, "method": "ping", "params": {}}))
			s.sendall(protocol.encodeFrame(protocol.makeRequest(2, "ping", {})))
			resp = protocol.readFrame(s)
			assert resp is not None
			assert resp.get("id") == 2 and not isinstance(resp.get("id"), bool)
			assert resp.get("ok") is True

			# Verify response handling rejects bool id and bool error.code.
			sessions = srv.getSessions()
			assert len(sessions) == 1
			sess = sessions[0]
			callErr: list[Any] = []

			def runCall() -> None:
				try:
					sess.call("test.boolResp", {}, timeout=3.0)
				except Exception as exc:  # noqa: BLE001
					callErr.append(exc)

			thr = threading.Thread(target=runCall)
			thr.start()
			req = protocol.readFrame(s)
			assert req is not None and req["method"] == "test.boolResp"
			reqId = req["id"]
			# Send bogus bool id first (must NOT satisfy reqId=1).
			s.sendall(
				protocol.encodeFrame({"type": "response", "id": True, "ok": True, "result": {"bad": True}})
			)
			# Then send error response with bool code (must map to ERR_INTERNAL).
			s.sendall(
				protocol.encodeFrame(
					{
						"type": "response",
						"id": reqId,
						"ok": False,
						"error": {"code": True, "message": "bool-code"},
					}
				)
			)
			thr.join(timeout=3.0)
			assert len(callErr) == 1 and isinstance(callErr[0], protocol.WineRpcError)
			assert callErr[0].code == protocol.ERR_INTERNAL
			assert not isinstance(callErr[0].code, bool)
	finally:
		srv.stop()


def test_eventHandlingDoesNotImportCoreWhenAbsentFromSysModules(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	protocol, serverMod = wineModules
	monkeypatch.delitem(sys.modules, "core", raising=False)
	assert "core" not in sys.modules

	received: list[int] = []
	lock = threading.Lock()
	srv = serverMod.WineBridgeServer(infoPath=str(tmp_path / "nocore.json"))
	srv.registerEventListener(
		"test.ev",
		lambda session, method, params: (lock.acquire(), received.append(params["seq"]), lock.release()),
	)
	srv.start()
	try:
		errors: list[BaseException] = []

		def worker(idx: int) -> None:
			try:
				with socket.create_connection(("127.0.0.1", srv.port), timeout=3.0) as s:
					s.sendall(protocol.encodeFrame(_helloPayload(srv.token)))
					ack = protocol.readFrame(s)
					assert ack is not None and ack.get("ok") is True
					for seq in range(10):
						s.sendall(
							protocol.encodeFrame(protocol.makeEvent("test.ev", {"worker": idx, "seq": seq}))
						)
						s.sendall(protocol.encodeFrame(protocol.makeRequest(seq + 2, "ping", {})))
						resp = protocol.readFrame(s)
						assert resp is not None and resp.get("ok") is True
			except BaseException as exc:  # noqa: BLE001
				errors.append(exc)

		threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
		for t in threads:
			t.start()
		for t in threads:
			t.join(timeout=5.0)
			assert not t.is_alive()

		assert not errors, f"concurrent event/RPC errors: {errors}"
		assert "core" not in sys.modules
		srv.pumpAll()
		assert len(received) == 40
	finally:
		srv.stop()
	assert "core" not in sys.modules


def test_secureModeDisablesGlobalServerAndPumpIsNoop(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	_protocol, serverMod = wineModules
	serverMod.stop()
	infoPath = tmp_path / "secure-bridge.json"
	monkeypatch.setenv("LINDA_WINE_BRIDGE_INFO", str(infoPath))
	monkeypatch.delenv("LINDA_WINE_BRIDGE", raising=False)
	monkeypatch.setitem(
		sys.modules,
		"globalVars",
		types.SimpleNamespace(appArgs=types.SimpleNamespace(secure=True)),
	)

	serverMod.start()
	assert not serverMod.isRunning()
	assert serverMod.getServer() is None
	assert not infoPath.exists()
	serverMod.pumpAll()
	serverMod.stop()


@pytest.mark.parametrize(
	"badSocket",
	[
		"0.0.0.0:12345",
		"192.168.1.10:12345",
		"example.com:12345",
		"[::1]:12345",
		"127.0.0.2:12345",
		"127.0.0.1:65536",
		"127.0.0.1:-1",
		"notaport",
	],
)
def test_bindOverrideRejectsNonLoopbackAndInvalidPorts(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
	badSocket: str,
) -> None:
	_protocol, serverMod = wineModules
	infoPath = tmp_path / "bad-bind.json"
	monkeypatch.setenv("LINDA_WINE_BRIDGE_INFO", str(infoPath))
	monkeypatch.setenv("LINDA_WINE_BRIDGE_SOCKET", badSocket)
	monkeypatch.delenv("LINDA_WINE_BRIDGE", raising=False)

	with pytest.raises(ValueError):
		serverMod.parseBindOverride()

	srv = serverMod.WineBridgeServer()
	with pytest.raises(ValueError):
		srv.start()
	assert not infoPath.exists()


def test_pumpAllWhenBridgeDisabledIsNoop(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	_protocol, serverMod = wineModules
	serverMod.stop()
	infoPath = tmp_path / "disabled-bridge.json"
	monkeypatch.setenv("LINDA_WINE_BRIDGE_INFO", str(infoPath))
	monkeypatch.setenv("LINDA_WINE_BRIDGE", "off")

	serverMod.start()
	assert not serverMod.isRunning()
	serverMod.pumpAll()
	serverMod.stop()
	assert not infoPath.exists()


def test_runtimeDirPermissionAndSymlinkRejectedAtStart(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	_protocol, serverMod = wineModules
	monkeypatch.delenv("LINDA_WINE_BRIDGE_INFO", raising=False)

	xdgPerm = tmp_path / "xdg-perm"
	xdgPerm.mkdir(mode=0o700)
	monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdgPerm))
	srv = serverMod.WineBridgeServer()
	lindaDir = xdgPerm / "linda"
	assert lindaDir.is_dir()
	os.chmod(lindaDir, 0o777)
	with pytest.raises(PermissionError):
		srv.start()
	assert not (lindaDir / "wine-bridge.json").exists()

	xdgSym = tmp_path / "xdg-sym"
	xdgSym.mkdir(mode=0o700)
	symTarget = tmp_path / "sym-target"
	symTarget.mkdir(mode=0o700)
	(xdgSym / "linda").symlink_to(symTarget)
	monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdgSym))
	with pytest.raises(PermissionError):
		serverMod.WineBridgeServer().start()
	assert not (symTarget / "wine-bridge.json").exists()


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_discoverInfoOverrideIsStrictWithoutXdgFallback(
	wineModules: tuple[Any, Any],
	winePeDir: Path,
	winePrefix: Path,
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
	arch: str,
) -> None:
	_protocol, serverMod = wineModules
	xdgRun = tmp_path / f"xdg-strict-{arch}"
	xdgRun.mkdir(mode=0o700)
	monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdgRun))
	monkeypatch.delenv("LINDA_WINE_BRIDGE_INFO", raising=False)

	srv = serverMod.WineBridgeServer()
	srv.start()
	try:
		assert (xdgRun / "linda" / "wine-bridge.json").is_file()
		missingInfo = tmp_path / f"nonexistent-{arch}.json"
		res = _runWine(
			winePrefix,
			_exeForArch(winePeDir, arch),
			"hello",
			env={
				"XDG_RUNTIME_DIR": str(xdgRun),
				"LINDA_WINE_BRIDGE_INFO": str(missingInfo),
			},
		)
		assert res.returncode == 3, f"expected strict NOT_FOUND (3), got {res.returncode}: {res.stderr}"
	finally:
		srv.stop()


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_concurrentCloseWhileCallAndPullActive(
	wineModules: tuple[Any, Any],
	winePeDir: Path,
	winePrefix: Path,
	tmp_path: Path,
	arch: str,
) -> None:
	_protocol, serverMod = wineModules
	infoPath = tmp_path / f"bridge-cclose-{arch}.json"
	srv = serverMod.WineBridgeServer(infoPath=str(infoPath))
	srv.registerRequestHandler("test.block", lambda session, method, params, respond: None)
	srv.start()
	try:
		res = _runWine(
			winePrefix,
			_exeForArch(winePeDir, arch),
			"concurrent-close",
			"5",
			env={"LINDA_WINE_BRIDGE_INFO": str(infoPath)},
			timeout=30.0,
		)
		assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"
		assert json.loads(res.stdout) == {"ok": True, "rounds": 5}
	finally:
		srv.stop()


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_stalledCloseDoesNotDeadlockOnWriteLock(
	wineModules: tuple[Any, Any],
	winePeDir: Path,
	winePrefix: Path,
	tmp_path: Path,
	arch: str,
) -> None:
	protocol, _serverMod = wineModules
	infoPath = tmp_path / f"bridge-stalled-{arch}.json"
	token = "stalled-test-token-0123456789abcdef"
	stopPeer = threading.Event()
	peerErrors: list[BaseException] = []

	listenSock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
	listenSock.bind(("127.0.0.1", 0))
	listenSock.listen(4)
	listenSock.settimeout(1.0)
	port = listenSock.getsockname()[1]

	infoPath.write_text(
		json.dumps(
			{
				"port": port,
				"token": token,
				"pid": os.getpid(),
				"protocolVersion": protocol.PROTOCOL_VERSION,
			}
		),
		encoding="utf-8",
	)

	def stalledPeer() -> None:
		conn: socket.socket | None = None
		try:
			while not stopPeer.is_set():
				try:
					conn, _addr = listenSock.accept()
					break
				except TimeoutError:
					continue
			if conn is None:
				return
			conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
			conn.settimeout(5.0)
			hello = protocol.readFrame(conn)
			assert hello is not None and hello.get("type") == "hello"
			assert hello.get("token") == token
			conn.sendall(protocol.encodeFrame(protocol.makeHelloResponse(hello["id"], 1)))
			# Intentionally stop calling recv() so client's TCP send buffer fills and send() blocks.
			stopPeer.wait(timeout=20.0)
		except BaseException as exc:  # noqa: BLE001
			peerErrors.append(exc)
		finally:
			if conn is not None:
				conn.close()

	peerThread = threading.Thread(target=stalledPeer, daemon=True)
	peerThread.start()
	try:
		res = _runWine(
			winePrefix,
			_exeForArch(winePeDir, arch),
			"stalled-close",
			env={"LINDA_WINE_BRIDGE_INFO": str(infoPath)},
			timeout=20.0,
		)
		assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"
		data = json.loads(res.stdout)
		assert data["ok"] is True
		assert data["sent"] >= 1
		assert data["closeMs"] < 2000
		assert not peerErrors, f"peer errors: {peerErrors}"
	finally:
		stopPeer.set()
		peerThread.join(timeout=5.0)
		listenSock.close()


def test_serverInitRejectsNonFiniteAuthTimeoutAndInvalidBindPort(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
) -> None:
	_protocol, serverMod = wineModules
	infoPath = str(tmp_path / "ctor-bounds.json")

	for badTimeout in (float("nan"), float("inf"), float("-inf"), 0, 0.0, -1.5, True, False, "1.0"):
		with pytest.raises(ValueError):
			serverMod.WineBridgeServer(infoPath=infoPath, authTimeout=badTimeout)

	for badPort in (True, False, -1, 65536, 1.5, "8080"):
		with pytest.raises(ValueError):
			serverMod.WineBridgeServer(infoPath=infoPath, bindPort=badPort)

	srvZero = serverMod.WineBridgeServer(infoPath=infoPath, bindPort=0)
	assert srvZero._bindPortOverride == 0
	srvMax = serverMod.WineBridgeServer(infoPath=infoPath, bindPort=65535)
	assert srvMax._bindPortOverride == 65535


def test_helloBoolIdRejectedWithInvalidParams(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
) -> None:
	protocol, serverMod = wineModules
	srv = serverMod.WineBridgeServer(infoPath=str(tmp_path / "hello-bool-id.json"))
	srv.start()
	try:
		for badId in (True, False, 0, -1, "1"):
			with socket.create_connection(("127.0.0.1", srv.port), timeout=2.0) as s:
				s.sendall(protocol.encodeFrame(_helloPayload(srv.token, id=badId)))
				resp = protocol.readFrame(s)
				assert resp is not None
				assert resp.get("ok") is False
				assert not isinstance(resp.get("id"), bool)
				assert resp.get("error", {}).get("code") == protocol.ERR_INVALID_PARAMS
		assert not srv.getSessions()
	finally:
		srv.stop()


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_embeddedNulInMethodRejectedOnWineClient(
	wineModules: tuple[Any, Any],
	winePeDir: Path,
	winePrefix: Path,
	tmp_path: Path,
	arch: str,
) -> None:
	protocol, _serverMod = wineModules
	infoPath = tmp_path / f"bridge-nul-method-{arch}.json"
	token = "nul-method-test-token-0123456789ab"
	peerResults: dict[str, Any] = {}
	peerErrors: list[BaseException] = []
	stopPeer = threading.Event()

	listenSock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
	listenSock.bind(("127.0.0.1", 0))
	listenSock.listen(4)
	listenSock.settimeout(1.0)
	port = listenSock.getsockname()[1]

	infoPath.write_text(
		json.dumps(
			{
				"port": port,
				"token": token,
				"pid": os.getpid(),
				"protocolVersion": protocol.PROTOCOL_VERSION,
			}
		),
		encoding="utf-8",
	)

	def runPeer() -> None:
		conn: socket.socket | None = None
		try:
			while not stopPeer.is_set():
				try:
					conn, _addr = listenSock.accept()
					break
				except TimeoutError:
					continue
			if conn is None:
				return
			conn.settimeout(5.0)
			hello = protocol.readFrame(conn)
			assert hello is not None and hello.get("type") == "hello"
			conn.sendall(protocol.encodeFrame(protocol.makeHelloResponse(hello["id"], 1)))

			ready = protocol.readFrame(conn)
			assert ready is not None and ready.get("method") == "test.ready"

			# Inject embedded NUL event and request ahead of valid frames.
			conn.sendall(protocol.encodeFrame(protocol.makeEvent("bad\u0000event", {"evil": 1})))
			conn.sendall(protocol.encodeFrame(protocol.makeRequest(50, "test.ping\u0000evil", {})))
			conn.sendall(protocol.encodeFrame(protocol.makeEvent("test.good", {"ok": 1})))
			conn.sendall(protocol.encodeFrame(protocol.makeRequest(51, "test.ping", {})))
			conn.sendall(protocol.encodeFrame(protocol.makeRequest(52, "test.shutdown", {})))

			resp1 = protocol.readFrame(conn)
			resp2 = protocol.readFrame(conn)
			peerResults["resp1"] = resp1
			peerResults["resp2"] = resp2
		except BaseException as exc:  # noqa: BLE001
			peerErrors.append(exc)
		finally:
			if conn is not None:
				conn.close()

	peerThread = threading.Thread(target=runPeer, daemon=True)
	peerThread.start()
	try:
		res = _runWine(
			winePrefix,
			_exeForArch(winePeDir, arch),
			"bidir-serve",
			env={"LINDA_WINE_BRIDGE_INFO": str(infoPath)},
			timeout=20.0,
		)
		peerThread.join(timeout=5.0)
		assert not peerErrors, f"peer errors: {peerErrors}"
		assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"
		assert peerResults.get("resp1", {}).get("id") == 51
		assert peerResults.get("resp1", {}).get("result") == {"pong": True}
		assert peerResults.get("resp2", {}).get("id") == 52
		assert peerResults.get("resp2", {}).get("result") == {"bye": True}
		summary = json.loads(res.stdout)
		assert summary["ok"] is True
		assert summary["events"] == [{"method": "test.good", "params": {"ok": 1}}]
	finally:
		stopPeer.set()
		peerThread.join(timeout=5.0)
		listenSock.close()


def test_encodeFrameRejectsNonFiniteFloatsAndReadFrameRejectsBareConstants(
	wineModules: tuple[Any, Any],
) -> None:
	protocol, _serverMod = wineModules

	for badFloat in (float("nan"), float("inf"), float("-inf")):
		for msg in (
			protocol.makeEvent("test.bad", {"x": badFloat}),
			protocol.makeRequest(1, "test.bad", {"nested": [badFloat]}),
			protocol.makeResponse(1, {"val": badFloat}),
		):
			with pytest.raises(protocol.ProtocolError):
				protocol.encodeFrame(msg)

	# Non-JSON-serializable objects must still raise TypeError (not silently swallowed).
	with pytest.raises(TypeError):
		protocol.encodeFrame(protocol.makeEvent("test.bad", {"obj": object()}))

	# readFrame must reject non-RFC-8259 bare NaN/Infinity/-Infinity tokens while accepting string literals.
	for badLiteral in (b"NaN", b"Infinity", b"-Infinity"):
		payload = b'{"type":"event","method":"t","params":{"x":' + badLiteral + b"}}"
		rawFrame = protocol.HEADER_STRUCT.pack(len(payload)) + payload
		s1, s2 = socket.socketpair()
		try:
			s1.sendall(rawFrame)
			with pytest.raises(protocol.ProtocolError):
				protocol.readFrame(s2)
		finally:
			s1.close()
			s2.close()

	# Valid JSON strings containing "NaN" or "Infinity" must still round-trip cleanly.
	s1, s2 = socket.socketpair()
	try:
		s1.sendall(protocol.encodeFrame(protocol.makeEvent("test.ok", {"text": "NaN Infinity -Infinity"})))
		decoded = protocol.readFrame(s2)
		assert decoded is not None
		assert decoded["params"] == {"text": "NaN Infinity -Infinity"}
	finally:
		s1.close()
		s2.close()


def test_sessionCallCleansPendingCallsOnEncodeAndSendErrors(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
) -> None:
	protocol, serverMod = wineModules
	srv = serverMod.WineBridgeServer(infoPath=str(tmp_path / "pending-cleanup.json"))
	srv.start()
	stopPeer = threading.Event()
	peerErrors: list[BaseException] = []

	def peerLoop(sock: socket.socket) -> None:
		try:
			sock.settimeout(5.0)
			sock.sendall(protocol.encodeFrame(_helloPayload(srv.token, id=1)))
			helloResp = protocol.readFrame(sock)
			assert helloResp is not None and helloResp["ok"] is True
			while not stopPeer.is_set():
				try:
					req = protocol.readFrame(sock)
				except TimeoutError:
					continue
				if req is None:
					break
				if req.get("type") == "request":
					sock.sendall(
						protocol.encodeFrame(
							protocol.makeResponse(req["id"], {"echo": req.get("method")}),
						)
					)
		except (OSError, protocol.ProtocolError):
			if not stopPeer.is_set():
				raise
		except BaseException as exc:  # noqa: BLE001
			peerErrors.append(exc)

	clientSock = socket.create_connection(("127.0.0.1", srv.port), timeout=5.0)
	peerThread = threading.Thread(target=peerLoop, args=(clientSock,), daemon=True)
	peerThread.start()
	try:
		deadline = time.monotonic() + 5.0
		while not srv.getSessions() and time.monotonic() < deadline:
			time.sleep(0.01)
		sessions = srv.getSessions()
		assert len(sessions) == 1
		sess = sessions[0]

		# 1. Oversized payload raises ProtocolError and leaves _pendingCalls empty.
		with pytest.raises(protocol.ProtocolError):
			sess.call("test.big", {"b": "a" * (protocol.MAX_FRAME_SIZE + 1)}, timeout=1.0)
		assert len(sess._pendingCalls) == 0

		# 2. Non-finite float raises ProtocolError and leaves _pendingCalls empty.
		for badFloat in (float("nan"), float("inf"), float("-inf")):
			with pytest.raises(protocol.ProtocolError):
				sess.call("test.nan", {"x": badFloat}, timeout=1.0)
			assert len(sess._pendingCalls) == 0

		# 3. Non-JSON-serializable object raises TypeError and leaves _pendingCalls empty.
		with pytest.raises(TypeError):
			sess.call("test.type", {"obj": object()}, timeout=1.0)
		assert len(sess._pendingCalls) == 0

		# 4. sendFrameBytes failure raises ConnectionError and leaves _pendingCalls empty.
		origSendFrameBytes = sess.sendFrameBytes
		sess.sendFrameBytes = lambda _data: False  # type: ignore[method-assign]
		try:
			with pytest.raises(ConnectionError):
				sess.call("test.queueFull", {}, timeout=1.0)
		finally:
			sess.sendFrameBytes = origSendFrameBytes  # type: ignore[method-assign]
		assert len(sess._pendingCalls) == 0

		# 5. Live session remains completely healthy after all failed calls.
		assert sess.call("test.alive", {}, timeout=2.0) == {"echo": "test.alive"}
		assert len(sess._pendingCalls) == 0
		assert not peerErrors, f"peer errors: {peerErrors}"
	finally:
		stopPeer.set()
		clientSock.close()
		peerThread.join(timeout=5.0)
		srv.stop()


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_sessionCallEncodeErrorDoesNotLeakOrBreakWineClient(
	wineModules: tuple[Any, Any],
	winePeDir: Path,
	winePrefix: Path,
	tmp_path: Path,
	arch: str,
) -> None:
	protocol, serverMod = wineModules
	infoPath = tmp_path / f"bridge-encode-err-{arch}.json"
	readyEvent = threading.Event()
	readySessions: list[Any] = []

	srv = serverMod.WineBridgeServer(infoPath=str(infoPath))
	srv.registerEventListener(
		"test.ready",
		lambda session, method, params: (readySessions.append(session), readyEvent.set()),
	)
	srv.start()
	proc = _spawnWine(
		winePrefix,
		_exeForArch(winePeDir, arch),
		"bidir-serve",
		env={"LINDA_WINE_BRIDGE_INFO": str(infoPath)},
	)
	try:
		deadline = time.monotonic() + 20.0
		while not readyEvent.is_set() and time.monotonic() < deadline:
			srv.pumpAll()
			time.sleep(0.02)
		assert readyEvent.is_set(), "Wine bidir-serve did not send test.ready"
		sess = readySessions[0]

		with pytest.raises(protocol.ProtocolError):
			sess.call("test.nan", {"x": float("nan")}, timeout=2.0)
		assert len(sess._pendingCalls) == 0

		with pytest.raises(protocol.ProtocolError):
			sess.call("test.big", {"b": "a" * (protocol.MAX_FRAME_SIZE + 1)}, timeout=2.0)
		assert len(sess._pendingCalls) == 0

		with pytest.raises(TypeError):
			sess.call("test.type", {"obj": object()}, timeout=2.0)
		assert len(sess._pendingCalls) == 0

		# Live Wine x64/x86 session must still respond cleanly to subsequent RPCs.
		assert sess.call("test.ping", {}, timeout=5.0) == {"pong": True}
		assert sess.call("test.shutdown", {}, timeout=5.0) == {"bye": True}
		assert len(sess._pendingCalls) == 0

		stdout, stderr = proc.communicate(timeout=15.0)
		assert proc.returncode == 0, f"{stdout}\n{stderr}"
		summary = json.loads(stdout)
		assert summary["ok"] is True
	finally:
		if proc.poll() is None:
			proc.kill()
			proc.wait(timeout=5.0)
		srv.stop()


def test_sendResponseEncodeFailuresSendBoundedInternalError(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
) -> None:
	protocol, serverMod = wineModules
	srv = serverMod.WineBridgeServer(infoPath=str(tmp_path / "send-response-fallback.json"))
	workerErrors: list[BaseException] = []
	workerThreads: list[threading.Thread] = []
	respondResults: list[tuple[str, bool, bool]] = []

	circular: dict[str, Any] = {}
	circular["self"] = circular

	def makeSyncHandler(name: str, result: Any) -> Any:
		def _handler(session: Any, method: str, params: dict[str, Any], respond: Any) -> None:
			first = respond(True, result, 0, "")
			second = respond(True, {"duplicate": True}, 0, "")
			respondResults.append((name, first, second))

		return _handler

	def makeAsyncHandler(name: str, ok: bool, result: Any, code: Any, msg: Any) -> Any:
		def _handler(session: Any, method: str, params: dict[str, Any], respond: Any) -> None:
			def _worker() -> None:
				try:
					first = respond(ok, result, code, msg)
					second = respond(False, None, 500, "duplicate")
					respondResults.append((name, first, second))
				except BaseException as exc:  # noqa: BLE001
					workerErrors.append(exc)

			thr = threading.Thread(target=_worker, daemon=True)
			workerThreads.append(thr)
			thr.start()

		return _handler

	srv.registerRequestHandler("sync.nan", makeSyncHandler("sync.nan", {"x": float("nan")}))
	srv.registerRequestHandler("sync.inf", makeSyncHandler("sync.inf", {"x": float("inf")}))
	srv.registerRequestHandler("sync.ninf", makeSyncHandler("sync.ninf", {"x": float("-inf")}))
	srv.registerRequestHandler("sync.circ", makeSyncHandler("sync.circ", circular))
	srv.registerRequestHandler("sync.surrogate", makeSyncHandler("sync.surrogate", {"s": "\ud800bad"}))
	srv.registerRequestHandler(
		"sync.big",
		makeSyncHandler("sync.big", {"b": "a" * (protocol.MAX_FRAME_SIZE + 1)}),
	)
	srv.registerRequestHandler("sync.type", makeSyncHandler("sync.type", {"o": object()}))

	srv.registerRequestHandler(
		"sync.badErr",
		lambda s, m, p, respond: respond(False, None, True, "bool-code"),
	)
	srv.registerRequestHandler(
		"sync.badErrMsgType",
		lambda s, m, p, respond: respond(False, None, 500, object()),
	)
	srv.registerRequestHandler(
		"sync.badErrSurrogate",
		lambda s, m, p, respond: respond(False, None, 422, "\ud800err"),
	)

	srv.registerRequestHandler(
		"async.nan",
		makeAsyncHandler("async.nan", True, {"x": float("nan")}, 0, ""),
	)
	srv.registerRequestHandler(
		"async.type",
		makeAsyncHandler("async.type", True, {"o": object()}, 0, ""),
	)
	srv.registerRequestHandler(
		"async.bigErr",
		makeAsyncHandler("async.bigErr", False, None, 500, "x" * (protocol.MAX_FRAME_SIZE + 100)),
	)
	srv.registerRequestHandler(
		"async.badErrCode",
		makeAsyncHandler("async.badErrCode", False, None, "not-an-int", "bad-code"),
	)

	srv.start()
	try:
		with socket.create_connection(("127.0.0.1", srv.port), timeout=1.5) as sock:
			sock.settimeout(1.5)
			sock.sendall(protocol.encodeFrame(_helloPayload(srv.token, id=1)))
			ack = protocol.readFrame(sock)
			assert ack is not None and ack.get("ok") is True

			badMethods = (
				"sync.nan",
				"sync.inf",
				"sync.ninf",
				"sync.circ",
				"sync.surrogate",
				"sync.big",
				"sync.type",
				"sync.badErr",
				"sync.badErrMsgType",
				"sync.badErrSurrogate",
				"async.nan",
				"async.type",
				"async.bigErr",
				"async.badErrCode",
			)
			for idx, method in enumerate(badMethods, start=2):
				sock.sendall(protocol.encodeFrame(protocol.makeRequest(idx, method, {})))
				resp = protocol.readFrame(sock)
				assert resp is not None, f"{method}: expected error frame, got EOF"
				assert resp.get("type") == "response"
				assert resp.get("id") == idx
				assert resp.get("ok") is False
				err = resp.get("error")
				assert isinstance(err, dict), f"{method}: {resp!r}"
				assert err.get("code") == protocol.ERR_INTERNAL and not isinstance(err.get("code"), bool)
				msg = err.get("message")
				assert isinstance(msg, str) and len(msg) <= 1024
				assert "Failed to encode response:" in msg

			for thr in workerThreads:
				thr.join(timeout=2.0)
				assert not thr.is_alive()
			assert not workerErrors, f"async worker thread crashed: {workerErrors}"
			for name, first, second in respondResults:
				assert first is True, f"{name}: first respond returned False"
				assert second is False, f"{name}: duplicate respond returned True"

			# Direct session.sendResponse with unencodable objects must not raise and must send ERR_INTERNAL.
			sessions = srv.getSessions()
			assert len(sessions) == 1
			sess = sessions[0]
			assert sess.sendResponse(900, True, {"obj": object()}, 0, "") is True
			directResp = protocol.readFrame(sock)
			assert directResp is not None and directResp.get("id") == 900
			assert directResp.get("ok") is False
			assert directResp.get("error", {}).get("code") == protocol.ERR_INTERNAL

			# Session remains completely healthy afterward.
			sock.sendall(protocol.encodeFrame(protocol.makeRequest(901, "ping", {})))
			pong = protocol.readFrame(sock)
			assert pong is not None
			assert pong.get("id") == 901
			assert pong.get("ok") is True
			assert pong.get("result") == {"pong": True, "sessionId": sess.sessionId}
	finally:
		srv.stop()


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_liveWineClientReceivesImmediateRemoteErrorOnBadServerResponses(
	wineModules: tuple[Any, Any],
	winePeDir: Path,
	winePrefix: Path,
	tmp_path: Path,
	arch: str,
) -> None:
	protocol, serverMod = wineModules
	infoPath = tmp_path / f"bridge-bad-resp-{arch}.json"

	cSrc = tmp_path / f"bad_resp_probe_{arch}.c"
	cExe = tmp_path / f"bad_resp_probe_{arch}.exe"
	cSrc.write_text(
		"""\
#include "linda_ipc.h"
#include <windows.h>
#include <stdio.h>
#include <string.h>

static void run_bad_call(
	linda_ipc_client_t *client,
	const char *method,
	int *out_rc,
	ULONGLONG *out_ms,
	char *out_err_buf,
	size_t out_err_cap
) {
	char *res_json = NULL;
	char *err_json = NULL;
	ULONGLONG t0 = GetTickCount64();
	linda_ipc_err_t rc = linda_ipc_call(client, method, "{}", 2000, &res_json, &err_json);
	*out_ms = GetTickCount64() - t0;
	*out_rc = (int)rc;
	if (err_json) {
		snprintf(out_err_buf, out_err_cap, "%s", err_json);
	} else {
		snprintf(out_err_buf, out_err_cap, "null");
	}
	linda_ipc_free(res_json);
	linda_ipc_free(err_json);
}

int wmain(void) {
	linda_ipc_endpoint_t ep;
	if (linda_ipc_discover(&ep) != LINDA_IPC_OK) return 3;
	linda_ipc_config_t cfg;
	memset(&cfg, 0, sizeof(cfg));
	linda_ipc_client_t *client = NULL;
	if (linda_ipc_connect(&ep, &cfg, &client) != LINDA_IPC_OK) return 2;

	int rc_nan = 0, rc_type = 0, rc_async_nan = 0, rc_big_err = 0;
	ULONGLONG ms_nan = 0, ms_type = 0, ms_async_nan = 0, ms_big_err = 0;
	char err_nan[1024], err_type[1024], err_async_nan[1024], err_big_err[1024];
	run_bad_call(client, "test.badNan", &rc_nan, &ms_nan, err_nan, sizeof(err_nan));
	run_bad_call(client, "test.badType", &rc_type, &ms_type, err_type, sizeof(err_type));
	run_bad_call(client, "test.asyncNan", &rc_async_nan, &ms_async_nan, err_async_nan, sizeof(err_async_nan));
	run_bad_call(client, "test.bigErr", &rc_big_err, &ms_big_err, err_big_err, sizeof(err_big_err));

	char *ping_res = NULL, *ping_err = NULL;
	linda_ipc_err_t rc_ping = linda_ipc_call(client, "ping", "{}", 2000, &ping_res, &ping_err);
	printf(
		"{\\"rc_nan\\":%d,\\"ms_nan\\":%llu,\\"err_nan\\":%s,"
		"\\"rc_type\\":%d,\\"ms_type\\":%llu,\\"err_type\\":%s,"
		"\\"rc_async_nan\\":%d,\\"ms_async_nan\\":%llu,\\"err_async_nan\\":%s,"
		"\\"rc_big_err\\":%d,\\"ms_big_err\\":%llu,\\"err_big_err\\":%s,"
		"\\"rc_ping\\":%d,\\"ping_res\\":%s}\\n",
		rc_nan, (unsigned long long)ms_nan, err_nan,
		rc_type, (unsigned long long)ms_type, err_type,
		rc_async_nan, (unsigned long long)ms_async_nan, err_async_nan,
		rc_big_err, (unsigned long long)ms_big_err, err_big_err,
		(int)rc_ping, ping_res ? ping_res : "null"
	);
	fflush(stdout);
	linda_ipc_free(ping_res);
	linda_ipc_free(ping_err);
	linda_ipc_close(client);
	return 0;
}
""",
		encoding="utf-8",
	)

	cc = "x86_64-w64-mingw32-gcc" if arch == "x64" else "i686-w64-mingw32-gcc"
	bits = "64" if arch == "x64" else "32"
	mcfgEnv = "LINDA_MINGW64_MCFGTHREAD_LIB" if arch == "x64" else "LINDA_MINGW32_MCFGTHREAD_LIB"
	mcfgDir = os.environ.get(mcfgEnv, "")
	compileCmd = [
		cc,
		"-std=c11",
		"-O2",
		"-Wall",
		"-Wextra",
		"-Werror",
		"-DWIN32_LEAN_AND_MEAN",
		"-DNOMINMAX",
		"-D_WIN32_WINNT=0x0601",
		"-DUNICODE",
		"-D_UNICODE",
		f"-I{harness.ROOT / 'wine' / 'common'}",
		f"-m{bits}",
		"-municode",
		"-static",
		"-static-libgcc",
	]
	if mcfgDir:
		compileCmd.append(f"-L{mcfgDir}")
	compileCmd.extend(
		[
			"-o",
			str(cExe),
			str(cSrc),
			str(winePeDir / f"lib{bits}" / "liblinda_ipc.a"),
			"-lws2_32",
		]
	)
	comp = subprocess.run(compileCmd, capture_output=True, text=True, timeout=30, check=False)
	assert comp.returncode == 0, f"probe compile failed:\n{comp.stdout}\n{comp.stderr}"

	workerThreads: list[threading.Thread] = []
	workerErrors: list[BaseException] = []

	def onAsyncNan(session: Any, method: str, params: dict[str, Any], respond: Any) -> None:
		def _worker() -> None:
			try:
				respond(True, {"x": float("nan")}, 0, "")
			except BaseException as exc:  # noqa: BLE001
				workerErrors.append(exc)

		thr = threading.Thread(target=_worker, daemon=True)
		workerThreads.append(thr)
		thr.start()

	srv = serverMod.WineBridgeServer(infoPath=str(infoPath))
	srv.registerRequestHandler(
		"test.badNan",
		lambda s, m, p, respond: respond(True, {"x": float("nan")}, 0, ""),
	)
	srv.registerRequestHandler(
		"test.badType",
		lambda s, m, p, respond: respond(True, {"o": object()}, 0, ""),
	)
	srv.registerRequestHandler("test.asyncNan", onAsyncNan)
	srv.registerRequestHandler(
		"test.bigErr",
		lambda s, m, p, respond: respond(False, None, 500, "x" * (protocol.MAX_FRAME_SIZE + 100)),
	)
	srv.start()
	try:
		res = _runWine(
			winePrefix,
			cExe,
			env={"LINDA_WINE_BRIDGE_INFO": str(infoPath)},
			timeout=30.0,
		)
		for thr in workerThreads:
			thr.join(timeout=2.0)
			assert not thr.is_alive()
		assert not workerErrors, f"async worker crashed: {workerErrors}"
		assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"
		data = json.loads(res.stdout)

		# LINDA_IPC_ERR_REMOTE == -8 (not LINDA_IPC_ERR_TIMEOUT == -6).
		for key in ("nan", "type", "async_nan", "big_err"):
			assert data[f"rc_{key}"] == -8, f"{key}: {data!r}"
			assert data[f"ms_{key}"] < 1000, f"{key} took too long (possible timeout): {data!r}"
			errObj = data[f"err_{key}"]
			assert isinstance(errObj, dict)
			assert errObj.get("code") == protocol.ERR_INTERNAL
			assert "Failed to encode response:" in errObj.get("message", "")

		assert data["rc_ping"] == 0, data
		assert data["ping_res"]["pong"] is True, data
		assert data["ping_res"]["sessionId"] >= 1, data
	finally:
		srv.stop()


def test_lindaStartsCleanlyWhenWineBridgeBindFails(tmp_path: Path) -> None:
	infoPath = tmp_path / "busy-bridge.json"
	with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
		blocker.bind(("127.0.0.1", 0))
		blocker.listen(1)
		busyPort = blocker.getsockname()[1]

		with DesktopSession(tmp_path / "desktop") as desktop:
			nvda = desktop.startNVDA(
				SESSION_CONFIG,
				env={
					"LINDA_WINE_BRIDGE_SOCKET": f"127.0.0.1:{busyPort}",
					"LINDA_WINE_BRIDGE_INFO": str(infoPath),
				},
			)
			deadline = time.monotonic() + STARTUP_BOUND
			while "NVDA initialized" not in nvda.text("nvda.log"):
				assert time.monotonic() < deadline and nvda.process.poll() is None, nvda.describe()
				time.sleep(0.05)

			logText = nvda.text("nvda.log")
			assert "Failed to start Wine bridge server" in logText
			assert "core failure" not in logText
			assert not infoPath.exists()
			desktop.close()
			assert nvda.process.returncode == 0, nvda.describe()


def test_nonAsciiTokenReturnsAuthFailedAndDoesNotBreakStop(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
) -> None:
	protocol, serverMod = wineModules
	infoPath = tmp_path / "nonascii-token.json"
	srv = serverMod.WineBridgeServer(infoPath=str(infoPath))
	srv.start()
	try:
		for badToken in ("caf\u00e9", "\ud800bad"):
			with socket.create_connection(("127.0.0.1", srv.port), timeout=2.0) as sock:
				if badToken == "\ud800bad":
					rawPayload = json.dumps(
						_helloPayload(badToken, id=7),
						ensure_ascii=True,
						separators=(",", ":"),
					).encode("utf-8")
					sock.sendall(protocol.HEADER_STRUCT.pack(len(rawPayload)) + rawPayload)
				else:
					sock.sendall(protocol.encodeFrame(_helloPayload(badToken, id=7)))
				resp = protocol.readFrame(sock)
				assert resp is not None
				assert resp.get("id") == 7
				assert resp.get("ok") is False
				assert resp.get("error", {}).get("code") == protocol.ERR_AUTH_FAILED

		assert not srv.getSessions()

		# Tampered discovery file with non-ASCII token must not crash srv.stop().
		infoPath.write_text(
			json.dumps(
				{
					"port": srv.port,
					"token": "caf\u00e9",
					"pid": os.getpid(),
					"protocolVersion": protocol.PROTOCOL_VERSION,
				},
				ensure_ascii=False,
			),
			encoding="utf-8",
		)
	finally:
		srv.stop()

	assert _lindaBridgeThreads() == []
	assert infoPath.exists()


def test_shmCreateAndRemoveValidation(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	_protocol, serverMod = wineModules
	xdgRun = tmp_path / "xdg-shm-val"
	xdgRun.mkdir(mode=0o700)
	monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdgRun))

	srv = serverMod.WineBridgeServer(infoPath=str(tmp_path / "shm-val.json"))
	try:
		for badSize in (True, False, 0, -1, 1.5, "4096"):
			with pytest.raises(ValueError):
				srv.createShmFile(badSize)

		for badTag in ("", "../x", "a/b", "a\\b", "a\x00b", "a\nb", "bad tag", 123):
			with pytest.raises(ValueError):
				srv.createShmFile(4096, tag=badTag)

		shmPath = srv.createShmFile(4096, tag="valid_Tag-1")
		assert Path(shmPath).is_file()
		assert stat.S_IMODE(Path(shmPath).stat().st_mode) == 0o600

		unrelated = tmp_path / "do_not_delete.txt"
		unrelated.write_text("KEEP_ME", encoding="utf-8")
		srv.removeShmFile(str(unrelated))
		assert unrelated.is_file()
		assert unrelated.read_text(encoding="utf-8") == "KEEP_ME"

		srv.removeShmFile(shmPath)
		assert not Path(shmPath).exists()
	finally:
		srv.stop()


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_liveWineShmRejectsParentTraversal(
	winePeDir: Path,
	winePrefix: Path,
	tmp_path: Path,
	arch: str,
) -> None:
	subDir = tmp_path / f"sub-{arch}"
	subDir.mkdir()
	victim = tmp_path / f"victim-{arch}.bin"
	victim.write_bytes(b"V" * 4096)
	good = tmp_path / f"wine-shm-legit-{arch}.bin"
	good.write_bytes(b"G" * 4096)

	posixTraversal = f"{subDir}/../{victim.name}"
	winTraversal = f"Z:{str(subDir).replace('/', '\\\\')}\\\\..\\\\{victim.name}"

	cSrc = tmp_path / f"shm_trav_probe_{arch}.c"
	cExe = tmp_path / f"shm_trav_probe_{arch}.exe"
	cSrc.write_text(
		"""\
#include "linda_ipc.h"
#include "linda_utf.h"
#include <stdio.h>
#include <stdlib.h>

static char *utf8_arg(const wchar_t *w) {
	char *out = NULL;
	return linda_utf16_to_utf8(w, &out, NULL) ? out : NULL;
}

int wmain(int argc, wchar_t **argv) {
	if (argc < 4) return 1;
	char *p_posix = utf8_arg(argv[1]);
	char *p_win = utf8_arg(argv[2]);
	char *p_good = utf8_arg(argv[3]);
	if (!p_posix || !p_win || !p_good) return 1;

	linda_shm_t shm;
	int rc_posix = (int)linda_shm_open(p_posix, 4, false, &shm);
	if (rc_posix == LINDA_IPC_OK) linda_shm_close(&shm);
	int rc_win = (int)linda_shm_open(p_win, 4, false, &shm);
	if (rc_win == LINDA_IPC_OK) linda_shm_close(&shm);
	int rc_dotdot = (int)linda_shm_open("..", 4, false, &shm);
	if (rc_dotdot == LINDA_IPC_OK) linda_shm_close(&shm);
	int rc_rel_slash = (int)linda_shm_open("../victim.bin", 4, false, &shm);
	if (rc_rel_slash == LINDA_IPC_OK) linda_shm_close(&shm);
	int rc_rel_back = (int)linda_shm_open("..\\\\victim.bin", 4, false, &shm);
	if (rc_rel_back == LINDA_IPC_OK) linda_shm_close(&shm);
	int rc_good = (int)linda_shm_open(p_good, 4096, false, &shm);
	if (rc_good == LINDA_IPC_OK) linda_shm_close(&shm);

	printf(
		"{\\"posix\\":%d,\\"win\\":%d,\\"dotdot\\":%d,"
		"\\"rel_slash\\":%d,\\"rel_back\\":%d,\\"good\\":%d}\\n",
		rc_posix, rc_win, rc_dotdot, rc_rel_slash, rc_rel_back, rc_good
	);
	fflush(stdout);
	free(p_posix);
	free(p_win);
	free(p_good);
	return 0;
}
""",
		encoding="utf-8",
	)

	cc = "x86_64-w64-mingw32-gcc" if arch == "x64" else "i686-w64-mingw32-gcc"
	bits = "64" if arch == "x64" else "32"
	mcfgEnv = "LINDA_MINGW64_MCFGTHREAD_LIB" if arch == "x64" else "LINDA_MINGW32_MCFGTHREAD_LIB"
	mcfgDir = os.environ.get(mcfgEnv, "")
	compileCmd = [
		cc,
		"-std=c11",
		"-O2",
		"-Wall",
		"-Wextra",
		"-Werror",
		"-DWIN32_LEAN_AND_MEAN",
		"-DNOMINMAX",
		"-D_WIN32_WINNT=0x0601",
		"-DUNICODE",
		"-D_UNICODE",
		f"-I{harness.ROOT / 'wine' / 'common'}",
		f"-m{bits}",
		"-municode",
		"-static",
		"-static-libgcc",
	]
	if mcfgDir:
		compileCmd.append(f"-L{mcfgDir}")
	compileCmd.extend(
		[
			"-o",
			str(cExe),
			str(cSrc),
			str(winePeDir / f"lib{bits}" / "liblinda_ipc.a"),
			"-lws2_32",
		]
	)
	comp = subprocess.run(compileCmd, capture_output=True, text=True, timeout=30, check=False)
	assert comp.returncode == 0, f"probe compile failed:\n{comp.stdout}\n{comp.stderr}"

	res = _runWine(winePrefix, cExe, posixTraversal, winTraversal, str(good), timeout=30.0)
	assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"
	data = json.loads(res.stdout)
	for key in ("posix", "win", "dotdot", "rel_slash", "rel_back"):
		assert data[key] == -1, f"{key}: {data!r}"
	assert data["good"] == 0, data


def test_recursionErrorInEncodeSendResponseAndDispatch(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
) -> None:
	protocol, serverMod = wineModules

	deep: Any = 1
	for _ in range(50000):
		deep = [deep]

	with pytest.raises(protocol.ProtocolError):
		protocol.encodeFrame(protocol.makeEvent("test.deep", {"x": deep}))

	srv = serverMod.WineBridgeServer(infoPath=str(tmp_path / "deep-resp.json"))
	workerErrors: list[BaseException] = []
	workerThreads: list[threading.Thread] = []

	def onAsyncDeep(session: Any, method: str, params: dict[str, Any], respond: Any) -> None:
		def _worker() -> None:
			try:
				respond(True, deep, 0, "")
			except BaseException as exc:  # noqa: BLE001
				workerErrors.append(exc)

		thr = threading.Thread(target=_worker, daemon=True)
		workerThreads.append(thr)
		thr.start()

	srv.registerRequestHandler("sync.deep50k", lambda s, m, p, r: r(True, deep, 0, ""))
	srv.registerRequestHandler("async.deep50k", onAsyncDeep)
	srv.registerRequestHandler("sync.raiseInSend", lambda s, m, p, r: r(True, {"ok": True}, 0, ""))
	srv.start()
	try:
		with socket.create_connection(("127.0.0.1", srv.port), timeout=1.5) as sock:
			sock.settimeout(1.5)
			sock.sendall(protocol.encodeFrame(_helloPayload(srv.token, id=1)))
			ack = protocol.readFrame(sock)
			assert ack is not None and ack.get("ok") is True

			for reqId, method in ((2, "sync.deep50k"), (3, "async.deep50k")):
				sock.sendall(protocol.encodeFrame(protocol.makeRequest(reqId, method, {})))
				resp = protocol.readFrame(sock)
				assert resp is not None, f"{method}: got EOF"
				assert resp.get("id") == reqId
				assert resp.get("ok") is False
				assert resp.get("error", {}).get("code") == protocol.ERR_INTERNAL
				assert "Failed to encode response:" in resp.get("error", {}).get("message", "")

			for thr in workerThreads:
				thr.join(timeout=2.0)
				assert not thr.is_alive()
			assert not workerErrors

			# Unexpected error escaping sendResponse inside _dispatchRequest must still emit ERR_INTERNAL.
			sessions = srv.getSessions()
			assert len(sessions) == 1
			sess = sessions[0]
			origSendResponse = sess.sendResponse

			def brokenSendResponse(*args: Any, **kwargs: Any) -> bool:
				raise RuntimeError("boom before queue")

			sess.sendResponse = brokenSendResponse  # type: ignore[method-assign]
			try:
				sock.sendall(protocol.encodeFrame(protocol.makeRequest(4, "sync.raiseInSend", {})))
				errResp = protocol.readFrame(sock)
				assert errResp is not None
				assert errResp.get("id") == 4
				assert errResp.get("ok") is False
				assert errResp.get("error", {}).get("code") == protocol.ERR_INTERNAL
			finally:
				sess.sendResponse = origSendResponse  # type: ignore[method-assign]

			sock.sendall(protocol.encodeFrame(protocol.makeRequest(5, "ping", {})))
			pong = protocol.readFrame(sock)
			assert pong is not None and pong.get("id") == 5 and pong.get("ok") is True
	finally:
		srv.stop()


def test_readFrameRejectsOversizedIntAndDeepNesting(wineModules: tuple[Any, Any]) -> None:
	protocol, _serverMod = wineModules

	badPayloads = (
		b'{"type":"event","method":"x","params":{"n":' + (b"9" * 5000) + b"}}",
		b'{"type":"event","method":"x","params":' + (b"[" * 50000) + b"1" + (b"]" * 50000) + b"}",
	)
	for payload in badPayloads:
		s1, s2 = socket.socketpair()
		try:
			s1.sendall(protocol.HEADER_STRUCT.pack(len(payload)) + payload)
			with pytest.raises(protocol.ProtocolError):
				protocol.readFrame(s2)
		finally:
			s1.close()
			s2.close()


def test_safeStrHandlesBrokenExceptionsAndObjects(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
) -> None:
	protocol, serverMod = wineModules

	class BadException(Exception):
		def __str__(self) -> str:
			raise RuntimeError("boom in BadException.__str__")

	class BadStrObj:
		def __str__(self) -> str:
			raise RuntimeError("boom in BadStrObj.__str__")

		def __repr__(self) -> str:
			raise RuntimeError("boom in BadStrObj.__repr__")

	class BadTypeError(TypeError):
		def __str__(self) -> str:
			raise RuntimeError("boom in BadTypeError.__str__")

	srv = serverMod.WineBridgeServer(infoPath=str(tmp_path / "safestr.json"))
	seenBadEvt2: list[str] = []
	seenGoodEvt: list[str] = []

	def raiseBad(session: Any, method: str, params: dict[str, Any], respond: Any) -> None:
		raise BadException("ignored")

	def badListener(session: Any, method: str, params: dict[str, Any]) -> None:
		raise BadException("listener boom")

	srv.registerRequestHandler("test.badExcStr", raiseBad)
	srv.registerEventListener("evt.bad", badListener)
	srv.registerEventListener("evt.bad", lambda s, m, p: seenBadEvt2.append(m))
	srv.registerEventListener("evt.good", lambda s, m, p: seenGoodEvt.append(m))
	srv.start()
	try:
		# Invalid winePid <= 0 must be rejected with ERR_INVALID_PARAMS.
		for badPid in (0, -1, -42):
			with socket.create_connection(("127.0.0.1", srv.port), timeout=2.0) as badSock:
				badSock.sendall(protocol.encodeFrame(_helloPayload(srv.token, id=1, winePid=badPid)))
				errResp = protocol.readFrame(badSock)
				assert errResp is not None
				assert errResp.get("ok") is False
				assert errResp.get("error", {}).get("code") == protocol.ERR_INVALID_PARAMS

		with socket.create_connection(("127.0.0.1", srv.port), timeout=2.0) as sock:
			sock.settimeout(2.0)
			sock.sendall(protocol.encodeFrame(_helloPayload(srv.token, id=1)))
			ack = protocol.readFrame(sock)
			assert ack is not None and ack.get("ok") is True

			# _dispatchRequest with BadException.__str__: must return ERR_INTERNAL and keep session alive.
			sock.sendall(protocol.encodeFrame(protocol.makeRequest(2, "test.badExcStr", {})))
			resp = protocol.readFrame(sock)
			assert resp is not None
			assert resp.get("id") == 2
			assert resp.get("ok") is False
			assert resp.get("error", {}).get("code") == protocol.ERR_INTERNAL
			assert "BadException" in resp.get("error", {}).get("message", "")

			sock.sendall(protocol.encodeFrame(protocol.makeRequest(3, "ping", {})))
			pong = protocol.readFrame(sock)
			assert pong is not None and pong.get("id") == 3 and pong.get("ok") is True

			# pumpAll with BadException.__str__: must not abort remaining listeners/events.
			sock.sendall(protocol.encodeFrame(protocol.makeEvent("evt.bad", {})))
			sock.sendall(protocol.encodeFrame(protocol.makeEvent("evt.good", {})))
			deadline = time.monotonic() + 2.0
			while len(srv._eventQueue) < 2 and time.monotonic() < deadline:
				time.sleep(0.01)
			srv.pumpAll()
			assert seenBadEvt2 == ["evt.bad"]
			assert seenGoodEvt == ["evt.good"]

			# Direct WineSession edge cases: BadReprObj, BadTypeError, BadStrObj.
			sessions = srv.getSessions()
			assert len(sessions) == 1
			sess = sessions[0]
			assert sess.sendResponse(BadStrObj(), True, {}, 0, "") is False  # type: ignore[arg-type]

			origEncode = protocol.encodeFrame

			def failFirstType(msg: dict[str, Any]) -> bytes:
				if msg.get("id") == 99 and msg.get("ok") is True:
					raise BadTypeError("encode boom")
				return origEncode(msg)

			protocol.encodeFrame = failFirstType  # type: ignore[assignment]
			try:
				assert sess.sendResponse(99, True, {}, 0, "") is True
			finally:
				protocol.encodeFrame = origEncode  # type: ignore[assignment]

			badTypeResp = protocol.readFrame(sock)
			assert badTypeResp is not None and badTypeResp.get("id") == 99
			assert badTypeResp.get("ok") is False
			assert badTypeResp.get("error", {}).get("code") == protocol.ERR_INTERNAL
			assert "BadTypeError" in badTypeResp.get("error", {}).get("message", "")

			# _sendImmediateError with BadStrObj must not raise.
			s1, s2 = socket.socketpair()
			try:
				s2.settimeout(1.0)
				tempSess = serverMod.WineSession(srv, s1, 999)
				tempSess._sendImmediateError(7, protocol.ERR_INTERNAL, BadStrObj())  # type: ignore[arg-type]
				immFrame = protocol.readFrame(s2)
				assert immFrame is not None and immFrame.get("id") == 7
				assert immFrame.get("error", {}).get("message") == "BadStrObj"
			finally:
				s1.close()
				s2.close()
	finally:
		srv.stop()


def test_concurrentStopAndStartDoesNotClobberRestartedServer(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
) -> None:
	protocol, serverMod = wineModules
	infoPath = tmp_path / "concurrent-stop-start.json"
	srv = serverMod.WineBridgeServer(infoPath=str(infoPath))

	for i in range(15):
		srv.start()
		clientSock = socket.create_connection(("127.0.0.1", srv.port), timeout=2.0)
		try:
			clientSock.sendall(protocol.encodeFrame(_helloPayload(srv.token, id=1)))
			ack = protocol.readFrame(clientSock)
			assert ack is not None and ack.get("ok") is True

			errors: list[BaseException] = []

			def stopper(errList: list[BaseException] = errors) -> None:
				try:
					srv.stop(timeout=1.0)
				except BaseException as exc:  # noqa: BLE001
					errList.append(exc)

			def restarter(errList: list[BaseException] = errors) -> None:
				try:
					time.sleep(0.0005)
					srv.stop(timeout=1.0)
					srv.start()
				except BaseException as exc:  # noqa: BLE001
					errList.append(exc)

			t1 = threading.Thread(target=stopper)
			t2 = threading.Thread(target=restarter)
			t1.start()
			t2.start()
			t1.join(timeout=5.0)
			t2.join(timeout=5.0)
			assert not t1.is_alive() and not t2.is_alive()
			assert not errors, f"iter {i}: {errors}"
		finally:
			clientSock.close()

		assert infoPath.is_file(), f"iter {i}: discovery file missing after restart"
		meta = json.loads(infoPath.read_text(encoding="utf-8"))
		assert meta["port"] == srv.port
		with socket.create_connection(("127.0.0.1", meta["port"]), timeout=2.0) as checkSock:
			checkSock.sendall(protocol.encodeFrame(_helloPayload(meta["token"], id=1)))
			ack2 = protocol.readFrame(checkSock)
			assert ack2 is not None and ack2.get("ok") is True
			checkSock.sendall(protocol.encodeFrame(protocol.makeRequest(2, "ping", {})))
			pong = protocol.readFrame(checkSock)
			assert pong is not None and pong.get("id") == 2 and pong.get("ok") is True
		srv.stop()

	assert _lindaBridgeThreads() == []


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_liveWineOversizedOutboundShmFlushAndWhitespaceEnv(
	wineModules: tuple[Any, Any],
	winePeDir: Path,
	winePrefix: Path,
	tmp_path: Path,
	arch: str,
) -> None:
	_protocol, serverMod = wineModules
	xdgRun = tmp_path / f"xdg-ws-{arch}"
	xdgRun.mkdir(mode=0o700)
	shmFile = tmp_path / f"shm-flush-{arch}.bin"
	shmFile.write_bytes(b"A" * 4096)

	cSrc = tmp_path / f"outbound_shm_env_{arch}.c"
	cExe = tmp_path / f"outbound_shm_env_{arch}.exe"
	cSrc.write_text(
		"""\
#include "linda_ipc.h"
#include "linda_utf.h"
#include <windows.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static char *utf8_arg(const wchar_t *w) {
	char *out = NULL;
	return linda_utf16_to_utf8(w, &out, NULL) ? out : NULL;
}

int wmain(int argc, wchar_t **argv) {
	if (argc < 2) return 1;
	char *shm_path = utf8_arg(argv[1]);
	if (!shm_path) return 1;

	/* 1. Whitespace-only LINDA_WINE_BRIDGE_INFO falls back to XDG_RUNTIME_DIR. */
	linda_ipc_endpoint_t ep;
	memset(&ep, 0, sizeof(ep));
	int rc_discover_ws = (int)linda_ipc_discover(&ep);
	int rc_connect = (int)LINDA_IPC_ERR_IO;
	int rc_big_call = -99, rc_big_evt = -99, rc_big_resp = -99;
	int still_conn = 0, rc_ping = -99;
	linda_ipc_client_t *client = NULL;

	if (rc_discover_ws == LINDA_IPC_OK) {
		linda_ipc_config_t cfg;
		memset(&cfg, 0, sizeof(cfg));
		cfg.exe_name = "outbound_probe.exe";
		rc_connect = (int)linda_ipc_connect(&ep, &cfg, &client);
	}
	if (rc_connect == LINDA_IPC_OK && client) {
		size_t big_len = LINDA_IPC_MAX_FRAME_BYTES + 1024u;
		char *big_json = (char *)malloc(big_len + 16u);
		if (big_json) {
			memcpy(big_json, "{\\"s\\":\\"", 6);
			memset(big_json + 6, 'a', big_len);
			memcpy(big_json + 6 + big_len, "\\"}", 3);
			char *res = NULL, *err = NULL;
			rc_big_call = (int)linda_ipc_call(client, "ping", big_json, 2000, &res, &err);
			linda_ipc_free(res);
			linda_ipc_free(err);
			rc_big_evt = (int)linda_ipc_send_event(client, "evt.big", big_json);
			rc_big_resp = (int)linda_ipc_send_response(client, 1, true, big_json, 0, NULL);
			free(big_json);
		}
		still_conn = linda_ipc_is_connected(client) ? 1 : 0;
		char *pres = NULL, *perr = NULL;
		rc_ping = (int)linda_ipc_call(client, "ping", "{}", 2000, &pres, &perr);
		linda_ipc_free(pres);
		linda_ipc_free(perr);
		linda_ipc_close(client);
	}

	/* 2. linda_shm_flush(shm, shm.size, 0) and (0, 0) succeed; (size + 1, 0) fails -1. */
	linda_shm_t shm;
	int rc_shm_open = (int)linda_shm_open(shm_path, 4096, true, &shm);
	int rc_f0 = -99, rc_fend = -99, rc_foob = -99;
	if (rc_shm_open == LINDA_IPC_OK) {
		rc_f0 = (int)linda_shm_flush(&shm, 0, 0);
		rc_fend = (int)linda_shm_flush(&shm, shm.size, 0);
		rc_foob = (int)linda_shm_flush(&shm, shm.size + 1u, 0);
		linda_shm_close(&shm);
	}

	/* 3. Padded LINDA_WINE_BRIDGE_INFO works when trimmed. */
	int rc_discover_padded = -99;
	if (rc_discover_ws == LINDA_IPC_OK) {
		char padded_utf8[600];
		snprintf(padded_utf8, sizeof(padded_utf8), "  \\t%s\\n  ", ep.path_utf8);
		wchar_t *wpadded = NULL;
		if (linda_utf8_to_utf16(padded_utf8, &wpadded, NULL)) {
			SetEnvironmentVariableW(L"LINDA_WINE_BRIDGE_INFO", wpadded);
			free(wpadded);
			linda_ipc_endpoint_t ep2;
			rc_discover_padded = (int)linda_ipc_discover(&ep2);
		}
	}

	printf(
		"{\\"disc_ws\\":%d,\\"disc_pad\\":%d,\\"conn\\":%d,"
		"\\"big_call\\":%d,\\"big_evt\\":%d,\\"big_resp\\":%d,"
		"\\"still_conn\\":%d,\\"ping\\":%d,"
		"\\"shm_open\\":%d,\\"f0\\":%d,\\"fend\\":%d,\\"foob\\":%d}\\n",
		rc_discover_ws, rc_discover_padded, rc_connect,
		rc_big_call, rc_big_evt, rc_big_resp,
		still_conn, rc_ping,
		rc_shm_open, rc_f0, rc_fend, rc_foob
	);
	fflush(stdout);
	free(shm_path);
	return 0;
}
""",
		encoding="utf-8",
	)

	cc = "x86_64-w64-mingw32-gcc" if arch == "x64" else "i686-w64-mingw32-gcc"
	bits = "64" if arch == "x64" else "32"
	mcfgEnv = "LINDA_MINGW64_MCFGTHREAD_LIB" if arch == "x64" else "LINDA_MINGW32_MCFGTHREAD_LIB"
	mcfgDir = os.environ.get(mcfgEnv, "")
	compileCmd = [
		cc,
		"-std=c11",
		"-O2",
		"-Wall",
		"-Wextra",
		"-Werror",
		"-DWIN32_LEAN_AND_MEAN",
		"-DNOMINMAX",
		"-D_WIN32_WINNT=0x0601",
		"-DUNICODE",
		"-D_UNICODE",
		f"-I{harness.ROOT / 'wine' / 'common'}",
		f"-m{bits}",
		"-municode",
		"-static",
		"-static-libgcc",
	]
	if mcfgDir:
		compileCmd.append(f"-L{mcfgDir}")
	compileCmd.extend(
		[
			"-o",
			str(cExe),
			str(cSrc),
			str(winePeDir / f"lib{bits}" / "liblinda_ipc.a"),
			"-lws2_32",
		]
	)
	comp = subprocess.run(compileCmd, capture_output=True, text=True, timeout=30, check=False)
	assert comp.returncode == 0, f"probe compile failed:\n{comp.stdout}\n{comp.stderr}"

	oldXdg = os.environ.get("XDG_RUNTIME_DIR")
	oldInfo = os.environ.get("LINDA_WINE_BRIDGE_INFO")
	os.environ["XDG_RUNTIME_DIR"] = str(xdgRun)
	os.environ["LINDA_WINE_BRIDGE_INFO"] = "   \t\n  "
	try:
		srv = serverMod.WineBridgeServer()
		srv.start()
	finally:
		if oldXdg is None:
			os.environ.pop("XDG_RUNTIME_DIR", None)
		else:
			os.environ["XDG_RUNTIME_DIR"] = oldXdg
		if oldInfo is None:
			os.environ.pop("LINDA_WINE_BRIDGE_INFO", None)
		else:
			os.environ["LINDA_WINE_BRIDGE_INFO"] = oldInfo

	try:
		res = _runWine(
			winePrefix,
			cExe,
			str(shmFile),
			env={
				"XDG_RUNTIME_DIR": str(xdgRun),
				"LINDA_WINE_BRIDGE_INFO": "   \t  ",
			},
			timeout=30.0,
		)
		assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"
		data = json.loads(res.stdout)
		assert data == {
			"disc_ws": 0,
			"disc_pad": 0,
			"conn": 0,
			"big_call": -1,
			"big_evt": -1,
			"big_resp": -1,
			"still_conn": 1,
			"ping": 0,
			"shm_open": 0,
			"f0": 0,
			"fend": 0,
			"foob": -1,
		}, data
	finally:
		srv.stop()


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_liveWineCallTimeoutUnderSendBackpressure(
	wineModules: tuple[Any, Any],
	winePeDir: Path,
	winePrefix: Path,
	tmp_path: Path,
	arch: str,
) -> None:
	protocol, _serverMod = wineModules
	infoPath = tmp_path / f"stall-send-{arch}.json"
	token = "stall-send-token-0123456789abcdef"

	cSrc = tmp_path / f"stall_send_{arch}.c"
	cExe = tmp_path / f"stall_send_{arch}.exe"
	cSrc.write_text(
		"""\
#include "linda_ipc.h"
#include <windows.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

int wmain(void) {
	linda_ipc_endpoint_t ep;
	if (linda_ipc_discover(&ep) != LINDA_IPC_OK) return 1;
	linda_ipc_config_t cfg;
	memset(&cfg, 0, sizeof(cfg));
	cfg.exe_name = "stall_send.exe";
	linda_ipc_client_t *client = NULL;
	if (linda_ipc_connect(&ep, &cfg, &client) != LINDA_IPC_OK) return 2;

	size_t plen = 2u * 1024u * 1024u;
	char *payload = (char *)malloc(plen + 16u);
	if (!payload) {
		linda_ipc_close(client);
		return 3;
	}
	memcpy(payload, "{\\"d\\":\\"", 6);
	memset(payload + 6, 'X', plen);
	memcpy(payload + 6 + plen, "\\"}", 3);

	int saw_timeout = 0;
	int saw_disc_after = 0;
	ULONGLONG max_ms = 0;
	for (int i = 0; i < 16; ++i) {
		char *res = NULL, *err = NULL;
		ULONGLONG t0 = GetTickCount64();
		linda_ipc_err_t rc = linda_ipc_call(client, "ping", payload, 200, &res, &err);
		ULONGLONG dt = GetTickCount64() - t0;
		if (dt > max_ms) max_ms = dt;
		linda_ipc_free(res);
		linda_ipc_free(err);
		if (rc == LINDA_IPC_ERR_TIMEOUT) {
			saw_timeout = 1;
		} else if (rc == LINDA_IPC_ERR_DISCONNECTED && saw_timeout) {
			saw_disc_after = 1;
			break;
		}
		if (!linda_ipc_is_connected(client)) {
			saw_disc_after = 1;
			break;
		}
	}

	free(payload);
	linda_ipc_close(client);
	printf(
		"{\\"saw_timeout\\":%d,\\"saw_disc_after\\":%d,\\"max_ms\\":%llu}\\n",
		saw_timeout, saw_disc_after, (unsigned long long)max_ms
	);
	fflush(stdout);
	return 0;
}
""",
		encoding="utf-8",
	)

	cc = "x86_64-w64-mingw32-gcc" if arch == "x64" else "i686-w64-mingw32-gcc"
	bits = "64" if arch == "x64" else "32"
	mcfgEnv = "LINDA_MINGW64_MCFGTHREAD_LIB" if arch == "x64" else "LINDA_MINGW32_MCFGTHREAD_LIB"
	mcfgDir = os.environ.get(mcfgEnv, "")
	compileCmd = [
		cc,
		"-std=c11",
		"-O2",
		"-Wall",
		"-Wextra",
		"-Werror",
		"-DWIN32_LEAN_AND_MEAN",
		"-DNOMINMAX",
		"-D_WIN32_WINNT=0x0601",
		"-DUNICODE",
		"-D_UNICODE",
		f"-I{harness.ROOT / 'wine' / 'common'}",
		f"-m{bits}",
		"-municode",
		"-static",
		"-static-libgcc",
	]
	if mcfgDir:
		compileCmd.append(f"-L{mcfgDir}")
	compileCmd.extend(
		[
			"-o",
			str(cExe),
			str(cSrc),
			str(winePeDir / f"lib{bits}" / "liblinda_ipc.a"),
			"-lws2_32",
		]
	)
	comp = subprocess.run(compileCmd, capture_output=True, text=True, timeout=30, check=False)
	assert comp.returncode == 0, f"probe compile failed:\n{comp.stdout}\n{comp.stderr}"

	listenSock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
	listenSock.bind(("127.0.0.1", 0))
	listenSock.listen(2)
	listenSock.settimeout(1.0)
	port = listenSock.getsockname()[1]
	infoPath.write_text(
		json.dumps(
			{
				"port": port,
				"token": token,
				"pid": os.getpid(),
				"protocolVersion": protocol.PROTOCOL_VERSION,
			}
		),
		encoding="utf-8",
	)

	stopPeer = threading.Event()
	heldConn: list[socket.socket] = []
	peerErrors: list[BaseException] = []

	def stalledPeer() -> None:
		try:
			while not stopPeer.is_set():
				try:
					conn, _ = listenSock.accept()
					break
				except TimeoutError:
					continue
			else:
				return
			heldConn.append(conn)
			conn.settimeout(5.0)
			conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8192)
			hello = protocol.readFrame(conn)
			assert hello is not None and hello.get("type") == "hello"
			conn.sendall(protocol.encodeFrame(protocol.makeHelloResponse(int(hello["id"]), 1)))
			# Intentionally never recv() again so TCP send buffer fills on the Wine side.
			stopPeer.wait(timeout=20.0)
		except Exception as exc:  # noqa: BLE001
			peerErrors.append(exc)

	thr = threading.Thread(target=stalledPeer, daemon=True)
	thr.start()
	try:
		res = _runWine(
			winePrefix,
			cExe,
			env={"LINDA_WINE_BRIDGE_INFO": str(infoPath)},
			timeout=20.0,
		)
		assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"
		data = json.loads(res.stdout)
		assert data["saw_timeout"] == 1, data
		assert data["max_ms"] < 1500, data
	finally:
		stopPeer.set()
		thr.join(timeout=2.0)
		for conn in heldConn:
			conn.close()
		listenSock.close()
	assert not peerErrors


def test_moduleLevelConcurrentStopAndStartFixedPort(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	protocol, serverMod = wineModules
	with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
		probe.bind(("127.0.0.1", 0))
		fixedPort = probe.getsockname()[1]

	infoPath = tmp_path / "module-fixed-port.json"
	monkeypatch.setenv("LINDA_WINE_BRIDGE_INFO", str(infoPath))
	monkeypatch.setenv("LINDA_WINE_BRIDGE_SOCKET", f"127.0.0.1:{fixedPort}")
	monkeypatch.delenv("LINDA_WINE_BRIDGE", raising=False)

	serverMod.stop(timeout=1.0)
	try:
		for i in range(20):
			serverMod.start()
			assert serverMod.isRunning()
			errors: list[BaseException] = []
			if i < 10:
				barrier = threading.Barrier(2)

				def stopperBarrier(
					b: threading.Barrier = barrier, errList: list[BaseException] = errors
				) -> None:
					try:
						b.wait(timeout=2.0)
						serverMod.stop(timeout=1.0)
					except BaseException as exc:  # noqa: BLE001
						errList.append(exc)

				def starterBarrier(
					b: threading.Barrier = barrier, errList: list[BaseException] = errors
				) -> None:
					try:
						b.wait(timeout=2.0)
						serverMod.start()
					except BaseException as exc:  # noqa: BLE001
						errList.append(exc)

				t1 = threading.Thread(target=stopperBarrier)
				t2 = threading.Thread(target=starterBarrier)
			else:
				stopEntered = threading.Event()

				def stopperOrdered(
					ev: threading.Event = stopEntered,
					errList: list[BaseException] = errors,
				) -> None:
					try:
						ev.set()
						serverMod.stop(timeout=1.0)
					except BaseException as exc:  # noqa: BLE001
						errList.append(exc)

				def starterOrdered(
					ev: threading.Event = stopEntered,
					errList: list[BaseException] = errors,
				) -> None:
					try:
						ev.wait(timeout=2.0)
						serverMod.start()
					except BaseException as exc:  # noqa: BLE001
						errList.append(exc)

				t1 = threading.Thread(target=stopperOrdered)
				t2 = threading.Thread(target=starterOrdered)

			t1.start()
			t2.start()
			t1.join(timeout=5.0)
			t2.join(timeout=5.0)
			assert not t1.is_alive() and not t2.is_alive()
			assert not errors, f"iter {i}: {errors}"

			if not serverMod.isRunning():
				serverMod.start()
			srv = serverMod.getServer()
			assert srv is not None and srv.port == fixedPort
			meta = json.loads(infoPath.read_text(encoding="utf-8"))
			assert meta["port"] == fixedPort
			with socket.create_connection(("127.0.0.1", fixedPort), timeout=2.0) as sock:
				sock.sendall(protocol.encodeFrame(_helloPayload(meta["token"], id=1)))
				ack = protocol.readFrame(sock)
				assert ack is not None and ack.get("ok") is True
				sock.sendall(protocol.encodeFrame(protocol.makeRequest(2, "ping", {})))
				pong = protocol.readFrame(sock)
				assert pong is not None and pong.get("id") == 2 and pong.get("ok") is True
			serverMod.stop(timeout=1.0)
	finally:
		serverMod.stop(timeout=1.0)

	assert _lindaBridgeThreads() == []


def test_sendResponseFullQueueBadIntAndEarlyStartFailureClearsToken(
	wineModules: tuple[Any, Any],
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	_protocol, serverMod = wineModules

	class BadInt(int):
		def __str__(self) -> str:
			raise RuntimeError("boom in BadInt.__str__")

	srv = serverMod.WineBridgeServer(infoPath=str(tmp_path / "badint-queue.json"))
	s1, s2 = socket.socketpair()
	try:
		sess = serverMod.WineSession(srv, s1, 101)
		for _ in range(serverMod.MAX_WRITE_QUEUE):
			assert sess.sendFrameBytes(b"x") is True
		assert sess.sendResponse(BadInt(5), True, {}, 0, "") is False
	finally:
		s1.close()
		s2.close()

	badXdg = tmp_path / "bad-xdg"
	badXdg.mkdir(mode=0o700)
	monkeypatch.setenv("XDG_RUNTIME_DIR", str(badXdg))
	monkeypatch.delenv("LINDA_WINE_BRIDGE_INFO", raising=False)
	monkeypatch.delenv("LINDA_WINE_BRIDGE_SOCKET", raising=False)

	srv2 = serverMod.WineBridgeServer()
	lindaDir = badXdg / "linda"
	lindaDir.chmod(0o755)
	with pytest.raises(PermissionError):
		srv2.start()
	assert srv2.token == ""
	assert srv2.port == 0

	lindaDir.chmod(0o700)
	srv2.start()
	try:
		assert srv2.token != ""
		assert srv2.port > 0
	finally:
		srv2.stop()
	assert srv2.token == ""


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_liveWineCallTimeoutUnderEventWriteBackpressure(
	wineModules: tuple[Any, Any],
	winePeDir: Path,
	winePrefix: Path,
	tmp_path: Path,
	arch: str,
) -> None:
	protocol, _serverMod = wineModules
	infoPath = tmp_path / f"write-cv-bp-{arch}.json"
	token = "write-cv-bp-token-0123456789abcdef"

	cSrc = tmp_path / f"write_cv_bp_{arch}.c"
	cExe = tmp_path / f"write_cv_bp_{arch}.exe"
	cSrc.write_text(
		"""\
#include "linda_ipc.h"
#include <windows.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct {
	linda_ipc_client_t *client;
	const char *payload;
	HANDLE ready_ev;
	volatile LONG done;
	int last_rc;
} evt_ctx_t;

static DWORD WINAPI evt_stall_thread(LPVOID param) {
	evt_ctx_t *ctx = (evt_ctx_t *)param;
	SetEvent(ctx->ready_ev);
	int rc = 0;
	for (int i = 0; i < 16; ++i) {
		rc = (int)linda_ipc_send_event(ctx->client, "evt.stall", ctx->payload);
		if (rc != LINDA_IPC_OK) {
			break;
		}
	}
	ctx->last_rc = rc;
	InterlockedExchange(&ctx->done, 1);
	return 0;
}

int wmain(void) {
	linda_ipc_endpoint_t ep;
	if (linda_ipc_discover(&ep) != LINDA_IPC_OK) return 1;
	linda_ipc_config_t cfg;
	memset(&cfg, 0, sizeof(cfg));
	cfg.exe_name = "write_cv_bp.exe";
	linda_ipc_client_t *client = NULL;
	if (linda_ipc_connect(&ep, &cfg, &client) != LINDA_IPC_OK) return 2;

	size_t plen = 4u * 1024u * 1024u;
	char *payload = (char *)malloc(plen + 16u);
	if (!payload) {
		linda_ipc_close(client);
		return 3;
	}
	memcpy(payload, "{\\"d\\":\\"", 6);
	memset(payload + 6, 'E', plen);
	memcpy(payload + 6 + plen, "\\"}", 3);

	HANDLE ready_ev = CreateEventW(NULL, TRUE, FALSE, NULL);
	if (!ready_ev) {
		free(payload);
		linda_ipc_close(client);
		return 4;
	}

	evt_ctx_t ctx;
	memset(&ctx, 0, sizeof(ctx));
	ctx.client = client;
	ctx.payload = payload;
	ctx.ready_ev = ready_ev;

	HANDLE thr = CreateThread(NULL, 0, evt_stall_thread, &ctx, 0, NULL);
	if (!thr) {
		CloseHandle(ready_ev);
		free(payload);
		linda_ipc_close(client);
		return 5;
	}

	WaitForSingleObject(ready_ev, 5000);
	Sleep(150);

	char *res = NULL, *err = NULL;
	ULONGLONG t0 = GetTickCount64();
	int call_rc = (int)linda_ipc_call(client, "ping", "{}", 50, &res, &err);
	ULONGLONG call_dt = GetTickCount64() - t0;
	int t1_still_blocked = (InterlockedCompareExchange(&ctx.done, 0, 0) == 0) ? 1 : 0;
	linda_ipc_free(res);
	linda_ipc_free(err);

	linda_ipc_close(client);
	DWORD wait_rc = WaitForSingleObject(thr, 5000);
	CloseHandle(thr);
	CloseHandle(ready_ev);
	free(payload);

	printf(
		"{\\"call_rc\\":%d,\\"call_dt\\":%llu,\\"t1_still_blocked\\":%d,"
		"\\"wait_rc\\":%lu,\\"evt_last_rc\\":%d}\\n",
		call_rc, (unsigned long long)call_dt, t1_still_blocked,
		(unsigned long)wait_rc, ctx.last_rc
	);
	fflush(stdout);
	return 0;
}
""",
		encoding="utf-8",
	)

	cc = "x86_64-w64-mingw32-gcc" if arch == "x64" else "i686-w64-mingw32-gcc"
	bits = "64" if arch == "x64" else "32"
	mcfgEnv = "LINDA_MINGW64_MCFGTHREAD_LIB" if arch == "x64" else "LINDA_MINGW32_MCFGTHREAD_LIB"
	mcfgDir = os.environ.get(mcfgEnv, "")
	compileCmd = [
		cc,
		"-std=c11",
		"-O2",
		"-Wall",
		"-Wextra",
		"-Werror",
		"-DWIN32_LEAN_AND_MEAN",
		"-DNOMINMAX",
		"-D_WIN32_WINNT=0x0601",
		"-DUNICODE",
		"-D_UNICODE",
		f"-I{harness.ROOT / 'wine' / 'common'}",
		f"-m{bits}",
		"-municode",
		"-static",
		"-static-libgcc",
	]
	if mcfgDir:
		compileCmd.append(f"-L{mcfgDir}")
	compileCmd.extend(
		[
			"-o",
			str(cExe),
			str(cSrc),
			str(winePeDir / f"lib{bits}" / "liblinda_ipc.a"),
			"-lws2_32",
		]
	)
	comp = subprocess.run(compileCmd, capture_output=True, text=True, timeout=30, check=False)
	assert comp.returncode == 0, f"probe compile failed:\n{comp.stdout}\n{comp.stderr}"

	listenSock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
	listenSock.bind(("127.0.0.1", 0))
	listenSock.listen(2)
	listenSock.settimeout(1.0)
	port = listenSock.getsockname()[1]
	infoPath.write_text(
		json.dumps(
			{
				"port": port,
				"token": token,
				"pid": os.getpid(),
				"protocolVersion": protocol.PROTOCOL_VERSION,
			}
		),
		encoding="utf-8",
	)

	stopPeer = threading.Event()
	heldConn: list[socket.socket] = []
	peerErrors: list[BaseException] = []

	def stalledPeer() -> None:
		try:
			while not stopPeer.is_set():
				try:
					conn, _ = listenSock.accept()
					break
				except TimeoutError:
					continue
			else:
				return
			heldConn.append(conn)
			conn.settimeout(5.0)
			conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
			hello = protocol.readFrame(conn)
			assert hello is not None and hello.get("type") == "hello"
			conn.sendall(protocol.encodeFrame(protocol.makeHelloResponse(int(hello["id"]), 1)))
			# Intentionally never recv() again so Wine's send path stalls holding write_busy.
			stopPeer.wait(timeout=20.0)
		except Exception as exc:  # noqa: BLE001
			peerErrors.append(exc)

	thr = threading.Thread(target=stalledPeer, daemon=True)
	thr.start()
	try:
		res = _runWine(
			winePrefix,
			cExe,
			env={"LINDA_WINE_BRIDGE_INFO": str(infoPath)},
			timeout=20.0,
		)
		assert res.returncode == 0, f"{res.stdout}\n{res.stderr}"
		data = json.loads(res.stdout)
		assert data["call_rc"] == -6, data
		assert data["call_dt"] < 500, data
		assert data["t1_still_blocked"] == 1, data
		assert data["wait_rc"] == 0, data
		assert data["evt_last_rc"] == -7, data
	finally:
		stopPeer.set()
		thr.join(timeout=2.0)
		for conn in heldConn:
			conn.close()
		listenSock.close()
	assert not peerErrors
