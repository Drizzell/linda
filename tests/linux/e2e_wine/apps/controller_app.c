#include "nvdaController.h"

#include <fcntl.h>
#include <io.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef error_status_t(__stdcall *fn_testIfRunning_t)(void);
typedef error_status_t(__stdcall *fn_speakText_t)(const wchar_t *);
typedef error_status_t(__stdcall *fn_cancelSpeech_t)(void);
typedef error_status_t(__stdcall *fn_brailleMessage_t)(const wchar_t *);
typedef error_status_t(__stdcall *fn_speakSsml_t)(
	const wchar_t *, SYMBOL_LEVEL, SPEECH_PRIORITY, boolean
);
typedef error_status_t(__stdcall *fn_setMarkCb_t)(onSsmlMarkReachedFuncType);
typedef error_status_t(__stdcall *fn_getProcessId_t)(unsigned long *);
typedef error_status_t(__stdcall *fn_isSpeaking_t)(boolean *);

static HMODULE g_dll = NULL;
static fn_testIfRunning_t p_testIfRunning = NULL;
static fn_speakText_t p_speakText = NULL;
static fn_cancelSpeech_t p_cancelSpeech = NULL;
static fn_brailleMessage_t p_brailleMessage = NULL;
static fn_speakSsml_t p_speakSsml = NULL;
static fn_setMarkCb_t p_setMarkCb = NULL;
static fn_getProcessId_t p_getProcessId = NULL;
static fn_isSpeaking_t p_isSpeaking = NULL;

static CRITICAL_SECTION g_marks_cs;
static wchar_t g_marks_buf[4096] = L"";
static HANDLE g_ssml_thread = NULL;
static error_status_t g_ssml_bg_rc = 0;

static HWND g_hwnd = NULL;
static HANDLE g_gui_ready_event = NULL;
static HANDLE g_gui_thread = NULL;

/* In-process ncalrpc self-test server state. */
static volatile LONG g_srv_running = 0;
static volatile LONG g_srv_sleep_full = 0;
static volatile LONG g_srv_speaking = 0;
static HANDLE g_srv_cancel_event = NULL;
static wchar_t g_srv_endpoint[256] = L"";

static wchar_t *utf8_to_wide_alloc(const char *s) {
	if (!s) {
		wchar_t *e = (wchar_t *)calloc(1, sizeof(wchar_t));
		return e;
	}
	int len = MultiByteToWideChar(CP_UTF8, 0, s, -1, NULL, 0);
	if (len <= 0) {
		wchar_t *e = (wchar_t *)calloc(1, sizeof(wchar_t));
		return e;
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
			if (cur > 0) {
				wcscat(g_marks_buf, L",");
			}
			wcscat(g_marks_buf, mark);
		}
	}
	LeaveCriticalSection(&g_marks_cs);
	return ERROR_SUCCESS;
}

/* Reverse callback RPC client for self-test server. */
static RPC_CLIENT_INTERFACE g_mark_cli_if = {
	sizeof(RPC_CLIENT_INTERFACE),
	{
		{0x3D168D45, 0xCB58, 0x4270, {0x82, 0x57, 0x4E, 0x0B, 0xE5, 0x15, 0xD5, 0x57}},
		{1, 0},
	},
	{
		{0x8A885D04, 0x1CEB, 0x11C9, {0x9F, 0xE8, 0x08, 0x00, 0x2B, 0x10, 0x48, 0x60}},
		{2, 0},
	},
	NULL,
	0,
	NULL,
	0,
	NULL,
	0,
};

typedef RPC_STATUS(RPC_ENTRY *fn_inq_local_pid_t)(RPC_BINDING_HANDLE, unsigned long *);

static unsigned long get_client_pid(RPC_BINDING_HANDLE h) {
	static fn_inq_local_pid_t fn = NULL;
	static LONG init = 0;
	if (InterlockedCompareExchange(&init, 1, 0) == 0) {
		HMODULE mod = GetModuleHandleW(L"rpcrt4.dll");
		if (mod) {
			fn = (fn_inq_local_pid_t)(void *)GetProcAddress(mod, "I_RpcBindingInqLocalClientPID");
		}
		InterlockedExchange(&init, 2);
	} else {
		while (InterlockedCompareExchange(&init, 2, 2) != 2) {
			Sleep(0);
		}
	}
	unsigned long pid = 0;
	if (fn && h) {
		fn(h, &pid);
	}
	return pid;
}

