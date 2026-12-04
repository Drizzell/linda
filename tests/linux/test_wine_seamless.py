"""End-to-end and unit tests for M5 seamless Wine/Proton UX inside tests/linux/rig.

Runs on both X11 (marco) and Wayland (sway with keydStandIn) without manual
LINDA_WINE_BRIDGE_INFO wiring in zero-setup tests, verifying:
- PE asset resolution (paths.py) and discovery gating
- Automatic fresh-prefix activation (64-bit & 32-bit UIA/MSAA, Browse Mode, Controller Client)
- Single-step setup (linda --setup-wine, --unsetup-wine, SERVICE_AUTO_START, system32/syswow64 shims)
- Custom WINELOADER & pressure-vessel container simulation (--wine-exec & ProgramData fallback)
- Spaces + Unicode prefix, stale /tmp/.wine-<uid>/server-* + zombie resilience, dual prefixes,
  pure win32 prefix handling, CLI --help / manpage parity, and clean shutdown.

	LINDA_RIG_WM=marco nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_wine_seamless.py
	LINDA_RIG_COMPOSITOR=sway nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_wine_seamless.py
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import desktopSession
import harness
import pytest
import webSession
from desktopSession import DesktopSession

SESSION_CONFIG = harness.HERE / "fixtures" / "sessionConfig" / "nvda.ini"
STARTUP_BOUND = 60.0
WINE_ENV_DEFAULTS = {
	"WINEDLLOVERRIDES": "mscoree,mshtml=",
	"WINEDEBUG": "-all",
}
TIMED_SPEECH = {"LINDA_TRANSCRIPT_MODE": "timed", "LINDA_TRANSCRIPT_MS_PER_CHAR": "8"}

INSPECT_PLUGIN = '''\
"""Test globalPlugin recording braille cells and exposing WineBridgeServer session count."""

import json
import os
import threading
import time
from pathlib import Path

import braille
import braille.extensions
import globalPluginHandler
from braille.display import DisplayDimensions
from linuxPlatform.wine import server as wineServer


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	def __init__(self) -> None:
		super().__init__()
		self._braillePath = Path(p) if (p := os.environ.get("LINDA_BRAILLE_FILE")) else None
		self._statusPath = Path(p) if (p := os.environ.get("LINDA_SEAMLESS_STATUS")) else None
		self._lock = threading.Lock()
		self._stop = threading.Event()
		if self._braillePath is not None:
			self._braillePath.parent.mkdir(parents=True, exist_ok=True)
			braille.extensions.filter_displayDimensions.register(self._filterDisplayDimensions)
			braille.extensions.pre_writeCells.register(self._onPreWriteCells)
		if self._statusPath is not None:
			self._statusPath.parent.mkdir(parents=True, exist_ok=True)
			threading.Thread(target=self._writeLoop, name="seamlessStatus", daemon=True).start()

	def _filterDisplayDimensions(self, dimensions: DisplayDimensions) -> DisplayDimensions:
		if dimensions.displaySize > 0:
			return dimensions
		return DisplayDimensions(numRows=1, numCols=80)

	def _onPreWriteCells(self, cells: list[int], rawText: str, currentCellCount: int) -> None:
		if self._braillePath is None:
			return
		with self._lock:
			with open(self._braillePath, "a", encoding="utf-8") as f:
				f.write(json.dumps({"rawText": rawText}) + "\\n")

	def _writeLoop(self) -> None:
		while not self._stop.is_set():
			sessions = [
				{
					"sessionId": s.sessionId,
					"prefixId": s.prefixId,
					"arch": s.arch,
					"exeName": s.exeName,
					"winePid": s.winePid,
				}
				for s in wineServer.getSessions()
				if not s.isClosed()
			]
			tmp = self._statusPath.with_suffix(".tmp")
			try:
				tmp.write_text(json.dumps({"sessions": sessions}), encoding="utf-8")
				os.replace(tmp, self._statusPath)
			except OSError:
				pass
			self._stop.wait(0.2)

	def terminate(self) -> None:
		self._stop.set()
		if self._braillePath is not None:
			braille.extensions.filter_displayDimensions.unregister(self._filterDisplayDimensions)
			braille.extensions.pre_writeCells.unregister(self._onPreWriteCells)
		super().terminate()
'''

WIN32_UI_C = r"""
#define UNICODE
#define _UNICODE
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdio.h>

#define ID_BTN_APPLY 101
#define ID_CHK_OPT 102

static HWND g_btn = NULL;
static HWND g_chk = NULL;

static LRESULT CALLBACK wnd_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	switch (msg) {
	case WM_CREATE: {
		HINSTANCE inst = ((CREATESTRUCTW *)lp)->hInstance;
		g_btn = CreateWindowW(
			L"BUTTON", L"Apply Action",
			WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_DEFPUSHBUTTON,
			20, 20, 140, 30, hwnd, (HMENU)ID_BTN_APPLY, inst, NULL
		);
		g_chk = CreateWindowW(
			L"BUTTON", L"Enable Option",
			WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_AUTOCHECKBOX,
			20, 60, 160, 28, hwnd, (HMENU)ID_CHK_OPT, inst, NULL
		);
		return 0;
	}
	case WM_SETFOCUS:
		if (g_btn) SetFocus(g_btn);
		return 0;
	case WM_CLOSE:
		DestroyWindow(hwnd);
		return 0;
	case WM_DESTROY:
		PostQuitMessage(0);
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE prev, LPWSTR cmd, int show) {
	(void)prev;
	(void)cmd;
	WNDCLASSW wc = {0};
	wc.lpfnWndProc = wnd_proc;
	wc.hInstance = hInst;
	wc.lpszClassName = L"LindaSeamlessWin32Class";
	wc.hbrBackground = (HBRUSH)(COLOR_WINDOW + 1);
	if (!RegisterClassW(&wc)) return 1;

	HWND hwnd = CreateWindowExW(
		0, wc.lpszClassName, L"Seamless Win32 Demo",
		WS_OVERLAPPEDWINDOW | WS_VISIBLE,
		100, 100, 320, 200, NULL, NULL, hInst, NULL
	);
	if (!hwnd) return 2;
	ShowWindow(hwnd, show ? show : SW_SHOW);
	UpdateWindow(hwnd);
	SetForegroundWindow(hwnd);
	if (g_btn) SetFocus(g_btn);

	MSG msg;
	while (GetMessageW(&msg, NULL, 0, 0) > 0) {
		if (!IsDialogMessageW(hwnd, &msg)) {
			TranslateMessage(&msg);
			DispatchMessageW(&msg);
		}
	}
	return 0;
}
"""

BROWSE_UIA_MINIMAL_CPP = r"""
#define UNICODE
#define _UNICODE
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <uiautomation.h>
#include <cstdlib>
#include <cstring>

#ifndef UIA_HeadingLevelPropertyId
#define UIA_HeadingLevelPropertyId 30173
#endif

static HWND g_hwnd = NULL;

enum class Kind { Doc, H1, H2, Link };

struct Node : public IRawElementProviderSimple, public IRawElementProviderFragment, public IRawElementProviderFragmentRoot {
	LONG refs = 1;
	int id;
	Kind kind;
	wchar_t name[128];
	int heading_level = 0;
	Node *parent = nullptr;
	Node *children[4] = {};
	int nchildren = 0;
	int sibling_idx = 0;

