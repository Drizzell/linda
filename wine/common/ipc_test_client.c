#include "linda_ipc.h"
#include "linda_json.h"
#include "linda_utf.h"

#include <windows.h>

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static uint64_t fnv1a_64(const uint8_t *data, size_t len) {
	uint64_t h = 14695981039346656037ULL;
	for (size_t i = 0; i < len; ++i) {
		h ^= (uint64_t)data[i];
		h *= 1099511628211ULL;
	}
	return h;
}

static char *utf8_arg(const wchar_t *w) {
	char *out = NULL;
	if (!linda_utf16_to_utf8(w, &out, NULL)) {
		return NULL;
	}
	return out;
}

static int cmd_hello(void) {
	linda_ipc_endpoint_t ep;
	linda_ipc_err_t err = linda_ipc_discover(&ep);
	if (err != LINDA_IPC_OK) {
		fprintf(stderr, "discover failed: %d\n", (int)err);
		return 3;
	}
	linda_ipc_config_t cfg;
	memset(&cfg, 0, sizeof(cfg));
	linda_ipc_client_t *client = NULL;
	err = linda_ipc_connect(&ep, &cfg, &client);
	if (err == LINDA_IPC_ERR_AUTH_FAILED) {
		fprintf(stderr, "auth failed\n");
		return 2;
	}
	if (err != LINDA_IPC_OK) {
		fprintf(stderr, "connect failed: %d\n", (int)err);
		return 3;
	}
	char desk[256];
	linda_desktop_namespace(desk, sizeof(desk));
#ifdef _WIN64
	const char *arch = "x64";
#else
	const char *arch = "x86";
#endif
	linda_json_buf_t jb;
	linda_json_buf_init(&jb);
	linda_json_buf_append_cstr(&jb, "{\"ok\":true,\"sessionId\":");
	linda_json_buf_append_u64(&jb, linda_ipc_session_id(client));
	linda_json_buf_append_cstr(&jb, ",\"arch\":");
	linda_json_buf_append_str(&jb, arch);
	linda_json_buf_append_cstr(&jb, ",\"winePid\":");
	linda_json_buf_append_u64(&jb, (uint64_t)GetCurrentProcessId());
	linda_json_buf_append_cstr(&jb, ",\"desktopNamespace\":");
	linda_json_buf_append_str(&jb, desk);
	linda_json_buf_append_cstr(&jb, "}\n");
	fwrite(jb.data, 1, jb.len, stdout);
	fflush(stdout);
	linda_json_buf_free(&jb);
	linda_ipc_close(client);
	return 0;
}

static int cmd_rpc_echo(const char *payload) {
	linda_ipc_endpoint_t ep;
	if (linda_ipc_discover(&ep) != LINDA_IPC_OK) {
		return 3;
	}
	linda_ipc_config_t cfg;
	memset(&cfg, 0, sizeof(cfg));
	linda_ipc_client_t *client = NULL;
	if (linda_ipc_connect(&ep, &cfg, &client) != LINDA_IPC_OK) {
		return 2;
	}

	linda_json_buf_t params;
	linda_json_buf_init(&params);
	linda_json_buf_append_cstr(&params, "{\"text\":");
	linda_json_buf_append_str(&params, payload);
	linda_json_buf_append_cstr(&params, "}");

	char *res_json = NULL;
	char *err_json = NULL;
	linda_ipc_err_t rc = linda_ipc_call(client, "test.echo", params.data, 5000, &res_json, &err_json);
	linda_json_buf_free(&params);

	if (rc != LINDA_IPC_OK) {
		fprintf(stderr, "rpc failed: %d %s\n", (int)rc, err_json ? err_json : "");
		linda_ipc_free(err_json);
		linda_ipc_close(client);
		return 4;
	}
	printf("%s\n", res_json);
	fflush(stdout);
	linda_ipc_free(res_json);
	linda_ipc_close(client);
	return 0;
}

