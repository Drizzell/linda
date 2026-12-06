#include "bridge.h"
#include "linda_wine_sys.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define MAX_HOOKED_THREADS 256u

/* A hooked thread is recorded with a SYNCHRONIZE handle to it: while that is open Wine gives no other thread
 * its id, and once it is signaled the thread has ended, taking the hook with it. */
typedef struct {
	DWORD tid;
	HHOOK hhook;
	HANDLE thread;
} thread_hook_t;

static HMODULE g_hook32_mod = NULL;
static HOOKPROC g_hook32_proc = NULL;
static HWND g_bridge_sink = NULL;
static HANDLE g_parent_proc = NULL;
static thread_hook_t g_hooks[MAX_HOOKED_THREADS];

static bool thread_ended(HANDLE thread) {
	return thread && WaitForSingleObject(thread, 0) == WAIT_OBJECT_0;
}

static void clear_hook(size_t i, bool unhook) {
	if (unhook && g_hooks[i].hhook) {
		UnhookWindowsHookEx(g_hooks[i].hhook);
	}
	if (g_hooks[i].thread) {
		CloseHandle(g_hooks[i].thread);
	}
	memset(&g_hooks[i], 0, sizeof(g_hooks[i]));
}

static void record_hook(DWORD tid, HHOOK hk, HANDLE thread) {
	size_t slot = MAX_HOOKED_THREADS;
	for (size_t i = 0; i < MAX_HOOKED_THREADS && slot == MAX_HOOKED_THREADS; ++i) {
		if (g_hooks[i].tid == 0) {
			slot = i;
		}
	}
	for (size_t i = 0; i < MAX_HOOKED_THREADS && slot == MAX_HOOKED_THREADS; ++i) {
		if (thread_ended(g_hooks[i].thread)) {
			clear_hook(i, false);
			slot = i;
		}
	}
	if (slot == MAX_HOOKED_THREADS) {
		/* Evict slot 0 if full */
		clear_hook(0, true);
		slot = 0;
	}
	g_hooks[slot].tid = tid;
	g_hooks[slot].hhook = hk;
	g_hooks[slot].thread = thread;
}

static bool hook_thread(DWORD tid) {
	if (!tid || !g_hook32_mod || !g_hook32_proc) {
		return false;
	}
	for (size_t i = 0; i < MAX_HOOKED_THREADS; ++i) {
		if (g_hooks[i].tid == tid && g_hooks[i].hhook != NULL) {
			if (!thread_ended(g_hooks[i].thread)) {
				return true;
			}
			clear_hook(i, false);
			return false;
		}
	}
	HANDLE thread = OpenThread(SYNCHRONIZE, FALSE, tid);
	HHOOK hk = SetWindowsHookExW(WH_CALLWNDPROC, g_hook32_proc, g_hook32_mod, tid);
	if (!hk) {
		if (thread) {
			CloseHandle(thread);
		}
		return false;
	}
	record_hook(tid, hk, thread);
	return true;
}

static LRESULT CALLBACK helper_wnd_proc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
	if (msg == WM_LINDA_HOOK_THREAD) {
		return hook_thread((DWORD)wParam) ? 1 : 0;
	}
	if (msg == WM_CLOSE) {
		PostQuitMessage(0);
		return 0;
	}
	if (msg == WM_TIMER) {
		if ((g_bridge_sink && !IsWindow(g_bridge_sink)) ||
			(g_parent_proc && WaitForSingleObject(g_parent_proc, 0) == WAIT_OBJECT_0)) {
			PostQuitMessage(0);
		}
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wParam, lParam);
}

