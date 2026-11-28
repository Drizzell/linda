"""Tier 2 boundary, corner-case, and error-handling E2E tests for Wine a11y (F6–F11)."""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

import desktopSession
import harness
import pytest

from . import build_apps
from .build_apps import Toolchain, WineBins
from .wine_session import WineApp, WineAppError, WineDesktop, build_wine_env, flush_wineserver

SESSION_CONFIG = harness.HERE / "fixtures" / "sessionConfig" / "nvda.ini"
FREEZE_RECORD = "Recovered from freeze"
STARTUP_TIMEOUT = 60.0
STEP_TIMEOUT = 8.0
SECRET_MARKER = "HunterSec9"


def _activate_foreground(app: WineApp, timeout: float = 5.0) -> None:
	app.activate(timeout=timeout)
	deadline = time.monotonic() + timeout
	while time.monotonic() < deadline:
		if app.cmd("is_foreground", timeout=2.0) == "1":
			return
		time.sleep(0.05)
	raise AssertionError(f"App {app.command} did not reach foreground within {timeout} s")


def _wait_fragments(
	desktop: WineDesktop,
	*fragments: str,
	since: int,
	timeout: float = STEP_TIMEOUT,
) -> list[str]:
	deadline = time.monotonic() + timeout
	while True:
		spoken = desktop.spoken_since(since)
		idx = 0
		for text in spoken:
			pos = 0
			while idx < len(fragments):
				found = text.find(fragments[idx], pos)
				if found == -1:
					break
				pos = found + len(fragments[idx])
				idx += 1
		if idx == len(fragments):
			return spoken
		if time.monotonic() >= deadline:
			raise AssertionError(f"Timed out waiting for fragments {fragments!r}; spoken={spoken!r}")
		time.sleep(0.05)


def _step_fragment(desktop: WineDesktop, chord: str, *fragments: str, timeout: float = STEP_TIMEOUT) -> int:
	mark = desktop.mark()
	desktop.press(chord)
	_wait_fragments(desktop, *fragments, since=mark, timeout=timeout)
	return mark


def _compile_cxx_pe(
	toolchain: Toolchain,
	out_dir: Path,
	name: str,
	source: str,
	libs: tuple[str, ...] = ("-luser32", "-lkernel32"),
) -> Path:
	arch = toolchain.mingw64
	assert arch is not None, "64-bit MinGW toolchain is required"
	src_path = out_dir / f"{name}.cpp"
	exe_path = out_dir / f"{name}.exe"
	src_path.write_text(source, encoding="utf-8")
	inc_flags = ["-isystem", str(arch.mcf_inc)] if arch.mcf_inc is not None else []
	cmd = [
		str(arch.gxx),
		"-std=c++17",
		"-O2",
		"-Wall",
		"-Wextra",
		"-mconsole",
		"-municode",
		"-static",
		*inc_flags,
		f"-L{arch.mcf_lib}",
		f"-I{build_apps.APPS_DIR}",
		str(src_path),
		"-o",
		str(exe_path),
		*libs,
	]
	proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
	assert proc.returncode == 0, f"Compile failed: {' '.join(cmd)}\n{proc.stdout}\n{proc.stderr}"
	return exe_path


def _close_and_check(
	desktop: WineDesktop,
	launch: harness.Launch,
	*,
	ignoring: tuple[str, ...] = (),
	secret_markers: tuple[str, ...] = (),
) -> None:
	desktop.close()
	desktop.assert_clean(
		launch,
		ignoring=ignoring,
		log_names=("nvda.log",),
		secret_markers=secret_markers,
	)


# ---------------------------------------------------------------------------
# F6: Cross-Bitness WinEvent Streaming (Tier 2)
# ---------------------------------------------------------------------------


