#include "controller_ncalrpc_srv.h"

#include "controller_ipc.h"
#include "linda_utf.h"
#include "nvdaController_rpc.h"

#include <rpc.h>
#include <rpcdce.h>
#include <rpcdcep.h>
#include <rpcndr.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define NVDA_CTLR2_OP_SPEAK_SSML 1u
#define NVDA_CTLR2_OP_ON_SSML_MARK_REACHED 2u

static CRITICAL_SECTION g_srv_cs;
static volatile LONG g_srv_cs_state = 0;

static void ensure_srv_cs(void) {
	if (InterlockedCompareExchange(&g_srv_cs_state, 1, 0) == 0) {
		InitializeCriticalSection(&g_srv_cs);
		InterlockedExchange(&g_srv_cs_state, 2);
	} else {
		while (InterlockedCompareExchange(&g_srv_cs_state, 2, 2) != 2) {
			Sleep(0);
		}
	}
}

static HANDLE g_instance_mutex = NULL;
static bool g_started = false;
static RPC_SERVER_INTERFACE g_if2_copy;
static RPC_DISPATCH_TABLE g_if2_dispatch_copy;
static RPC_DISPATCH_FUNCTION g_if2_funcs_copy[3];
static RPC_DISPATCH_FUNCTION g_orig_if2_speak_ssml = NULL;
static bool g_if2_wrapped = false;

static DWORD g_tls_slot = TLS_OUT_OF_INDEXES;
static LONG g_tls_init = 0;

static void ensure_tls_slot(void) {
	if (InterlockedCompareExchange(&g_tls_init, 1, 0) == 0) {
		g_tls_slot = TlsAlloc();
		InterlockedExchange(&g_tls_init, 2);
	} else {
		while (InterlockedCompareExchange(&g_tls_init, 2, 2) != 2) {
			Sleep(0);
		}
	}
}

static void free_tls_slot(void) {
	if (InterlockedCompareExchange(&g_tls_init, 2, 2) == 2) {
		if (g_tls_slot != TLS_OUT_OF_INDEXES) {
			TlsFree(g_tls_slot);
			g_tls_slot = TLS_OUT_OF_INDEXES;
		}
		InterlockedExchange(&g_tls_init, 0);
	}
}

static RPC_BINDING_HANDLE get_tls_binding(void) {
	ensure_tls_slot();
	if (g_tls_slot == TLS_OUT_OF_INDEXES) {
		return NULL;
	}
	return (RPC_BINDING_HANDLE)TlsGetValue(g_tls_slot);
}

static void set_tls_binding(RPC_BINDING_HANDLE h) {
	ensure_tls_slot();
	if (g_tls_slot != TLS_OUT_OF_INDEXES) {
		TlsSetValue(g_tls_slot, h);
	}
}

/* Forward declarations for MIDL allocation and widl-generated server routines. */
void * __RPC_USER MIDL_user_allocate(size_t size);
void __RPC_USER MIDL_user_free(void *p);

void * __RPC_USER MIDL_user_allocate(size_t size) {
	return malloc(size);
}

void __RPC_USER MIDL_user_free(void *p) {
	free(p);
}