static void send_mark_callback(unsigned long client_pid, const wchar_t *mark_name) {
	if (client_pid == 0 || !mark_name || !mark_name[0]) {
		return;
	}
	wchar_t mark_ep[128] = L"";
	_snwprintf(mark_ep, 127, L"NvdaCtlrMark.%lu", client_pid);
	mark_ep[127] = L'\0';

	RPC_WSTR sb = NULL;
	if (RpcStringBindingComposeW(NULL, (RPC_WSTR)L"ncalrpc", NULL, (RPC_WSTR)mark_ep, NULL, &sb) !=
	    RPC_S_OK) {
		return;
	}
	RPC_BINDING_HANDLE hb = NULL;
	RPC_STATUS st = RpcBindingFromStringBindingW(sb, &hb);
	RpcStringFreeW(&sb);
	if (st != RPC_S_OK || !hb) {
		return;
	}
	size_t sz = ndr_wstr_wire_size(mark_name);
	RPC_MESSAGE msg;
	memset(&msg, 0, sizeof(msg));
	msg.Handle = hb;
	msg.RpcInterfaceInformation = &g_mark_cli_if;
	msg.ProcNum = NVDA_CTLR2_OP_ON_SSML_MARK_REACHED;
	msg.DataRepresentation = 0x00000010UL;
	msg.BufferLength = (unsigned int)sz;
	if (I_RpcGetBuffer(&msg) == RPC_S_OK && msg.Buffer) {
		ndr_write_wstr((uint8_t *)msg.Buffer, 0, mark_name);
		if (I_RpcSendReceive(&msg) == RPC_S_OK) {
			I_RpcFreeBuffer(&msg);
		}
	}
	RpcBindingFree(&hb);
}

static int valid_symbol_level(int32_t lvl) {
	return lvl == -1 || lvl == 0 || lvl == 100 || lvl == 200 || lvl == 300 || lvl == 1000;
}

static int valid_priority(int32_t prio) { return prio >= 0 && prio <= 2; }

static void write_status_reply(PRPC_MESSAGE msg, uint32_t status) {
	msg->BufferLength = 4u;
	if (I_RpcGetBuffer(msg) == RPC_S_OK && msg->Buffer) {
		memcpy(msg->Buffer, &status, 4u);
	}
}

static void __RPC_STUB srv_dispatch_v1(PRPC_MESSAGE msg) {
	uint32_t status = ERROR_SUCCESS;

	switch (msg->ProcNum) {
		case NVDA_CTLR_OP_TEST_IF_RUNNING:
			status = ERROR_SUCCESS;
			break;
		case NVDA_CTLR_OP_SPEAK_TEXT:
			status = InterlockedCompareExchange(&g_srv_sleep_full, 0, 0) ? (uint32_t)-1 : ERROR_SUCCESS;
			break;
		case NVDA_CTLR_OP_CANCEL_SPEECH:
			if (InterlockedCompareExchange(&g_srv_sleep_full, 0, 0)) {
				status = (uint32_t)-1;
			} else {
				if (g_srv_cancel_event) {
					SetEvent(g_srv_cancel_event);
				}
				InterlockedExchange(&g_srv_speaking, 0);
				status = ERROR_SUCCESS;
			}
			break;
		case NVDA_CTLR_OP_BRAILLE_MESSAGE:
			status = InterlockedCompareExchange(&g_srv_sleep_full, 0, 0) ? (uint32_t)-1 : ERROR_SUCCESS;
			break;
		default:
			status = RPC_S_PROCNUM_OUT_OF_RANGE;
			break;
	}

	write_status_reply(msg, status);
}

