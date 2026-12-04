#include "controller_ipc.h"
#include "controller_ncalrpc_srv.h"
#include "linda_utf.h"
#include "linda_wine_sys.h"

#include <fcntl.h>
#include <io.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static HANDLE g_stop_event = NULL;
static SERVICE_STATUS_HANDLE g_svc_status_handle = NULL;
static SERVICE_STATUS g_svc_status;
static const wchar_t *g_svc_explicit_ep = NULL;

/* Hidden top-level window matching NVDA's main wx window so Windows screen-reader
 * libraries such as Tolk (FindWindowW(L"wxWindowClassNR", L"NVDA")) and apps checking
 * SPI_GETSCREENREADER detect Linda while it is running (issue #107). */
static const wchar_t k_sentinel_class[] = L"wxWindowClassNR";
static const wchar_t k_sentinel_title[] = L"NVDA";
static const wchar_t k_sentinel_mutex_prefix[] = L"Local\\LindaNvdaSentinelWindow";

#define WM_SENTINEL_SYNC (WM_APP + 1)
#define WM_SENTINEL_STOP (WM_APP + 2)
#define SENTINEL_POLL_MS 500u
#define SENTINEL_MAX_HANDOFFS 5u

typedef struct {
	HWND hwnd;
	bool class_registered;
	bool spi_applied;
	bool spi_have_prev;
	BOOL spi_prev;
} sentinel_state_t;

static HANDLE g_sentinel_thread = NULL;
static volatile LONG g_sentinel_thread_id = 0;
static HANDLE g_sentinel_ready_event = NULL;
static volatile LONG g_sentinel_stopping = 0;
static HANDLE g_sentinel_child_proc = NULL;
static HANDLE g_sentinel_child_stop = NULL;

static void sentinel_poke(void) {
	DWORD tid = (DWORD)InterlockedCompareExchange(&g_sentinel_thread_id, 0, 0);
	if (tid != 0 && InterlockedCompareExchange(&g_sentinel_stopping, 0, 0) == 0) {
		PostThreadMessageW(tid, WM_SENTINEL_SYNC, 0, 0);
	}
}

static LRESULT CALLBACK sentinel_wnd_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
	if (msg == WM_CLOSE) {
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wp, lp);
}

static bool is_on_winsta0(void) {
	wchar_t ws_name[128] = L"";
	DWORD needed = 0;
	HWINSTA cur_ws = GetProcessWindowStation();
	if (!cur_ws ||
	    !GetUserObjectInformationW(cur_ws, UOI_NAME, ws_name, sizeof(ws_name), &needed) ||
	    _wcsicmp(ws_name, L"WinSta0") != 0) {
		return false;
	}
	return true;
}

static bool is_on_interactive_desktop(void) {
	if (!is_on_winsta0()) {
		return false;
	}
	wchar_t desk_name[128] = L"";
	DWORD needed = 0;
	HDESK cur_desk = GetThreadDesktop(GetCurrentThreadId());
	if (!cur_desk ||
	    !GetUserObjectInformationW(cur_desk, UOI_NAME, desk_name, sizeof(desk_name), &needed) ||
	    _wcsicmp(desk_name, L"Default") != 0) {
		return false;
	}
	return true;
}

/* Key the sentinel mutex by the current desktop's root HWND so two sentinels on the same desktop
 * deduplicate cleanly while a sentinel launched on another desktop or Wine session (e.g. Proton's
 * game desktop vs an earlier services.exe desktop) is never blocked from creating its own window. */
static HANDLE acquire_desktop_sentinel_mutex(void) {
	HWND desk_hwnd = GetDesktopWindow();
	wchar_t desk_name[64] = L"Default";
	DWORD needed = 0;
	HDESK cur_desk = GetThreadDesktop(GetCurrentThreadId());
	if (cur_desk) {
		GetUserObjectInformationW(cur_desk, UOI_NAME, desk_name, sizeof(desk_name), &needed);
		desk_name[63] = L'\0';
	}
	for (wchar_t *p = desk_name; *p; ++p) {
		if (*p == L'\\' || *p == L'/') {
			*p = L'_';
		}
	}
	wchar_t mtx_name[160];
	_snwprintf(
		mtx_name,
		160,
		L"%ls.%ls.%llx",
		k_sentinel_mutex_prefix,
		desk_name,
		(unsigned long long)(uintptr_t)desk_hwnd
	);
	mtx_name[159] = L'\0';
	HANDLE mtx = CreateMutexW(NULL, FALSE, mtx_name);
	if (mtx && GetLastError() == ERROR_ALREADY_EXISTS) {
		CloseHandle(mtx);
		return NULL;
	}
	return mtx;
}

