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
#include <stdio.h>
#include <wchar.h>

static wchar_t g_state_path[MAX_PATH];
static HWND g_main, g_combo;

static void write_state(void) {
	wchar_t tmp[MAX_PATH + 8];
	_snwprintf(tmp, MAX_PATH + 8, L"%ls.tmp", g_state_path);
	tmp[MAX_PATH + 7] = L'\0';
	FILE *f = _wfopen(tmp, L"w");
	if (!f) return;
	fprintf(
		f,
		"{\"main\": %llu, \"combo\": %llu}\n",
		(unsigned long long)(ULONG_PTR)g_main, (unsigned long long)(ULONG_PTR)g_combo
	);
	fclose(f);
	MoveFileExW(tmp, g_state_path, MOVEFILE_REPLACE_EXISTING);
}

static LRESULT CALLBACK main_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_MEASUREITEM) {
		((MEASUREITEMSTRUCT *)lp)->itemHeight = 20;
		return TRUE;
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
	INITCOMMONCONTROLSEX icc = {sizeof(icc), ICC_STANDARD_CLASSES};
	InitCommonControlsEx(&icc);

	WNDCLASSW wc = {0};
	wc.lpfnWndProc = main_proc;
	wc.hInstance = inst;
	wc.lpszClassName = L"LindaBridgeProbe";
	RegisterClassW(&wc);

	g_main = CreateWindowExW(
		0, L"LindaBridgeProbe", L"Bridge Probe", WS_OVERLAPPEDWINDOW | WS_VISIBLE,
		60, 60, 480, 320, NULL, NULL, inst, NULL
	);

	/* Owner-drawn without CBS_HASSTRINGS: the items are data, here the bytes of the text "ABCD" */
	g_combo = CreateWindowExW(
		0, L"ComboBox", L"", WS_CHILD | WS_VISIBLE | CBS_DROPDOWNLIST | CBS_OWNERDRAWFIXED,
		10, 50, 200, 120, g_main, (HMENU)102, inst, NULL
	);
	ULONG_PTR item = (ULONG_PTR)0x0044004300420041ULL;
	SendMessageW(g_combo, CB_ADDSTRING, 0, (LPARAM)item);
	SendMessageW(g_combo, CB_SETCURSEL, 0, 0);

	write_state();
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
		extraLibs=["-luser32", "-lgdi32", "-lcomctl32"],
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

			assert app.poll() is None, "the probe application ended"
		finally:
			bridge.close()
