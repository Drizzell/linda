#include "linda_ipc.h"

#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>

#include "linda_json.h"
#include "linda_utf.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define MAX_DISCOVERY_BYTES (64u * 1024u)
#define MAX_EVENT_QUEUE 4096u
#define MAX_REQUEST_QUEUE 1024u

typedef struct pending_call {
	uint64_t id;
	CONDITION_VARIABLE cv;
	bool done;
	bool ok;
	char *result_json;
	char *error_json;
	struct pending_call *next;
} pending_call_t;

typedef struct queued_msg {
	uint64_t id;
	char *method;
	char *params_json;
	struct queued_msg *next;
} queued_msg_t;

struct linda_ipc_client {
	SOCKET sock;
	HANDLE stop_event;
	WSAEVENT sock_event;
	HANDLE reader_thread;
	DWORD reader_thread_id;
	CRITICAL_SECTION state_lock;
	CONDITION_VARIABLE write_cv;
	CONDITION_VARIABLE event_cv;
	CONDITION_VARIABLE request_cv;
	CONDITION_VARIABLE close_cv;
	size_t active_ops;
	uint64_t session_id;
	uint64_t next_request_id;
	bool write_busy;
	bool disconnected;
	bool closing;
	pending_call_t *pending_head;
	queued_msg_t *event_head;
	queued_msg_t *event_tail;
	size_t event_count;
	queued_msg_t *request_head;
	queued_msg_t *request_tail;
	size_t request_count;
	linda_ipc_event_cb on_event;
	linda_ipc_request_cb on_request;
	linda_ipc_disconnect_cb on_disconnect;
	void *user_data;
};

static INIT_ONCE g_wsa_once = INIT_ONCE_STATIC_INIT;
static bool g_wsa_ok = false;

static BOOL CALLBACK init_wsa_cb(PINIT_ONCE once, PVOID param, PVOID *ctx) {
	(void)once;
	(void)param;
	(void)ctx;
	WSADATA wsa;
	g_wsa_ok = (WSAStartup(MAKEWORD(2, 2), &wsa) == 0);
	return TRUE;
}

static bool ensure_wsa(void) {
	InitOnceExecuteOnce(&g_wsa_once, init_wsa_cb, NULL, NULL);
	return g_wsa_ok;
}

static char *dup_cstr(const char *s) {
	if (!s) {
		return NULL;
	}
	size_t len = strlen(s);
	char *out = (char *)malloc(len + 1);
	if (out) {
		memcpy(out, s, len + 1);
	}
	return out;
}

static bool is_ascii_ws(char c) {
	return c == ' ' || c == '\t' || c == '\n' || c == '\r' || c == '\v' || c == '\f';
}

static size_t trim_ascii_ws(char *s) {
	if (!s) {
		return 0;
	}
	char *start = s;
	while (*start && is_ascii_ws(*start)) {
		++start;
	}
	size_t len = strlen(start);
	while (len > 0 && is_ascii_ws(start[len - 1])) {
		--len;
	}
	if (start != s && len > 0) {
		memmove(s, start, len);
	}
	s[len] = '\0';
	return len;
}

static bool get_env_utf8(const wchar_t *name, char **out_utf8) {
	*out_utf8 = NULL;
	DWORD len = GetEnvironmentVariableW(name, NULL, 0);
	if (len == 0) {
		return false;
	}
	wchar_t *wbuf = (wchar_t *)malloc((size_t)len * sizeof(wchar_t));
	if (!wbuf) {
		return false;
	}
	DWORD got = GetEnvironmentVariableW(name, wbuf, len);
	if (got == 0 || got >= len || wbuf[0] == L'\0') {
		free(wbuf);
		return false;
	}
	bool ok = linda_utf16_to_utf8(wbuf, out_utf8, NULL);
	free(wbuf);
	return ok;
}

static bool read_file_bytes(const wchar_t *wpath, char **out_buf, size_t *out_len) {
	*out_buf = NULL;
	*out_len = 0;
	HANDLE h = CreateFileW(
		wpath,
		GENERIC_READ,
		FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
		NULL,
		OPEN_EXISTING,
		FILE_ATTRIBUTE_NORMAL,
		NULL
	);
	if (h == INVALID_HANDLE_VALUE) {
		return false;
	}
	LARGE_INTEGER fsz;
	if (!GetFileSizeEx(h, &fsz) || fsz.QuadPart <= 0 || fsz.QuadPart > (LONGLONG)MAX_DISCOVERY_BYTES) {
		CloseHandle(h);
		return false;
	}
	size_t cap = (size_t)fsz.QuadPart;
	char *buf = (char *)malloc(cap + 1);
	if (!buf) {
		CloseHandle(h);
		return false;
	}
	size_t total = 0;
	while (total < cap) {
		DWORD chunk = 0;
		DWORD to_read = (DWORD)(cap - total);
		if (!ReadFile(h, buf + total, to_read, &chunk, NULL)) {
			free(buf);
			CloseHandle(h);
			return false;
		}
		if (chunk == 0) {
			break;
		}
		total += (size_t)chunk;
	}
	CloseHandle(h);
	if (total == 0) {
		free(buf);
		*out_buf = NULL;
		*out_len = 0;
		return false;
	}
	buf[total] = '\0';
	*out_buf = buf;
	*out_len = total;
	return true;
}

