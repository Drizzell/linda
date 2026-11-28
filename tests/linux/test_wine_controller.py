"""Tests for M2 Wine NVDA Controller Client (DLL shims, ncalrpc server, and Linux dispatcher).

Builds 64-bit and 32-bit PE artifacts out-of-tree via ``wine/controller/Makefile``,
verifies PE import hygiene and undecorated exports via ``objdump -p``, unit-tests
``source/linuxPlatform/wine/controller.py`` and ``server.py``, and runs live Wine 11.0
(x64 & x86) end-to-end tests inside ``tests/linux/rig`` against ``source/linda.py``.

	LINDA_RIG_WM=marco nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_wine_controller.py
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import types
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import harness
import pytest
from desktopSession import DesktopSession

SESSION_CONFIG = harness.HERE / "fixtures" / "sessionConfig" / "nvda.ini"
STARTUP_BOUND = 60.0
SETTLE = 0.25
TIMED_SPEECH = {"LINDA_TRANSCRIPT_MODE": "timed", "LINDA_TRANSCRIPT_MS_PER_CHAR": "10"}
WINE_ENV_DEFAULTS = {
	"WINEDLLOVERRIDES": "mscoree,mshtml=",
	"WINEDEBUG": "-all",
}
SYSTEM_DLLS = frozenset(
	{
		"KERNEL32.dll",
		"msvcrt.dll",
		"WS2_32.dll",
		"RPCRT4.dll",
		"USER32.dll",
		"ADVAPI32.dll",
	}
)
FORBIDDEN_DLL_PREFIXES = ("libgcc", "libmcfgthread", "libstdc++", "libwinpthread")
EXPECTED_EXPORTS = (
	"nvdaController_testIfRunning",
	"nvdaController_speakText",
	"nvdaController_cancelSpeech",
	"nvdaController_brailleMessage",
	"nvdaController_speakSsml",
	"nvdaController_setOnSsmlMarkReachedCallback",
	"nvdaController_getProcessId",
	"nvdaController_isSpeaking",
)
RC_RE = re.compile(r"^rc=(-?\d+)\s+hex=0x([0-9a-fA-F]+)(?:\s+(.*))?$")

BRAILLE_RECORDER_PLUGIN = '''\
"""Test globalPlugin recording braille cell output to LINDA_BRAILLE_FILE."""

import json
import os
import threading
import time
from pathlib import Path

import braille
import braille.extensions
import globalPluginHandler
from braille.display import DisplayDimensions


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	def __init__(self) -> None:
		super().__init__()
		path = os.environ.get("LINDA_BRAILLE_FILE")
		self._path = Path(path) if path else None
		self._cols = int(os.environ.get("LINDA_BRAILLE_COLS", "80"))
		self._lock = threading.Lock()
		self._registered = False
		if self._path is None:
			return
		self._path.parent.mkdir(parents=True, exist_ok=True)
		braille.extensions.filter_displayDimensions.register(self._filterDisplayDimensions)
		braille.extensions.pre_writeCells.register(self._onPreWriteCells)
		self._registered = True
		if braille.handler is not None:
			braille.handler.invalidateCache()

	def _filterDisplayDimensions(self, dimensions: DisplayDimensions) -> DisplayDimensions:
		if dimensions.displaySize > 0:
			return dimensions
		return DisplayDimensions(numRows=1, numCols=self._cols)

	def _onPreWriteCells(self, cells: list[int], rawText: str, currentCellCount: int) -> None:
		if self._path is None:
			return
		record = {
			"t": time.monotonic(),
			"cells": list(cells),
			"rawText": rawText,
			"currentCellCount": currentCellCount,
		}
		line = json.dumps(record, ensure_ascii=False) + "\\n"
		with self._lock, self._path.open("a", encoding="utf-8") as handle:
			handle.write(line)
			handle.flush()

	def terminate(self) -> None:
		if self._registered:
			braille.extensions.filter_displayDimensions.unregister(self._filterDisplayDimensions)
			braille.extensions.pre_writeCells.unregister(self._onPreWriteCells)
			self._registered = False
			if braille.handler is not None:
				braille.handler.invalidateCache()
		super().terminate()
'''

SLEEP_CONTROL_PLUGIN = '''\
"""Test globalPlugin setting SLEEP_FULL on the active focus appModule via gesture."""

import api
import globalPluginHandler
import ui
from scriptHandler import script


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	@script(gesture="kb:NVDA+shift+f9")
	def script_enableSleepFull(self, gesture) -> None:
		focus = api.getFocusObject()
		if focus is not None and focus.appModule is not None:
			focus.appModule.sleepMode = focus.SLEEP_FULL
		ui.message("Sleep full on")
'''

MARK_CANCEL_PROBE_C = r"""
#include "nvdaController.h"
#include <stdio.h>
#include <stdlib.h>

static volatile LONG g_calls = 0;
static error_status_t g_cancel_rc = 999;
static error_status_t g_speaking_rc = 999;
static boolean g_speaking_val = 0;

static error_status_t __stdcall on_mark_cancel(const wchar_t *mark) {
	(void)mark;
	InterlockedIncrement(&g_calls);
	g_speaking_rc = nvdaController_isSpeaking(&g_speaking_val);
	g_cancel_rc = nvdaController_cancelSpeech();
	return ERROR_SUCCESS;
}

int wmain(void) {
	nvdaController_setOnSsmlMarkReachedCallback(on_mark_cancel);
	error_status_t rc = nvdaController_speakSsml(
		L"<speak>First<mark name='stopNow'/>Second part that should cancel</speak>",
		SYMBOL_LEVEL_UNCHANGED,
		SPEECH_PRIORITY_NORMAL,
		0
	);
	printf(
		"{\"rc\":%ld,\"calls\":%ld,\"cancel_rc\":%ld,\"speaking_rc\":%ld,\"speaking\":%d}\n",
		(long)rc,
		(long)g_calls,
		(long)g_cancel_rc,
		(long)g_speaking_rc,
		g_speaking_val ? 1 : 0
	);
	fflush(stdout);
	return 0;
}
"""

FREELIBRARY_PROBE_C = r"""
#include "nvdaController.h"
#include <stdio.h>

typedef error_status_t(__stdcall *fn_testIfRunning_t)(void);
typedef error_status_t(__stdcall *fn_speakText_t)(const wchar_t *);

static int load_test_free(const wchar_t *dll_name, error_status_t expected_rc, int call_speak) {
	HMODULE mod = LoadLibraryW(dll_name);
	if (!mod) {
		fprintf(stderr, "LoadLibraryW failed err=%lu\n", (unsigned long)GetLastError());
		return 1;
	}
	fn_testIfRunning_t p_test =
		(fn_testIfRunning_t)(void *)GetProcAddress(mod, "nvdaController_testIfRunning");
	fn_speakText_t p_speak =
		(fn_speakText_t)(void *)GetProcAddress(mod, "nvdaController_speakText");
	if (!p_test || !p_speak) {
		fprintf(stderr, "GetProcAddress failed\n");
		FreeLibrary(mod);
		return 2;
	}
	error_status_t rc = p_test();
	if (rc != expected_rc) {
		fprintf(stderr, "unexpected testIfRunning rc=%ld expected=%ld\n", (long)rc, (long)expected_rc);
		FreeLibrary(mod);
		return 3;
	}
	if (call_speak) {
		error_status_t spk = p_speak(L"FreeLibrary reload ok");
		if (spk != 0) {
			fprintf(stderr, "unexpected speakText rc=%ld\n", (long)spk);
			FreeLibrary(mod);
			return 4;
		}
	}
	if (!FreeLibrary(mod)) {
		fprintf(stderr, "FreeLibrary failed err=%lu\n", (unsigned long)GetLastError());
		return 5;
	}
	return 0;
}

int wmain(int argc, wchar_t **argv) {
	if (argc < 2) {
		return 10;
	}
	const wchar_t *dll = argv[1];
	int r = load_test_free(dll, 1722, 0);
	if (r != 0) {
		return r;
	}
	printf("OFFLINE_UNLOAD_OK\n");
	fflush(stdout);

	char line[32];
	if (!fgets(line, sizeof(line), stdin)) {
		return 11;
	}
	r = load_test_free(dll, 0, 0);
	if (r != 0) {
		return 20 + r;
	}
	r = load_test_free(dll, 0, 1);
	if (r != 0) {
		return 30 + r;
	}
	printf("CONNECTED_RELOAD_FREE_OK\n");
	fflush(stdout);
	return 0;
}
"""

SHUTDOWN_HAMMER_C = r"""
#include "nvdaController.h"
#include <stdio.h>
#include <stdlib.h>

static volatile LONG g_stop = 0;
static volatile LONG g_ok = 0;
static volatile LONG g_unavail = 0;
static volatile LONG g_unexp = 0;
static volatile LONG g_first_unexp = 0;

static void record_rc(error_status_t rc) {
	if (rc == 0) {
		InterlockedIncrement(&g_ok);
	} else if (rc == 1722) {
		InterlockedIncrement(&g_unavail);
	} else {
		InterlockedIncrement(&g_unexp);
		InterlockedCompareExchange(&g_first_unexp, (LONG)rc, 0);
	}
}

static DWORD WINAPI hammer_worker(LPVOID arg) {
	int idx = (int)(INT_PTR)arg;
	while (!InterlockedCompareExchange(&g_stop, 0, 0)) {
		switch (idx % 5) {
		case 0:
			record_rc(nvdaController_testIfRunning());
			break;
		case 1:
			record_rc(nvdaController_speakText(L"Hammer ping"));
			break;
		case 2: {
			boolean spk = 0;
			record_rc(nvdaController_isSpeaking(&spk));
			break;
		}
		case 3: {
			unsigned long pid = 0;
			record_rc(nvdaController_getProcessId(&pid));
			break;
		}
		default:
			record_rc(
				nvdaController_speakSsml(
					L"<speak>Ping</speak>",
					SYMBOL_LEVEL_UNCHANGED,
					SPEECH_PRIORITY_NORMAL,
					1
				)
			);
			break;
		}
	}
	return 0;
}

