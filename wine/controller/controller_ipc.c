#include "controller_ipc.h"

#include "linda_ipc.h"
#include "linda_json.h"
#include "linda_utf.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct {
	linda_ipc_client_t *ipc;
	volatile LONG refcount;
} ctlr_conn_t;

typedef struct ssml_waiter {
	uint64_t call_id;
	CRITICAL_SECTION cs;
	CONDITION_VARIABLE cv;
	wchar_t **marks;
	size_t head;
	size_t tail;
	size_t cap;
	bool rpc_done;
	error_status_t rpc_status;
	linda_ipc_err_t ipc_err;
	struct ssml_waiter *next;
} ssml_waiter_t;

typedef struct {
	ctlr_conn_t *conn;
	char *params_json;
	ssml_waiter_t *waiter;
} ssml_call_args_t;

static CRITICAL_SECTION g_conn_cs;
static CRITICAL_SECTION g_connect_cs;
static CRITICAL_SECTION g_waiters_cs;
static volatile LONG g_cs_state = 0;

static ctlr_conn_t *g_conn = NULL;
static ssml_waiter_t *g_waiters = NULL;
static volatile LONGLONG g_next_call_id = 0;
static char g_exe_name[128] = "nvdaControllerClient";
static LONG g_exe_name_init = 0;
static PVOID volatile g_state_cb = NULL;

void linda_ctlr_ipc_set_state_callback(linda_ctlr_state_fn cb) {
	PVOID ptr = NULL;
	memcpy(&ptr, &cb, sizeof(ptr));
	InterlockedExchangePointer(&g_state_cb, ptr);
}

static void notify_state_change(void) {
	PVOID ptr = InterlockedCompareExchangePointer(&g_state_cb, NULL, NULL);
	if (!ptr) {
		return;
	}
	linda_ctlr_state_fn cb = NULL;
	memcpy(&cb, &ptr, sizeof(cb));
	if (cb) {
		cb();
	}
}

static void on_ipc_disconnect(void *user_data) {
	(void)user_data;
	notify_state_change();
}

bool linda_ctlr_ipc_is_connected(void) {
	if (InterlockedCompareExchange(&g_cs_state, 2, 2) != 2) {
		return false;
	}
	EnterCriticalSection(&g_conn_cs);
	bool alive = (g_conn != NULL && linda_ipc_is_connected(g_conn->ipc));
	LeaveCriticalSection(&g_conn_cs);
	return alive;
}

void linda_ctlr_ipc_init(void) {
	LONG prev = InterlockedCompareExchange(&g_cs_state, 1, 0);
	if (prev == 0) {
		InitializeCriticalSection(&g_conn_cs);
		InitializeCriticalSection(&g_connect_cs);
		InitializeCriticalSection(&g_waiters_cs);
		InterlockedExchange(&g_cs_state, 2);
	} else {
		while (InterlockedCompareExchange(&g_cs_state, 2, 2) != 2) {
			Sleep(0);
		}
	}
}

static void release_conn(ctlr_conn_t *conn) {
	if (!conn) {
		return;
	}
	if (InterlockedDecrement(&conn->refcount) == 0) {
		if (conn->ipc) {
			linda_ipc_close(conn->ipc);
		}
		free(conn);
	}
}

void linda_ctlr_ipc_shutdown(bool cleanup_cs) {
	if (InterlockedCompareExchange(&g_cs_state, 2, 2) != 2) {
		return;
	}
	EnterCriticalSection(&g_conn_cs);
	ctlr_conn_t *old = g_conn;
	g_conn = NULL;
	LeaveCriticalSection(&g_conn_cs);
	release_conn(old);

	if (cleanup_cs) {
		EnterCriticalSection(&g_conn_cs);
		LeaveCriticalSection(&g_conn_cs);
		DeleteCriticalSection(&g_waiters_cs);
		DeleteCriticalSection(&g_connect_cs);
		DeleteCriticalSection(&g_conn_cs);
		InterlockedExchange(&g_cs_state, 0);
	}
}