static BOOL CALLBACK enum_find_sentinel_cb(HWND hwnd, LPARAM lp) {
	wchar_t cls[64] = L"";
	wchar_t title[64] = L"";
	if (GetClassNameW(hwnd, cls, 64) > 0 && wcscmp(cls, k_sentinel_class) == 0 &&
	    GetWindowTextW(hwnd, title, 64) > 0 && wcscmp(title, k_sentinel_title) == 0) {
		*(bool *)lp = true;
		return FALSE;
	}
	return TRUE;
}

static bool desktop_has_sentinel_window(HDESK desk) {
	if (!desk) {
		return false;
	}
	bool found = false;
	EnumDesktopWindows(desk, enum_find_sentinel_cb, (LPARAM)&found);
	return found;
}

/* True when WinSta0\Default currently has no visible wxWindowClassNR/"NVDA" sentinel window
 * (for example, because explorer.exe exited and a new explorer.exe recreated Default's desktop
 * window after our sentinel window was created). */
static bool default_desktop_lacks_sentinel(void) {
	HDESK own_desk = GetThreadDesktop(GetCurrentThreadId());
	if (own_desk && !desktop_has_sentinel_window(own_desk)) {
		return true;
	}
	HDESK cur_default = OpenDesktopW(L"Default", 0, FALSE, DESKTOP_ENUMERATE | DESKTOP_READOBJECTS);
	if (!cur_default) {
		return FindWindowW(k_sentinel_class, k_sentinel_title) == NULL;
	}
	bool has_sentinel = desktop_has_sentinel_window(cur_default);
	CloseDesktop(cur_default);
	return !has_sentinel;
}

static bool ensure_interactive_desktop(void) {
	if (is_on_interactive_desktop()) {
		return true;
	}
	wchar_t ws_name[128] = L"";
	DWORD needed = 0;
	HWINSTA cur_ws = GetProcessWindowStation();
	if (!cur_ws ||
	    !GetUserObjectInformationW(cur_ws, UOI_NAME, ws_name, sizeof(ws_name), &needed) ||
	    _wcsicmp(ws_name, L"WinSta0") != 0) {
		HWINSTA ws = OpenWindowStationW(L"WinSta0", FALSE, WINSTA_ALL_ACCESS);
		if (!ws) {
			ws = OpenWindowStationW(L"WinSta0", FALSE, MAXIMUM_ALLOWED);
		}
		if (ws) {
			if (!SetProcessWindowStation(ws)) {
				CloseWindowStation(ws);
			}
		}
	}

	wchar_t desk_name[128] = L"";
	needed = 0;
	HDESK cur_desk = GetThreadDesktop(GetCurrentThreadId());
	if (!cur_desk ||
	    !GetUserObjectInformationW(cur_desk, UOI_NAME, desk_name, sizeof(desk_name), &needed) ||
	    _wcsicmp(desk_name, L"Default") != 0) {
		HDESK desk = OpenDesktopW(
			L"Default",
			0,
			FALSE,
			DESKTOP_CREATEWINDOW | DESKTOP_WRITEOBJECTS | DESKTOP_READOBJECTS | DESKTOP_ENUMERATE
		);
		if (!desk) {
			desk = OpenDesktopW(L"Default", 0, FALSE, MAXIMUM_ALLOWED);
		}
		if (desk) {
			if (!SetThreadDesktop(desk)) {
				CloseDesktop(desk);
			}
		}
	}
	return is_on_interactive_desktop();
}