int WINAPI wWinMain(HINSTANCE hInstance, HINSTANCE hPrevInstance, LPWSTR lpCmdLine, int nCmdShow) {
	(void)hPrevInstance;
	(void)nCmdShow;
	/* Mark helper32 as a Wine system process before any user32/desktop calls so it never
	 * keeps wineserver alive after all non-system Wine/Proton apps exit (issue #107). */
	HANDLE sys_exit_event = linda_wine_make_process_system();
	memset(g_hooks, 0, sizeof(g_hooks));

	if (lpCmdLine && lpCmdLine[0]) {
		unsigned long long sink_val = wcstoull(lpCmdLine, NULL, 16);
		g_bridge_sink = (HWND)(uintptr_t)sink_val;
	}
	if (!g_bridge_sink) {
		g_bridge_sink = FindWindowW(LINDA_SINK_WINDOW_CLASS, NULL);
	}
	if (g_bridge_sink && IsWindow(g_bridge_sink)) {
		DWORD parent_pid = 0;
		GetWindowThreadProcessId(g_bridge_sink, &parent_pid);
		if (parent_pid) {
			g_parent_proc = OpenProcess(SYNCHRONIZE, FALSE, parent_pid);
		}
	}

	wchar_t dll_path[MAX_PATH];
	DWORD n = GetModuleFileNameW(NULL, dll_path, MAX_PATH);
	if (n > 0 && n < MAX_PATH) {
		wchar_t *slash = wcsrchr(dll_path, L'\\');
		if (slash) {
			*(slash + 1) = L'\0';
			wcsncat(dll_path, L"linda_hook32.dll", MAX_PATH - wcslen(dll_path) - 1);
			g_hook32_mod = LoadLibraryW(dll_path);
		}
	}
	if (g_hook32_mod) {
		FARPROC p = GetProcAddress(g_hook32_mod, "LindaHookProc");
		memcpy(&g_hook32_proc, &p, sizeof(g_hook32_proc));
	}

	WNDCLASSEXW wc;
	memset(&wc, 0, sizeof(wc));
	wc.cbSize = sizeof(wc);
	wc.lpfnWndProc = helper_wnd_proc;
	wc.hInstance = hInstance;
	wc.lpszClassName = LINDA_HELPER32_WINDOW_CLASS;
	RegisterClassExW(&wc);

	HWND hwnd = CreateWindowExW(
		0, LINDA_HELPER32_WINDOW_CLASS, L"", 0, 0, 0, 0, 0, HWND_MESSAGE, NULL, hInstance, NULL
	);
	if (!hwnd) {
		if (g_hook32_mod) {
			FreeLibrary(g_hook32_mod);
		}
		if (g_parent_proc) {
			CloseHandle(g_parent_proc);
		}
		if (sys_exit_event) {
			CloseHandle(sys_exit_event);
		}
		return 1;
	}
	SetTimer(hwnd, 1, 1000, NULL);
	if (g_bridge_sink && IsWindow(g_bridge_sink)) {
		PostMessageW(g_bridge_sink, WM_LINDA_HELPER32_READY, (WPARAM)hwnd, (LPARAM)GetCurrentProcessId());
	}

	HANDLE wait_handles[2];
	DWORD wait_count = 0;
	if (sys_exit_event) {
		wait_handles[wait_count++] = sys_exit_event;
	}
	if (g_parent_proc) {
		wait_handles[wait_count++] = g_parent_proc;
	}

	bool running = true;
	while (running) {
		MSG m;
		while (PeekMessageW(&m, NULL, 0, 0, PM_REMOVE)) {
			if (m.message == WM_QUIT) {
				running = false;
				break;
			}
			TranslateMessage(&m);
			DispatchMessageW(&m);
		}
		if (!running) {
			break;
		}
		DWORD wr = MsgWaitForMultipleObjects(
			wait_count,
			wait_count > 0 ? wait_handles : NULL,
			FALSE,
			INFINITE,
			QS_ALLINPUT
		);
		if (wr < WAIT_OBJECT_0 + wait_count || wr == WAIT_FAILED) {
			break;
		}
	}

	DestroyWindow(hwnd);
	for (size_t i = 0; i < MAX_HOOKED_THREADS; ++i) {
		clear_hook(i, true);
	}
	if (g_hook32_mod) {
		FreeLibrary(g_hook32_mod);
	}
	if (g_parent_proc) {
		CloseHandle(g_parent_proc);
	}
	if (sys_exit_event) {
		CloseHandle(sys_exit_event);
	}
	return 0;
}