static int cmd_rpc_echo_size(size_t size_bytes) {
	char *big = (char *)malloc(size_bytes + 1);
	if (!big) {
		return 1;
	}
	for (size_t i = 0; i < size_bytes; ++i) {
		big[i] = (char)('A' + (i % 26));
	}
	big[size_bytes] = '\0';

	linda_ipc_endpoint_t ep;
	if (linda_ipc_discover(&ep) != LINDA_IPC_OK) {
		free(big);
		return 3;
	}
	linda_ipc_config_t cfg;
	memset(&cfg, 0, sizeof(cfg));
	linda_ipc_client_t *client = NULL;
	if (linda_ipc_connect(&ep, &cfg, &client) != LINDA_IPC_OK) {
		free(big);
		return 2;
	}

	linda_json_buf_t params;
	linda_json_buf_init(&params);
	linda_json_buf_append_cstr(&params, "{\"text\":");
	linda_json_buf_append_str(&params, big);
	linda_json_buf_append_cstr(&params, "}");

	char *res_json = NULL;
	char *err_json = NULL;
	linda_ipc_err_t rc = linda_ipc_call(client, "test.echo", params.data, 10000, &res_json, &err_json);
	linda_json_buf_free(&params);

	int exit_code = 0;
	if (rc != LINDA_IPC_OK || !res_json) {
		fprintf(stderr, "rpc failed: %d\n", (int)rc);
		exit_code = 4;
	} else {
		linda_json_value_t *parsed = linda_json_parse(res_json, strlen(res_json));
		const char *echo_str = NULL;
		size_t echo_len = 0;
		if (!parsed ||
		    !linda_json_as_str(linda_json_obj_get(parsed, "text"), &echo_str, &echo_len) ||
		    echo_len != size_bytes ||
		    memcmp(echo_str, big, size_bytes) != 0) {
			fprintf(stderr, "echo mismatch len=%zu\n", echo_len);
			exit_code = 5;
		} else {
			printf("{\"ok\":true,\"bytes\":%zu}\n", echo_len);
			fflush(stdout);
		}
		linda_json_free(parsed);
	}

	linda_ipc_free(res_json);
	linda_ipc_free(err_json);
	linda_ipc_close(client);
	free(big);
	return exit_code;
}

typedef struct {
	HANDLE stop_event;
	CRITICAL_SECTION events_lock;
	linda_json_buf_t events_json;
	bool first_event;
} bidir_state_t;

static char *dup_str_alloc(const char *s) {
	size_t n = strlen(s);
	char *p = (char *)malloc(n + 1);
	if (p) {
		memcpy(p, s, n + 1);
	}
	return p;
}

static bool bidir_on_request(
	void *user_data,
	uint64_t id,
	const char *method,
	const char *params_json,
	char **out_result_json,
	int32_t *out_error_code,
	char **out_error_message
) {
	(void)id;
	bidir_state_t *st = (bidir_state_t *)user_data;

	if (strcmp(method, "test.ping") == 0) {
		*out_result_json = dup_str_alloc("{\"pong\":true}");
		return true;
	}
	if (strcmp(method, "test.reverse") == 0) {
		linda_json_value_t *p = linda_json_parse(params_json, strlen(params_json));
		const char *text = NULL;
		size_t len = 0;
		if (!p || !linda_json_as_str(linda_json_obj_get(p, "text"), &text, &len)) {
			linda_json_free(p);
			*out_error_code = 422;
			*out_error_message = dup_str_alloc("Missing text");
			return false;
		}
		char *rev = (char *)malloc(len + 1);
		if (!rev) {
			linda_json_free(p);
			*out_error_code = 500;
			*out_error_message = dup_str_alloc("OOM");
			return false;
		}
		for (size_t i = 0; i < len; ++i) {
			rev[i] = text[len - 1 - i];
		}
		rev[len] = '\0';
		linda_json_free(p);

		linda_json_buf_t jb;
		linda_json_buf_init(&jb);
		linda_json_buf_append_cstr(&jb, "{\"text\":");
		linda_json_buf_append_str(&jb, rev);
		linda_json_buf_append_cstr(&jb, "}");
		free(rev);
		*out_result_json = jb.data;
		return true;
	}
	if (strcmp(method, "test.fail") == 0) {
		*out_error_code = 499;
		*out_error_message = dup_str_alloc("Intentional failure");
		return false;
	}
	if (strcmp(method, "test.shutdown") == 0) {
		*out_result_json = dup_str_alloc("{\"bye\":true}");
		SetEvent(st->stop_event);
		return true;
	}
	*out_error_code = 404;
	*out_error_message = dup_str_alloc("Unknown method");
	return false;
}