static bool spawn_sentinel_child(
	DWORD parent_pid,
	unsigned int handoff,
	HANDLE *out_proc,
	HANDLE *out_stop_evt
) {
	if (out_proc) {
		*out_proc = NULL;
	}
	if (out_stop_evt) {
		*out_stop_evt = NULL;
	}
	wchar_t exe_path[MAX_PATH];
	DWORD n = GetModuleFileNameW(NULL, exe_path, MAX_PATH);
	if (n == 0 || n >= MAX_PATH) {
		return false;
	}
	HANDLE stop_evt = NULL;
	if (parent_pid != 0 && out_stop_evt != NULL) {
		wchar_t stop_name[128];
		_snwprintf(stop_name, 128, L"Local\\LindaNvdaSentinelStop.%lu", (unsigned long)parent_pid);
		stop_name[127] = L'\0';
		stop_evt = CreateEventW(NULL, TRUE, FALSE, stop_name);
		if (!stop_evt) {
			return false;
		}
		ResetEvent(stop_evt);
	}

	wchar_t cmd[MAX_PATH + 96];
	_snwprintf(
		cmd,
		MAX_PATH + 96,
		L"\"%ls\" --sentinel --parent-pid %lu --handoff %u",
		exe_path,
		(unsigned long)parent_pid,
		handoff
	);
	cmd[MAX_PATH + 95] = L'\0';

	wchar_t desktop[] = L"WinSta0\\Default";
	STARTUPINFOW si;
	PROCESS_INFORMATION pi;
	memset(&si, 0, sizeof(si));
	memset(&pi, 0, sizeof(pi));
	si.cb = sizeof(si);
	si.lpDesktop = desktop;
	if (!CreateProcessW(exe_path, cmd, NULL, NULL, FALSE, CREATE_NO_WINDOW, NULL, NULL, &si, &pi)) {
		if (stop_evt) {
			CloseHandle(stop_evt);
		}
		return false;
	}
	CloseHandle(pi.hThread);
	if (out_proc) {
		*out_proc = pi.hProcess;
	} else {
		CloseHandle(pi.hProcess);
	}
	if (out_stop_evt) {
		*out_stop_evt = stop_evt;
	} else if (stop_evt) {
		CloseHandle(stop_evt);
	}
	return true;
}

static void sentinel_apply(sentinel_state_t *st, bool host_alive) {
	if (st->hwnd) {
		HDESK cur_desk = GetThreadDesktop(GetCurrentThreadId());
		if (!IsWindow(st->hwnd) || FindWindowW(k_sentinel_class, k_sentinel_title) == NULL ||
		    (cur_desk && !desktop_has_sentinel_window(cur_desk))) {
			DestroyWindow(st->hwnd);
			st->hwnd = NULL;
		}
	}
	if (host_alive) {
		if (!st->hwnd && st->class_registered &&
		    FindWindowW(k_sentinel_class, k_sentinel_title) == NULL) {
			/* Invisible top-level WS_POPUP (not HWND_MESSAGE) so FindWindowW finds it across processes. */
			st->hwnd = CreateWindowExW(
				WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
				k_sentinel_class,
				k_sentinel_title,
				WS_POPUP,
				0,
				0,
				0,
				0,
				NULL,
				NULL,
				GetModuleHandleW(NULL),
				NULL
			);
		}
		if (!st->spi_applied) {
			BOOL prev = FALSE;
			if (SystemParametersInfoW(SPI_GETSCREENREADER, 0, &prev, 0)) {
				st->spi_prev = prev;
				st->spi_have_prev = true;
			} else {
				st->spi_prev = FALSE;
				st->spi_have_prev = false;
			}
			if (!st->spi_have_prev || !st->spi_prev) {
				SystemParametersInfoW(SPI_SETSCREENREADER, TRUE, NULL, SPIF_SENDCHANGE);
			}
			st->spi_applied = true;
		}
	} else {
		if (st->hwnd) {
			DestroyWindow(st->hwnd);
			st->hwnd = NULL;
		}
		if (st->spi_applied) {
			if (!st->spi_have_prev || !st->spi_prev) {
				SystemParametersInfoW(SPI_SETSCREENREADER, FALSE, NULL, SPIF_SENDCHANGE);
			}
			st->spi_applied = false;
		}
	}
}