bool linda_ctlr_ipc_detach_cleanup(void) {
	if (InterlockedCompareExchange(&g_cs_state, 2, 2) != 2) {
		return true;
	}
	EnterCriticalSection(&g_conn_cs);
	bool has_conn = (g_conn != NULL);
	LeaveCriticalSection(&g_conn_cs);
	if (has_conn) {
		/* Never call linda_ipc_close() / WaitForSingleObject(reader_thread) under loader lock. */
		return false;
	}
	DeleteCriticalSection(&g_waiters_cs);
	DeleteCriticalSection(&g_connect_cs);
	DeleteCriticalSection(&g_conn_cs);
	InterlockedExchange(&g_cs_state, 0);
	return true;
}

static bool pin_self_module(void) {
	static volatile LONG pinned_state = 0;
	if (InterlockedCompareExchange(&pinned_state, 2, 2) == 2) {
		return true;
	}
	HMODULE self_mod = NULL;
	if (!GetModuleHandleExW(
		    GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_PIN,
		    (LPCWSTR)&linda_ctlr_ipc_init,
		    &self_mod
	    )) {
		return false;
	}
	InterlockedExchange(&pinned_state, 2);
	return true;
}

static const char *current_exe_name(void) {
	if (InterlockedCompareExchange(&g_exe_name_init, 1, 0) == 0) {
		wchar_t wpath[MAX_PATH];
		DWORD n = GetModuleFileNameW(NULL, wpath, MAX_PATH);
		if (n > 0 && n < MAX_PATH) {
			const wchar_t *base = wpath;
			for (const wchar_t *p = wpath; *p; ++p) {
				if (*p == L'\\' || *p == L'/') {
					base = p + 1;
				}
			}
			char *utf8 = NULL;
			if (linda_utf16_to_utf8(base, &utf8, NULL) && utf8 && utf8[0]) {
				snprintf(g_exe_name, sizeof(g_exe_name), "%s", utf8);
			}
			free(utf8);
		}
		InterlockedExchange(&g_exe_name_init, 2);
	} else {
		while (InterlockedCompareExchange(&g_exe_name_init, 2, 2) != 2) {
			Sleep(0);
		}
	}
	return g_exe_name;
}

static bool waiter_push_mark(ssml_waiter_t *w, wchar_t *wmark) {
	EnterCriticalSection(&w->cs);
	if (w->tail == w->cap) {
		if (w->head > 0) {
			size_t active = w->tail - w->head;
			if (active > 0) {
				memmove(w->marks, w->marks + w->head, active * sizeof(wchar_t *));
			}
			w->head = 0;
			w->tail = active;
		} else {
			size_t new_cap = (w->cap == 0) ? 16u : (w->cap * 2u);
			wchar_t **next_buf = (wchar_t **)realloc(w->marks, new_cap * sizeof(wchar_t *));
			if (!next_buf) {
				LeaveCriticalSection(&w->cs);
				return false;
			}
			w->marks = next_buf;
			w->cap = new_cap;
		}
	}
	w->marks[w->tail++] = wmark;
	WakeAllConditionVariable(&w->cv);
	LeaveCriticalSection(&w->cs);
	return true;
}

static void on_ipc_event(void *user_data, const char *method, const char *params_json) {
	(void)user_data;
	if (!method || strcmp(method, "controller.ssmlMarkReached") != 0 || !params_json) {
		return;
	}
	linda_json_value_t *root = linda_json_parse(params_json, strlen(params_json));
	if (!root) {
		return;
	}
	uint64_t call_id = 0;
	const char *name = NULL;
	const linda_json_value_t *id_val = linda_json_obj_get(root, "callId");
	const linda_json_value_t *name_val = linda_json_obj_get(root, "name");
	if (!linda_json_as_u64(id_val, &call_id) || !linda_json_as_str(name_val, &name, NULL) || !name) {
		linda_json_free(root);
		return;
	}
	wchar_t *wmark = NULL;
	if (!linda_utf8_to_utf16(name, &wmark, NULL) || !wmark) {
		linda_json_free(root);
		return;
	}
	linda_json_free(root);

	EnterCriticalSection(&g_waiters_cs);
	ssml_waiter_t *target = g_waiters;
	while (target && target->call_id != call_id) {
		target = target->next;
	}
	if (target) {
		if (!waiter_push_mark(target, wmark)) {
			free(wmark);
		}
	} else {
		free(wmark);
	}
	LeaveCriticalSection(&g_waiters_cs);
}