int wmain(int argc, wchar_t **argv) {
	DWORD duration_ms = (argc >= 2) ? (DWORD)_wtoi(argv[1]) : 2500u;
	HANDLE threads[6];
	for (int i = 0; i < 6; ++i) {
		threads[i] = CreateThread(NULL, 0, hammer_worker, (LPVOID)(INT_PTR)i, 0, NULL);
		if (!threads[i]) {
			return 2;
		}
	}
	Sleep(duration_ms);
	InterlockedExchange(&g_stop, 1);
	WaitForMultipleObjects(6, threads, TRUE, INFINITE);
	for (int i = 0; i < 6; ++i) {
		CloseHandle(threads[i]);
	}
	printf(
		"{\"ok\":%ld,\"unavail\":%ld,\"unexp\":%ld,\"first_unexp\":%ld}\n",
		(long)g_ok,
		(long)g_unavail,
		(long)g_unexp,
		(long)g_first_unexp
	);
	fflush(stdout);
	return 0;
}
"""


@dataclass(frozen=True)
class ControllerBins:
	buildDir: Path
	app64: Path
	app32: Path
	linked64: Path
	linked32: Path
	stubDll64: Path
	stubDll32: Path
	markCancel64: Path
	freeLib64: Path
	freeLib32: Path
	hammer64: Path
	hammer32: Path


def _installLinuxPlatform() -> None:
	sourceStr = str(harness.SOURCE)
	if sourceStr not in sys.path:
		sys.path.insert(0, sourceStr)
	from linuxPlatform import bootstrap

	bootstrap.install()


def _toWinePath(path: Path) -> str:
	return "Z:" + str(path.resolve()).replace("/", "\\")


def _parseRc(reply: str) -> tuple[int, dict[str, str]]:
	match = RC_RE.match(reply.strip())
	assert match is not None, f"Unexpected controller reply: {reply!r}"
	rc = int(match.group(1))
	if rc == 0xFFFFFFFF:
		rc = -1
	extra: dict[str, str] = {}
	if match.group(3):
		for token in match.group(3).split():
			if "=" in token:
				key, val = token.split("=", 1)
				extra[key] = val
	return rc, extra


def _waitForInfoFile(desktop: DesktopSession, nvda: harness.Launch, infoPath: Path) -> dict[str, Any]:
	deadline = time.monotonic() + STARTUP_BOUND
	while not infoPath.is_file():
		assert nvda.process.poll() is None, f"Linda exited early:\n{nvda.describe()}"
		assert time.monotonic() < deadline, f"Timed out waiting for {infoPath}\n{nvda.describe()}"
		time.sleep(0.05)
	while time.monotonic() < deadline:
		mark = desktop.mark()
		desktop.press("Insert+F12")
		inner = min(deadline, time.monotonic() + 2.0)
		while time.monotonic() < inner:
			assert nvda.process.poll() is None, f"Linda exited early:\n{nvda.describe()}"
			if desktop.spokenSince(mark):
				return json.loads(infoPath.read_text(encoding="utf-8"))
			time.sleep(0.05)
	raise AssertionError(f"Linda unresponsive within {STARTUP_BOUND}s\n{nvda.describe()}")


def _waitForSpoken(desktop: DesktopSession, needle: str, *, since: int, timeout: float = 6.0) -> list[str]:
	deadline = time.monotonic() + timeout
	while time.monotonic() < deadline:
		spoken = desktop.spokenSince(since)
		if any(needle in s for s in spoken):
			return spoken
		time.sleep(0.05)
	raise AssertionError(f"Timed out waiting for {needle!r}; got {desktop.spokenSince(since)}")


def _readBraille(path: Path) -> list[dict[str, Any]]:
	if not path.is_file():
		return []
	return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _waitForBraille(
	path: Path, expected: str, *, since: int = 0, timeout: float = 6.0
) -> list[dict[str, Any]]:
	deadline = time.monotonic() + timeout
	while time.monotonic() < deadline:
		recs = _readBraille(path)[since:]
		if any(expected in str(r.get("rawText", "")) for r in recs):
			return recs
		time.sleep(0.05)
	raise AssertionError(f"Timed out waiting for braille {expected!r}; got {_readBraille(path)[since:]}")


def _makeHooksDir(
	baseDir: Path,
	*,
	brailleFile: Path | None = None,
	sleepControl: bool = False,
) -> Path:
	hooks = baseDir / "hooks"
	if hooks.exists():
		shutil.rmtree(hooks)
	(hooks / "globalPlugins").mkdir(parents=True)
	(hooks / "synthDrivers").symlink_to(harness.HERE / "synthDrivers")
	if brailleFile is not None:
		(hooks / "globalPlugins" / "braille_recorder.py").write_text(
			BRAILLE_RECORDER_PLUGIN,
			encoding="utf-8",
		)
	if sleepControl:
		(hooks / "globalPlugins" / "sleep_control.py").write_text(
			SLEEP_CONTROL_PLUGIN,
			encoding="utf-8",
		)
	return hooks


class _WineCmdApp:
	"""Interactive Wine test process reading commands from stdin and replying on stdout."""

	def __init__(
		self,
		prefix: Path,
		exePath: Path,
		*args: str,
		env: dict[str, str | None] | None = None,
	) -> None:
		merged = {**os.environ, **WINE_ENV_DEFAULTS, "WINEPREFIX": str(prefix)}
		if env:
			for key, val in env.items():
				if val is None:
					merged.pop(key, None)
				else:
					merged[key] = val
		self.proc = subprocess.Popen(
			["wine", str(exePath), *args],
			stdin=subprocess.PIPE,
			stdout=subprocess.PIPE,
			stderr=subprocess.PIPE,
			text=True,
			bufsize=1,
			env=merged,
		)
		self._q: queue.Queue[str | None] = queue.Queue()
		self._lines: list[str] = []
		self._reader = threading.Thread(target=self._readLoop, daemon=True)
		self._reader.start()

	def _readLoop(self) -> None:
		assert self.proc.stdout is not None
		try:
			for raw in self.proc.stdout:
				line = raw.rstrip("\r\n")
				self._lines.append(line)
				self._q.put(line)
		finally:
			self._q.put(None)

	def waitReady(self, timeout: float = 20.0) -> str:
		deadline = time.monotonic() + timeout
		while True:
			rem = deadline - time.monotonic()
			if rem <= 0:
				raise AssertionError(f"Timed out waiting for READY; lines={self._lines}")
			line = self._q.get(timeout=rem)
			assert line is not None, f"Process exited before READY: {self._lines}"
			if line.startswith("READY "):
				return line

	def cmd(self, text: str, timeout: float = 15.0) -> str:
		assert self.proc.stdin is not None
		self.proc.stdin.write(text + "\n")
		self.proc.stdin.flush()
		line = self._q.get(timeout=timeout)
		assert line is not None, f"EOF waiting for reply to {text!r}; lines={self._lines}"
		assert line.startswith("OK"), f"Command {text!r} failed: {line!r}"
		return line[2:].strip()

	def close(self) -> None:
		if self.proc.poll() is None and self.proc.stdin is not None:
			try:
				self.proc.stdin.write("quit\n")
				self.proc.stdin.flush()
			except OSError:
				pass
		try:
			self.proc.wait(timeout=5.0)
		except subprocess.TimeoutExpired:
			self.proc.kill()
			self.proc.wait(timeout=5.0)


def _compilePe(
	compiler: str,
	bits: int,
	sources: list[Path],
	outPath: Path,
	*,
	includeDirs: list[Path],
	extraFlags: list[str] = (),
	ldLibs: list[str] = (),
) -> None:
	mcfgEnv = f"LINDA_MINGW{bits}_MCFGTHREAD_LIB"
	mcfgDir = os.environ.get(mcfgEnv, "")
	cmd = [
		compiler,
		"-O2",
		"-Wall",
		"-Wextra",
		"-DWIN32_LEAN_AND_MEAN",
		"-DNOMINMAX",
		"-D_WIN32_WINNT=0x0601",
		"-DUNICODE",
		"-D_UNICODE",
		f"-m{bits}",
		"-static",
		"-static-libgcc",
	]
	for inc in includeDirs:
		cmd.append(f"-I{inc}")
	if mcfgDir:
		cmd.append(f"-L{mcfgDir}")
	cmd.extend(extraFlags)
	cmd.extend(["-o", str(outPath)])
	cmd.extend(str(src) for src in sources)
	cmd.extend(ldLibs)
	res = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
	assert res.returncode == 0, f"Compile {outPath} failed:\n{res.stdout}\n{res.stderr}"


@pytest.fixture(scope="module")
def wineModules() -> tuple[Any, Any, Any]:
	_installLinuxPlatform()
	from linuxPlatform.wine import controller, protocol, server

	return controller, protocol, server


@pytest.fixture(scope="module")
def controllerBins(tmp_path_factory: pytest.TempPathFactory) -> ControllerBins:
	for tool in ("make", "widl", "wine", "x86_64-w64-mingw32-gcc", "i686-w64-mingw32-gcc"):
		assert shutil.which(tool), f"{tool} must be on PATH inside rig"

	buildDir = tmp_path_factory.mktemp("wine-ctlr-pe")
	res = subprocess.run(
		["make", "-C", str(harness.ROOT / "wine" / "controller"), f"BUILD_DIR={buildDir}", "all"],
		capture_output=True,
		text=True,
		timeout=120,
		check=False,
	)
	assert res.returncode == 0, f"wine/controller build failed:\n{res.stdout}\n{res.stderr}"

	appsDir = harness.HERE / "e2e_wine" / "apps"
	ctrlInc = harness.ROOT / "wine" / "controller"
	testBinDir = tmp_path_factory.mktemp("wine-ctlr-test-apps")

	app64 = testBinDir / "controller_app_64.exe"
	app32 = testBinDir / "controller_app_32.exe"
	linked64 = testBinDir / "controller_linked_64.exe"
	linked32 = testBinDir / "controller_linked_32.exe"
	stubDll64 = testBinDir / "stub64" / "nvdaControllerClient64.dll"
	stubDll32 = testBinDir / "stub32" / "nvdaControllerClient32.dll"
	stubDll64.parent.mkdir(parents=True)
	stubDll32.parent.mkdir(parents=True)
	markCancelSrc = testBinDir / "mark_cancel_probe.c"
	markCancel64 = testBinDir / "mark_cancel_probe_64.exe"
	markCancelSrc.write_text(MARK_CANCEL_PROBE_C, encoding="utf-8")
	freeLibSrc = testBinDir / "freelibrary_probe.c"
	freeLib64 = testBinDir / "freelibrary_probe_64.exe"
	freeLib32 = testBinDir / "freelibrary_probe_32.exe"
	freeLibSrc.write_text(FREELIBRARY_PROBE_C, encoding="utf-8")
	hammerSrc = testBinDir / "shutdown_hammer.c"
	hammer64 = testBinDir / "shutdown_hammer_64.exe"
	hammer32 = testBinDir / "shutdown_hammer_32.exe"
	hammerSrc.write_text(SHUTDOWN_HAMMER_C, encoding="utf-8")

	_compilePe(
		"x86_64-w64-mingw32-gcc",
		64,
		[appsDir / "controller_app.c"],
		app64,
		includeDirs=[appsDir],
		extraFlags=["-municode"],
		ldLibs=["-lrpcrt4", "-luser32"],
	)
	_compilePe(
		"i686-w64-mingw32-gcc",
		32,
		[appsDir / "controller_app.c"],
		app32,
		includeDirs=[appsDir],
		extraFlags=["-municode"],
		ldLibs=["-lrpcrt4", "-luser32"],
	)
	_compilePe(
		"x86_64-w64-mingw32-gcc",
		64,
		[appsDir / "controller_linked.c"],
		linked64,
		includeDirs=[ctrlInc],
		extraFlags=["-municode"],
		ldLibs=[str(buildDir / "lib64" / "libnvdaControllerClient64.a"), "-luser32"],
	)
	_compilePe(
		"i686-w64-mingw32-gcc",
		32,
		[appsDir / "controller_linked.c"],
		linked32,
		includeDirs=[ctrlInc],
		extraFlags=["-municode", "-Wl,--enable-stdcall-fixup"],
		ldLibs=[str(buildDir / "lib32" / "libnvdaControllerClient32.a"), "-luser32"],
	)
	_compilePe(
		"x86_64-w64-mingw32-gcc",
		64,
		[appsDir / "controller_stub_dll.c", appsDir / "nvdaController.def"],
		stubDll64,
		includeDirs=[appsDir],
		extraFlags=["-shared"],
		ldLibs=["-lrpcrt4", "-luser32"],
	)
	_compilePe(
		"i686-w64-mingw32-gcc",
		32,
		[appsDir / "controller_stub_dll.c", appsDir / "nvdaController.def"],
		stubDll32,
		includeDirs=[appsDir],
		extraFlags=["-shared", "-Wl,--kill-at", "-Wl,--enable-stdcall-fixup"],
		ldLibs=["-lrpcrt4", "-luser32"],
	)
	_compilePe(
		"x86_64-w64-mingw32-gcc",
		64,
		[markCancelSrc],
		markCancel64,
		includeDirs=[ctrlInc],
		extraFlags=["-municode"],
		ldLibs=[str(buildDir / "lib64" / "libnvdaControllerClient64.a")],
	)
	_compilePe(
		"x86_64-w64-mingw32-gcc",
		64,
		[freeLibSrc],
		freeLib64,
		includeDirs=[ctrlInc],
		extraFlags=["-municode"],
	)
	_compilePe(
		"i686-w64-mingw32-gcc",
		32,
		[freeLibSrc],
		freeLib32,
		includeDirs=[ctrlInc],
		extraFlags=["-municode"],
	)
	_compilePe(
		"x86_64-w64-mingw32-gcc",
		64,
		[hammerSrc],
		hammer64,
		includeDirs=[ctrlInc],
		extraFlags=["-municode"],
		ldLibs=[str(buildDir / "lib64" / "libnvdaControllerClient64.a")],
	)
	_compilePe(
		"i686-w64-mingw32-gcc",
		32,
		[hammerSrc],
		hammer32,
		includeDirs=[ctrlInc],
		extraFlags=["-municode", "-Wl,--enable-stdcall-fixup"],
		ldLibs=[str(buildDir / "lib32" / "libnvdaControllerClient32.a")],
	)

	return ControllerBins(
		buildDir=buildDir,
		app64=app64,
		app32=app32,
		linked64=linked64,
		linked32=linked32,
		stubDll64=stubDll64,
		stubDll32=stubDll32,
		markCancel64=markCancel64,
		freeLib64=freeLib64,
		freeLib32=freeLib32,
		hammer64=hammer64,
		hammer32=hammer32,
	)


@pytest.fixture(scope="module")
def winePrefix(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
	prefix = tmp_path_factory.mktemp("wine-ctlr-pfx")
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
		subprocess.run(["wineserver", "-k"], env=env, capture_output=True, timeout=15, check=False)


# ---------------------------------------------------------------------------
# 1. PE Build Outputs, Import Hygiene, and Undecorated Export Audit
# ---------------------------------------------------------------------------


def test_controllerPeOutputsImportsAndExports(controllerBins: ControllerBins) -> None:
	bd = controllerBins.buildDir
	expectedLibs = (
		bd / "lib64" / "liblinda_ipc.a",
		bd / "lib32" / "liblinda_ipc.a",
		bd / "lib64" / "libnvdaControllerClient64.a",
		bd / "lib32" / "libnvdaControllerClient32.a",
		bd / "lib64" / "liblinda_controller_srv64.a",
		bd / "lib32" / "liblinda_controller_srv32.a",
	)
	for lib in expectedLibs:
		assert lib.is_file(), f"Missing library {lib}"

	dllChecks = [
		("x86_64-w64-mingw32-objdump", bd / "bin" / "nvdaControllerClient64.dll"),
		("x86_64-w64-mingw32-objdump", bd / "bin64" / "nvdaControllerClient.dll"),
		("i686-w64-mingw32-objdump", bd / "bin" / "nvdaControllerClient32.dll"),
		("i686-w64-mingw32-objdump", bd / "bin32" / "nvdaControllerClient.dll"),
	]
	exeChecks = [
		("x86_64-w64-mingw32-objdump", bd / "bin" / "linda_ncalrpc_host64.exe"),
		("i686-w64-mingw32-objdump", bd / "bin" / "linda_ncalrpc_host32.exe"),
	]

	for objdump, path in dllChecks + exeChecks:
		assert path.is_file(), f"Missing PE artifact {path}"
		out = subprocess.run([objdump, "-p", str(path)], capture_output=True, text=True, check=True).stdout
		dlls = re.findall(r"DLL Name:\s+(\S+)", out)
		assert dlls, f"No DLL imports parsed for {path}"
		for dll in dlls:
			assert not dll.lower().startswith(FORBIDDEN_DLL_PREFIXES), f"{path} imports {dll}"
			assert dll in SYSTEM_DLLS, f"{path} imports unexpected DLL {dll}"

	for objdump, dllPath in dllChecks:
		out = subprocess.run([objdump, "-p", str(dllPath)], capture_output=True, text=True, check=True).stdout
		nameSection = out.split("[Ordinal/Name Pointer] Table", 1)[-1]
		exports = re.findall(r"\[\s*\d+\]\s+\+base\[\s*\d+\]\s+[0-9a-fA-F]+\s+(\S+)", nameSection)
		assert set(exports) == set(EXPECTED_EXPORTS), f"{dllPath} exports={exports}"


# ---------------------------------------------------------------------------
# 2. Unit Tests for controller.py & server.py Integration
# ---------------------------------------------------------------------------


def _fakeSession(closed: bool = False) -> Any:
	events: list[tuple[str, dict[str, Any]]] = []
	state = {"closed": closed}

	def isClosed() -> bool:
		return state["closed"]

	def sendEvent(method: str, params: dict[str, Any] | None = None) -> bool:
		if state["closed"]:
			return False
		events.append((method, params or {}))
		return True

	return types.SimpleNamespace(
		sessionId=1,
		isClosed=isClosed,
		sendEvent=sendEvent,
		events=events,
		state=state,
	)


def _installUnitStubs(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
	from enum import IntEnum

	class SymbolLevel(IntEnum):
		NONE = 0
		SOME = 100
		MOST = 200
		ALL = 300
		CHAR = 1000
		UNCHANGED = -1

	class SpeechPriority(IntEnum):
		NORMAL = 0
		NEXT = 1
		NOW = 2

	class SpeechMode(IntEnum):
		off = 0
		beeps = 1
		talk = 2
		onDemand = 3

	class CallbackCommand:
		def __init__(self, cb: Any) -> None:
			self.cb = cb

		def run(self) -> None:
			self.cb()

	class Action:
		def __init__(self) -> None:
			self.handlers: list[Any] = []

		def register(self, fn: Any) -> None:
			if fn not in self.handlers:
				self.handlers.append(fn)

		def unregister(self, fn: Any) -> None:
			if fn in self.handlers:
				self.handlers.remove(fn)

		def notify(self, **kwargs: Any) -> None:
			for fn in list(self.handlers):
				fn()

	synthDone = Action()
	synthIdx = Action()
	synthChanged = Action()
	state: dict[str, Any] = {
		"sleepMode": False,
		"reportLiveRegions": True,
		"speechMode": SpeechMode.talk,
		"isSpeaking": False,
		"spokenTexts": [],
		"canceled": 0,
		"brailleMessages": [],
		"queued": [],
		"mode": "immediate",
		"speechCanceled": Action(),
		"synthDoneSpeaking": synthDone,
		"synthIndexReached": synthIdx,
		"synthChanged": synthChanged,
		"synth": types.SimpleNamespace(supportedNotifications=frozenset({synthIdx, synthDone})),
		"speakError": None,
		"inputCoreManager": types.SimpleNamespace(isInputHelpActive=False),
	}

	def queueFunction(q: Any, fn: Any, *args: Any, _immediate: bool = False, **kwargs: Any) -> None:
		state["queued"].append((fn, args, kwargs, _immediate))

	def flushQueued() -> None:
		while state["queued"]:
			fn, args, kwargs, _imm = state["queued"].pop(0)
			fn(*args, **kwargs)

	def speakText(text: str) -> None:
		state["spokenTexts"].append(text)

	def cancelSpeech() -> None:
		state["canceled"] += 1
		state["speechCanceled"].notify()

	def speak(speechSequence: list[Any], symbolLevel: Any = None, priority: Any = None) -> None:
		if state["speakError"] is not None:
			raise state["speakError"]
		if state["speechMode"] in (SpeechMode.off, SpeechMode.beeps):
			return
		notifs = getattr(state["synth"], "supportedNotifications", frozenset())
		supportsIdx = state["synthIndexReached"] in notifs
		supportsDone = state["synthDoneSpeaking"] in notifs
		cbs = [item for item in speechSequence if isinstance(item, CallbackCommand)] if supportsIdx else []
		if state["mode"] == "manual":
			state["isSpeaking"] = True
			return
		if state["mode"] == "immediate":
			if supportsDone:
				state["synthDoneSpeaking"].notify()
			for cmd in cbs:
				cmd.run()
		else:
			for cmd in cbs:
				cmd.run()
			if supportsDone:
				state["synthDoneSpeaking"].notify()

	def getSpeakSsmlSpeech(
		ssml: str, markCallback: Any = None, _prefixSpeechCommand: Any = None
	) -> list[Any]:
		if "<bad" in ssml:
			raise ValueError("Malformed XML")
		if ssml in ("<speak/>", "<speak></speak>"):
			return []
		seq: list[Any] = []
		if _prefixSpeechCommand is not None:
			seq.append(_prefixSpeechCommand)
		for m in re.finditer(r"<mark\s+name=['\"]([^'\"]+)['\"]", ssml):
			name = m.group(1)
			if markCallback is not None:
				seq.append(CallbackCommand(lambda n=name: markCallback(n)))
		if not seq or (len(seq) == 1 and seq[0] is _prefixSpeechCommand):
			seq.append("text")
		return seq

	monkeypatch.setitem(
		sys.modules,
		"baseObject",
		types.SimpleNamespace(ScriptableObject=types.SimpleNamespace(SLEEP_FULL="full")),
	)
	monkeypatch.setitem(
		sys.modules,
		"api",
		types.SimpleNamespace(getFocusObject=lambda: types.SimpleNamespace(sleepMode=state["sleepMode"])),
	)
	monkeypatch.setitem(
		sys.modules,
		"config",
		types.SimpleNamespace(conf={"braille": {"reportLiveRegions": state["reportLiveRegions"]}}),
	)
	monkeypatch.setitem(
		sys.modules,
		"queueHandler",
		types.SimpleNamespace(eventQueue=object(), queueFunction=queueFunction),
	)
	monkeypatch.setitem(
		sys.modules,
		"characterProcessing",
		types.SimpleNamespace(SymbolLevel=SymbolLevel),
	)
	monkeypatch.setitem(
		sys.modules,
		"speech.priorities",
		types.SimpleNamespace(SpeechPriority=SpeechPriority),
	)
	monkeypatch.setitem(
		sys.modules,
		"speech.commands",
		types.SimpleNamespace(CallbackCommand=CallbackCommand),
	)
	monkeypatch.setitem(
		sys.modules,
		"speech.speech",
		types.SimpleNamespace(_getSpeakSsmlSpeech=getSpeakSsmlSpeech),
	)
	speechMod = types.SimpleNamespace(
		SpeechMode=SpeechMode,
		getState=lambda: types.SimpleNamespace(speechMode=state["speechMode"]),
		speakText=speakText,
		cancelSpeech=cancelSpeech,
		speak=speak,
		isSpeaking=lambda: state["isSpeaking"],
		speechCanceled=state["speechCanceled"],
	)
	monkeypatch.setitem(sys.modules, "speech", speechMod)
	monkeypatch.setitem(
		sys.modules,
		"synthDriverHandler",
		types.SimpleNamespace(
			synthDoneSpeaking=state["synthDoneSpeaking"],
			synthIndexReached=state["synthIndexReached"],
			synthChanged=state["synthChanged"],
			getSynth=lambda: state["synth"],
		),
	)
	monkeypatch.setitem(
		sys.modules,
		"inputCore",
		types.SimpleNamespace(manager=state["inputCoreManager"]),
	)
	monkeypatch.setitem(
		sys.modules,
		"scriptHandler",
		types.SimpleNamespace(getCurrentScript=lambda: None),
	)
	monkeypatch.setitem(
		sys.modules,
		"speech.sayAll",
		types.SimpleNamespace(
			SayAllHandler=types.SimpleNamespace(isRunning=lambda: False, startedFromScript=False)
		),
	)
	monkeypatch.setitem(
		sys.modules,
		"braille",
		types.SimpleNamespace(
			handler=types.SimpleNamespace(message=lambda text: state["brailleMessages"].append(text))
		),
	)
	state["flushQueued"] = flushQueued
	return state


def test_serverStartAndStopWiresControllerHandlers(
	wineModules: tuple[Any, Any, Any],
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	controller, _protocol, serverMod = wineModules
	serverMod.stop(timeout=1.0)
	controller.terminate()

	infoPath = tmp_path / "wire.json"
	monkeypatch.setenv("LINDA_WINE_BRIDGE_INFO", str(infoPath))
	monkeypatch.delenv("LINDA_WINE_BRIDGE", raising=False)
	monkeypatch.delenv("LINDA_WINE_BRIDGE_SOCKET", raising=False)

	serverMod.start()
	try:
		srv = serverMod.getServer()
		assert srv is not None
		for method in controller._METHODS:
			assert method in srv._requestHandlers
	finally:
		serverMod.stop(timeout=1.0)

	for method in controller._METHODS:
		assert method not in serverMod._globalRequestHandlers


def test_serverStartFailureCleansUpController(
	wineModules: tuple[Any, Any, Any],
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	controller, _protocol, serverMod = wineModules
	serverMod.stop(timeout=1.0)
	controller.terminate()

	monkeypatch.setenv("LINDA_WINE_BRIDGE_INFO", str(tmp_path / "fail.json"))
	monkeypatch.delenv("LINDA_WINE_BRIDGE", raising=False)

	def boom(self: Any) -> None:
		raise RuntimeError("bind failed")

	monkeypatch.setattr(serverMod.WineBridgeServer, "start", boom)
	with pytest.raises(RuntimeError, match="bind failed"):
		serverMod.start()

	assert not serverMod.isRunning()
	assert controller._initialized is False
	for method in controller._METHODS:
		assert method not in serverMod._globalRequestHandlers


def test_controllerUnitCoreMethodsAndSleepModes(
	wineModules: tuple[Any, Any, Any],
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	controller, _protocol, serverMod = wineModules
	stubs = _installUnitStubs(monkeypatch)
	srv = serverMod.WineBridgeServer(infoPath=str(tmp_path / "unit-core.json"))
	controller.initialize(srv)
	try:
		sess = _fakeSession()
		replies: list[tuple[bool, Any, int, str]] = []

		def call(method: str, params: dict[str, Any]) -> Any:
			replies.clear()
			srv._requestHandlers[method](
				sess,
				method,
				params,
				lambda ok, res, code, msg: replies.append((ok, res, code, msg)) or True,
			)
			assert len(replies) == 1 and replies[0][0] is True
			return replies[0][1]

		assert call("controller.testIfRunning", {}) == {"running": True, "status": 0}
		assert call("controller.getProcessId", {}) == {"pid": os.getpid(), "status": 0}

		stubs["isSpeaking"] = True
		assert call("controller.isSpeaking", {}) == {"isSpeaking": True, "status": 0}

		assert call("controller.speakText", {"text": "Hello"}) == {"status": 0}
		assert call("controller.speakText", {"text": 123}) == {"status": 0x57}
		assert call("controller.brailleMessage", {"text": "Br"}) == {"status": 0}
		assert call("controller.cancelSpeech", {}) == {"status": 0}
		assert stubs["queued"][-1][3] is True  # _immediate=True on cancelSpeech
		stubs["flushQueued"]()
		assert stubs["spokenTexts"] == ["Hello"]
		assert stubs["brailleMessages"] == ["Br"]
		assert stubs["canceled"] == 1

		# sleepMode=True allows speech/braille/cancel
		stubs["sleepMode"] = True
		assert call("controller.speakText", {"text": "Allowed"}) == {"status": 0}
		assert call("controller.brailleMessage", {"text": "AllowedBr"}) == {"status": 0}
		assert call("controller.cancelSpeech", {}) == {"status": 0}
		stubs["flushQueued"]()
		assert "Allowed" in stubs["spokenTexts"]

		# SLEEP_FULL returns -1 for v1 methods, 0x5 for speakSsml, 0 for isSpeaking
		stubs["sleepMode"] = "full"
		assert call("controller.speakText", {"text": "Blocked"}) == {"status": -1}
		assert call("controller.cancelSpeech", {}) == {"status": -1}
		assert call("controller.brailleMessage", {"text": "Blocked"}) == {"status": -1}
		assert call("controller.speakSsml", {"ssml": "<speak>x</speak>"}) == {"status": 0x5}
		assert call("controller.isSpeaking", {}) == {"isSpeaking": True, "status": 0}

		# reportLiveRegions=False suppresses brailleMessage while returning 0
		stubs["sleepMode"] = False
		sys.modules["config"].conf["braille"]["reportLiveRegions"] = False
		stubs["brailleMessages"].clear()
		assert call("controller.brailleMessage", {"text": "Suppressed"}) == {"status": 0}
		stubs["flushQueued"]()
		assert stubs["brailleMessages"] == []
	finally:
		controller.terminate()


@pytest.mark.parametrize("synthMode", ["immediate", "timed"])
def test_controllerUnitSpeakSsmlSyncMarksModesAndCancel(
	wineModules: tuple[Any, Any, Any],
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
	synthMode: str,
) -> None:
	controller, _protocol, serverMod = wineModules
	stubs = _installUnitStubs(monkeypatch)
	stubs["mode"] = synthMode
	srv = serverMod.WineBridgeServer(infoPath=str(tmp_path / f"unit-ssml-{synthMode}.json"))
	controller.initialize(srv)
	try:
		sess = _fakeSession()

		def syncCall(params: dict[str, Any]) -> Any:
			done = threading.Event()
			out: list[Any] = []

			def onResp(ok: bool, res: Any, _code: int, _msg: str) -> bool:
				out.append((ok, res))
				done.set()
				return True

			srv._requestHandlers["controller.speakSsml"](
				sess,
				"controller.speakSsml",
				params,
				onResp,
			)
			deadline = time.monotonic() + 3.0
			while not done.is_set() and time.monotonic() < deadline:
				stubs["flushQueued"]()
				time.sleep(0.01)
			assert done.is_set(), f"Sync speakSsml timed out in {synthMode} mode"
			return out[0]

		# Invalid params / XML -> 0x57
		assert syncCall(
			{"ssml": "<speak>x</speak>", "symbolLevel": 999, "priority": 0, "asynchronous": True}
		)[1] == {"status": 0x57}
		assert syncCall({"ssml": "<speak>x</speak>", "symbolLevel": 0, "priority": 99, "asynchronous": True})[
			1
		] == {"status": 0x57}
		assert syncCall({"ssml": "<bad>", "symbolLevel": -1, "priority": 0, "asynchronous": False})[1] == {
			"status": 0x57
		}

		# Empty <speak/> short-circuits cleanly
		assert syncCall({"ssml": "<speak/>", "symbolLevel": -1, "priority": 0, "asynchronous": False})[1] == {
			"status": 0
		}

		# SpeechMode.off / SpeechMode.beeps do not hang
		for modeVal in (stubs["speechMode"].__class__.off, stubs["speechMode"].__class__.beeps):
			stubs["speechMode"] = modeVal
			assert syncCall(
				{"ssml": "<speak>Muted</speak>", "symbolLevel": -1, "priority": 0, "asynchronous": False}
			)[1] == {"status": 0}
		stubs["speechMode"] = stubs["speechMode"].__class__.talk

		# Sync SSML with marks -> FIFO events delivered strictly before response
		sess.events.clear()
		ok, res = syncCall(
			{
				"ssml": "<speak>A<mark name='m1'/>B<mark name='m2'/></speak>",
				"symbolLevel": -1,
				"priority": 0,
				"asynchronous": False,
				"callId": 42,
			}
		)
		assert ok is True and res == {"status": 0}
		assert sess.events == [
			("controller.ssmlMarkReached", {"callId": 42, "name": "m1"}),
			("controller.ssmlMarkReached", {"callId": 42, "name": "m2"}),
		]

		# Cancel while queued -> 0x4C7
		doneCancel = threading.Event()
		cancelRes: list[Any] = []

		def onCancelResp(_ok: bool, r: Any, _code: int, _msg: str) -> bool:
			cancelRes.append(r)
			doneCancel.set()
			return True

		srv._requestHandlers["controller.speakSsml"](
			sess,
			"controller.speakSsml",
			{
				"ssml": "<speak>Slow</speak>",
				"symbolLevel": -1,
				"priority": 0,
				"asynchronous": False,
				"callId": 43,
			},
			onCancelResp,
		)
		stubs["speechCanceled"].notify()
		assert doneCancel.wait(timeout=2.0)
		assert cancelRes == [{"status": 0x4C7}]
		stubs["flushQueued"]()
	finally:
		controller.terminate()


def test_controllerTerminateUnblocksActiveSyncSsml(
	wineModules: tuple[Any, Any, Any],
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	controller, _protocol, serverMod = wineModules
	_installUnitStubs(monkeypatch)
	srv = serverMod.WineBridgeServer(infoPath=str(tmp_path / "unit-term.json"))
	controller.initialize(srv)

	sess = _fakeSession()
	done = threading.Event()
	resBox: list[Any] = []

	def onTermResp(_ok: bool, res: Any, _code: int, _msg: str) -> bool:
		resBox.append(res)
		done.set()
		return True

	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>Unfinished</speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 9,
		},
		onTermResp,
	)
	controller.terminate()
	assert done.wait(timeout=2.0)
	assert resBox == [{"status": 0x4C7}]


def test_syncSpeakSsmlDoesNotBlockSessionReaderThread(
	wineModules: tuple[Any, Any, Any],
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	controller, protocol, serverMod = wineModules
	stubs = _installUnitStubs(monkeypatch)
	infoPath = tmp_path / "nonblock.json"
	srv = serverMod.WineBridgeServer(infoPath=str(infoPath))
	controller.initialize(srv)
	srv.start()
	try:
		with socket.create_connection(("127.0.0.1", srv.port), timeout=2.0) as sock:
			sock.sendall(
				protocol.encodeFrame(
					{
						"type": "hello",
						"id": 1,
						"protocolVersion": 1,
						"token": srv.token,
						"prefixId": "unit",
						"arch": "x64",
						"winePid": 1234,
						"exeName": "test.exe",
						"desktopNamespace": "1.Default",
					}
				)
			)
			ack = protocol.readFrame(sock)
			assert ack is not None and ack.get("ok") is True

			# Send blocking sync speakSsml in manual mode (utterance stays active until canceled).
			stubs["mode"] = "manual"
			sock.sendall(
				protocol.encodeFrame(
					protocol.makeRequest(
						2,
						"controller.speakSsml",
						{
							"ssml": "<speak>Held</speak>",
							"symbolLevel": -1,
							"priority": 0,
							"asynchronous": False,
							"callId": 77,
						},
					)
				)
			)
			deadline = time.monotonic() + 2.0
			while not stubs["queued"] and time.monotonic() < deadline:
				time.sleep(0.01)
			stubs["flushQueued"]()
			assert stubs["isSpeaking"] is True

			# readerThread must still immediately serve isSpeaking & cancelSpeech on the same TCP session!
			sock.sendall(protocol.encodeFrame(protocol.makeRequest(3, "controller.isSpeaking", {})))
			respIs = protocol.readFrame(sock)
			assert respIs is not None and respIs.get("id") == 3
			assert respIs["result"] == {"isSpeaking": True, "status": 0}

			sock.sendall(protocol.encodeFrame(protocol.makeRequest(4, "controller.cancelSpeech", {})))
			respCancel = protocol.readFrame(sock)
			assert respCancel is not None and respCancel.get("id") == 4
			assert respCancel["result"] == {"status": 0}

			stubs["flushQueued"]()
			respSsml = protocol.readFrame(sock)
			assert respSsml is not None and respSsml.get("id") == 2
			assert respSsml["result"] == {"status": 0x4C7}
	finally:
		controller.terminate()
		srv.stop()


# ---------------------------------------------------------------------------
# 3. Live Wine 11.0 (x64 & x86) E2E Tests Against source/linda.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_liveWineShimDllCoreExtendedAndRestartRecovery(
	controllerBins: ControllerBins,
	winePrefix: Path,
	tmp_path: Path,
	arch: str,
) -> None:
	exe = controllerBins.app64 if arch == "x64" else controllerBins.app32
	dllDir = controllerBins.buildDir / "bin"
	unsuffixedDir = controllerBins.buildDir / ("bin64" if arch == "x64" else "bin32")
	xdgRun = tmp_path / f"xdg-{arch}"
	xdgRun.mkdir(mode=0o700)
	infoPath = xdgRun / "linda" / "wine-bridge.json"
	brailleFile = tmp_path / f"braille-{arch}.jsonl"
	hooks = _makeHooksDir(tmp_path / f"hooks-{arch}", brailleFile=brailleFile, sleepControl=True)

	app = _WineCmdApp(
		winePrefix,
		exe,
		"--no-hwnd",
		env={"WINEPATH": _toWinePath(dllDir), "XDG_RUNTIME_DIR": str(xdgRun)},
	)
	try:
		app.waitReady()
		loadInfo = app.cmd("load")
		assert loadInfo == "v1=1 v2=1 v3=1", loadInfo

		# 1. Linda stopped -> 1722
		assert _parseRc(app.cmd("test_running"))[0] == 1722
		assert _parseRc(app.cmd("speak No Linda"))[0] == 1722
		assert _parseRc(app.cmd("cancel"))[0] == 1722
		assert _parseRc(app.cmd("braille No Linda"))[0] == 1722

		# 2. Start live Linda (immediate mode) -> auto-reconnects to 0
		with DesktopSession(tmp_path / f"desktop-{arch}") as desktop:
			nvdaEnv = {
				"XDG_RUNTIME_DIR": str(xdgRun),
				"LINDA_TEST_HOOKS_DIR": str(hooks),
				"LINDA_BRAILLE_FILE": str(brailleFile),
				"LINDA_BRAILLE_COLS": "80",
			}
			nvda = desktop.startNVDA(SESSION_CONFIG, env=nvdaEnv)
			_waitForInfoFile(desktop, nvda, infoPath)

			assert _parseRc(app.cmd("test_running"))[0] == 0
			rcPid, extraPid = _parseRc(app.cmd("get_pid"))
			assert rcPid == 0 and int(extraPid["pid"]) == nvda.process.pid

			# Empty, NULL, huge, and UTF-16 strings
			assert _parseRc(app.cmd("speak_empty"))[0] == 0
			assert _parseRc(app.cmd("braille_empty"))[0] == 0
			assert _parseRc(app.cmd("speak_null"))[0] == 0x57
			assert _parseRc(app.cmd("braille_null"))[0] == 0x57
			assert _parseRc(app.cmd("is_speaking_null"))[0] == 0x57
			assert _parseRc(app.cmd("get_pid_null"))[0] == 0x57

			markBig = desktop.mark()
			assert _parseRc(app.cmd("speak_big 16384"))[0] == 0
			_waitForSpoken(desktop, "ABCDEF", since=markBig)

			for text in ("Zażółć", "日本語テスト"):
				m = desktop.mark()
				bm = len(_readBraille(brailleFile))
				assert _parseRc(app.cmd(f"speak {text}"))[0] == 0
				assert _parseRc(app.cmd(f"braille {text}"))[0] == 0
				_waitForSpoken(desktop, text, since=m)
				_waitForBraille(brailleFile, text, since=bm)

			# Sync SSML with marks in immediate mode (must not hang!)
			assert _parseRc(app.cmd("set_mark_cb 1"))[0] == 0
			app.cmd("clear_marks")
			assert (
				_parseRc(
					app.cmd("speak_ssml -1 0 0 <speak>One<mark name='m1'/>Two<mark name='m2'/></speak>")
				)[0]
				== 0
			)
			assert app.cmd("get_marks") == "marks=m1,m2"

			# Invalid SSML params / XML -> 0x57
			assert _parseRc(app.cmd("speak_ssml 999 0 1 <speak>x</speak>"))[0] == 0x57
			assert _parseRc(app.cmd("speak_ssml 0 99 1 <speak>x</speak>"))[0] == 0x57
			assert _parseRc(app.cmd("speak_ssml 0 0 1 <speak>unclosed"))[0] == 0x57
			assert _parseRc(app.cmd("speak_ssml_null 0 0 1"))[0] == 0x57

			# SLEEP_FULL (-1 / 0x5) vs sleepMode=True (0)
			smark = desktop.mark()
			desktop.press("Insert+shift+s")
			_waitForSpoken(desktop, "Sleep mode on", since=smark)
			assert _parseRc(app.cmd("speak Sleep true ok"))[0] == 0
			desktop.press("Insert+shift+s")
			_waitForSpoken(desktop, "Sleep mode off", since=smark)

			fmark = desktop.mark()
			desktop.press("Insert+shift+F9")
			_waitForSpoken(desktop, "Sleep full on", since=fmark)
			assert _parseRc(app.cmd("speak Blocked"))[0] == -1
			assert _parseRc(app.cmd("cancel"))[0] == -1
			assert _parseRc(app.cmd("braille Blocked"))[0] == -1
			assert _parseRc(app.cmd("speak_ssml -1 0 1 <speak>Blocked</speak>"))[0] == 0x5
			assert _parseRc(app.cmd("is_speaking"))[0] == 0

			# Shutdown Linda -> 1722, then restart -> recovers to 0
			desktop.close()
			assert nvda.process.returncode == 0, nvda.describe()
			nvda.assertClean(logNames=("nvda.log",))
			assert _parseRc(app.cmd("test_running"))[0] == 1722

			nvda2 = desktop.startNVDA(SESSION_CONFIG, env=nvdaEnv)
			_waitForInfoFile(desktop, nvda2, infoPath)
			assert _parseRc(app.cmd("test_running"))[0] == 0
			mRec = desktop.mark()
			assert _parseRc(app.cmd("speak Recovered after restart"))[0] == 0
			_waitForSpoken(desktop, "Recovered after restart", since=mRec)
			desktop.close()
			assert nvda2.process.returncode == 0, nvda2.describe()
			nvda2.assertClean(logNames=("nvda.log",))
	finally:
		app.close()

	# Also verify unsuffixed bin{64,32}/nvdaControllerClient.dll loads cleanly via WINEPATH
	appUnsuffixed = _WineCmdApp(
		winePrefix,
		exe,
		"--no-hwnd",
		env={"WINEPATH": _toWinePath(unsuffixedDir), "XDG_RUNTIME_DIR": str(xdgRun)},
	)
	try:
		appUnsuffixed.waitReady()
		dllArg = _toWinePath(unsuffixedDir / "nvdaControllerClient.dll")
		assert appUnsuffixed.cmd(f"load {dllArg}") == "v1=1 v2=1 v3=1"
		assert _parseRc(appUnsuffixed.cmd("test_running"))[0] == 1722
	finally:
		appUnsuffixed.close()


def test_liveWineTimedSsmlMarksCancelInsideCallbackAndLiveRegionsOff(
	controllerBins: ControllerBins,
	winePrefix: Path,
	tmp_path: Path,
) -> None:
	xdgRun = tmp_path / "xdg-timed"
	xdgRun.mkdir(mode=0o700)
	infoPath = xdgRun / "linda" / "wine-bridge.json"
	brailleFile = tmp_path / "braille-timed.jsonl"
	hooks = _makeHooksDir(tmp_path / "hooks-timed", brailleFile=brailleFile)

	baseIni = SESSION_CONFIG.read_text(encoding="utf-8")
	noLiveIni = tmp_path / "nvda_no_live.ini"
	noLiveIni.write_text(
		baseIni.replace(
			"[braille]\n\tdisplay = noBraille",
			"[braille]\n\tdisplay = noBraille\n\treportLiveRegions = DISABLED",
		),
		encoding="utf-8",
	)

	# 1. Timed speech: sync SSML marks, external cancel -> 0x4C7, isSpeaking, cancel inside mark callback
	app64 = _WineCmdApp(
		winePrefix,
		controllerBins.linked64,
		"--no-hwnd",
		env={"WINEPATH": _toWinePath(controllerBins.buildDir / "bin"), "XDG_RUNTIME_DIR": str(xdgRun)},
	)
	try:
		app64.waitReady()
		with DesktopSession(tmp_path / "desktop-timed") as desktop:
			nvda = desktop.startNVDA(
				SESSION_CONFIG,
				env={
					**TIMED_SPEECH,
					"XDG_RUNTIME_DIR": str(xdgRun),
					"LINDA_TEST_HOOKS_DIR": str(hooks),
					"LINDA_BRAILLE_FILE": str(brailleFile),
				},
			)
			_waitForInfoFile(desktop, nvda, infoPath)

			assert _parseRc(app64.cmd("test_running"))[0] == 0
			assert _parseRc(app64.cmd("set_mark_cb 1"))[0] == 0
			app64.cmd("clear_marks")
			assert (
				_parseRc(
					app64.cmd("speak_ssml -1 0 0 <speak>Alpha<mark name='t1'/>Beta<mark name='t2'/></speak>")
				)[0]
				== 0
			)
			assert app64.cmd("get_marks") == "marks=t1,t2"

			# Background sync SSML + isSpeaking=1 + external cancel -> 0x4C7
			longBody = "timed speech segment " * 25
			assert app64.cmd(f"speak_ssml_bg -1 0 0 <speak>{longBody}</speak>") == "started"
			sawSpeaking = False
			deadline = time.monotonic() + 4.0
			while time.monotonic() < deadline:
				rcSpk, extra = _parseRc(app64.cmd("is_speaking"))
				if rcSpk == 0 and extra.get("speaking") == "1":
					sawSpeaking = True
					break
				time.sleep(0.03)
			assert sawSpeaking, "isSpeaking did not report speaking=1 during timed utterance"
			assert _parseRc(app64.cmd("cancel"))[0] == 0
			assert _parseRc(app64.cmd("wait_ssml"))[0] == 0x4C7

			# Calling cancelSpeech() + isSpeaking() synchronously inside onSsmlMarkReached must not deadlock
			probeEnv = {
				**os.environ,
				**WINE_ENV_DEFAULTS,
				"WINEPREFIX": str(winePrefix),
				"WINEPATH": _toWinePath(controllerBins.buildDir / "bin"),
				"XDG_RUNTIME_DIR": str(xdgRun),
			}
			probe = subprocess.run(
				["wine", str(controllerBins.markCancel64)],
				env=probeEnv,
				capture_output=True,
				text=True,
				timeout=15.0,
				check=False,
			)
			assert probe.returncode == 0, f"{probe.stdout}\n{probe.stderr}"
			pdata = json.loads(probe.stdout)
			assert pdata["calls"] == 1
			assert pdata["cancel_rc"] == 0
			assert pdata["speaking_rc"] == 0
			assert pdata["rc"] in (0, 0x4C7)

			desktop.close()
			assert nvda.process.returncode == 0, nvda.describe()
			nvda.assertClean(logNames=("nvda.log",))
	finally:
		app64.close()

	# 2. Verify reportLiveRegions=False suppresses brailleMessage end-to-end
	app32 = _WineCmdApp(
		winePrefix,
		controllerBins.linked32,
		"--no-hwnd",
		env={"WINEPATH": _toWinePath(controllerBins.buildDir / "bin"), "XDG_RUNTIME_DIR": str(xdgRun)},
	)
	try:
		app32.waitReady()
		with DesktopSession(tmp_path / "desktop-nolive") as desktop2:
			nvdaNoLive = desktop2.startNVDA(
				noLiveIni,
				env={
					"XDG_RUNTIME_DIR": str(xdgRun),
					"LINDA_TEST_HOOKS_DIR": str(hooks),
					"LINDA_BRAILLE_FILE": str(brailleFile),
				},
			)
			_waitForInfoFile(desktop2, nvdaNoLive, infoPath)
			beforeBraille = len(_readBraille(brailleFile))
			assert _parseRc(app32.cmd("braille Suppressed live"))[0] == 0
			time.sleep(SETTLE)
			assert not any(
				"Suppressed live" in str(r.get("rawText", ""))
				for r in _readBraille(brailleFile)[beforeBraille:]
			)
			desktop2.close()
			assert nvdaNoLive.process.returncode == 0, nvdaNoLive.describe()
			nvdaNoLive.assertClean(logNames=("nvda.log",))
	finally:
		app32.close()


def test_liveWineNcalrpcHost64And32AndSingleInstanceMutex(
	controllerBins: ControllerBins,
	winePrefix: Path,
	tmp_path: Path,
) -> None:
	xdgRun = tmp_path / "xdg-ncalrpc"
	xdgRun.mkdir(mode=0o700)
	infoPath = xdgRun / "linda" / "wine-bridge.json"
	brailleFile = tmp_path / "braille-ncalrpc.jsonl"
	hooks = _makeHooksDir(tmp_path / "hooks-ncalrpc", brailleFile=brailleFile)

	endpoint = f"NvdaCtlr.Test.{os.getpid()}"
	host64 = controllerBins.buildDir / "bin" / "linda_ncalrpc_host64.exe"
	host32 = controllerBins.buildDir / "bin" / "linda_ncalrpc_host32.exe"

	# Bundle app-local controller_stub_dll copies (isolated from shim DLLs)
	dir64 = tmp_path / "bundled64"
	dir32 = tmp_path / "bundled32"
	dir64.mkdir()
	dir32.mkdir()
	exe64 = dir64 / controllerBins.app64.name
	exe32 = dir32 / controllerBins.app32.name
	shutil.copy2(controllerBins.app64, exe64)
	shutil.copy2(controllerBins.stubDll64, dir64 / "nvdaControllerClient64.dll")
	shutil.copy2(controllerBins.app32, exe32)
	shutil.copy2(controllerBins.stubDll32, dir32 / "nvdaControllerClient32.dll")

	hostEnv = {
		**os.environ,
		**WINE_ENV_DEFAULTS,
		"WINEPREFIX": str(winePrefix),
		"XDG_RUNTIME_DIR": str(xdgRun),
		"LINDA_NVDA_CTLR_ENDPOINT": endpoint,
	}
	hostProc = subprocess.Popen(
		["wine", str(host64), "--stdin-eof"],
		stdin=subprocess.PIPE,
		stdout=subprocess.PIPE,
		stderr=subprocess.PIPE,
		text=True,
		bufsize=1,
		env=hostEnv,
	)
	try:
		assert hostProc.stdout is not None
		readyLine = hostProc.stdout.readline().strip()
		assert readyLine.startswith(f"READY endpoint={endpoint} "), f"Unexpected host output: {readyLine!r}"

		# Duplicate host on the same endpoint must exit ALREADY_RUNNING without clobbering hostProc
		dup = subprocess.run(
			["wine", str(host32)],
			env=hostEnv,
			capture_output=True,
			text=True,
			timeout=15.0,
			check=False,
		)
		assert dup.returncode == 0
		assert "ALREADY_RUNNING" in dup.stdout

		app64 = _WineCmdApp(
			winePrefix,
			exe64,
			"--no-hwnd",
			env={"LINDA_NVDA_CTLR_ENDPOINT": endpoint},
		)
		app32 = _WineCmdApp(
			winePrefix,
			exe32,
			"--no-hwnd",
			env={"LINDA_NVDA_CTLR_ENDPOINT": endpoint},
		)
		try:
			app64.waitReady()
			app32.waitReady()
			assert app64.cmd("load") == "v1=1 v2=1 v3=1"
			assert app32.cmd("load") == "v1=1 v2=1 v3=1"

			# With Linda stopped, ncalrpc host returns 1722
			assert _parseRc(app64.cmd("test_running"))[0] == 1722
			assert _parseRc(app32.cmd("test_running"))[0] == 1722

			with DesktopSession(tmp_path / "desktop-ncalrpc") as desktop:
				nvda = desktop.startNVDA(
					SESSION_CONFIG,
					env={
						**TIMED_SPEECH,
						"XDG_RUNTIME_DIR": str(xdgRun),
						"LINDA_TEST_HOOKS_DIR": str(hooks),
						"LINDA_BRAILLE_FILE": str(brailleFile),
					},
				)
				_waitForInfoFile(desktop, nvda, infoPath)

				for app, tag in ((app64, "Ncalrpc 64"), (app32, "Ncalrpc 32")):
					assert _parseRc(app.cmd("test_running"))[0] == 0
					m = desktop.mark()
					bm = len(_readBraille(brailleFile))
					assert _parseRc(app.cmd(f"speak {tag} hello"))[0] == 0
					assert _parseRc(app.cmd(f"braille {tag} braille"))[0] == 0
					_waitForSpoken(desktop, f"{tag} hello", since=m)
					_waitForBraille(brailleFile, f"{tag} braille", since=bm)
					rcPid, extraPid = _parseRc(app.cmd("get_pid"))
					assert rcPid == 0 and int(extraPid["pid"]) == nvda.process.pid

					# Synchronous SSML mark forwarding via NvdaCtlrMark.<pid>
					assert _parseRc(app.cmd("set_mark_cb 1"))[0] == 0
					app.cmd("clear_marks")
					assert (
						_parseRc(
							app.cmd(
								"speak_ssml -1 0 0 <speak>One<mark name='r1'/>Two<mark name='r2'/></speak>"
							)
						)[0]
						== 0
					)
					assert app.cmd("get_marks") == "marks=r1,r2"

				# Isolated endpoint must still report 1722
				appIso = _WineCmdApp(
					winePrefix,
					exe64,
					"--no-hwnd",
					env={"LINDA_NVDA_CTLR_ENDPOINT": f"{endpoint}.Isolated"},
				)
				try:
					appIso.waitReady()
					assert appIso.cmd("load") == "v1=1 v2=1 v3=1"
					assert _parseRc(appIso.cmd("test_running"))[0] == 1722
				finally:
					appIso.close()

				desktop.close()
				assert nvda.process.returncode == 0, nvda.describe()
				nvda.assertClean(logNames=("nvda.log",))
		finally:
			app64.close()
			app32.close()
	finally:
		if hostProc.poll() is None and hostProc.stdin is not None:
			try:
				hostProc.stdin.write("quit\n")
				hostProc.stdin.flush()
			except OSError:
				pass
		try:
			hostProc.wait(timeout=5.0)
		except subprocess.TimeoutExpired:
			hostProc.kill()
			hostProc.wait(timeout=5.0)

	# Verify 32-bit host executable also starts and serves requests cleanly on its own endpoint
	ep32 = f"{endpoint}.Host32"
	host32Proc = subprocess.Popen(
		["wine", str(host32), "--endpoint", ep32, "--stdin-eof"],
		stdin=subprocess.PIPE,
		stdout=subprocess.PIPE,
		stderr=subprocess.PIPE,
		text=True,
		bufsize=1,
		env=hostEnv,
	)
	try:
		assert host32Proc.stdout is not None
		ready32 = host32Proc.stdout.readline().strip()
		assert ready32.startswith(f"READY endpoint={ep32} "), f"Unexpected 32-bit host output: {ready32!r}"
	finally:
		if host32Proc.poll() is None and host32Proc.stdin is not None:
			try:
				host32Proc.stdin.write("quit\n")
				host32Proc.stdin.flush()
			except OSError:
				pass
		host32Proc.wait(timeout=5.0)


# ---------------------------------------------------------------------------
# 4. Iteration 2 Regression Tests (Loader Lock, Shutdown Race, Sync SSML)
# ---------------------------------------------------------------------------


def test_controllerInitializeRebindCleansUpPreviousServer(
	wineModules: tuple[Any, Any, Any],
	tmp_path: Path,
) -> None:
	controller, _protocol, serverMod = wineModules
	controller.terminate()
	s1 = serverMod.WineBridgeServer(infoPath=str(tmp_path / "rebind1.json"))
	s2 = serverMod.WineBridgeServer(infoPath=str(tmp_path / "rebind2.json"))
	controller.initialize(s1)
	try:
		for method in controller._METHODS:
			assert method in s1._requestHandlers
		controller.initialize(s2)
		for method in controller._METHODS:
			assert method not in s1._requestHandlers
			assert method in s2._requestHandlers
	finally:
		controller.terminate()
	for method in controller._METHODS:
		assert method not in s1._requestHandlers
		assert method not in s2._requestHandlers


def test_controllerSyncSpeakSsmlSilenceNullAndFallbackSynth(
	wineModules: tuple[Any, Any, Any],
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	controller, _protocol, serverMod = wineModules
	stubs = _installUnitStubs(monkeypatch)
	srv = serverMod.WineBridgeServer(infoPath=str(tmp_path / "unit-silence.json"))
	controller.initialize(srv)
	try:
		sess = _fakeSession()

		def syncCall(params: dict[str, Any]) -> Any:
			done = threading.Event()
			out: list[Any] = []

			def onResp(ok: bool, res: Any, _code: int, _msg: str) -> bool:
				out.append((ok, res))
				done.set()
				return True

			srv._requestHandlers["controller.speakSsml"](sess, "controller.speakSsml", params, onResp)
			deadline = time.monotonic() + 2.0
			while not done.is_set() and time.monotonic() < deadline:
				stubs["flushQueued"]()
				time.sleep(0.01)
			assert done.is_set(), "Sync speakSsml hung on silence/null/fallback synth"
			return out[0]

		# 1. silence synth (empty supportedNotifications) in manual mode must not hang
		stubs["mode"] = "manual"
		stubs["synth"] = types.SimpleNamespace(supportedNotifications=frozenset())
		ok, res = syncCall(
			{
				"ssml": "<speak>Silent<mark name='s1'/></speak>",
				"symbolLevel": -1,
				"priority": 0,
				"asynchronous": False,
				"callId": 101,
			}
		)
		assert ok is True and res == {"status": 0}

		# 2. synth is None must not crash or hang
		stubs["synth"] = None
		ok2, res2 = syncCall(
			{
				"ssml": "<speak>No synth</speak>",
				"symbolLevel": -1,
				"priority": 0,
				"asynchronous": False,
				"callId": 102,
			}
		)
		assert ok2 is True and res2 == {"status": 0}

		# 3. Synth supporting only synthDoneSpeaking (no synthIndexReached) still completes via fallback
		stubs["mode"] = "immediate"
		stubs["synth"] = types.SimpleNamespace(supportedNotifications=frozenset({stubs["synthDoneSpeaking"]}))
		ok3, res3 = syncCall(
			{
				"ssml": "<speak>Fallback</speak>",
				"symbolLevel": -1,
				"priority": 0,
				"asynchronous": False,
				"callId": 103,
			}
		)
		assert ok3 is True and res3 == {"status": 0}
	finally:
		controller.terminate()


def test_controllerSyncSpeakSsmlRunSpeakExceptionAndOnDemandNullInputCore(
	wineModules: tuple[Any, Any, Any],
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	controller, _protocol, serverMod = wineModules
	stubs = _installUnitStubs(monkeypatch)
	srv = serverMod.WineBridgeServer(infoPath=str(tmp_path / "unit-exc.json"))
	controller.initialize(srv)
	try:
		sess = _fakeSession()

		def syncCall(callId: int) -> Any:
			done = threading.Event()
			out: list[Any] = []

			def onResp(ok: bool, res: Any, _code: int, _msg: str) -> bool:
				out.append((ok, res))
				done.set()
				return True

			srv._requestHandlers["controller.speakSsml"](
				sess,
				"controller.speakSsml",
				{
					"ssml": "<speak>Hello</speak>",
					"symbolLevel": -1,
					"priority": 0,
					"asynchronous": False,
					"callId": callId,
				},
				onResp,
			)
			deadline = time.monotonic() + 2.0
			while not done.is_set() and time.monotonic() < deadline:
				stubs["flushQueued"]()
				time.sleep(0.01)
			assert done.is_set(), "Sync speakSsml hung after speech.speak error / onDemand"
			return out[0]

		# 1. SpeechMode.onDemand with inputCore.manager = None must not hang
		stubs["speechMode"] = stubs["speechMode"].__class__.onDemand
		monkeypatch.setattr(sys.modules["inputCore"], "manager", None)
		assert syncCall(201) == (True, {"status": 0})

		# 2. Any unexpected exception raised by speech.speak() must not hang sync speakSsml
		stubs["speechMode"] = stubs["speechMode"].__class__.talk
		stubs["speakError"] = RuntimeError("synthetic speech failure")
		assert syncCall(202) == (True, {"status": 0})
	finally:
		controller.terminate()


def test_controllerUnitSpriNowInterruptingNormalPreservesTrailingMarks(
	wineModules: tuple[Any, Any, Any],
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	controller, _protocol, serverMod = wineModules
	stubs = _installUnitStubs(monkeypatch)
	srv = serverMod.WineBridgeServer(infoPath=str(tmp_path / "unit-preempt.json"))
	controller.initialize(srv)
	try:
		sess = _fakeSession()
		pendingCbs: list[list[Any]] = []

		def preemptSpeak(speechSequence: list[Any], symbolLevel: Any = None, priority: Any = None) -> None:
			pendingCbs.append([item for item in speechSequence if hasattr(item, "run")])

		monkeypatch.setattr(sys.modules["speech"], "speak", preemptSpeak)

		doneNormal = threading.Event()
		resNormal: list[Any] = []
		doneNow = threading.Event()
		resNow: list[Any] = []

		srv._requestHandlers["controller.speakSsml"](
			sess,
			"controller.speakSsml",
			{
				"ssml": "<speak>First<mark name='n1'/>Second<mark name='n2'/>Third</speak>",
				"symbolLevel": -1,
				"priority": 0,
				"asynchronous": False,
				"callId": 301,
			},
			lambda ok, r, _c, _m: resNormal.append((ok, r)) or doneNormal.set() or True,
		)
		stubs["flushQueued"]()
		assert len(pendingCbs) == 1
		normalCbs = pendingCbs[0]
		# Start NORMAL and reach n1
		normalCbs[0].run()
		normalCbs[1].run()

		# Interrupt with Spri.NOW (priority=2)
		srv._requestHandlers["controller.speakSsml"](
			sess,
			"controller.speakSsml",
			{
				"ssml": "<speak>Urgent<mark name='u1'/></speak>",
				"symbolLevel": -1,
				"priority": 2,
				"asynchronous": False,
				"callId": 302,
			},
			lambda ok, r, _c, _m: resNow.append((ok, r)) or doneNow.set() or True,
		)
		stubs["flushQueued"]()
		assert len(pendingCbs) == 2
		nowCbs = pendingCbs[1]
		for cmd in nowCbs:
			cmd.run()
		stubs["synthDoneSpeaking"].notify()
		stubs["flushQueued"]()
		assert doneNow.wait(timeout=2.0)
		assert resNow == [(True, {"status": 0})]

		# NORMAL must still be pending (not unblocked by NOW's synthDoneSpeaking!)
		assert not doneNormal.is_set()

		# Resume NORMAL: trailing mark n2 and completion callback must both arrive
		normalCbs[2].run()
		normalCbs[3].run()
		stubs["synthDoneSpeaking"].notify()
		stubs["flushQueued"]()
		assert doneNormal.wait(timeout=2.0)
		assert resNormal == [(True, {"status": 0})]
		assert sess.events == [
			("controller.ssmlMarkReached", {"callId": 301, "name": "n1"}),
			("controller.ssmlMarkReached", {"callId": 302, "name": "u1"}),
			("controller.ssmlMarkReached", {"callId": 301, "name": "n2"}),
		]
	finally:
		controller.terminate()


def test_liveWineTimedSpriNowInterruptingNormalPreservesTrailingMarks(
	controllerBins: ControllerBins,
	winePrefix: Path,
	tmp_path: Path,
) -> None:
	xdgRun = tmp_path / "xdg-preempt"
	xdgRun.mkdir(mode=0o700)
	infoPath = xdgRun / "linda" / "wine-bridge.json"
	hooks = _makeHooksDir(tmp_path / "hooks-preempt")

	app64 = _WineCmdApp(
		winePrefix,
		controllerBins.linked64,
		"--no-hwnd",
		env={"WINEPATH": _toWinePath(controllerBins.buildDir / "bin"), "XDG_RUNTIME_DIR": str(xdgRun)},
	)
	app32 = _WineCmdApp(
		winePrefix,
		controllerBins.linked32,
		"--no-hwnd",
		env={"WINEPATH": _toWinePath(controllerBins.buildDir / "bin"), "XDG_RUNTIME_DIR": str(xdgRun)},
	)
	try:
		app64.waitReady()
		app32.waitReady()
		with DesktopSession(tmp_path / "desktop-preempt") as desktop:
			nvda = desktop.startNVDA(
				SESSION_CONFIG,
				env={
					"LINDA_TRANSCRIPT_MODE": "timed",
					"LINDA_TRANSCRIPT_MS_PER_CHAR": "25",
					"XDG_RUNTIME_DIR": str(xdgRun),
					"LINDA_TEST_HOOKS_DIR": str(hooks),
				},
			)
			_waitForInfoFile(desktop, nvda, infoPath)

			assert _parseRc(app64.cmd("set_mark_cb 1"))[0] == 0
			assert _parseRc(app32.cmd("set_mark_cb 1"))[0] == 0
			app64.cmd("clear_marks")
			app32.cmd("clear_marks")

			normalSsml = (
				"<speak>First long segment words "
				"<mark name='n1'/>"
				"Second long segment words that take time "
				"<mark name='n2'/>"
				"Third trailing words</speak>"
			)
			assert app64.cmd(f"speak_ssml_bg -1 0 0 {normalSsml}") == "started"

			# Wait until n1 is reached while NORMAL is still speaking Second segment
			deadline = time.monotonic() + 6.0
			sawN1 = False
			while time.monotonic() < deadline:
				if "n1" in app64.cmd("get_marks"):
					sawN1 = True
					break
				time.sleep(0.02)
			assert sawN1, "Timed NORMAL utterance never reached n1"

			# Preempt with Spri.NOW (priority=2)
			assert _parseRc(app32.cmd("speak_ssml -1 2 0 <speak>Urgent<mark name='u1'/></speak>"))[0] == 0
			assert app32.cmd("get_marks") == "marks=u1"

			# Wait for NORMAL to resume and complete; trailing mark n2 MUST be preserved!
			assert _parseRc(app64.cmd("wait_ssml", timeout=20.0))[0] == 0
			assert app64.cmd("get_marks") == "marks=n1,n2"

			desktop.close()
			assert nvda.process.returncode == 0, nvda.describe()
			nvda.assertClean(logNames=("nvda.log",))
	finally:
		app64.close()
		app32.close()


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_liveWineFreeLibraryLoaderLockSafe(
	controllerBins: ControllerBins,
	winePrefix: Path,
	tmp_path: Path,
	arch: str,
) -> None:
	exe = controllerBins.freeLib64 if arch == "x64" else controllerBins.freeLib32
	dllName = "nvdaControllerClient64.dll" if arch == "x64" else "nvdaControllerClient32.dll"
	xdgRun = tmp_path / f"xdg-freelib-{arch}"
	xdgRun.mkdir(mode=0o700)
	infoPath = xdgRun / "linda" / "wine-bridge.json"
	hooks = _makeHooksDir(tmp_path / f"hooks-freelib-{arch}")

	env = {
		**os.environ,
		**WINE_ENV_DEFAULTS,
		"WINEPREFIX": str(winePrefix),
		"WINEPATH": _toWinePath(controllerBins.buildDir / "bin"),
		"XDG_RUNTIME_DIR": str(xdgRun),
	}
	proc = subprocess.Popen(
		["wine", str(exe), dllName],
		stdin=subprocess.PIPE,
		stdout=subprocess.PIPE,
		stderr=subprocess.PIPE,
		text=True,
		bufsize=1,
		env=env,
	)
	try:
		assert proc.stdout is not None
		firstLine = proc.stdout.readline().strip()
		assert firstLine == "OFFLINE_UNLOAD_OK", f"Unexpected output: {firstLine!r}"

		with DesktopSession(tmp_path / f"desktop-freelib-{arch}") as desktop:
			nvda = desktop.startNVDA(
				SESSION_CONFIG,
				env={
					"XDG_RUNTIME_DIR": str(xdgRun),
					"LINDA_TEST_HOOKS_DIR": str(hooks),
				},
			)
			_waitForInfoFile(desktop, nvda, infoPath)

			assert proc.stdin is not None
			proc.stdin.write("go\n")
			proc.stdin.flush()

			out, err = proc.communicate(timeout=15.0)
			assert proc.returncode == 0, (
				f"FreeLibrary probe failed rc={proc.returncode}\nout={out}\nerr={err}"
			)
			assert "CONNECTED_RELOAD_FREE_OK" in out, f"out={out}\nerr={err}"

			desktop.close()
			assert nvda.process.returncode == 0, nvda.describe()
			nvda.assertClean(logNames=("nvda.log",))
	finally:
		if proc.poll() is None:
			proc.kill()
			proc.wait(timeout=5.0)


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_liveWineConcurrentShutdownReturns1722Never1726(
	controllerBins: ControllerBins,
	winePrefix: Path,
	wineModules: tuple[Any, Any, Any],
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
	arch: str,
) -> None:
	controller, _protocol, serverMod = wineModules
	serverMod.stop(timeout=1.0)
	controller.terminate()

	stubs = _installUnitStubs(monkeypatch)
	infoPath = tmp_path / f"hammer-{arch}.json"
	monkeypatch.setenv("LINDA_WINE_BRIDGE_INFO", str(infoPath))
	monkeypatch.delenv("LINDA_WINE_BRIDGE", raising=False)
	monkeypatch.delenv("LINDA_WINE_BRIDGE_SOCKET", raising=False)

	exe = controllerBins.hammer64 if arch == "x64" else controllerBins.hammer32
	wineEnv = {
		**os.environ,
		**WINE_ENV_DEFAULTS,
		"WINEPREFIX": str(winePrefix),
		"WINEPATH": _toWinePath(controllerBins.buildDir / "bin"),
		"LINDA_WINE_BRIDGE_INFO": str(infoPath),
	}

	serverMod.start()
	proc = subprocess.Popen(
		["wine", str(exe), "3000"],
		stdout=subprocess.PIPE,
		stderr=subprocess.PIPE,
		text=True,
		env=wineEnv,
	)
	try:
		for _cycle in range(5):
			time.sleep(0.25)
			stubs["flushQueued"]()
			serverMod.stop(timeout=0.5)
			time.sleep(0.05)
			serverMod.start()
		out, err = proc.communicate(timeout=20.0)
		assert proc.returncode == 0, f"Hammer failed rc={proc.returncode}\nout={out}\nerr={err}"
		data = json.loads(out.strip().splitlines()[-1])
		assert data["ok"] > 0, f"Expected successful calls during hammer, got {data}"
		assert data["unavail"] > 0, f"Expected 1722 calls during stop/start cycles, got {data}"
		assert data["unexp"] == 0, f"Unexpected non-1722 error during shutdown: {data}"
	finally:
		if proc.poll() is None:
			proc.kill()
			proc.wait(timeout=5.0)
		serverMod.stop(timeout=1.0)
		controller.terminate()


# ---------------------------------------------------------------------------
# 5. Iteration 3 Regression Tests (Real SpeechManager Edge Cases)
# ---------------------------------------------------------------------------

_REAL_SPEECH_PREAMBLE = """
import os
import threading
import time
import types
from pathlib import Path