static void bidir_on_event(void *user_data, const char *method, const char *params_json) {
	bidir_state_t *st = (bidir_state_t *)user_data;
	EnterCriticalSection(&st->events_lock);
	if (!st->first_event) {
		linda_json_buf_append_cstr(&st->events_json, ",");
	}
	st->first_event = false;
	linda_json_buf_append_cstr(&st->events_json, "{\"method\":");
	linda_json_buf_append_str(&st->events_json, method);
	linda_json_buf_append_cstr(&st->events_json, ",\"params\":");
	linda_json_buf_append_cstr(&st->events_json, params_json ? params_json : "{}");
	linda_json_buf_append_cstr(&st->events_json, "}");
	LeaveCriticalSection(&st->events_lock);
}

static void bidir_on_disconnect(void *user_data) {
	bidir_state_t *st = (bidir_state_t *)user_data;
	SetEvent(st->stop_event);
}

static int cmd_bidir_serve(void) {
	linda_ipc_endpoint_t ep;
	if (linda_ipc_discover(&ep) != LINDA_IPC_OK) {
		return 3;
	}
	bidir_state_t st;
	st.stop_event = CreateEventW(NULL, TRUE, FALSE, NULL);
	InitializeCriticalSection(&st.events_lock);
	linda_json_buf_init(&st.events_json);
	linda_json_buf_append_cstr(&st.events_json, "[");
	st.first_event = true;

	linda_ipc_config_t cfg;
	memset(&cfg, 0, sizeof(cfg));
	cfg.on_request = bidir_on_request;
	cfg.on_event = bidir_on_event;
	cfg.on_disconnect = bidir_on_disconnect;
	cfg.user_data = &st;

	linda_ipc_client_t *client = NULL;
	if (linda_ipc_connect(&ep, &cfg, &client) != LINDA_IPC_OK) {
		CloseHandle(st.stop_event);
		DeleteCriticalSection(&st.events_lock);
		linda_json_buf_free(&st.events_json);
		return 2;
	}

	linda_ipc_send_event(client, "test.ready", "{}");
	WaitForSingleObject(st.stop_event, 15000);
	Sleep(50);

	EnterCriticalSection(&st.events_lock);
	linda_json_buf_append_cstr(&st.events_json, "]");
	printf("{\"ok\":true,\"events\":%s}\n", st.events_json.data);
	fflush(stdout);
	LeaveCriticalSection(&st.events_lock);

	linda_ipc_close(client);
	CloseHandle(st.stop_event);
	DeleteCriticalSection(&st.events_lock);
	linda_json_buf_free(&st.events_json);
	return 0;
}

static int cmd_event_burst(unsigned long count) {
	linda_ipc_endpoint_t ep;
	if (linda_ipc_discover(&ep) != LINDA_IPC_OK) {
		return 3;
	}
	linda_ipc_config_t cfg;
	memset(&cfg, 0, sizeof(cfg));
	linda_ipc_client_t *client = NULL;
	if (linda_ipc_connect(&ep, &cfg, &client) != LINDA_IPC_OK) {
		return 2;
	}

	for (unsigned long i = 0; i < count; ++i) {
		char params[64];
		snprintf(params, sizeof(params), "{\"seq\":%lu}", i);
		if (linda_ipc_send_event(client, "test.tick", params) != LINDA_IPC_OK) {
			linda_ipc_close(client);
			return 4;
		}
	}

	char *res_json = NULL;
	char *err_json = NULL;
	linda_ipc_err_t rc = linda_ipc_call(client, "test.burstDone", "{\"count\":0}", 5000, &res_json, &err_json);
	linda_ipc_free(err_json);
	if (rc != LINDA_IPC_OK) {
		linda_ipc_free(res_json);
		linda_ipc_close(client);
		return 5;
	}
	printf("%s\n", res_json);
	fflush(stdout);
	linda_ipc_free(res_json);
	linda_ipc_close(client);
	return 0;
}