static void __RPC_STUB srv_dispatch_v2(PRPC_MESSAGE msg) {
	uint32_t status = ERROR_SUCCESS;
	uint32_t out_pid = 0;
	int has_pid = 0;
	const uint8_t *in = (const uint8_t *)msg->Buffer;
	size_t in_len = msg->BufferLength;

	switch (msg->ProcNum) {
		case NVDA_CTLR2_OP_GET_PROCESS_ID:
			out_pid = (uint32_t)GetCurrentProcessId();
			has_pid = 1;
			status = ERROR_SUCCESS;
			break;
		case NVDA_CTLR2_OP_SPEAK_SSML: {
			if (InterlockedCompareExchange(&g_srv_sleep_full, 0, 0)) {
				status = ERROR_ACCESS_DENIED;
				break;
			}
			wchar_t ssml[4096] = L"";
			uint32_t sym = 0, prio = 0;
			uint8_t async_flag = 1;
			size_t off = 0;
			if (!ndr_read_wstr(in, in_len, &off, ssml, 4096) ||
			    !ndr_read_u32(in, in_len, &off, &sym) ||
			    !ndr_read_u32(in, in_len, &off, &prio) ||
			    !ndr_read_u8(in, in_len, &off, &async_flag)) {
				status = ERROR_INVALID_PARAMETER;
				break;
			}
			if (!valid_symbol_level((int32_t)sym) || !valid_priority((int32_t)prio) ||
			    wcsstr(ssml, L"<speak") == NULL) {
				status = ERROR_INVALID_PARAMETER;
				break;
			}
			if (!async_flag) {
				unsigned long client_pid = get_client_pid(msg->Handle);
				if (g_srv_cancel_event) {
					ResetEvent(g_srv_cancel_event);
				}
				InterlockedExchange(&g_srv_speaking, 1);
				const wchar_t *p = ssml;
				while ((p = wcsstr(p, L"<mark")) != NULL) {
					const wchar_t *nm = wcsstr(p, L"name=");
					const wchar_t *gt = wcschr(p, L'>');
					if (nm && (!gt || nm < gt)) {
						wchar_t quote = nm[5];
						if (quote == L'"' || quote == L'\'') {
							const wchar_t *start = nm + 6;
							const wchar_t *end = wcschr(start, quote);
							if (end && (size_t)(end - start) < 256) {
								wchar_t mname[256];
								memcpy(mname, start, (size_t)(end - start) * sizeof(wchar_t));
								mname[end - start] = L'\0';
								send_mark_callback(client_pid, mname);
							}
						}
					}
					p += 5;
					if (g_srv_cancel_event &&
					    WaitForSingleObject(g_srv_cancel_event, 150) == WAIT_OBJECT_0) {
						status = ERROR_CANCELLED;
						break;
					}
				}
				if (status == ERROR_SUCCESS && g_srv_cancel_event) {
					if (WaitForSingleObject(g_srv_cancel_event, 300) == WAIT_OBJECT_0) {
						status = ERROR_CANCELLED;
					}
				}
				InterlockedExchange(&g_srv_speaking, 0);
			}
			break;
		}
		default:
			status = RPC_S_PROCNUM_OUT_OF_RANGE;
			break;
	}

	if (has_pid) {
		msg->BufferLength = 8u;
		if (I_RpcGetBuffer(msg) == RPC_S_OK && msg->Buffer) {
			uint8_t *out = (uint8_t *)msg->Buffer;
			memcpy(out, &out_pid, 4u);
			memcpy(out + 4u, &status, 4u);
		}
	} else {
		write_status_reply(msg, status);
	}
}

static void __RPC_STUB srv_dispatch_v3(PRPC_MESSAGE msg) {
	if (msg->ProcNum == NVDA_CTLR3_OP_IS_SPEAKING) {
		uint8_t spk = InterlockedCompareExchange(&g_srv_speaking, 0, 0) ? 1u : 0u;
		uint32_t status = ERROR_SUCCESS;
		msg->BufferLength = 8u;
		if (I_RpcGetBuffer(msg) == RPC_S_OK && msg->Buffer) {
			uint8_t *out = (uint8_t *)msg->Buffer;
			memset(out, 0, 8u);
			out[0] = spk;
			memcpy(out + 4u, &status, 4u);
		}
	} else {
		write_status_reply(msg, RPC_S_PROCNUM_OUT_OF_RANGE);
	}
}