static void register_waiter(ssml_waiter_t *w) {
	EnterCriticalSection(&g_waiters_cs);
	w->next = g_waiters;
	g_waiters = w;
	LeaveCriticalSection(&g_waiters_cs);
}

static void unregister_waiter(ssml_waiter_t *w) {
	EnterCriticalSection(&g_waiters_cs);
	ssml_waiter_t **pp = &g_waiters;
	while (*pp) {
		if (*pp == w) {
			*pp = w->next;
			break;
		}
		pp = &(*pp)->next;
	}
	LeaveCriticalSection(&g_waiters_cs);

	EnterCriticalSection(&w->cs);
	for (size_t i = w->head; i < w->tail; ++i) {
		free(w->marks[i]);
	}
	free(w->marks);
	w->marks = NULL;
	LeaveCriticalSection(&w->cs);
	DeleteCriticalSection(&w->cs);
}

static void invalidate_conn(ctlr_conn_t *conn) {
	if (!conn) {
		return;
	}
	ctlr_conn_t *dropped = NULL;
	EnterCriticalSection(&g_conn_cs);
	if (g_conn == conn) {
		dropped = g_conn;
		g_conn = NULL;
	}
	LeaveCriticalSection(&g_conn_cs);
	release_conn(dropped);
}

static ctlr_conn_t *acquire_conn(void) {
	linda_ctlr_ipc_init();

	EnterCriticalSection(&g_conn_cs);
	ctlr_conn_t *cur = g_conn;
	if (cur && linda_ipc_is_connected(cur->ipc)) {
		InterlockedIncrement(&cur->refcount);
		LeaveCriticalSection(&g_conn_cs);
		return cur;
	}
	if (cur) {
		g_conn = NULL;
	}
	LeaveCriticalSection(&g_conn_cs);
	release_conn(cur);

	EnterCriticalSection(&g_connect_cs);
	EnterCriticalSection(&g_conn_cs);
	cur = g_conn;
	if (cur && linda_ipc_is_connected(cur->ipc)) {
		InterlockedIncrement(&cur->refcount);
		LeaveCriticalSection(&g_conn_cs);
		LeaveCriticalSection(&g_connect_cs);
		return cur;
	}
	if (cur) {
		g_conn = NULL;
	}
	LeaveCriticalSection(&g_conn_cs);
	release_conn(cur);

	linda_ipc_endpoint_t ep;
	if (linda_ipc_discover(&ep) != LINDA_IPC_OK) {
		LeaveCriticalSection(&g_connect_cs);
		return NULL;
	}

	/* Pin the module before spawning reader_thread so FreeLibrary() never triggers
	 * DLL_PROCESS_DETACH while reader_thread is running or under OS loader lock. */
	if (!pin_self_module()) {
		LeaveCriticalSection(&g_connect_cs);
		return NULL;
	}

	linda_ipc_config_t cfg;
	memset(&cfg, 0, sizeof(cfg));
	cfg.exe_name = current_exe_name();
	cfg.connect_timeout_ms = 2000u;
	cfg.on_event = on_ipc_event;
	cfg.on_disconnect = on_ipc_disconnect;

	linda_ipc_client_t *ipc = NULL;
	if (linda_ipc_connect(&ep, &cfg, &ipc) != LINDA_IPC_OK || !ipc) {
		LeaveCriticalSection(&g_connect_cs);
		return NULL;
	}

	ctlr_conn_t *created = (ctlr_conn_t *)calloc(1, sizeof(ctlr_conn_t));
	if (!created) {
		linda_ipc_close(ipc);
		LeaveCriticalSection(&g_connect_cs);
		return NULL;
	}
	created->ipc = ipc;
	/* One ref for g_conn, one ref for the caller. */
	created->refcount = 2;

	EnterCriticalSection(&g_conn_cs);
	g_conn = created;
	LeaveCriticalSection(&g_conn_cs);

	LeaveCriticalSection(&g_connect_cs);
	notify_state_change();
	return created;
}