static int cmd_shm_xfer(const char *shm_path, size_t total_size) {
	linda_ipc_endpoint_t ep;
	if (linda_ipc_discover(&ep) != LINDA_IPC_OK) {
		return 3;
	}
	linda_ipc_config_t cfg;
	memset(&cfg, 0, sizeof(cfg));
	linda_ipc_client_t *client = NULL;
	if (linda_ipc_connect(&ep, &cfg, &client) != LINDA_IPC_OK) {
		return 2;
	}

	linda_shm_t shm;
	linda_ipc_err_t serr = linda_shm_open(shm_path, total_size, true, &shm);
	if (serr != LINDA_IPC_OK) {
		fprintf(stderr, "shm open failed: %d\n", (int)serr);
		linda_ipc_close(client);
		return 4;
	}

	size_t half = total_size / 2;
	const uint8_t *in_bytes = (const uint8_t *)shm.view;
	uint64_t in_hash = fnv1a_64(in_bytes, half);

	uint8_t *out_bytes = (uint8_t *)shm.view + half;
	for (size_t i = 0; i < half; ++i) {
		out_bytes[i] = (uint8_t)((i * 31u + 7u) & 0xFFu);
	}
	if (linda_shm_flush(&shm, half, half) != LINDA_IPC_OK) {
		linda_shm_close(&shm);
		linda_ipc_close(client);
		return 5;
	}
	uint64_t out_hash = fnv1a_64(out_bytes, half);
	linda_shm_close(&shm);

	char params[256];
	snprintf(
		params,
		sizeof(params),
		"{\"inHash\":\"%016llx\",\"outHash\":\"%016llx\",\"halfSize\":%zu}",
		(unsigned long long)in_hash,
		(unsigned long long)out_hash,
		half
	);
	char *res_json = NULL;
	char *err_json = NULL;
	linda_ipc_err_t rc = linda_ipc_call(client, "test.shmDone", params, 5000, &res_json, &err_json);
	linda_ipc_free(err_json);
	if (rc != LINDA_IPC_OK) {
		linda_ipc_free(res_json);
		linda_ipc_close(client);
		return 6;
	}
	printf("%s\n", res_json);
	fflush(stdout);
	linda_ipc_free(res_json);
	linda_ipc_close(client);
	return 0;
}

static int cmd_wait_disconnect(void) {
	linda_ipc_endpoint_t ep;
	if (linda_ipc_discover(&ep) != LINDA_IPC_OK) {
		return 3;
	}
	linda_ipc_config_t cfg;
	memset(&cfg, 0, sizeof(cfg));
	linda_ipc_client_t *client = NULL;
	if (linda_ipc_connect(&ep, &cfg, &client) != LINDA_IPC_OK) {
		return 2;
	}
	char *res_json = NULL;
	char *err_json = NULL;
	linda_ipc_err_t rc = linda_ipc_call(client, "test.block", "{}", 10000, &res_json, &err_json);
	linda_ipc_free(res_json);
	linda_ipc_free(err_json);
	linda_ipc_close(client);
	if (rc == LINDA_IPC_ERR_DISCONNECTED) {
		printf("{\"disconnected\":true}\n");
		fflush(stdout);
		return 0;
	}
	fprintf(stderr, "expected disconnect, got %d\n", (int)rc);
	return 4;
}

typedef struct {
	linda_ipc_client_t *client;
	HANDLE started_ev;
	linda_ipc_err_t rc;
} concurrent_op_ctx_t;

static DWORD WINAPI concurrent_call_proc(LPVOID param) {
	concurrent_op_ctx_t *ctx = (concurrent_op_ctx_t *)param;
	SetEvent(ctx->started_ev);
	char *res_json = NULL;
	char *err_json = NULL;
	ctx->rc = linda_ipc_call(ctx->client, "test.block", "{}", 10000, &res_json, &err_json);
	linda_ipc_free(res_json);
	linda_ipc_free(err_json);
	return 0;
}