static void sentinel_sync(sentinel_state_t *st) {
	if (InterlockedCompareExchange(&g_sentinel_stopping, 0, 0) != 0) {
		return;
	}
	bool alive = linda_ctlr_ipc_is_connected();
	if (!alive) {
		alive = (linda_ctlr_ipc_test_if_running() == ERROR_SUCCESS);
	}
	if (InterlockedCompareExchange(&g_sentinel_stopping, 0, 0) != 0) {
		return;
	}
	sentinel_apply(st, alive);
}

static DWORD WINAPI sentinel_thread_proc(LPVOID param) {
	bool switch_to_default = (param != NULL);
	/* Switch to WinSta0\Default BEFORE touching the thread's user32 message queue, because
	 * SetThreadDesktop fails with ERROR_BUSY once PeekMessageW has created a queue. In --system
	 * mode (switch_to_default == false), stay on the inherited desktop if already on WinSta0. */
	if ((switch_to_default || !is_on_winsta0()) && !ensure_interactive_desktop()) {
		if (g_sentinel_ready_event) {
			SetEvent(g_sentinel_ready_event);
		}
		return 0;
	}

	HANDLE sentinel_mtx = acquire_desktop_sentinel_mutex();
	if (!sentinel_mtx) {
		if (g_sentinel_ready_event) {
			SetEvent(g_sentinel_ready_event);
		}
		return 0;
	}

	MSG msg;
	/* Force creation of this thread's message queue before signaling ready or posting messages. */
	PeekMessageW(&msg, NULL, WM_USER, WM_USER, PM_NOREMOVE);

	sentinel_state_t st;
	memset(&st, 0, sizeof(st));

	WNDCLASSEXW wc;
	memset(&wc, 0, sizeof(wc));
	wc.cbSize = sizeof(wc);
	wc.lpfnWndProc = sentinel_wnd_proc;
	wc.hInstance = GetModuleHandleW(NULL);
	wc.lpszClassName = k_sentinel_class;
	if (RegisterClassExW(&wc) != 0 || GetLastError() == ERROR_CLASS_ALREADY_EXISTS) {
		st.class_registered = true;
	}

	UINT_PTR timer_id = SetTimer(NULL, 0, SENTINEL_POLL_MS, NULL);
	sentinel_sync(&st);
	if (g_sentinel_ready_event) {
		SetEvent(g_sentinel_ready_event);
	}

	while (InterlockedCompareExchange(&g_sentinel_stopping, 0, 0) == 0 &&
	       GetMessageW(&msg, NULL, 0, 0) > 0) {
		if (msg.hwnd == NULL && msg.message == WM_SENTINEL_STOP) {
			break;
		}
		if (msg.hwnd == NULL && (msg.message == WM_TIMER || msg.message == WM_SENTINEL_SYNC)) {
			sentinel_sync(&st);
			continue;
		}
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}

	if (timer_id != 0) {
		KillTimer(NULL, timer_id);
	}
	sentinel_apply(&st, false);
	if (st.class_registered) {
		UnregisterClassW(k_sentinel_class, GetModuleHandleW(NULL));
	}
	if (sentinel_mtx) {
		CloseHandle(sentinel_mtx);
	}
	return 0;
}