def test_rapidFocusChurnSettlesOnFinalControl(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F6-01: 50 rapid programmatic focus switches settle cleanly on final control."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	for i in range(49):
		app.cmd("focus button" if i % 2 == 0 else "focus checkbox")
	app.cmd("focus trackbar")
	_wait_fragments(wine_desktop, "Volume", "slider", "50", since=mark, timeout=10.0)
	assert FREEZE_RECORD not in launch.text("nvda.log")

	_close_and_check(wine_desktop, launch)


def test_hungWin32WindowDoesNotFreezeLinda(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	"""T2-F6-02: Hung Wine GUI thread (8 s Sleep) does not freeze Linda on Alt+Tab."""
	other_prefix = tmp_path / "other_prefix"
	shutil.copytree(wine_prefix, other_prefix, symlinks=True)
	try:
		other = wine_desktop.start_app(
			wine_bins.uia_controls_64,
			prefix=other_prefix,
			title="UIA Controls Test App",
		)
		hung = wine_desktop.start_app(
			wine_bins.win32_msaa_64,
			prefix=wine_prefix,
			title="Win32 MSAA Test App",
		)
		_activate_foreground(other)
		launch = wine_desktop.start_nvda(SESSION_CONFIG)
		_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit", since=0, timeout=STARTUP_TIMEOUT)

		mark_hung = wine_desktop.mark()
		_activate_foreground(hung)
		_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=mark_hung, timeout=10.0)

		hung.cmd("hung 8000")
		t0 = time.monotonic()
		mark = wine_desktop.mark()
		_activate_foreground(other)
		_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit", since=mark, timeout=3.0)
		assert time.monotonic() - t0 < 3.0
		assert FREEZE_RECORD not in launch.text("nvda.log")

		_close_and_check(wine_desktop, launch)
	finally:
		flush_wineserver(wine_desktop.toolchain, other_prefix, timeout=10.0, kill_on_timeout=True)


def test_appCrashMidFocusRestoresDesktopOrNextWindow(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F6-03: SIGKILL on focused Wine app cleans up and announces remaining window."""
	back = wine_desktop.start_app(
		wine_bins.uia_controls_64,
		prefix=wine_prefix,
		title="UIA Controls Test App",
	)
	front = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(front)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	front.cmd("modal")
	time.sleep(0.3)
	mark = wine_desktop.mark()
	front.process.kill()
	front.process.wait(timeout=5.0)
	_activate_foreground(back)
	_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit", since=mark, timeout=10.0)

	_close_and_check(wine_desktop, launch)


def test_hiddenOffscreenAndDisabledControlsHandled(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	"""T2-F6-04: Disabled controls announce unavailable and invisible controls are skipped."""
	src = r"""
#include "common.h"
static HWND g_hwnd = nullptr;
static const std::string &on_cmd(const std::string &line, bool &quit, void *) {
	static std::string r;
	std::string cmd, arg;
	e2e::split_command(line, cmd, arg);
	if (cmd == "ping") r = "OK";
	else if (cmd == "is_foreground") r = (GetForegroundWindow() == g_hwnd) ? "OK 1" : "OK 0";
	else if (cmd == "quit") { quit = true; r = "OK"; }
	else r = "ERR unknown";
	return r;
}
static LRESULT CALLBACK wp(HWND h, UINT m, WPARAM w, LPARAM l) {
	if (m == WM_CREATE) {
		HINSTANCE hi = GetModuleHandleW(nullptr);
		HWND b1 = CreateWindowExW(0, L"BUTTON", L"Visible First",
			WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON, 10, 10, 120, 26, h, (HMENU)1, hi, nullptr);
		CreateWindowExW(0, L"BUTTON", L"Hidden Secret",
			WS_CHILD | BS_PUSHBUTTON, 10, 45, 120, 26, h, (HMENU)2, hi, nullptr);
		CreateWindowExW(0, L"BUTTON", L"Disabled Action",
			WS_CHILD | WS_VISIBLE | WS_DISABLED | BS_PUSHBUTTON, 10, 80, 120, 26, h, (HMENU)3, hi, nullptr);
		CreateWindowExW(0, L"BUTTON", L"Visible Last",
			WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON, 10, 115, 120, 26, h, (HMENU)4, hi, nullptr);
		SetFocus(b1);
		return 0;
	}
	if (m == E2E_WM_APP_CMD) { e2e::StdinHarness::handle_wm_cmd(l, on_cmd, nullptr); return 0; }
	if (m == WM_DESTROY) { PostQuitMessage(0); return 0; }
	return DefWindowProcW(h, m, w, l);
}
int wmain() {
	e2e::init_stdio();
	WNDCLASSEXW wc{sizeof(wc)}; wc.lpfnWndProc = wp; wc.hInstance = GetModuleHandleW(nullptr);
	wc.lpszClassName = L"E2E_VIS_DIS"; RegisterClassExW(&wc);
	g_hwnd = CreateWindowExW(0, L"E2E_VIS_DIS", L"Visibility Test App", WS_OVERLAPPEDWINDOW,
		CW_USEDEFAULT, CW_USEDEFAULT, 360, 220, nullptr, nullptr, wc.hInstance, nullptr);
	ShowWindow(g_hwnd, SW_SHOW); UpdateWindow(g_hwnd);
	e2e::StdinHarness harness(g_hwnd); harness.start(); e2e::emit_ready(g_hwnd);
	MSG msg;
	while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
		if (!IsDialogMessageW(g_hwnd, &msg)) {
			TranslateMessage(&msg); DispatchMessageW(&msg);
		}
	}
	return 0;
}
"""
	exe = _compile_cxx_pe(wine_desktop.toolchain, tmp_path, "vis_disabled", src)
	app = wine_desktop.start_app(exe, prefix=wine_prefix, title="Visibility Test App")
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Visibility Test App", "Visible First", since=0, timeout=STARTUP_TIMEOUT)

	mark = _step_fragment(wine_desktop, "Insert+KP_Right", "Disabled Action", "unavailable")
	spoken = wine_desktop.spoken_since(mark)
	assert not any("Hidden Secret" in s for s in spoken), spoken
	_step_fragment(wine_desktop, "Insert+KP_Right", "Visible Last")

	_close_and_check(wine_desktop, launch)


def test_wow64CrossBitnessOutOfContextWinEvents(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F6-05: 32-bit WoW64 app delivers FOCUS, STATECHANGE, VALUECHANGE, and modal events."""
	app32 = wine_desktop.start_app(
		wine_bins.win32_msaa_32,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app32)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	_step_fragment(wine_desktop, "Tab", "Enable sound", "not checked")
	_step_fragment(wine_desktop, "space", "checked")

	mark = wine_desktop.mark()
	app32.cmd("focus trackbar")
	_wait_fragments(wine_desktop, "Volume", "50", since=mark)
	_step_fragment(wine_desktop, "Right", "51")

	mark = wine_desktop.mark()
	app32.cmd("modal")
	_wait_fragments(wine_desktop, "Win 32 Modal Settings", "Modal input", since=mark)
	_step_fragment(wine_desktop, "Escape", "Volume")

	_close_and_check(wine_desktop, launch)


# ---------------------------------------------------------------------------
# F7: MSAA / IAccessible & IAccessible2 (Tier 2)
# ---------------------------------------------------------------------------


def test_msaaMissingOptionalPropertiesE_NOTIMPL(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F7-01: E_NOTIMPL on optional MSAA/IA2 properties falls back without logErrors."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		"--ia2-mode",
		"notimpl",
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus ia2")
	time.sleep(0.5)
	_step_fragment(wine_desktop, "Tab", "Push me")
	assert wine_desktop.spoken_since(mark)

	_close_and_check(wine_desktop, launch)


def test_msaaNullNameAndWhitespaceOnlyName(
	wine_desktop: WineDesktop,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	"""T2-F7-02: IAccessible.get_accName returning NULL or whitespace is handled cleanly."""
	src = r"""
#include "common.h"
#include <oleacc.h>
static HWND g_hwnd = nullptr, g_null_ctl = nullptr, g_ws_ctl = nullptr;
class EmptyAcc final : public IAccessible {
public:
	EmptyAcc(HWND h, bool ws) : m_ref(1), m_hwnd(h), m_ws(ws) {}
	HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
		if (!ppv) return E_POINTER;
		if (riid == IID_IUnknown || riid == IID_IDispatch || riid == IID_IAccessible) {
			*ppv = static_cast<IAccessible *>(this); AddRef(); return S_OK;
		}
		*ppv = nullptr; return E_NOINTERFACE;
	}
	ULONG STDMETHODCALLTYPE AddRef() override { return ++m_ref; }
	ULONG STDMETHODCALLTYPE Release() override { ULONG r = --m_ref; if (!r) delete this; return r; }
	HRESULT STDMETHODCALLTYPE GetTypeInfoCount(UINT *c) override { if (c) *c = 0; return S_OK; }
	HRESULT STDMETHODCALLTYPE GetTypeInfo(UINT, LCID, ITypeInfo **) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE GetIDsOfNames(REFIID, LPOLESTR *, UINT, LCID, DISPID *) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE Invoke(DISPID, REFIID, LCID, WORD, DISPPARAMS *, VARIANT *, EXCEPINFO *, UINT *) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_accParent(IDispatch **p) override { if (p) *p = nullptr; return S_FALSE; }
	HRESULT STDMETHODCALLTYPE get_accChildCount(long *c) override { if (c) *c = 0; return S_OK; }
	HRESULT STDMETHODCALLTYPE get_accChild(VARIANT, IDispatch **p) override { if (p) *p = nullptr; return E_INVALIDARG; }
	HRESULT STDMETHODCALLTYPE get_accName(VARIANT v, BSTR *n) override {
		if (!n) return E_POINTER;
		if (v.vt != VT_I4 || v.lVal != CHILDID_SELF) return E_INVALIDARG;
		*n = m_ws ? SysAllocString(L"   ") : nullptr;
		return m_ws ? S_OK : S_FALSE;
	}
	HRESULT STDMETHODCALLTYPE get_accValue(VARIANT, BSTR *p) override { if (p) *p = nullptr; return S_FALSE; }
	HRESULT STDMETHODCALLTYPE get_accDescription(VARIANT, BSTR *p) override { if (p) *p = nullptr; return S_FALSE; }
	HRESULT STDMETHODCALLTYPE get_accRole(VARIANT, VARIANT *r) override {
		r->vt = VT_I4; r->lVal = ROLE_SYSTEM_PUSHBUTTON; return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_accState(VARIANT, VARIANT *s) override {
		s->vt = VT_I4; s->lVal = STATE_SYSTEM_FOCUSABLE | STATE_SYSTEM_FOCUSED; return S_OK;
	}
	HRESULT STDMETHODCALLTYPE get_accHelp(VARIANT, BSTR *p) override { if (p) *p = nullptr; return S_FALSE; }
	HRESULT STDMETHODCALLTYPE get_accHelpTopic(BSTR *, VARIANT, long *) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE get_accKeyboardShortcut(VARIANT, BSTR *p) override { if (p) *p = nullptr; return S_FALSE; }
	HRESULT STDMETHODCALLTYPE get_accFocus(VARIANT *c) override { c->vt = VT_I4; c->lVal = CHILDID_SELF; return S_OK; }
	HRESULT STDMETHODCALLTYPE get_accSelection(VARIANT *c) override { c->vt = VT_EMPTY; return S_FALSE; }
	HRESULT STDMETHODCALLTYPE get_accDefaultAction(VARIANT, BSTR *p) override { if (p) *p = nullptr; return S_FALSE; }
	HRESULT STDMETHODCALLTYPE accSelect(long, VARIANT) override { return S_OK; }
	HRESULT STDMETHODCALLTYPE accLocation(long *x, long *y, long *w, long *h, VARIANT) override {
		RECT rc{}; GetWindowRect(m_hwnd, &rc);
		*x = rc.left; *y = rc.top; *w = rc.right - rc.left; *h = rc.bottom - rc.top; return S_OK;
	}
	HRESULT STDMETHODCALLTYPE accNavigate(long, VARIANT, VARIANT *e) override { e->vt = VT_EMPTY; return S_FALSE; }
	HRESULT STDMETHODCALLTYPE accHitTest(long, long, VARIANT *e) override { e->vt = VT_I4; e->lVal = CHILDID_SELF; return S_OK; }
	HRESULT STDMETHODCALLTYPE accDoDefaultAction(VARIANT) override { return S_OK; }
	HRESULT STDMETHODCALLTYPE put_accName(VARIANT, BSTR) override { return E_NOTIMPL; }
	HRESULT STDMETHODCALLTYPE put_accValue(VARIANT, BSTR) override { return E_NOTIMPL; }
private:
	ULONG m_ref; HWND m_hwnd; bool m_ws;
};
static const std::string &on_cmd(const std::string &line, bool &quit, void *) {
	static std::string r;
	std::string cmd, arg; e2e::split_command(line, cmd, arg);
	if (cmd == "ping") r = "OK";
	else if (cmd == "is_foreground") r = (GetForegroundWindow() == g_hwnd) ? "OK 1" : "OK 0";
	else if (cmd == "quit") { quit = true; r = "OK"; }
	else r = "ERR unknown";
	return r;
}
static LRESULT CALLBACK acc_wp(HWND h, UINT m, WPARAM w, LPARAM l) {
	if (m == WM_GETOBJECT && static_cast<long>(l) == OBJID_CLIENT) {
		auto *acc = new EmptyAcc(h, h == g_ws_ctl);
		LRESULT lr = LresultFromObject(IID_IAccessible, w, acc); acc->Release(); return lr;
	}
	return DefWindowProcW(h, m, w, l);
}
static LRESULT CALLBACK main_wp(HWND h, UINT m, WPARAM w, LPARAM l) {
	if (m == WM_CREATE) {
		HINSTANCE hi = GetModuleHandleW(nullptr);
		g_null_ctl = CreateWindowExW(0, L"E2E_EMPTY_ACC", L"", WS_CHILD | WS_VISIBLE | WS_TABSTOP,
			10, 10, 100, 28, h, (HMENU)1, hi, nullptr);
		g_ws_ctl = CreateWindowExW(0, L"E2E_EMPTY_ACC", L"   ", WS_CHILD | WS_VISIBLE | WS_TABSTOP,
			10, 44, 100, 28, h, (HMENU)2, hi, nullptr);
		CreateWindowExW(0, L"BUTTON", L"After Empty", WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON,
			10, 78, 120, 28, h, (HMENU)3, hi, nullptr);
		SetFocus(g_null_ctl);
		return 0;
	}
	if (m == E2E_WM_APP_CMD) { e2e::StdinHarness::handle_wm_cmd(l, on_cmd, nullptr); return 0; }
	if (m == WM_DESTROY) { PostQuitMessage(0); return 0; }
	return DefWindowProcW(h, m, w, l);
}
int wmain() {
	e2e::init_stdio(); CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
	HINSTANCE hi = GetModuleHandleW(nullptr);
	WNDCLASSEXW awc{sizeof(awc)}; awc.lpfnWndProc = acc_wp; awc.hInstance = hi; awc.lpszClassName = L"E2E_EMPTY_ACC";
	RegisterClassExW(&awc);
	WNDCLASSEXW mwc{sizeof(mwc)}; mwc.lpfnWndProc = main_wp; mwc.hInstance = hi; mwc.lpszClassName = L"E2E_EMPTY_MAIN";
	RegisterClassExW(&mwc);
	g_hwnd = CreateWindowExW(0, L"E2E_EMPTY_MAIN", L"Null Name Test App", WS_OVERLAPPEDWINDOW,
		CW_USEDEFAULT, CW_USEDEFAULT, 320, 180, nullptr, nullptr, hi, nullptr);
	ShowWindow(g_hwnd, SW_SHOW); UpdateWindow(g_hwnd);
	e2e::StdinHarness harness(g_hwnd); harness.start(); e2e::emit_ready(g_hwnd);
	MSG msg;
	while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
		if (!IsDialogMessageW(g_hwnd, &msg)) {
			TranslateMessage(&msg); DispatchMessageW(&msg);
		}
	}
	return 0;
}
"""
	exe = _compile_cxx_pe(
		wine_desktop.toolchain,
		tmp_path,
		"null_acc_name",
		src,
		("-lole32", "-loleaut32", "-loleacc", "-luuid", "-luser32", "-lkernel32"),
	)
	app = wine_desktop.start_app(exe, prefix=wine_prefix, title="Null Name Test App")
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Null Name Test App", "button", since=0, timeout=STARTUP_TIMEOUT)

	_step_fragment(wine_desktop, "Tab", "button")
	_step_fragment(wine_desktop, "Tab", "After Empty button")

	_close_and_check(wine_desktop, launch)


def test_msaaChildIdNonZeroSimpleElement(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F7-03: Parent IAccessible with CHILDID > 0 simple children reads child items."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		"--ia2-mode",
		"simple_children",
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus ia2")
	_wait_fragments(wine_desktop, "Simple List Widget", since=mark)
	_step_fragment(wine_desktop, "Insert+KP_Down", "Simple Item 1")
	_step_fragment(wine_desktop, "Insert+KP_Right", "Simple Item 2")
	_step_fragment(wine_desktop, "Insert+KP_Right", "Simple Item 3")

	_close_and_check(wine_desktop, launch)


def test_msaaUnicodeCjkRtlAndLongName10Kb(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F7-04: CJK, RTL Arabic/Hebrew, and 10 KB MSAA names survive UTF-16->UTF-8."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	app.cmd("focus ia2")
	mark = wine_desktop.mark()
	app.cmd("ia2-mode cjk")
	_wait_fragments(wine_desktop, "中文控件 日本語", since=mark)

	mark = wine_desktop.mark()
	app.cmd("ia2-mode rtl")
	_wait_fragments(wine_desktop, "مرحبا שלום", since=mark)

	mark = wine_desktop.mark()
	app.cmd("ia2-mode 10kb")
	spoken = _wait_fragments(wine_desktop, "ABCDEFGHIJKLMNOPQRSTUVWXYZ", since=mark)
	assert any(len(s) >= 256 for s in spoken), spoken

	_close_and_check(wine_desktop, launch)


def test_ia2AbsentFallsBackGracefullyToMsaa(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F7-05: Control with MSAA only (no IA2 QueryService) works without logErrors."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	_step_fragment(wine_desktop, "Insert+Tab", "Push me button")
	_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked")

	_close_and_check(wine_desktop, launch)


# ---------------------------------------------------------------------------
# F8: Win32 Control & oleacc Enrichment (Tier 2)
# ---------------------------------------------------------------------------


def test_win32OwnerDrawnButtonAndCustomSubclass(
	wine_desktop: WineDesktop,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	"""T2-F8-01: BS_OWNERDRAW button and subclassed Edit retain Button and Edit roles."""
	src = r"""
#include "common.h"
static HWND g_hwnd = nullptr, g_btn = nullptr, g_edit = nullptr;
static WNDPROC g_orig_edit = nullptr;
static LRESULT CALLBACK sub_edit_wp(HWND h, UINT m, WPARAM w, LPARAM l) {
	return CallWindowProcW(g_orig_edit, h, m, w, l);
}
static const std::string &on_cmd(const std::string &line, bool &quit, void *) {
	static std::string r;
	std::string cmd, arg; e2e::split_command(line, cmd, arg);
	if (cmd == "ping") r = "OK";
	else if (cmd == "is_foreground") r = (GetForegroundWindow() == g_hwnd) ? "OK 1" : "OK 0";
	else if (cmd == "quit") { quit = true; r = "OK"; }
	else r = "ERR unknown";
	return r;
}
static LRESULT CALLBACK main_wp(HWND h, UINT m, WPARAM w, LPARAM l) {
	if (m == WM_CREATE) {
		HINSTANCE hi = GetModuleHandleW(nullptr);
		g_btn = CreateWindowExW(0, L"BUTTON", L"Custom Draw Submit",
			WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_OWNERDRAW, 12, 12, 180, 32, h, (HMENU)1, hi, nullptr);
		g_edit = CreateWindowExW(WS_EX_CLIENTEDGE, L"EDIT", L"Subclassed text",
			WS_CHILD | WS_VISIBLE | WS_TABSTOP | ES_AUTOHSCROLL, 12, 56, 220, 26, h, (HMENU)2, hi, nullptr);
		g_orig_edit = reinterpret_cast<WNDPROC>(
			SetWindowLongPtrW(g_edit, GWLP_WNDPROC, reinterpret_cast<LONG_PTR>(sub_edit_wp)));
		SetFocus(g_btn);
		return 0;
	}
	if (m == WM_DRAWITEM) {
		auto *di = reinterpret_cast<DRAWITEMSTRUCT *>(l);
		FillRect(di->hDC, &di->rcItem, reinterpret_cast<HBRUSH>(COLOR_BTNFACE + 1));
		DrawTextW(di->hDC, L"Custom Draw Submit", -1, &di->rcItem, DT_CENTER | DT_VCENTER | DT_SINGLELINE);
		return TRUE;
	}
	if (m == E2E_WM_APP_CMD) { e2e::StdinHarness::handle_wm_cmd(l, on_cmd, nullptr); return 0; }
	if (m == WM_DESTROY) { PostQuitMessage(0); return 0; }
	return DefWindowProcW(h, m, w, l);
}
int wmain() {
	e2e::init_stdio();
	WNDCLASSEXW wc{sizeof(wc)}; wc.lpfnWndProc = main_wp; wc.hInstance = GetModuleHandleW(nullptr);
	wc.lpszClassName = L"E2E_OWNERDRAW"; RegisterClassExW(&wc);
	g_hwnd = CreateWindowExW(0, L"E2E_OWNERDRAW", L"OwnerDraw Subclass App", WS_OVERLAPPEDWINDOW,
		CW_USEDEFAULT, CW_USEDEFAULT, 320, 160, nullptr, nullptr, wc.hInstance, nullptr);
	ShowWindow(g_hwnd, SW_SHOW); UpdateWindow(g_hwnd);
	e2e::StdinHarness harness(g_hwnd); harness.start(); e2e::emit_ready(g_hwnd);
	MSG msg;
	while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
		if (!IsDialogMessageW(g_hwnd, &msg)) {
			TranslateMessage(&msg); DispatchMessageW(&msg);
		}
	}
	return 0;
}
"""
	exe = _compile_cxx_pe(wine_desktop.toolchain, tmp_path, "ownerdraw_subclass", src)
	app = wine_desktop.start_app(exe, prefix=wine_prefix, title="OwnerDraw Subclass App")
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(
		wine_desktop,
		"Owner Draw Subclass App",
		"Custom Draw Submit button",
		since=0,
		timeout=STARTUP_TIMEOUT,
	)

	_step_fragment(wine_desktop, "Tab", "edit", "Subclassed text")

	_close_and_check(wine_desktop, launch)


def test_win32LargeListBox2000ItemsNoFreeze(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F8-02: 2,000-item ListBox navigates End and Home cleanly without freeze."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	app.cmd("2000-items")
	mark = wine_desktop.mark()
	app.cmd("focus listbox")
	_wait_fragments(wine_desktop, "Item 0000", "1 of 2000", since=mark, timeout=10.0)
	_step_fragment(wine_desktop, "End", "Item 1999", "2000 of 2000", timeout=10.0)
	_step_fragment(wine_desktop, "Home", "Item 0000", "1 of 2000", timeout=10.0)
	assert FREEZE_RECORD not in launch.text("nvda.log")

	_close_and_check(wine_desktop, launch)


def test_win32EmptyListBoxAndEmptyTreeView(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	"""T2-F8-03: Empty 0-item ListBox and empty 0-item SysTreeView32 focus without crash."""
	src = r"""
#include "common.h"
#include <commctrl.h>
static HWND g_hwnd = nullptr, g_tv = nullptr;
static const std::string &on_cmd(const std::string &line, bool &quit, void *) {
	static std::string r;
	std::string cmd, arg; e2e::split_command(line, cmd, arg);
	if (cmd == "ping") r = "OK";
	else if (cmd == "is_foreground") r = (GetForegroundWindow() == g_hwnd) ? "OK 1" : "OK 0";
	else if (cmd == "quit") { quit = true; r = "OK"; }
	else r = "ERR unknown";
	return r;
}
static LRESULT CALLBACK main_wp(HWND h, UINT m, WPARAM w, LPARAM l) {
	if (m == WM_CREATE) {
		g_tv = CreateWindowExW(WS_EX_CLIENTEDGE, WC_TREEVIEWW, L"",
			WS_CHILD | WS_VISIBLE | WS_TABSTOP | TVS_HASBUTTONS | TVS_HASLINES | TVS_LINESATROOT,
			12, 12, 240, 140, h, (HMENU)1, GetModuleHandleW(nullptr), nullptr);
		SetFocus(g_tv);
		return 0;
	}
	if (m == E2E_WM_APP_CMD) { e2e::StdinHarness::handle_wm_cmd(l, on_cmd, nullptr); return 0; }
	if (m == WM_DESTROY) { PostQuitMessage(0); return 0; }
	return DefWindowProcW(h, m, w, l);
}
int wmain() {
	e2e::init_stdio();
	INITCOMMONCONTROLSEX icc{sizeof(icc), ICC_TREEVIEW_CLASSES}; InitCommonControlsEx(&icc);
	WNDCLASSEXW wc{sizeof(wc)}; wc.lpfnWndProc = main_wp; wc.hInstance = GetModuleHandleW(nullptr);
	wc.lpszClassName = L"E2E_EMPTY_TV"; RegisterClassExW(&wc);
	g_hwnd = CreateWindowExW(0, L"E2E_EMPTY_TV", L"Empty Tree Test App", WS_OVERLAPPEDWINDOW,
		CW_USEDEFAULT, CW_USEDEFAULT, 300, 200, nullptr, nullptr, wc.hInstance, nullptr);
	ShowWindow(g_hwnd, SW_SHOW); UpdateWindow(g_hwnd);
	e2e::StdinHarness harness(g_hwnd); harness.start(); e2e::emit_ready(g_hwnd);
	MSG msg;
	while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
		if (!IsDialogMessageW(g_hwnd, &msg)) {
			TranslateMessage(&msg); DispatchMessageW(&msg);
		}
	}
	return 0;
}
"""
	tv_exe = _compile_cxx_pe(
		wine_desktop.toolchain,
		tmp_path,
		"empty_treeview",
		src,
		("-lcomctl32", "-luser32", "-lkernel32"),
	)
	msaa_app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(msaa_app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	msaa_app.cmd("empty-list")
	mark = wine_desktop.mark()
	msaa_app.cmd("focus listbox")
	_wait_fragments(wine_desktop, "list", since=mark)

	tv_app = wine_desktop.start_app(tv_exe, prefix=wine_prefix, title="Empty Tree Test App")
	mark = wine_desktop.mark()
	_activate_foreground(tv_app)
	_wait_fragments(wine_desktop, "Empty Tree Test App", "tree view", since=mark)

	_close_and_check(wine_desktop, launch)


def test_win32SliderMinMaxBoundaries(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F8-04: Trackbar slider clamps cleanly at 0 and 100 boundaries."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus trackbar")
	_wait_fragments(wine_desktop, "Volume", "50", since=mark)

	_step_fragment(wine_desktop, "Home", "0")
	wine_desktop.press("Left")
	_step_fragment(wine_desktop, "Insert+Tab", "0")

	_step_fragment(wine_desktop, "End", "100")
	wine_desktop.press("Right")
	_step_fragment(wine_desktop, "Insert+Tab", "100")

	_close_and_check(wine_desktop, launch)


def test_win32UnlabeledEditControl(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F8-05: Unlabeled empty Edit announces edit blank without None or crash."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus multiline")
	_wait_fragments(wine_desktop, "edit", since=mark)
	wine_desktop.press("control+Home", "control+shift+End", "BackSpace")

	mark = _step_fragment(wine_desktop, "Insert+Tab", "edit", "blank")
	spoken = wine_desktop.spoken_since(mark)
	assert not any("None" in s for s in spoken), spoken

	_close_and_check(wine_desktop, launch)


# ---------------------------------------------------------------------------
# F9: UI Automation (UIA) Support (Tier 2)
# ---------------------------------------------------------------------------


def test_uiaProviderDisconnectsDuringExitNoCrash(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F9-01: UiaDisconnectAllProviders during exit causes zero crash in app or Linda."""
	app = wine_desktop.start_app(
		wine_bins.uia_controls_64,
		prefix=wine_prefix,
		title="UIA Controls Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit", since=0, timeout=STARTUP_TIMEOUT)

	_step_fragment(wine_desktop, "Insert+KP_Right", "Accept terms")
	app.cmd("disconnect")
	rc = app.close()
	assert rc == 0

	_close_and_check(wine_desktop, launch)


def test_uiaElementMissingOptionalPatterns(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F9-02: UIA Button lacking Value/RangeValue/Text works without COMError."""
	app = wine_desktop.start_app(
		wine_bins.uia_controls_64,
		prefix=wine_prefix,
		title="UIA Controls Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit button", since=0, timeout=STARTUP_TIMEOUT)

	_step_fragment(wine_desktop, "Insert+Tab", "Submit button")
	wine_desktop.press("Insert+Up")
	time.sleep(0.3)

	_close_and_check(wine_desktop, launch)


def test_uiaDisabledAndReadOnlyControls(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F9-03: UIA disabled button and read-only edit speak unavailable and read only."""
	app = wine_desktop.start_app(
		wine_bins.uia_controls_64,
		prefix=wine_prefix,
		title="UIA Controls Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus ro_edit")
	_wait_fragments(wine_desktop, "Readonly Info", "read only", "Locked value", since=mark)

	_step_fragment(wine_desktop, "Insert+KP_Right", "Disabled Action", "unavailable")
	with pytest.raises(WineAppError, match="ERR disabled"):
		app.cmd("invoke disabled_btn")

	_close_and_check(wine_desktop, launch)


def test_uiaDeepNestedTree50Levels(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F9-04: 50-level nested UIA tree traverses parent chain cleanly without freeze."""
	app = wine_desktop.start_app(
		wine_bins.uia_controls_64,
		"--nested-50",
		prefix=wine_prefix,
		title="UIA Controls Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Deep Leaf Button", since=0, timeout=STARTUP_TIMEOUT)

	_step_fragment(wine_desktop, "Insert+KP_Up", "Nested Group 49")
	for _ in range(50):
		wine_desktop.press("Insert+KP_Up", gap=0.03)
	_step_fragment(wine_desktop, "Insert+KP_Begin", "UIA Nested 50 Window")
	assert FREEZE_RECORD not in launch.text("nvda.log")

	_close_and_check(wine_desktop, launch)


def test_uiaAndLegacyIAccessibleCoexistWithoutDoubleSpeak(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F9-05: Control exposing UIA and HWND/MSAA does not double-speak focus or state."""
	app = wine_desktop.start_app(
		wine_bins.uia_controls_64,
		prefix=wine_prefix,
		title="UIA Controls Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit", since=0, timeout=STARTUP_TIMEOUT)

	mark = _step_fragment(wine_desktop, "Tab", "Accept terms", "not checked")
	time.sleep(0.4)
	spoken_tab = wine_desktop.spoken_since(mark)
	assert sum("Accept terms" in s for s in spoken_tab) == 1, spoken_tab

	mark_tog = _step_fragment(wine_desktop, "space", "checked")
	time.sleep(0.4)
	spoken_tog = wine_desktop.spoken_since(mark_tog)
	assert sum("checked" in s for s in spoken_tog) == 1, spoken_tog

	_close_and_check(wine_desktop, launch)


# ---------------------------------------------------------------------------
# F10: Text Navigation & Editing (Tier 2)
# ---------------------------------------------------------------------------


def test_editPasswordFieldMasksSpeechAndLogsZeroKeystrokes(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F10-01: ES_PASSWORD Edit masks echo and never logs plaintext keystrokes."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus password")
	_wait_fragments(wine_desktop, "protected", since=mark)
	wine_desktop.press("Home", "shift+End", "BackSpace")

	type_mark = wine_desktop.mark()
	wine_desktop.type_text(SECRET_MARKER)
	wine_desktop.press("Return")
	time.sleep(0.5)
	spoken = wine_desktop.spoken_since(type_mark)
	assert not any(SECRET_MARKER.lower() in s.lower() for s in spoken), spoken

	_close_and_check(wine_desktop, launch, secret_markers=(SECRET_MARKER,))


def test_emptyAndWhitespaceOnlyEditLines(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F10-02: Blank and whitespace-only multiline Edit lines announce blank cleanly."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus multiline")
	_wait_fragments(wine_desktop, "edit", "Line one", since=mark)
	wine_desktop.press("control+Home", "control+shift+End", "BackSpace")
	wine_desktop.press("Return", "Return", "space", "space", "Return")

	_step_fragment(wine_desktop, "control+Home", "blank")
	_step_fragment(wine_desktop, "Down", "blank")
	_step_fragment(wine_desktop, "Down", "blank")
	_step_fragment(wine_desktop, "Right", "space")

	_close_and_check(wine_desktop, launch)


def test_editControlUtf16SurrogatePairsAndCjk(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F10-03: RichEdit handles UTF-16 emoji surrogate pairs and CJK without splitting."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus richedit")
	_wait_fragments(wine_desktop, "Bold Normal Italic", since=mark)

	wine_desktop.press("control+End")
	mark_back = wine_desktop.mark()
	wine_desktop.press("Left")
	spoken = _wait_fragments(wine_desktop, "grinning face", since=mark_back)
	assert not any("\ufffd" in s for s in spoken), spoken

	_step_fragment(wine_desktop, "control+Left", "日本語")
	_step_fragment(wine_desktop, "control+Left", "中文")

	_close_and_check(wine_desktop, launch)


def test_editReadOnlyScrollableLargeDocument50Kb(
	wine_desktop: WineDesktop,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	"""T2-F10-04: 50 KB ES_READONLY multiline Edit supports Ctrl+End/Home and sayAll."""
	src = r"""
#include "common.h"
static HWND g_hwnd = nullptr, g_edit = nullptr;
static const std::string &on_cmd(const std::string &line, bool &quit, void *) {
	static std::string r;
	std::string cmd, arg; e2e::split_command(line, cmd, arg);
	if (cmd == "ping") r = "OK";
	else if (cmd == "is_foreground") r = (GetForegroundWindow() == g_hwnd) ? "OK 1" : "OK 0";
	else if (cmd == "quit") { quit = true; r = "OK"; }
	else r = "ERR unknown";
	return r;
}
static LRESULT CALLBACK main_wp(HWND h, UINT m, WPARAM w, LPARAM l) {
	if (m == WM_CREATE) {
		g_edit = CreateWindowExW(WS_EX_CLIENTEDGE, L"EDIT", L"",
			WS_CHILD | WS_VISIBLE | WS_TABSTOP | WS_VSCROLL | ES_MULTILINE | ES_AUTOVSCROLL | ES_READONLY,
			10, 10, 420, 260, h, (HMENU)1, GetModuleHandleW(nullptr), nullptr);
		std::wstring text = L"First line of large document\r\n";
		for (int i = 0; i < 1100; ++i) {
			wchar_t buf[96];
			wsprintfW(buf, L"Line %04d: The quick brown fox jumps over the lazy dog.\r\n", i);
			text += buf;
		}
		text += L"Final line 50KB marker";
		SendMessageW(g_edit, EM_SETLIMITTEXT, 262144, 0);
		SetWindowTextW(g_edit, text.c_str());
		SetFocus(g_edit);
		return 0;
	}
	if (m == E2E_WM_APP_CMD) { e2e::StdinHarness::handle_wm_cmd(l, on_cmd, nullptr); return 0; }
	if (m == WM_DESTROY) { PostQuitMessage(0); return 0; }
	return DefWindowProcW(h, m, w, l);
}
int wmain() {
	e2e::init_stdio();
	WNDCLASSEXW wc{sizeof(wc)}; wc.lpfnWndProc = main_wp; wc.hInstance = GetModuleHandleW(nullptr);
	wc.lpszClassName = L"E2E_50KB_EDIT"; RegisterClassExW(&wc);
	g_hwnd = CreateWindowExW(0, L"E2E_50KB_EDIT", L"50KB Readonly Edit App", WS_OVERLAPPEDWINDOW,
		CW_USEDEFAULT, CW_USEDEFAULT, 460, 320, nullptr, nullptr, wc.hInstance, nullptr);
	ShowWindow(g_hwnd, SW_SHOW); UpdateWindow(g_hwnd);
	e2e::StdinHarness harness(g_hwnd); harness.start(); e2e::emit_ready(g_hwnd);
	MSG msg;
	while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
		if (!IsDialogMessageW(g_hwnd, &msg)) {
			TranslateMessage(&msg); DispatchMessageW(&msg);
		}
	}
	return 0;
}
"""
	exe = _compile_cxx_pe(wine_desktop.toolchain, tmp_path, "readonly_50kb", src)
	app = wine_desktop.start_app(exe, prefix=wine_prefix, title="50KB Readonly Edit App")
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "50KB Readonly Edit App", "edit", since=0, timeout=STARTUP_TIMEOUT)

	_step_fragment(wine_desktop, "control+End", "Final line 50KB marker")
	_step_fragment(wine_desktop, "control+Home", "First line of large document")
	mark = wine_desktop.mark()
	wine_desktop.press("Insert+Down", gap=0)
	_wait_fragments(wine_desktop, "Line 0000", since=mark)
	wine_desktop.press("Control_L")
	assert FREEZE_RECORD not in launch.text("nvda.log")

	_close_and_check(wine_desktop, launch)


def test_caretAtExclusiveEndAndBoundaryArrows(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F10-05: Caret arrows at start (0) and exclusive end do not crash or wrap."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus edit")
	_wait_fragments(wine_desktop, "Name:", "Alice", since=mark)

	wine_desktop.press("Home")
	_step_fragment(wine_desktop, "Left", "A")
	wine_desktop.press("End")
	_step_fragment(wine_desktop, "Right", "blank")

	_close_and_check(wine_desktop, launch)


# ---------------------------------------------------------------------------
# F11: NVDAObjects.Wine, Arbitrator & AppModules (Tier 2)
# ---------------------------------------------------------------------------


def test_unbridgedWineAppFallsBackSafely(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F11-01: With Wine bridge disabled, Linda stays clean with no NoLinuxImplementation."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG, env={"LINDA_WINE_BRIDGE": "off"})
	launch.waitForLog("NVDA initialized", STARTUP_TIMEOUT)

	wine_desktop.press("Tab")
	wine_desktop.press("Insert+t")
	time.sleep(0.3)

	_close_and_check(wine_desktop, launch)


def test_multiWindowSingleWineProcessDistinctHwnds(
	wine_desktop: WineDesktop,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	"""T2-F11-02: Single Wine process with two distinct top-level HWNDs tracks each HWND."""
	src = r"""
#include "common.h"
static HWND g_main = nullptr, g_tool = nullptr;
static const std::string &on_cmd(const std::string &line, bool &quit, void *) {
	static std::string r;
	std::string cmd, arg; e2e::split_command(line, cmd, arg);
	if (cmd == "ping") r = "OK";
	else if (cmd == "is_foreground") r = (GetForegroundWindow() == g_main) ? "OK 1" : "OK 0";
	else if (cmd == "focus-second") { SetForegroundWindow(g_tool); r = "OK"; }
	else if (cmd == "focus-first") { SetForegroundWindow(g_main); r = "OK"; }
	else if (cmd == "quit") { quit = true; r = "OK"; }
	else r = "ERR unknown";
	return r;
}
static LRESULT CALLBACK wp(HWND h, UINT m, WPARAM w, LPARAM l) {
	if (m == WM_CREATE) {
		auto *cs = reinterpret_cast<CREATESTRUCTW *>(l);
		const wchar_t *btn = (cs->lpCreateParams != nullptr) ? L"Tool Action" : L"Main Action";
		CreateWindowExW(0, L"BUTTON", btn, WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON,
			12, 12, 140, 28, h, (HMENU)1, cs->hInstance, nullptr);
		return 0;
	}
	if (m == WM_ACTIVATE && LOWORD(w) != WA_INACTIVE) {
		HWND b = GetDlgItem(h, 1);
		if (b && GetFocus() != b) SetFocus(b);
		return 0;
	}
	if (m == WM_SETFOCUS) {
		HWND b = GetDlgItem(h, 1);
		if (b) { SetFocus(b); return 0; }
	}
	if (m == E2E_WM_APP_CMD) { e2e::StdinHarness::handle_wm_cmd(l, on_cmd, nullptr); return 0; }
	if (m == WM_DESTROY && h == g_main) { PostQuitMessage(0); return 0; }
	return DefWindowProcW(h, m, w, l);
}
int wmain() {
	e2e::init_stdio(); HINSTANCE hi = GetModuleHandleW(nullptr);
	WNDCLASSEXW wc{sizeof(wc)}; wc.lpfnWndProc = wp; wc.hInstance = hi; wc.lpszClassName = L"E2E_TWO_HWND";
	RegisterClassExW(&wc);
	g_main = CreateWindowExW(0, L"E2E_TWO_HWND", L"Main Wine Window", WS_OVERLAPPEDWINDOW,
		40, 40, 320, 180, nullptr, nullptr, hi, nullptr);
	g_tool = CreateWindowExW(0, L"E2E_TWO_HWND", L"Toolbox Wine Window", WS_OVERLAPPEDWINDOW,
		400, 40, 320, 180, nullptr, nullptr, hi, reinterpret_cast<void *>(1));
	ShowWindow(g_tool, SW_SHOW); ShowWindow(g_main, SW_SHOW);
	e2e::StdinHarness harness(g_main); harness.start(); e2e::emit_ready(g_main);
	MSG msg;
	while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
		if (!IsDialogMessageW(g_main, &msg) && !IsDialogMessageW(g_tool, &msg)) {
			TranslateMessage(&msg); DispatchMessageW(&msg);
		}
	}
	return 0;
}
"""
	exe = _compile_cxx_pe(wine_desktop.toolchain, tmp_path, "two_hwnds", src)
	app = wine_desktop.start_app(exe, prefix=wine_prefix, title="Main Wine Window")
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Main Wine Window", "Main Action", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus-second")
	_wait_fragments(wine_desktop, "Toolbox Wine Window", "Tool Action", since=mark)
	_step_fragment(wine_desktop, "Insert+t", "Toolbox Wine Window")

	mark = wine_desktop.mark()
	app.cmd("focus-first")
	_wait_fragments(wine_desktop, "Main Wine Window", "Main Action", since=mark)
	time.sleep(0.55)
	_step_fragment(wine_desktop, "Insert+t", "Main Wine Window")

	_close_and_check(wine_desktop, launch)


def test_wineProcessNameWithDotsAndSpaces(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	"""T2-F11-03: Executable name with spaces and extra dots resolves cleanly."""
	renamed = tmp_path / "My App.v2.exe"
	shutil.copy2(wine_bins.win32_msaa_64, renamed)

	app = wine_desktop.start_app(renamed, prefix=wine_prefix, title="Win32 MSAA Test App")
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	_step_fragment(wine_desktop, "Insert+control+F1", "My App dot v 2 dot exe is currently running")

	_close_and_check(wine_desktop, launch)


@pytest.mark.rigSession("x11")
def test_minimizedOrOccludedWineWindowNotFalselyFocused(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F11-04: Minimizing Wine window relinquishes focus to underlying native GTK window."""
	gtk_app = wine_desktop.session.startApp(
		wine_desktop.session.fixture("gtkFixture"),
		title="Fixture window",
	)
	assert gtk_app.stdout is not None
	assert gtk_app.stdout.readline() == "ready\n"

	wine_app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(wine_app)
	assert wine_app.window_id is not None

	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	subprocess.run(["xdotool", "windowminimize", wine_app.window_id], check=True)
	_wait_fragments(wine_desktop, "Fixture window", since=mark)
	_step_fragment(wine_desktop, "Insert+t", "Fixture window")

	_close_and_check(wine_desktop, launch)


@pytest.mark.rigSession("wayland")
def test_waylandXwaylandWineWindowIdentity(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F11-05: Wayland+XWayland correlates Wine exe identity vs native Wayland window."""
	gtk_app = wine_desktop.session.startApp(
		wine_desktop.session.fixture("gtkFixture"),
		title="Fixture window",
	)
	assert gtk_app.stdout is not None
	assert gtk_app.stdout.readline() == "ready\n"

	wine_app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
		env=build_wine_env(wine_prefix),
	)
	_activate_foreground(wine_app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = _step_fragment(wine_desktop, "Insert+control+F1", "win 32 msaa  64 dot exe is currently running")
	spoken = wine_desktop.spoken_since(mark)
	assert not any("xwayland" in s.lower() or "preloader" in s.lower() for s in spoken), spoken

	mark_gtk = wine_desktop.mark()
	desktopSession.activate("Fixture window")
	_wait_fragments(wine_desktop, "Fixture window", since=mark_gtk)
	_step_fragment(wine_desktop, "Insert+t", "Fixture window")

	_close_and_check(wine_desktop, launch)