static DWORD WINAPI concurrent_pull_proc(LPVOID param) {
	concurrent_op_ctx_t *ctx = (concurrent_op_ctx_t *)param;
	SetEvent(ctx->started_ev);
	char *method = NULL;
	char *params = NULL;
	ctx->rc = linda_ipc_pull_event(ctx->client, 10000, &method, &params);
	linda_ipc_free(method);
	linda_ipc_free(params);
	return 0;
}

static int cmd_concurrent_close(unsigned long rounds) {
	linda_ipc_endpoint_t ep;
	if (linda_ipc_discover(&ep) != LINDA_IPC_OK) {
		return 3;
	}
	for (unsigned long i = 0; i < rounds; ++i) {
		linda_ipc_config_t cfg;
		memset(&cfg, 0, sizeof(cfg));
		linda_ipc_client_t *client = NULL;
		if (linda_ipc_connect(&ep, &cfg, &client) != LINDA_IPC_OK) {
			return 2;
		}
		concurrent_op_ctx_t call_ctx;
		call_ctx.client = client;
		call_ctx.started_ev = CreateEventW(NULL, TRUE, FALSE, NULL);
		call_ctx.rc = LINDA_IPC_OK;

		concurrent_op_ctx_t pull_ctx;
		pull_ctx.client = client;
		pull_ctx.started_ev = CreateEventW(NULL, TRUE, FALSE, NULL);
		pull_ctx.rc = LINDA_IPC_OK;

		if (!call_ctx.started_ev || !pull_ctx.started_ev) {
			if (call_ctx.started_ev) CloseHandle(call_ctx.started_ev);
			if (pull_ctx.started_ev) CloseHandle(pull_ctx.started_ev);
			linda_ipc_close(client);
			return 1;
		}

		HANDLE threads[2];
		threads[0] = CreateThread(NULL, 0, concurrent_call_proc, &call_ctx, 0, NULL);
		threads[1] = CreateThread(NULL, 0, concurrent_pull_proc, &pull_ctx, 0, NULL);
		if (!threads[0] || !threads[1]) {
			if (threads[0]) {
				linda_ipc_close(client);
				WaitForSingleObject(threads[0], 5000);
				CloseHandle(threads[0]);
			} else {
				linda_ipc_close(client);
			}
			if (threads[1]) {
				WaitForSingleObject(threads[1], 5000);
				CloseHandle(threads[1]);
			}
			CloseHandle(call_ctx.started_ev);
			CloseHandle(pull_ctx.started_ev);
			return 1;
		}

		WaitForSingleObject(call_ctx.started_ev, 5000);
		WaitForSingleObject(pull_ctx.started_ev, 5000);
		Sleep(80);

		linda_ipc_close(client);

		DWORD wait_rc = WaitForMultipleObjects(2, threads, TRUE, 5000);
		CloseHandle(threads[0]);
		CloseHandle(threads[1]);
		CloseHandle(call_ctx.started_ev);
		CloseHandle(pull_ctx.started_ev);

		if (wait_rc != WAIT_OBJECT_0) {
			fprintf(stderr, "round %lu worker wait failed: %lu\n", i, (unsigned long)wait_rc);
			return 4;
		}
		if (call_ctx.rc != LINDA_IPC_ERR_DISCONNECTED || pull_ctx.rc != LINDA_IPC_ERR_DISCONNECTED) {
			fprintf(
				stderr,
				"round %lu unexpected rc: call=%d pull=%d\n",
				i,
				(int)call_ctx.rc,
				(int)pull_ctx.rc
			);
			return 5;
		}
	}
	printf("{\"ok\":true,\"rounds\":%lu}\n", rounds);
	fflush(stdout);
	return 0;
}

typedef struct {
	linda_ipc_client_t *client;
	const char *payload;
	volatile LONG attempts;
	volatile LONG sent_ok;
	linda_ipc_err_t last_rc;
	HANDLE done_ev;
} stalled_sender_ctx_t;