import core
import NVDAHelper
from linuxPlatform import testHooks
testHooks.install()
import characterProcessing
import config
import languageHandler
import nvwave
import queueHandler
import speech
import speechDictHandler
import synthDriverHandler
from linuxPlatform.wine import controller, server

languageHandler.setLanguage("en")
nvwave.initialize()
speechDictHandler.initialize()
characterProcessing.initialize()
config.conf["speech"]["synth"] = "transcript"
speech.initialize()

def pump():
	while not queueHandler.eventQueue.empty():
		queueHandler.pumpAll()

def makeFakeSession():
	events = []
	state = {"closed": False}
	return types.SimpleNamespace(
		sessionId=1,
		isClosed=lambda: state["closed"],
		sendEvent=lambda method, params=None: events.append((method, params or {})) or True,
		events=events,
		state=state,
	)

def callSyncSsml(srv, sess, params, timeout=3.0, pumpInterval=0.01):
	done = threading.Event()
	out = []
	def onResp(ok, res, code, msg):
		out.append((ok, res, code, msg))
		done.set()
		return True
	srv._requestHandlers["controller.speakSsml"](sess, "controller.speakSsml", params, onResp)
	deadline = time.monotonic() + timeout
	while not done.is_set() and time.monotonic() < deadline:
		pump()
		time.sleep(pumpInterval)
	assert done.is_set(), f"Sync speakSsml timed out: {params}"
	return out[0]
