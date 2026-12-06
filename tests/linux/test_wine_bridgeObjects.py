"""Regression tests for how linda_wine_bridge64.exe reads objects and documents out of Wine applications.

Each test drives the bridge directly over its RPC session, without Linda, against a small Win32
program built for it.

Run:
	LINDA_RIG_WM=marco nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_wine_bridgeObjects.py
"""

from __future__ import annotations

import base64
import contextlib
import json
import time
from pathlib import Path
from typing import Any

import pytest
from test_wine_browse import (  # noqa: F401
	BROWSE_IA2_DEMO_C,
	_browseSession,
	_compileFixture,
	_DirectWineBridge,
	_ensureSourceOnPath,
	wineBrowseBuild,
	wineBrowsePrefix,
)

FIXTURE_COMMON_C = r"""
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

/* A UIA provider that counts its references, the application's own being one */
static const wchar_t *g_provider_name = L"Slow Provider";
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
		ret->bstrVal = SysAllocString(g_provider_name);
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
"""

PROBE_C = (
	FIXTURE_COMMON_C
	+ r"""
static wchar_t g_state_path[MAX_PATH];
static HWND g_main, g_counter, g_combo, g_status, g_slow;
static volatile LONG g_faults = 0;
static LONG g_faults_written = -1;
static LONG g_app_messages = 0;
static LONG g_app_messages_written = -1;
static LONG g_provider_refs_written = -1;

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
)


THREAD_REUSE_C = (
	FIXTURE_COMMON_C
	+ r"""
static wchar_t g_state_path[MAX_PATH];
static HWND g_first, g_second;
static DWORD g_first_tid, g_second_tid;
static int g_reused = 0, g_churned = 0;
static volatile LONG g_ready = 0;

static void write_state(void) {
	wchar_t tmp[MAX_PATH + 8];
	_snwprintf(tmp, MAX_PATH + 8, L"%ls.tmp", g_state_path);
	tmp[MAX_PATH + 7] = L'\0';
	FILE *f = _wfopen(tmp, L"w");
	if (!f) return;
	fprintf(
		f,
		"{\"first\": %llu, \"firstTid\": %lu, \"second\": %llu, \"secondTid\": %lu, \"reused\": %d, "
		"\"churned\": %d}\n",
		(unsigned long long)(ULONG_PTR)g_first, g_first_tid, (unsigned long long)(ULONG_PTR)g_second,
		g_second_tid, g_reused, g_churned
	);
	fclose(f);
	MoveFileExW(tmp, g_state_path, MOVEFILE_REPLACE_EXISTING);
}

static LRESULT CALLBACK host_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_GETOBJECT && (LONG)lp == UiaRootObjectId) {
		return UiaReturnRawElementProvider(hwnd, wp, lp, &g_provider);
	}
	if (msg == WM_DESTROY) {
		PostQuitMessage(0);
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

/* Runs a window with the provider on the calling thread until it is closed. The window is hidden, so that
 * only the test reads it, and the thread is in the multithreaded apartment, where the hook can marshal the
 * provider. */
static DWORD WINAPI host_thread(LPVOID param) {
	CoInitializeEx(NULL, COINIT_MULTITHREADED);
	HWND hwnd = CreateWindowExW(
		0, L"LindaReuseHost", L"Reuse Host Window", WS_OVERLAPPEDWINDOW,
		80, 80, 300, 200, NULL, NULL, GetModuleHandleW(NULL), NULL
	);
	*(HWND *)param = hwnd;
	InterlockedExchange(&g_ready, 1);
	MSG msg;
	while (GetMessageW(&msg, NULL, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}
	CoUninitialize();
	return 0;
}

static DWORD WINAPI churn_thread(LPVOID param) {
	return GetCurrentThreadId() == g_first_tid ? host_thread(param) : 0;
}

int WINAPI wWinMain(HINSTANCE inst, HINSTANCE prev, LPWSTR cmd, int show) {
	(void)prev; (void)show;
	g_provider_name = L"Reused Thread Provider";
	wcsncpy(g_state_path, cmd, MAX_PATH - 1);
	wchar_t signal_path[MAX_PATH + 8];
	_snwprintf(signal_path, MAX_PATH + 8, L"%ls.next", g_state_path);
	signal_path[MAX_PATH + 7] = L'\0';
	WNDCLASSW wc = {0};
	wc.lpfnWndProc = host_proc;
	wc.hInstance = inst;
	wc.lpszClassName = L"LindaReuseHost";
	RegisterClassW(&wc);

	HANDLE first = CreateThread(NULL, 0, host_thread, &g_first, 0, &g_first_tid);
	while (!InterlockedCompareExchange(&g_ready, 0, 0)) Sleep(10);
	write_state();

	/* Once the bridge has hooked it, the first thread ends */
	while (GetFileAttributesW(signal_path) == INVALID_FILE_ATTRIBUTES) Sleep(50);
	PostMessageW(g_first, WM_CLOSE, 0, 0);
	WaitForSingleObject(first, INFINITE);
	CloseHandle(first);

	/* Wine gives a freed id out again once enough others are free: threads are made and ended until
	 * one is given the first thread's id, and that one runs the second window, else a new thread does */
	InterlockedExchange(&g_ready, 0);
	HANDLE second = NULL;
	for (g_churned = 0; g_churned < 4000 && !second; ++g_churned) {
		DWORD tid = 0;
		HANDLE h = CreateThread(NULL, 0, churn_thread, &g_second, 0, &tid);
		if (!h) break;
		if (tid == g_first_tid) {
			second = h;
			g_reused = 1;
			g_second_tid = tid;
		} else {
			WaitForSingleObject(h, INFINITE);
			CloseHandle(h);
		}
	}
	if (!second) {
		second = CreateThread(NULL, 0, host_thread, &g_second, 0, &g_second_tid);
	}
	while (!InterlockedCompareExchange(&g_ready, 0, 0)) Sleep(10);
	write_state();
	WaitForSingleObject(second, INFINITE);
	return 0;
}
"""
)


# A window with nothing in it that Linda's hook or IA2 walker could render, so that the bridge renders
# it through Wine's own UIA client; it reports a name change every 300 ms.
PLAIN_DOC_C = r"""
#ifndef UNICODE
#define UNICODE
#endif
#define WIN32_LEAN_AND_MEAN
#include <windows.h>

static LRESULT CALLBACK doc_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_TIMER) {
		NotifyWinEvent(EVENT_OBJECT_NAMECHANGE, hwnd, OBJID_CLIENT, CHILDID_SELF);
		return 0;
	}
	if (msg == WM_DESTROY) {
		PostQuitMessage(0);
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

int WINAPI wWinMain(HINSTANCE inst, HINSTANCE prev, LPWSTR cmd, int show) {
	(void)prev; (void)cmd; (void)show;
	WNDCLASSW wc = {0};
	wc.lpfnWndProc = doc_proc;
	wc.hInstance = inst;
	wc.lpszClassName = L"LindaPlainDoc";
	RegisterClassW(&wc);
	HWND hwnd = CreateWindowExW(
		0, L"LindaPlainDoc", L"Plain Document", WS_OVERLAPPEDWINDOW | WS_VISIBLE,
		120, 120, 320, 200, NULL, NULL, inst, NULL
	);
	SetTimer(hwnd, 1, 300, NULL);
	MSG msg;
	while (GetMessageW(&msg, NULL, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}
	return 0;
}
"""


# A window whose thread stops answering for 25 s once the file named on its command line exists
HANG_DOC_C = r"""
#ifndef UNICODE
#define UNICODE
#endif
#define WIN32_LEAN_AND_MEAN
#include <windows.h>

static wchar_t g_signal_path[MAX_PATH];
static int g_hung = 0;

static LRESULT CALLBACK doc_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_TIMER && !g_hung && GetFileAttributesW(g_signal_path) != INVALID_FILE_ATTRIBUTES) {
		g_hung = 1;
		Sleep(25000);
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
	lstrcpynW(g_signal_path, cmd, MAX_PATH);
	WNDCLASSW wc = {0};
	wc.lpfnWndProc = doc_proc;
	wc.hInstance = inst;
	wc.lpszClassName = L"LindaHangDoc";
	RegisterClassW(&wc);
	HWND hwnd = CreateWindowExW(
		0, L"LindaHangDoc", L"Hanging Document", WS_OVERLAPPEDWINDOW | WS_VISIBLE,
		140, 140, 320, 200, NULL, NULL, inst, NULL
	);
	SetTimer(hwnd, 1, 100, NULL);
	MSG msg;
	while (GetMessageW(&msg, NULL, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}
	return 0;
}
"""


def _hypertextDemoSource() -> str:
	"""The IA2 demo with a document of one paragraph, "Hello <link> world", whose text and hypertext name
	the link by U+FFFC and whose MSAA children are the text runs and the link, as a browser gives them."""
	src = BROWSE_IA2_DEMO_C
	replacements = (
		(
			"static HWND g_hwnd = NULL;",
			"""static const GUID MY_IID_IAccessibleText =
	{0x24FD2FFB, 0x3AAD, 0x4a08, {0x83, 0x35, 0xA3, 0xAD, 0x89, 0xC0, 0xFB, 0x4B}};
static const GUID MY_IID_IAccessibleHypertext =
	{0x6B4F8BBF, 0xF1F2, 0x418a, {0xB3, 0x5E, 0xA1, 0x95, 0xBC, 0x41, 0x03, 0xB9}};

static HWND g_hwnd = NULL;""",
		),
		(
			"\tint child_count;\n};",
			"\tint child_count;\n\tvoid *const *textVtbl;\n\tconst wchar_t *text;\n\tDemoAcc *link;\n};",
		),
		(
			"""	if (IsEqualIID(riid, &IID_IServiceProvider)) {
		*ppv = &d->spVtbl;
		d->lpVtbl->AddRef(d);
		return S_OK;
	}
	return E_NOINTERFACE;""",
			"""	if (IsEqualIID(riid, &IID_IServiceProvider)) {
		*ppv = &d->spVtbl;
		d->lpVtbl->AddRef(d);
		return S_OK;
	}
	if (d->textVtbl && (IsEqualIID(riid, &MY_IID_IAccessibleText) || IsEqualIID(riid, &MY_IID_IAccessibleHypertext))) {
		*ppv = &d->textVtbl;
		d->lpVtbl->AddRef(d);
		return S_OK;
	}
	return E_NOINTERFACE;""",
		),
		(
			"static DemoAcc *mk(",
			"""static DemoAcc *acc_from_text(void *t) {
	return (DemoAcc *)((char *)t - offsetof(DemoAcc, textVtbl));
}
static HRESULT STDMETHODCALLTYPE text_qi(void *This, REFIID riid, void **ppv) {
	DemoAcc *d = acc_from_text(This);
	return d->lpVtbl->QueryInterface(d, riid, ppv);
}
static ULONG STDMETHODCALLTYPE text_addref(void *This) {
	DemoAcc *d = acc_from_text(This);
	return d->lpVtbl->AddRef(d);
}
static ULONG STDMETHODCALLTYPE text_release(void *This) {
	DemoAcc *d = acc_from_text(This);
	return d->lpVtbl->Release(d);
}
/* The rest of IAccessibleText; the fixture is 64-bit only, where the caller clears the arguments */
static HRESULT STDMETHODCALLTYPE text_notimpl(void) {
	return E_NOTIMPL;
}
static HRESULT STDMETHODCALLTYPE text_get_text(void *This, long start, long end, BSTR *out) {
	DemoAcc *d = acc_from_text(This);
	long len = (long)wcslen(d->text);
	if (end == -1) end = len;
	if (start < 0 || start > end || end > len) return E_INVALIDARG;
	*out = SysAllocStringLen(d->text + start, (UINT)(end - start));
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE text_n_characters(void *This, long *n) {
	*n = (long)wcslen(acc_from_text(This)->text);
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE hypertext_n_links(void *This, long *n) {
	*n = acc_from_text(This)->link ? 1 : 0;
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE hypertext_link(void *This, long index, IUnknown **out) {
	DemoAcc *d = acc_from_text(This);
	*out = NULL;
	if (index != 0 || !d->link) return E_INVALIDARG;
	*out = (IUnknown *)d->link;
	d->link->lpVtbl->AddRef(d->link);
	return S_OK;
}
static HRESULT STDMETHODCALLTYPE hypertext_link_index(void *This, long offset, long *index) {
	DemoAcc *d = acc_from_text(This);
	*index = (offset >= 0 && offset < (long)wcslen(d->text) && d->text[offset] == 0xFFFC) ? 0 : -1;
	return S_OK;
}
static void *const g_text_vtbl[25] = {
	(void *)text_qi, (void *)text_addref, (void *)text_release,
	(void *)text_notimpl, (void *)text_notimpl, (void *)text_notimpl, (void *)text_notimpl,
	(void *)text_notimpl, (void *)text_notimpl, (void *)text_notimpl, (void *)text_get_text,
	(void *)text_notimpl, (void *)text_notimpl, (void *)text_notimpl, (void *)text_notimpl,
	(void *)text_notimpl, (void *)text_notimpl, (void *)text_n_characters, (void *)text_notimpl,
	(void *)text_notimpl, (void *)text_notimpl, (void *)text_notimpl,
	(void *)hypertext_n_links, (void *)hypertext_link, (void *)hypertext_link_index
};

static DemoAcc *mk(""",
		),
	)
	for old, new in replacements:
		assert src.count(old) == 1, old
		src = src.replace(old, new)
	start = src.index("static DemoAcc *build_ia2_tree(void) {")
	end = src.index("static LRESULT CALLBACK wnd_proc")
	tree = r"""static DemoAcc *build_ia2_tree(void) {
	DemoAcc *doc = mk(
		ROLE_SYSTEM_DOCUMENT, ROLE_SYSTEM_DOCUMENT, STATE_SYSTEM_FOCUSABLE | STATE_SYSTEM_FOCUSED,
		L"Wine Hypertext Demo", NULL, NULL, 0
	);
	DemoAcc *para = mk(ROLE_SYSTEM_GROUPING, 0x41B, 0, NULL, NULL, NULL, 0);
	DemoAcc *lnk = mk(
		ROLE_SYSTEM_LINK, ROLE_SYSTEM_LINK, STATE_SYSTEM_LINKED | STATE_SYSTEM_FOCUSABLE, L"link", NULL, L"jump", 1
	);
	add_child(para, mk(ROLE_SYSTEM_STATICTEXT, ROLE_SYSTEM_STATICTEXT, 0, L"Hello ", NULL, NULL, 0));
	add_child(para, lnk);
	add_child(para, mk(ROLE_SYSTEM_STATICTEXT, ROLE_SYSTEM_STATICTEXT, 0, L" world", NULL, NULL, 0));
	para->textVtbl = g_text_vtbl;
	para->text = L"Hello \xFFFC world";
	para->link = lnk;
	add_child(doc, para);
	return doc;
}

"""
	return src[:start] + tree + src[end:]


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


@pytest.fixture(scope="module")
def threadReuseExe(tmp_path_factory: pytest.TempPathFactory) -> Path:
	outDir = tmp_path_factory.mktemp("wine-bridge-thread-reuse")
	return _compileFixture(
		THREAD_REUSE_C,
		outDir / "thread_reuse64.exe",
		"x64",
		cpp=False,
		extraLibs=["-luser32", "-lgdi32", "-lole32", "-loleaut32", "-luuid", "-luiautomationcore"],
	)


@pytest.fixture(scope="module")
def plainDocExe(tmp_path_factory: pytest.TempPathFactory) -> Path:
	outDir = tmp_path_factory.mktemp("wine-bridge-plain-doc")
	return _compileFixture(PLAIN_DOC_C, outDir / "plain_doc64.exe", "x64", cpp=False, extraLibs=["-luser32"])


@pytest.fixture(scope="module")
def hangDocExe(tmp_path_factory: pytest.TempPathFactory) -> Path:
	outDir = tmp_path_factory.mktemp("wine-bridge-hang-doc")
	return _compileFixture(HANG_DOC_C, outDir / "hang_doc64.exe", "x64", cpp=False, extraLibs=["-luser32"])


@pytest.fixture(scope="module")
def hypertextDemoExe(tmp_path_factory: pytest.TempPathFactory) -> Path:
	outDir = tmp_path_factory.mktemp("wine-bridge-hypertext-demo")
	return _compileFixture(_hypertextDemoSource(), outDir / "hypertext_demo64.exe", "x64", cpp=False)


@pytest.fixture(scope="module")
def ia2DemoExe(tmp_path_factory: pytest.TempPathFactory) -> Path:
	outDir = tmp_path_factory.mktemp("wine-bridge-ia2-demo")
	return _compileFixture(BROWSE_IA2_DEMO_C, outDir / "browse_ia2_demo64.exe", "x64", cpp=False)


def _windowOfClass(bridge: Any, className: str) -> int:
	event = bridge.pumpUntil(
		lambda: next(
			(
				e
				for e in reversed(bridge.a11yEvents)
				if (e.get("snapshot") or {}).get("windowClassName") == className
			),
			None,
		),
	)
	return int(event.get("hwnd") or event["snapshot"]["hwnd"])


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


def _waitState(path: Path, key: str, timeout: float = 60.0) -> dict[str, Any]:
	deadline = time.monotonic() + timeout
	while time.monotonic() < deadline:
		state = _readState(path)
		if state.get(key):
			return state
		time.sleep(0.1)
	raise AssertionError(f"{path} never gave {key}: {_readState(path)}")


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


def test_threadGivenAHookedThreadsIdIsHookedAgain(
	tmp_path: Path,
	wineBrowsePrefix: Path,  # noqa: F811
	wineBrowseBuild: Path,  # noqa: F811
	threadReuseExe: Path,
) -> None:
	statePath = tmp_path / "reuse-state.json"
	with _browseSession(tmp_path / "desktop"):
		bridge = _DirectWineBridge(tmp_path, wineBrowsePrefix, wineBrowseBuild)
		try:
			sess = bridge.waitSession()
			bridge.spawn(threadReuseExe, _winPath(statePath))
			state = _waitState(statePath, "first")
			# The bridge hooks the thread to reach the window's provider.
			assert _objectProps(sess, state["first"])["name"] == "Reused Thread Provider"

			# That thread ends, and another, perhaps given its id, runs a second such window, which
			# the bridge must hook in its turn.
			statePath.with_name(statePath.name + ".next").write_text("", encoding="utf-8")
			state = _waitState(statePath, "second")
			second = _objectProps(sess, state["second"])
			assert second["name"] == "Reused Thread Provider", state
		finally:
			bridge.close()


def test_ia2ObjectsOfOneWindowAreToldApart(
	tmp_path: Path,
	wineBrowsePrefix: Path,  # noqa: F811
	wineBrowseBuild: Path,  # noqa: F811
	ia2DemoExe: Path,
) -> None:
	with _browseSession(tmp_path / "desktop"):
		bridge = _DirectWineBridge(tmp_path, wineBrowsePrefix, wineBrowseBuild)
		try:
			sess = bridge.waitSession()
			bridge.spawn(ia2DemoExe)
			fg = bridge.pumpUntil(
				lambda: next(
					(
						e
						for e in reversed(bridge.a11yEvents)
						if (e.get("snapshot") or {}).get("windowClassName") == "LindaBrowseIa2Demo"
					),
					None,
				),
			)
			hwnd = int(fg.get("hwnd") or fg["snapshot"]["hwnd"])

			# The document's children are objects of their own, as in a browser, all in its one window,
			# reached by child id as a WinEvent names them.
			def child(childId: int) -> dict[str, Any]:
				return sess.call("a11y.getObjectProps", {"id": f"w:{hwnd:x}:-4:{childId}"}, timeout=10.0)[
					"snapshot"
				]

			link = child(3)
			button = child(4)
			check = child(6)
			assert (link["name"], button["name"], check["name"]) == ("IA2 Link", "IA2 Button", "IA2 Agree")
			assert len({link["id"], button["id"], check["id"]}) == 3, (link["id"], button["id"], check["id"])

			# Each id goes on naming its own object, for reading and for acting on.
			def byId(objectId: str) -> dict[str, Any]:
				return sess.call("a11y.getObjectProps", {"id": objectId}, timeout=10.0)["snapshot"]

			assert byId(link["id"])["name"] == "IA2 Link"
			assert "CHECKED" not in byId(check["id"])["states"]
			assert sess.call("a11y.doAction", {"id": check["id"]}, timeout=10.0)["ok"] is True
			assert "CHECKED" in byId(check["id"])["states"]
			assert byId(button["id"])["name"] == "IA2 Button"

			parent = sess.call("a11y.navigate", {"id": check["id"], "direction": "parent"}, timeout=10.0)
			assert parent["snapshot"]["name"] == "Wine Browse IA2 Demo"
		finally:
			bridge.close()


def test_ia2DocumentValueTooLongForARequestIsRefused(
	tmp_path: Path,
	wineBrowsePrefix: Path,  # noqa: F811
	wineBrowseBuild: Path,  # noqa: F811
	ia2DemoExe: Path,
) -> None:
	with _browseSession(tmp_path / "desktop"):
		bridge = _DirectWineBridge(tmp_path, wineBrowsePrefix, wineBrowseBuild)
		try:
			sess = bridge.waitSession()
			bridge.spawn(ia2DemoExe)
			hwnd = _windowOfClass(bridge, "LindaBrowseIa2Demo")
			res = sess.call("vbuf.render", {"hwnd": hwnd, "api": "ia2"}, timeout=10.0)
			assert res["ok"] is True
			dh = int(res["docHandle"])
			inputId = next(
				nid
				for nid in range(1, 80)
				if (
					sess.call("vbuf.getObject", {"docHandle": dh, "nodeId": nid}, timeout=5.0).get("snapshot")
					or {}
				).get("name")
				== "IA2 Input"
			)

			# The document lives in the application, which is sent the value in a request of a fixed
			# size: a value that fits is set, one that does not is refused rather than set cut short.
			setValue = {"docHandle": dh, "nodeId": inputId}
			assert sess.call("vbuf.setValue", {**setValue, "value": "short"}, timeout=5.0)["ok"] is True
			assert sess.call("vbuf.setValue", {**setValue, "value": "x" * 1100}, timeout=5.0)["ok"] is False
		finally:
			bridge.close()


def test_outOfProcessUiaDocumentUpdatesReplaceTheirSubtree(
	tmp_path: Path,
	wineBrowsePrefix: Path,  # noqa: F811
	wineBrowseBuild: Path,  # noqa: F811
	plainDocExe: Path,
) -> None:
	with _browseSession(tmp_path / "desktop"):
		bridge = _DirectWineBridge(tmp_path, wineBrowsePrefix, wineBrowseBuild)
		try:
			sess = bridge.waitSession()
			bridge.spawn(plainDocExe)
			hwnd = _windowOfClass(bridge, "LindaPlainDoc")
			res = sess.call("vbuf.render", {"hwnd": hwnd}, timeout=15.0)
			assert res["ok"] is True
			assert res["backend"] == "uia"
			dh = int(res["docHandle"])

			# Each update is a replacement of a node's subtree, which Linda applies only when the stream
			# says which node it replaces.
			update = bridge.pumpUntil(
				lambda: next((u for u in bridge.vbufUpdates if int(u.get("docHandle") or 0) == dh), None),
				timeout=15.0,
			)
			units = base64.b64decode(update.get("streamB64") or "")
			assert units[:2] == "S".encode("utf-16-le"), units[:40]
		finally:
			bridge.close()


def test_renderOfAHungWindowReturnsPromptly(
	tmp_path: Path,
	wineBrowsePrefix: Path,  # noqa: F811
	wineBrowseBuild: Path,  # noqa: F811
	hangDocExe: Path,
) -> None:
	_ensureSourceOnPath()
	from linuxPlatform.wine import protocol

	signalPath = tmp_path / "hang-now"
	with _browseSession(tmp_path / "desktop"):
		bridge = _DirectWineBridge(tmp_path, wineBrowsePrefix, wineBrowseBuild)
		try:
			sess = bridge.waitSession()
			bridge.spawn(hangDocExe, _winPath(signalPath))
			hwnd = _windowOfClass(bridge, "LindaHangDoc")
			signalPath.write_text("", encoding="utf-8")
			# Wine counts a window hung once its thread has taken no message for 5 s.
			time.sleep(7.0)

			# The request to the application fails at once; the bridge must not then wait on the
			# application itself, holding the lock every document operation needs.
			started = time.monotonic()
			with contextlib.suppress(protocol.WineRpcError):
				sess.call("vbuf.render", {"hwnd": hwnd}, timeout=40.0)
			assert time.monotonic() - started < 8.0
		finally:
			bridge.close()


def test_ia2EmbeddedObjectsAreTheHypertextsOwn(
	tmp_path: Path,
	wineBrowsePrefix: Path,  # noqa: F811
	wineBrowseBuild: Path,  # noqa: F811
	hypertextDemoExe: Path,
) -> None:
	_ensureSourceOnPath()
	from linuxPlatform import vbufLib
	from linuxPlatform.wine.vbuf import decodeStreamPayload

	with _browseSession(tmp_path / "desktop"):
		bridge = _DirectWineBridge(tmp_path, wineBrowsePrefix, wineBrowseBuild)
		try:
			sess = bridge.waitSession()
			bridge.spawn(hypertextDemoExe)
			hwnd = _windowOfClass(bridge, "LindaBrowseIa2Demo")
			res = sess.call("vbuf.render", {"hwnd": hwnd, "api": "ia2"}, timeout=10.0)
			assert res["ok"] is True
			handle = vbufLib.create()
			try:
				vbufLib.build(handle, decodeStreamPayload(res))
				lib = vbufLib.lib()
				text = vbufLib.VBuf_getTextInRange(handle, 0, lib.VBuf_getTextLength(handle), False) or ""
			finally:
				vbufLib.destroy(handle)
			# The paragraph reads once, its link where the paragraph's text puts it.
			assert "Hello link world" in " ".join(text.split()), repr(text)
		finally:
			bridge.close()
