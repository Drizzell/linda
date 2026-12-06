"""Regression tests for how linda_wine_bridge64.exe reads objects out of Wine applications.

Each test drives the bridge directly over its RPC session, without Linda, against a small Win32
program built for it.

Run:
	LINDA_RIG_WM=marco nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_wine_bridgeObjects.py
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from test_wine_browse import (  # noqa: F401
	_browseSession,
	_compileFixture,
	_DirectWineBridge,
	wineBrowseBuild,
	wineBrowsePrefix,
)

PROBE_C = r"""
#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <commctrl.h>
#include <ole2.h>
#include <uiautomation.h>
#include <stdio.h>
#include <wchar.h>

static wchar_t g_state_path[MAX_PATH];
static HWND g_main, g_counter, g_combo, g_status, g_slow;
static volatile LONG g_faults = 0;
static LONG g_faults_written = -1;
static LONG g_app_messages = 0;
static LONG g_app_messages_written = -1;
static LONG g_provider_refs_written = -1;

/* A UIA provider that counts its references, the application's own being one */
static volatile LONG g_provider_refs = 1;
static HRESULT STDMETHODCALLTYPE prov_qi(IRawElementProviderSimple *This, REFIID riid, void **ppv) {
	if (IsEqualIID(riid, &IID_IUnknown) || IsEqualIID(riid, &IID_IRawElementProviderSimple)) {
		*ppv = This;
		InterlockedIncrement(&g_provider_refs);
		return S_OK;
	}
	*ppv = NULL;
	return E_NOINTERFACE;
}
static ULONG STDMETHODCALLTYPE prov_addref(IRawElementProviderSimple *This) {
	(void)This;
	return (ULONG)InterlockedIncrement(&g_provider_refs);
}
static ULONG STDMETHODCALLTYPE prov_release(IRawElementProviderSimple *This) {
	(void)This;
	return (ULONG)InterlockedDecrement(&g_provider_refs);
}
static HRESULT STDMETHODCALLTYPE prov_options(IRawElementProviderSimple *This, enum ProviderOptions *ret) {
	(void)This;
	*ret = ProviderOptions_ServerSideProvider;
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE prov_pattern(IRawElementProviderSimple *This, PATTERNID id, IUnknown **ret) {
	(void)This; (void)id;
	*ret = NULL;
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE prov_property(IRawElementProviderSimple *This, PROPERTYID id, VARIANT *ret) {
	(void)This;
	VariantInit(ret);
	if (id == UIA_NamePropertyId) {
		ret->vt = VT_BSTR;
		ret->bstrVal = SysAllocString(L"Slow Provider");
	}
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE prov_host(IRawElementProviderSimple *This, IRawElementProviderSimple **ret) {
	(void)This;
	*ret = NULL;
	return S_OK;
}
static IRawElementProviderSimpleVtbl g_provider_vtbl = {
	prov_qi, prov_addref, prov_release, prov_options, prov_pattern, prov_property, prov_host
};
static IRawElementProviderSimple g_provider = {&g_provider_vtbl};

/* Sees every access violation, those a guarded copy catches as well, before any handler does */
static LONG CALLBACK count_faults(EXCEPTION_POINTERS *ep) {
	if (ep->ExceptionRecord->ExceptionCode == EXCEPTION_ACCESS_VIOLATION) InterlockedIncrement(&g_faults);
	return EXCEPTION_CONTINUE_SEARCH;
}

static void write_state(void) {
	wchar_t tmp[MAX_PATH + 8];
	_snwprintf(tmp, MAX_PATH + 8, L"%ls.tmp", g_state_path);
	tmp[MAX_PATH + 7] = L'\0';
	FILE *f = _wfopen(tmp, L"w");
	if (!f) return;
	fprintf(
		f,
		"{\"main\": %llu, \"counter\": %llu, \"combo\": %llu, \"status\": %llu, \"slow\": %llu, "
		"\"faults\": %ld, \"appMessages\": %ld, \"providerRefs\": %ld}\n",
		(unsigned long long)(ULONG_PTR)g_main, (unsigned long long)(ULONG_PTR)g_counter,
		(unsigned long long)(ULONG_PTR)g_combo, (unsigned long long)(ULONG_PTR)g_status,
		(unsigned long long)(ULONG_PTR)g_slow, g_faults_written, g_app_messages_written, g_provider_refs_written
	);
	fclose(f);
	MoveFileExW(tmp, g_state_path, MOVEFILE_REPLACE_EXISTING);
}

/* A custom control that, as applications may, gives a WM_APP message a meaning of its own */
static LRESULT CALLBACK counter_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_APP + 101) {
		g_app_messages++;
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

/* Answers for its UIA provider later than the bridge waits for the answer */
static LRESULT CALLBACK slow_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_GETOBJECT && (LONG)lp == UiaRootObjectId) {
		Sleep(400);
		return UiaReturnRawElementProvider(hwnd, wp, lp, &g_provider);
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

static LRESULT CALLBACK main_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_MEASUREITEM) {
		((MEASUREITEMSTRUCT *)lp)->itemHeight = 20;
		return TRUE;
	}
	if (msg == WM_TIMER) {
		LONG faults = InterlockedCompareExchange(&g_faults, 0, 0);
		LONG refs = InterlockedCompareExchange(&g_provider_refs, 0, 0);
		if (faults != g_faults_written || g_app_messages != g_app_messages_written ||
			refs != g_provider_refs_written) {
			g_faults_written = faults;
			g_app_messages_written = g_app_messages;
			g_provider_refs_written = refs;
			write_state();
		}
		return 0;
	}
	if (msg == WM_DESTROY) {
		PostQuitMessage(0);
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

int WINAPI wWinMain(HINSTANCE inst, HINSTANCE prev, LPWSTR cmd, int show) {
	(void)prev; (void)show;
	wcsncpy(g_state_path, cmd, MAX_PATH - 1);
	AddVectoredExceptionHandler(1, count_faults);
	INITCOMMONCONTROLSEX icc = {sizeof(icc), ICC_BAR_CLASSES | ICC_STANDARD_CLASSES};
	InitCommonControlsEx(&icc);

	WNDCLASSW wc = {0};
	wc.lpfnWndProc = main_proc;
	wc.hInstance = inst;
	wc.lpszClassName = L"LindaBridgeProbe";
	RegisterClassW(&wc);
	WNDCLASSW cwc = {0};
	cwc.lpfnWndProc = counter_proc;
	cwc.hInstance = inst;
	cwc.lpszClassName = L"LindaAppMessageUser";
	RegisterClassW(&cwc);
	WNDCLASSW swc = {0};
	swc.lpfnWndProc = slow_proc;
	swc.hInstance = inst;
	swc.lpszClassName = L"LindaSlowUiaHost";
	RegisterClassW(&swc);

	g_main = CreateWindowExW(
		0, L"LindaBridgeProbe", L"Bridge Probe", WS_OVERLAPPEDWINDOW | WS_VISIBLE,
		60, 60, 480, 320, NULL, NULL, inst, NULL
	);
	g_counter = CreateWindowExW(
		0, L"LindaAppMessageUser", L"Counter", WS_CHILD | WS_VISIBLE, 10, 10, 120, 24, g_main, NULL, inst, NULL
	);
	g_slow = CreateWindowExW(
		0, L"LindaSlowUiaHost", L"Slow", WS_CHILD | WS_VISIBLE, 140, 10, 120, 24, g_main, NULL, inst, NULL
	);

	/* Owner-drawn without CBS_HASSTRINGS: the items are data, here the bytes of the text "ABCD" */
	g_combo = CreateWindowExW(
		0, L"ComboBox", L"", WS_CHILD | WS_VISIBLE | CBS_DROPDOWNLIST | CBS_OWNERDRAWFIXED,
		10, 50, 200, 120, g_main, (HMENU)102, inst, NULL
	);
	ULONG_PTR item = (ULONG_PTR)0x0044004300420041ULL;
	SendMessageW(g_combo, CB_ADDSTRING, 0, (LPARAM)item);
	SendMessageW(g_combo, CB_SETCURSEL, 0, 0);

	/* A status bar part longer than a page of UTF-16 */
	g_status = CreateWindowExW(0, STATUSCLASSNAMEW, L"", WS_CHILD | WS_VISIBLE, 0, 0, 0, 0, g_main, NULL, inst, NULL);
	static wchar_t long_text[3001];
	wcscpy(long_text, L"Status ");
	for (int i = 7; i < 3000; ++i) long_text[i] = L'x';
	long_text[3000] = L'\0';
	SendMessageW(g_status, SB_SETTEXTW, 0, (LPARAM)long_text);

	SetTimer(g_main, 1, 50, NULL);
	MSG msg;
	while (GetMessageW(&msg, NULL, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}
	return 0;
}
"""


@pytest.fixture(scope="module")
def probeExe(tmp_path_factory: pytest.TempPathFactory) -> Path:
	outDir = tmp_path_factory.mktemp("wine-bridge-probe")
	return _compileFixture(
		PROBE_C,
		outDir / "bridge_probe64.exe",
		"x64",
		cpp=False,
		extraLibs=[
			"-luser32",
			"-lgdi32",
			"-lcomctl32",
			"-lole32",
			"-loleaut32",
			"-luuid",
			"-luiautomationcore",
		],
	)


def _winPath(path: Path) -> str:
	return "Z:" + str(path).replace("/", "\\")


def _readState(path: Path, timeout: float = 20.0) -> dict[str, Any]:
	deadline = time.monotonic() + timeout
	while time.monotonic() < deadline:
		try:
			return json.loads(path.read_text(encoding="utf-8"))
		except (FileNotFoundError, json.JSONDecodeError):
			time.sleep(0.05)
	raise AssertionError(f"{path} was not written")


def _settledState(path: Path) -> dict[str, Any]:
	# The probe writes its counts every 50 ms.
	time.sleep(0.5)
	return _readState(path)


def _settledFaults(path: Path) -> int:
	return int(_settledState(path)["faults"])


def _objectProps(sess: Any, hwnd: int) -> dict[str, Any]:
	return sess.call("a11y.getObjectProps", {"id": f"w:{hwnd:x}:-4:0"}, timeout=10.0)["snapshot"]


def test_win32ControlsReadWithoutCorruptingTheApplication(
	tmp_path: Path,
	wineBrowsePrefix: Path,  # noqa: F811
	wineBrowseBuild: Path,  # noqa: F811
	probeExe: Path,
) -> None:
	statePath = tmp_path / "probe-state.json"
	with _browseSession(tmp_path / "desktop"):
		bridge = _DirectWineBridge(tmp_path, wineBrowsePrefix, wineBrowseBuild)
		try:
			sess = bridge.waitSession()
			app = bridge.spawn(probeExe, _winPath(statePath))
			state = _readState(statePath)

			# The selected item of an owner-drawn combobox without strings is data, not text, and is
			# not spoken as text.
			combo = _objectProps(sess, state["combo"])
			assert combo["role"] == "COMBOBOX"
			assert not combo.get("value"), combo.get("value")

			# Asking a custom control for its UIA provider sends it no message it could take for one of
			# its own.
			counter = _objectProps(sess, state["counter"])
			assert counter["hwnd"] == state["counter"]
			assert _settledState(statePath)["appMessages"] == 0

			# A provider the application hands over after the bridge has stopped waiting for it is
			# released, not left marshalled with a reference on it.
			assert _settledState(statePath)["providerRefs"] == 1
			_objectProps(sess, state["slow"])
			deadline = time.monotonic() + 5.0
			while _settledState(statePath)["providerRefs"] != 1:
				assert time.monotonic() < deadline, _readState(statePath)["providerRefs"]
			# A status bar part longer than a page is read without the application being made to write
			# past the buffer the bridge lends it, which Wine's guarded copy survives as a fault.
			faults = _settledFaults(statePath)
			status = _objectProps(sess, state["status"])
			assert status["role"] == "STATUSBAR"
			assert (status.get("value") or "").startswith("Status xxxx"), status.get("value")
			assert _settledFaults(statePath) == faults

			assert app.poll() is None, "the probe application ended"
		finally:
			bridge.close()