linda_ipc_err_t linda_ipc_discover(linda_ipc_endpoint_t *out_ep) {
	if (!out_ep) {
		return LINDA_IPC_ERR_INVALID_ARG;
	}
	memset(out_ep, 0, sizeof(*out_ep));

	char *override_path = NULL;
	char *xdg_dir = NULL;
	char *local_appdata = NULL;
	char *user_profile = NULL;
	char *program_data = NULL;
	char candidate[512];
	wchar_t wpath[1024];
	char *json_buf = NULL;
	size_t json_len = 0;
	bool loaded = false;

	if (get_env_utf8(L"LINDA_WINE_BRIDGE_INFO", &override_path)) {
		size_t tlen = trim_ascii_ws(override_path);
		if (tlen == 0) {
			free(override_path);
			override_path = NULL;
		} else {
			int n = snprintf(candidate, sizeof(candidate), "%s", override_path);
			free(override_path);
			if (n <= 0 || (size_t)n >= sizeof(candidate)) {
				return LINDA_IPC_ERR_INVALID_ARG;
			}
			if (!linda_path_posix_to_win(candidate, wpath, sizeof(wpath) / sizeof(wpath[0]))) {
				return LINDA_IPC_ERR_INVALID_ARG;
			}
			if (!read_file_bytes(wpath, &json_buf, &json_len)) {
				return LINDA_IPC_ERR_NOT_FOUND;
			}
			loaded = true;
		}
	}

	if (!loaded && (get_env_utf8(L"WINE_HOST_XDG_RUNTIME_DIR", &xdg_dir) ||
	                get_env_utf8(L"XDG_RUNTIME_DIR", &xdg_dir))) {
		int n = snprintf(candidate, sizeof(candidate), "%s/linda/wine-bridge.json", xdg_dir);
		free(xdg_dir);
		if (n > 0 && (size_t)n < sizeof(candidate) &&
		    linda_path_posix_to_win(candidate, wpath, sizeof(wpath) / sizeof(wpath[0])) &&
		    read_file_bytes(wpath, &json_buf, &json_len)) {
			loaded = true;
		}
	}
	if (!loaded && get_env_utf8(L"LOCALAPPDATA", &local_appdata)) {
		int n = snprintf(
			candidate,
			sizeof(candidate),
			"%s\\linda\\wine-bridge.json",
			local_appdata
		);
		free(local_appdata);
		if (n > 0 && (size_t)n < sizeof(candidate) &&
		    linda_path_posix_to_win(candidate, wpath, sizeof(wpath) / sizeof(wpath[0])) &&
		    read_file_bytes(wpath, &json_buf, &json_len)) {
			loaded = true;
		}
	}
	if (!loaded && get_env_utf8(L"USERPROFILE", &user_profile)) {
		int n = snprintf(
			candidate,
			sizeof(candidate),
			"%s\\linda-wine-bridge.json",
			user_profile
		);
		free(user_profile);
		if (n > 0 && (size_t)n < sizeof(candidate) &&
		    linda_path_posix_to_win(candidate, wpath, sizeof(wpath) / sizeof(wpath[0])) &&
		    read_file_bytes(wpath, &json_buf, &json_len)) {
			loaded = true;
		}
	}
	if (!loaded) {
		int n = 0;
		if (get_env_utf8(L"ProgramData", &program_data)) {
			n = snprintf(
				candidate,
				sizeof(candidate),
				"%s\\Linda\\wine-bridge.json",
				program_data
			);
			free(program_data);
		} else {
			n = snprintf(candidate, sizeof(candidate), "C:\\ProgramData\\Linda\\wine-bridge.json");
		}
		if (n > 0 && (size_t)n < sizeof(candidate) &&
		    linda_path_posix_to_win(candidate, wpath, sizeof(wpath) / sizeof(wpath[0])) &&
		    read_file_bytes(wpath, &json_buf, &json_len)) {
			loaded = true;
		}
	}

	if (!loaded) {
		return LINDA_IPC_ERR_NOT_FOUND;
	}

	linda_json_value_t *root = linda_json_parse(json_buf, json_len);
	free(json_buf);
	if (!root || root->type != LINDA_JSON_OBJECT) {
		linda_json_free(root);
		return LINDA_IPC_ERR_PROTOCOL;
	}

	uint64_t ver = 0;
	uint64_t port = 0;
	uint64_t pid = 0;
	const char *token = NULL;
	size_t token_len = 0;

	if (!linda_json_as_u64(linda_json_obj_get(root, "protocolVersion"), &ver) ||
	    ver != LINDA_IPC_PROTOCOL_VERSION ||
	    !linda_json_as_u64(linda_json_obj_get(root, "port"), &port) ||
	    port == 0 || port > 65535 ||
	    !linda_json_as_str(linda_json_obj_get(root, "token"), &token, &token_len) ||
	    token_len == 0 || token_len >= sizeof(out_ep->token)) {
		linda_json_free(root);
		return LINDA_IPC_ERR_PROTOCOL;
	}

	const linda_json_value_t *pid_v = linda_json_obj_get(root, "pid");
	if (pid_v && !linda_json_as_u64(pid_v, &pid)) {
		linda_json_free(root);
		return LINDA_IPC_ERR_PROTOCOL;
	}

	out_ep->port = (uint16_t)port;
	out_ep->protocol_version = (uint32_t)ver;
	out_ep->pid = (uint32_t)pid;
	memcpy(out_ep->token, token, token_len);
	out_ep->token[token_len] = '\0';
	snprintf(out_ep->path_utf8, sizeof(out_ep->path_utf8), "%s", candidate);

	linda_json_free(root);
	return LINDA_IPC_OK;
}

static bool send_all(SOCKET sock, const uint8_t *buf, size_t len) {
	size_t sent = 0;
	while (sent < len) {
		int chunk = (int)((len - sent) > 0x40000000u ? 0x40000000u : (len - sent));
		int rc = send(sock, (const char *)(buf + sent), chunk, 0);
		if (rc == SOCKET_ERROR) {
			if (WSAGetLastError() == WSAEINTR) {
				continue;
			}
			return false;
		}
		if (rc <= 0) {
			return false;
		}
		sent += (size_t)rc;
	}
	return true;
}

static bool recv_all(SOCKET sock, uint8_t *buf, size_t len, bool *clean_eof) {
	if (clean_eof) {
		*clean_eof = false;
	}
	size_t got = 0;
	while (got < len) {
		int chunk = (int)((len - got) > 0x40000000u ? 0x40000000u : (len - got));
		int rc = recv(sock, (char *)(buf + got), chunk, 0);
		if (rc == 0) {
			if (clean_eof && got == 0) {
				*clean_eof = true;
			}
			return false;
		}
		if (rc == SOCKET_ERROR) {
			if (WSAGetLastError() == WSAEINTR) {
				continue;
			}
			return false;
		}
		got += (size_t)rc;
	}
	return true;
}

static bool send_all_client(
	linda_ipc_client_t *client,
	SOCKET sock,
	const uint8_t *buf,
	size_t len,
	bool has_deadline,
	ULONGLONG deadline_ms,
	size_t *out_sent,
	bool *out_timed_out
) {
	size_t sent = 0;
	if (out_sent) {
		*out_sent = 0;
	}
	if (out_timed_out) {
		*out_timed_out = false;
	}
	while (sent < len) {
		if (client->stop_event && WaitForSingleObject(client->stop_event, 0) == WAIT_OBJECT_0) {
			if (out_sent) {
				*out_sent = sent;
			}
			return false;
		}
		if (has_deadline && GetTickCount64() >= deadline_ms) {
			if (out_sent) {
				*out_sent = sent;
			}
			if (out_timed_out) {
				*out_timed_out = true;
			}
			return false;
		}
		int chunk = (int)((len - sent) > 0x40000000u ? 0x40000000u : (len - sent));
		int rc = send(sock, (const char *)(buf + sent), chunk, 0);
		if (rc > 0) {
			sent += (size_t)rc;
			continue;
		}
		if (rc == 0) {
			if (out_sent) {
				*out_sent = sent;
			}
			return false;
		}
		int err = WSAGetLastError();
		if (err == WSAEINTR) {
			continue;
		}
		if (err == WSAEWOULDBLOCK) {
			long wait_us = 20000;
			if (has_deadline) {
				ULONGLONG now = GetTickCount64();
				if (now >= deadline_ms) {
					if (out_sent) {
						*out_sent = sent;
					}
					if (out_timed_out) {
						*out_timed_out = true;
					}
					return false;
				}
				ULONGLONG rem_ms = deadline_ms - now;
				if (rem_ms < 20) {
					wait_us = (long)(rem_ms * 1000u);
					if (wait_us <= 0) {
						wait_us = 1000;
					}
				}
			}
			fd_set wfds;
			FD_ZERO(&wfds);
			FD_SET(sock, &wfds);
			struct timeval tv;
			tv.tv_sec = 0;
			tv.tv_usec = wait_us;
			select(0, NULL, &wfds, NULL, &tv);
			continue;
		}
		if (out_sent) {
			*out_sent = sent;
		}
		return false;
	}
	if (out_sent) {
		*out_sent = sent;
	}
	return true;
}