static RPC_DISPATCH_FUNCTION g_srv_funcs1[] = {
	srv_dispatch_v1, srv_dispatch_v1, srv_dispatch_v1, srv_dispatch_v1,
};
static RPC_DISPATCH_TABLE g_srv_dispatch1 = {4, g_srv_funcs1, 0};

static RPC_DISPATCH_FUNCTION g_srv_funcs2[] = {
	srv_dispatch_v2, srv_dispatch_v2, srv_dispatch_v2,
};
static RPC_DISPATCH_TABLE g_srv_dispatch2 = {3, g_srv_funcs2, 0};

static RPC_DISPATCH_FUNCTION g_srv_funcs3[] = {srv_dispatch_v3};
static RPC_DISPATCH_TABLE g_srv_dispatch3 = {1, g_srv_funcs3, 0};

static RPC_SERVER_INTERFACE g_srv_if1 = {
	sizeof(RPC_SERVER_INTERFACE),
	{
		{0xDFF50B99, 0xF7FD, 0x4CA7, {0xA8, 0x2C, 0xDA, 0xEB, 0x3E, 0x02, 0x52, 0x95}},
		{1, 0},
	},
	{
		{0x8A885D04, 0x1CEB, 0x11C9, {0x9F, 0xE8, 0x08, 0x00, 0x2B, 0x10, 0x48, 0x60}},
		{2, 0},
	},
	&g_srv_dispatch1,
	0,
	NULL,
	NULL,
	NULL,
	0,
};

static RPC_SERVER_INTERFACE g_srv_if2 = {
	sizeof(RPC_SERVER_INTERFACE),
	{
		{0x3D168D45, 0xCB58, 0x4270, {0x82, 0x57, 0x4E, 0x0B, 0xE5, 0x15, 0xD5, 0x57}},
		{1, 0},
	},
	{
		{0x8A885D04, 0x1CEB, 0x11C9, {0x9F, 0xE8, 0x08, 0x00, 0x2B, 0x10, 0x48, 0x60}},
		{2, 0},
	},
	&g_srv_dispatch2,
	0,
	NULL,
	NULL,
	NULL,
	0,
};

static RPC_SERVER_INTERFACE g_srv_if3 = {
	sizeof(RPC_SERVER_INTERFACE),
	{
		{0x019E4216, 0xA9A1, 0x7540, {0xA2, 0x17, 0xE1, 0xA2, 0xD2, 0x79, 0x30, 0x25}},
		{1, 0},
	},
	{
		{0x8A885D04, 0x1CEB, 0x11C9, {0x9F, 0xE8, 0x08, 0x00, 0x2B, 0x10, 0x48, 0x60}},
		{2, 0},
	},
	&g_srv_dispatch3,
	0,
	NULL,
	NULL,
	NULL,
	0,
};

static void default_server_endpoint(wchar_t *out, size_t cap) {
	DWORD env_len = GetEnvironmentVariableW(L"LINDA_NVDA_CTLR_ENDPOINT", out, (DWORD)cap);
	if (env_len > 0 && env_len < cap) {
		return;
	}
	DWORD sess_id = 0;
	ProcessIdToSessionId(GetCurrentProcessId(), &sess_id);
	wchar_t desktop[128] = L"Default";
	HDESK hd = GetThreadDesktop(GetCurrentThreadId());
	if (hd) {
		DWORD needed = 0;
		GetUserObjectInformationW(hd, UOI_NAME, desktop, sizeof(desktop), &needed);
	}
	_snwprintf(out, cap - 1, L"NvdaCtlr.%lu.%ls", (unsigned long)sess_id, desktop);
	out[cap - 1] = L'\0';
}