"""


def test_realSpeechManagerDoneOnlySynthSyncSsml(tmp_path: Path) -> None:
	code = (
		_REAL_SPEECH_PREAMBLE
		+ """
from collections import OrderedDict

class DoneOnlySynth(synthDriverHandler.SynthDriver):
	name = "doneOnlyTest"
	description = "Done only test synth"
	supportedSettings = frozenset()
	supportedNotifications = frozenset({synthDriverHandler.synthDoneSpeaking})
	_availableVoices = OrderedDict({"default": synthDriverHandler.VoiceInfo("default", "Default")})

	def __init__(self, deferred=False):
		super().__init__()
		self.deferred = deferred
		self.spoken = []
		self.pending = []
		self.canceled = 0

	@classmethod
	def check(cls):
		return True

	def _get_voice(self):
		return "default"

	def speak(self, speechSequence):
		self.spoken.append(list(speechSequence))
		if self.deferred:
			self.pending.append(list(speechSequence))
		else:
			synthDriverHandler.synthDoneSpeaking.notify(synth=self)

	def finishOne(self):
		assert self.pending
		self.pending.pop(0)
		synthDriverHandler.synthDoneSpeaking.notify(synth=self)

	def cancel(self):
		self.canceled += 1
		self.pending.clear()

infoPath = Path(os.environ["LINDA_WINE_BRIDGE_INFO"])
srv = server.WineBridgeServer(infoPath=str(infoPath))
controller.initialize(srv)
try:
	sess = makeFakeSession()

	# 1. Immediate DoneOnlySynth
	doneImm = DoneOnlySynth(deferred=False)
	doneImm.initSettings()
	synthDriverHandler._curSynth.cancel()
	synthDriverHandler._curSynth.terminate()
	synthDriverHandler._curSynth = doneImm
	synthDriverHandler.synthChanged.notify(synth=doneImm, audioOutputDevice="", isFallback=False)

	ok, res, _c, _m = callSyncSsml(
		srv,
		sess,
		{
			"ssml": "<speak>Hello<mark name='d1'/>World</speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 10,
		},
	)
	assert ok is True and res == {"status": 0}, res
	assert speech._manager._indexesSpeaking == []
	assert sess.events == [("controller.ssmlMarkReached", {"callId": 10, "name": "d1"})]

	# Subsequent NORMAL call works without being wedged
	sess.events.clear()
	ok2, res2, _c, _m = callSyncSsml(
		srv,
		sess,
		{
			"ssml": "<speak>Second<mark name='d2'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 11,
		},
	)
	assert ok2 is True and res2 == {"status": 0}, res2
	assert speech._manager._indexesSpeaking == []
	assert sess.events == [("controller.ssmlMarkReached", {"callId": 11, "name": "d2"})]

	# 2. Deferred DoneOnlySynth with Spri.NOW interrupting Spri.NORMAL
	doneDef = DoneOnlySynth(deferred=True)
	doneDef.initSettings()
	doneImm.cancel()
	doneImm.terminate()
	synthDriverHandler._curSynth = doneDef
	synthDriverHandler.synthChanged.notify(synth=doneDef, audioOutputDevice="", isFallback=False)
	sess.events.clear()

	doneNormal = threading.Event()
	resNormal = []
	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>Normal<mark name='dn1'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 12,
		},
		lambda ok, r, _c, _m: resNormal.append((ok, r)) or doneNormal.set() or True,
	)
	pump()
	assert len(doneDef.pending) == 1

	doneNow = threading.Event()
	resNow = []
	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>Urgent<mark name='du1'/></speak>",
			"symbolLevel": -1,
			"priority": 2,
			"asynchronous": False,
			"callId": 13,
		},
		lambda ok, r, _c, _m: resNow.append((ok, r)) or doneNow.set() or True,
	)
	pump()
	assert len(doneDef.pending) == 1
	assert not doneNormal.is_set()

	# Finish NOW -> NOW completes, NORMAL resumes
	doneDef.finishOne()
	deadline = time.monotonic() + 2.0
	while not doneNow.is_set() and time.monotonic() < deadline:
		pump()
		time.sleep(0.01)
	assert doneNow.is_set() and resNow == [(True, {"status": 0})]
	assert not doneNormal.is_set()
	assert len(doneDef.pending) == 1

	# Finish resumed NORMAL
	doneDef.finishOne()
	deadline = time.monotonic() + 2.0
	while not doneNormal.is_set() and time.monotonic() < deadline:
		pump()
		time.sleep(0.01)
	assert doneNormal.is_set() and resNormal == [(True, {"status": 0})]
	assert speech._manager._indexesSpeaking == []
	assert sess.events == [
		("controller.ssmlMarkReached", {"callId": 13, "name": "du1"}),
		("controller.ssmlMarkReached", {"callId": 12, "name": "dn1"}),
	]