static bool recv_all_client(
	linda_ipc_client_t *client,
	SOCKET sock,
	uint8_t *buf,
	size_t len,
	bool *clean_eof
) {
	if (clean_eof) {
		*clean_eof = false;
	}
	size_t got = 0;
	bool saw_close = false;
	int close_err = 0;
	HANDLE handles[2] = { client->stop_event, client->sock_event };
	while (got < len) {
		if (WaitForSingleObject(client->stop_event, 0) == WAIT_OBJECT_0) {
			return false;
		}
		int chunk = (int)((len - got) > 0x40000000u ? 0x40000000u : (len - got));
		int rc = recv(sock, (char *)(buf + got), chunk, 0);
		if (rc == 0) {
			if (clean_eof && got == 0) {
				*clean_eof = true;
			}
			return false;
		}
		if (rc > 0) {
			got += (size_t)rc;
			continue;
		}
		int err = WSAGetLastError();
		if (err == WSAEINTR) {
			continue;
		}
		if (err != WSAEWOULDBLOCK) {
			return false;
		}
		if (saw_close) {
			if (clean_eof && got == 0 && close_err == 0) {
				*clean_eof = true;
			}
			return false;
		}
		DWORD wait_rc = WaitForMultipleObjects(2, handles, FALSE, INFINITE);
		if (wait_rc != WAIT_OBJECT_0 + 1) {
			return false;
		}
		WSANETWORKEVENTS ne;
		memset(&ne, 0, sizeof(ne));
		if (WSAEnumNetworkEvents(sock, client->sock_event, &ne) == 0 && (ne.lNetworkEvents & FD_CLOSE)) {
			saw_close = true;
			close_err = ne.iErrorCode[FD_CLOSE_BIT];
		}
	}
	return true;
}

static bool wait_cv_until(CONDITION_VARIABLE *cv, CRITICAL_SECTION *cs, ULONGLONG deadline_ms, bool infinite);

static linda_ipc_err_t send_frame(
	linda_ipc_client_t *client,
	const char *json,
	size_t len,
	bool has_deadline,
	ULONGLONG deadline_ms
) {
	if (len == 0 || len > LINDA_IPC_MAX_FRAME_BYTES) {
		return LINDA_IPC_ERR_INVALID_ARG;
	}

	uint8_t hdr[4];
	uint32_t n = (uint32_t)len;
	hdr[0] = (uint8_t)(n & 0xFFu);
	hdr[1] = (uint8_t)((n >> 8) & 0xFFu);
	hdr[2] = (uint8_t)((n >> 16) & 0xFFu);
	hdr[3] = (uint8_t)((n >> 24) & 0xFFu);

	EnterCriticalSection(&client->state_lock);
	while (client->write_busy && !client->disconnected && !client->closing) {
		if (!wait_cv_until(&client->write_cv, &client->state_lock, deadline_ms, !has_deadline)) {
			if (GetLastError() == ERROR_TIMEOUT) {
				break;
			}
		}
	}
	if (client->disconnected || client->closing || client->sock == INVALID_SOCKET) {
		LeaveCriticalSection(&client->state_lock);
		return LINDA_IPC_ERR_DISCONNECTED;
	}
	if (client->write_busy) {
		LeaveCriticalSection(&client->state_lock);
		return LINDA_IPC_ERR_TIMEOUT;
	}
	client->write_busy = true;
	SOCKET sock = client->sock;
	LeaveCriticalSection(&client->state_lock);

	size_t sent_hdr = 0;
	size_t sent_body = 0;
	bool timed_out = false;
	bool ok = send_all_client(
		client, sock, hdr, 4, has_deadline, deadline_ms, &sent_hdr, &timed_out
	);
	if (ok) {
		ok = send_all_client(
			client, sock, (const uint8_t *)json, len, has_deadline, deadline_ms, &sent_body, &timed_out
		);
	}
	bool partial = (sent_hdr + sent_body) > 0 && !ok;

	EnterCriticalSection(&client->state_lock);
	if (partial) {
		client->disconnected = true;
		for (pending_call_t *cur = client->pending_head; cur; cur = cur->next) {
			WakeAllConditionVariable(&cur->cv);
		}
		WakeAllConditionVariable(&client->event_cv);
		WakeAllConditionVariable(&client->request_cv);
	}
	SOCKET dc_sock = client->sock;
	HANDLE stop_ev = client->stop_event;
	client->write_busy = false;
	WakeAllConditionVariable(&client->write_cv);
	LeaveCriticalSection(&client->state_lock);

	if (partial) {
		if (stop_ev) {
			SetEvent(stop_ev);
		}
		if (dc_sock != INVALID_SOCKET) {
			shutdown(dc_sock, SD_BOTH);
		}
	}

	if (ok) {
		return LINDA_IPC_OK;
	}
	return timed_out ? LINDA_IPC_ERR_TIMEOUT : LINDA_IPC_ERR_DISCONNECTED;
}

static linda_ipc_err_t read_frame_raw(SOCKET sock, char **out_json, size_t *out_len) {
	uint8_t hdr[4];
	bool clean_eof = false;
	if (!recv_all(sock, hdr, 4, &clean_eof)) {
		return clean_eof ? LINDA_IPC_ERR_DISCONNECTED : LINDA_IPC_ERR_IO;
	}
	uint32_t len = ((uint32_t)hdr[0]) |
		       ((uint32_t)hdr[1] << 8) |
		       ((uint32_t)hdr[2] << 16) |
		       ((uint32_t)hdr[3] << 24);
	if (len == 0 || len > LINDA_IPC_MAX_FRAME_BYTES) {
		return LINDA_IPC_ERR_PROTOCOL;
	}
	char *buf = (char *)malloc((size_t)len + 1);
	if (!buf) {
		return LINDA_IPC_ERR_NOMEM;
	}
	if (!recv_all(sock, (uint8_t *)buf, len, NULL)) {
		free(buf);
		return LINDA_IPC_ERR_DISCONNECTED;
	}
	buf[len] = '\0';
	*out_json = buf;
	*out_len = (size_t)len;
	return LINDA_IPC_OK;
}