static error_status_t map_ipc_error(linda_ipc_err_t err, const char *err_json) {
	if (err == LINDA_IPC_ERR_NOMEM) {
		return ERROR_OUTOFMEMORY;
	}
	if (err == LINDA_IPC_ERR_INVALID_ARG || err == LINDA_IPC_ERR_PROTOCOL) {
		return ERROR_INVALID_PARAMETER;
	}
	if (err == LINDA_IPC_ERR_REMOTE && err_json) {
		linda_json_value_t *root = linda_json_parse(err_json, strlen(err_json));
		if (root) {
			int64_t code = 0;
			bool got_code = linda_json_as_i64(linda_json_obj_get(root, "code"), &code);
			linda_json_free(root);
			if (got_code && code == 422) {
				return ERROR_INVALID_PARAMETER;
			}
			if (got_code && code == 503) {
				return RPC_S_SERVER_UNAVAILABLE;
			}
		}
		return RPC_S_CALL_FAILED;
	}
	return RPC_S_SERVER_UNAVAILABLE;
}

static bool is_reconnectable_err(linda_ipc_err_t err) {
	return err == LINDA_IPC_ERR_DISCONNECTED || err == LINDA_IPC_ERR_IO;
}

static error_status_t parse_status_from_result(
	const char *res_json,
	linda_json_value_t **out_root
) {
	if (!res_json) {
		return ERROR_SUCCESS;
	}
	linda_json_value_t *root = linda_json_parse(res_json, strlen(res_json));
	if (!root) {
		return RPC_X_BAD_STUB_DATA;
	}
	int64_t status = 0;
	if (!linda_json_as_i64(linda_json_obj_get(root, "status"), &status)) {
		linda_json_free(root);
		return RPC_X_BAD_STUB_DATA;
	}
	if (out_root) {
		*out_root = root;
	} else {
		linda_json_free(root);
	}
	return (error_status_t)status;
}

static error_status_t invoke_json_rpc(
	const char *method,
	const char *params_json,
	uint32_t timeout_ms,
	linda_json_value_t **out_result
) {
	if (out_result) {
		*out_result = NULL;
	}
	for (int attempt = 0; attempt < 2; ++attempt) {
		ctlr_conn_t *conn = acquire_conn();
		if (!conn) {
			return RPC_S_SERVER_UNAVAILABLE;
		}
		char *res_json = NULL;
		char *err_json = NULL;
		linda_ipc_err_t err = linda_ipc_call(
			conn->ipc, method, params_json ? params_json : "{}", timeout_ms, &res_json, &err_json
		);
		if (err == LINDA_IPC_OK) {
			error_status_t st = parse_status_from_result(res_json, out_result);
			linda_ipc_free(res_json);
			linda_ipc_free(err_json);
			release_conn(conn);
			return st;
		}
		if (is_reconnectable_err(err)) {
			invalidate_conn(conn);
			release_conn(conn);
			linda_ipc_free(res_json);
			linda_ipc_free(err_json);
			if (attempt == 0) {
				continue;
			}
			return RPC_S_SERVER_UNAVAILABLE;
		}
		error_status_t mapped = map_ipc_error(err, err_json);
		if (mapped == RPC_S_SERVER_UNAVAILABLE) {
			invalidate_conn(conn);
		}
		linda_ipc_free(res_json);
		linda_ipc_free(err_json);
		release_conn(conn);
		return mapped;
	}
	return RPC_S_SERVER_UNAVAILABLE;
}

static error_status_t send_text_rpc(const char *method, const wchar_t *text) {
	if (!text) {
		return ERROR_INVALID_PARAMETER;
	}
	char *utf8 = NULL;
	if (!linda_utf16_to_utf8(text, &utf8, NULL) || !utf8) {
		free(utf8);
		return ERROR_INVALID_PARAMETER;
	}
	linda_json_buf_t jb;
	linda_json_buf_init(&jb);
	linda_json_buf_append_cstr(&jb, "{\"text\":");
	linda_json_buf_append_str(&jb, utf8);
	linda_json_buf_append_cstr(&jb, "}");
	free(utf8);
	if (jb.error || !jb.data) {
		linda_json_buf_free(&jb);
		return ERROR_OUTOFMEMORY;
	}
	error_status_t rc = invoke_json_rpc(method, jb.data, LINDA_IPC_DEFAULT_TIMEOUT_MS, NULL);
	linda_json_buf_free(&jb);
	return rc;
}