static RPC_STATUS start_rpc_server(const wchar_t *ep) {
	if (g_srv_running) {
		return RPC_S_OK;
	}
	if (!g_srv_cancel_event) {
		g_srv_cancel_event = CreateEventW(NULL, TRUE, FALSE, NULL);
	}
	if (ep && ep[0]) {
		wcsncpy(g_srv_endpoint, ep, 255);
		g_srv_endpoint[255] = L'\0';
	} else {
		default_server_endpoint(g_srv_endpoint, 256);
	}
	RPC_STATUS st = RpcServerUseProtseqEpW((RPC_WSTR)L"ncalrpc", 10, (RPC_WSTR)g_srv_endpoint, NULL);
	if (st != RPC_S_OK && st != RPC_S_DUPLICATE_ENDPOINT) {
		return st;
	}
	RPC_SERVER_INTERFACE *ifs[3] = {&g_srv_if1, &g_srv_if2, &g_srv_if3};
	for (int i = 0; i < 3; ++i) {
		st = RpcServerRegisterIf2(
			ifs[i], NULL, NULL, RPC_IF_ALLOW_CALLBACKS_WITH_NO_AUTH, 10, (unsigned)-1, NULL
		);
		if (st != RPC_S_OK && st != RPC_S_TYPE_ALREADY_REGISTERED) {
			return st;
		}
	}
	st = RpcServerListen(1, 10, TRUE);
	if (st == RPC_S_OK || st == RPC_S_ALREADY_LISTENING) {
		g_srv_running = 1;
		return RPC_S_OK;
	}
	return st;
}

static void stop_rpc_server(void) {
	if (!g_srv_running) {
		return;
	}
	RpcServerUnregisterIf(&g_srv_if1, NULL, 1);
	RpcServerUnregisterIf(&g_srv_if2, NULL, 1);
	RpcServerUnregisterIf(&g_srv_if3, NULL, 1);
	g_srv_running = 0;
}

static void unload_dll(void) {
	if (g_dll) {
		FreeLibrary(g_dll);
		g_dll = NULL;
	}
	p_testIfRunning = NULL;
	p_speakText = NULL;
	p_cancelSpeech = NULL;
	p_brailleMessage = NULL;
	p_speakSsml = NULL;
	p_setMarkCb = NULL;
	p_getProcessId = NULL;
	p_isSpeaking = NULL;
}