static linda_ipc_err_t read_frame_client(
	linda_ipc_client_t *client,
	SOCKET sock,
	char **out_json,
	size_t *out_len
) {
	uint8_t hdr[4];
	bool clean_eof = false;
	if (!recv_all_client(client, sock, hdr, 4, &clean_eof)) {
		return clean_eof ? LINDA_IPC_ERR_DISCONNECTED : LINDA_IPC_ERR_IO;
	}
	uint32_t len = ((uint32_t)hdr[0]) |
		       ((uint32_t)hdr[1] << 8) |
		       ((uint32_t)hdr[2] << 16) |
		       ((uint32_t)hdr[3] << 24);
	if (len == 0 || len > LINDA_IPC_MAX_FRAME_BYTES) {
		return LINDA_IPC_ERR_PROTOCOL;
	}
	char *buf = (char *)malloc((size_t)len + 1);
	if (!buf) {
		return LINDA_IPC_ERR_NOMEM;
	}
	if (!recv_all_client(client, sock, (uint8_t *)buf, len, NULL)) {
		free(buf);
		return LINDA_IPC_ERR_DISCONNECTED;
	}
	buf[len] = '\0';
	*out_json = buf;
	*out_len = (size_t)len;
	return LINDA_IPC_OK;
}

static void get_default_exe_name(char *out_buf, size_t cap) {
	wchar_t wpath[MAX_PATH];
	DWORD n = GetModuleFileNameW(NULL, wpath, MAX_PATH);
	if (n == 0 || n >= MAX_PATH) {
		snprintf(out_buf, cap, "unknown.exe");
		return;
	}
	const wchar_t *base = wpath;
	for (const wchar_t *p = wpath; *p; ++p) {
		if (*p == L'\\' || *p == L'/') {
			base = p + 1;
		}
	}
	char *utf8 = NULL;
	if (linda_utf16_to_utf8(base, &utf8, NULL) && utf8[0]) {
		snprintf(out_buf, cap, "%s", utf8);
		free(utf8);
	} else {
		free(utf8);
		snprintf(out_buf, cap, "unknown.exe");
	}
}

static void get_default_prefix_id(char *out_buf, size_t cap) {
	char *env = NULL;
	if (get_env_utf8(L"WINEPREFIX", &env)) {
		snprintf(out_buf, cap, "%s", env);
		free(env);
		return;
	}
	if (get_env_utf8(L"SystemRoot", &env)) {
		snprintf(out_buf, cap, "%s", env);
		free(env);
		return;
	}
	snprintf(out_buf, cap, "default");
}

static void enqueue_msg(
	queued_msg_t **head,
	queued_msg_t **tail,
	size_t *count,
	size_t max_count,
	uint64_t id,
	const char *method,
	const char *params_json
) {
	queued_msg_t *node = (queued_msg_t *)calloc(1, sizeof(queued_msg_t));
	if (!node) {
		return;
	}
	node->id = id;
	node->method = dup_cstr(method);
	node->params_json = dup_cstr(params_json ? params_json : "{}");
	if (!node->method || !node->params_json) {
		free(node->method);
		free(node->params_json);
		free(node);
		return;
	}
	if (*count >= max_count && *head) {
		queued_msg_t *drop = *head;
		*head = drop->next;
		if (!*head) {
			*tail = NULL;
		}
		(*count)--;
		free(drop->method);
		free(drop->params_json);
		free(drop);
	}
	if (*tail) {
		(*tail)->next = node;
	} else {
		*head = node;
	}
	*tail = node;
	(*count)++;
}

static void handle_response_frame(linda_ipc_client_t *client, const linda_json_value_t *root) {
	uint64_t id = 0;
	bool ok = false;
	if (!linda_json_as_u64(linda_json_obj_get(root, "id"), &id) ||
	    id == 0 ||
	    !linda_json_as_bool(linda_json_obj_get(root, "ok"), &ok)) {
		return;
	}
	const linda_json_value_t *res_v = linda_json_obj_get(root, "result");
	const linda_json_value_t *err_v = linda_json_obj_get(root, "error");
	char *res_raw = ok ? linda_json_dup_raw(res_v) : NULL;
	char *err_raw = !ok ? linda_json_dup_raw(err_v) : NULL;

	EnterCriticalSection(&client->state_lock);
	pending_call_t *cur = client->pending_head;
	while (cur) {
		if (cur->id == id) {
			cur->done = true;
			cur->ok = ok;
			cur->result_json = res_raw;
			cur->error_json = err_raw;
			res_raw = NULL;
			err_raw = NULL;
			WakeAllConditionVariable(&cur->cv);
			break;
		}
		cur = cur->next;
	}
	LeaveCriticalSection(&client->state_lock);
	free(res_raw);
	free(err_raw);
}

static void handle_event_frame(linda_ipc_client_t *client, const linda_json_value_t *root) {
	const char *method = NULL;
	size_t mlen = 0;
	if (!linda_json_as_str(linda_json_obj_get(root, "method"), &method, &mlen) ||
	    mlen == 0 ||
	    strlen(method) != mlen) {
		return;
	}
	const linda_json_value_t *params_v = linda_json_obj_get(root, "params");
	char *params_raw = params_v ? linda_json_dup_raw(params_v) : dup_cstr("{}");
	if (!params_raw) {
		return;
	}

	if (client->on_event) {
		client->on_event(client->user_data, method, params_raw);
		free(params_raw);
		return;
	}

	EnterCriticalSection(&client->state_lock);
	enqueue_msg(
		&client->event_head,
		&client->event_tail,
		&client->event_count,
		MAX_EVENT_QUEUE,
		0,
		method,
		params_raw
	);
	WakeConditionVariable(&client->event_cv);
	LeaveCriticalSection(&client->state_lock);
	free(params_raw);
}