error_status_t linda_ctlr_ipc_test_if_running(void) {
	return invoke_json_rpc("controller.testIfRunning", "{}", LINDA_IPC_DEFAULT_TIMEOUT_MS, NULL);
}

error_status_t linda_ctlr_ipc_speak_text(const wchar_t *text) {
	return send_text_rpc("controller.speakText", text);
}

error_status_t linda_ctlr_ipc_cancel_speech(void) {
	return invoke_json_rpc("controller.cancelSpeech", "{}", LINDA_IPC_DEFAULT_TIMEOUT_MS, NULL);
}

error_status_t linda_ctlr_ipc_braille_message(const wchar_t *message) {
	return send_text_rpc("controller.brailleMessage", message);
}

static DWORD WINAPI ssml_call_thread_proc(LPVOID param) {
	ssml_call_args_t *args = (ssml_call_args_t *)param;
	char *res_json = NULL;
	char *err_json = NULL;
	linda_ipc_err_t err = linda_ipc_call(
		args->conn->ipc, "controller.speakSsml", args->params_json, 0u, &res_json, &err_json
	);

	error_status_t st;
	if (err == LINDA_IPC_OK) {
		st = parse_status_from_result(res_json, NULL);
	} else {
		st = map_ipc_error(err, err_json);
		if (is_reconnectable_err(err) || st == RPC_S_SERVER_UNAVAILABLE) {
			invalidate_conn(args->conn);
		}
	}

	linda_ipc_free(res_json);
	linda_ipc_free(err_json);

	EnterCriticalSection(&args->waiter->cs);
	args->waiter->ipc_err = err;
	args->waiter->rpc_status = st;
	args->waiter->rpc_done = true;
	WakeAllConditionVariable(&args->waiter->cv);
	LeaveCriticalSection(&args->waiter->cs);
	return 0;
}

static char *build_speak_ssml_json(
	const char *ssml_utf8,
	int32_t symbol_level,
	int32_t priority,
	boolean asynchronous,
	uint64_t call_id
) {
	linda_json_buf_t jb;
	linda_json_buf_init(&jb);
	linda_json_buf_append_cstr(&jb, "{\"ssml\":");
	linda_json_buf_append_str(&jb, ssml_utf8);
	linda_json_buf_append_cstr(&jb, ",\"symbolLevel\":");
	linda_json_buf_append_i64(&jb, (int64_t)symbol_level);
	linda_json_buf_append_cstr(&jb, ",\"priority\":");
	linda_json_buf_append_i64(&jb, (int64_t)priority);
	linda_json_buf_append_cstr(&jb, ",\"asynchronous\":");
	linda_json_buf_append_bool(&jb, asynchronous != 0);
	if (!asynchronous) {
		linda_json_buf_append_cstr(&jb, ",\"callId\":");
		linda_json_buf_append_u64(&jb, call_id);
	}
	linda_json_buf_append_cstr(&jb, "}");
	if (jb.error || !jb.data) {
		linda_json_buf_free(&jb);
		return NULL;
	}
	return jb.data;
}