static LRESULT CALLBACK ctrl_wnd_proc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
	switch (msg) {
		case WM_DESTROY:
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
	wc.lpfnWndProc = ctrl_wnd_proc;
	wc.hInstance = GetModuleHandleW(NULL);
	wc.lpszClassName = L"E2E_CONTROLLER_APP";
	wc.hbrBackground = (HBRUSH)(COLOR_WINDOW + 1);
	RegisterClassExW(&wc);

	g_hwnd = CreateWindowExW(
		0, L"E2E_CONTROLLER_APP", L"Controller Test App",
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
	if (g_hwnd) {
		return;
	}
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
	g_ssml_bg_rc = p_speakSsml ? p_speakSsml(a->ssml, a->sym, a->prio, a->async_flag) : ERROR_CALL_NOT_IMPLEMENTED;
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
#ifdef _WIN64
	wchar_t default_dll[MAX_PATH] = L"nvdaControllerClient64.dll";
#else
	wchar_t default_dll[MAX_PATH] = L"nvdaControllerClient32.dll";
#endif
	int start_srv = 0;
	wchar_t srv_ep[256] = L"";

	for (int i = 1; i < argc; ++i) {
		if (wcscmp(argv[i], L"--no-hwnd") == 0) {
			no_hwnd = 1;
		} else if (wcscmp(argv[i], L"--dll") == 0 && i + 1 < argc) {
			wcsncpy(default_dll, argv[++i], MAX_PATH - 1);
		} else if (wcscmp(argv[i], L"--rpc-server") == 0) {
			start_srv = 1;
			if (i + 1 < argc && argv[i + 1][0] != L'-') {
				wcsncpy(srv_ep, argv[++i], 255);
			}
		}
	}

	if (start_srv) {
		start_rpc_server(srv_ep);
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
		} else if (strcmp(cmd, "load") == 0) {
			unload_dll();
			wchar_t *path = (arg && arg[0]) ? utf8_to_wide_alloc(arg) : _wcsdup(default_dll);
			g_dll = LoadLibraryW(path);
			free(path);
			if (!g_dll) {
				printf("ERR gle=%lu\n", (unsigned long)GetLastError());
			} else {
				p_testIfRunning = (fn_testIfRunning_t)GetProcAddress(g_dll, "nvdaController_testIfRunning");
				p_speakText = (fn_speakText_t)GetProcAddress(g_dll, "nvdaController_speakText");
				p_cancelSpeech = (fn_cancelSpeech_t)GetProcAddress(g_dll, "nvdaController_cancelSpeech");
				p_brailleMessage = (fn_brailleMessage_t)GetProcAddress(g_dll, "nvdaController_brailleMessage");
				p_speakSsml = (fn_speakSsml_t)GetProcAddress(g_dll, "nvdaController_speakSsml");
				p_setMarkCb = (fn_setMarkCb_t)GetProcAddress(g_dll, "nvdaController_setOnSsmlMarkReachedCallback");
				p_getProcessId = (fn_getProcessId_t)GetProcAddress(g_dll, "nvdaController_getProcessId");
				p_isSpeaking = (fn_isSpeaking_t)GetProcAddress(g_dll, "nvdaController_isSpeaking");
				int v1 = (p_testIfRunning && p_speakText && p_cancelSpeech && p_brailleMessage) ? 1 : 0;
				int v2 = (p_speakSsml && p_setMarkCb) ? 1 : 0;
				int v3 = (p_getProcessId && p_isSpeaking) ? 1 : 0;
				printf("OK v1=%d v2=%d v3=%d\n", v1, v2, v3);
			}
		} else if (strcmp(cmd, "unload") == 0) {
			unload_dll();
			printf("OK\n");
		} else if (strcmp(cmd, "test_running") == 0) {
			if (!p_testIfRunning) printf("ERR not_loaded\n");
			else print_rc(p_testIfRunning(), NULL);
		} else if (strcmp(cmd, "speak") == 0) {
			if (!p_speakText) printf("ERR not_loaded\n");
			else {
				wchar_t *w = utf8_to_wide_alloc(arg ? arg : "");
				print_rc(p_speakText(w), NULL);
				free(w);
			}
		} else if (strcmp(cmd, "speak_null") == 0) {
			if (!p_speakText) printf("ERR not_loaded\n");
			else print_rc(p_speakText(NULL), NULL);
		} else if (strcmp(cmd, "speak_empty") == 0) {
			if (!p_speakText) printf("ERR not_loaded\n");
			else print_rc(p_speakText(L""), NULL);
		} else if (strcmp(cmd, "speak_big") == 0) {
			if (!p_speakText) printf("ERR not_loaded\n");
			else {
				size_t cnt = arg ? (size_t)atol(arg) : 8192u;
				if (cnt > 262144u) cnt = 262144u;
				wchar_t *big = (wchar_t *)malloc((cnt + 1u) * sizeof(wchar_t));
				for (size_t i = 0; i < cnt; ++i) big[i] = L'A' + (wchar_t)(i % 26);
				big[cnt] = L'\0';
				print_rc(p_speakText(big), NULL);
				free(big);
			}
		} else if (strcmp(cmd, "cancel") == 0) {
			if (!p_cancelSpeech) printf("ERR not_loaded\n");
			else print_rc(p_cancelSpeech(), NULL);
		} else if (strcmp(cmd, "braille") == 0) {
			if (!p_brailleMessage) printf("ERR not_loaded\n");
			else {
				wchar_t *w = utf8_to_wide_alloc(arg ? arg : "");
				print_rc(p_brailleMessage(w), NULL);
				free(w);
			}
		} else if (strcmp(cmd, "braille_null") == 0) {
			if (!p_brailleMessage) printf("ERR not_loaded\n");
			else print_rc(p_brailleMessage(NULL), NULL);
		} else if (strcmp(cmd, "braille_empty") == 0) {
			if (!p_brailleMessage) printf("ERR not_loaded\n");
			else print_rc(p_brailleMessage(L""), NULL);
		} else if (strcmp(cmd, "set_mark_cb") == 0) {
			if (!p_setMarkCb) printf("ERR not_loaded\n");
			else {
				int enable = (arg && atoi(arg) != 0) ? 1 : 0;
				print_rc(p_setMarkCb(enable ? on_mark_reached : NULL), NULL);
			}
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
			if (!p_speakSsml) printf("ERR not_loaded\n");
			else {
				int sym = 0, prio = 0, async_f = 1;
				if (arg) sscanf(arg, "%d %d %d", &sym, &prio, &async_f);
				print_rc(p_speakSsml(NULL, (SYMBOL_LEVEL)sym, (SPEECH_PRIORITY)prio, (boolean)async_f), NULL);
			}
		} else if (strcmp(cmd, "speak_ssml") == 0 || strcmp(cmd, "speak_ssml_bg") == 0) {
			if (!p_speakSsml) {
				printf("ERR not_loaded\n");
			} else {
				int sym = 0, prio = 0, async_f = 1, consumed = 0;
				if (!arg || sscanf(arg, "%d %d %d %n", &sym, &prio, &async_f, &consumed) < 3) {
					printf("ERR bad_args\n");
				} else {
					const char *xml = arg + consumed;
					wchar_t *wxml = utf8_to_wide_alloc(xml);
					if (strcmp(cmd, "speak_ssml") == 0) {
						print_rc(p_speakSsml(wxml, (SYMBOL_LEVEL)sym, (SPEECH_PRIORITY)prio, (boolean)async_f), NULL);
						free(wxml);
					} else {
						if (g_ssml_thread) {
							WaitForSingleObject(g_ssml_thread, 5000);
							CloseHandle(g_ssml_thread);
							g_ssml_thread = NULL;
						}
						if (g_srv_cancel_event) {
							ResetEvent(g_srv_cancel_event);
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
						if (!async_f && g_ssml_thread && p_isSpeaking) {
							for (int wait_i = 0; wait_i < 50; ++wait_i) {
								if (WaitForSingleObject(g_ssml_thread, 0) == WAIT_OBJECT_0) {
									break;
								}
								boolean spk = 0;
								if (p_isSpeaking(&spk) != ERROR_SUCCESS || spk) {
									break;
								}
								Sleep(5);
							}
						}
						printf("OK started\n");
					}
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
			if (!p_isSpeaking) printf("ERR not_loaded\n");
			else {
				boolean spk = 0;
				error_status_t rc = p_isSpeaking(&spk);
				char extra[32];
				sprintf(extra, "speaking=%d", spk ? 1 : 0);
				print_rc(rc, extra);
			}
		} else if (strcmp(cmd, "is_speaking_null") == 0) {
			if (!p_isSpeaking) printf("ERR not_loaded\n");
			else print_rc(p_isSpeaking(NULL), NULL);
		} else if (strcmp(cmd, "get_pid") == 0) {
			if (!p_getProcessId) printf("ERR not_loaded\n");
			else {
				unsigned long pid = 0;
				error_status_t rc = p_getProcessId(&pid);
				char extra[32];
				sprintf(extra, "pid=%lu", pid);
				print_rc(rc, extra);
			}
		} else if (strcmp(cmd, "get_pid_null") == 0) {
			if (!p_getProcessId) printf("ERR not_loaded\n");
			else print_rc(p_getProcessId(NULL), NULL);
		} else if (strcmp(cmd, "rpc_server_start") == 0) {
			wchar_t *ep = (arg && arg[0]) ? utf8_to_wide_alloc(arg) : NULL;
			RPC_STATUS st = start_rpc_server(ep);
			free(ep);
			if (st == RPC_S_OK) printf("OK\n");
			else printf("ERR st=%lu\n", (unsigned long)st);
		} else if (strcmp(cmd, "rpc_server_stop") == 0) {
			stop_rpc_server();
			printf("OK\n");
		} else if (strcmp(cmd, "rpc_server_state") == 0) {
			int sf = 0, spk = 0;
			if (arg) sscanf(arg, "%d %d", &sf, &spk);
			InterlockedExchange(&g_srv_sleep_full, sf ? 1 : 0);
			InterlockedExchange(&g_srv_speaking, spk ? 1 : 0);
			printf("OK\n");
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
	stop_rpc_server();
	unload_dll();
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