static void handle_request_frame(linda_ipc_client_t *client, const linda_json_value_t *root) {
	uint64_t id = 0;
	const char *method = NULL;
	size_t mlen = 0;
	if (!linda_json_as_u64(linda_json_obj_get(root, "id"), &id) ||
	    id == 0 ||
	    !linda_json_as_str(linda_json_obj_get(root, "method"), &method, &mlen) ||
	    mlen == 0 ||
	    strlen(method) != mlen) {
		return;
	}
	const linda_json_value_t *params_v = linda_json_obj_get(root, "params");
	char *params_raw = params_v ? linda_json_dup_raw(params_v) : dup_cstr("{}");
	if (!params_raw) {
		return;
	}

	if (client->on_request) {
		char *result_json = NULL;
		int32_t err_code = 500;
		char *err_msg = NULL;
		bool ok = client->on_request(
			client->user_data,
			id,
			method,
			params_raw,
			&result_json,
			&err_code,
			&err_msg
		);
		free(params_raw);
		linda_ipc_send_response(
			client,
			id,
			ok,
			result_json ? result_json : "null",
			err_code,
			err_msg ? err_msg : "Request failed"
		);
		free(result_json);
		free(err_msg);
		return;
	}

	EnterCriticalSection(&client->state_lock);
	enqueue_msg(
		&client->request_head,
		&client->request_tail,
		&client->request_count,
		MAX_REQUEST_QUEUE,
		id,
		method,
		params_raw
	);
	WakeConditionVariable(&client->request_cv);
	LeaveCriticalSection(&client->state_lock);
	free(params_raw);
}

static DWORD WINAPI reader_thread_proc(LPVOID param) {
	linda_ipc_client_t *client = (linda_ipc_client_t *)param;
	EnterCriticalSection(&client->state_lock);
	SOCKET sock = client->sock;
	LeaveCriticalSection(&client->state_lock);

	while (sock != INVALID_SOCKET) {
		EnterCriticalSection(&client->state_lock);
		bool stopping = client->closing;
		LeaveCriticalSection(&client->state_lock);
		if (stopping) {
			break;
		}
		char *frame_json = NULL;
		size_t frame_len = 0;
		linda_ipc_err_t err = read_frame_client(client, sock, &frame_json, &frame_len);
		if (err != LINDA_IPC_OK) {
			break;
		}
		linda_json_value_t *root = linda_json_parse(frame_json, frame_len);
		if (!root || root->type != LINDA_JSON_OBJECT) {
			linda_json_free(root);
			free(frame_json);
			break;
		}
		const char *type_str = NULL;
		size_t type_len = 0;
		if (!linda_json_as_str(linda_json_obj_get(root, "type"), &type_str, &type_len)) {
			linda_json_free(root);
			free(frame_json);
			break;
		}
		if (type_len == strlen("response") && strcmp(type_str, "response") == 0) {
			handle_response_frame(client, root);
		} else if (type_len == strlen("event") && strcmp(type_str, "event") == 0) {
			handle_event_frame(client, root);
		} else if (type_len == strlen("request") && strcmp(type_str, "request") == 0) {
			handle_request_frame(client, root);
		}
		linda_json_free(root);
		free(frame_json);
	}

	bool notify_disconnect = false;
	EnterCriticalSection(&client->state_lock);
	if (!client->disconnected) {
		client->disconnected = true;
	}
	notify_disconnect = !client->closing && (client->on_disconnect != NULL);
	for (pending_call_t *cur = client->pending_head; cur; cur = cur->next) {
		WakeAllConditionVariable(&cur->cv);
	}
	WakeAllConditionVariable(&client->event_cv);
	WakeAllConditionVariable(&client->request_cv);
	WakeAllConditionVariable(&client->write_cv);
	LeaveCriticalSection(&client->state_lock);

	if (notify_disconnect) {
		client->on_disconnect(client->user_data);
	}
	return 0;
}

linda_ipc_err_t linda_ipc_connect(
	const linda_ipc_endpoint_t *ep,
	const linda_ipc_config_t *cfg,
	linda_ipc_client_t **out_client
) {
	if (!ep || !out_client || ep->port == 0 || !ep->token[0]) {
		return LINDA_IPC_ERR_INVALID_ARG;
	}
	*out_client = NULL;
	if (!ensure_wsa()) {
		return LINDA_IPC_ERR_IO;
	}

	SOCKET sock = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
	if (sock == INVALID_SOCKET) {
		return LINDA_IPC_ERR_IO;
	}

	BOOL nodelay = TRUE;
	setsockopt(sock, IPPROTO_TCP, TCP_NODELAY, (const char *)&nodelay, sizeof(nodelay));

	DWORD timeout_ms = (cfg && cfg->connect_timeout_ms > 0)
				   ? cfg->connect_timeout_ms
				   : LINDA_IPC_DEFAULT_TIMEOUT_MS;
	setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, (const char *)&timeout_ms, sizeof(timeout_ms));
	setsockopt(sock, SOL_SOCKET, SO_SNDTIMEO, (const char *)&timeout_ms, sizeof(timeout_ms));

	struct sockaddr_in addr;
	memset(&addr, 0, sizeof(addr));
	addr.sin_family = AF_INET;
	addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
	addr.sin_port = htons(ep->port);

	if (connect(sock, (const struct sockaddr *)&addr, sizeof(addr)) == SOCKET_ERROR) {
		closesocket(sock);
		return LINDA_IPC_ERR_IO;
	}

	char exe_buf[260];
	char prefix_buf[512];
	char desk_buf[256];
	if (cfg && cfg->exe_name && cfg->exe_name[0]) {
		snprintf(exe_buf, sizeof(exe_buf), "%s", cfg->exe_name);
	} else {
		get_default_exe_name(exe_buf, sizeof(exe_buf));
	}
	if (cfg && cfg->prefix_id && cfg->prefix_id[0]) {
		snprintf(prefix_buf, sizeof(prefix_buf), "%s", cfg->prefix_id);
	} else {
		get_default_prefix_id(prefix_buf, sizeof(prefix_buf));
	}
	if (!linda_desktop_namespace(desk_buf, sizeof(desk_buf))) {
		snprintf(desk_buf, sizeof(desk_buf), "0.Default");
	}

#ifdef _WIN64
	const char *arch = "x64";
#else
	const char *arch = "x86";