static int run_sentinel_process(
	DWORD parent_pid,
	HANDLE existing_sys_exit_event,
	bool switch_to_default,
	unsigned int handoff
) {
	FreeConsole();
	HANDLE own_sys_exit = NULL;
	HANDLE sys_exit_event = existing_sys_exit_event;
	if (!sys_exit_event) {
		/* Mark as Wine system process so this sentinel helper never blocks wineserver -w. */
		own_sys_exit = linda_wine_make_process_system();
		sys_exit_event = own_sys_exit;
	}

	/* In --sentinel mode (spawned by --service) ensure we are on WinSta0\Default. In --system
	 * mode (launched alongside the game via PROTON_REMOTE_DEBUG_CMD), stay on the inherited
	 * desktop if already on WinSta0 so we match the game's exact desktop instance. */
	if ((switch_to_default || !is_on_winsta0()) && !ensure_interactive_desktop()) {
		if (own_sys_exit) {
			CloseHandle(own_sys_exit);
		}
		return 1;
	}

	HANDLE sentinel_mtx = acquire_desktop_sentinel_mutex();
	if (!sentinel_mtx) {
		if (own_sys_exit) {
			CloseHandle(own_sys_exit);
		}
		return 0;
	}

	HANDLE parent_proc = NULL;
	HANDLE stop_evt = NULL;
	if (parent_pid != 0) {
		parent_proc = OpenProcess(SYNCHRONIZE, FALSE, parent_pid);
		if (!parent_proc) {
			if (sentinel_mtx) {
				CloseHandle(sentinel_mtx);
			}
			if (own_sys_exit) {
				CloseHandle(own_sys_exit);
			}
			return 0;
		}
		wchar_t stop_name[128];
		_snwprintf(stop_name, 128, L"Local\\LindaNvdaSentinelStop.%lu", (unsigned long)parent_pid);
		stop_name[127] = L'\0';
		stop_evt = CreateEventW(NULL, TRUE, FALSE, stop_name);
	}

	InterlockedExchange(&g_sentinel_stopping, 0);
	InterlockedExchange(&g_sentinel_thread_id, (LONG)GetCurrentThreadId());

	MSG msg;
	PeekMessageW(&msg, NULL, WM_USER, WM_USER, PM_NOREMOVE);

	sentinel_state_t st;
	memset(&st, 0, sizeof(st));

	WNDCLASSEXW wc;
	memset(&wc, 0, sizeof(wc));
	wc.cbSize = sizeof(wc);
	wc.lpfnWndProc = sentinel_wnd_proc;
	wc.hInstance = GetModuleHandleW(NULL);
	wc.lpszClassName = k_sentinel_class;
	if (RegisterClassExW(&wc) != 0 || GetLastError() == ERROR_CLASS_ALREADY_EXISTS) {
		st.class_registered = true;
	}

	linda_ctlr_ipc_set_state_callback(sentinel_poke);
	sentinel_sync(&st);

	HANDLE waits[3];
	DWORD n_waits = 0;
	if (stop_evt) {
		waits[n_waits++] = stop_evt;
	}
	if (parent_proc) {
		waits[n_waits++] = parent_proc;
	}
	if (sys_exit_event) {
		waits[n_waits++] = sys_exit_event;
	}

	for (;;) {
		DWORD wr = MsgWaitForMultipleObjects(n_waits, waits, FALSE, SENTINEL_POLL_MS, QS_ALLINPUT);
		if (wr < WAIT_OBJECT_0 + n_waits) {
			break;
		}
		if (wr == WAIT_TIMEOUT) {
			sentinel_sync(&st);
			if (st.spi_applied && handoff < SENTINEL_MAX_HANDOFFS &&
			    default_desktop_lacks_sentinel()) {
				/* explorer.exe replaced WinSta0\Default after this sentinel started:
				 * release our desktop mutex first, then spawn a fresh replacement process
				 * that connects to the new explorer.exe desktop instance. */
				sentinel_apply(&st, false);
				if (sentinel_mtx) {
					CloseHandle(sentinel_mtx);
					sentinel_mtx = NULL;
				}
				if (spawn_sentinel_child(parent_pid, handoff + 1, NULL, NULL)) {
					break;
				}
				sentinel_mtx = acquire_desktop_sentinel_mutex();
			}
			continue;
		}
		if (wr == WAIT_OBJECT_0 + n_waits) {
			bool stop_now = false;
			bool need_sync = false;
			while (PeekMessageW(&msg, NULL, 0, 0, PM_REMOVE)) {
				if (msg.message == WM_QUIT || (msg.hwnd == NULL && msg.message == WM_SENTINEL_STOP)) {
					stop_now = true;
					break;
				}
				if (msg.hwnd == NULL && msg.message == WM_SENTINEL_SYNC) {
					need_sync = true;
					continue;
				}
				TranslateMessage(&msg);
				DispatchMessageW(&msg);
			}
			if (stop_now) {
				break;
			}
			if (need_sync) {
				sentinel_sync(&st);
			}
			continue;
		}
		break;
	}

	linda_ctlr_ipc_set_state_callback(NULL);
	InterlockedExchange(&g_sentinel_stopping, 1);
	InterlockedExchange(&g_sentinel_thread_id, 0);
	sentinel_apply(&st, false);
	if (st.class_registered) {
		UnregisterClassW(k_sentinel_class, GetModuleHandleW(NULL));
	}
	linda_ctlr_ipc_shutdown(true);
	if (stop_evt) {
		CloseHandle(stop_evt);
	}
	if (parent_proc) {
		CloseHandle(parent_proc);
	}
	if (sentinel_mtx) {
		CloseHandle(sentinel_mtx);
	}
	if (own_sys_exit) {
		CloseHandle(own_sys_exit);
	}
	return 0;
}