static DWORD WINAPI stalled_sender_proc(LPVOID param) {
	stalled_sender_ctx_t *ctx = (stalled_sender_ctx_t *)param;
	for (;;) {
		InterlockedIncrement(&ctx->attempts);
		linda_ipc_err_t rc = linda_ipc_send_event(ctx->client, "test.flood", ctx->payload);
		if (rc != LINDA_IPC_OK) {
			ctx->last_rc = rc;
			break;
		}
		InterlockedIncrement(&ctx->sent_ok);
	}
	SetEvent(ctx->done_ev);
	return 0;
}

typedef struct {
	linda_ipc_client_t *client;
	ULONGLONG elapsed_ms;
} stalled_closer_ctx_t;

static DWORD WINAPI stalled_closer_proc(LPVOID param) {
	stalled_closer_ctx_t *ctx = (stalled_closer_ctx_t *)param;
	ULONGLONG t0 = GetTickCount64();
	linda_ipc_close(ctx->client);
	ctx->elapsed_ms = GetTickCount64() - t0;
	return 0;
}

static int cmd_stalled_close(void) {
	linda_ipc_endpoint_t ep;
	if (linda_ipc_discover(&ep) != LINDA_IPC_OK) {
		return 3;
	}
	linda_ipc_config_t cfg;
	memset(&cfg, 0, sizeof(cfg));
	linda_ipc_client_t *client = NULL;
	if (linda_ipc_connect(&ep, &cfg, &client) != LINDA_IPC_OK) {
		return 2;
	}

	const size_t pad_len = 65536;
	char *payload = (char *)malloc(pad_len + 16);
	if (!payload) {
		linda_ipc_close(client);
		return 1;
	}
	memcpy(payload, "{\"pad\":\"", 8);
	memset(payload + 8, 'A', pad_len);
	memcpy(payload + 8 + pad_len, "\"}", 3);

	stalled_sender_ctx_t sender_ctx;
	memset(&sender_ctx, 0, sizeof(sender_ctx));
	sender_ctx.client = client;
	sender_ctx.payload = payload;
	sender_ctx.last_rc = LINDA_IPC_OK;
	sender_ctx.done_ev = CreateEventW(NULL, TRUE, FALSE, NULL);
	if (!sender_ctx.done_ev) {
		free(payload);
		linda_ipc_close(client);
		return 1;
	}

	HANDLE sender_thread = CreateThread(NULL, 0, stalled_sender_proc, &sender_ctx, 0, NULL);
	if (!sender_thread) {
		CloseHandle(sender_ctx.done_ev);
		free(payload);
		linda_ipc_close(client);
		return 1;
	}

	LONG prev_attempts = 0;
	ULONGLONG stall_start = 0;
	ULONGLONG wait_start = GetTickCount64();
	bool stalled = false;
	while (GetTickCount64() - wait_start < 10000ULL) {
		if (WaitForSingleObject(sender_ctx.done_ev, 50) == WAIT_OBJECT_0) {
			break;
		}
		LONG cur = InterlockedCompareExchange(&sender_ctx.attempts, 0, 0);
		if (cur > 0 && cur == prev_attempts) {
			if (stall_start == 0) {
				stall_start = GetTickCount64();
			} else if (GetTickCount64() - stall_start >= 250ULL) {
				stalled = true;
				break;
			}
		} else {
			prev_attempts = cur;
			stall_start = 0;
		}
	}

	if (!stalled) {
		fprintf(stderr, "sender did not stall on full send buffer (attempts=%ld)\n", (long)prev_attempts);
		linda_ipc_close(client);
		WaitForSingleObject(sender_thread, 2000);
		CloseHandle(sender_thread);
		CloseHandle(sender_ctx.done_ev);
		free(payload);
		return 4;
	}

	stalled_closer_ctx_t closer_ctx;
	closer_ctx.client = client;
	closer_ctx.elapsed_ms = 0;
	HANDLE closer_thread = CreateThread(NULL, 0, stalled_closer_proc, &closer_ctx, 0, NULL);
	if (!closer_thread) {
		linda_ipc_close(client);
		WaitForSingleObject(sender_thread, 2000);
		CloseHandle(sender_thread);
		CloseHandle(sender_ctx.done_ev);
		free(payload);
		return 1;
	}

	if (WaitForSingleObject(closer_thread, 2000) != WAIT_OBJECT_0) {
		fprintf(stderr, "linda_ipc_close deadlocked (>2000ms)\n");
		printf("{\"ok\":false,\"deadlock\":true,\"sent\":%ld}\n", (long)sender_ctx.sent_ok);
		fflush(stdout);
		ExitProcess(6);
	}
	CloseHandle(closer_thread);

	if (WaitForSingleObject(sender_thread, 2000) != WAIT_OBJECT_0) {
		fprintf(stderr, "sender thread did not exit after close\n");
		ExitProcess(7);
	}
	CloseHandle(sender_thread);
	CloseHandle(sender_ctx.done_ev);
	free(payload);

	if (sender_ctx.last_rc != LINDA_IPC_ERR_DISCONNECTED) {
		fprintf(stderr, "expected LINDA_IPC_ERR_DISCONNECTED, got %d\n", (int)sender_ctx.last_rc);
		return 8;
	}

	printf(
		"{\"ok\":true,\"sent\":%ld,\"closeMs\":%llu}\n",
		(long)sender_ctx.sent_ok,
		(unsigned long long)closer_ctx.elapsed_ms
	);
	fflush(stdout);
	return 0;
}