#endif
	uint64_t wine_pid = (uint64_t)GetCurrentProcessId();

	linda_json_buf_t jb;
	linda_json_buf_init(&jb);
	linda_json_buf_append_cstr(&jb, "{\"type\":\"hello\",\"id\":1,\"protocolVersion\":");
	linda_json_buf_append_u64(&jb, LINDA_IPC_PROTOCOL_VERSION);
	linda_json_buf_append_cstr(&jb, ",\"token\":");
	linda_json_buf_append_str(&jb, ep->token);
	linda_json_buf_append_cstr(&jb, ",\"prefixId\":");
	linda_json_buf_append_str(&jb, prefix_buf);
	linda_json_buf_append_cstr(&jb, ",\"arch\":");
	linda_json_buf_append_str(&jb, arch);
	linda_json_buf_append_cstr(&jb, ",\"winePid\":");
	linda_json_buf_append_u64(&jb, wine_pid);
	linda_json_buf_append_cstr(&jb, ",\"exeName\":");
	linda_json_buf_append_str(&jb, exe_buf);
	linda_json_buf_append_cstr(&jb, ",\"desktopNamespace\":");
	linda_json_buf_append_str(&jb, desk_buf);
	linda_json_buf_append_cstr(&jb, "}");

	if (jb.error || jb.len == 0 || jb.len > LINDA_IPC_MAX_FRAME_BYTES) {
		linda_json_buf_free(&jb);
		closesocket(sock);
		return LINDA_IPC_ERR_NOMEM;
	}

	uint8_t hdr[4];
	uint32_t flen = (uint32_t)jb.len;
	hdr[0] = (uint8_t)(flen & 0xFFu);
	hdr[1] = (uint8_t)((flen >> 8) & 0xFFu);
	hdr[2] = (uint8_t)((flen >> 16) & 0xFFu);
	hdr[3] = (uint8_t)((flen >> 24) & 0xFFu);

	bool sent_hello = send_all(sock, hdr, 4) && send_all(sock, (const uint8_t *)jb.data, jb.len);
	linda_json_buf_free(&jb);
	if (!sent_hello) {
		closesocket(sock);
		return LINDA_IPC_ERR_IO;
	}

	char *resp_json = NULL;
	size_t resp_len = 0;
	linda_ipc_err_t rerr = read_frame_raw(sock, &resp_json, &resp_len);
	if (rerr != LINDA_IPC_OK) {
		closesocket(sock);
		return LINDA_IPC_ERR_AUTH_FAILED;
	}

	linda_json_value_t *resp = linda_json_parse(resp_json, resp_len);
	free(resp_json);
	if (!resp || resp->type != LINDA_JSON_OBJECT) {
		linda_json_free(resp);
		closesocket(sock);
		return LINDA_IPC_ERR_PROTOCOL;
	}

	const char *rtype = NULL;
	size_t rtype_len = 0;
	uint64_t rid = 0;
	bool rok = false;
	if (!linda_json_as_str(linda_json_obj_get(resp, "type"), &rtype, &rtype_len) ||
	    rtype_len != strlen("response") ||
	    strcmp(rtype, "response") != 0 ||
	    !linda_json_as_u64(linda_json_obj_get(resp, "id"), &rid) ||
	    rid != 1 ||
	    !linda_json_as_bool(linda_json_obj_get(resp, "ok"), &rok)) {
		linda_json_free(resp);
		closesocket(sock);
		return LINDA_IPC_ERR_PROTOCOL;
	}
	if (!rok) {
		linda_json_free(resp);
		closesocket(sock);
		return LINDA_IPC_ERR_AUTH_FAILED;
	}

	uint64_t session_id = 0;
	const linda_json_value_t *res_obj = linda_json_obj_get(resp, "result");
	if (res_obj) {
		linda_json_as_u64(linda_json_obj_get(res_obj, "sessionId"), &session_id);
	}
	linda_json_free(resp);

	DWORD zero_timeout = 0;
	setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, (const char *)&zero_timeout, sizeof(zero_timeout));
	setsockopt(sock, SOL_SOCKET, SO_SNDTIMEO, (const char *)&zero_timeout, sizeof(zero_timeout));

	linda_ipc_client_t *client = (linda_ipc_client_t *)calloc(1, sizeof(linda_ipc_client_t));
	if (!client) {
		closesocket(sock);
		return LINDA_IPC_ERR_NOMEM;
	}
	client->sock = sock;
	client->stop_event = CreateEventW(NULL, TRUE, FALSE, NULL);
	client->sock_event = WSACreateEvent();
	u_long nonblock = 1;
	if (!client->stop_event ||
	    client->sock_event == WSA_INVALID_EVENT ||
	    ioctlsocket(sock, FIONBIO, &nonblock) != 0 ||
	    WSAEventSelect(sock, client->sock_event, FD_READ | FD_CLOSE) != 0) {
		if (client->sock_event != WSA_INVALID_EVENT && client->sock_event != NULL) {
			WSACloseEvent(client->sock_event);
		}
		if (client->stop_event) {
			CloseHandle(client->stop_event);
		}
		closesocket(sock);
		free(client);
		return LINDA_IPC_ERR_IO;
	}
	client->session_id = session_id;
	client->next_request_id = 2;
	if (cfg) {
		client->on_event = cfg->on_event;
		client->on_request = cfg->on_request;
		client->on_disconnect = cfg->on_disconnect;
		client->user_data = cfg->user_data;
	}
	InitializeCriticalSection(&client->state_lock);
	InitializeConditionVariable(&client->write_cv);
	InitializeConditionVariable(&client->event_cv);
	InitializeConditionVariable(&client->request_cv);
	InitializeConditionVariable(&client->close_cv);

	client->reader_thread = CreateThread(NULL, 0, reader_thread_proc, client, 0, &client->reader_thread_id);
	if (!client->reader_thread) {
		DeleteCriticalSection(&client->state_lock);
		WSAEventSelect(sock, NULL, 0);
		WSACloseEvent(client->sock_event);
		CloseHandle(client->stop_event);
		closesocket(sock);
		free(client);
		return LINDA_IPC_ERR_IO;
	}

	*out_client = client;
	return LINDA_IPC_OK;
}

uint64_t linda_ipc_session_id(const linda_ipc_client_t *client) {
	return client ? client->session_id : 0;
}

bool linda_ipc_is_connected(linda_ipc_client_t *client) {
	if (!client) {
		return false;
	}
	EnterCriticalSection(&client->state_lock);
	bool connected = !client->disconnected && !client->closing;
	LeaveCriticalSection(&client->state_lock);
	return connected;
}

static bool wait_cv_until(CONDITION_VARIABLE *cv, CRITICAL_SECTION *cs, ULONGLONG deadline_ms, bool infinite) {
	if (infinite) {
		return SleepConditionVariableCS(cv, cs, INFINITE) != 0;
	}
	ULONGLONG now = GetTickCount64();
	if (now >= deadline_ms) {
		SetLastError(ERROR_TIMEOUT);
		return false;
	}
	ULONGLONG diff = deadline_ms - now;
	DWORD rem = (diff >= (ULONGLONG)INFINITE) ? (INFINITE - 1u) : (DWORD)diff;
	return SleepConditionVariableCS(cv, cs, rem) != 0;
}

static void finish_client_op_locked(linda_ipc_client_t *client) {
	client->active_ops--;
	if (client->closing && client->active_ops == 0) {
		WakeAllConditionVariable(&client->close_cv);
	}
}