static void sentinel_start(bool wait_initial, bool prefer_child, bool switch_to_default) {
	InterlockedExchange(&g_sentinel_stopping, 0);
	/* In --service mode (or whenever this process is not already on WinSta0\Default), spawn a
	 * dedicated Wine system helper directly on WinSta0\Default via STARTUPINFOW.lpDesktop so
	 * FindWindowW(L"wxWindowClassNR", L"NVDA") succeeds even under Proton's services.exe. */
	bool need_child =
		prefer_child || (switch_to_default ? !is_on_interactive_desktop() : !is_on_winsta0());
	if (need_child) {
		if (spawn_sentinel_child(
				GetCurrentProcessId(), 0, &g_sentinel_child_proc, &g_sentinel_child_stop
			)) {
			return;
		}
	}

	g_sentinel_ready_event = CreateEventW(NULL, TRUE, FALSE, NULL);
	DWORD tid = 0;
	g_sentinel_thread = CreateThread(
		NULL,
		0,
		sentinel_thread_proc,
		switch_to_default ? (LPVOID)1 : NULL,
		0,
		&tid
	);
	if (!g_sentinel_thread) {
		if (g_sentinel_ready_event) {
			CloseHandle(g_sentinel_ready_event);
			g_sentinel_ready_event = NULL;
		}
		return;
	}
	InterlockedExchange(&g_sentinel_thread_id, (LONG)tid);
	linda_ctlr_ipc_set_state_callback(sentinel_poke);
	if (wait_initial && g_sentinel_ready_event) {
		WaitForSingleObject(g_sentinel_ready_event, 1500);
	}
}

static void sentinel_stop(void) {
	linda_ctlr_ipc_set_state_callback(NULL);
	InterlockedExchange(&g_sentinel_stopping, 1);
	if (g_sentinel_child_stop) {
		SetEvent(g_sentinel_child_stop);
	}
	if (g_sentinel_child_proc) {
		WaitForSingleObject(g_sentinel_child_proc, 2000);
		CloseHandle(g_sentinel_child_proc);
		g_sentinel_child_proc = NULL;
	}
	if (g_sentinel_child_stop) {
		CloseHandle(g_sentinel_child_stop);
		g_sentinel_child_stop = NULL;
	}
	DWORD tid = (DWORD)InterlockedExchange(&g_sentinel_thread_id, 0);
	if (tid != 0) {
		PostThreadMessageW(tid, WM_SENTINEL_STOP, 0, 0);
	}
	if (g_sentinel_thread) {
		WaitForSingleObject(g_sentinel_thread, 2000);
		CloseHandle(g_sentinel_thread);
		g_sentinel_thread = NULL;
	}
	if (g_sentinel_ready_event) {
		CloseHandle(g_sentinel_ready_event);
		g_sentinel_ready_event = NULL;
	}
}

