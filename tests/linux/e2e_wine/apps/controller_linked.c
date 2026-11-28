#include "nvdaController.h"

#include <fcntl.h>
#include <io.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static CRITICAL_SECTION g_marks_cs;
static wchar_t g_marks_buf[4096] = L"";
static HANDLE g_ssml_thread = NULL;
static error_status_t g_ssml_bg_rc = 0;

static HWND g_hwnd = NULL;
static HANDLE g_gui_ready_event = NULL;
static HANDLE g_gui_thread = NULL;

static wchar_t *utf8_to_wide_alloc(const char *s) {
	if (!s) {
		return (wchar_t *)calloc(1, sizeof(wchar_t));
	}
	int len = MultiByteToWideChar(CP_UTF8, 0, s, -1, NULL, 0);
	if (len <= 0) {
		return (wchar_t *)calloc(1, sizeof(wchar_t));
	}
	wchar_t *out = (wchar_t *)calloc((size_t)len, sizeof(wchar_t));
	if (out) {
		MultiByteToWideChar(CP_UTF8, 0, s, -1, out, len);
	}
	return out;
}

static char *wide_to_utf8_alloc(const wchar_t *w) {
	if (!w) {
		return _strdup("");
	}
	int len = WideCharToMultiByte(CP_UTF8, 0, w, -1, NULL, 0, NULL, NULL);
	if (len <= 0) {
		return _strdup("");
	}
	char *out = (char *)calloc((size_t)len, 1);
	if (out) {
		WideCharToMultiByte(CP_UTF8, 0, w, -1, out, len, NULL, NULL);
	}
	return out;
}

static error_status_t __stdcall on_mark_reached(const wchar_t *mark) {
	EnterCriticalSection(&g_marks_cs);
	if (mark && mark[0]) {
		size_t cur = wcslen(g_marks_buf);
		size_t add = wcslen(mark);
		if (cur + add + 2 < 4096) {
			if (cur > 0) wcscat(g_marks_buf, L",");
			wcscat(g_marks_buf, mark);
		}
	}
	LeaveCriticalSection(&g_marks_cs);
	return ERROR_SUCCESS;
}

static LRESULT CALLBACK linked_wnd_proc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
	if (msg == WM_DESTROY) {
		PostQuitMessage(0);
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wParam, lParam);
}