error_status_t linda_ctlr_ipc_speak_ssml(
	const wchar_t *ssml,
	int32_t symbol_level,
	int32_t priority,
	boolean asynchronous,
	linda_ctlr_mark_fn mark_cb,
	void *mark_user_data
) {
	if (!ssml) {
		return ERROR_INVALID_PARAMETER;
	}
	char *utf8 = NULL;
	if (!linda_utf16_to_utf8(ssml, &utf8, NULL) || !utf8) {
		free(utf8);
		return ERROR_INVALID_PARAMETER;
	}

	if (asynchronous) {
		char *params_json = build_speak_ssml_json(utf8, symbol_level, priority, 1, 0);
		free(utf8);
		if (!params_json) {
			return ERROR_OUTOFMEMORY;
		}
		error_status_t rc = invoke_json_rpc(
			"controller.speakSsml", params_json, LINDA_IPC_DEFAULT_TIMEOUT_MS, NULL
		);
		free(params_json);
		return rc;
	}

	error_status_t final_rc = RPC_S_SERVER_UNAVAILABLE;
	for (int attempt = 0; attempt < 2; ++attempt) {
		uint64_t call_id = (uint64_t)InterlockedIncrement64(&g_next_call_id);
		char *params_json = build_speak_ssml_json(utf8, symbol_level, priority, 0, call_id);
		if (!params_json) {
			final_rc = ERROR_OUTOFMEMORY;
			break;
		}

		ctlr_conn_t *conn = acquire_conn();
		if (!conn) {
			free(params_json);
			final_rc = RPC_S_SERVER_UNAVAILABLE;
			break;
		}

		ssml_waiter_t waiter;
		memset(&waiter, 0, sizeof(waiter));
		waiter.call_id = call_id;
		waiter.ipc_err = LINDA_IPC_OK;
		InitializeCriticalSection(&waiter.cs);
		InitializeConditionVariable(&waiter.cv);
		register_waiter(&waiter);

		ssml_call_args_t args;
		args.conn = conn;
		args.params_json = params_json;
		args.waiter = &waiter;

		HANDLE thr = CreateThread(NULL, 0, ssml_call_thread_proc, &args, 0, NULL);
		if (!thr) {
			unregister_waiter(&waiter);
			release_conn(conn);
			free(params_json);
			final_rc = ERROR_OUTOFMEMORY;
			break;
		}

		bool got_any_mark = false;
		error_status_t rc = ERROR_SUCCESS;
		for (;;) {
			wchar_t *wmark = NULL;
			bool done = false;
			error_status_t st = ERROR_SUCCESS;

			EnterCriticalSection(&waiter.cs);
			while (waiter.head == waiter.tail && !waiter.rpc_done) {
				SleepConditionVariableCS(&waiter.cv, &waiter.cs, INFINITE);
			}
			if (waiter.head < waiter.tail) {
				wmark = waiter.marks[waiter.head++];
			} else if (waiter.rpc_done) {
				done = true;
				st = waiter.rpc_status;
			}
			LeaveCriticalSection(&waiter.cs);

			if (wmark) {
				got_any_mark = true;
				if (mark_cb) {
					mark_cb(mark_user_data, wmark);
				}
				free(wmark);
				continue;
			}
			if (done) {
				rc = st;
				break;
			}
		}

		WaitForSingleObject(thr, INFINITE);
		CloseHandle(thr);
		linda_ipc_err_t call_ipc_err = waiter.ipc_err;
		unregister_waiter(&waiter);
		release_conn(conn);
		free(params_json);

		if (attempt == 0 && !got_any_mark && is_reconnectable_err(call_ipc_err)) {
			continue;
		}
		final_rc = rc;
		break;
	}

	free(utf8);
	return final_rc;
}

error_status_t linda_ctlr_ipc_get_process_id(unsigned long *pid) {
	if (!pid) {
		return ERROR_INVALID_PARAMETER;
	}
	linda_json_value_t *root = NULL;
	error_status_t rc = invoke_json_rpc(
		"controller.getProcessId", "{}", LINDA_IPC_DEFAULT_TIMEOUT_MS, &root
	);
	if (rc == ERROR_SUCCESS && root) {
		uint64_t val = 0;
		if (linda_json_as_u64(linda_json_obj_get(root, "pid"), &val)) {
			*pid = (unsigned long)val;
		} else {
			rc = RPC_X_BAD_STUB_DATA;
		}
	}
	linda_json_free(root);
	return rc;
}

error_status_t linda_ctlr_ipc_is_speaking(boolean *is_speaking) {
	if (!is_speaking) {
		return ERROR_INVALID_PARAMETER;
	}
	linda_json_value_t *root = NULL;
	error_status_t rc = invoke_json_rpc(
		"controller.isSpeaking", "{}", LINDA_IPC_DEFAULT_TIMEOUT_MS, &root
	);
	if (rc == ERROR_SUCCESS && root) {
		bool speaking = false;
		if (linda_json_as_bool(linda_json_obj_get(root, "isSpeaking"), &speaking)) {
			*is_speaking = speaking ? 1 : 0;
		} else {
			rc = RPC_X_BAD_STUB_DATA;
		}
	}
	linda_json_free(root);
	return rc;
}