finally:
	controller.terminate()
	synthDriverHandler.setSynth(None)
"""
	)
	res = harness.runChild(
		tmp_path,
		code,
		env={
			"LINDA_TEST_HOOKS_DIR": str(harness.HERE),
			"LINDA_TRANSCRIPT_MODE": "immediate",
			"LINDA_WINE_BRIDGE_INFO": str(tmp_path / "done-only.json"),
		},
	)
	res.assertClean()


def test_realSpeechManagerMidFlightSetSynthSilenceAndNone(tmp_path: Path) -> None:
	code = (
		_REAL_SPEECH_PREAMBLE
		+ """
infoPath = Path(os.environ["LINDA_WINE_BRIDGE_INFO"])
srv = server.WineBridgeServer(infoPath=str(infoPath))
controller.initialize(srv)
try:
	sess = makeFakeSession()
	for targetSynth in ("silence", None):
		assert synthDriverHandler.setSynth("transcript")
		synth = synthDriverHandler.getSynth()
		assert synth is not None

		done = threading.Event()
		out = []
		srv._requestHandlers["controller.speakSsml"](
			sess,
			"controller.speakSsml",
			{
				"ssml": "<speak>Mid<mark name='m1'/>Flight</speak>",
				"symbolLevel": -1,
				"priority": 0,
				"asynchronous": False,
				"callId": 20,
			},
			lambda ok, r, _c, _m: out.append((ok, r)) or done.set() or True,
		)
		deadline = time.monotonic() + 2.0
		while not synth.pendingNotifications and time.monotonic() < deadline:
			pump()
			time.sleep(0.01)
		assert synth.pendingNotifications, "Utterance never reached transcript synth"

		# Mid-flight switch to silence / None must unblock sync speakSsml cleanly without hanging
		assert synthDriverHandler.setSynth(targetSynth)
		deadline = time.monotonic() + 2.0
		while not done.is_set() and time.monotonic() < deadline:
			pump()
			time.sleep(0.01)
		assert done.is_set(), f"Sync speakSsml hung on mid-flight setSynth({targetSynth!r})"
		assert out == [(True, {"status": 0x4C7})], f"Unexpected result for {targetSynth!r}: {out}"
		pump()
		assert speech._manager._indexesSpeaking == []

	# Switching back to transcript works cleanly without cancelSpeech()
	assert synthDriverHandler.setSynth("transcript")
	synth = synthDriverHandler.getSynth()
	sess.events.clear()
	done2 = threading.Event()
	out2 = []
	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>After<mark name='ok1'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 21,
		},
		lambda ok, r, _c, _m: out2.append((ok, r)) or done2.set() or True,
	)
	deadline = time.monotonic() + 2.0
	while not done2.is_set() and time.monotonic() < deadline:
		pump()
		if synth.pendingNotifications:
			synth.advance(10)
		time.sleep(0.01)
	assert done2.is_set() and out2 == [(True, {"status": 0})]
	assert speech._manager._indexesSpeaking == []
	assert sess.events == [("controller.ssmlMarkReached", {"callId": 21, "name": "ok1"})]
