#include "nvdaController.h"

#include <process.h>
#include <stdio.h>
#include <stdlib.h>

static CRITICAL_SECTION g_cb_cs;
static LONG g_cb_cs_init = 0;
static onSsmlMarkReachedFuncType g_mark_cb = NULL;

static void ensure_cs_init(void) {
	if (InterlockedCompareExchange(&g_cb_cs_init, 1, 0) == 0) {
		InitializeCriticalSection(&g_cb_cs);
		InterlockedExchange(&g_cb_cs_init, 2);
	} else {
		while (InterlockedCompareExchange(&g_cb_cs_init, 2, 2) != 2) {
			Sleep(0);
		}
	}
}

BOOL WINAPI DllMain(HINSTANCE hinst, DWORD reason, LPVOID reserved) {
	(void)hinst;
	(void)reserved;
	if (reason == DLL_PROCESS_ATTACH) {
		ensure_cs_init();
	} else if (reason == DLL_PROCESS_DETACH && g_cb_cs_init == 2) {
		DeleteCriticalSection(&g_cb_cs);
	}
	return TRUE;
}

static void resolve_endpoint(wchar_t *out, size_t cap) {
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

static RPC_STATUS normalize_rpc_error(RPC_STATUS st) {
	if (st == RPC_S_SERVER_UNAVAILABLE || st == RPC_S_NO_ENDPOINT_FOUND ||
	    st == EPT_S_NOT_REGISTERED || st == ERROR_FILE_NOT_FOUND ||
	    st == RPC_S_INVALID_ENDPOINT_FORMAT) {
		return RPC_S_SERVER_UNAVAILABLE;
	}
	return st;
}

static void __RPC_STUB mark_callback_dispatch(PRPC_MESSAGE msg) {
	uint32_t rc = ERROR_SUCCESS;
	if (msg->ProcNum == NVDA_CTLR2_OP_ON_SSML_MARK_REACHED && msg->Buffer &&
	    msg->BufferLength >= 12u) {
		wchar_t mark[512] = L"";
		size_t off = 0;
		if (ndr_read_wstr((const uint8_t *)msg->Buffer, msg->BufferLength, &off, mark, 512)) {
			ensure_cs_init();
			EnterCriticalSection(&g_cb_cs);
			onSsmlMarkReachedFuncType cb = g_mark_cb;
			LeaveCriticalSection(&g_cb_cs);
			if (cb) {
				rc = (uint32_t)cb(mark);
			}
		} else {
			rc = ERROR_INVALID_PARAMETER;
		}
	} else {
		rc = RPC_S_PROCNUM_OUT_OF_RANGE;
	}
	msg->BufferLength = 4u;
	if (I_RpcGetBuffer(msg) == RPC_S_OK && msg->Buffer) {
		memcpy(msg->Buffer, &rc, 4u);
	}
}

static RPC_DISPATCH_FUNCTION g_mark_funcs[] = {
	mark_callback_dispatch,
	mark_callback_dispatch,
	mark_callback_dispatch,
};
static RPC_DISPATCH_TABLE g_mark_dispatch = {3, g_mark_funcs, 0};

static RPC_CLIENT_INTERFACE g_client_if1 = {
	sizeof(RPC_CLIENT_INTERFACE),
	{
		{0xDFF50B99, 0xF7FD, 0x4CA7, {0xA8, 0x2C, 0xDA, 0xEB, 0x3E, 0x02, 0x52, 0x95}},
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

static RPC_CLIENT_INTERFACE g_client_if2 = {
	sizeof(RPC_CLIENT_INTERFACE),
	{
		{0x3D168D45, 0xCB58, 0x4270, {0x82, 0x57, 0x4E, 0x0B, 0xE5, 0x15, 0xD5, 0x57}},
		{1, 0},
	},
	{
		{0x8A885D04, 0x1CEB, 0x11C9, {0x9F, 0xE8, 0x08, 0x00, 0x2B, 0x10, 0x48, 0x60}},
		{2, 0},
	},
	&g_mark_dispatch,
	0,
	NULL,
	0,
	NULL,
	0,
};

static RPC_CLIENT_INTERFACE g_client_if3 = {
	sizeof(RPC_CLIENT_INTERFACE),
	{
		{0x019E4216, 0xA9A1, 0x7540, {0xA2, 0x17, 0xE1, 0xA2, 0xD2, 0x79, 0x30, 0x25}},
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

static RPC_SERVER_INTERFACE g_mark_srv_if = {
	sizeof(RPC_SERVER_INTERFACE),
	{
		{0x3D168D45, 0xCB58, 0x4270, {0x82, 0x57, 0x4E, 0x0B, 0xE5, 0x15, 0xD5, 0x57}},
		{1, 0},
	},
	{
		{0x8A885D04, 0x1CEB, 0x11C9, {0x9F, 0xE8, 0x08, 0x00, 0x2B, 0x10, 0x48, 0x60}},
		{2, 0},
	},
	&g_mark_dispatch,
	0,
	NULL,
	NULL,
	NULL,
	0,
};

enum {
	OUT_NONE = 0,
	OUT_U32 = 1,
	OUT_U8 = 2,
};

static error_status_t rpc_call(
	RPC_CLIENT_INTERFACE *iface,
	unsigned int proc_num,
	const uint8_t *req_buf,
	size_t req_len,
	int out_kind,
	uint32_t *out_val
) {
	wchar_t endpoint[256];
	resolve_endpoint(endpoint, 256);

	RPC_WSTR str_bind = NULL;
	RPC_STATUS st = RpcStringBindingComposeW(
		NULL, (RPC_WSTR)L"ncalrpc", NULL, (RPC_WSTR)endpoint, NULL, &str_bind
	);
	if (st != RPC_S_OK) {
		return (error_status_t)normalize_rpc_error(st);
	}

	RPC_BINDING_HANDLE hbind = NULL;
	st = RpcBindingFromStringBindingW(str_bind, &hbind);
	RpcStringFreeW(&str_bind);
	if (st != RPC_S_OK || !hbind) {
		return (error_status_t)normalize_rpc_error(st);
	}

	RPC_MESSAGE msg;
	memset(&msg, 0, sizeof(msg));
	msg.Handle = hbind;
	msg.RpcInterfaceInformation = iface;
	msg.ProcNum = proc_num;
	msg.DataRepresentation = 0x00000010UL;
	msg.BufferLength = (unsigned int)req_len;

	st = I_RpcGetBuffer(&msg);
	if (st != RPC_S_OK) {
		RpcBindingFree(&hbind);
		return (error_status_t)normalize_rpc_error(st);
	}
	if (req_len > 0 && req_buf && msg.Buffer) {
		memcpy(msg.Buffer, req_buf, req_len);
	}

	st = I_RpcSendReceive(&msg);
	if (st != RPC_S_OK) {
		I_RpcFreeBuffer(&msg);
		RpcBindingFree(&hbind);
		return (error_status_t)normalize_rpc_error(st);
	}

	error_status_t ret = RPC_X_BAD_STUB_DATA;
	const uint8_t *resp = (const uint8_t *)msg.Buffer;
	size_t resp_len = msg.BufferLength;
	size_t min_len = (out_kind != OUT_NONE) ? 8u : 4u;
	if (resp && resp_len >= min_len) {
		size_t off = 0;
		int ok = 1;
		uint32_t v32 = 0;
		uint8_t v8 = 0;
		if (out_kind == OUT_U32) {
			ok = ndr_read_u32(resp, resp_len, &off, &v32);
		} else if (out_kind == OUT_U8) {
			ok = ndr_read_u8(resp, resp_len, &off, &v8);
			v32 = v8 ? 1u : 0u;
		}
		uint32_t status_u32 = 0;
		if (ok && ndr_read_u32(resp, resp_len, &off, &status_u32)) {
			ret = (error_status_t)status_u32;
			if (out_kind != OUT_NONE && out_val && ret == ERROR_SUCCESS) {
				*out_val = v32;
			}
		}
	}

	I_RpcFreeBuffer(&msg);
	RpcBindingFree(&hbind);
	return ret;
}

error_status_t __stdcall nvdaController_testIfRunning(void) {
	return rpc_call(&g_client_if1, NVDA_CTLR_OP_TEST_IF_RUNNING, NULL, 0, OUT_NONE, NULL);
}

error_status_t __stdcall nvdaController_speakText(const wchar_t *text) {
	if (!text) {
		return ERROR_INVALID_PARAMETER;
	}
	size_t sz = ndr_wstr_wire_size(text);
	uint8_t *buf = (uint8_t *)calloc(1, sz);
	if (!buf) {
		return ERROR_OUTOFMEMORY;
	}
	size_t written = ndr_write_wstr(buf, 0, text);
	error_status_t rc = rpc_call(&g_client_if1, NVDA_CTLR_OP_SPEAK_TEXT, buf, written, OUT_NONE, NULL);
	free(buf);
	return rc;
}

error_status_t __stdcall nvdaController_cancelSpeech(void) {
	return rpc_call(&g_client_if1, NVDA_CTLR_OP_CANCEL_SPEECH, NULL, 0, OUT_NONE, NULL);
}

error_status_t __stdcall nvdaController_brailleMessage(const wchar_t *message) {
	if (!message) {
		return ERROR_INVALID_PARAMETER;
	}
	size_t sz = ndr_wstr_wire_size(message);
	uint8_t *buf = (uint8_t *)calloc(1, sz);
	if (!buf) {
		return ERROR_OUTOFMEMORY;
	}
	size_t written = ndr_write_wstr(buf, 0, message);
	error_status_t rc = rpc_call(&g_client_if1, NVDA_CTLR_OP_BRAILLE_MESSAGE, buf, written, OUT_NONE, NULL);
	free(buf);
	return rc;
}

error_status_t __stdcall nvdaController_speakSsml(
	const wchar_t *ssml,
	const SYMBOL_LEVEL symbolLevel,
	const SPEECH_PRIORITY priority,
	const boolean asynchronous
) {
	if (!ssml) {
		return ERROR_INVALID_PARAMETER;
	}
	ensure_cs_init();
	EnterCriticalSection(&g_cb_cs);
	onSsmlMarkReachedFuncType cb = g_mark_cb;
	LeaveCriticalSection(&g_cb_cs);

	/* Expose per-PID mark listener for Wine where MSRPC [callback] on msg->Handle is unsupported. */
	int mark_srv_registered = 0;
	if (!asynchronous && cb != NULL) {
		wchar_t mark_ep[128] = L"";
		_snwprintf(mark_ep, 127, L"NvdaCtlrMark.%lu", (unsigned long)GetCurrentProcessId());
		mark_ep[127] = L'\0';
		RPC_STATUS st_ep = RpcServerUseProtseqEpW((RPC_WSTR)L"ncalrpc", 10, (RPC_WSTR)mark_ep, NULL);
		RPC_STATUS st_if = RpcServerRegisterIf2(
			&g_mark_srv_if, NULL, NULL, RPC_IF_ALLOW_CALLBACKS_WITH_NO_AUTH, 10, (unsigned)-1, NULL
		);
		if ((st_ep == RPC_S_OK || st_ep == RPC_S_DUPLICATE_ENDPOINT) &&
		    (st_if == RPC_S_OK || st_if == RPC_S_TYPE_ALREADY_REGISTERED)) {
			RPC_STATUS st_listen = RpcServerListen(1, 10, TRUE);
			if (st_listen == RPC_S_OK || st_listen == RPC_S_ALREADY_LISTENING) {
				mark_srv_registered = 1;
			}
		}
	}

	size_t sz = ndr_wstr_wire_size(ssml) + 12u;
	uint8_t *buf = (uint8_t *)calloc(1, sz);
	if (!buf) {
		if (mark_srv_registered) {
			RpcServerUnregisterIf(&g_mark_srv_if, NULL, 1);
		}
		return ERROR_OUTOFMEMORY;
	}
	size_t off = 0;
	off = ndr_write_wstr(buf, off, ssml);
	off = ndr_write_u32(buf, off, (uint32_t)symbolLevel);
	off = ndr_write_u32(buf, off, (uint32_t)priority);
	off = ndr_write_u8(buf, off, asynchronous ? 1u : 0u);

	error_status_t rc = rpc_call(&g_client_if2, NVDA_CTLR2_OP_SPEAK_SSML, buf, off, OUT_NONE, NULL);
	free(buf);

	if (mark_srv_registered) {
		RpcServerUnregisterIf(&g_mark_srv_if, NULL, 1);
	}
	return rc;
}

error_status_t __stdcall nvdaController_setOnSsmlMarkReachedCallback(
	onSsmlMarkReachedFuncType callback
) {
	ensure_cs_init();
	EnterCriticalSection(&g_cb_cs);
	g_mark_cb = callback;
	LeaveCriticalSection(&g_cb_cs);
	return ERROR_SUCCESS;
}

error_status_t __stdcall nvdaController_isSpeaking(boolean *isSpeaking) {
	if (!isSpeaking) {
		return ERROR_INVALID_PARAMETER;
	}
	uint32_t val = 0;
	error_status_t rc = rpc_call(&g_client_if3, NVDA_CTLR3_OP_IS_SPEAKING, NULL, 0, OUT_U8, &val);
	if (rc == ERROR_SUCCESS) {
		*isSpeaking = val ? 1 : 0;
	}
	return rc;
}

error_status_t __stdcall nvdaController_getProcessId(unsigned long *pid) {
	if (!pid) {
		return ERROR_INVALID_PARAMETER;
	}
	uint32_t val = 0;
	error_status_t rc = rpc_call(&g_client_if2, NVDA_CTLR2_OP_GET_PROCESS_ID, NULL, 0, OUT_U32, &val);
	if (rc == ERROR_SUCCESS) {
		*pid = (unsigned long)val;
	}
	return rc;
}