int wmain(int argc, wchar_t **argv);

int wmain(int argc, wchar_t **argv) {
	if (argc < 2) {
		fprintf(stderr, "usage: ipc_test_client <cmd> [...]\n");
		return 1;
	}
	char *cmd = utf8_arg(argv[1]);
	if (!cmd) {
		return 1;
	}
	int rc = 1;
	if (strcmp(cmd, "hello") == 0) {
		rc = cmd_hello();
	} else if (strcmp(cmd, "rpc-echo") == 0 && argc >= 3) {
		char *arg = utf8_arg(argv[2]);
		rc = arg ? cmd_rpc_echo(arg) : 1;
		free(arg);
	} else if (strcmp(cmd, "rpc-echo-size") == 0 && argc >= 3) {
		char *arg = utf8_arg(argv[2]);
		size_t sz = arg ? (size_t)strtoull(arg, NULL, 10) : 0;
		free(arg);
		rc = sz > 0 ? cmd_rpc_echo_size(sz) : 1;
	} else if (strcmp(cmd, "bidir-serve") == 0) {
		rc = cmd_bidir_serve();
	} else if (strcmp(cmd, "event-burst") == 0 && argc >= 3) {
		char *arg = utf8_arg(argv[2]);
		unsigned long cnt = arg ? strtoul(arg, NULL, 10) : 0;
		free(arg);
		rc = cmd_event_burst(cnt);
	} else if (strcmp(cmd, "shm-xfer") == 0 && argc >= 4) {
		char *path = utf8_arg(argv[2]);
		char *sz_s = utf8_arg(argv[3]);
		size_t sz = sz_s ? (size_t)strtoull(sz_s, NULL, 10) : 0;
		rc = (path && sz > 0) ? cmd_shm_xfer(path, sz) : 1;
		free(path);
		free(sz_s);
	} else if (strcmp(cmd, "wait-disconnect") == 0) {
		rc = cmd_wait_disconnect();
	} else if (strcmp(cmd, "concurrent-close") == 0) {
		unsigned long rounds = 3;
		if (argc >= 3) {
			char *arg = utf8_arg(argv[2]);
			if (arg) {
				rounds = strtoul(arg, NULL, 10);
				free(arg);
			}
		}
		rc = rounds > 0 ? cmd_concurrent_close(rounds) : 1;
	} else if (strcmp(cmd, "stalled-close") == 0) {
		rc = cmd_stalled_close();
	}
	free(cmd);
	return rc;
}