finally:
	controller.terminate()
	synthDriverHandler.setSynth(None)
"""
	)
	res = harness.runChild(
		tmp_path,
		code,
		env={
			"LINDA_TEST_HOOKS_DIR": str(harness.HERE),
			"LINDA_TRANSCRIPT_MODE": "manual",
			"LINDA_WINE_BRIDGE_INFO": str(tmp_path / "midflight.json"),
		},
	)
	res.assertClean()


def test_realSpeechManagerSilenceSynthLeavesNoStaleIndexes(tmp_path: Path) -> None:
	code = (
		_REAL_SPEECH_PREAMBLE
		+ """
infoPath = Path(os.environ["LINDA_WINE_BRIDGE_INFO"])
srv = server.WineBridgeServer(infoPath=str(infoPath))
controller.initialize(srv)
try:
	sess = makeFakeSession()
	assert synthDriverHandler.setSynth("silence")

	# Sync speakSsml, async speakSsml, and speakText on silence must leave _indexesSpeaking empty
	ok, res, _c, _m = callSyncSsml(
		srv,
		sess,
		{
			"ssml": "<speak>Silent<mark name='s1'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 30,
		},
	)
	assert ok is True and res == {"status": 0}
	assert speech._manager._indexesSpeaking == []

	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>AsyncSilent</speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": True,
			"callId": 31,
		},
		lambda ok, r, _c, _m: True,
	)
	srv._requestHandlers["controller.speakText"](
		sess,
		"controller.speakText",
		{"text": "TextSilent"},
		lambda ok, r, _c, _m: True,
	)
	pump()
	assert speech._manager._indexesSpeaking == []

	# Switch back to transcript WITHOUT calling speech.cancelSpeech(); NORMAL speech must not wedge!
	assert synthDriverHandler.setSynth("transcript")
	ok2, res2, _c, _m = callSyncSsml(
		srv,
		sess,
		{
			"ssml": "<speak>Speaking<mark name='t1'/>Again</speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 32,
		},
	)
	assert ok2 is True and res2 == {"status": 0}
	assert speech._manager._indexesSpeaking == []
	assert sess.events == [("controller.ssmlMarkReached", {"callId": 32, "name": "t1"})]