static const RPC_CLIENT_INTERFACE g_mark_cli_if = {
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

static unsigned long get_current_client_pid(void) {
	static fn_inq_local_pid_t fn = NULL;
	static LONG init_state = 0;
	if (InterlockedCompareExchange(&init_state, 1, 0) == 0) {
		HMODULE mod = GetModuleHandleW(L"rpcrt4.dll");
		if (!mod) {
			mod = LoadLibraryW(L"rpcrt4.dll");
		}
		if (mod) {
			fn = (fn_inq_local_pid_t)(void *)GetProcAddress(mod, "I_RpcBindingInqLocalClientPID");
		}
		InterlockedExchange(&init_state, 2);
	} else {
		while (InterlockedCompareExchange(&init_state, 2, 2) != 2) {
			Sleep(0);
		}
	}
	if (!fn) {
		return 0;
	}
	unsigned long pid = 0;
	RPC_BINDING_HANDLE cur_binding = get_tls_binding();
	if (cur_binding && fn(cur_binding, &pid) == RPC_S_OK && pid != 0) {
		return pid;
	}
	if (fn(NULL, &pid) == RPC_S_OK && pid != 0) {
		return pid;
	}
	return 0;
}

static size_t ndr_align4(size_t n) {
	return (n + 3u) & ~3u;
}

static void send_mark_to_client_pid(void *user_data, const wchar_t *mark_name) {
	unsigned long client_pid = *(const unsigned long *)user_data;
	if (client_pid == 0 || !mark_name) {
		return;
	}
	size_t name_len = wcslen(mark_name);
	if (name_len > (size_t)0x0FFFFFFFu) {
		return;
	}
	uint32_t count = (uint32_t)(name_len + 1u);
	size_t wire_len = ndr_align4(12u + (size_t)count * 2u);
	if (wire_len > (size_t)0xFFFFFFFFu) {
		return;
	}

	wchar_t mark_ep[128];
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

	RPC_MESSAGE msg;
	memset(&msg, 0, sizeof(msg));
	msg.Handle = hb;
	msg.RpcInterfaceInformation = (void *)&g_mark_cli_if;
	msg.ProcNum = NVDA_CTLR2_OP_ON_SSML_MARK_REACHED;
	msg.DataRepresentation = 0x00000010UL;
	msg.BufferLength = (unsigned int)wire_len;

	if (I_RpcGetBuffer(&msg) == RPC_S_OK && msg.Buffer) {
		uint8_t *buf = (uint8_t *)msg.Buffer;
		uint32_t zero = 0u;
		memcpy(buf, &count, 4u);
		memcpy(buf + 4u, &zero, 4u);
		memcpy(buf + 8u, &count, 4u);
		memcpy(buf + 12u, mark_name, (size_t)count * 2u);
		size_t end = 12u + (size_t)count * 2u;
		if (wire_len > end) {
			memset(buf + end, 0, wire_len - end);
		}
		(void)I_RpcSendReceive(&msg);
		if (msg.Buffer) {
			I_RpcFreeBuffer(&msg);
		}
	}
	RpcBindingFree(&hb);
}

static void __RPC_STUB ctlr2_speak_ssml_thunk(PRPC_MESSAGE msg) {
	RPC_BINDING_HANDLE prev = get_tls_binding();
	set_tls_binding(msg ? msg->Handle : NULL);
	g_orig_if2_speak_ssml(msg);
	set_tls_binding(prev);
}

error_status_t __stdcall srv_testIfRunning(void) {
	return linda_ctlr_ipc_test_if_running();
}

error_status_t __stdcall srv_speakText(const wchar_t *text) {
	return linda_ctlr_ipc_speak_text(text);
}

error_status_t __stdcall srv_cancelSpeech(void) {
	return linda_ctlr_ipc_cancel_speech();
}

error_status_t __stdcall srv_brailleMessage(const wchar_t *message) {
	return linda_ctlr_ipc_braille_message(message);
}

error_status_t __stdcall srv_getProcessId(unsigned long *pid) {
	return linda_ctlr_ipc_get_process_id(pid);
}

error_status_t __stdcall srv_speakSsml(
	const wchar_t *ssml,
	const SYMBOL_LEVEL symbolLevel,
	const SPEECH_PRIORITY priority,
	const boolean asynchronous
) {
	unsigned long client_pid = 0;
	if (!asynchronous) {
		client_pid = get_current_client_pid();
	}
	return linda_ctlr_ipc_speak_ssml(
		ssml,
		(int32_t)symbolLevel,
		(int32_t)priority,
		asynchronous,
		(!asynchronous && client_pid != 0) ? send_mark_to_client_pid : NULL,
		&client_pid
	);
}

error_status_t __stdcall srv_onSsmlMarkReached(const wchar_t *mark) {
	(void)mark;
	return ERROR_CALL_NOT_IMPLEMENTED;
}

error_status_t __stdcall srv_isSpeaking(boolean *speaking) {
	return linda_ctlr_ipc_is_speaking(speaking);
}

bool linda_ctlr_srv_resolve_endpoint(const wchar_t *explicit_ep, wchar_t *out, size_t cap) {
	if (!out || cap < 16) {
		return false;
	}
	if (explicit_ep && explicit_ep[0]) {
		wcsncpy(out, explicit_ep, cap - 1);
		out[cap - 1] = L'\0';
		return true;
	}
	DWORD env_len = GetEnvironmentVariableW(L"LINDA_NVDA_CTLR_ENDPOINT", out, (DWORD)cap);
	if (env_len > 0 && env_len < cap) {
		return true;
	}
	char ns_utf8[192];
	if (linda_desktop_namespace(ns_utf8, sizeof(ns_utf8))) {
		wchar_t *wns = NULL;
		if (linda_utf8_to_utf16(ns_utf8, &wns, NULL) && wns && wns[0]) {
			_snwprintf(out, cap - 1, L"NvdaCtlr.%ls", wns);
			out[cap - 1] = L'\0';
			free(wns);
			return true;
		}
		free(wns);
	}
	DWORD sess_id = 0;
	ProcessIdToSessionId(GetCurrentProcessId(), &sess_id);
	_snwprintf(out, cap - 1, L"NvdaCtlr.%lu.Default", (unsigned long)sess_id);
	out[cap - 1] = L'\0';
	return true;
}

static RPC_IF_HANDLE build_if2_handle(void) {
	const RPC_SERVER_INTERFACE *orig = (const RPC_SERVER_INTERFACE *)srv_NvdaController2_v1_0_s_ifspec;
	if (!orig || !orig->DispatchTable || orig->DispatchTable->DispatchTableCount < 3 ||
	    !orig->DispatchTable->DispatchTable) {
		return srv_NvdaController2_v1_0_s_ifspec;
	}
	memcpy(&g_if2_copy, orig, sizeof(g_if2_copy));
	memcpy(&g_if2_dispatch_copy, orig->DispatchTable, sizeof(g_if2_dispatch_copy));
	for (unsigned int i = 0; i < 3u; ++i) {
		g_if2_funcs_copy[i] = orig->DispatchTable->DispatchTable[i];
	}
	g_orig_if2_speak_ssml = g_if2_funcs_copy[NVDA_CTLR2_OP_SPEAK_SSML];
	g_if2_funcs_copy[NVDA_CTLR2_OP_SPEAK_SSML] = ctlr2_speak_ssml_thunk;
	g_if2_dispatch_copy.DispatchTable = g_if2_funcs_copy;
	g_if2_copy.DispatchTable = &g_if2_dispatch_copy;
	g_if2_wrapped = true;
	return (RPC_IF_HANDLE)&g_if2_copy;
}

linda_ctlr_srv_err_t linda_ctlr_srv_start(
	const wchar_t *explicit_ep,
	wchar_t *out_ep,
	size_t out_ep_cap
) {
	ensure_srv_cs();
	EnterCriticalSection(&g_srv_cs);

	if (g_started) {
		LeaveCriticalSection(&g_srv_cs);
		return LINDA_CTLR_SRV_OK;
	}
	linda_ctlr_ipc_init();
	ensure_tls_slot();

	wchar_t ep[256];
	if (!linda_ctlr_srv_resolve_endpoint(explicit_ep, ep, 256)) {
		free_tls_slot();
		LeaveCriticalSection(&g_srv_cs);
		return LINDA_CTLR_SRV_ERR_INVALID_ARG;
	}

	wchar_t mutex_name[320];
	_snwprintf(mutex_name, 319, L"Local\\LindaNcalrpcHost.%ls", ep);
	mutex_name[319] = L'\0';
	for (size_t i = 6; mutex_name[i]; ++i) {
		if (mutex_name[i] == L'\\') {
			mutex_name[i] = L'_';
		}
	}

	HANDLE mtx = CreateMutexW(NULL, FALSE, mutex_name);
	if (!mtx) {
		free_tls_slot();
		LeaveCriticalSection(&g_srv_cs);
		return LINDA_CTLR_SRV_ERR_RPC;
	}
	if (GetLastError() == ERROR_ALREADY_EXISTS) {
		CloseHandle(mtx);
		free_tls_slot();
		LeaveCriticalSection(&g_srv_cs);
		return LINDA_CTLR_SRV_ERR_ALREADY_RUNNING;
	}

	RPC_STATUS st = RpcServerUseProtseqEpW((RPC_WSTR)L"ncalrpc", 64, (RPC_WSTR)ep, NULL);
	if (st != RPC_S_OK && st != RPC_S_DUPLICATE_ENDPOINT) {
		CloseHandle(mtx);
		free_tls_slot();
		LeaveCriticalSection(&g_srv_cs);
		return LINDA_CTLR_SRV_ERR_RPC;
	}

	RPC_IF_HANDLE if2 = build_if2_handle();
	RPC_IF_HANDLE ifs[3] = {
		srv_NvdaController_v1_0_s_ifspec,
		if2,
		srv_NvdaController3_v1_0_s_ifspec,
	};
	for (int i = 0; i < 3; ++i) {
		st = RpcServerRegisterIf2(
			ifs[i], NULL, NULL, RPC_IF_ALLOW_CALLBACKS_WITH_NO_AUTH, 64, (unsigned)-1, NULL
		);
		if (st != RPC_S_OK && st != RPC_S_TYPE_ALREADY_REGISTERED) {
			for (int j = 0; j < i; ++j) {
				RpcServerUnregisterIf(ifs[j], NULL, 1);
			}
			g_if2_wrapped = false;
			CloseHandle(mtx);
			free_tls_slot();
			LeaveCriticalSection(&g_srv_cs);
			return LINDA_CTLR_SRV_ERR_RPC;
		}
	}

	st = RpcServerListen(1, 64, TRUE);
	if (st != RPC_S_OK && st != RPC_S_ALREADY_LISTENING) {
		for (int i = 0; i < 3; ++i) {
			RpcServerUnregisterIf(ifs[i], NULL, 1);
		}
		g_if2_wrapped = false;
		CloseHandle(mtx);
		free_tls_slot();
		LeaveCriticalSection(&g_srv_cs);
		return LINDA_CTLR_SRV_ERR_RPC;
	}

	g_instance_mutex = mtx;
	g_started = true;
	if (out_ep && out_ep_cap > 0) {
		wcsncpy(out_ep, ep, out_ep_cap - 1);
		out_ep[out_ep_cap - 1] = L'\0';
	}
	LeaveCriticalSection(&g_srv_cs);
	return LINDA_CTLR_SRV_OK;
}

void linda_ctlr_srv_stop(bool stop_listening) {
	ensure_srv_cs();
	EnterCriticalSection(&g_srv_cs);
	if (!g_started) {
		LeaveCriticalSection(&g_srv_cs);
		return;
	}
	RPC_IF_HANDLE if2 = g_if2_wrapped ? (RPC_IF_HANDLE)&g_if2_copy : srv_NvdaController2_v1_0_s_ifspec;
	RpcServerUnregisterIf(srv_NvdaController_v1_0_s_ifspec, NULL, 1);
	RpcServerUnregisterIf(if2, NULL, 1);
	RpcServerUnregisterIf(srv_NvdaController3_v1_0_s_ifspec, NULL, 1);
	if (stop_listening) {
		RpcMgmtStopServerListening(NULL);
		RpcMgmtWaitServerListen();
	}
	if (g_instance_mutex) {
		CloseHandle(g_instance_mutex);
		g_instance_mutex = NULL;
	}
	g_started = false;
	g_if2_wrapped = false;
	free_tls_slot();
	LeaveCriticalSection(&g_srv_cs);
}