static void report_service_state(DWORD state, DWORD exit_code, DWORD wait_hint) {
	if (!g_svc_status_handle) {
		return;
	}
	g_svc_status.dwServiceType = SERVICE_WIN32_OWN_PROCESS;
	g_svc_status.dwCurrentState = state;
	g_svc_status.dwControlsAccepted =
		(state == SERVICE_START_PENDING) ? 0 : (SERVICE_ACCEPT_STOP | SERVICE_ACCEPT_SHUTDOWN);
	g_svc_status.dwWin32ExitCode = exit_code;
	g_svc_status.dwWaitHint = wait_hint;
	SetServiceStatus(g_svc_status_handle, &g_svc_status);
}

static void WINAPI ncalrpc_service_ctrl_handler(DWORD ctrl) {
	if (ctrl == SERVICE_CONTROL_STOP || ctrl == SERVICE_CONTROL_SHUTDOWN) {
		report_service_state(SERVICE_STOP_PENDING, 0, 2000);
		if (g_stop_event) {
			SetEvent(g_stop_event);
		}
	}
}

static void WINAPI ncalrpc_service_main(DWORD argc, LPWSTR *argv) {
	(void)argc;
	(void)argv;
	g_svc_status_handle = RegisterServiceCtrlHandlerW(L"LindaNcalrpcHost", ncalrpc_service_ctrl_handler);
	if (!g_svc_status_handle) {
		return;
	}
	memset(&g_svc_status, 0, sizeof(g_svc_status));
	g_stop_event = CreateEventW(NULL, TRUE, FALSE, NULL);
	if (!g_stop_event) {
		report_service_state(SERVICE_STOPPED, ERROR_OUTOFMEMORY, 0);
		return;
	}
	wchar_t ep[256] = L"";
	linda_ctlr_srv_err_t rc = linda_ctlr_srv_start(g_svc_explicit_ep, ep, 256);
	if (rc == LINDA_CTLR_SRV_ERR_ALREADY_RUNNING) {
		report_service_state(SERVICE_RUNNING, 0, 0);
		CloseHandle(g_stop_event);
		g_stop_event = NULL;
		report_service_state(SERVICE_STOPPED, 0, 0);
		return;
	}
	if (rc != LINDA_CTLR_SRV_OK) {
		CloseHandle(g_stop_event);
		g_stop_event = NULL;
		report_service_state(SERVICE_STOPPED, ERROR_SERVICE_SPECIFIC_ERROR, 0);
		return;
	}
	report_service_state(SERVICE_RUNNING, 0, 0);
	sentinel_start(false, true, true);
	WaitForSingleObject(g_stop_event, INFINITE);
	sentinel_stop();
	linda_ctlr_srv_stop(true);
	linda_ctlr_ipc_shutdown(true);
	CloseHandle(g_stop_event);
	g_stop_event = NULL;
	report_service_state(SERVICE_STOPPED, 0, 0);
}

static BOOL WINAPI console_ctrl_handler(DWORD ctrl_type) {
	(void)ctrl_type;
	if (g_stop_event) {
		SetEvent(g_stop_event);
	}
	return TRUE;
}

int wmain(int argc, wchar_t **argv);