finally:
	controller.terminate()
	synthDriverHandler.setSynth(None)
"""
	)
	res = harness.runChild(
		tmp_path,
		code,
		env={
			"LINDA_TEST_HOOKS_DIR": str(harness.HERE),
			"LINDA_TRANSCRIPT_MODE": "immediate",
			"LINDA_WINE_BRIDGE_INFO": str(tmp_path / "silence-indexes.json"),
		},
	)
	res.assertClean()


def test_realSpeechManagerPausedSpeechSyncSpeakSsmlAndExternalCancel(tmp_path: Path) -> None:
	code = (
		_REAL_SPEECH_PREAMBLE
		+ """
infoPath = Path(os.environ["LINDA_WINE_BRIDGE_INFO"])
srv = server.WineBridgeServer(infoPath=str(infoPath))
controller.initialize(srv)
try:
	sess = makeFakeSession()

	# 1. Active speech.pauseSpeech(True) must not cause sync speakSsml to falsely return 0x4C7
	speech.pauseSpeech(True)
	assert speech.getState().isPaused is True
	ok, res, _c, _m = callSyncSsml(
		srv,
		sess,
		{
			"ssml": "<speak>Paused<mark name='p1'/>Resumed</speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 40,
		},
	)
	assert ok is True and res == {"status": 0}, f"Paused speech falsely returned: {res}"
	assert sess.events == [("controller.ssmlMarkReached", {"callId": 40, "name": "p1"})]
	assert speech._manager._indexesSpeaking == []

	# 2. External speech.cancelSpeech() BEFORE runSpeak executes must still return 0x4C7
	sess.events.clear()
	doneCancel = threading.Event()
	outCancel = []
	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>Queued<mark name='q1'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 41,
		},
		lambda ok, r, _c, _m: outCancel.append((ok, r)) or doneCancel.set() or True,
	)
	speech.cancelSpeech()
	assert doneCancel.wait(timeout=2.0)
	assert outCancel == [(True, {"status": 0x4C7})]
	pump()
	assert sess.events == []
	assert speech._manager._indexesSpeaking == []
finally:
	controller.terminate()
	synthDriverHandler.setSynth(None)
"""
	)
	res = harness.runChild(
		tmp_path,
		code,
		env={
			"LINDA_TEST_HOOKS_DIR": str(harness.HERE),
			"LINDA_TRANSCRIPT_MODE": "immediate",
			"LINDA_WINE_BRIDGE_INFO": str(tmp_path / "paused-cancel.json"),
		},
	)
	res.assertClean()


def test_realSpeechManagerMultiUtteranceMidFlightSetSynth(tmp_path: Path) -> None:
	code = (
		_REAL_SPEECH_PREAMBLE
		+ """
infoPath = Path(os.environ["LINDA_WINE_BRIDGE_INFO"])
srv = server.WineBridgeServer(infoPath=str(infoPath))
controller.initialize(srv)
try:
	sess = makeFakeSession()

	# 1. Mid-flight setSynth(None) / setSynth("silence") with queued speech.speakText
	for targetSynth in (None, "silence"):
		assert synthDriverHandler.setSynth("transcript")
		synth = synthDriverHandler.getSynth()
		doneA = threading.Event()
		outA = []
		srv._requestHandlers["controller.speakSsml"](
			sess,
			"controller.speakSsml",
			{
				"ssml": "<speak>Active<mark name='a1'/></speak>",
				"symbolLevel": -1,
				"priority": 0,
				"asynchronous": False,
				"callId": 100,
			},
			lambda ok, r, _c, _m, d=doneA, o=outA: o.append((ok, r)) or d.set() or True,
		)
		deadline = time.monotonic() + 2.0
		while not synth.pendingNotifications and time.monotonic() < deadline:
			pump()
			time.sleep(0.01)
		assert synth.pendingNotifications

		speech.speakText("Queued NVDA speech")
		pump()

		assert synthDriverHandler.setSynth(targetSynth)
		deadline = time.monotonic() + 2.0
		while not doneA.is_set() and time.monotonic() < deadline:
			pump()
			time.sleep(0.01)
		assert doneA.is_set() and outA == [(True, {"status": 0x4C7})], outA
		pump()
		assert speech._manager._indexesSpeaking == []
		assert synthDriverHandler.setSynth("transcript")
		speech.cancelSpeech()

	# 2. Two queued sync speakSsml calls + mid-flight setSynth(None) and setSynth("transcript")
	for targetSynth in (None, "transcript"):
		assert synthDriverHandler.setSynth("transcript")
		t1 = synthDriverHandler.getSynth()
		done1 = threading.Event()
		done2 = threading.Event()
		out1, out2 = [], []
		srv._requestHandlers["controller.speakSsml"](
			sess,
			"controller.speakSsml",
			{
				"ssml": "<speak>First<mark name='f1'/></speak>",
				"symbolLevel": -1,
				"priority": 0,
				"asynchronous": False,
				"callId": 101,
			},
			lambda ok, r, _c, _m, d=done1, o=out1: o.append((ok, r)) or d.set() or True,
		)
		srv._requestHandlers["controller.speakSsml"](
			sess,
			"controller.speakSsml",
			{
				"ssml": "<speak>AbortedSecond<mark name='f2'/></speak>",
				"symbolLevel": -1,
				"priority": 0,
				"asynchronous": False,
				"callId": 102,
			},
			lambda ok, r, _c, _m, d=done2, o=out2: o.append((ok, r)) or d.set() or True,
		)
		deadline = time.monotonic() + 2.0
		while not t1.pendingNotifications and time.monotonic() < deadline:
			pump()
			time.sleep(0.01)
		pump()
		assert t1.pendingNotifications

		assert synthDriverHandler.setSynth(targetSynth)
		t2 = synthDriverHandler.getSynth()
		deadline = time.monotonic() + 2.0
		while not (done1.is_set() and done2.is_set()) and time.monotonic() < deadline:
			pump()
			time.sleep(0.01)
		assert done1.is_set() and out1 == [(True, {"status": 0x4C7})], out1
		assert done2.is_set() and out2 == [(True, {"status": 0x4C7})], out2
		pump()
		assert speech._manager._indexesSpeaking == []
		assert speech._manager._curPriQueue is None
		if targetSynth == "transcript":
			assert t2 is not None and t2 is not t1
			speakEvs = [e for e in t2.events if e["kind"] == "speak"]
			assert speakEvs == [], f"Aborted utterance spoken on new synth: {speakEvs}"

	# 3. Clean recovery on transcript after multi-utterance mid-flight aborts
	assert synthDriverHandler.setSynth("transcript")
	tRec = synthDriverHandler.getSynth()
	sess.events.clear()
	doneRec = threading.Event()
	outRec = []
	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>Recovered<mark name='r1'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 103,
		},
		lambda ok, r, _c, _m: outRec.append((ok, r)) or doneRec.set() or True,
	)
	deadline = time.monotonic() + 2.0
	while not doneRec.is_set() and time.monotonic() < deadline:
		pump()
		if tRec.pendingNotifications:
			tRec.advance(10)
		time.sleep(0.01)
	assert doneRec.is_set() and outRec == [(True, {"status": 0})]
	assert sess.events == [("controller.ssmlMarkReached", {"callId": 103, "name": "r1"})]
	assert speech._manager._indexesSpeaking == []
finally:
	controller.terminate()
	synthDriverHandler.setSynth(None)
"""
	)
	res = harness.runChild(
		tmp_path,
		code,
		env={
			"LINDA_TEST_HOOKS_DIR": str(harness.HERE),
			"LINDA_TRANSCRIPT_MODE": "manual",
			"LINDA_WINE_BRIDGE_INFO": str(tmp_path / "multi-midflight.json"),
		},
	)
	res.assertClean()


def test_realSpeechManagerDoneOnlySynthPreemptAndUnregisterRace(tmp_path: Path) -> None:
	code = (
		_REAL_SPEECH_PREAMBLE
		+ """
from collections import OrderedDict

class DoneOnlySynth(synthDriverHandler.SynthDriver):
	name = "doneOnlyRace"
	description = "Done only test synth"
	supportedSettings = frozenset()
	supportedNotifications = frozenset({synthDriverHandler.synthDoneSpeaking})
	_availableVoices = OrderedDict({"default": synthDriverHandler.VoiceInfo("default", "Default")})

	def __init__(self):
		super().__init__()
		self.pending = []

	@classmethod
	def check(cls):
		return True

	def _get_voice(self):
		return "default"

	def speak(self, speechSequence):
		self.pending.append(list(speechSequence))

	def finishOne(self):
		assert self.pending
		self.pending.pop(0)
		synthDriverHandler.synthDoneSpeaking.notify(synth=self)

	def cancel(self):
		self.pending.clear()

infoPath = Path(os.environ["LINDA_WINE_BRIDGE_INFO"])
srv = server.WineBridgeServer(infoPath=str(infoPath))
controller.initialize(srv)
try:
	sess = makeFakeSession()
	doneDef = DoneOnlySynth()
	doneDef.initSettings()
	synthDriverHandler._curSynth.cancel()
	synthDriverHandler._curSynth.terminate()
	synthDriverHandler._curSynth = doneDef
	synthDriverHandler.synthChanged.notify(synth=doneDef, audioOutputDevice="", isFallback=False)

	# E1a: non-doneCmd speakText precedes sync speakSsml
	srv._requestHandlers["controller.speakText"](
		sess,
		"controller.speakText",
		{"text": "Preceding text"},
		lambda ok, r, _c, _m: True,
	)
	pump()
	assert len(doneDef.pending) == 1

	doneE1a = threading.Event()
	resE1a = []
	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>AfterText<mark name='e1a'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 201,
		},
		lambda ok, r, _c, _m: resE1a.append((ok, r)) or doneE1a.set() or True,
	)
	pump()
	assert not doneE1a.is_set()
	doneDef.finishOne()
	pump()
	assert len(doneDef.pending) == 1 and not doneE1a.is_set()
	doneDef.finishOne()
	deadline = time.monotonic() + 2.0
	while not doneE1a.is_set() and time.monotonic() < deadline:
		pump()
		time.sleep(0.01)
	assert doneE1a.is_set() and resE1a == [(True, {"status": 0})]
	assert sess.events == [("controller.ssmlMarkReached", {"callId": 201, "name": "e1a"})]
	assert speech._manager._indexesSpeaking == []

	# E1b: Spri.NOW async speakSsml preempts active NORMAL sync speakSsml
	sess.events.clear()
	doneE1b = threading.Event()
	resE1b = []
	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>Normal<mark name='e1b'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 202,
		},
		lambda ok, r, _c, _m: resE1b.append((ok, r)) or doneE1b.set() or True,
	)
	pump()
	assert len(doneDef.pending) == 1

	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>UrgentAsync</speak>",
			"symbolLevel": -1,
			"priority": 2,
			"asynchronous": True,
			"callId": 203,
		},
		lambda ok, r, _c, _m: True,
	)
	pump()
	assert len(doneDef.pending) == 1 and not doneE1b.is_set()
	doneDef.finishOne()
	pump()
	assert len(doneDef.pending) == 1 and not doneE1b.is_set()
	doneDef.finishOne()
	deadline = time.monotonic() + 2.0
	while not doneE1b.is_set() and time.monotonic() < deadline:
		pump()
		time.sleep(0.01)
	assert doneE1b.is_set() and resE1b == [(True, {"status": 0})]
	assert sess.events == [("controller.ssmlMarkReached", {"callId": 202, "name": "e1b"})]
	assert speech._manager._indexesSpeaking == []

	# Lock serialization on synthDoneSpeaking.unregister / register
	origUnreg = synthDriverHandler.synthDoneSpeaking.unregister
	unregHeldLock = []

	def checkedUnreg(fn):
		if fn is controller._onDoneOnlySynthSpeaking:
			acquired = controller._lock.acquire(blocking=False)
			if acquired:
				controller._lock.release()
			unregHeldLock.append(not acquired)
		return origUnreg(fn)

	synthDriverHandler.synthDoneSpeaking.unregister = checkedUnreg
	try:
		sess.events.clear()
		doneC1 = threading.Event()
		resC1 = []
		srv._requestHandlers["controller.speakSsml"](
			sess,
			"controller.speakSsml",
			{
				"ssml": "<speak>One<mark name='c1'/></speak>",
				"symbolLevel": -1,
				"priority": 0,
				"asynchronous": False,
				"callId": 204,
			},
			lambda ok, r, _c, _m: resC1.append((ok, r)) or doneC1.set() or True,
		)
		pump()
		doneDef.finishOne()
		deadline = time.monotonic() + 2.0
		while not doneC1.is_set() and time.monotonic() < deadline:
			pump()
			time.sleep(0.01)
		assert doneC1.is_set() and resC1 == [(True, {"status": 0})]
		# Wait until worker exits finally:
		deadline = time.monotonic() + 2.0
		while not unregHeldLock and time.monotonic() < deadline:
			time.sleep(0.01)
		assert unregHeldLock == [True], f"unregister did not hold _lock: {unregHeldLock}"

		# Concurrent Call 1 + Call 2 queued together on DoneOnlySynth
		sess.events.clear()
		doneB1 = threading.Event()
		doneB2 = threading.Event()
		resB1, resB2 = [], []
		srv._requestHandlers["controller.speakSsml"](
			sess,
			"controller.speakSsml",
			{
				"ssml": "<speak>FirstConc<mark name='b1'/></speak>",
				"symbolLevel": -1,
				"priority": 0,
				"asynchronous": False,
				"callId": 205,
			},
			lambda ok, r, _c, _m: resB1.append((ok, r)) or doneB1.set() or True,
		)
		srv._requestHandlers["controller.speakSsml"](
			sess,
			"controller.speakSsml",
			{
				"ssml": "<speak>SecondConc<mark name='b2'/></speak>",
				"symbolLevel": -1,
				"priority": 0,
				"asynchronous": False,
				"callId": 206,
			},
			lambda ok, r, _c, _m: resB2.append((ok, r)) or doneB2.set() or True,
		)
		pump()
		assert len(doneDef.pending) == 1
		doneDef.finishOne()
		deadline = time.monotonic() + 2.0
		while not doneB1.is_set() and time.monotonic() < deadline:
			pump()
			time.sleep(0.01)
		assert doneB1.is_set() and resB1 == [(True, {"status": 0})]
		assert not doneB2.is_set()
		assert len(doneDef.pending) == 1
		doneDef.finishOne()
		deadline = time.monotonic() + 2.0
		while not doneB2.is_set() and time.monotonic() < deadline:
			pump()
			time.sleep(0.01)
		assert doneB2.is_set() and resB2 == [(True, {"status": 0})]
		assert sess.events == [
			("controller.ssmlMarkReached", {"callId": 205, "name": "b1"}),
			("controller.ssmlMarkReached", {"callId": 206, "name": "b2"}),
		]
		assert speech._manager._indexesSpeaking == []
	finally:
		synthDriverHandler.synthDoneSpeaking.unregister = origUnreg
finally:
	controller.terminate()
	synthDriverHandler.setSynth(None)