linda_ipc_err_t linda_ipc_call(
	linda_ipc_client_t *client,
	const char *method,
	const char *params_json,
	uint32_t timeout_ms,
	char **out_result_json,
	char **out_error_json
) {
	if (out_result_json) *out_result_json = NULL;
	if (out_error_json) *out_error_json = NULL;
	if (!client || !method || !method[0]) {
		return LINDA_IPC_ERR_INVALID_ARG;
	}

	pending_call_t *slot = (pending_call_t *)calloc(1, sizeof(pending_call_t));
	if (!slot) {
		return LINDA_IPC_ERR_NOMEM;
	}
	InitializeConditionVariable(&slot->cv);

	EnterCriticalSection(&client->state_lock);
	if (client->disconnected || client->closing) {
		LeaveCriticalSection(&client->state_lock);
		free(slot);
		return LINDA_IPC_ERR_DISCONNECTED;
	}
	client->active_ops++;
	slot->id = client->next_request_id++;
	slot->next = client->pending_head;
	client->pending_head = slot;
	LeaveCriticalSection(&client->state_lock);

	linda_json_buf_t jb;
	linda_json_buf_init(&jb);
	linda_json_buf_append_cstr(&jb, "{\"type\":\"request\",\"id\":");
	linda_json_buf_append_u64(&jb, slot->id);
	linda_json_buf_append_cstr(&jb, ",\"method\":");
	linda_json_buf_append_str(&jb, method);
	linda_json_buf_append_cstr(&jb, ",\"params\":");
	linda_json_buf_append_cstr(&jb, (params_json && params_json[0]) ? params_json : "{}");
	linda_json_buf_append_cstr(&jb, "}");

	bool infinite = (timeout_ms == 0);
	ULONGLONG deadline = infinite ? 0 : (GetTickCount64() + (ULONGLONG)timeout_ms);

	linda_ipc_err_t send_err;
	if (jb.error) {
		send_err = LINDA_IPC_ERR_NOMEM;
	} else if (jb.len == 0 || jb.len > LINDA_IPC_MAX_FRAME_BYTES) {
		send_err = LINDA_IPC_ERR_INVALID_ARG;
	} else {
		send_err = send_frame(client, jb.data, jb.len, !infinite, deadline);
	}
	linda_json_buf_free(&jb);

	if (send_err != LINDA_IPC_OK) {
		EnterCriticalSection(&client->state_lock);
		pending_call_t **pp = &client->pending_head;
		while (*pp) {
			if (*pp == slot) {
				*pp = slot->next;
				break;
			}
			pp = &(*pp)->next;
		}
		finish_client_op_locked(client);
		LeaveCriticalSection(&client->state_lock);
		free(slot->result_json);
		free(slot->error_json);
		free(slot);
		return send_err;
	}

	EnterCriticalSection(&client->state_lock);
	while (!slot->done && !client->disconnected && !client->closing) {
		if (!wait_cv_until(&slot->cv, &client->state_lock, deadline, infinite)) {
			if (GetLastError() == ERROR_TIMEOUT) {
				break;
			}
		}
	}

	pending_call_t **pp = &client->pending_head;
	while (*pp) {
		if (*pp == slot) {
			*pp = slot->next;
			break;
		}
		pp = &(*pp)->next;
	}
	bool was_disconnected = client->disconnected || client->closing;
	finish_client_op_locked(client);
	LeaveCriticalSection(&client->state_lock);

	linda_ipc_err_t rc;
	if (slot->done) {
		if (slot->ok) {
			rc = LINDA_IPC_OK;
			if (out_result_json) {
				*out_result_json = slot->result_json;
				slot->result_json = NULL;
			}
		} else {
			rc = LINDA_IPC_ERR_REMOTE;
			if (out_error_json) {
				*out_error_json = slot->error_json;
				slot->error_json = NULL;
			}
		}
	} else if (was_disconnected) {
		rc = LINDA_IPC_ERR_DISCONNECTED;
	} else {
		rc = LINDA_IPC_ERR_TIMEOUT;
	}

	free(slot->result_json);
	free(slot->error_json);
	free(slot);
	return rc;
}

linda_ipc_err_t linda_ipc_send_event(
	linda_ipc_client_t *client,
	const char *method,
	const char *params_json
) {
	if (!client || !method || !method[0]) {
		return LINDA_IPC_ERR_INVALID_ARG;
	}
	linda_json_buf_t jb;
	linda_json_buf_init(&jb);
	linda_json_buf_append_cstr(&jb, "{\"type\":\"event\",\"method\":");
	linda_json_buf_append_str(&jb, method);
	linda_json_buf_append_cstr(&jb, ",\"params\":");
	linda_json_buf_append_cstr(&jb, (params_json && params_json[0]) ? params_json : "{}");
	linda_json_buf_append_cstr(&jb, "}");

	if (jb.error) {
		linda_json_buf_free(&jb);
		return LINDA_IPC_ERR_NOMEM;
	}
	if (jb.len == 0 || jb.len > LINDA_IPC_MAX_FRAME_BYTES) {
		linda_json_buf_free(&jb);
		return LINDA_IPC_ERR_INVALID_ARG;
	}
	EnterCriticalSection(&client->state_lock);
	if (client->disconnected || client->closing) {
		LeaveCriticalSection(&client->state_lock);
		linda_json_buf_free(&jb);
		return LINDA_IPC_ERR_DISCONNECTED;
	}
	client->active_ops++;
	LeaveCriticalSection(&client->state_lock);

	linda_ipc_err_t send_err = send_frame(client, jb.data, jb.len, false, 0);

	EnterCriticalSection(&client->state_lock);
	finish_client_op_locked(client);
	LeaveCriticalSection(&client->state_lock);
	linda_json_buf_free(&jb);
	return send_err;
}

linda_ipc_err_t linda_ipc_send_response(
	linda_ipc_client_t *client,
	uint64_t id,
	bool ok,
	const char *result_json,
	int32_t error_code,
	const char *error_message
) {
	if (!client || id == 0) {
		return LINDA_IPC_ERR_INVALID_ARG;
	}
	linda_json_buf_t jb;
	linda_json_buf_init(&jb);
	linda_json_buf_append_cstr(&jb, "{\"type\":\"response\",\"id\":");
	linda_json_buf_append_u64(&jb, id);
	linda_json_buf_append_cstr(&jb, ",\"ok\":");
	linda_json_buf_append_bool(&jb, ok);
	if (ok) {
		linda_json_buf_append_cstr(&jb, ",\"result\":");
		linda_json_buf_append_cstr(&jb, (result_json && result_json[0]) ? result_json : "null");
	} else {
		linda_json_buf_append_cstr(&jb, ",\"error\":{\"code\":");
		linda_json_buf_append_i64(&jb, error_code);
		linda_json_buf_append_cstr(&jb, ",\"message\":");
		linda_json_buf_append_str(&jb, error_message ? error_message : "Error");
		linda_json_buf_append_cstr(&jb, "}");
	}
	linda_json_buf_append_cstr(&jb, "}");

	if (jb.error) {
		linda_json_buf_free(&jb);
		return LINDA_IPC_ERR_NOMEM;
	}
	if (jb.len == 0 || jb.len > LINDA_IPC_MAX_FRAME_BYTES) {
		linda_json_buf_free(&jb);
		return LINDA_IPC_ERR_INVALID_ARG;
	}
	EnterCriticalSection(&client->state_lock);
	if (client->disconnected || client->closing) {
		LeaveCriticalSection(&client->state_lock);
		linda_json_buf_free(&jb);
		return LINDA_IPC_ERR_DISCONNECTED;
	}
	client->active_ops++;
	LeaveCriticalSection(&client->state_lock);

	linda_ipc_err_t send_err = send_frame(client, jb.data, jb.len, false, 0);

	EnterCriticalSection(&client->state_lock);
	finish_client_op_locked(client);
	LeaveCriticalSection(&client->state_lock);
	linda_json_buf_free(&jb);
	return send_err;
}