static DWORD WINAPI gui_thread_proc(LPVOID param) {
	(void)param;
	WNDCLASSEXW wc;
	memset(&wc, 0, sizeof(wc));
	wc.cbSize = sizeof(wc);
	wc.lpfnWndProc = linked_wnd_proc;
	wc.hInstance = GetModuleHandleW(NULL);
	wc.lpszClassName = L"E2E_CONTROLLER_LINKED";
	wc.hbrBackground = (HBRUSH)(COLOR_WINDOW + 1);
	RegisterClassExW(&wc);

	g_hwnd = CreateWindowExW(
		0, L"E2E_CONTROLLER_LINKED", L"Controller Linked App",
		WS_OVERLAPPEDWINDOW,
		CW_USEDEFAULT, CW_USEDEFAULT, 360, 180,
		NULL, NULL, wc.hInstance, NULL
	);
	ShowWindow(g_hwnd, SW_SHOW);
	UpdateWindow(g_hwnd);
	SetEvent(g_gui_ready_event);

	MSG msg;
	while (GetMessageW(&msg, NULL, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}
	return 0;
}

static void ensure_window_created(void) {
	if (g_hwnd) return;
	g_gui_ready_event = CreateEventW(NULL, TRUE, FALSE, NULL);
	g_gui_thread = CreateThread(NULL, 0, gui_thread_proc, NULL, 0, NULL);
	WaitForSingleObject(g_gui_ready_event, 5000);
}

typedef struct {
	wchar_t *ssml;
	SYMBOL_LEVEL sym;
	SPEECH_PRIORITY prio;
	boolean async_flag;
	HANDLE started_event;
} ssml_bg_args_t;

static DWORD WINAPI ssml_bg_proc(LPVOID param) {
	ssml_bg_args_t *a = (ssml_bg_args_t *)param;
	if (a->started_event) {
		SetEvent(a->started_event);
	}
	g_ssml_bg_rc = nvdaController_speakSsml(a->ssml, a->sym, a->prio, a->async_flag);
	free(a->ssml);
	free(a);
	return 0;
}

static void print_rc(error_status_t rc, const char *extra) {
	if (extra && extra[0]) {
		printf("OK rc=%ld hex=0x%lx %s\n", (long)rc, (unsigned long)rc, extra);
	} else {
		printf("OK rc=%ld hex=0x%lx\n", (long)rc, (unsigned long)rc);
	}
	fflush(stdout);
}

static int read_line(char **out_buf, size_t *out_cap) {
	if (!*out_buf) {
		*out_cap = 1024;
		*out_buf = (char *)malloc(*out_cap);
	}
	size_t len = 0;
	int got = 0;
	for (;;) {
		int c = fgetc(stdin);
		if (c == EOF) {
			if (!got) return 0;
			break;
		}
		got = 1;
		if (c == '\n') break;
		if (c == '\r') continue;
		if (len + 2 >= *out_cap) {
			*out_cap *= 2;
			*out_buf = (char *)realloc(*out_buf, *out_cap);
		}
		(*out_buf)[len++] = (char)c;
	}
	(*out_buf)[len] = '\0';
	return 1;
}

int wmain(int argc, wchar_t **argv) {
	_setmode(_fileno(stdout), _O_BINARY);
	_setmode(_fileno(stdin), _O_BINARY);
	setvbuf(stdout, NULL, _IONBF, 0);
	InitializeCriticalSection(&g_marks_cs);

	int no_hwnd = 0;
	for (int i = 1; i < argc; ++i) {
		if (wcscmp(argv[i], L"--no-hwnd") == 0) {
			no_hwnd = 1;
		}
	}
	if (!no_hwnd) {
		ensure_window_created();
	}

	printf(
		"READY HWND=0x%llx PID=%lu\n",
		(unsigned long long)(uintptr_t)g_hwnd,
		(unsigned long)GetCurrentProcessId()
	);
	fflush(stdout);

	char *line = NULL;
	size_t cap = 0;
	while (read_line(&line, &cap)) {
		char *sp = strpbrk(line, " \t");
		char *cmd = line;
		char *arg = NULL;
		if (sp) {
			*sp = '\0';
			arg = sp + 1;
			while (*arg == ' ' || *arg == '\t') ++arg;
		}

		if (strcmp(cmd, "ping") == 0) {
			printf("OK\n");
		} else if (strcmp(cmd, "quit") == 0) {
			printf("OK\n");
			break;
		} else if (strcmp(cmd, "is_foreground") == 0) {
			printf("OK %d\n", (g_hwnd && GetForegroundWindow() == g_hwnd) ? 1 : 0);
		} else if (strcmp(cmd, "create_window") == 0) {
			ensure_window_created();
			printf("OK HWND=0x%llx\n", (unsigned long long)(uintptr_t)g_hwnd);
		} else if (strcmp(cmd, "test_running") == 0) {
			print_rc(nvdaController_testIfRunning(), NULL);
		} else if (strcmp(cmd, "speak") == 0) {
			wchar_t *w = utf8_to_wide_alloc(arg ? arg : "");
			print_rc(nvdaController_speakText(w), NULL);
			free(w);
		} else if (strcmp(cmd, "speak_null") == 0) {
			print_rc(nvdaController_speakText(NULL), NULL);
		} else if (strcmp(cmd, "speak_empty") == 0) {
			print_rc(nvdaController_speakText(L""), NULL);
		} else if (strcmp(cmd, "speak_big") == 0) {
			size_t cnt = arg ? (size_t)atol(arg) : 8192u;
			if (cnt > 262144u) cnt = 262144u;
			wchar_t *big = (wchar_t *)malloc((cnt + 1u) * sizeof(wchar_t));
			for (size_t i = 0; i < cnt; ++i) big[i] = L'A' + (wchar_t)(i % 26);
			big[cnt] = L'\0';
			print_rc(nvdaController_speakText(big), NULL);
			free(big);
		} else if (strcmp(cmd, "cancel") == 0) {
			print_rc(nvdaController_cancelSpeech(), NULL);
		} else if (strcmp(cmd, "braille") == 0) {
			wchar_t *w = utf8_to_wide_alloc(arg ? arg : "");
			print_rc(nvdaController_brailleMessage(w), NULL);
			free(w);
		} else if (strcmp(cmd, "braille_null") == 0) {
			print_rc(nvdaController_brailleMessage(NULL), NULL);
		} else if (strcmp(cmd, "braille_empty") == 0) {
			print_rc(nvdaController_brailleMessage(L""), NULL);
		} else if (strcmp(cmd, "set_mark_cb") == 0) {
			int enable = (arg && atoi(arg) != 0) ? 1 : 0;
			print_rc(nvdaController_setOnSsmlMarkReachedCallback(enable ? on_mark_reached : NULL), NULL);
		} else if (strcmp(cmd, "get_marks") == 0) {
			EnterCriticalSection(&g_marks_cs);
			char *u = wide_to_utf8_alloc(g_marks_buf);
			LeaveCriticalSection(&g_marks_cs);
			printf("OK marks=%s\n", u);
			free(u);
		} else if (strcmp(cmd, "clear_marks") == 0) {
			EnterCriticalSection(&g_marks_cs);
			g_marks_buf[0] = L'\0';
			LeaveCriticalSection(&g_marks_cs);
			printf("OK\n");
		} else if (strcmp(cmd, "speak_ssml_null") == 0) {
			int sym = 0, prio = 0, async_f = 1;
			if (arg) sscanf(arg, "%d %d %d", &sym, &prio, &async_f);
			print_rc(nvdaController_speakSsml(NULL, (SYMBOL_LEVEL)sym, (SPEECH_PRIORITY)prio, (boolean)async_f), NULL);
		} else if (strcmp(cmd, "speak_ssml") == 0 || strcmp(cmd, "speak_ssml_bg") == 0) {
			int sym = 0, prio = 0, async_f = 1, consumed = 0;
			if (!arg || sscanf(arg, "%d %d %d %n", &sym, &prio, &async_f, &consumed) < 3) {
				printf("ERR bad_args\n");
			} else {
				const char *xml = arg + consumed;
				wchar_t *wxml = utf8_to_wide_alloc(xml);
				if (strcmp(cmd, "speak_ssml") == 0) {
					print_rc(nvdaController_speakSsml(wxml, (SYMBOL_LEVEL)sym, (SPEECH_PRIORITY)prio, (boolean)async_f), NULL);
					free(wxml);
				} else {
					if (g_ssml_thread) {
						WaitForSingleObject(g_ssml_thread, 5000);
						CloseHandle(g_ssml_thread);
						g_ssml_thread = NULL;
					}
					g_ssml_bg_rc = 0;
					HANDLE started_ev = CreateEventW(NULL, TRUE, FALSE, NULL);
					ssml_bg_args_t *a = (ssml_bg_args_t *)calloc(1, sizeof(ssml_bg_args_t));
					a->ssml = wxml;
					a->sym = (SYMBOL_LEVEL)sym;
					a->prio = (SPEECH_PRIORITY)prio;
					a->async_flag = (boolean)async_f;
					a->started_event = started_ev;
					g_ssml_thread = CreateThread(NULL, 0, ssml_bg_proc, a, 0, NULL);
					if (started_ev) {
						WaitForSingleObject(started_ev, 2000);
						CloseHandle(started_ev);
					}
					if (!async_f && g_ssml_thread) {
						for (int wait_i = 0; wait_i < 50; ++wait_i) {
							if (WaitForSingleObject(g_ssml_thread, 0) == WAIT_OBJECT_0) {
								break;
							}
							boolean spk = 0;
							if (nvdaController_isSpeaking(&spk) != ERROR_SUCCESS || spk) {
								break;
							}
							Sleep(5);
						}
					}
					printf("OK started\n");
				}
			}
		} else if (strcmp(cmd, "wait_ssml") == 0) {
			if (g_ssml_thread) {
				if (WaitForSingleObject(g_ssml_thread, 15000) != WAIT_OBJECT_0) {
					printf("ERR timeout\n");
				} else {
					CloseHandle(g_ssml_thread);
					g_ssml_thread = NULL;
					print_rc(g_ssml_bg_rc, NULL);
				}
			} else {
				printf("ERR no_bg_ssml\n");
			}
		} else if (strcmp(cmd, "is_speaking") == 0) {
			boolean spk = 0;
			error_status_t rc = nvdaController_isSpeaking(&spk);
			char extra[32];
			sprintf(extra, "speaking=%d", spk ? 1 : 0);
			print_rc(rc, extra);
		} else if (strcmp(cmd, "is_speaking_null") == 0) {
			print_rc(nvdaController_isSpeaking(NULL), NULL);
		} else if (strcmp(cmd, "get_pid") == 0) {
			unsigned long pid = 0;
			error_status_t rc = nvdaController_getProcessId(&pid);
			char extra[32];
			sprintf(extra, "pid=%lu", pid);
			print_rc(rc, extra);
		} else if (strcmp(cmd, "get_pid_null") == 0) {
			print_rc(nvdaController_getProcessId(NULL), NULL);
		} else {
			printf("ERR unknown_command %s\n", cmd);
		}
		fflush(stdout);
	}

	free(line);
	if (g_ssml_thread) {
		WaitForSingleObject(g_ssml_thread, 2000);
		CloseHandle(g_ssml_thread);
	}
	if (g_hwnd) {
		PostMessageW(g_hwnd, WM_CLOSE, 0, 0);
		if (g_gui_thread) {
			WaitForSingleObject(g_gui_thread, 1000);
			CloseHandle(g_gui_thread);
		}
	}
	DeleteCriticalSection(&g_marks_cs);
	return 0;
}