"""
	)
	res = harness.runChild(
		tmp_path,
		code,
		env={
			"LINDA_TEST_HOOKS_DIR": str(harness.HERE),
			"LINDA_TRANSCRIPT_MODE": "immediate",
			"LINDA_WINE_BRIDGE_INFO": str(tmp_path / "doneonly-race.json"),
		},
	)
	res.assertClean()


def test_realSpeechManagerExternalCancelWhenBeenCanceledTrue(tmp_path: Path) -> None:
	code = (
		_REAL_SPEECH_PREAMBLE
		+ """
infoPath = Path(os.environ["LINDA_WINE_BRIDGE_INFO"])
srv = server.WineBridgeServer(infoPath=str(infoPath))
controller.initialize(srv)
try:
	sess = makeFakeSession()
	synth = synthDriverHandler.getSynth()
	speech.cancelSpeech()
	assert speech.getState().beenCanceled is True

	doneCancel = threading.Event()
	outCancel = []
	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>MustNotSpeak<mark name='x1'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 301,
		},
		lambda ok, r, _c, _m: outCancel.append((ok, r)) or doneCancel.set() or True,
	)
	speech.cancelSpeech()
	assert doneCancel.wait(timeout=2.0)
	assert outCancel == [(True, {"status": 0x4C7})]
	pump()
	assert sess.events == []
	assert speech._manager._indexesSpeaking == []
	assert [e for e in synth.events if e["kind"] == "speak"] == []
finally:
	controller.terminate()
	synthDriverHandler.setSynth(None)
"""
	)
	res = harness.runChild(
		tmp_path,
		code,
		env={
			"LINDA_TEST_HOOKS_DIR": str(harness.HERE),
			"LINDA_TRANSCRIPT_MODE": "immediate",
			"LINDA_WINE_BRIDGE_INFO": str(tmp_path / "been-canceled.json"),
		},
	)
	res.assertClean()


def test_realSpeechManagerSpeechModeBeepsAndStaleRunSpeakLifecycle(tmp_path: Path) -> None:
	code = (
		_REAL_SPEECH_PREAMBLE
		+ """
import tones

beeps = []
origBeep = tones.beep
tones.beep = lambda hz, length, *a, **kw: beeps.append((hz, length))

infoPath = Path(os.environ["LINDA_WINE_BRIDGE_INFO"])
srv = server.WineBridgeServer(infoPath=str(infoPath))
controller.initialize(srv)
try:
	sess = makeFakeSession()
	synth = synthDriverHandler.getSynth()

	# 1. SpeechMode.beeps emits beep on sync speakSsml
	speech.setSpeechMode(speech.SpeechMode.beeps)
	ok, res, _c, _m = callSyncSsml(
		srv,
		sess,
		{
			"ssml": "<speak>BeepSync<mark name='b1'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 401,
		},
	)
	assert ok is True and res == {"status": 0}
	assert len(beeps) == 1, f"Expected 1 beep in SpeechMode.beeps, got {beeps}"
	assert speech._manager._indexesSpeaking == []
	speech.setSpeechMode(speech.SpeechMode.talk)

	# 2. Stale queued runSpeak() across prepareStop()/terminate() + initialize() does not speak
	doneStale = threading.Event()
	outStale = []
	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>StaleSession<mark name='st1'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 402,
		},
		lambda ok, r, _c, _m: outStale.append((ok, r)) or doneStale.set() or True,
	)
	controller.terminate()
	assert doneStale.wait(timeout=2.0)
	assert outStale == [(True, {"status": 0x4C7})]

	controller.initialize(srv)
	pump()
	assert [e for e in synth.events if e["kind"] == "speak"] == []
	assert sess.events == []
	assert speech._manager._indexesSpeaking == []

	# Subsequent call after re-initialize succeeds
	ok2, res2, _c, _m = callSyncSsml(
		srv,
		sess,
		{
			"ssml": "<speak>FreshSession<mark name='fr1'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 403,
		},
	)
	assert ok2 is True and res2 == {"status": 0}
	assert sess.events == [("controller.ssmlMarkReached", {"callId": 403, "name": "fr1"})]
	assert speech._manager._indexesSpeaking == []
finally:
	tones.beep = origBeep
	controller.terminate()
	synthDriverHandler.setSynth(None)
"""
	)
	res = harness.runChild(
		tmp_path,
		code,
		env={
			"LINDA_TEST_HOOKS_DIR": str(harness.HERE),
			"LINDA_TRANSCRIPT_MODE": "immediate",
			"LINDA_WINE_BRIDGE_INFO": str(tmp_path / "beeps-lifecycle.json"),
		},
	)
	res.assertClean()


def test_realSpeechManagerPausedQueueAndReplacement(tmp_path: Path) -> None:
	code = (
		_REAL_SPEECH_PREAMBLE
		+ """
infoPath = Path(os.environ["LINDA_WINE_BRIDGE_INFO"])
srv = server.WineBridgeServer(infoPath=str(infoPath))
controller.initialize(srv)
try:
	sess = makeFakeSession()
	synth = synthDriverHandler.getSynth()

	def waitAndPump(doneEvs):
		deadline = time.monotonic() + 3.0
		while not all(ev.is_set() for ev in doneEvs) and time.monotonic() < deadline:
			pump()
			if synth.pendingNotifications:
				synth.advance(10)
			time.sleep(0.01)
		assert all(ev.is_set() for ev in doneEvs), "Timed out waiting for sync speakSsml"
		pump()

	# 1. pauseSpeech(True) -> controller.speakText ahead of sync controller.speakSsml
	sess.events.clear()
	synth.events.clear()
	speech.pauseSpeech(True)
	assert speech.getState().isPaused is True
	srv._requestHandlers["controller.speakText"](
		sess,
		"controller.speakText",
		{"text": "FirstControllerText"},
		lambda ok, r, _c, _m: True,
	)
	done1 = threading.Event()
	out1 = []
	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>SecondSsml<mark name='s1'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 501,
		},
		lambda ok, r, _c, _m: out1.append((ok, r)) or done1.set() or True,
	)
	waitAndPump([done1])
	assert out1 == [(True, {"status": 0})], out1
	assert sess.events == [("controller.ssmlMarkReached", {"callId": 501, "name": "s1"})]
	spoken1 = [str(e["data"]) for e in synth.events if e["kind"] == "speak"]
	assert any("FirstControllerText" in s or "First Controller Text" in s for s in spoken1), spoken1
	assert any("SecondSsml" in s or "Second Ssml" in s for s in spoken1), spoken1
	assert speech._manager._indexesSpeaking == []

	# 2. pauseSpeech(True) -> two sync controller.speakSsml (Q1, Q2) queued together
	sess.events.clear()
	synth.events.clear()
	speech.pauseSpeech(True)
	assert speech.getState().isPaused is True
	doneQ1 = threading.Event()
	doneQ2 = threading.Event()
	outQ1, outQ2 = [], []
	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>QueuedOne<mark name='q1'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 502,
		},
		lambda ok, r, _c, _m: outQ1.append((ok, r)) or doneQ1.set() or True,
	)
	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>QueuedTwo<mark name='q2'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 503,
		},
		lambda ok, r, _c, _m: outQ2.append((ok, r)) or doneQ2.set() or True,
	)
	waitAndPump([doneQ1, doneQ2])
	assert outQ1 == [(True, {"status": 0})], outQ1
	assert outQ2 == [(True, {"status": 0})], outQ2
	assert sess.events == [
		("controller.ssmlMarkReached", {"callId": 502, "name": "q1"}),
		("controller.ssmlMarkReached", {"callId": 503, "name": "q2"}),
	]
	assert speech._manager._indexesSpeaking == []

	# 3. pauseSpeech(True) -> NVDA speech.speakText queued ahead of sync controller.speakSsml
	sess.events.clear()
	synth.events.clear()
	speech.pauseSpeech(True)
	assert speech.getState().isPaused is True
	queueHandler.queueFunction(queueHandler.eventQueue, speech.speakText, "NvdaFocusWhilePaused")
	done3 = threading.Event()
	out3 = []
	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>AfterNvda<mark name='n1'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 504,
		},
		lambda ok, r, _c, _m: out3.append((ok, r)) or done3.set() or True,
	)
	waitAndPump([done3])
	assert out3 == [(True, {"status": 0})], out3
	assert sess.events == [("controller.ssmlMarkReached", {"callId": 504, "name": "n1"})]
	spoken3 = [str(e["data"]) for e in synth.events if e["kind"] == "speak"]
	assert any("Nvda" in s for s in spoken3), spoken3
	assert any("After" in s for s in spoken3), spoken3
	assert speech._manager._indexesSpeaking == []

	# 4. Already-paused speakSsml (P1, enteredSpeak=True) replaced by P2 -> P1 0x4C7, P2 0 + marks
	sess.events.clear()
	synth.events.clear()
	doneP1 = threading.Event()
	outP1 = []
	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>AlreadySpeaking<mark name='p1'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 505,
		},
		lambda ok, r, _c, _m: outP1.append((ok, r)) or doneP1.set() or True,
	)
	deadline = time.monotonic() + 2.0
	while not synth.pendingNotifications and time.monotonic() < deadline:
		pump()
		time.sleep(0.01)
	assert synth.pendingNotifications and not doneP1.is_set()

	speech.pauseSpeech(True)
	assert speech.getState().isPaused is True

	doneP2 = threading.Event()
	outP2 = []
	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>ReplacementSsml<mark name='p2'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 506,
		},
		lambda ok, r, _c, _m: outP2.append((ok, r)) or doneP2.set() or True,
	)
	waitAndPump([doneP1, doneP2])
	assert outP1 == [(True, {"status": 0x4C7})], outP1
	assert outP2 == [(True, {"status": 0})], outP2
	assert sess.events == [("controller.ssmlMarkReached", {"callId": 506, "name": "p2"})]
	assert speech._manager._indexesSpeaking == []

	# 5. pauseSpeech(True) -> queued sync speakSsml -> external speech.cancelSpeech() before runSpeak()
	sess.events.clear()
	synth.events.clear()
	speech.pauseSpeech(True)
	assert speech.getState().isPaused is True
	done5 = threading.Event()
	out5 = []
	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>ExternallyCanceled<mark name='x1'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 507,
		},
		lambda ok, r, _c, _m: out5.append((ok, r)) or done5.set() or True,
	)
	speech.cancelSpeech()
	assert done5.wait(timeout=2.0)
	assert out5 == [(True, {"status": 0x4C7})], out5
	pump()
	assert sess.events == []
	assert [e for e in synth.events if e["kind"] == "speak"] == []
	assert speech._manager._indexesSpeaking == []
finally:
	controller.terminate()
	synthDriverHandler.setSynth(None)
"""
	)
	res = harness.runChild(
		tmp_path,
		code,
		env={
			"LINDA_TEST_HOOKS_DIR": str(harness.HERE),
			"LINDA_TRANSCRIPT_MODE": "manual",
			"LINDA_WINE_BRIDGE_INFO": str(tmp_path / "paused-queue-replacement.json"),
		},
	)
	res.assertClean()


def test_realSpeechManagerWrappedCancelSpeechWhilePaused(tmp_path: Path) -> None:
	code = (
		_REAL_SPEECH_PREAMBLE
		+ """
import functools
from speech.extensions import pre_speechCanceled

infoPath = Path(os.environ["LINDA_WINE_BRIDGE_INFO"])
srv = server.WineBridgeServer(infoPath=str(infoPath))
controller.initialize(srv)
origSpeechCancel = speech.cancelSpeech
origModCancel = speech.speech.cancelSpeech

def wrapCancel(fn):
	@functools.wraps(fn)
	def inner():
		return fn()
	return inner

wrappedCancel = wrapCancel(wrapCancel(origModCancel))
speech.cancelSpeech = wrappedCancel
speech.speech.cancelSpeech = wrappedCancel
handler = None
try:
	sess = makeFakeSession()
	synth = synthDriverHandler.getSynth()

	def waitAndPump(doneEvs):
		deadline = time.monotonic() + 3.0
		while not all(ev.is_set() for ev in doneEvs) and time.monotonic() < deadline:
			pump()
			if synth.pendingNotifications:
				synth.advance(10)
			time.sleep(0.01)
		assert all(ev.is_set() for ev in doneEvs), "Timed out waiting for sync speakSsml"
		pump()

	# 1. Single sync speakSsml with @functools.wraps-decorated cancelSpeech while paused -> 0 + mark
	sess.events.clear()
	synth.events.clear()
	speech.pauseSpeech(True)
	assert speech.getState().isPaused is True
	done1 = threading.Event()
	out1 = []
	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>WrappedSingle<mark name='w1'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 601,
		},
		lambda ok, r, _c, _m: out1.append((ok, r)) or done1.set() or True,
	)
	waitAndPump([done1])
	assert out1 == [(True, {"status": 0})], out1
	assert sess.events == [("controller.ssmlMarkReached", {"callId": 601, "name": "w1"})]
	assert speech._manager._indexesSpeaking == []

	# 2. Queued sync speakSsml behind speech.speakText with wrapped cancelSpeech while paused -> 0 + mark
	sess.events.clear()
	synth.events.clear()
	speech.pauseSpeech(True)
	assert speech.getState().isPaused is True
	queueHandler.queueFunction(queueHandler.eventQueue, speech.speakText, "NvdaAheadWrapped")
	done2 = threading.Event()
	out2 = []
	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>WrappedQueued<mark name='w2'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 602,
		},
		lambda ok, r, _c, _m: out2.append((ok, r)) or done2.set() or True,
	)
	waitAndPump([done2])
	assert out2 == [(True, {"status": 0})], out2
	assert sess.events == [("controller.ssmlMarkReached", {"callId": 602, "name": "w2"})]
	spoken2 = [str(e["data"]) for e in synth.events if e["kind"] == "speak"]
	assert any("Nvda" in s for s in spoken2), spoken2
	assert any("Wrapped" in s for s in spoken2), spoken2
	assert speech._manager._indexesSpeaking == []

	# 3. pre_speechCanceled handler calling wrapped speech.cancelSpeech() while paused still cancels (0x4C7)
	sess.events.clear()
	synth.events.clear()
	fired = {"value": False}

	def onPreCancel():
		if not fired["value"]:
			fired["value"] = True
			speech.cancelSpeech()

	handler = onPreCancel
	pre_speechCanceled.register(handler)
	speech.pauseSpeech(True)
	assert speech.getState().isPaused is True
	done3 = threading.Event()
	out3 = []
	srv._requestHandlers["controller.speakSsml"](
		sess,
		"controller.speakSsml",
		{
			"ssml": "<speak>PreCancelWrapped<mark name='w3'/></speak>",
			"symbolLevel": -1,
			"priority": 0,
			"asynchronous": False,
			"callId": 603,
		},
		lambda ok, r, _c, _m: out3.append((ok, r)) or done3.set() or True,
	)
	waitAndPump([done3])
	assert fired["value"] is True
	assert out3 == [(True, {"status": 0x4C7})], out3
	assert sess.events == []
	assert speech._manager._indexesSpeaking == []
finally:
	if handler is not None:
		pre_speechCanceled.unregister(handler)
	speech.cancelSpeech = origSpeechCancel
	speech.speech.cancelSpeech = origModCancel
	controller.terminate()
	synthDriverHandler.setSynth(None)
"""
	)
	res = harness.runChild(
		tmp_path,
		code,
		env={
			"LINDA_TEST_HOOKS_DIR": str(harness.HERE),
			"LINDA_TRANSCRIPT_MODE": "manual",
			"LINDA_WINE_BRIDGE_INFO": str(tmp_path / "wrapped-cancel-paused.json"),
		},
	)
	res.assertClean()