int wmain(int argc, wchar_t **argv) {
	const wchar_t *explicit_ep = NULL;
	bool exit_on_stdin_eof = false;
	bool service_mode = false;
	bool system_mode = false;
	bool sentinel_mode = false;
	DWORD parent_pid = 0;
	unsigned int handoff = 0;
	for (int i = 1; i < argc; ++i) {
		if (wcscmp(argv[i], L"--endpoint") == 0 && i + 1 < argc) {
			explicit_ep = argv[++i];
		} else if (wcscmp(argv[i], L"--stdin-eof") == 0) {
			exit_on_stdin_eof = true;
		} else if (wcscmp(argv[i], L"--service") == 0) {
			service_mode = true;
		} else if (wcscmp(argv[i], L"--system") == 0) {
			system_mode = true;
		} else if (wcscmp(argv[i], L"--sentinel") == 0) {
			sentinel_mode = true;
		} else if (wcscmp(argv[i], L"--parent-pid") == 0 && i + 1 < argc) {
			parent_pid = (DWORD)wcstoul(argv[++i], NULL, 10);
		} else if (wcscmp(argv[i], L"--handoff") == 0 && i + 1 < argc) {
			handoff = (unsigned int)wcstoul(argv[++i], NULL, 10);
		}
	}

	if (sentinel_mode) {
		return run_sentinel_process(parent_pid, NULL, true, handoff);
	}

	if (service_mode) {
		FreeConsole();
		g_svc_explicit_ep = explicit_ep;
		static wchar_t svc_name[] = L"LindaNcalrpcHost";
		SERVICE_TABLE_ENTRYW table[] = {
			{svc_name, ncalrpc_service_main},
			{NULL, NULL},
		};
		if (StartServiceCtrlDispatcherW(table)) {
			return 0;
		}
		if (GetLastError() != ERROR_FAILED_SERVICE_CONTROLLER_CONNECT) {
			return 1;
		}
	}

	HANDLE sys_exit_event = NULL;
	if (system_mode) {
		FreeConsole();
		/* Mark as Wine system process so this host exits automatically when all non-system
		 * Windows processes in the prefix terminate (issue #107). */
		sys_exit_event = linda_wine_make_process_system();
	}

	_setmode(_fileno(stdout), _O_BINARY);
	setvbuf(stdout, NULL, _IONBF, 0);

	g_stop_event = CreateEventW(NULL, TRUE, FALSE, NULL);
	if (!g_stop_event) {
		if (sys_exit_event) {
			CloseHandle(sys_exit_event);
		}
		return 1;
	}
	SetConsoleCtrlHandler(console_ctrl_handler, TRUE);

	wchar_t ep[256] = L"";
	linda_ctlr_srv_err_t rc = linda_ctlr_srv_start(explicit_ep, ep, 256);
	if (rc == LINDA_CTLR_SRV_ERR_ALREADY_RUNNING) {
		printf("ALREADY_RUNNING\n");
		fflush(stdout);
		CloseHandle(g_stop_event);
		g_stop_event = NULL;
		if (system_mode) {
			/* Another instance (such as a prefix --service process) already holds the
			 * ncalrpc endpoint. Host a sentinel on our inherited desktop (such as Proton's
			 * game desktop via PROTON_REMOTE_DEBUG_CMD) so games on another desktop or
			 * Wine session still find wxWindowClassNR/"NVDA". */
			int sret = run_sentinel_process(0, sys_exit_event, false, 0);
			if (sys_exit_event) {
				CloseHandle(sys_exit_event);
			}
			return sret;
		}
		if (sys_exit_event) {
			CloseHandle(sys_exit_event);
		}
		return 0;
	}
	if (rc != LINDA_CTLR_SRV_OK) {
		fprintf(stderr, "linda_ncalrpc_host: start failed (%d)\n", (int)rc);
		CloseHandle(g_stop_event);
		if (sys_exit_event) {
			CloseHandle(sys_exit_event);
		}
		return 1;
	}

	/* Start sentinel thread and pre-register with Linda's Wine bridge server before READY. */
	sentinel_start(true, false, !system_mode);

	char *ep_utf8 = NULL;
	if (!linda_utf16_to_utf8(ep, &ep_utf8, NULL) || !ep_utf8) {
		free(ep_utf8);
		ep_utf8 = _strdup("");
	}
	printf("READY endpoint=%s pid=%lu\n", ep_utf8, (unsigned long)GetCurrentProcessId());
	fflush(stdout);
	free(ep_utf8);

	if (exit_on_stdin_eof) {
		char buf[64];
		while (fgets(buf, sizeof(buf), stdin) != NULL) {
			if (strncmp(buf, "quit", 4) == 0) {
				break;
			}
		}
	} else if (sys_exit_event != NULL) {
		HANDLE waits[2] = {g_stop_event, sys_exit_event};
		WaitForMultipleObjects(2, waits, FALSE, INFINITE);
	} else {
		WaitForSingleObject(g_stop_event, INFINITE);
	}

	sentinel_stop();
	linda_ctlr_srv_stop(true);
	linda_ctlr_ipc_shutdown(true);
	CloseHandle(g_stop_event);
	if (sys_exit_event) {
		CloseHandle(sys_exit_event);
	}
	return 0;
}