linda_ipc_err_t linda_ipc_pull_event(
	linda_ipc_client_t *client,
	uint32_t timeout_ms,
	char **out_method,
	char **out_params_json
) {
	if (out_method) *out_method = NULL;
	if (out_params_json) *out_params_json = NULL;
	if (!client || !out_method || !out_params_json) {
		return LINDA_IPC_ERR_INVALID_ARG;
	}
	bool infinite = (timeout_ms == 0);
	ULONGLONG deadline = infinite ? 0 : (GetTickCount64() + (ULONGLONG)timeout_ms);

	EnterCriticalSection(&client->state_lock);
	if (client->closing) {
		LeaveCriticalSection(&client->state_lock);
		return LINDA_IPC_ERR_DISCONNECTED;
	}
	client->active_ops++;
	while (!client->event_head && !client->disconnected && !client->closing) {
		if (!wait_cv_until(&client->event_cv, &client->state_lock, deadline, infinite)) {
			if (GetLastError() == ERROR_TIMEOUT) {
				break;
			}
		}
	}
	queued_msg_t *node = client->closing ? NULL : client->event_head;
	if (node) {
		client->event_head = node->next;
		if (!client->event_head) {
			client->event_tail = NULL;
		}
		client->event_count--;
	}
	bool disc = client->disconnected || client->closing;
	finish_client_op_locked(client);
	LeaveCriticalSection(&client->state_lock);

	if (node) {
		*out_method = node->method;
		*out_params_json = node->params_json;
		free(node);
		return LINDA_IPC_OK;
	}
	return disc ? LINDA_IPC_ERR_DISCONNECTED : LINDA_IPC_ERR_TIMEOUT;
}

linda_ipc_err_t linda_ipc_pull_request(
	linda_ipc_client_t *client,
	uint32_t timeout_ms,
	uint64_t *out_id,
	char **out_method,
	char **out_params_json
) {
	if (out_id) *out_id = 0;
	if (out_method) *out_method = NULL;
	if (out_params_json) *out_params_json = NULL;
	if (!client || !out_id || !out_method || !out_params_json) {
		return LINDA_IPC_ERR_INVALID_ARG;
	}
	bool infinite = (timeout_ms == 0);
	ULONGLONG deadline = infinite ? 0 : (GetTickCount64() + (ULONGLONG)timeout_ms);

	EnterCriticalSection(&client->state_lock);
	if (client->closing) {
		LeaveCriticalSection(&client->state_lock);
		return LINDA_IPC_ERR_DISCONNECTED;
	}
	client->active_ops++;
	while (!client->request_head && !client->disconnected && !client->closing) {
		if (!wait_cv_until(&client->request_cv, &client->state_lock, deadline, infinite)) {
			if (GetLastError() == ERROR_TIMEOUT) {
				break;
			}
		}
	}
	queued_msg_t *node = client->closing ? NULL : client->request_head;
	if (node) {
		client->request_head = node->next;
		if (!client->request_head) {
			client->request_tail = NULL;
		}
		client->request_count--;
	}
	bool disc = client->disconnected || client->closing;
	finish_client_op_locked(client);
	LeaveCriticalSection(&client->state_lock);

	if (node) {
		*out_id = node->id;
		*out_method = node->method;
		*out_params_json = node->params_json;
		free(node);
		return LINDA_IPC_OK;
	}
	return disc ? LINDA_IPC_ERR_DISCONNECTED : LINDA_IPC_ERR_TIMEOUT;
}

static void free_msg_list(queued_msg_t *head) {
	while (head) {
		queued_msg_t *next = head->next;
		free(head->method);
		free(head->params_json);
		free(head);
		head = next;
	}
}

void linda_ipc_close(linda_ipc_client_t *client) {
	if (!client) {
		return;
	}
	EnterCriticalSection(&client->state_lock);
	client->closing = true;
	client->disconnected = true;
	SOCKET sock = client->sock;
	for (pending_call_t *cur = client->pending_head; cur; cur = cur->next) {
		WakeAllConditionVariable(&cur->cv);
	}
	WakeAllConditionVariable(&client->event_cv);
	WakeAllConditionVariable(&client->request_cv);
	WakeAllConditionVariable(&client->write_cv);
	LeaveCriticalSection(&client->state_lock);

	/* Signal stop_event and shut down the socket without holding state_lock.
	 * On Wine 11.0, blocking Winsock send()/recv() may not wake from shutdown(SD_BOTH) alone,
	 * so non-blocking I/O + stop_event guarantees both send_all_client() (holding write_busy
	 * and active_ops > 0) and reader_thread_proc unwind promptly. Defer closesocket() until
	 * reader_thread exits and active_ops == 0 so the socket handle cannot be reused in flight. */
	if (client->stop_event) {
		SetEvent(client->stop_event);
	}
	if (sock != INVALID_SOCKET) {
		shutdown(sock, SD_BOTH);
	}

	if (client->reader_thread) {
		if (GetCurrentThreadId() != client->reader_thread_id) {
			WaitForSingleObject(client->reader_thread, INFINITE);
		}
		CloseHandle(client->reader_thread);
		client->reader_thread = NULL;
	}

	EnterCriticalSection(&client->state_lock);
	while (client->active_ops > 0) {
		SleepConditionVariableCS(&client->close_cv, &client->state_lock, INFINITE);
	}
	sock = client->sock;
	client->sock = INVALID_SOCKET;
	LeaveCriticalSection(&client->state_lock);

	if (sock != INVALID_SOCKET) {
		WSAEventSelect(sock, NULL, 0);
		closesocket(sock);
	}
	if (client->sock_event != WSA_INVALID_EVENT && client->sock_event != NULL) {
		WSACloseEvent(client->sock_event);
		client->sock_event = NULL;
	}
	if (client->stop_event) {
		CloseHandle(client->stop_event);
		client->stop_event = NULL;
	}

	free_msg_list(client->event_head);
	free_msg_list(client->request_head);
	DeleteCriticalSection(&client->state_lock);
	free(client);
}

void linda_ipc_free(void *ptr) {
	free(ptr);
}