	Node(int nid, Kind k, const wchar_t *nm, int hl = 0) : id(nid), kind(k), heading_level(hl) {
		wcsncpy(name, nm, 127);
		name[127] = L'\0';
	}
	void add(Node *c) {
		c->parent = this;
		c->sibling_idx = nchildren;
		children[nchildren++] = c;
	}
	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) return E_POINTER;
		*ppv = nullptr;
		if (riid == IID_IUnknown || riid == IID_IRawElementProviderSimple) {
			*ppv = static_cast<IRawElementProviderSimple *>(this);
		} else if (riid == IID_IRawElementProviderFragment) {
			*ppv = static_cast<IRawElementProviderFragment *>(this);
		} else if (riid == IID_IRawElementProviderFragmentRoot && kind == Kind::Doc) {
			*ppv = static_cast<IRawElementProviderFragmentRoot *>(this);
		} else {
			return E_NOINTERFACE;
		}
		AddRef();
		return S_OK;
	}
	ULONG STDMETHODCALLTYPE AddRef() override { return static_cast<ULONG>(InterlockedIncrement(&refs)); }
	ULONG STDMETHODCALLTYPE Release() override {
		ULONG r = static_cast<ULONG>(InterlockedDecrement(&refs));
		if (r == 0) delete this;
		return r;
	}
	HRESULT STDMETHODCALLTYPE get_ProviderOptions(ProviderOptions *pRet) override {
		if (!pRet) return E_POINTER;
		*pRet = ProviderOptions_ServerSideProvider;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetPatternProvider(PATTERNID, IUnknown **ppRet) override {
		if (!ppRet) return E_POINTER;
		*ppRet = nullptr;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetPropertyValue(PROPERTYID pid, VARIANT *pRet) override {
		if (!pRet) return E_POINTER;
		VariantInit(pRet);
		if (pid == UIA_NamePropertyId) {
			pRet->vt = VT_BSTR;
			pRet->bstrVal = SysAllocString(name);
			return S_OK;
		}
		if (pid == UIA_ControlTypePropertyId) {
			pRet->vt = VT_I4;
			if (kind == Kind::Doc) pRet->lVal = UIA_DocumentControlTypeId;
			else if (kind == Kind::Link) pRet->lVal = UIA_HyperlinkControlTypeId;
			else pRet->lVal = UIA_TextControlTypeId;
			return S_OK;
		}
		if (pid == UIA_HeadingLevelPropertyId && heading_level > 0) {
			pRet->vt = VT_I4;
			pRet->lVal = 80050 + heading_level;
			return S_OK;
		}
		if (pid == UIA_IsContentElementPropertyId || pid == UIA_IsControlElementPropertyId) {
			pRet->vt = VT_BOOL;
			pRet->boolVal = VARIANT_TRUE;
			return S_OK;
		}
		if (pid == UIA_HasKeyboardFocusPropertyId || pid == UIA_IsKeyboardFocusablePropertyId) {
			pRet->vt = VT_BOOL;
			pRet->boolVal = (kind == Kind::Doc || kind == Kind::Link) ? VARIANT_TRUE : VARIANT_FALSE;
			return S_OK;
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_HostRawElementProvider(IRawElementProviderSimple **pRet) override {
		if (!pRet) return E_POINTER;
		*pRet = nullptr;
		if (kind == Kind::Doc && g_hwnd) {
			return UiaHostProviderFromHwnd(g_hwnd, pRet);
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE Navigate(NavigateDirection dir, IRawElementProviderFragment **pRet) override {
		if (!pRet) return E_POINTER;
		*pRet = nullptr;
		Node *target = nullptr;
		if (dir == NavigateDirection_Parent) target = parent;
		else if (dir == NavigateDirection_FirstChild && nchildren > 0) target = children[0];
		else if (dir == NavigateDirection_LastChild && nchildren > 0) target = children[nchildren - 1];
		else if (dir == NavigateDirection_NextSibling && parent && sibling_idx + 1 < parent->nchildren)
			target = parent->children[sibling_idx + 1];
		else if (dir == NavigateDirection_PreviousSibling && parent && sibling_idx > 0)
			target = parent->children[sibling_idx - 1];
		if (target) {
			*pRet = static_cast<IRawElementProviderFragment *>(target);
			target->AddRef();
		}
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetRuntimeId(SAFEARRAY **pRet) override {
		if (!pRet) return E_POINTER;
		*pRet = nullptr;
		if (kind == Kind::Doc) return S_OK;
		SAFEARRAY *sa = SafeArrayCreateVector(VT_I4, 0, 2);
		LONG idx = 0; int v0 = UiaAppendRuntimeId; SafeArrayPutElement(sa, &idx, &v0);
		idx = 1; SafeArrayPutElement(sa, &idx, &id);
		*pRet = sa;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_BoundingRectangle(UiaRect *pRet) override {
		if (!pRet) return E_POINTER;
		pRet->left = 20; pRet->top = 20 + id * 30; pRet->width = 300; pRet->height = 24;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetEmbeddedFragmentRoots(SAFEARRAY **pRet) override {
		if (!pRet) return E_POINTER;
		*pRet = nullptr;
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE SetFocus() override { return S_OK; }
	HRESULT STDMETHODCALLTYPE get_FragmentRoot(IRawElementProviderFragmentRoot **pRet) override {
		if (!pRet) return E_POINTER;
		Node *cur = this;
		while (cur->parent) cur = cur->parent;
		*pRet = static_cast<IRawElementProviderFragmentRoot *>(cur);
		cur->AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE ElementProviderFromPoint(double, double, IRawElementProviderFragment **pRet) override {
		if (!pRet) return E_POINTER;
		*pRet = static_cast<IRawElementProviderFragment *>(this);
		AddRef();
		return S_OK;
	}
	HRESULT STDMETHODCALLTYPE GetFocus(IRawElementProviderFragment **pRet) override {
		if (!pRet) return E_POINTER;
		*pRet = static_cast<IRawElementProviderFragment *>(this);
		AddRef();
		return S_OK;
	}
};

static Node *g_root = nullptr;

static LRESULT CALLBACK wnd_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_GETOBJECT && (DWORD)lp == (DWORD)UiaRootObjectId && g_root) {
		return UiaReturnRawElementProvider(hwnd, wp, lp, static_cast<IRawElementProviderSimple *>(g_root));
	}
	if (msg == WM_CLOSE) {
		DestroyWindow(hwnd);
		return 0;
	}
	if (msg == WM_DESTROY) {
		PostQuitMessage(0);
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

int WINAPI wWinMain(HINSTANCE hInst, HINSTANCE, LPWSTR, int show) {
	CoInitializeEx(NULL, COINIT_APARTMENTTHREADED);
	g_root = new Node(1, Kind::Doc, L"Seamless Browse Document");
	g_root->add(new Node(2, Kind::H1, L"Welcome Heading", 1));
	g_root->add(new Node(3, Kind::H2, L"Details Section", 2));
	g_root->add(new Node(4, Kind::Link, L"Open Manual"));

	WNDCLASSW wc = {0};
	wc.lpfnWndProc = wnd_proc;
	wc.hInstance = hInst;
	wc.lpszClassName = L"LindaSeamlessBrowseClass";
	wc.hbrBackground = (HBRUSH)(COLOR_WINDOW + 1);
	if (!RegisterClassW(&wc)) return 1;

	g_hwnd = CreateWindowExW(
		0, wc.lpszClassName, L"Seamless Browse Demo",
		WS_OVERLAPPEDWINDOW | WS_VISIBLE,
		120, 120, 420, 280, NULL, NULL, hInst, NULL
	);
	if (!g_hwnd) return 2;
	ShowWindow(g_hwnd, show ? show : SW_SHOW);
	UpdateWindow(g_hwnd);
	SetForegroundWindow(g_hwnd);
	SetFocus(g_hwnd);
	UiaRaiseAutomationEvent(static_cast<IRawElementProviderSimple *>(g_root), UIA_AutomationFocusChangedEventId);

	MSG msg;
	while (GetMessageW(&msg, NULL, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}
	CoUninitialize();
	return 0;
}
"""

CTLR_PROBE_C = r"""
#define UNICODE
#define _UNICODE
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdio.h>
#include <wchar.h>

typedef unsigned long(__stdcall *fn_testIfRunning_t)(void);
typedef unsigned long(__stdcall *fn_speakText_t)(const wchar_t *);
typedef unsigned long(__stdcall *fn_brailleMessage_t)(const wchar_t *);

int wmain(int argc, wchar_t **argv) {
	if (argc < 4) return 10;
	const wchar_t *dll_name = argv[1];
	const wchar_t *speak_text = argv[2];
	const wchar_t *braille_text = argv[3];
	const wchar_t *out_file = argc >= 5 ? argv[4] : NULL;

	HMODULE mod = NULL;
	fn_testIfRunning_t p_test = NULL;
	fn_speakText_t p_speak = NULL;
	fn_brailleMessage_t p_braille = NULL;

	for (int attempt = 0; attempt < 140; ++attempt) {
		mod = LoadLibraryW(dll_name);
		if (mod) {
			p_test = (fn_testIfRunning_t)(void *)GetProcAddress(mod, "nvdaController_testIfRunning");
			p_speak = (fn_speakText_t)(void *)GetProcAddress(mod, "nvdaController_speakText");
			p_braille = (fn_brailleMessage_t)(void *)GetProcAddress(mod, "nvdaController_brailleMessage");
			if (p_test && p_test() == 0) {
				break;
			}
			FreeLibrary(mod);
			mod = NULL;
		}
		Sleep(250);
	}
	if (!mod || !p_test || !p_speak || !p_braille) {
		if (out_file) {
			FILE *f = _wfopen(out_file, L"w");
			if (f) { fprintf(f, "LOAD_OR_OFFLINE_ERR err=%lu\n", (unsigned long)GetLastError()); fclose(f); }
		}
		return 11;
	}
	unsigned long rc_run = p_test();
	unsigned long rc_spk = p_speak(speak_text);
	unsigned long rc_brl = p_braille(braille_text);
	if (out_file) {
		FILE *f = _wfopen(out_file, L"w");
		if (f) {
			fprintf(f, "run=%lu speak=%lu braille=%lu\n", rc_run, rc_spk, rc_brl);
			fclose(f);
		}
	}
	FreeLibrary(mod);
	return (rc_run == 0 && rc_spk == 0 && rc_brl == 0) ? 0 : 12;
}
"""


SENTINEL_PROBE_C = r"""
#define UNICODE
#define _UNICODE
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdio.h>

int wmain(int argc, wchar_t **argv) {
	const wchar_t *out_file = argc >= 2 ? argv[1] : NULL;
	HWND hwnd = FindWindowW(L"wxWindowClassNR", L"NVDA");
	BOOL sr = FALSE;
	BOOL sr_ok = SystemParametersInfoW(SPI_GETSCREENREADER, 0, &sr, 0);
	int found = (hwnd != NULL) ? 1 : 0;
	int sr_val = (sr_ok && sr) ? 1 : 0;
	if (out_file) {
		FILE *f = _wfopen(out_file, L"w");
		if (f) {
			fprintf(f, "hwnd=%d sr=%d\n", found, sr_val);
			fclose(f);
		}
	} else {
		printf("hwnd=%d sr=%d\n", found, sr_val);
	}
	return 0;
}
"""


@dataclass(frozen=True)
class SeamlessApps:
	win32_64: Path
	win32_32: Path
	browse_64: Path
	browse_32: Path
	ctlr_64: Path
	ctlr_32: Path
	sentinel_64: Path
	sentinel_32: Path
	bundled_64_dir: Path
	bundled_32_dir: Path


def _ensureSourceOnPath() -> None:
	src = str(harness.SOURCE)
	if src not in sys.path:
		sys.path.insert(0, src)
	from linuxPlatform import bootstrap

	bootstrap.install()


def _wineBinDir() -> Path:
	_ensureSourceOnPath()
	from linuxPlatform.wine import paths

	assets = paths.resolveWineAssets()
	if assets is not None:
		return assets.binDir
	raise AssertionError("Wine PE assets not built; run 'make -C wine all' or set LINDA_WINE_DIR")


def _compilePe(compiler: str, srcPath: Path, outPath: Path, flags: list[str]) -> None:
	res = subprocess.run(
		[compiler, str(srcPath), "-o", str(outPath), *flags],
		capture_output=True,
		text=True,
		timeout=60.0,
		check=False,
	)
	assert res.returncode == 0, f"compile failed for {outPath.name}:\n{res.stderr}"


@pytest.fixture(scope="module")
def seamlessApps(tmp_path_factory: pytest.TempPathFactory) -> SeamlessApps:
	buildRoot = tmp_path_factory.mktemp("seamless_apps")
	wineBin = _wineBinDir()
	wineRoot = wineBin.parent

	win32C = buildRoot / "win32_ui.c"
	win32C.write_text(WIN32_UI_C, encoding="utf-8")
	browseCpp = buildRoot / "browse_uia.cpp"
	browseCpp.write_text(BROWSE_UIA_MINIMAL_CPP, encoding="utf-8")
	ctlrC = buildRoot / "ctlr_probe.c"
	ctlrC.write_text(CTLR_PROBE_C, encoding="utf-8")
	sentinelC = buildRoot / "sentinel_probe.c"
	sentinelC.write_text(SENTINEL_PROBE_C, encoding="utf-8")

	mcfg64Lib = os.environ.get("LINDA_MINGW64_MCFGTHREAD_LIB", "")
	mcfg32Lib = os.environ.get("LINDA_MINGW32_MCFGTHREAD_LIB", "")
	mcfg64Inc = os.environ.get("LINDA_MINGW64_MCFGTHREAD_INC", "")
	mcfg32Inc = os.environ.get("LINDA_MINGW32_MCFGTHREAD_INC", "")
	ld64 = ["-static", "-static-libgcc", *([f"-L{mcfg64Lib}"] if mcfg64Lib else [])]
	ld32 = ["-static", "-static-libgcc", *([f"-L{mcfg32Lib}"] if mcfg32Lib else [])]
	cxx64 = [
		"-m64",
		"-std=c++17",
		"-municode",
		"-fno-exceptions",
		"-fno-rtti",
		*([f"-isystem{mcfg64Inc}"] if mcfg64Inc else []),
		"-static-libstdc++",
		*ld64,
		"-luser32",
		"-lole32",
		"-loleaut32",
		"-luiautomationcore",
		"-luuid",
	]
	cxx32 = [
		"-m32",
		"-std=c++17",
		"-municode",
		"-fno-exceptions",
		"-fno-rtti",
		*([f"-isystem{mcfg32Inc}"] if mcfg32Inc else []),
		"-static-libstdc++",
		*ld32,
		"-luser32",
		"-lole32",
		"-loleaut32",
		"-luiautomationcore",
		"-luuid",
	]

	win32_64 = buildRoot / "win32_ui_64.exe"
	win32_32 = buildRoot / "win32_ui_32.exe"
	_compilePe(
		"x86_64-w64-mingw32-gcc", win32C, win32_64, ["-m64", "-municode", *ld64, "-luser32", "-lgdi32"]
	)
	_compilePe("i686-w64-mingw32-gcc", win32C, win32_32, ["-m32", "-municode", *ld32, "-luser32", "-lgdi32"])

	browse_64 = buildRoot / "browse_uia_64.exe"
	browse_32 = buildRoot / "browse_uia_32.exe"
	_compilePe("x86_64-w64-mingw32-g++", browseCpp, browse_64, cxx64)
	_compilePe("i686-w64-mingw32-g++", browseCpp, browse_32, cxx32)

	ctlr_64 = buildRoot / "ctlr_probe_64.exe"
	ctlr_32 = buildRoot / "ctlr_probe_32.exe"
	_compilePe("x86_64-w64-mingw32-gcc", ctlrC, ctlr_64, ["-m64", "-municode", *ld64])
	_compilePe("i686-w64-mingw32-gcc", ctlrC, ctlr_32, ["-m32", "-municode", *ld32])

	sentinel_64 = buildRoot / "sentinel_probe_64.exe"
	sentinel_32 = buildRoot / "sentinel_probe_32.exe"
	_compilePe("x86_64-w64-mingw32-gcc", sentinelC, sentinel_64, ["-m64", "-municode", *ld64, "-luser32"])
	_compilePe("i686-w64-mingw32-gcc", sentinelC, sentinel_32, ["-m32", "-municode", *ld32, "-luser32"])

	# Build app-bundled directories simulating apps that ship their own nvdaControllerClient{64,32}.dll
	# without modifying the Wine prefix.
	bundled64Dir = buildRoot / "bundled64"
	bundled32Dir = buildRoot / "bundled32"
	bundled64Dir.mkdir()
	bundled32Dir.mkdir()
	shutil.copy2(ctlr_64, bundled64Dir / ctlr_64.name)
	shutil.copy2(wineBin / "nvdaControllerClient64.dll", bundled64Dir / "nvdaControllerClient64.dll")
	shutil.copy2(ctlr_32, bundled32Dir / ctlr_32.name)
	shutil.copy2(wineBin / "nvdaControllerClient32.dll", bundled32Dir / "nvdaControllerClient32.dll")
	assert (wineRoot / "bin64" / "nvdaControllerClient.dll").is_file()
	assert (wineRoot / "bin32" / "nvdaControllerClient.dll").is_file()

	return SeamlessApps(
		win32_64=win32_64,
		win32_32=win32_32,
		browse_64=browse_64,
		browse_32=browse_32,
		ctlr_64=ctlr_64,
		ctlr_32=ctlr_32,
		sentinel_64=sentinel_64,
		sentinel_32=sentinel_32,
		bundled_64_dir=bundled64Dir,
		bundled_32_dir=bundled32Dir,
	)


@contextlib.contextmanager
def _desktopSession(directory: Path) -> Iterator[DesktopSession]:
	if desktopSession.compositor() is None:
		with DesktopSession(directory / "desktop") as desktop:
			yield desktop
		return
	import keydStandIn

	sockDir = Path(tempfile.mkdtemp(prefix="keyd", dir="/tmp"))
	try:
		sink = keydStandIn.compositorSink()
		with (
			keydStandIn.StandIn(sockDir / "socket", sink=sink) as keyboard,
			DesktopSession(directory / "desktop", standIn=keyboard) as desktop,
		):
			yield desktop
	finally:
		shutil.rmtree(sockDir, ignore_errors=True)


def _prepareHooksDir(hooks: Path) -> Path:
	(hooks / "globalPlugins").mkdir(parents=True, exist_ok=True)
	(hooks / "globalPlugins" / "inspect.py").write_text(INSPECT_PLUGIN, encoding="utf-8")
	shutil.copytree(harness.HERE / "synthDrivers", hooks / "synthDrivers", dirs_exist_ok=True)
	return hooks


def _wineWindowTitles() -> list[str]:
	if desktopSession.compositor() == "sway":
		try:
			res = subprocess.run(
				["swaymsg", "-t", "get_tree"],
				capture_output=True,
				text=True,
				timeout=5.0,
				check=False,
			)
			tree = json.loads(res.stdout)
			return [str(w.get("name", "")) for w in desktopSession._swayWindows(tree) if w.get("name")]
		except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
			return []
	res = subprocess.run(["wmctrl", "-l"], capture_output=True, text=True, timeout=5.0, check=False)
	titles: list[str] = []
	for line in res.stdout.splitlines():
		parts = line.split(None, 3)
		if len(parts) == 4:
			titles.append(parts[3])
	return titles


def _activateWineWindow(title: str, timeout: float = 20.0) -> None:
	deadline = time.monotonic() + timeout
	while time.monotonic() < deadline:
		titles = _wineWindowTitles()
		if title in titles:
			if desktopSession.compositor() == "sway":
				desktopSession._swayFocus(title)
			else:
				subprocess.run(["wmctrl", "-F", "-a", title], check=False, capture_output=True)
			return
		time.sleep(0.15)
	raise AssertionError(
		f"Wine window {title!r} did not appear within {timeout}s; seen={_wineWindowTitles()}"
	)


def _waitForSpoken(desktop: DesktopSession, substring: str, *, since: int, timeout: float = 20.0) -> None:
	deadline = time.monotonic() + timeout
	while time.monotonic() < deadline:
		spoken = desktop.spokenSince(since)
		if any(substring in line for line in spoken):
			return
		time.sleep(0.1)
	raise AssertionError(
		f"NVDA did not speak {substring!r} within {timeout}s; spoke: {desktop.spokenSince(since)}"
	)


def _waitForBraille(path: Path, substring: str, *, timeout: float = 15.0) -> None:
	deadline = time.monotonic() + timeout
	while time.monotonic() < deadline:
		if path.is_file():
			lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
			for line in lines:
				if substring in line:
					return
		time.sleep(0.1)
	raise AssertionError(f"Braille output {substring!r} not recorded in {path} within {timeout}s")


def _waitForBridgeSession(
	statusPath: Path,
	*,
	minCount: int = 1,
	timeout: float = 25.0,
	exeName: str | None = None,
) -> list[dict]:
	deadline = time.monotonic() + timeout
	while time.monotonic() < deadline:
		if statusPath.is_file():
			try:
				data = json.loads(statusPath.read_text(encoding="utf-8"))
				sessions = data.get("sessions", [])
				matched = (
					[s for s in sessions if s.get("exeName", "").lower() == exeName.lower()]
					if exeName is not None
					else sessions
				)
				if len(matched) >= minCount:
					return sessions
			except (OSError, json.JSONDecodeError):
				pass
		time.sleep(0.1)
	raise AssertionError(f"Timed out waiting for >= {minCount} Wine bridge session(s) in {statusPath}")


def _killWineserver(prefix: Path, env: dict[str, str] | None = None) -> None:
	merged = {**os.environ, **WINE_ENV_DEFAULTS, **(env or {}), "WINEPREFIX": str(prefix)}
	try:
		subprocess.run(
			["wineserver", "-k"],
			env=merged,
			stdin=subprocess.DEVNULL,
			stdout=subprocess.DEVNULL,
			stderr=subprocess.DEVNULL,
			timeout=10.0,
			check=False,
		)
	except (OSError, subprocess.SubprocessError):
		pass


def _stopProc(proc: subprocess.Popen | None) -> None:
	if proc is None:
		return
	if proc.poll() is None:
		proc.terminate()
		try:
			proc.wait(timeout=3.0)
		except subprocess.TimeoutExpired:
			proc.kill()
			proc.wait(timeout=3.0)


def _runCli(
	args: list[str], *, env: dict[str, str] | None = None, timeout: float = 90.0
) -> subprocess.CompletedProcess[str]:
	runEnv = {**os.environ, **(env or {})}
	return subprocess.run(
		[sys.executable, "-I", "-B", str(harness.LAUNCHER), *args],
		env=runEnv,
		stdin=subprocess.DEVNULL,
		capture_output=True,
		text=True,
		timeout=timeout,
		check=False,
	)


# ---------------------------------------------------------------------------
# Unit Tests: paths.py & discovery gate & CLI/manpage parity
# ---------------------------------------------------------------------------
def test_resolveWineAssetsPrecedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	_ensureSourceOnPath()
	from linuxPlatform.wine import paths

	realBin = _wineBinDir()
	realRoot = realBin.parent

	# Create a fake DESTDIR sibling tree to verify LINDA_VBUF_LIB fallback
	fakeLibDir = tmp_path / "dest" / "usr" / "lib" / "linda"
	fakeWine = fakeLibDir / "wine"
	shutil.copytree(realRoot, fakeWine)
	fakeVbuf = fakeLibDir / "libnvdaVbuf.so"
	fakeVbuf.write_bytes(b"\x7fELF")

	# 1. Explicit "" disables asset resolution
	monkeypatch.setenv("LINDA_WINE_DIR", "")
	monkeypatch.delenv("LINDA_WINE_BIN_DIR", raising=False)
	monkeypatch.delenv("LINDA_WINE_BRIDGE_DIR", raising=False)
	assert paths.resolveWineAssets() is None

	monkeypatch.delenv("LINDA_WINE_DIR", raising=False)
	monkeypatch.setenv("LINDA_WINE_BIN_DIR", "")
	assert paths.resolveWineAssets() is None

	# 2. LINDA_WINE_BIN_DIR pointing directly to bin/ resolves sibling bin64/bin32
	monkeypatch.setenv("LINDA_WINE_BIN_DIR", str(fakeWine / "bin"))
	resolved = paths.resolveWineAssets()
	assert resolved is not None
	assert resolved.rootDir == fakeWine
	assert resolved.binDir == fakeWine / "bin"
	assert resolved.unsuffixedControllerDll64 == fakeWine / "bin64" / "nvdaControllerClient.dll"
	assert resolved.unsuffixedControllerDll32 == fakeWine / "bin32" / "nvdaControllerClient.dll"

	# 3. Sibling 'wine' next to LINDA_VBUF_LIB (DESTDIR-safe)
	monkeypatch.delenv("LINDA_WINE_BIN_DIR", raising=False)
	monkeypatch.delenv("LINDA_WINE_DIR", raising=False)
	monkeypatch.setenv("LINDA_VBUF_LIB", str(fakeVbuf))
	resolved = paths.resolveWineAssets()
	assert resolved is not None
	assert resolved.rootDir == fakeWine


def test_discoveryActivationGate(monkeypatch: pytest.MonkeyPatch) -> None:
	_ensureSourceOnPath()
	from linuxPlatform.wine import discovery

	for var in (
		"LINDA_WINE_BRIDGE",
		"LINDA_WINE_DISABLE_DISCOVERY",
		"LINDA_WINE_BRIDGE_INFO",
		"LINDA_WINE_FORCE_DISCOVERY",
	):
		monkeypatch.delenv(var, raising=False)
	assert discovery.shouldEnableDiscovery() is True

	monkeypatch.setenv("LINDA_WINE_BRIDGE", "off")
	assert discovery.shouldEnableDiscovery() is False
	monkeypatch.delenv("LINDA_WINE_BRIDGE", raising=False)

	monkeypatch.setenv("LINDA_WINE_DISABLE_DISCOVERY", "1")
	assert discovery.shouldEnableDiscovery() is False
	monkeypatch.delenv("LINDA_WINE_DISABLE_DISCOVERY", raising=False)

	monkeypatch.setenv("LINDA_WINE_BRIDGE_INFO", "/tmp/test-bridge.json")
	assert discovery.shouldEnableDiscovery() is False

	monkeypatch.setenv("LINDA_WINE_FORCE_DISCOVERY", "1")
	assert discovery.shouldEnableDiscovery() is True


def test_cliHelpAndManpageParity() -> None:
	res = _runCli(["--help"], timeout=30.0)
	assert res.returncode == 0, res.stderr
	helpText = res.stdout + res.stderr
	for flag in ("--setup-wine", "--unsetup-wine", "--wine-prefix", "--wine-loader", "--wine-exec"):
		assert flag in helpText, f"{flag} missing from --help"

	manual = (harness.ROOT / "linux" / "linda.1").read_text(encoding="utf-8").replace("\\-", "-")
	options = set(re.findall(r"(?<![\w-])--[a-z][a-z-]+", helpText))
	missing = sorted(opt for opt in options - {"--loglevel"} if opt not in manual)
	assert not missing, f"Options missing from linux/linda.1: {missing}"


def test_setupWineHeadlessAndDoesNotKillRunningLinda(tmp_path: Path) -> None:
	d = tmp_path / "headless"
	d.mkdir()
	prefix = tmp_path / "headless-pfx"
	with _desktopSession(d) as desktop:
		nvda = desktop.startNVDA(SESSION_CONFIG)
		try:
			# Run --setup-wine headless (DISPLAY and WAYLAND_DISPLAY unset) while Linda is running
			headlessEnv = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
			headlessEnv.update(WINE_ENV_DEFAULTS)
			res = subprocess.run(
				[sys.executable, "-I", "-B", str(harness.LAUNCHER), "--setup-wine", str(prefix)],
				env=headlessEnv,
				stdin=subprocess.DEVNULL,
				capture_output=True,
				text=True,
				timeout=90.0,
				check=False,
			)
			assert res.returncode == 0, f"headless --setup-wine failed:\n{res.stdout}\n{res.stderr}"
			assert nvda.process.poll() is None, "Running Linda instance was unexpectedly terminated"
			assert (prefix / "drive_c" / "Program Files" / "Linda" / "linda_wine_bridge64.exe").is_file()
		finally:
			_killWineserver(prefix)
			desktop.close()
			nvda.assertClean()


# ---------------------------------------------------------------------------
# Live Seamless Tests: Fresh Prefix Zero-Wiring (x64 & x86, Marco & Sway)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_freshPrefixZeroWiringAccessibilityAndBrowse(
	arch: str,
	tmp_path: Path,
	seamlessApps: SeamlessApps,
) -> None:
	"""Fresh empty WINEPREFIX activates UIA/Win32 accessibility + Browse Mode with zero setup."""
	webSession.requireBrowseLibraries()
	d = tmp_path / f"zero-a11y-{arch}"
	d.mkdir()
	prefix = tmp_path / f"fresh-pfx-{arch}"
	statusPath = d / "status.json"
	hooks = _prepareHooksDir(d / "hooks")

	win32Exe = seamlessApps.win32_64 if arch == "x64" else seamlessApps.win32_32
	browseExe = seamlessApps.browse_64 if arch == "x64" else seamlessApps.browse_32

	wineEnv = {**os.environ, **WINE_ENV_DEFAULTS, "WINEPREFIX": str(prefix)}
	with _desktopSession(d) as desktop:
		nvda = desktop.startNVDA(
			SESSION_CONFIG,
			env={
				**TIMED_SPEECH,
				"LINDA_TEST_HOOKS_DIR": str(hooks),
				"LINDA_SEAMLESS_STATUS": str(statusPath),
			},
		)
		uiProc: subprocess.Popen | None = None
		browseProc: subprocess.Popen | None = None
		try:
			# Order 1: Linda started first, then Win32 app launched in brand-new empty prefix
			mark = desktop.mark()
			uiProc = subprocess.Popen(
				["wine", str(win32Exe)],
				env=wineEnv,
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
			)
			_waitForBridgeSession(statusPath, minCount=1, timeout=30.0)
			_activateWineWindow("Seamless Win32 Demo")
			_waitForSpoken(desktop, "Apply Action", since=mark, timeout=15.0)

			markTab = desktop.mark()
			desktop.press("Tab")
			_waitForSpoken(desktop, "Enable Option", since=markTab, timeout=10.0)
			_stopProc(uiProc)
			uiProc = None

			# Launch Browse Mode UIA document in the same prefix
			markBrowse = desktop.mark()
			browseProc = subprocess.Popen(
				["wine", str(browseExe)],
				env=wineEnv,
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
			)
			_activateWineWindow("Seamless Browse Demo")
			_waitForSpoken(desktop, "Seamless Browse Document", since=markBrowse, timeout=15.0)

			markHome = desktop.mark()
			desktop.press("Control_L+Home")
			_waitForSpoken(desktop, "Welcome Heading", since=markHome, timeout=10.0)
			markH = desktop.mark()
			desktop.press("h")
			_waitForSpoken(desktop, "Details Section", since=markH, timeout=10.0)
			markK = desktop.mark()
			desktop.press("k")
			_waitForSpoken(desktop, "Open Manual", since=markK, timeout=10.0)
			_stopProc(browseProc)
			browseProc = None
		finally:
			_stopProc(uiProc)
			_stopProc(browseProc)
			_killWineserver(prefix)
			desktop.close()
			nvda.assertClean()


def test_freshPrefixAppFirstThenLindaAttaches(tmp_path: Path, seamlessApps: SeamlessApps) -> None:
	"""Starting Linda while a 32-bit Wine app is already running discovers and bridges it."""
	d = tmp_path / "app-first"
	d.mkdir()
	prefix = tmp_path / "app-first-pfx"
	statusPath = d / "status.json"
	hooks = _prepareHooksDir(d / "hooks")

	wineEnv = {**os.environ, **WINE_ENV_DEFAULTS, "WINEPREFIX": str(prefix)}
	with _desktopSession(d) as desktop:
		nvda = None
		uiProc = subprocess.Popen(
			["wine", str(seamlessApps.win32_32)],
			env=wineEnv,
			stdin=subprocess.DEVNULL,
			stdout=subprocess.DEVNULL,
			stderr=subprocess.DEVNULL,
		)
		try:
			_activateWineWindow("Seamless Win32 Demo")
			nvda = desktop.startNVDA(
				SESSION_CONFIG,
				env={
					"LINDA_TEST_HOOKS_DIR": str(hooks),
					"LINDA_SEAMLESS_STATUS": str(statusPath),
				},
			)
			_waitForBridgeSession(statusPath, minCount=1, timeout=30.0)
			_activateWineWindow("Seamless Win32 Demo")
			mark = desktop.mark()
			desktop.press("Tab")
			_waitForSpoken(desktop, "Enable Option", since=mark, timeout=12.0)
		finally:
			_stopProc(uiProc)
			_killWineserver(prefix)
			desktop.close()
			if nvda is not None:
				nvda.assertClean()


@pytest.mark.parametrize("arch", ["x64", "x86"])
def test_freshPrefixZeroWiringControllerClient(
	arch: str,
	tmp_path: Path,
	seamlessApps: SeamlessApps,
) -> None:
	"""Both app-bundled and unbundled 32/64-bit controller apps work in a fresh prefix."""
	d = tmp_path / f"zero-ctlr-{arch}"
	d.mkdir()
	prefix = tmp_path / f"ctlr-pfx-{arch}"
	brailleFile = d / "braille.jsonl"
	hooks = _prepareHooksDir(d / "hooks")

	bundledExe = (
		seamlessApps.bundled_64_dir / seamlessApps.ctlr_64.name
		if arch == "x64"
		else seamlessApps.bundled_32_dir / seamlessApps.ctlr_32.name
	)
	unbundledExe = seamlessApps.ctlr_64 if arch == "x64" else seamlessApps.ctlr_32
	dllName = "nvdaControllerClient64.dll" if arch == "x64" else "nvdaControllerClient32.dll"
	archWord = "sixtyfour" if arch == "x64" else "thirtytwo"

	wineEnv = {**os.environ, **WINE_ENV_DEFAULTS, "WINEPREFIX": str(prefix)}
	with _desktopSession(d) as desktop:
		nvda = desktop.startNVDA(
			SESSION_CONFIG,
			env={
				"LINDA_TEST_HOOKS_DIR": str(hooks),
				"LINDA_BRAILLE_FILE": str(brailleFile),
			},
		)
		try:
			# 1. App-bundled DLL
			outBundled = d / f"out-bundled-{arch}.txt"
			mark1 = desktop.mark()
			res1 = subprocess.run(
				[
					"wine",
					str(bundledExe),
					dllName,
					f"Bundled {archWord} speak",
					f"Bundled {archWord} braille",
					str(outBundled),
				],
				env=wineEnv,
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
				timeout=60.0,
				check=False,
			)
			assert res1.returncode == 0, (
				outBundled.read_text() if outBundled.is_file() else f"rc={res1.returncode}"
			)
			_waitForSpoken(desktop, f"Bundled {archWord} speak", since=mark1, timeout=15.0)
			_waitForBraille(brailleFile, f"Bundled {archWord} braille", timeout=15.0)

			# 2. Unbundled app relying on discovery-staged system32/syswow64 DLL
			outUnbundled = d / f"out-unbundled-{arch}.txt"
			mark2 = desktop.mark()
			res2 = subprocess.run(
				[
					"wine",
					str(unbundledExe),
					dllName,
					f"Staged {archWord} speak",
					f"Staged {archWord} braille",
					str(outUnbundled),
				],
				env=wineEnv,
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
				timeout=60.0,
				check=False,
			)
			assert res2.returncode == 0, (
				outUnbundled.read_text() if outUnbundled.is_file() else f"rc={res2.returncode}"
			)
			_waitForSpoken(desktop, f"Staged {archWord} speak", since=mark2, timeout=15.0)
			_waitForBraille(brailleFile, f"Staged {archWord} braille", timeout=15.0)
		finally:
			_killWineserver(prefix)
			desktop.close()
			nvda.assertClean()


# ---------------------------------------------------------------------------
# --setup-wine Idempotency & SERVICE_AUTO_START (with Discovery Disabled)
# ---------------------------------------------------------------------------
def test_setupWineIdempotencyAndServiceAutoStart(
	tmp_path: Path,
	seamlessApps: SeamlessApps,
) -> None:
	"""--setup-wine is idempotent and SERVICE_AUTO_START activates bridge + shims with discovery OFF."""
	prefix = tmp_path / "setup-pfx"
	d = tmp_path / "setup-run"
	d.mkdir()
	brailleFile = d / "braille.jsonl"
	statusPath = d / "status.json"
	hooks = _prepareHooksDir(d / "hooks")

	# 1. Positional --setup-wine
	r1 = _runCli(["--setup-wine", str(prefix), "--json"], env=WINE_ENV_DEFAULTS)
	assert r1.returncode == 0, r1.stderr
	p1 = json.loads(r1.stdout)
	assert p1["ok"] is True
	assert p1["servicesUpdated"] is True

	# 2. Idempotent second run via --wine-prefix
	t0 = time.monotonic()
	r2 = _runCli(["--setup-wine", "--wine-prefix", str(prefix), "--json"], env=WINE_ENV_DEFAULTS)
	elapsed = time.monotonic() - t0
	assert r2.returncode == 0, r2.stderr
	p2 = json.loads(r2.stdout)
	assert p2["ok"] is True
	assert p2["servicesUpdated"] is False
	assert p2["changedFiles"] == []
	assert elapsed < 5.0

	# Verify both specific and generic shims in system32 and syswow64
	sys32 = prefix / "drive_c" / "windows" / "system32"
	syswow64 = prefix / "drive_c" / "windows" / "syswow64"
	assert (sys32 / "nvdaControllerClient64.dll").is_file()
	assert (sys32 / "nvdaControllerClient.dll").is_file()
	assert (syswow64 / "nvdaControllerClient32.dll").is_file()
	assert (syswow64 / "nvdaControllerClient.dll").is_file()

	# Plant an unrelated third-party DLL and ensure --unsetup-wine does NOT delete it
	thirdParty = sys32 / "custom_third_party.dll"
	thirdParty.write_bytes(b"THIRD_PARTY")

	_killWineserver(prefix)

	wineEnv = {**os.environ, **WINE_ENV_DEFAULTS, "WINEPREFIX": str(prefix)}
	with _desktopSession(d) as desktop:
		nvda = desktop.startNVDA(
			SESSION_CONFIG,
			env={
				"LINDA_WINE_DISABLE_DISCOVERY": "1",
				"LINDA_TEST_HOOKS_DIR": str(hooks),
				"LINDA_BRAILLE_FILE": str(brailleFile),
				"LINDA_SEAMLESS_STATUS": str(statusPath),
			},
		)
		uiProc: subprocess.Popen | None = None
		try:
			# Wait until Linda's Wine bridge server is listening before starting the app
			# (discovery is disabled in this test, so SERVICE_AUTO_START connects on launch).
			_waitForBridgeSession(statusPath, minCount=0, timeout=15.0)
			# Test generic nvdaControllerClient.dll for BOTH x64 and x86 apps via SERVICE_AUTO_START
			for exe, label in (
				(seamlessApps.ctlr_64, "Generic sixtyfour"),
				(seamlessApps.ctlr_32, "Generic thirtytwo"),
			):
				out = d / f"out-{label.replace(' ', '_')}.txt"
				mark = desktop.mark()
				res = subprocess.run(
					[
						"wine",
						str(exe),
						"nvdaControllerClient.dll",
						f"{label} speak",
						f"{label} braille",
						str(out),
					],
					env=wineEnv,
					stdin=subprocess.DEVNULL,
					stdout=subprocess.DEVNULL,
					stderr=subprocess.DEVNULL,
					timeout=60.0,
					check=False,
				)
				assert res.returncode == 0, out.read_text() if out.is_file() else f"rc={res.returncode}"
				_waitForSpoken(desktop, f"{label} speak", since=mark, timeout=15.0)
				_waitForBraille(brailleFile, f"{label} braille", timeout=15.0)

			# Also confirm UI accessibility bridge started via SERVICE_AUTO_START
			uiProc = subprocess.Popen(
				["wine", str(seamlessApps.win32_64)],
				env=wineEnv,
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
			)
			_waitForBridgeSession(statusPath, minCount=1, timeout=30.0)
			_activateWineWindow("Seamless Win32 Demo")
			markTab = desktop.mark()
			desktop.press("Tab")
			_waitForSpoken(desktop, "Enable Option", since=markTab, timeout=12.0)
			_stopProc(uiProc)
			uiProc = None
		finally:
			_stopProc(uiProc)
			_killWineserver(prefix)
			desktop.close()
			nvda.assertClean()

	# Verify --unsetup-wine cleanly removes Linda files while preserving third-party DLL
	rUn = _runCli(["--unsetup-wine", str(prefix), "--json"], env=WINE_ENV_DEFAULTS)
	assert rUn.returncode == 0, rUn.stderr
	assert not (prefix / "drive_c" / "Program Files" / "Linda").exists()
	assert not (sys32 / "nvdaControllerClient64.dll").exists()
	assert not (syswow64 / "nvdaControllerClient32.dll").exists()
	assert thirdParty.read_bytes() == b"THIRD_PARTY"
	_killWineserver(prefix)


# ---------------------------------------------------------------------------
# Custom WINELOADER & pressure-vessel Container Simulation
# ---------------------------------------------------------------------------
def test_customRunnerAndPressureVesselContainerSimulation(
	tmp_path: Path,
	seamlessApps: SeamlessApps,
) -> None:
	"""Simulate Steam pressure-vessel container isolation via --wine-exec and ProgramData fallback."""
	d = tmp_path / "pv"
	d.mkdir()
	prefix = tmp_path / "pv-pfx"
	containerRuntimeDir = tmp_path / "container-xdg-runtime"
	containerRuntimeDir.mkdir(mode=0o700)
	# Note: containerRuntimeDir intentionally has NO linda/wine-bridge.json!
	# On Wayland, expose the compositor socket inside the simulated container runtime dir
	# (as pressure-vessel does for GUI windows) while keeping linda/wine-bridge.json absent.
	hostXdg = os.environ.get("XDG_RUNTIME_DIR", "")
	waylandDisplay = os.environ.get("WAYLAND_DISPLAY", "")
	if hostXdg and waylandDisplay and not os.path.isabs(waylandDisplay):
		hostWaylandSock = Path(hostXdg) / waylandDisplay
		if hostWaylandSock.exists():
			(containerRuntimeDir / waylandDisplay).symlink_to(hostWaylandSock)

	loaderLog = d / "custom-loader.log"
	realWine = shutil.which("wine")
	assert realWine is not None
	customLoader = d / "custom-proton-wine"
	customLoader.write_text(
		f'#!/usr/bin/env bash\necho "INVOKED:$*" >> {json.dumps(str(loaderLog))}\nexec {json.dumps(realWine)} "$@"\n',
		encoding="utf-8",
	)
	customLoader.chmod(0o755)

	brailleFile = d / "braille.jsonl"
	statusPath = d / "status.json"
	hooks = _prepareHooksDir(d / "hooks")

	# Use isolated XDG_STATE_HOME so wine-prefixes.json stays inside tmp_path
	stateHome = tmp_path / "xdg-state"
	stateHome.mkdir()

	# Setup prefix with custom --wine-loader
	rSetup = _runCli(
		["--setup-wine", "--wine-prefix", str(prefix), "--wine-loader", str(customLoader)],
		env={**WINE_ENV_DEFAULTS, "XDG_STATE_HOME": str(stateHome)},
	)
	assert rSetup.returncode == 0, rSetup.stderr
	assert loaderLog.is_file() and "INVOKED:" in loaderLog.read_text(encoding="utf-8")
	_killWineserver(prefix)

	with _desktopSession(d) as desktop:
		nvda = desktop.startNVDA(
			SESSION_CONFIG,
			env={
				"XDG_STATE_HOME": str(stateHome),
				"LINDA_WINE_DISABLE_DISCOVERY": "1",
				"LINDA_TEST_HOOKS_DIR": str(hooks),
				"LINDA_BRAILLE_FILE": str(brailleFile),
				"LINDA_SEAMLESS_STATUS": str(statusPath),
			},
		)
		try:
			# Wait for ProgramData/Linda/wine-bridge.json mirror written by server.start()
			mirrored = prefix / "drive_c" / "ProgramData" / "Linda" / "wine-bridge.json"
			deadline = time.monotonic() + 15.0
			while not mirrored.is_file() and time.monotonic() < deadline:
				time.sleep(0.1)
			assert mirrored.is_file(), "server.start() did not mirror wine-bridge.json to registered prefix"

			# Case A: Isolated container XDG_RUNTIME_DIR (no WINE_HOST_XDG_RUNTIME_DIR) ->
			# SERVICE_AUTO_START bridge connects via ProgramData/Linda/wine-bridge.json fallback
			markA = desktop.mark()
			containerEnvA = {
				**os.environ,
				**WINE_ENV_DEFAULTS,
				"WINEPREFIX": str(prefix),
				"XDG_RUNTIME_DIR": str(containerRuntimeDir),
			}
			containerEnvA.pop("WINE_HOST_XDG_RUNTIME_DIR", None)
			containerEnvA.pop("LINDA_WINE_BRIDGE_INFO", None)
			uiA = subprocess.Popen(
				[str(customLoader), str(seamlessApps.win32_64)],
				env=containerEnvA,
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
			)
			try:
				_waitForBridgeSession(statusPath, minCount=1, timeout=30.0)
				_activateWineWindow("Seamless Win32 Demo")
				_waitForSpoken(desktop, "Apply Action", since=markA, timeout=20.0)
				markATab = desktop.mark()
				desktop.press("Tab")
				_waitForSpoken(desktop, "Enable Option", since=markATab, timeout=10.0)
			finally:
				_stopProc(uiA)
			_killWineserver(prefix)

			# Case B: linda --wine-exec wrapping a command before container XDG_RUNTIME_DIR override
			outB = d / "out-wine-exec.txt"
			probeScript = d / "pv-sim.sh"
			probeScript.write_text(
				"#!/usr/bin/env bash\n"
				"set -euo pipefail\n"
				'[[ "${PRESSURE_VESSEL_FILESYSTEMS_RO:-}" == *"/linda"* ]]\n'
				'[[ -n "${WINE_HOST_XDG_RUNTIME_DIR:-}" ]]\n'
				'[[ "${WINEPATH:-}" == *"Z:"* ]]\n'
				# Simulate pressure-vessel swapping XDG_RUNTIME_DIR inside container while preserving WINE_HOST_XDG_RUNTIME_DIR
				f"export XDG_RUNTIME_DIR={json.dumps(str(containerRuntimeDir))}\n"
				'exec "$@"\n',
				encoding="utf-8",
			)
			probeScript.chmod(0o755)
			markB = desktop.mark()
			resB = subprocess.run(
				[
					sys.executable,
					"-I",
					"-B",
					str(harness.LAUNCHER),
					"--wine-exec",
					"--wine-prefix",
					str(prefix),
					"--",
					str(probeScript),
					str(customLoader),
					str(seamlessApps.ctlr_32),
					"nvdaControllerClient32.dll",
					"Wine exec ok",
					"Wine exec braille",
					str(outB),
				],
				env={**os.environ, **WINE_ENV_DEFAULTS, "WINEPREFIX": str(prefix)},
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
				timeout=60.0,
				check=False,
			)
			assert resB.returncode == 0, outB.read_text() if outB.is_file() else f"rc={resB.returncode}"
			_waitForSpoken(desktop, "Wine exec ok", since=markB, timeout=15.0)
			_waitForBraille(brailleFile, "Wine exec braille", timeout=15.0)
		finally:
			_killWineserver(prefix)
			desktop.close()
			nvda.assertClean()


# ---------------------------------------------------------------------------
# Resilience: Spaces + Unicode, Stale Sockets + Zombies, Dual Prefixes, Win32
# ---------------------------------------------------------------------------
def test_unicodeSpacesStaleSocketsZombiesAndDualPrefixes(
	tmp_path: Path,
	seamlessApps: SeamlessApps,
) -> None:
	"""Discovery handles spaces+Unicode prefixes, stale sockets, zombies, and dual concurrent prefixes."""
	d = tmp_path / "resilience"
	d.mkdir()
	prefixA = tmp_path / "My Prefix 日本語"
	prefixB = tmp_path / "Second Prefix"
	statusPath = d / "status.json"
	hooks = _prepareHooksDir(d / "hooks")

	# Create stale /tmp/.wine-<uid>/server-* directory + unawaited zombie process
	uid = os.getuid()
	wineTmp = Path("/tmp") / f".wine-{uid}"
	wineTmp.mkdir(mode=0o700, exist_ok=True)
	wineTmp.chmod(0o700)
	staleDir = wineTmp / "server-dead-beef"
	staleDir.mkdir(exist_ok=True)
	(staleDir / "socket").touch()

	zombieProc = subprocess.Popen(["true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
	time.sleep(0.1)  # Do NOT wait() yet so it stays a zombie in /proc during discovery scan

	envA = {**os.environ, **WINE_ENV_DEFAULTS, "WINEPREFIX": str(prefixA)}
	envB = {**os.environ, **WINE_ENV_DEFAULTS, "WINEPREFIX": str(prefixB)}
	with _desktopSession(d) as desktop:
		nvda = desktop.startNVDA(
			SESSION_CONFIG,
			env={
				"LINDA_TEST_HOOKS_DIR": str(hooks),
				"LINDA_SEAMLESS_STATUS": str(statusPath),
			},
		)
		procA: subprocess.Popen | None = None
		procB: subprocess.Popen | None = None
		try:
			procA = subprocess.Popen(
				["wine", str(seamlessApps.win32_64)],
				env=envA,
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
			)
			procB = subprocess.Popen(
				["wine", str(seamlessApps.win32_32)],
				env=envB,
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
			)
			sessions = _waitForBridgeSession(
				statusPath,
				minCount=2,
				timeout=35.0,
				exeName="linda_wine_bridge64.exe",
			)
			# Verify zero duplicate bridge sessions per prefix
			bridgeSessions = [s for s in sessions if s["exeName"].lower() == "linda_wine_bridge64.exe"]
			prefixIds = [os.path.realpath(s["prefixId"]) for s in bridgeSessions]
			assert len(prefixIds) == len(set(prefixIds)), f"Duplicate bridge sessions: {bridgeSessions}"
			assert os.path.realpath(prefixA) in prefixIds
			assert os.path.realpath(prefixB) in prefixIds

			# Also check controller works in the Unicode/spaces prefix
			outA = d / "out-unicode.txt"
			mark = desktop.mark()
			res = subprocess.run(
				[
					"wine",
					str(seamlessApps.ctlr_64),
					"nvdaControllerClient64.dll",
					"Unicode prefix ok",
					"Unicode braille",
					str(outA),
				],
				env=envA,
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
				timeout=60.0,
				check=False,
			)
			assert res.returncode == 0
			_waitForSpoken(desktop, "Unicode prefix ok", since=mark, timeout=15.0)
		finally:
			_stopProc(procA)
			_stopProc(procB)
			_killWineserver(prefixA)
			_killWineserver(prefixB)
			if zombieProc.poll() is None:
				zombieProc.wait(timeout=2.0)
			shutil.rmtree(staleDir, ignore_errors=True)
			desktop.close()
			nvda.assertClean()


def test_win32PrefixControllerHostSeamless(tmp_path: Path, seamlessApps: SeamlessApps) -> None:
	"""Pure win32 prefix arch detection/staging skips bridge64, and WoW64 32-bit generic DLL works."""
	_ensureSourceOnPath()
	from linuxPlatform.wine import paths, setup

	# 1. Verify pure #arch=win32 prefix detection + system32 32-bit shim staging (without Wine 11 WINEARCH=win32 error)
	pure32 = tmp_path / "legacy-win32"
	(pure32 / "drive_c" / "windows" / "system32").mkdir(parents=True)
	(pure32 / "system.reg").write_text(
		"WINE REGISTRY Version 2\n;; All keys relative to \\\\Machine\n\n#arch=win32\n",
		encoding="utf-8",
	)
	assert setup.detectPrefixArch(pure32) == "win32"
	assets = paths.resolveWineAssets()
	assert assets is not None
	setup.installPrefixFiles(pure32, assets, "win32")
	assert (pure32 / "drive_c" / "windows" / "system32" / "nvdaControllerClient32.dll").is_file()
	assert (pure32 / "drive_c" / "windows" / "system32" / "nvdaControllerClient.dll").is_file()
	assert (
		pure32 / "drive_c" / "windows" / "system32" / "nvdaControllerClient.dll"
	).read_bytes() == assets.unsuffixedControllerDll32.read_bytes()

	# 2. Verify live 32-bit app loading generic nvdaControllerClient.dll in a fresh Wine 11.0 WoW64 prefix
	d = tmp_path / "win32-pfx"
	d.mkdir()
	prefix = tmp_path / "wow64-32bit"
	brailleFile = d / "braille.jsonl"
	hooks = _prepareHooksDir(d / "hooks")

	wineEnv = {**os.environ, **WINE_ENV_DEFAULTS, "WINEPREFIX": str(prefix)}
	with _desktopSession(d) as desktop:
		nvda = desktop.startNVDA(
			SESSION_CONFIG,
			env={
				"LINDA_TEST_HOOKS_DIR": str(hooks),
				"LINDA_BRAILLE_FILE": str(brailleFile),
			},
		)
		try:
			out = d / "out-win32.txt"
			mark = desktop.mark()
			res = subprocess.run(
				[
					"wine",
					str(seamlessApps.ctlr_32),
					"nvdaControllerClient.dll",
					"Win thirtytwo arch ok",
					"Win thirtytwo braille",
					str(out),
				],
				env=wineEnv,
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
				timeout=60.0,
				check=False,
			)
			assert res.returncode == 0, out.read_text() if out.is_file() else f"rc={res.returncode}"
			_waitForSpoken(desktop, "Win thirtytwo arch ok", since=mark, timeout=15.0)
			_waitForBraille(brailleFile, "Win thirtytwo braille", timeout=15.0)
		finally:
			_killWineserver(prefix)
			desktop.close()
			nvda.assertClean()


# ---------------------------------------------------------------------------
# Regression Tests: Lifecycle, Btrfs/Userns Discovery, Backoff, & CLI Edge Cases
# ---------------------------------------------------------------------------
def test_discoveryStopTerminateNoValueErrorAndNoOrphan(
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	"""stop() -> terminate() closes stdin cleanly without ValueError and terminates live helpers."""
	_ensureSourceOnPath()
	from unittest import mock

	from linuxPlatform.wine import discovery, paths, server

	rt = tmp_path / "rt"
	rt.mkdir(mode=0o700)
	p = subprocess.Popen(
		[sys.executable, "-c", "import time; time.sleep(30)"],
		stdin=subprocess.PIPE,
		stdout=subprocess.DEVNULL,
		stderr=subprocess.DEVNULL,
	)
	exited = subprocess.Popen(
		[sys.executable, "-c", "pass"],
		stdin=subprocess.PIPE,
		stdout=subprocess.DEVNULL,
		stderr=subprocess.DEVNULL,
	)
	exited.wait(timeout=5.0)
	try:
		monkeypatch.setenv("XDG_RUNTIME_DIR", str(rt))
		monkeypatch.setenv("LINDA_WINE_DIR", "")
		server.start()
		d = discovery._discovery
		assert d is not None
		with mock.patch.object(d, "scanOnce", return_value=None):
			with d._lock:
				d._managed["/tmp/slow"] = discovery._ManagedPrefixState(
					"/tmp/slow", 0.0, time.monotonic(), ncalrpcProc=p
				)
				d._managed["/tmp/exited"] = discovery._ManagedPrefixState(
					"/tmp/exited", 0.0, time.monotonic(), ncalrpcProc=exited
				)
			server.stop(timeout=1.0)
		assert p.poll() is not None, f"Orphaned ncalrpcProc pid={p.pid}"
		assert p.stdin is None
		assert exited.stdin is None
	finally:
		if p.poll() is None:
			p.kill()
			p.wait(timeout=3.0)
		if server.isRunning():
			server.stop(timeout=1.0)

	# Verify spawn occurring concurrently with stop() is immediately terminated and never orphaned
	pfx = tmp_path / "race-pfx"
	(pfx / "drive_c" / "windows" / "system32").mkdir(parents=True)
	(pfx / "drive_c" / "windows" / "syswow64").mkdir(parents=True)
	(pfx / "system.reg").write_text("WINE REGISTRY Version 2\n\n#arch=win64\n", encoding="utf-8")
	fakeBin = tmp_path / "race-bin"
	fakeBin.mkdir()
	fakeAssets = paths.WineAssetPaths(
		rootDir=tmp_path,
		binDir=fakeBin,
		bin64Dir=fakeBin,
		bin32Dir=fakeBin,
		bridgeExe=fakeBin / "linda_wine_bridge64.exe",
		helper32Exe=fakeBin / "linda_wine_helper32.exe",
		hook64Dll=fakeBin / "linda_hook64.dll",
		hook32Dll=fakeBin / "linda_hook32.dll",
		browse64Dll=fakeBin / "linda_browse64.dll",
		browse32Dll=fakeBin / "linda_browse32.dll",
		ncalrpcHost64Exe=fakeBin / "linda_ncalrpc_host64.exe",
		ncalrpcHost32Exe=fakeBin / "linda_ncalrpc_host32.exe",
		controllerDll64=fakeBin / "nvdaControllerClient64.dll",
		controllerDll32=fakeBin / "nvdaControllerClient32.dll",
		unsuffixedControllerDll64=fakeBin / "nvdaControllerClient.dll",
		unsuffixedControllerDll32=fakeBin / "nvdaControllerClient.dll",
	)
	for attr in (
		"bridgeExe",
		"ncalrpcHost64Exe",
		"controllerDll64",
		"controllerDll32",
		"unsuffixedControllerDll64",
		"unsuffixedControllerDll32",
	):
		getattr(fakeAssets, attr).write_bytes(b"MZ")

	srv = mock.MagicMock()
	srv.infoPath = str(tmp_path / "race-bridge.json")
	srv.getSessions.return_value = []
	disc = discovery.WinePrefixDiscovery(srv)
	dpRace = discovery.DiscoveredPrefix(
		prefixReal=os.path.realpath(pfx),
		prefixRaw=str(pfx),
		arch="win64",
		wineBin=sys.executable,
		wineServerBin=None,
		runnerEnv={},
		hasNonLindaClient=True,
	)
	spawned: list[subprocess.Popen[bytes]] = []
	origPopen = subprocess.Popen

	def racingPopen(cmd, **kwargs):
		proc = origPopen(
			[sys.executable, "-c", "import time; time.sleep(30)"],
			stdin=kwargs.get("stdin"),
			stdout=subprocess.DEVNULL,
			stderr=subprocess.DEVNULL,
			start_new_session=True,
		)
		spawned.append(proc)
		disc._stopEvent.set()
		return proc

	try:
		with (
			mock.patch("linuxPlatform.wine.paths.resolveWineAssets", return_value=fakeAssets),
			mock.patch.object(disc, "_discoverPrefixes", return_value=[dpRace]),
			mock.patch("subprocess.Popen", side_effect=racingPopen),
		):
			disc.scanOnce()
		assert len(spawned) == 1
		assert spawned[0].poll() is not None, "Process spawned during stop() was left running"
		assert not disc._managedPids
	finally:
		for sp in spawned:
			if sp.poll() is None:
				sp.kill()
				sp.wait(timeout=3.0)


def test_discoveryLiveWineserverSocketStatsResolvesRealWineserver(tmp_path: Path) -> None:
	"""_liveWineServerSocketStats() resolves a live wineserver via /proc/locks (even on Btrfs)."""
	_ensureSourceOnPath()
	from linuxPlatform.wine import discovery

	pfx = tmp_path / "btrfs-ws-pfx"
	env = {**os.environ, **WINE_ENV_DEFAULTS, "WINEPREFIX": str(pfx)}
	subprocess.run(
		["wine", "wineboot", "--init"],
		env=env,
		stdin=subprocess.DEVNULL,
		stdout=subprocess.DEVNULL,
		stderr=subprocess.DEVNULL,
		timeout=60.0,
		check=True,
	)
	_killWineserver(pfx, env)
	ws = subprocess.Popen(
		["wineserver", "-f", "-p5"],
		env=env,
		stdin=subprocess.DEVNULL,
		stdout=subprocess.DEVNULL,
		stderr=subprocess.DEVNULL,
	)
	try:
		wsMap: dict[int, tuple[int, int]] = {}
		live: set[tuple[int, int]] = set()
		deadline = time.monotonic() + 5.0
		while time.monotonic() < deadline:
			live, wsMap = discovery._liveWineServerSocketStats([ws.pid])
			if ws.pid in wsMap:
				break
			time.sleep(0.1)
		assert ws.pid in wsMap, f"Failed resolving wineserver pid={ws.pid}: live={live}, wsMap={wsMap}"
		assert wsMap[ws.pid] in live
	finally:
		_stopProc(ws)
		_killWineserver(pfx, env)


def test_discoveryBackoffUsernsAndTruncatedComm(
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	"""Verify exponential backoff (live bridge64 & rapid rc==0), envReadable=False, >15-char comm, & mntNs=None."""
	_ensureSourceOnPath()
	from unittest import mock

	from linuxPlatform.wine import discovery, paths

	# 1. >15-char truncated comm with unreadable exe/environ
	assert discovery._isWineProcess(
		comm="my_long_game_bi",
		exe="",
		cmdline=["my_long_game_binary.exe"],
		env={},
		envReadable=False,
	) == (True, False)
	assert discovery._isWineProcess(
		comm="my_long_game_bi",
		exe="",
		cmdline=["my_long_game_binary.exe"],
		env={},
	) == (True, False)
	assert discovery._isWineProcess(
		comm="python3",
		exe="/usr/bin/python3",
		cmdline=["python3", "foo.exe"],
		env={},
		envReadable=True,
	) == (False, False)

	# 2. envReadable=False must NOT fall back to ~/.wine
	fakeHome = tmp_path / "home"
	defaultWine = fakeHome / ".wine"
	(defaultWine / "drive_c").mkdir(parents=True)
	(defaultWine / "system.reg").write_text("WINE REGISTRY Version 2\n", encoding="utf-8")
	monkeypatch.setenv("HOME", str(fakeHome))
	entryUnreadable = discovery._ProcEntry(
		pid=999991,
		comm="game.exe",
		exe="",
		cmdline=["game.exe"],
		env={},
		isWineserver=False,
		lindaExe=None,
		mntNs=None,
		envReadable=False,
	)
	assert discovery._resolvePrefixForEntry(entryUnreadable, set()) is None

	# 3. Backoff must NOT reset when bridge64 stays alive while ncalrpc_host64 fails repeatedly
	#    (and rapid rc == 0 churn also backs off)
	pfx = tmp_path / "backoff-pfx"
	(pfx / "drive_c" / "windows" / "system32").mkdir(parents=True)
	(pfx / "drive_c" / "windows" / "syswow64").mkdir(parents=True)
	(pfx / "system.reg").write_text("WINE REGISTRY Version 2\n\n#arch=win64\n", encoding="utf-8")

	fakeBin = tmp_path / "fake-wine-bin"
	fakeBin.mkdir()
	fakeAssets = paths.WineAssetPaths(
		rootDir=tmp_path,
		binDir=fakeBin,
		bin64Dir=fakeBin,
		bin32Dir=fakeBin,
		bridgeExe=fakeBin / "linda_wine_bridge64.exe",
		helper32Exe=fakeBin / "linda_wine_helper32.exe",
		hook64Dll=fakeBin / "linda_hook64.dll",
		hook32Dll=fakeBin / "linda_hook32.dll",
		browse64Dll=fakeBin / "linda_browse64.dll",
		browse32Dll=fakeBin / "linda_browse32.dll",
		ncalrpcHost64Exe=fakeBin / "linda_ncalrpc_host64.exe",
		ncalrpcHost32Exe=fakeBin / "linda_ncalrpc_host32.exe",
		controllerDll64=fakeBin / "nvdaControllerClient64.dll",
		controllerDll32=fakeBin / "nvdaControllerClient32.dll",
		unsuffixedControllerDll64=fakeBin / "nvdaControllerClient.dll",
		unsuffixedControllerDll32=fakeBin / "nvdaControllerClient.dll",
	)
	for attr in (
		"bridgeExe",
		"ncalrpcHost64Exe",
		"controllerDll64",
		"controllerDll32",
		"unsuffixedControllerDll64",
		"unsuffixedControllerDll32",
	):
		getattr(fakeAssets, attr).write_bytes(b"MZ")

	srv = mock.MagicMock()
	srv.infoPath = str(tmp_path / "wine-bridge.json")
	srv.getSessions.return_value = []
	disc = discovery.WinePrefixDiscovery(srv)

	dpActive = discovery.DiscoveredPrefix(
		prefixReal=os.path.realpath(pfx),
		prefixRaw=str(pfx),
		arch="win64",
		wineBin="/usr/bin/wine",
		wineServerBin="/usr/bin/wineserver",
		runnerEnv={"WINEPREFIX": str(pfx)},
		hasNonLindaClient=True,
	)

	bridgeProc = mock.MagicMock()
	bridgeProc.pid = 40001
	bridgeProc.poll.return_value = None
	bridgeProc.stdin = None

	ncalrpcFails: list[mock.MagicMock] = []

	def fakePopen(cmd, **_kwargs):
		if "linda_wine_bridge64.exe" in " ".join(cmd):
			return bridgeProc
		p = mock.MagicMock()
		p.pid = 40010 + len(ncalrpcFails)
		# Alternate rc=1 and rapid rc=0 exits to verify both trigger exponential backoff
		p.poll.return_value = 0 if len(ncalrpcFails) % 2 else 1
		p.stdin = mock.MagicMock()
		p.stdin.closed = False
		ncalrpcFails.append(p)
		return p

	nowVal = 100.0
	with (
		mock.patch("linuxPlatform.wine.paths.resolveWineAssets", return_value=fakeAssets),
		mock.patch.object(disc, "_discoverPrefixes", return_value=[dpActive]),
		mock.patch("subprocess.Popen", side_effect=fakePopen),
		mock.patch("time.monotonic", side_effect=lambda: nowVal),
	):
		disc.scanOnce()
		state = disc._managed[dpActive.prefixReal]
		assert state.bridgeProc is bridgeProc
		assert len(ncalrpcFails) == 1

		observedBackoffs: list[float] = []
		for _ in range(4):
			nowVal += 0.1
			disc.scanOnce()
			observedBackoffs.append(state.backoffUntil - nowVal)
			nowVal = state.backoffUntil + 0.01
			disc.scanOnce()
		assert observedBackoffs == pytest.approx([2.0, 4.0, 8.0, 16.0])

	# 4. Idle hasUnmanagedBridge (hasNonLindaClient=False) must NOT spawn ncalrpc_host
	dpIdleBridge = discovery.DiscoveredPrefix(
		prefixReal=os.path.realpath(tmp_path / "idle-pfx"),
		prefixRaw=str(tmp_path / "idle-pfx"),
		arch="win64",
		wineBin="/usr/bin/wine",
		wineServerBin="/usr/bin/wineserver",
		runnerEnv={},
		hasUnmanagedBridge=True,
		hasNonLindaClient=False,
	)
	discIdle = discovery.WinePrefixDiscovery(srv)
	with (
		mock.patch("linuxPlatform.wine.paths.resolveWineAssets", return_value=fakeAssets),
		mock.patch.object(discIdle, "_discoverPrefixes", return_value=[dpIdleBridge]),
		mock.patch("subprocess.Popen") as mockPopen,
	):
		discIdle.scanOnce()
		assert mockPopen.call_count == 0

	# 5. Unreadable mntNs (None) without live host socket is treated as isolated
	wsEntry = discovery._ProcEntry(
		pid=50001,
		comm="wineserver",
		exe="",
		cmdline=["wineserver"],
		env={"WINEPREFIX": str(pfx)},
		isWineserver=True,
		lindaExe=None,
		mntNs=None,
		envReadable=True,
	)
	with (
		mock.patch.object(disc, "_scanProc", return_value=[wsEntry]),
		mock.patch("linuxPlatform.wine.discovery._liveWineServerSocketStats", return_value=(set(), {})),
		mock.patch("linuxPlatform.wine.discovery._activeWindowPid", return_value=None),
		mock.patch("linuxPlatform.wine.discovery._probeNsenter", return_value=None),
	):
		discoveredNoSock = disc._discoverPrefixes()
	assert len(discoveredNoSock) == 1
	assert discoveredNoSock[0].mountIsolated is True

	pfxSt = os.stat(pfx)
	with (
		mock.patch.object(disc, "_scanProc", return_value=[wsEntry]),
		mock.patch(
			"linuxPlatform.wine.discovery._liveWineServerSocketStats",
			return_value=({(pfxSt.st_dev, pfxSt.st_ino)}, {}),
		),
		mock.patch("linuxPlatform.wine.discovery._activeWindowPid", return_value=None),
	):
		discoveredWithSock = disc._discoverPrefixes()
	assert len(discoveredWithSock) == 1
	assert discoveredWithSock[0].mountIsolated is False


def test_wineCliEdgeCasesAndExecLoaderAndMirroring(tmp_path: Path) -> None:
	"""Verify --wine-exec missing-arg/OSError/--wine-loader/mirroring, empty prefix, and mutual exclusion."""
	# 1. Dangling --wine-prefix / --wine-loader exits 2 without traceback
	rMissingPfx = _runCli(["--wine-exec", "--wine-prefix"], timeout=30.0)
	assert rMissingPfx.returncode == 2
	assert "Traceback" not in rMissingPfx.stderr

	rMissingLoader = _runCli(["--wine-exec", "--wine-loader"], timeout=30.0)
	assert rMissingLoader.returncode == 2
	assert "Traceback" not in rMissingLoader.stderr

	# 2. Nonexistent command exits cleanly (127) without Python traceback
	rNoCmd = _runCli(["--wine-exec", "/nonexistent_linda_cmd_99999"], timeout=30.0)
	assert rNoCmd.returncode == 127
	assert "Traceback" not in rNoCmd.stderr

	# 3. Empty --wine-prefix "" is rejected with exit code 2
	rEmptyExecPfx = _runCli(["--wine-exec", "--wine-prefix", "", sys.executable, "-c", "pass"], timeout=30.0)
	assert rEmptyExecPfx.returncode == 2

	rEmptySetupPfx = _runCli(["--setup-wine", "--wine-prefix", ""], timeout=30.0)
	assert rEmptySetupPfx.returncode == 2

	# 4. --setup-wine + --unsetup-wine together are mutually exclusive (exit 2)
	rBoth = _runCli(["--setup-wine", "--unsetup-wine", str(tmp_path / "pfx")], timeout=30.0)
	assert rBoth.returncode == 2

	# 5. --wine-loader propagates WINELOADER and LINDA_WINE_BRIDGE_INFO mirrors to ProgramData/Linda
	pfx = tmp_path / "exec-mirror-pfx"
	(pfx / "drive_c" / "ProgramData" / "Linda").mkdir(parents=True)
	infoFile = tmp_path / "active-bridge.json"
	infoPayload = {"port": 45123, "token": "tok", "pid": 12345, "protocolVersion": 1}
	infoFile.write_text(json.dumps(infoPayload), encoding="utf-8")

	rExec = _runCli(
		[
			"--wine-exec",
			"--wine-prefix",
			str(pfx),
			"--wine-loader",
			"/custom/wine/bin/wine",
			"--",
			sys.executable,
			"-c",
			"import os; print(os.environ.get('WINELOADER', ''))",
		],
		env={"LINDA_WINE_BRIDGE_INFO": str(infoFile)},
		timeout=30.0,
	)
	assert rExec.returncode == 0, rExec.stderr
	assert rExec.stdout.strip() == "/custom/wine/bin/wine"
	mirrored = pfx / "drive_c" / "ProgramData" / "Linda" / "wine-bridge.json"
	assert mirrored.is_file()
	assert json.loads(mirrored.read_text(encoding="utf-8")) == infoPayload


def test_discoveryDelayedCrashBackoffPreserved(tmp_path: Path) -> None:
	"""Delayed helper crashes (0.75s < lifetime < 2.0s) must preserve exponential backoff."""
	_ensureSourceOnPath()
	from unittest import mock

	from linuxPlatform.wine import discovery, paths

	pfx = tmp_path / "delayed-backoff-pfx"
	(pfx / "drive_c" / "windows" / "system32").mkdir(parents=True)
	(pfx / "drive_c" / "windows" / "syswow64").mkdir(parents=True)
	(pfx / "system.reg").write_text("WINE REGISTRY Version 2\n\n#arch=win64\n", encoding="utf-8")

	fakeBin = tmp_path / "delayed-fake-bin"
	fakeBin.mkdir()
	fakeAssets = paths.WineAssetPaths(
		rootDir=tmp_path,
		binDir=fakeBin,
		bin64Dir=fakeBin,
		bin32Dir=fakeBin,
		bridgeExe=fakeBin / "linda_wine_bridge64.exe",
		helper32Exe=fakeBin / "linda_wine_helper32.exe",
		hook64Dll=fakeBin / "linda_hook64.dll",
		hook32Dll=fakeBin / "linda_hook32.dll",
		browse64Dll=fakeBin / "linda_browse64.dll",
		browse32Dll=fakeBin / "linda_browse32.dll",
		ncalrpcHost64Exe=fakeBin / "linda_ncalrpc_host64.exe",
		ncalrpcHost32Exe=fakeBin / "linda_ncalrpc_host32.exe",
		controllerDll64=fakeBin / "nvdaControllerClient64.dll",
		controllerDll32=fakeBin / "nvdaControllerClient32.dll",
		unsuffixedControllerDll64=fakeBin / "nvdaControllerClient.dll",
		unsuffixedControllerDll32=fakeBin / "nvdaControllerClient.dll",
	)
	for attr in (
		"bridgeExe",
		"ncalrpcHost64Exe",
		"controllerDll64",
		"controllerDll32",
		"unsuffixedControllerDll64",
		"unsuffixedControllerDll32",
	):
		getattr(fakeAssets, attr).write_bytes(b"MZ")

	srv = mock.MagicMock()
	srv.infoPath = str(tmp_path / "wine-bridge.json")
	srv.getSessions.return_value = []
	disc = discovery.WinePrefixDiscovery(srv)

	dpActive = discovery.DiscoveredPrefix(
		prefixReal=os.path.realpath(pfx),
		prefixRaw=str(pfx),
		arch="win64",
		wineBin="/usr/bin/wine",
		wineServerBin="/usr/bin/wineserver",
		runnerEnv={"WINEPREFIX": str(pfx)},
		hasNonLindaClient=True,
	)

	bridgeProc = mock.MagicMock()
	bridgeProc.pid = 41001
	bridgeProc.poll.return_value = None
	bridgeProc.stdin = None

	nowVal = 200.0
	ncalrpcProcs: list[tuple[float, mock.MagicMock]] = []

	def fakePopen(cmd, **_kwargs):
		if "linda_wine_bridge64.exe" in " ".join(cmd):
			return bridgeProc
		p = mock.MagicMock()
		p.pid = 41010 + len(ncalrpcProcs)
		spawnedAt = nowVal
		# Simulate helper surviving the +0.75s scan and crashing at +1.0s (< 2.0s)
		p.poll.side_effect = lambda sa=spawnedAt: None if (nowVal - sa) < 1.0 else 1
		p.stdin = mock.MagicMock()
		p.stdin.closed = False
		ncalrpcProcs.append((spawnedAt, p))
		return p

	with (
		mock.patch("linuxPlatform.wine.paths.resolveWineAssets", return_value=fakeAssets),
		mock.patch.object(disc, "_discoverPrefixes", return_value=[dpActive]),
		mock.patch("subprocess.Popen", side_effect=fakePopen),
		mock.patch("time.monotonic", side_effect=lambda: nowVal),
	):
		disc.scanOnce()
		state = disc._managed[dpActive.prefixReal]
		assert len(ncalrpcProcs) == 1

		observed: list[tuple[int, float]] = []
		for _ in range(4):
			# +0.75s scan: helper still alive, must NOT clear state.failures
			nowVal += 0.75
			disc.scanOnce()
			# +1.25s scan (past 1.0s crash): helper reaped and backoff increases
			nowVal += 0.50
			disc.scanOnce()
			observed.append((state.failures, state.backoffUntil - nowVal))
			nowVal = state.backoffUntil + 0.01
			disc.scanOnce()

		assert [(f, round(b, 4)) for f, b in observed] == [
			(1, 2.0),
			(2, 4.0),
			(3, 8.0),
			(4, 16.0),
		]

		# Once helper survives >= SHORT_LIVED_HELPER_SEC (and bridge has session or >= 2.0s),
		# failures and backoff reset cleanly.
		lastProc = ncalrpcProcs[-1][1]
		lastProc.poll.side_effect = None
		lastProc.poll.return_value = None
		mockSess = mock.MagicMock()
		mockSess.isClosed.return_value = False
		mockSess.exeName = "linda_wine_bridge64.exe"
		mockSess.prefixId = dpActive.prefixReal
		srv.getSessions.return_value = [mockSess]
		nowVal += 2.1
		disc.scanOnce()
		assert state.failures == 0
		assert state.backoffUntil == 0.0


def test_discoveryDumpableZeroDoesNotPolluteIdleHostPrefix(
	tmp_path: Path,
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	"""Real idle host wineserver must not be polluted by unrelated PR_SET_DUMPABLE=0 .exe processes."""
	_ensureSourceOnPath()
	from unittest import mock

	from linuxPlatform.wine import discovery

	pfx = tmp_path / "idle-host-pfx"
	env = {**os.environ, **WINE_ENV_DEFAULTS, "TMPDIR": str(tmp_path), "WINEPREFIX": str(pfx)}
	subprocess.run(
		["wine", "wineboot", "--init"],
		env=env,
		stdin=subprocess.DEVNULL,
		stdout=subprocess.DEVNULL,
		stderr=subprocess.DEVNULL,
		timeout=60.0,
		check=True,
	)
	_killWineserver(pfx, env)
	ws = subprocess.Popen(
		["wineserver", "-f", "-p5"],
		env=env,
		stdin=subprocess.DEVNULL,
		stdout=subprocess.DEVNULL,
		stderr=subprocess.DEVNULL,
	)
	# Real PR_SET_DUMPABLE=0 child with >15-char comm/cmdline .exe
	dumpableCode = (
		"import ctypes, time\n"
		"libc = ctypes.CDLL('libc.so.6')\n"
		"libc.prctl(15, b'my_long_game_bi', 0, 0, 0)\n"
		"libc.prctl(4, 0, 0, 0, 0)\n"
		"print('READY', flush=True)\n"
		"time.sleep(10)\n"
	)
	dumpableProc = subprocess.Popen(
		[
			"/bin/sh",
			"-c",
			'exec -a my_long_game_binary.exe "$1" -c "$2"',
			"sh",
			sys.executable,
			dumpableCode,
		],
		stdout=subprocess.PIPE,
		stderr=subprocess.DEVNULL,
		text=True,
	)
	try:
		assert dumpableProc.stdout is not None
		assert dumpableProc.stdout.readline().strip() == "READY"
		srv = mock.MagicMock()
		srv.infoPath = str(tmp_path / "bridge.json")
		srv.getSessions.return_value = []
		disc = discovery.WinePrefixDiscovery(srv)
		monkeypatch.setenv("TMPDIR", str(tmp_path))

		pfxReal = os.path.realpath(pfx)
		res: list[discovery.DiscoveredPrefix] = []
		deadline = time.monotonic() + 5.0
		while time.monotonic() < deadline:
			res = [d for d in disc._discoverPrefixes() if d.prefixReal == pfxReal]
			if res:
				break
			time.sleep(0.1)
		assert res, "Idle host prefix was not discovered"
		assert res[0].hasNonLindaClient is False, f"Polluted clientPids={res[0].clientPids}"
		assert res[0].clientPids == []
	finally:
		_stopProc(dumpableProc)
		_stopProc(ws)
		_killWineserver(pfx, env)

	# Also verify ws.mntNs=None is not overwritten by attached unresolved entry's mntNs
	isoPfx = tmp_path / "iso-pfx"
	(isoPfx / "drive_c" / "windows" / "system32").mkdir(parents=True)
	(isoPfx / "system.reg").write_text("WINE REGISTRY Version 2\n\n#arch=win64\n", encoding="utf-8")
	isoReal = os.path.realpath(isoPfx)
	isoStat = os.stat(isoReal)
	isoPair = (isoStat.st_dev, isoStat.st_ino)
	wsIso = discovery._ProcEntry(
		pid=60001,
		comm="wineserver",
		exe="",
		cmdline=["wineserver"],
		env={},
		isWineserver=True,
		lindaExe=None,
		mntNs=None,
		envReadable=False,
	)
	unresClient = discovery._ProcEntry(
		pid=60002,
		comm="game.exe",
		exe="",
		cmdline=["game.exe"],
		env={},
		isWineserver=False,
		lindaExe=None,
		mntNs="mnt:[9999999999]",
		envReadable=False,
	)
	srv2 = mock.MagicMock()
	srv2.infoPath = str(tmp_path / "bridge2.json")
	srv2.getSessions.return_value = []
	disc2 = discovery.WinePrefixDiscovery(srv2)
	with (
		mock.patch.object(disc2, "_scanProc", return_value=[wsIso, unresClient]),
		mock.patch(
			"linuxPlatform.wine.discovery._liveWineServerSocketStats",
			return_value=({isoPair}, {60001: isoPair}),
		),
		mock.patch(
			"linuxPlatform.wine.discovery._findPrefixesBySocketStats",
			return_value={isoPair: isoReal},
		),
		mock.patch("linuxPlatform.wine.discovery._activeWindowPid", return_value=None),
		mock.patch("linuxPlatform.wine.discovery._probeNsenter", return_value=None),
	):
		discoveredIso = disc2._discoverPrefixes()
	assert len(discoveredIso) == 1
	assert discoveredIso[0].mountIsolated is False


def test_wineExecPrefixPrecedenceAndHostXdgRuntimeDir(tmp_path: Path) -> None:
	"""--wine-prefix overrides WINEPREFIX/STEAM_COMPAT_DATA_PATH; WINE_HOST_XDG_RUNTIME_DIR is preferred."""
	oldPfx = tmp_path / "old-pfx"
	newPfx = tmp_path / "My New Prefix 日本語"
	steamCompat = tmp_path / "steam-compat"
	steamPfx = steamCompat / "pfx"
	for p in (oldPfx, newPfx, steamPfx):
		(p / "drive_c" / "ProgramData" / "Linda").mkdir(parents=True)

	infoFile = tmp_path / "exec-bridge.json"
	infoPayload = {"port": 54321, "token": "tok2", "pid": 23456, "protocolVersion": 1}
	infoFile.write_text(json.dumps(infoPayload), encoding="utf-8")

	pySnippet = (
		"import json, os; print(json.dumps({"
		"'WINEPREFIX': os.environ.get('WINEPREFIX'), "
		"'STEAM_COMPAT_DATA_PATH': os.environ.get('STEAM_COMPAT_DATA_PATH'), "
		"'WINE_HOST_XDG_RUNTIME_DIR': os.environ.get('WINE_HOST_XDG_RUNTIME_DIR'), "
		"'PV_RO': os.environ.get('PRESSURE_VESSEL_FILESYSTEMS_RO')"
		"}))"
	)

	# 1. Explicit --wine-prefix overrides pre-existing WINEPREFIX
	r1 = _runCli(
		["--wine-exec", "--wine-prefix", str(newPfx), "--", sys.executable, "-c", pySnippet],
		env={"WINEPREFIX": str(oldPfx), "LINDA_WINE_BRIDGE_INFO": str(infoFile)},
		timeout=30.0,
	)
	assert r1.returncode == 0, r1.stderr
	out1 = json.loads(r1.stdout)
	assert out1["WINEPREFIX"] == os.path.abspath(newPfx)
	assert (newPfx / "drive_c" / "ProgramData" / "Linda" / "wine-bridge.json").is_file()
	assert not (oldPfx / "drive_c" / "ProgramData" / "Linda" / "wine-bridge.json").exists()

	# 2. Explicit --wine-prefix sets WINEPREFIX and clears STEAM_COMPAT_DATA_PATH
	r2 = _runCli(
		["--wine-exec", "--wine-prefix", str(newPfx), "--", sys.executable, "-c", pySnippet],
		env={"STEAM_COMPAT_DATA_PATH": str(steamCompat), "LINDA_WINE_BRIDGE_INFO": str(infoFile)},
		timeout=30.0,
	)
	assert r2.returncode == 0, r2.stderr
	out2 = json.loads(r2.stdout)
	assert out2["WINEPREFIX"] == os.path.abspath(newPfx)
	assert out2["STEAM_COMPAT_DATA_PATH"] is None
	assert not (steamPfx / "drive_c" / "ProgramData" / "Linda" / "wine-bridge.json").exists()

	# 3. Without --wine-prefix, STEAM_COMPAT_DATA_PATH handling stays intact and sets WINEPREFIX
	r3 = _runCli(
		["--wine-exec", "--", sys.executable, "-c", pySnippet],
		env={"STEAM_COMPAT_DATA_PATH": str(steamCompat), "LINDA_WINE_BRIDGE_INFO": str(infoFile)},
		timeout=30.0,
	)
	assert r3.returncode == 0, r3.stderr
	out3 = json.loads(r3.stdout)
	assert out3["STEAM_COMPAT_DATA_PATH"] == str(steamCompat)
	assert out3["WINEPREFIX"] == os.path.abspath(steamPfx)
	assert (steamPfx / "drive_c" / "ProgramData" / "Linda" / "wine-bridge.json").is_file()

	# 4. When XDG_RUNTIME_DIR is unset and WINE_HOST_XDG_RUNTIME_DIR is set, prefer it in PV_RO
	hostXdg = tmp_path / "preset-host-xdg"
	hostXdg.mkdir(mode=0o700)
	envNoXdg = {k: v for k, v in os.environ.items() if k != "XDG_RUNTIME_DIR"}
	envNoXdg["WINE_HOST_XDG_RUNTIME_DIR"] = str(hostXdg)
	envNoXdg["LINDA_WINE_BRIDGE_INFO"] = str(infoFile)
	envNoXdg.pop("PRESSURE_VESSEL_FILESYSTEMS_RO", None)
	r4 = subprocess.run(
		[
			sys.executable,
			"-I",
			"-B",
			str(harness.LAUNCHER),
			"--wine-exec",
			"--wine-prefix",
			str(newPfx),
			"--",
			sys.executable,
			"-c",
			pySnippet,
		],
		env=envNoXdg,
		stdin=subprocess.DEVNULL,
		capture_output=True,
		text=True,
		timeout=30.0,
		check=False,
	)
	assert r4.returncode == 0, r4.stderr
	out4 = json.loads(r4.stdout)
	assert out4["WINE_HOST_XDG_RUNTIME_DIR"] == str(hostXdg)
	pvParts = (out4["PV_RO"] or "").split(":")
	assert str(hostXdg / "linda") in pvParts
	assert not any("linda-runtime" in p for p in pvParts)


def test_wineExecEnvConsistencyAndUnwritableRuntimeDir(tmp_path: Path) -> None:
	"""Verify STEAM_COMPAT_DATA_PATH/WINEPREFIX consistency, unwritable XDG/cache non-crash, and fallback."""
	oldPfx = tmp_path / "old-pfx"
	newPfx = tmp_path / "explicit-pfx"
	steamCompat = tmp_path / "steam-compat"
	steamPfx = steamCompat / "pfx"
	for p in (oldPfx, newPfx, steamPfx):
		(p / "drive_c" / "ProgramData" / "Linda").mkdir(parents=True)

	infoFile = tmp_path / "env-bridge.json"
	infoPayload = {"port": 44111, "token": "tok3", "pid": 34567, "protocolVersion": 1}
	infoFile.write_text(json.dumps(infoPayload), encoding="utf-8")

	pySnippet = (
		"import json, os; print(json.dumps({"
		"'WINEPREFIX': os.environ.get('WINEPREFIX'), "
		"'STEAM_COMPAT_DATA_PATH': os.environ.get('STEAM_COMPAT_DATA_PATH'), "
		"'WINE_HOST_XDG_RUNTIME_DIR': os.environ.get('WINE_HOST_XDG_RUNTIME_DIR'), "
		"'PV_RO': os.environ.get('PRESSURE_VESSEL_FILESYSTEMS_RO')"
		"}))"
	)

	def _runIsolated(
		args: list[str], extraEnv: dict[str, str], *, unsetKeys: tuple[str, ...] = ()
	) -> subprocess.CompletedProcess[str]:
		runEnv = {k: v for k, v in os.environ.items() if k not in unsetKeys}
		runEnv.update(extraEnv)
		return subprocess.run(
			[sys.executable, "-I", "-B", str(harness.LAUNCHER), *args],
			env=runEnv,
			stdin=subprocess.DEVNULL,
			capture_output=True,
			text=True,
			timeout=30.0,
			check=False,
		)

	# 1. --wine-prefix omitted when both STEAM_COMPAT_DATA_PATH and WINEPREFIX are set:
	#    both child WINEPREFIX and mirrored wine-bridge.json target STEAM_COMPAT_DATA_PATH/pfx.
	rBothOmitted = _runIsolated(
		["--wine-exec", "--", sys.executable, "-c", pySnippet],
		{
			"STEAM_COMPAT_DATA_PATH": str(steamCompat),
			"WINEPREFIX": str(oldPfx),
			"LINDA_WINE_BRIDGE_INFO": str(infoFile),
		},
	)
	assert rBothOmitted.returncode == 0, rBothOmitted.stderr
	outOmitted = json.loads(rBothOmitted.stdout)
	assert outOmitted["WINEPREFIX"] == os.path.abspath(steamPfx)
	assert outOmitted["STEAM_COMPAT_DATA_PATH"] == str(steamCompat)
	assert (steamPfx / "drive_c" / "ProgramData" / "Linda" / "wine-bridge.json").is_file()
	assert not (oldPfx / "drive_c" / "ProgramData" / "Linda" / "wine-bridge.json").exists()

	# 2. Explicit --wine-prefix clears STEAM_COMPAT_DATA_PATH so Proton wrappers obey WINEPREFIX
	rExplicit = _runIsolated(
		["--wine-exec", "--wine-prefix", str(newPfx), "--", sys.executable, "-c", pySnippet],
		{
			"STEAM_COMPAT_DATA_PATH": str(steamCompat),
			"WINEPREFIX": str(oldPfx),
			"LINDA_WINE_BRIDGE_INFO": str(infoFile),
		},
	)
	assert rExplicit.returncode == 0, rExplicit.stderr
	outExplicit = json.loads(rExplicit.stdout)
	assert outExplicit["WINEPREFIX"] == os.path.abspath(newPfx)
	assert outExplicit["STEAM_COMPAT_DATA_PATH"] is None
	assert (newPfx / "drive_c" / "ProgramData" / "Linda" / "wine-bridge.json").is_file()
	assert not (oldPfx / "drive_c" / "ProgramData" / "Linda" / "wine-bridge.json").exists()

	# 3. Unwritable / file-blocked XDG_RUNTIME_DIR and XDG_CACHE_HOME must not crash --wine-exec
	blockedXdg = tmp_path / "blocked-xdg-file"
	blockedXdg.write_text("not a dir", encoding="utf-8")
	rBlockedXdg = _runIsolated(
		["--wine-exec", "--wine-prefix", str(newPfx), "--", sys.executable, "-c", pySnippet],
		{"XDG_RUNTIME_DIR": str(blockedXdg), "LINDA_WINE_BRIDGE_INFO": str(infoFile)},
		unsetKeys=("WINE_HOST_XDG_RUNTIME_DIR", "PRESSURE_VESSEL_FILESYSTEMS_RO"),
	)
	assert rBlockedXdg.returncode == 0, rBlockedXdg.stderr
	assert "Traceback" not in rBlockedXdg.stderr

	roXdg = tmp_path / "ro-xdg-dir"
	roXdg.mkdir(mode=0o500)
	try:
		rRoXdg = _runIsolated(
			["--wine-exec", "--wine-prefix", str(newPfx), "--", sys.executable, "-c", pySnippet],
			{"XDG_RUNTIME_DIR": str(roXdg), "LINDA_WINE_BRIDGE_INFO": str(infoFile)},
			unsetKeys=("WINE_HOST_XDG_RUNTIME_DIR", "PRESSURE_VESSEL_FILESYSTEMS_RO"),
		)
		assert rRoXdg.returncode == 0, rRoXdg.stderr
		assert "Traceback" not in rRoXdg.stderr
	finally:
		roXdg.chmod(0o700)

	blockedCache = tmp_path / "blocked-cache-file"
	blockedCache.write_text("not a dir", encoding="utf-8")
	rBlockedCache = _runIsolated(
		["--wine-exec", "--wine-prefix", str(newPfx), "--", sys.executable, "-c", pySnippet],
		{"XDG_CACHE_HOME": str(blockedCache), "LINDA_WINE_BRIDGE_INFO": str(infoFile)},
		unsetKeys=("XDG_RUNTIME_DIR", "WINE_HOST_XDG_RUNTIME_DIR", "PRESSURE_VESSEL_FILESYSTEMS_RO"),
	)
	assert rBlockedCache.returncode == 0, rBlockedCache.stderr
	assert "Traceback" not in rBlockedCache.stderr

	roCache = tmp_path / "ro-cache-dir"
	roCache.mkdir(mode=0o500)
	try:
		rRoCache = _runIsolated(
			["--wine-exec", "--wine-prefix", str(newPfx), "--", sys.executable, "-c", pySnippet],
			{"XDG_CACHE_HOME": str(roCache), "LINDA_WINE_BRIDGE_INFO": str(infoFile)},
			unsetKeys=("XDG_RUNTIME_DIR", "WINE_HOST_XDG_RUNTIME_DIR", "PRESSURE_VESSEL_FILESYSTEMS_RO"),
		)
		assert rRoCache.returncode == 0, rRoCache.stderr
		assert "Traceback" not in rRoCache.stderr
	finally:
		roCache.chmod(0o700)

	# 4. Relative or empty WINE_HOST_XDG_RUNTIME_DIR is overwritten to match PRESSURE_VESSEL_FILESYSTEMS_RO
	cacheHome = tmp_path / "fallback-cache"
	cacheHome.mkdir(mode=0o700)
	for badHostXdg in ("relative/host_xdg", ""):
		rRelFallback = _runIsolated(
			["--wine-exec", "--wine-prefix", str(newPfx), "--", sys.executable, "-c", pySnippet],
			{
				"XDG_CACHE_HOME": str(cacheHome),
				"WINE_HOST_XDG_RUNTIME_DIR": badHostXdg,
				"LINDA_WINE_BRIDGE_INFO": str(infoFile),
			},
			unsetKeys=("XDG_RUNTIME_DIR", "PRESSURE_VESSEL_FILESYSTEMS_RO"),
		)
		assert rRelFallback.returncode == 0, rRelFallback.stderr
		outRel = json.loads(rRelFallback.stdout)
		expectedRuntimeParent = str(cacheHome / "linda-runtime")
		assert outRel["WINE_HOST_XDG_RUNTIME_DIR"] == expectedRuntimeParent
		pvParts = (outRel["PV_RO"] or "").split(":")
		assert str(Path(expectedRuntimeParent) / "linda") in pvParts

	validXdg = tmp_path / "valid-xdg"
	validXdg.mkdir(mode=0o700)
	rValidXdgBadHost = _runIsolated(
		["--wine-exec", "--wine-prefix", str(newPfx), "--", sys.executable, "-c", pySnippet],
		{
			"XDG_RUNTIME_DIR": str(validXdg),
			"WINE_HOST_XDG_RUNTIME_DIR": "relative/host_xdg",
			"LINDA_WINE_BRIDGE_INFO": str(infoFile),
		},
		unsetKeys=("PRESSURE_VESSEL_FILESYSTEMS_RO",),
	)
	assert rValidXdgBadHost.returncode == 0, rValidXdgBadHost.stderr
	outValidXdg = json.loads(rValidXdgBadHost.stdout)
	assert outValidXdg["WINE_HOST_XDG_RUNTIME_DIR"] == str(validXdg)
	assert str(validXdg / "linda") in (outValidXdg["PV_RO"] or "").split(":")


def test_win32PrefixArchDetectionRaceAndSelfHeal(tmp_path: Path) -> None:
	"""Verify win32 arch detection beats stray syswow64, discovery waits for system.reg, and staging self-heals."""
	_ensureSourceOnPath()
	from unittest import mock

	from linuxPlatform.wine import discovery, paths, setup

	# 1. system.reg #arch=win32 takes precedence over a stray syswow64 directory
	polluted = tmp_path / "polluted-win32"
	sys32 = polluted / "drive_c" / "windows" / "system32"
	syswow64 = polluted / "drive_c" / "windows" / "syswow64"
	sys32.mkdir(parents=True)
	syswow64.mkdir(parents=True)
	(polluted / "system.reg").write_text(
		"WINE REGISTRY Version 2\n;; All keys relative to \\\\Machine\n\n#arch=win32\n",
		encoding="utf-8",
	)
	assert setup.detectPrefixArch(polluted) == "win32"

	# 2. 32-bit ELF runnerBin and env={"WINEARCH": "win32"} fallbacks work without #arch=
	noArch = tmp_path / "no-arch-header"
	(noArch / "drive_c" / "windows" / "system32").mkdir(parents=True)
	(noArch / "system.reg").write_text("WINE REGISTRY Version 2\n", encoding="utf-8")
	fakeElf32 = tmp_path / "wineserver32"
	fakeElf32.write_bytes(b"\x7fELF\x01" + b"\x00" * 16)
	fakeElf32.chmod(0o755)
	fakeElf64 = tmp_path / "wineserver64"
	fakeElf64.write_bytes(b"\x7fELF\x02" + b"\x00" * 16)
	fakeElf64.chmod(0o755)
	assert setup.isElf32Binary(fakeElf32) is True
	assert setup.isElf32Binary(fakeElf64) is False
	assert setup.detectPrefixArch(noArch, runnerBin=fakeElf32) == "win32"
	assert setup.detectPrefixArch(noArch, runnerBin=fakeElf64) == "win64"
	assert setup.detectPrefixArch(noArch, env={"WINEARCH": "win32"}) == "win32"

	# 3. _discoverPrefixes waits while system32 is empty without system.reg/syswow64 (no wineboot race),
	#    then immediately detects win32 once system32/kernel32.dll (PE32) lands even before system.reg flushes
	booting = tmp_path / "booting-win32"
	(booting / "drive_c" / "windows" / "system32").mkdir(parents=True)
	fakeWine = tmp_path / "wine"
	fakeWine.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
	fakeWine.chmod(0o755)
	fakeServer = mock.MagicMock()
	fakeServer.infoPath = str(tmp_path / "wine-bridge.json")
	disc = discovery.WinePrefixDiscovery(fakeServer)
	wsEntry = discovery._ProcEntry(
		pid=61001,
		comm="wineserver",
		exe=str(fakeElf32),
		cmdline=[str(fakeElf32)],
		env={"WINEPREFIX": str(booting), "WINELOADER": str(fakeWine)},
		isWineserver=True,
		lindaExe=None,
		mntNs=disc._selfMntNs,
		envReadable=True,
	)
	clientEntry = discovery._ProcEntry(
		pid=61002,
		comm="notepad.exe",
		exe=str(fakeWine),
		cmdline=["C:\\windows\\notepad.exe"],
		env={"WINEPREFIX": str(booting), "WINELOADER": str(fakeWine)},
		isWineserver=False,
		lindaExe=None,
		mntNs=disc._selfMntNs,
		envReadable=True,
	)
	with (
		mock.patch.object(disc, "_scanProc", return_value=[wsEntry, clientEntry]),
		mock.patch("linuxPlatform.wine.discovery._liveWineServerSocketStats", return_value=(set(), {})),
		mock.patch("linuxPlatform.wine.discovery._activeWindowPid", return_value=None),
	):
		assert disc._discoverPrefixes() == []

	# Once a 32-bit PE kernel32.dll exists (before system.reg is flushed), discovery resolves arch="win32"
	assets = paths.resolveWineAssets()
	assert assets is not None
	dll64Bytes = assets.controllerDll64.read_bytes()
	unsuffixed64Bytes = assets.unsuffixedControllerDll64.read_bytes()
	dll32Bytes = assets.controllerDll32.read_bytes()
	unsuffixed32Bytes = assets.unsuffixedControllerDll32.read_bytes()
	(booting / "drive_c" / "windows" / "system32" / "kernel32.dll").write_bytes(dll32Bytes)
	with (
		mock.patch.object(disc, "_scanProc", return_value=[wsEntry, clientEntry]),
		mock.patch("linuxPlatform.wine.discovery._liveWineServerSocketStats", return_value=(set(), {})),
		mock.patch("linuxPlatform.wine.discovery._activeWindowPid", return_value=None),
	):
		discovered = disc._discoverPrefixes()
	assert len(discovered) == 1
	assert discovered[0].arch == "win32"

	# 4. _stageControllerDlls on win32 self-heals Linda's wrongly-staged 64-bit shims & empty syswow64
	(sys32 / "nvdaControllerClient64.dll").write_bytes(dll64Bytes)
	(sys32 / "nvdaControllerClient.dll").write_bytes(unsuffixed64Bytes)
	(syswow64 / "nvdaControllerClient32.dll").write_bytes(dll32Bytes)
	(syswow64 / "nvdaControllerClient.dll").write_bytes(unsuffixed32Bytes)

	disc._stageControllerDlls(polluted, os.path.realpath(polluted), "win32", assets)
	assert not (sys32 / "nvdaControllerClient64.dll").exists()
	assert (sys32 / "nvdaControllerClient32.dll").read_bytes() == dll32Bytes
	assert (sys32 / "nvdaControllerClient.dll").read_bytes() == unsuffixed32Bytes
	assert not syswow64.exists()

	# Third-party files in syswow64 are preserved when cleaning up Linda shims
	syswow64.mkdir()
	thirdParty = syswow64 / "custom_third_party.dll"
	thirdParty.write_bytes(b"not-linda")
	(syswow64 / "nvdaControllerClient32.dll").write_bytes(dll32Bytes)
	disc._stageControllerDlls(polluted, os.path.realpath(polluted), "win32", assets)
	assert not (syswow64 / "nvdaControllerClient32.dll").exists()
	assert thirdParty.read_bytes() == b"not-linda"
	assert syswow64.is_dir()


def test_protonServicesAndSetupWineExitWineserverCleanly(
	tmp_path: Path,
	seamlessApps: SeamlessApps,
) -> None:
	"""SERVICE_AUTO_START (with helper32) must not keep wineserver alive once user Wine apps exit,
	and --setup-wine / --unsetup-wine must not leave a host wineserver running (issue #107)."""
	_ensureSourceOnPath()
	from linuxPlatform.wine import setup

	d = tmp_path / "svc-exit"
	d.mkdir()
	prefix = tmp_path / "proton-svc-pfx"
	stateHome = tmp_path / "xdg-state"
	stateHome.mkdir()
	brailleFile = d / "braille.jsonl"
	statusPath = d / "status.json"
	hooks = _prepareHooksDir(d / "hooks")

	# 1. --setup-wine on a cold prefix must leave NO live wineserver behind (without manual -k).
	rSetup = _runCli(
		["--setup-wine", "--wine-prefix", str(prefix), "--json"],
		env={**WINE_ENV_DEFAULTS, "XDG_STATE_HOME": str(stateHome)},
	)
	assert rSetup.returncode == 0, rSetup.stderr
	assert json.loads(rSetup.stdout)["ok"] is True
	assert not setup._prefixHasLiveWineserver(prefix), "--setup-wine left wineserver running on host"

	wineEnv = {**os.environ, **WINE_ENV_DEFAULTS, "WINEPREFIX": str(prefix)}
	with _desktopSession(d) as desktop:
		nvda = desktop.startNVDA(
			SESSION_CONFIG,
			env={
				"XDG_STATE_HOME": str(stateHome),
				"LINDA_WINE_DISABLE_DISCOVERY": "1",
				"LINDA_TEST_HOOKS_DIR": str(hooks),
				"LINDA_BRAILLE_FILE": str(brailleFile),
				"LINDA_SEAMLESS_STATUS": str(statusPath),
			},
		)
		uiProc: subprocess.Popen | None = None
		try:
			mirrored = prefix / "drive_c" / "ProgramData" / "Linda" / "wine-bridge.json"
			deadline = time.monotonic() + 15.0
			while not mirrored.is_file() and time.monotonic() < deadline:
				time.sleep(0.1)
			assert mirrored.is_file()

			# 2. Simulate Steam's per-launch install-script step: launch a user app so
			#    SERVICE_AUTO_START starts LindaWineBridge (+ helper32) and LindaNcalrpcHost,
			#    confirm bridge64 actually connects to Linda and Tolk-style sentinel detection
			#    (FindWindowW(L"wxWindowClassNR", L"NVDA") + SPI_GETSCREENREADER) works from
			#    both 32-bit and 64-bit processes, then exit the user app and assert
			#    `wineserver -w` completes cleanly WITHOUT `wineserver -k`.
			uiProc = subprocess.Popen(
				["wine", str(seamlessApps.win32_64)],
				env=wineEnv,
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
			)
			_waitForBridgeSession(statusPath, minCount=1, timeout=30.0)
			for probeExe in (seamlessApps.sentinel_32, seamlessApps.sentinel_64):
				probeOut = d / f"{probeExe.stem}.txt"
				deadline = time.monotonic() + 20.0
				seen = ""
				while time.monotonic() < deadline:
					subprocess.run(
						["wine", str(probeExe), str(probeOut)],
						env=wineEnv,
						stdin=subprocess.DEVNULL,
						stdout=subprocess.DEVNULL,
						stderr=subprocess.DEVNULL,
						timeout=20.0,
						check=False,
					)
					if probeOut.is_file():
						seen = probeOut.read_text(encoding="utf-8", errors="replace").strip()
						if seen == "hwnd=1 sr=1":
							break
					time.sleep(0.3)
				assert seen == "hwnd=1 sr=1", f"{probeExe.name} under --setup-wine saw {seen!r}"
			_stopProc(uiProc)
			uiProc = None

			wsWait = subprocess.run(
				["wineserver", "-w"],
				env=wineEnv,
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
				timeout=20.0,
				check=False,
			)
			assert wsWait.returncode == 0
			assert not setup._prefixHasLiveWineserver(prefix), (
				"wineserver stayed alive after user app exited (helper32/service deadlock)"
			)
		finally:
			_stopProc(uiProc)
			_killWineserver(prefix)
			desktop.close()
			nvda.assertClean()

	# 3. --unsetup-wine on a cold prefix must also leave NO live wineserver behind.
	rUn = _runCli(
		["--unsetup-wine", "--wine-prefix", str(prefix), "--json"],
		env={**WINE_ENV_DEFAULTS, "XDG_STATE_HOME": str(stateHome)},
	)
	assert rUn.returncode == 0, rUn.stderr
	assert not setup._prefixHasLiveWineserver(prefix), "--unsetup-wine left wineserver running on host"


def test_wineExecProtonRemoteDebugWithoutSetupWine(
	tmp_path: Path,
	seamlessApps: SeamlessApps,
) -> None:
	"""`linda --wine-exec %command%` alone (without --setup-wine) stages binaries/shims and sets
	PROTON_REMOTE_DEBUG_CMD so Proton activates both ncalrpc host and bridge inside pressure-vessel,
	and exits wineserver cleanly when the game terminates (issue #107)."""
	_ensureSourceOnPath()
	from linuxPlatform.wine import setup

	d = tmp_path / "pv-exec-only"
	d.mkdir()
	# Deliberately include a space in the prefix path to exercise shlex quoting of PROTON_REMOTE_DEBUG_CMD.
	prefix = tmp_path / "Proton Game Prefix"
	stateHome = tmp_path / "xdg-state-exec"
	stateHome.mkdir()
	containerRuntimeDir = tmp_path / "container-xdg-empty"
	containerRuntimeDir.mkdir(mode=0o700)
	hostXdg = os.environ.get("XDG_RUNTIME_DIR", "")
	waylandDisplay = os.environ.get("WAYLAND_DISPLAY", "")
	if hostXdg and waylandDisplay and not os.path.isabs(waylandDisplay):
		hostWaylandSock = Path(hostXdg) / waylandDisplay
		if hostWaylandSock.exists():
			(containerRuntimeDir / waylandDisplay).symlink_to(hostWaylandSock)

	# Initialize a bare prefix with wineboot (NO --setup-wine, NO registered services!).
	baseEnv = {**os.environ, **WINE_ENV_DEFAULTS, "WINEPREFIX": str(prefix)}
	subprocess.run(
		["wine", "wineboot", "--init"],
		env=baseEnv,
		stdin=subprocess.DEVNULL,
		stdout=subprocess.DEVNULL,
		stderr=subprocess.DEVNULL,
		timeout=90.0,
		check=True,
	)
	subprocess.run(
		["wineserver", "-w"],
		env=baseEnv,
		stdin=subprocess.DEVNULL,
		stdout=subprocess.DEVNULL,
		stderr=subprocess.DEVNULL,
		timeout=20.0,
		check=False,
	)
	assert "LindaNcalrpcHost" not in (prefix / "system.reg").read_text(encoding="utf-8", errors="replace")

	brailleFile = d / "braille.jsonl"
	statusPath = d / "status.json"
	hooks = _prepareHooksDir(d / "hooks")
	outFile = d / "ctlr-out.txt"

	# Simulated Valve Proton launcher inside pressure-vessel:
	# - swaps XDG_RUNTIME_DIR to empty container dir (isolation)
	# - parses PROTON_REMOTE_DEBUG_CMD with shlex.split and runs `[wine] + cmd` (matching Valve's proton)
	# - runs a 32-bit game calling nvdaControllerClient32.dll (like Skullgirls / Tolk)
	# - waits for wineserver -w to exit cleanly on its own
	protonSim = d / "proton-sim.py"
	protonSim.write_text(
		"import json, os, shlex, subprocess, sys, time\n"
		"debug_cmd = os.environ.get('PROTON_REMOTE_DEBUG_CMD', '')\n"
		"assert debug_cmd, 'PROTON_REMOTE_DEBUG_CMD was not set by --wine-exec'\n"
		"parts = shlex.split(debug_cmd)\n"
		"assert os.path.isabs(parts[0]) and os.path.isfile(parts[0]), parts\n"
		"assert '--system' in parts and '--with-ncalrpc' in parts, parts\n"
		f"os.environ['XDG_RUNTIME_DIR'] = {json.dumps(str(containerRuntimeDir))}\n"
		"os.environ.pop('LINDA_WINE_BRIDGE_INFO', None)\n"
		"remote = subprocess.Popen(['wine'] + parts, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)\n"
		"try:\n"
		"    # Keep a user Win32 app alive (as steam.exe + game does) while helpers connect\n"
		"    ui = subprocess.Popen(['wine', sys.argv[1]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
		"    try:\n"
		"        status_path = sys.argv[4]\n"
		"        deadline = time.monotonic() + 25.0\n"
		"        bridge_connected = False\n"
		"        while time.monotonic() < deadline:\n"
		"            try:\n"
		"                data = json.loads(open(status_path, encoding='utf-8').read())\n"
		"                if any(s.get('exeName', '').lower() == 'linda_wine_bridge64.exe' for s in data.get('sessions', [])):\n"
		"                    bridge_connected = True\n"
		"                    break\n"
		"            except (OSError, ValueError):\n"
		"                pass\n"
		"            if remote.poll() is not None:\n"
		"                break\n"
		"            time.sleep(0.2)\n"
		"        assert bridge_connected, f'bridge64 did not connect; remote rc={remote.poll()} out={remote.communicate(timeout=2) if remote.poll() is not None else None}'\n"
		"        # Verify Tolk-style NVDA sentinel detection (FindWindowW(wxWindowClassNR, NVDA) + SPI_GETSCREENREADER)\n"
		"        sentinel_out = sys.argv[6]\n"
		"        deadline = time.monotonic() + 20.0\n"
		"        sentinel_seen = ''\n"
		"        while time.monotonic() < deadline:\n"
		"            subprocess.run(\n"
		"                ['wine', sys.argv[5], sentinel_out],\n"
		"                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
		"                timeout=20.0, check=False,\n"
		"            )\n"
		"            if os.path.isfile(sentinel_out):\n"
		"                sentinel_seen = open(sentinel_out, encoding='utf-8').read().strip()\n"
		"                if sentinel_seen == 'hwnd=1 sr=1':\n"
		"                    break\n"
		"            time.sleep(0.3)\n"
		"        assert sentinel_seen == 'hwnd=1 sr=1', f'sentinel probe in Proton saw {sentinel_seen!r}'\n"
		"        # Run bundled 32-bit controller client (upstream-style DLL calling ncalrpc, like Skullgirls/Tolk)\n"
		"        deadline = time.monotonic() + 25.0\n"
		"        rc = 1\n"
		"        while time.monotonic() < deadline:\n"
		"            res = subprocess.run(\n"
		"                ['wine', sys.argv[2], 'nvdaControllerClient32.dll', 'Proton launch ok', 'Proton launch braille', sys.argv[3]],\n"
		"                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
		"                timeout=30.0, check=False,\n"
		"            )\n"
		"            rc = res.returncode\n"
		"            if rc == 0:\n"
		"                break\n"
		"            time.sleep(0.5)\n"
		"        assert rc == 0, f'bundled ctlr_32 failed with rc={rc}'\n"
		"    finally:\n"
		"        ui.terminate()\n"
		"        try:\n"
		"            ui.wait(timeout=5)\n"
		"        except subprocess.TimeoutExpired:\n"
		"            ui.kill()\n"
		"            ui.wait(timeout=5)\n"
		"finally:\n"
		"    remote.terminate()\n"
		"    try:\n"
		"        remote.wait(timeout=5)\n"
		"    except subprocess.TimeoutExpired:\n"
		"        remote.kill()\n"
		"        remote.wait(timeout=5)\n"
		"ws = subprocess.run(['wineserver', '-w'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20.0, check=False)\n"
		"assert ws.returncode == 0, f'wineserver -w returned {ws.returncode}'\n",
		encoding="utf-8",
	)

	with _desktopSession(d) as desktop:
		nvda = desktop.startNVDA(
			SESSION_CONFIG,
			env={
				"XDG_STATE_HOME": str(stateHome),
				"LINDA_WINE_DISABLE_DISCOVERY": "1",
				"LINDA_TEST_HOOKS_DIR": str(hooks),
				"LINDA_BRAILLE_FILE": str(brailleFile),
				"LINDA_SEAMLESS_STATUS": str(statusPath),
			},
		)
		try:
			_waitForBridgeSession(statusPath, minCount=0, timeout=15.0)
			mark = desktop.mark()
			bundledCtlr32 = seamlessApps.bundled_32_dir / seamlessApps.ctlr_32.name
			res = subprocess.run(
				[
					sys.executable,
					"-I",
					"-B",
					str(harness.LAUNCHER),
					"--wine-exec",
					"--wine-prefix",
					str(prefix),
					"--",
					sys.executable,
					str(protonSim),
					str(seamlessApps.win32_64),
					str(bundledCtlr32),
					str(outFile),
					str(statusPath),
					str(seamlessApps.sentinel_32),
					str(d / "sentinel-proton.txt"),
				],
				env={
					**os.environ,
					**WINE_ENV_DEFAULTS,
					"XDG_STATE_HOME": str(stateHome),
				},
				stdin=subprocess.DEVNULL,
				capture_output=True,
				text=True,
				timeout=90.0,
				check=False,
			)
			assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
			_waitForSpoken(desktop, "Proton launch ok", since=mark, timeout=15.0)
			_waitForBraille(brailleFile, "Proton launch braille", timeout=15.0)
			nvdaLog = nvda.text("nvda.log")
			assert "linda_wine_bridge64.exe" in nvdaLog, (
				"bridge64 did not connect via PROTON_REMOTE_DEBUG_CMD"
			)
			assert "linda_ncalrpc_host64.exe" in nvdaLog, (
				"ncalrpc_host64 did not connect via PROTON_REMOTE_DEBUG_CMD"
			)
			assert not setup._prefixHasLiveWineserver(prefix), (
				"wineserver stayed alive after --wine-exec Proton run exited"
			)
		finally:
			_killWineserver(prefix)
			desktop.close()
			nvda.assertClean()


def test_nvdaSentinelWindowTracksHostLifecycle(
	tmp_path: Path,
	seamlessApps: SeamlessApps,
) -> None:
	"""linda_ncalrpc_host exposes wxWindowClassNR/'NVDA' and SPI_SETSCREENREADER only while
	host Linda is reachable, creating and removing them as Linda starts and stops (issue #107)."""
	d = tmp_path / "sentinel-life"
	d.mkdir()
	prefix = tmp_path / "sentinel-pfx"
	xdgRun = tmp_path / "sentinel-xdg"
	xdgRun.mkdir(mode=0o700)
	hostXdg = os.environ.get("XDG_RUNTIME_DIR", "")
	waylandDisplay = os.environ.get("WAYLAND_DISPLAY", "")
	if hostXdg and waylandDisplay and not os.path.isabs(waylandDisplay):
		hostWaylandSock = Path(hostXdg) / waylandDisplay
		if hostWaylandSock.exists():
			(xdgRun / waylandDisplay).symlink_to(hostWaylandSock)
	wineBin = _wineBinDir()
	host64 = wineBin / "linda_ncalrpc_host64.exe"
	probeOut = d / "probe.txt"
	wineEnv = {
		**os.environ,
		**WINE_ENV_DEFAULTS,
		"WINEPREFIX": str(prefix),
		"XDG_RUNTIME_DIR": str(xdgRun),
	}
	wineEnv.pop("LINDA_WINE_BRIDGE_INFO", None)

	def _pollSentinel(expected: str, timeout: float = 15.0) -> str:
		deadline = time.monotonic() + timeout
		seen = ""
		while time.monotonic() < deadline:
			probeOut.unlink(missing_ok=True)
			subprocess.run(
				["wine", str(seamlessApps.sentinel_32), str(probeOut)],
				env=wineEnv,
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
				timeout=20.0,
				check=False,
			)
			if probeOut.is_file():
				seen = probeOut.read_text(encoding="utf-8", errors="replace").strip()
				if seen == expected:
					return seen
			time.sleep(0.25)
		return seen

	hostProc = subprocess.Popen(
		["wine", str(host64), "--stdin-eof"],
		env=wineEnv,
		stdin=subprocess.PIPE,
		stdout=subprocess.PIPE,
		stderr=subprocess.PIPE,
		text=True,
		bufsize=1,
	)
	try:
		assert hostProc.stdout is not None
		ready = hostProc.stdout.readline().strip()
		assert ready.startswith("READY "), f"Unexpected host output: {ready!r}"

		# 1. With Linda stopped, neither sentinel window nor SPI_GETSCREENREADER is active.
		assert _pollSentinel("hwnd=0 sr=0", timeout=10.0) == "hwnd=0 sr=0"

		# 2. Once Linda starts, the running host exposes both sentinel window and SPI_GETSCREENREADER.
		with _desktopSession(d) as desktop:
			nvda = desktop.startNVDA(
				SESSION_CONFIG,
				env={
					"XDG_RUNTIME_DIR": str(xdgRun),
					"LINDA_WINE_DISABLE_DISCOVERY": "1",
				},
			)
			try:
				assert _pollSentinel("hwnd=1 sr=1", timeout=20.0) == "hwnd=1 sr=1"
			finally:
				desktop.close()
				nvda.assertClean()

		# 3. After Linda exits, the host tears down the sentinel window and restores SPI_GETSCREENREADER.
		assert _pollSentinel("hwnd=0 sr=0", timeout=15.0) == "hwnd=0 sr=0"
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
		_killWineserver(prefix)


def test_serviceModeExposesSentinelWindowOnInteractiveDesktop(
	tmp_path: Path,
	seamlessApps: SeamlessApps,
) -> None:
	"""linda_ncalrpc_host --service spawns its sentinel on WinSta0\\Default even when the service
	runs on a non-interactive service window station (Type=0x10, as under Proton 11.0 services.exe),
	and still lets wineserver -w exit cleanly once user apps exit (issue #107)."""
	prefix = tmp_path / "svc-sentinel-pfx"
	d = tmp_path / "svc-sentinel-run"
	d.mkdir()
	statusPath = d / "status.json"
	hooks = _prepareHooksDir(d / "hooks")

	rSetup = _runCli(["--setup-wine", str(prefix), "--json"], env=WINE_ENV_DEFAULTS)
	assert rSetup.returncode == 0, rSetup.stderr

	wineEnv = {**os.environ, **WINE_ENV_DEFAULTS, "WINEPREFIX": str(prefix)}
	# Force Type=0x10 (non-interactive service) to ensure services.exe places the service process
	# on __wineservice_winstation instead of WinSta0, matching Proton 11.0's service environment.
	rReg = subprocess.run(
		[
			"wine",
			"reg",
			"add",
			r"HKLM\System\CurrentControlSet\Services\LindaNcalrpcHost",
			"/v",
			"Type",
			"/t",
			"REG_DWORD",
			"/d",
			"16",
			"/f",
		],
		env=wineEnv,
		stdin=subprocess.DEVNULL,
		stdout=subprocess.DEVNULL,
		stderr=subprocess.DEVNULL,
		timeout=30.0,
		check=False,
	)
	assert rReg.returncode == 0, f"reg add failed with rc={rReg.returncode}"
	_killWineserver(prefix)

	probeOut = d / "svc-sentinel-probe.txt"
	with _desktopSession(d) as desktop:
		nvda = desktop.startNVDA(
			SESSION_CONFIG,
			env={
				"LINDA_WINE_DISABLE_DISCOVERY": "1",
				"LINDA_TEST_HOOKS_DIR": str(hooks),
				"LINDA_SEAMLESS_STATUS": str(statusPath),
			},
		)
		uiProc: subprocess.Popen | None = None
		try:
			_waitForBridgeSession(statusPath, minCount=0, timeout=15.0)
			# Start an interactive Wine app so services.exe starts LindaNcalrpcHost --service
			# and keeps the prefix alive while we probe WinSta0\Default.
			uiProc = subprocess.Popen(
				["wine", str(seamlessApps.win32_64)],
				env=wineEnv,
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
			)
			deadline = time.monotonic() + 30.0
			seen = ""
			while time.monotonic() < deadline:
				probeOut.unlink(missing_ok=True)
				subprocess.run(
					["wine", str(seamlessApps.sentinel_32), str(probeOut)],
					env=wineEnv,
					stdin=subprocess.DEVNULL,
					stdout=subprocess.DEVNULL,
					stderr=subprocess.DEVNULL,
					timeout=20.0,
					check=False,
				)
				if probeOut.is_file():
					seen = probeOut.read_text(encoding="utf-8", errors="replace").strip()
					if seen == "hwnd=1 sr=1":
						break
				time.sleep(0.3)
			assert seen == "hwnd=1 sr=1", f"32-bit probe on WinSta0\\Default saw {seen!r}"

			_stopProc(uiProc)
			uiProc = None
			ws = subprocess.run(
				["wineserver", "-w"],
				env=wineEnv,
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
				timeout=20.0,
				check=False,
			)
			assert ws.returncode == 0, f"wineserver -w hung or failed: rc={ws.returncode}"
		finally:
			_stopProc(uiProc)
			_killWineserver(prefix)
			desktop.close()
			nvda.assertClean()


def test_sentinelWindowSurvivesExplorerRestartAndSystemHostLaunch(
	tmp_path: Path,
	seamlessApps: SeamlessApps,
) -> None:
	"""Reproduce Proton's explorer.exe reload sequence (issue #107): when explorer.exe exits and
	restarts after LindaNcalrpcHost --sentinel created its window, a surviving --sentinel must
	notice that the new WinSta0\\Default lacks wxWindowClassNR/'NVDA', hand off cleanly to a fresh
	sentinel on the new explorer.exe desktop, and coexist with linda_ncalrpc_host --system."""
	prefix = tmp_path / "explorer-restart-pfx"
	d = tmp_path / "explorer-restart-run"
	d.mkdir()
	statusPath = d / "status.json"
	hooks = _prepareHooksDir(d / "hooks")

	rSetup = _runCli(["--setup-wine", str(prefix), "--json"], env=WINE_ENV_DEFAULTS)
	assert rSetup.returncode == 0, rSetup.stderr

	wineEnv = {**os.environ, **WINE_ENV_DEFAULTS, "WINEPREFIX": str(prefix)}
	host64 = prefix / "drive_c" / "Program Files" / "Linda" / "linda_ncalrpc_host64.exe"
	assert host64.is_file(), host64

	firstProbeOut = d / "first-probe.txt"
	restartProbeOut = d / "restart-probe.txt"
	with _desktopSession(d) as desktop:
		nvda = desktop.startNVDA(
			SESSION_CONFIG,
			env={
				"LINDA_WINE_DISABLE_DISCOVERY": "1",
				"LINDA_TEST_HOOKS_DIR": str(hooks),
				"LINDA_SEAMLESS_STATUS": str(statusPath),
			},
		)
		uiProc: subprocess.Popen | None = None
		gameSentinelProc: subprocess.Popen | None = None
		try:
			_waitForBridgeSession(statusPath, minCount=0, timeout=15.0)
			# 1. Start an interactive app so LindaNcalrpcHost --service exposes wxWindowClassNR/"NVDA".
			uiProc = subprocess.Popen(
				["wine", str(seamlessApps.win32_64)],
				env=wineEnv,
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
			)
			deadline = time.monotonic() + 30.0
			firstSeen = ""
			while time.monotonic() < deadline:
				firstProbeOut.unlink(missing_ok=True)
				subprocess.run(
					["wine", str(seamlessApps.sentinel_32), str(firstProbeOut)],
					env=wineEnv,
					stdin=subprocess.DEVNULL,
					stdout=subprocess.DEVNULL,
					stderr=subprocess.DEVNULL,
					timeout=20.0,
					check=False,
				)
				if firstProbeOut.is_file():
					firstSeen = firstProbeOut.read_text(encoding="utf-8", errors="replace").strip()
					if firstSeen == "hwnd=1 sr=1":
						break
				time.sleep(0.3)
			assert firstSeen == "hwnd=1 sr=1", f"Initial sentinel probe saw {firstSeen!r}"

			# 2. Simulate Proton replacing explorer.exe mid-startup while launching --system alongside.
			_stopProc(uiProc)
			uiProc = None
			subprocess.run(
				["wine", "taskkill", "/f", "/im", "explorer.exe"],
				env=wineEnv,
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
				timeout=20.0,
				check=False,
			)
			uiProc = subprocess.Popen(
				["wine", str(seamlessApps.win32_64)],
				env=wineEnv,
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
			)
			gameSentinelProc = subprocess.Popen(
				["wine", str(host64), "--system"],
				env=wineEnv,
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
			)

			deadline = time.monotonic() + 30.0
			restartSeen = ""
			while time.monotonic() < deadline:
				restartProbeOut.unlink(missing_ok=True)
				subprocess.run(
					["wine", str(seamlessApps.sentinel_32), str(restartProbeOut)],
					env=wineEnv,
					stdin=subprocess.DEVNULL,
					stdout=subprocess.DEVNULL,
					stderr=subprocess.DEVNULL,
					timeout=20.0,
					check=False,
				)
				if restartProbeOut.is_file():
					restartSeen = restartProbeOut.read_text(encoding="utf-8", errors="replace").strip()
					if restartSeen == "hwnd=1 sr=1":
						break
				time.sleep(0.3)
			assert restartSeen == "hwnd=1 sr=1", f"Post-explorer-restart probe saw {restartSeen!r}"

			_stopProc(uiProc)
			uiProc = None
			_stopProc(gameSentinelProc)
			gameSentinelProc = None
			ws = subprocess.run(
				["wineserver", "-w"],
				env=wineEnv,
				stdin=subprocess.DEVNULL,
				stdout=subprocess.DEVNULL,
				stderr=subprocess.DEVNULL,
				timeout=20.0,
				check=False,
			)
			assert ws.returncode == 0, f"wineserver -w hung or failed: rc={ws.returncode}"
		finally:
			_stopProc(gameSentinelProc)
			_stopProc(uiProc)
			_killWineserver(prefix)
			desktop.close()
			nvda.assertClean()
