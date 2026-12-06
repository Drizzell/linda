#include "bridge.h"
#include "browse.h"
#include "linda_wine_sys.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

linda_ipc_client_t *g_ipc_client = NULL;
uint64_t g_session_id = 0;
uint64_t g_self_linux_pid = 0;
DWORD g_self_win_pid = 0;
DWORD g_helper32_win_pid = 0;
HWND g_sink_hwnd = NULL;
HWND g_helper32_hwnd = NULL;
HMODULE g_hook64_mod = NULL;
HOOKPROC g_hook64_proc = NULL;

static DWORD g_sta_thread_id = 0;
static HANDLE g_helper32_proc = NULL;
static HWND g_vbuf_sink_hwnd = NULL;
static DWORD g_vbuf_thread_id = 0;
static HANDLE g_vbuf_thread = NULL;
static HANDLE g_vbuf_ready_event = NULL;
static HANDLE g_rpc_pull_thread = NULL;
static volatile LONG g_rpc_stop = 0;
static volatile LONG64 g_vbuf_update_gen = 0;
static HANDLE g_sys_exit_event = NULL;

#define MAX_PROC_CACHE 256u
#define MAX_HOOK_TIDS 256u
#define MAX_UIA_SLOTS 32u

/* Processes and hooked threads are recorded with a SYNCHRONIZE handle to them. While it is open Wine gives
 * no other process or thread the same id, and once it is signaled the record describes something that has
 * ended and is dropped, rather than taken for whatever is given the id next. */
typedef struct {
	bridge_proc_info_t info;
	HANDLE proc;
} proc_cache_entry_t;

/* Read and filled from the STA thread and the vbuf thread, which builds snapshots of its own */
static proc_cache_entry_t g_proc_cache[MAX_PROC_CACHE];
static size_t g_proc_cache_len = 0;
static SRWLOCK g_proc_cache_lock = SRWLOCK_INIT;

typedef struct {
	DWORD tid;
	HHOOK hhook;
	HANDLE thread;
} hook64_slot_t;

typedef struct {
	DWORD tid;
	HANDLE thread;
} hook32_slot_t;

static hook64_slot_t g_hook64_slots[MAX_HOOK_TIDS];
static hook32_slot_t g_hook32_slots[MAX_HOOK_TIDS];

typedef struct {
	uint32_t seq;
	bool received;
	LRESULT lres;
} uia_reply_slot_t;

typedef struct {
	uint32_t seq;
	bool received;
	linda_hook_uia_value_reply_t reply;
} uia_value_reply_slot_t;

static uia_reply_slot_t g_uia_replies[MAX_UIA_SLOTS];
static uia_value_reply_slot_t g_uia_value_replies[MAX_UIA_SLOTS];
static uint32_t g_uia_seq = 1;
static UINT g_msg_get_uia = 0;

typedef struct {
	volatile LONG ref_count;
	uint64_t id;
	char *method;
	char *params_json;
	bool ok;
	char *result_json;
	int32_t err_code;
	char *err_msg;
} pending_rpc_t;

static void pending_rpc_release(pending_rpc_t *rpc) {
	if (!rpc) {
		return;
	}
	if (InterlockedDecrement(&rpc->ref_count) == 0) {
		free(rpc->method);
		free(rpc->params_json);
		free(rpc->result_json);
		free(rpc->err_msg);
		free(rpc);
	}
}

void bridge_fmt_hex64(char *out, size_t cap, uint64_t v) {
	if (!out || cap == 0) {
		return;
	}
	static const char hex[] = "0123456789abcdef";
	char tmp[17];
	int pos = 16;
	tmp[16] = '\0';
	do {
		tmp[--pos] = hex[v & 0xFu];
		v >>= 4;
	} while (v != 0 && pos > 0);
	snprintf(out, cap, "%s", &tmp[pos]);
}

void bridge_fmt_i64(char *out, size_t cap, int64_t v) {
	if (!out || cap == 0) {
		return;
	}
	char tmp[24];
	int pos = 23;
	tmp[23] = '\0';
	bool neg = (v < 0);
	uint64_t uv = neg ? (uint64_t)(-(v + 1)) + 1ULL : (uint64_t)v;
	do {
		tmp[--pos] = (char)('0' + (uv % 10ULL));
		uv /= 10ULL;
	} while (uv != 0 && pos > 0);
	if (neg && pos > 0) {
		tmp[--pos] = '-';
	}
	snprintf(out, cap, "%s", &tmp[pos]);
}

bool bridge_parse_hex64(const char *s, uint64_t *out) {
	if (!s || !s[0] || !out) {
		return false;
	}
	char *endp = NULL;
	unsigned long long v = strtoull(s, &endp, 16);
	if (endp == s) {
		return false;
	}
	*out = (uint64_t)v;
	return true;
}

void bridge_mask_wstr(wchar_t *s) {
	if (!s) {
		return;
	}
	for (size_t i = 0; s[i] != L'\0'; ++i) {
		s[i] = L'*';
	}
}

bool bridge_is_hwnd_password(HWND hwnd) {
	if (!hwnd || !IsWindow(hwnd)) {
		return false;
	}
	LONG_PTR style = GetWindowLongPtrW(hwnd, GWL_STYLE);
	if (style & ES_PASSWORD) {
		return true;
	}
	wchar_t raw_cls[64];
	raw_cls[0] = L'\0';
	GetClassNameW(hwnd, raw_cls, 64);
	char cls[BRIDGE_CLASS_MAX];
	bridge_normalize_class_name(raw_cls, cls, sizeof(cls));
	if (_stricmp(cls, "Edit") == 0 || _stricmp(cls, "RICHEDIT50W") == 0 ||
		_stricmp(cls, "RichEdit20W") == 0 || _stricmp(cls, "RichEdit20A") == 0 ||
		_stricmp(cls, "RichEdit") == 0) {
		DWORD_PTR pw_char = 0;
		if (SendMessageTimeoutW(hwnd, EM_GETPASSWORDCHAR, 0, 0, SMTO_ABORTIFHUNG, 150, &pw_char) &&
			pw_char != 0) {
			return true;
		}
	}
	return false;
}

void bridge_normalize_class_name(const wchar_t *raw_cls, char *out_utf8, size_t cap) {
	if (!out_utf8 || cap == 0) {
		return;
	}
	out_utf8[0] = '\0';
	if (!raw_cls || !raw_cls[0]) {
		return;
	}
	char *utf = NULL;
	if (!linda_utf16_to_utf8(raw_cls, &utf, NULL) || !utf) {
		return;
	}
	const char *res = utf;
	/* Normalize WindowsForms10.<CLASS>.app.0... and ATL:<CLASS> */
	if (strncmp(utf, "WindowsForms", 12) == 0) {
		const char *dot1 = strchr(utf, '.');
		if (dot1) {
			const char *dot2 = strstr(dot1 + 1, ".app.");
			if (dot2 && dot2 > dot1 + 1) {
				size_t n = (size_t)(dot2 - (dot1 + 1));
				if (n >= cap) n = cap - 1;
				memcpy(out_utf8, dot1 + 1, n);
				out_utf8[n] = '\0';
				free(utf);
				return;
			}
		}
	} else if (strncmp(utf, "ATL:", 4) == 0 && utf[4] != '\0') {
		res = utf + 4;
	}
	snprintf(out_utf8, cap, "%s", res);
	free(utf);
}

static uint64_t read_self_linux_pid(void) {
	wchar_t wpath[MAX_PATH];
	if (!linda_path_posix_to_win("/proc/self/stat", wpath, MAX_PATH)) {
		return 0;
	}
	HANDLE hf = CreateFileW(wpath, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
	if (hf == INVALID_HANDLE_VALUE) {
		return 0;
	}
	char buf[64];
	DWORD nr = 0;
	BOOL ok = ReadFile(hf, buf, sizeof(buf) - 1, &nr, NULL);
	CloseHandle(hf);
	if (!ok || nr == 0) {
		return 0;
	}
	buf[nr] = '\0';
	unsigned long long pid = strtoull(buf, NULL, 10);
	return (uint64_t)pid;
}

typedef BOOL(WINAPI *pfn_QueryFullProcessImageNameW)(HANDLE, DWORD, LPWSTR, PDWORD);

static bool handle_signaled(HANDLE h) {
	return h && WaitForSingleObject(h, 0) == WAIT_OBJECT_0;
}

static void proc_cache_remove_locked(size_t i) {
	if (g_proc_cache[i].proc) {
		CloseHandle(g_proc_cache[i].proc);
	}
	memmove(&g_proc_cache[i], &g_proc_cache[i + 1], (g_proc_cache_len - i - 1) * sizeof(g_proc_cache[0]));
	g_proc_cache_len--;
}

bool bridge_get_proc_info(uint32_t win_pid, bridge_proc_info_t *out_info) {
	if (!win_pid || !out_info) {
		return false;
	}
	AcquireSRWLockExclusive(&g_proc_cache_lock);
	for (size_t i = 0; i < g_proc_cache_len; ++i) {
		if (g_proc_cache[i].info.win_pid == win_pid) {
			if (!handle_signaled(g_proc_cache[i].proc)) {
				*out_info = g_proc_cache[i].info;
				ReleaseSRWLockExclusive(&g_proc_cache_lock);
				return true;
			}
			proc_cache_remove_locked(i);
			break;
		}
	}
	ReleaseSRWLockExclusive(&g_proc_cache_lock);
	bridge_proc_info_t info;
	memset(&info, 0, sizeof(info));
	info.win_pid = win_pid;
	info.linux_pid = (win_pid == g_self_win_pid) ? g_self_linux_pid : 0;
	snprintf(info.arch, sizeof(info.arch), "%s", "x64");
	snprintf(info.exe_name, sizeof(info.exe_name), "%s", "wine.exe");

	HANDLE hproc = OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, FALSE, win_pid);
	if (!hproc) {
		hproc = OpenProcess(SYNCHRONIZE | PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, FALSE, win_pid);
	}
	if (hproc) {
		BOOL wow64 = FALSE;
		if (IsWow64Process(hproc, &wow64) && wow64) {
			info.is_wow64 = true;
			snprintf(info.arch, sizeof(info.arch), "%s", "x86");
		}
		HMODULE k32 = GetModuleHandleW(L"kernel32.dll");
		pfn_QueryFullProcessImageNameW qfp = NULL;
		if (k32) {
			FARPROC p = GetProcAddress(k32, "QueryFullProcessImageNameW");
			memcpy(&qfp, &p, sizeof(qfp));
		}
		wchar_t img[MAX_PATH];
		DWORD sz = MAX_PATH;
		if (qfp && qfp(hproc, 0, img, &sz)) {
			const wchar_t *base = wcsrchr(img, L'\\');
			base = base ? base + 1 : img;
			char *utf = NULL;
			if (linda_utf16_to_utf8(base, &utf, NULL) && utf && utf[0]) {
				snprintf(info.exe_name, sizeof(info.exe_name), "%s", utf);
			}
			free(utf);
		}
	}
	if (!hproc) {
		/* Not cached: without a handle nothing would tell when the pid is given to another process */
		*out_info = info;
		return true;
	}
	AcquireSRWLockExclusive(&g_proc_cache_lock);
	for (size_t i = 0; i < g_proc_cache_len; ++i) {
		if (g_proc_cache[i].info.win_pid == win_pid) {
			proc_cache_remove_locked(i);
			break;
		}
	}
	if (g_proc_cache_len == MAX_PROC_CACHE) {
		size_t victim = 0;
		for (size_t i = 0; i < g_proc_cache_len; ++i) {
			if (handle_signaled(g_proc_cache[i].proc)) {
				victim = i;
				break;
			}
		}
		proc_cache_remove_locked(victim);
	}
	g_proc_cache[g_proc_cache_len].info = info;
	g_proc_cache[g_proc_cache_len].proc = hproc;
	g_proc_cache_len++;
	ReleaseSRWLockExclusive(&g_proc_cache_lock);
	*out_info = info;
	return true;
}

void bridge_snapshot_init(bridge_snapshot_t *snap, HWND hwnd, const char *id) {
	memset(snap, 0, sizeof(*snap));
	snprintf(snap->id, sizeof(snap->id), "%s", id ? id : "");
	snap->session_id = g_session_id;
	snprintf(snap->api, sizeof(snap->api), "%s", "win32");
	snprintf(snap->role, sizeof(snap->role), "%s", "UNKNOWN");
	snprintf(snap->arch, sizeof(snap->arch), "%s", "x64");
	snap->hwnd = (uint64_t)(uintptr_t)hwnd;
	snap->snapshot_gen = obj_cache_next_gen();

	if (hwnd && IsWindow(hwnd)) {
		DWORD pid = 0;
		DWORD tid = GetWindowThreadProcessId(hwnd, &pid);
		snap->win_pid = (uint32_t)pid;
		snap->thread_id = (uint32_t)tid;
		snap->control_id = (int32_t)GetDlgCtrlID(hwnd);
		snap->window_style = (uint32_t)GetWindowLongPtrW(hwnd, GWL_STYLE);
		snap->window_ex_style = (uint32_t)GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
		wchar_t raw_cls[128];
		raw_cls[0] = L'\0';
		GetClassNameW(hwnd, raw_cls, 128);
		bridge_normalize_class_name(raw_cls, snap->window_class_name, sizeof(snap->window_class_name));
		bridge_proc_info_t pinfo;
		if (bridge_get_proc_info(pid, &pinfo)) {
			snap->linux_pid = pinfo.linux_pid;
			snprintf(snap->exe_name, sizeof(snap->exe_name), "%s", pinfo.exe_name);
			snprintf(snap->arch, sizeof(snap->arch), "%s", pinfo.arch);
		}
		HWND par = GetAncestor(hwnd, GA_PARENT);
		snap->is_top_level = (!par || par == GetDesktopWindow());
	}
}

void bridge_snapshot_add_state(bridge_snapshot_t *snap, const char *state_name) {
	if (!snap || !state_name || snap->state_count >= BRIDGE_MAX_STATES) {
		return;
	}
	for (size_t i = 0; i < snap->state_count; ++i) {
		if (strcmp(snap->states[i], state_name) == 0) {
			return;
		}
	}
	snap->states[snap->state_count++] = state_name;
}

bool bridge_snapshot_has_state(const bridge_snapshot_t *snap, const char *state_name) {
	if (!snap || !state_name) {
		return false;
	}
	for (size_t i = 0; i < snap->state_count; ++i) {
		if (strcmp(snap->states[i], state_name) == 0) {
			return true;
		}
	}
	return false;
}

void bridge_snapshot_add_action(bridge_snapshot_t *snap, const char *action_name) {
	if (!snap || !action_name || snap->action_count >= BRIDGE_MAX_ACTIONS) {
		return;
	}
	for (size_t i = 0; i < snap->action_count; ++i) {
		if (strcmp(snap->actions[i], action_name) == 0) {
			return;
		}
	}
	snap->actions[snap->action_count++] = action_name;
}

void bridge_json_append_wstr(linda_json_buf_t *jb, const wchar_t *ws) {
	if (!ws) {
		linda_json_buf_append_cstr(jb, "null");
		return;
	}
	char *utf = NULL;
	if (linda_utf16_to_utf8(ws, &utf, NULL) && utf) {
		linda_json_buf_append_str(jb, utf);
		free(utf);
		return;
	}
	free(utf);
	/* Fallback: sanitize invalid surrogates with U+FFFD */
	int needed = WideCharToMultiByte(CP_UTF8, 0, ws, -1, NULL, 0, NULL, NULL);
	if (needed > 0) {
		char *safe = (char *)malloc((size_t)needed);
		if (safe) {
			if (WideCharToMultiByte(CP_UTF8, 0, ws, -1, safe, needed, NULL, NULL) > 0) {
				linda_json_buf_append_str(jb, safe);
				free(safe);
				return;
			}
			free(safe);
		}
	}
	linda_json_buf_append_str(jb, "");
}

void bridge_snapshot_to_json(const bridge_snapshot_t *snap, linda_json_buf_t *jb) {
	linda_json_buf_append_cstr(jb, "{\"id\":");
	linda_json_buf_append_str(jb, snap->id);
	linda_json_buf_append_cstr(jb, ",\"sessionId\":");
	linda_json_buf_append_u64(&*jb, snap->session_id);
	linda_json_buf_append_cstr(jb, ",\"api\":");
	linda_json_buf_append_str(jb, snap->api);
	linda_json_buf_append_cstr(jb, ",\"hwnd\":");
	linda_json_buf_append_u64(jb, snap->hwnd);
	linda_json_buf_append_cstr(jb, ",\"winPid\":");
	linda_json_buf_append_u64(jb, (uint64_t)snap->win_pid);
	linda_json_buf_append_cstr(jb, ",\"linuxPid\":");
	if (snap->linux_pid) {
		linda_json_buf_append_u64(jb, snap->linux_pid);
	} else {
		linda_json_buf_append_cstr(jb, "null");
	}
	linda_json_buf_append_cstr(jb, ",\"exeName\":");
	linda_json_buf_append_str(jb, snap->exe_name);
	linda_json_buf_append_cstr(jb, ",\"arch\":");
	linda_json_buf_append_str(jb, snap->arch);
	linda_json_buf_append_cstr(jb, ",\"windowClassName\":");
	linda_json_buf_append_str(jb, snap->window_class_name);
	linda_json_buf_append_cstr(jb, ",\"controlId\":");
	linda_json_buf_append_i64(jb, (int64_t)snap->control_id);
	linda_json_buf_append_cstr(jb, ",\"windowStyle\":");
	linda_json_buf_append_u64(jb, (uint64_t)snap->window_style);
	linda_json_buf_append_cstr(jb, ",\"windowExStyle\":");
	linda_json_buf_append_u64(jb, (uint64_t)snap->window_ex_style);
	linda_json_buf_append_cstr(jb, ",\"threadId\":");
	linda_json_buf_append_u64(jb, (uint64_t)snap->thread_id);
	linda_json_buf_append_cstr(jb, ",\"role\":");
	linda_json_buf_append_str(jb, snap->role);
	linda_json_buf_append_cstr(jb, ",\"states\":[");
	for (size_t i = 0; i < snap->state_count; ++i) {
		if (i > 0) linda_json_buf_append_cstr(jb, ",");
		linda_json_buf_append_str(jb, snap->states[i]);
	}
	linda_json_buf_append_cstr(jb, "],\"name\":");
	if (snap->has_name) {
		if (snap->is_password) {
			wchar_t tmp[BRIDGE_NAME_MAX];
			wcsncpy(tmp, snap->name, BRIDGE_NAME_MAX - 1);
			tmp[BRIDGE_NAME_MAX - 1] = L'\0';
			bridge_mask_wstr(tmp);
			bridge_json_append_wstr(jb, tmp);
		} else {
			bridge_json_append_wstr(jb, snap->name);
		}
	} else {
		linda_json_buf_append_cstr(jb, "null");
	}
	linda_json_buf_append_cstr(jb, ",\"value\":");
	if (snap->has_value) {
		if (snap->is_password) {
			wchar_t tmp[BRIDGE_VALUE_MAX];
			wcsncpy(tmp, snap->value, BRIDGE_VALUE_MAX - 1);
			tmp[BRIDGE_VALUE_MAX - 1] = L'\0';
			bridge_mask_wstr(tmp);
			bridge_json_append_wstr(jb, tmp);
		} else {
			bridge_json_append_wstr(jb, snap->value);
		}
	} else {
		linda_json_buf_append_cstr(jb, "null");
	}
	linda_json_buf_append_cstr(jb, ",\"description\":");
	if (snap->has_description) {
		bridge_json_append_wstr(jb, snap->description);
	} else {
		linda_json_buf_append_cstr(jb, "null");
	}
	linda_json_buf_append_cstr(jb, ",\"keyboardShortcut\":");
	if (snap->has_shortcut) {
		bridge_json_append_wstr(jb, snap->shortcut);
	} else {
		linda_json_buf_append_cstr(jb, "null");
	}
	linda_json_buf_append_cstr(jb, ",\"location\":");
	if (snap->has_location) {
		linda_json_buf_append_cstr(jb, "[");
		linda_json_buf_append_i64(jb, (int64_t)snap->left);
		linda_json_buf_append_cstr(jb, ",");
		linda_json_buf_append_i64(jb, (int64_t)snap->top);
		linda_json_buf_append_cstr(jb, ",");
		linda_json_buf_append_i64(jb, (int64_t)snap->width);
		linda_json_buf_append_cstr(jb, ",");
		linda_json_buf_append_i64(jb, (int64_t)snap->height);
		linda_json_buf_append_cstr(jb, "]");
	} else {
		linda_json_buf_append_cstr(jb, "null");
	}
	linda_json_buf_append_cstr(jb, ",\"positionInfo\":");
	if (snap->has_level || snap->has_index_in_group || snap->has_similar_items) {
		bool first = true;
		linda_json_buf_append_cstr(jb, "{");
		if (snap->has_level) {
			linda_json_buf_append_cstr(jb, "\"level\":");
			linda_json_buf_append_i64(jb, (int64_t)snap->level);
			first = false;
		}
		if (snap->has_index_in_group) {
			if (!first) linda_json_buf_append_cstr(jb, ",");
			linda_json_buf_append_cstr(jb, "\"indexInGroup\":");
			linda_json_buf_append_i64(jb, (int64_t)snap->index_in_group);
			first = false;
		}
		if (snap->has_similar_items) {
			if (!first) linda_json_buf_append_cstr(jb, ",");
			linda_json_buf_append_cstr(jb, "\"similarItemsInGroup\":");
			linda_json_buf_append_i64(jb, (int64_t)snap->similar_items_in_group);
		}
		linda_json_buf_append_cstr(jb, "}");
	} else {
		linda_json_buf_append_cstr(jb, "null");
	}
	linda_json_buf_append_cstr(jb, ",\"actions\":[");
	for (size_t i = 0; i < snap->action_count; ++i) {
		if (i > 0) linda_json_buf_append_cstr(jb, ",");
		linda_json_buf_append_str(jb, snap->actions[i]);
	}
	linda_json_buf_append_cstr(jb, "],\"hasText\":");
	linda_json_buf_append_bool(jb, snap->has_text);
	linda_json_buf_append_cstr(jb, ",\"isPassword\":");
	linda_json_buf_append_bool(jb, snap->is_password);
	linda_json_buf_append_cstr(jb, ",\"parentId\":");
	if (snap->parent_id[0]) {
		linda_json_buf_append_str(jb, snap->parent_id);
	} else {
		linda_json_buf_append_cstr(jb, "null");
	}
	linda_json_buf_append_cstr(jb, ",\"isTopLevel\":");
	linda_json_buf_append_bool(jb, snap->is_top_level);
	linda_json_buf_append_cstr(jb, ",\"snapshotGen\":");
	linda_json_buf_append_u64(jb, snap->snapshot_gen);
	if (snap->live_politeness[0]) {
		linda_json_buf_append_cstr(jb, ",\"livePoliteness\":");
		linda_json_buf_append_str(jb, snap->live_politeness);
	}
	if (snap->has_live_text && snap->live_text[0]) {
		linda_json_buf_append_cstr(jb, ",\"liveText\":");
		bridge_json_append_wstr(jb, snap->live_text);
	}
	if (snap->vbuf_doc_handle > 0 && snap->vbuf_id > 0) {
		linda_json_buf_append_cstr(jb, ",\"vbufDocHandle\":");
		linda_json_buf_append_i64(jb, (int64_t)snap->vbuf_doc_handle);
		linda_json_buf_append_cstr(jb, ",\"vbufId\":");
		linda_json_buf_append_i64(jb, (int64_t)snap->vbuf_id);
	}
	if (snap->has_row_number) {
		linda_json_buf_append_cstr(jb, ",\"rowNumber\":");
		linda_json_buf_append_i64(jb, (int64_t)snap->row_number);
	}
	if (snap->has_column_number) {
		linda_json_buf_append_cstr(jb, ",\"columnNumber\":");
		linda_json_buf_append_i64(jb, (int64_t)snap->column_number);
	}
	if (snap->has_row_span) {
		linda_json_buf_append_cstr(jb, ",\"rowSpan\":");
		linda_json_buf_append_i64(jb, (int64_t)snap->row_span);
	}
	if (snap->has_column_span) {
		linda_json_buf_append_cstr(jb, ",\"columnSpan\":");
		linda_json_buf_append_i64(jb, (int64_t)snap->column_span);
	}
	if (snap->has_row_count) {
		linda_json_buf_append_cstr(jb, ",\"rowCount\":");
		linda_json_buf_append_i64(jb, (int64_t)snap->row_count);
	}
	if (snap->has_column_count) {
		linda_json_buf_append_cstr(jb, ",\"columnCount\":");
		linda_json_buf_append_i64(jb, (int64_t)snap->column_count);
	}
	if (snap->table_id[0]) {
		linda_json_buf_append_cstr(jb, ",\"tableId\":");
		linda_json_buf_append_str(jb, snap->table_id);
	}
	if (snap->has_row_header_text && snap->row_header_text[0]) {
		linda_json_buf_append_cstr(jb, ",\"rowHeaderText\":");
		bridge_json_append_wstr(jb, snap->row_header_text);
	}
	if (snap->has_column_header_text && snap->column_header_text[0]) {
		linda_json_buf_append_cstr(jb, ",\"columnHeaderText\":");
		bridge_json_append_wstr(jb, snap->column_header_text);
	}
	linda_json_buf_append_cstr(jb, "}");
}

static BOOL CALLBACK poke_thread_wnd_cb(HWND hwnd, LPARAM lParam) {
	(void)lParam;
	DWORD_PTR res = 0;
	SendMessageTimeoutW(hwnd, WM_NULL, 0, 0, SMTO_ABORTIFHUNG, 50, &res);
	return FALSE;
}

/* A hook on a thread that has ended went with it, so its slot is only cleared */
static void clear_hook64_slot(size_t i, bool unhook) {
	if (unhook && g_hook64_slots[i].hhook) {
		UnhookWindowsHookEx(g_hook64_slots[i].hhook);
	}
	if (g_hook64_slots[i].thread) {
		CloseHandle(g_hook64_slots[i].thread);
	}
	memset(&g_hook64_slots[i], 0, sizeof(g_hook64_slots[i]));
}

static void clear_hook32_slot(size_t i) {
	if (g_hook32_slots[i].thread) {
		CloseHandle(g_hook32_slots[i].thread);
	}
	memset(&g_hook32_slots[i], 0, sizeof(g_hook32_slots[i]));
}

static size_t free_hook64_slot(void) {
	for (size_t i = 0; i < MAX_HOOK_TIDS; ++i) {
		if (g_hook64_slots[i].tid == 0) {
			return i;
		}
	}
	for (size_t i = 0; i < MAX_HOOK_TIDS; ++i) {
		if (handle_signaled(g_hook64_slots[i].thread)) {
			clear_hook64_slot(i, false);
			return i;
		}
	}
	clear_hook64_slot(0, true);
	return 0;
}

static size_t free_hook32_slot(void) {
	for (size_t i = 0; i < MAX_HOOK_TIDS; ++i) {
		if (g_hook32_slots[i].tid == 0) {
			return i;
		}
	}
	for (size_t i = 0; i < MAX_HOOK_TIDS; ++i) {
		if (handle_signaled(g_hook32_slots[i].thread)) {
			clear_hook32_slot(i);
			return i;
		}
	}
	clear_hook32_slot(0);
	return 0;
}

bool bridge_ensure_thread_hooked(DWORD tid, uint32_t win_pid) {
	if (!tid || !win_pid || win_pid == g_self_win_pid ||
		(g_helper32_win_pid && win_pid == g_helper32_win_pid)) {
		return false;
	}
	bridge_proc_info_t pinfo;
	bool wow64 = bridge_get_proc_info(win_pid, &pinfo) && pinfo.is_wow64;
	if (wow64) {
		for (size_t i = 0; i < MAX_HOOK_TIDS; ++i) {
			if (g_hook32_slots[i].tid == tid) {
				if (!handle_signaled(g_hook32_slots[i].thread)) {
					return true;
				}
				clear_hook32_slot(i);
				return false;
			}
		}
		if (g_helper32_hwnd && IsWindow(g_helper32_hwnd)) {
			HANDLE thread = OpenThread(SYNCHRONIZE, FALSE, tid);
			DWORD_PTR hres = 0;
			if (SendMessageTimeoutW(
					g_helper32_hwnd,
					WM_LINDA_HOOK_THREAD,
					(WPARAM)tid,
					0,
					SMTO_ABORTIFHUNG | SMTO_BLOCK,
					500,
					&hres
				) &&
				hres != 0) {
				size_t slot = free_hook32_slot();
				g_hook32_slots[slot].tid = tid;
				g_hook32_slots[slot].thread = thread;
				EnumThreadWindows(tid, poke_thread_wnd_cb, 0);
				return true;
			}
			if (thread) {
				CloseHandle(thread);
			}
		}
		return false;
	}
	if (!g_hook64_mod || !g_hook64_proc) {
		return false;
	}
	for (size_t i = 0; i < MAX_HOOK_TIDS; ++i) {
		if (g_hook64_slots[i].tid == tid && g_hook64_slots[i].hhook != NULL) {
			if (!handle_signaled(g_hook64_slots[i].thread)) {
				return true;
			}
			clear_hook64_slot(i, false);
			return false;
		}
	}
	HANDLE thread = OpenThread(SYNCHRONIZE, FALSE, tid);
	HHOOK hk = SetWindowsHookExW(WH_CALLWNDPROC, g_hook64_proc, g_hook64_mod, tid);
	if (hk) {
		size_t slot = free_hook64_slot();
		g_hook64_slots[slot].tid = tid;
		g_hook64_slots[slot].hhook = hk;
		g_hook64_slots[slot].thread = thread;
		EnumThreadWindows(tid, poke_thread_wnd_cb, 0);
		return true;
	}
	if (thread) {
		CloseHandle(thread);
	}
	return false;
}

bool bridge_vbuf_ensure_hook(HWND hwnd) {
	if (!hwnd || !IsWindow(hwnd)) {
		return false;
	}
	DWORD pid = 0;
	DWORD tid = GetWindowThreadProcessId(hwnd, &pid);
	if (!tid || !pid || pid == g_self_win_pid || (g_helper32_win_pid && pid == g_helper32_win_pid)) {
		return false;
	}
	if (GetCurrentThreadId() == g_sta_thread_id) {
		return bridge_ensure_thread_hooked(tid, pid);
	}
	if (!g_sink_hwnd || !IsWindow(g_sink_hwnd)) {
		return false;
	}
	DWORD_PTR res = 0;
	if (SendMessageTimeoutW(
			g_sink_hwnd, WM_LINDA_ENSURE_HOOK, (WPARAM)tid, (LPARAM)pid, SMTO_ABORTIFHUNG, 500, &res
		)) {
		return res != 0;
	}
	return false;
}

void bridge_on_uia_reply(uint32_t seq, LRESULT lres) {
	for (size_t i = 0; i < MAX_UIA_SLOTS; ++i) {
		if (seq != 0 && g_uia_replies[i].seq == seq && !g_uia_replies[i].received) {
			g_uia_replies[i].received = true;
			g_uia_replies[i].lres = lres;
			return;
		}
	}
	/* A reply for a query that already gave up still holds a provider marshalled into a global atom, which
	 * only ObjectFromLresult frees. It is freed once this sent message is answered, so that the sender,
	 * still waiting on it, does not have to serve the Release. */
	if (lres != 0 && !(g_sink_hwnd && PostMessageW(g_sink_hwnd, WM_LINDA_DISCARD_UIA_LRES, 0, lres))) {
		uia_discard_lres((int64_t)lres);
	}
}

bool bridge_send_uia_hook_query(HWND hwnd, LRESULT *out_lres) {
	if (!hwnd || !IsWindow(hwnd) || !g_sink_hwnd || !out_lres) {
		return false;
	}
	*out_lres = 0;
	DWORD pid = 0;
	DWORD tid = GetWindowThreadProcessId(hwnd, &pid);
	if (!tid || !pid || pid == g_self_win_pid) {
		return false;
	}
	/* Only Linda's hook answers the query, so an unhooked thread is not sent it */
	if (!g_msg_get_uia || !bridge_ensure_thread_hooked(tid, pid)) {
		return false;
	}
	uint32_t seq = g_uia_seq++;
	if (seq == 0) seq = g_uia_seq++;
	size_t slot = (size_t)(seq % MAX_UIA_SLOTS);
	g_uia_replies[slot].seq = seq;
	g_uia_replies[slot].received = false;
	g_uia_replies[slot].lres = 0;

	DWORD_PTR res = 0;
	/* SMTO_ABORTIFHUNG without SMTO_BLOCK allows incoming WM_COPYDATA / WM_LINDA_UIA_REPLY to dispatch on g_sink_hwnd */
	SendMessageTimeoutW(
		hwnd,
		g_msg_get_uia,
		(WPARAM)g_sink_hwnd,
		(LPARAM)seq,
		SMTO_ABORTIFHUNG,
		200,
		&res
	);
	/* Pump any queued WM_LINDA_UIA_REPLY in case it arrived via PostMessage */
	if (!g_uia_replies[slot].received) {
		MSG m;
		while (PeekMessageW(&m, g_sink_hwnd, WM_LINDA_UIA_REPLY, WM_LINDA_UIA_REPLY, PM_REMOVE)) {
			TranslateMessage(&m);
			DispatchMessageW(&m);
		}
	}
	bool ok = g_uia_replies[slot].received && g_uia_replies[slot].lres != 0;
	if (ok) {
		*out_lres = g_uia_replies[slot].lres;
	}
	g_uia_replies[slot].seq = 0;
	return ok;
}

void bridge_on_uia_value_reply(const linda_hook_uia_value_reply_t *reply) {
	if (!reply || reply->seq == 0) {
		return;
	}
	for (size_t i = 0; i < MAX_UIA_SLOTS; ++i) {
		if (g_uia_value_replies[i].seq == reply->seq) {
			g_uia_value_replies[i].received = true;
			g_uia_value_replies[i].reply = *reply;
			return;
		}
	}
}

bool bridge_prepare_uia_value_op(HWND hwnd) {
	if (!hwnd || !IsWindow(hwnd) || !g_sink_hwnd) {
		return false;
	}
	DWORD pid = 0;
	DWORD tid = GetWindowThreadProcessId(hwnd, &pid);
	if (!tid || !pid || pid == g_self_win_pid) {
		return false;
	}
	return bridge_ensure_thread_hooked(tid, pid);
}

bool bridge_send_uia_value_op(
	HWND hwnd,
	int64_t provider_lres,
	uint32_t op,
	const wchar_t *set_val,
	linda_hook_uia_value_reply_t *out_reply,
	bool *out_maybe_consumed
) {
	if (out_maybe_consumed) {
		*out_maybe_consumed = false;
	}
	if (!hwnd || !IsWindow(hwnd) || !g_sink_hwnd || !provider_lres || !out_reply) {
		return false;
	}
	memset(out_reply, 0, sizeof(*out_reply));
	DWORD pid = 0;
	DWORD tid = GetWindowThreadProcessId(hwnd, &pid);
	if (!tid || !pid || pid == g_self_win_pid) {
		return false;
	}
	if (!bridge_ensure_thread_hooked(tid, pid)) {
		return false;
	}
	uint32_t seq = g_uia_seq++;
	if (seq == 0) seq = g_uia_seq++;
	size_t slot = (size_t)(seq % MAX_UIA_SLOTS);
	g_uia_value_replies[slot].seq = seq;
	g_uia_value_replies[slot].received = false;
	memset(&g_uia_value_replies[slot].reply, 0, sizeof(g_uia_value_replies[slot].reply));

	linda_hook_uia_value_req_t req;
	memset(&req, 0, sizeof(req));
	req.seq = seq;
	req.op = op;
	req.provider_lres = provider_lres;
	if (set_val) {
		wcsncpy(req.value, set_val, 2047);
		req.value[2047] = L'\0';
	}
	COPYDATASTRUCT cds;
	cds.dwData = (ULONG_PTR)LINDA_COPYDATA_UIA_VALUE_OP;
	cds.cbData = sizeof(req);
	cds.lpData = &req;
	DWORD_PTR res = 0;
	/* SMTO_ABORTIFHUNG without SMTO_BLOCK allows incoming WM_COPYDATA reply to dispatch on g_sink_hwnd */
	DWORD timeout_ms = (op == LINDA_UIA_VALUE_SET) ? 1000 : 300;
	SetLastError(0);
	LRESULT smto_ok = SendMessageTimeoutW(
		hwnd, WM_COPYDATA, (WPARAM)g_sink_hwnd, (LPARAM)&cds, SMTO_ABORTIFHUNG, timeout_ms, &res
	);
	DWORD err = smto_ok ? 0 : GetLastError();
	if (out_maybe_consumed) {
		*out_maybe_consumed = (smto_ok != 0 || err == ERROR_TIMEOUT);
	}

	bool ok = g_uia_value_replies[slot].received;
	if (ok) {
		*out_reply = g_uia_value_replies[slot].reply;
	}
	g_uia_value_replies[slot].seq = 0;
	return ok;
}

bool bridge_resolve_hwnd_snapshot(HWND hwnd, LONG obj_id, LONG child_id, bridge_snapshot_t *out_snap) {
	if (!hwnd || !IsWindow(hwnd) || !out_snap) {
		return false;
	}
	/* 1. Tier 2 custom UIA provider takes priority if present and not a standard Win32 control */
	if (obj_id != OBJID_WINDOW && child_id == 0 && !win32_is_known_control(hwnd)) {
		if (uia_query_provider_snapshot(hwnd, out_snap)) {
			return true;
		}
	}
	/* 2. MSAA / IA2 (which automatically delegates to Win32 enrichment if oleacc returns CLIENT/TEXT) */
	if (obj_id != OBJID_WINDOW && msaa_query_snapshot(hwnd, obj_id, child_id, out_snap, NULL)) {
		return true;
	}
	/* 3. Direct Win32 enrichment fallback */
	if (obj_id != OBJID_WINDOW && win32_enrich_snapshot(hwnd, obj_id, child_id, 0, out_snap)) {
		return true;
	}
	/* 4. Tier 1 external UIA fallback */
	if (obj_id != OBJID_WINDOW && child_id == 0 && !win32_is_known_control(hwnd)) {
		if (uia_query_element_snapshot(hwnd, out_snap)) {
			return true;
		}
	}
	/* 5. Generic window fallback */
	bridge_cached_obj_t *cached = obj_cache_upsert_win32(hwnd, obj_id, child_id, 0);
	if (!cached) {
		return false;
	}
	bridge_snapshot_init(out_snap, hwnd, cached->id);
	snprintf(out_snap->role, sizeof(out_snap->role), "%s", "WINDOW");
	wchar_t title[BRIDGE_NAME_MAX];
	title[0] = L'\0';
	GetWindowTextW(hwnd, title, BRIDGE_NAME_MAX);
	if (title[0]) {
		wcsncpy(out_snap->name, title, BRIDGE_NAME_MAX - 1);
		out_snap->name[BRIDGE_NAME_MAX - 1] = L'\0';
		out_snap->has_name = true;
	}
	RECT r;
	if (GetWindowRect(hwnd, &r)) {
		out_snap->has_location = true;
		out_snap->left = (int32_t)r.left;
		out_snap->top = (int32_t)r.top;
		out_snap->width = (int32_t)(r.right - r.left);
		out_snap->height = (int32_t)(r.bottom - r.top);
	}
	return true;
}

static bool vbuf_resolve_vb_id_snapshot(const char *id, bridge_snapshot_t *out_snap);
static bool vbuf_parse_vb_id(const char *id, int32_t *out_dh, int32_t *out_nid);

bool bridge_resolve_id_snapshot(const char *id, bridge_snapshot_t *out_snap) {
	if (!id || !id[0] || !out_snap) {
		return false;
	}
	bridge_cached_obj_t *cached = obj_cache_find(id);
	if (cached) {
		if (cached->kind == OBJ_KIND_UIA) {
			return uia_query_cached_snapshot(cached, out_snap);
		}
		if (cached->kind == OBJ_KIND_MENU) {
			bridge_build_menu_snapshot(&cached->menu_info, cached->id, out_snap);
			return true;
		}
		if (cached->htree_item != 0) {
			return win32_enrich_snapshot(cached->hwnd, cached->obj_id, cached->child_id, cached->htree_item, out_snap);
		}
		/* An object cached by its identity is not the one its window and child id would find again */
		if (cached->kind == OBJ_KIND_MSAA && msaa_is_identity_id(cached->id)) {
			return msaa_query_cached_snapshot(cached, out_snap);
		}
		return bridge_resolve_hwnd_snapshot(cached->hwnd, cached->obj_id, cached->child_id, out_snap);
	}
	/* Parse synthetic "w:<hwnd>:<obj>:<child>" or "tv:<hwnd>:<htree>" */
	if (strncmp(id, "w:", 2) == 0) {
		char copy[BRIDGE_ID_MAX];
		snprintf(copy, sizeof(copy), "%s", id + 2);
		char *c1 = strchr(copy, ':');
		if (!c1) return false;
		*c1 = '\0';
		char *c2 = strchr(c1 + 1, ':');
		if (!c2) return false;
		*c2 = '\0';
		uint64_t hw = 0;
		if (!bridge_parse_hex64(copy, &hw) || !hw) return false;
		LONG oid = strtol(c1 + 1, NULL, 10);
		LONG cid = strtol(c2 + 1, NULL, 10);
		return bridge_resolve_hwnd_snapshot((HWND)(uintptr_t)hw, oid, cid, out_snap);
	}
	if (strncmp(id, "tv:", 3) == 0) {
		char copy[BRIDGE_ID_MAX];
		snprintf(copy, sizeof(copy), "%s", id + 3);
		char *c1 = strchr(copy, ':');
		if (!c1) return false;
		*c1 = '\0';
		uint64_t hw = 0, ht = 0;
		if (!bridge_parse_hex64(copy, &hw) || !bridge_parse_hex64(c1 + 1, &ht)) return false;
		return win32_enrich_snapshot((HWND)(uintptr_t)hw, OBJID_CLIENT, 0, ht, out_snap);
	}
	if (strncmp(id, "vb:", 3) == 0) {
		return vbuf_resolve_vb_id_snapshot(id, out_snap);
	}
	return false;
}

static bool is_unnamed_generic_msaa_pane(const bridge_snapshot_t *snap) {
	return snap &&
		strcmp(snap->api, "msaa") == 0 &&
		strcmp(snap->role, "PANE") == 0 &&
		!snap->has_name &&
		!snap->has_value &&
		!snap->has_description &&
		!snap->has_text &&
		snap->action_count == 0;
}

bool bridge_resolve_focus_hwnd_snapshot(HWND hwnd, LONG obj_id, LONG child_id, bridge_snapshot_t *out_snap) {
	if (!hwnd || !IsWindow(hwnd) || !out_snap) {
		return false;
	}
	if (child_id == 0 && obj_id == OBJID_CLIENT) {
		if (win32_is_known_control(hwnd)) {
			if (win32_get_focused_in_hwnd(hwnd, out_snap)) {
				return true;
			}
		} else if (uia_query_focused_provider(hwnd, out_snap)) {
			return true;
		}
	}
	if (child_id == 0 && !win32_is_known_control(hwnd)) {
		bridge_snapshot_t msaa_snap;
		if (msaa_query_snapshot(hwnd, obj_id, child_id, &msaa_snap, NULL)) {
			if (obj_id == OBJID_CLIENT && is_unnamed_generic_msaa_pane(&msaa_snap)) {
				bridge_snapshot_t uia_snap;
				if (uia_query_focused_element_non_stub(hwnd, &uia_snap)) {
					*out_snap = uia_snap;
					return true;
				}
			}
			*out_snap = msaa_snap;
			return true;
		}
		if (win32_enrich_snapshot(hwnd, obj_id, child_id, 0, out_snap)) {
			return true;
		}
		if (obj_id == OBJID_CLIENT && uia_query_focused_element_non_stub(hwnd, out_snap)) {
			return true;
		}
	}
	return bridge_resolve_hwnd_snapshot(hwnd, obj_id, child_id, out_snap);
}

#ifndef GUI_INMENUMODE
#define GUI_INMENUMODE 0x00000004
#endif
#ifndef GUI_SYSTEMMENUMODE
#define GUI_SYSTEMMENUMODE 0x00000008
#endif
#ifndef GUI_POPUPMENUMODE
#define GUI_POPUPMENUMODE 0x00000010
#endif

bool bridge_get_focused_snapshot(bridge_snapshot_t *out_snap, HWND *out_fg) {
	HWND fg = events_resolve_effective_foreground(GetForegroundWindow());
	if (fg && !events_is_activatable_foreground_root(fg)) {
		fg = NULL;
	}
	if (out_fg) {
		*out_fg = fg;
	}
	if (!fg || !IsWindow(fg)) {
		return false;
	}
	DWORD pid = 0;
	DWORD tid = GetWindowThreadProcessId(fg, &pid);
	if (pid == g_self_win_pid || (g_helper32_win_pid && pid == g_helper32_win_pid)) {
		return false;
	}
	GUITHREADINFO gti;
	memset(&gti, 0, sizeof(gti));
	gti.cbSize = sizeof(gti);
	HWND target = fg;
	if (tid && GetGUIThreadInfo(tid, &gti)) {
		if ((gti.flags & (GUI_INMENUMODE | GUI_SYSTEMMENUMODE | GUI_POPUPMENUMODE)) &&
			events_get_active_menu_snapshot(pid, out_snap)) {
			return true;
		}
		if (gti.hwndFocus && IsWindow(gti.hwndFocus)) {
			DWORD tpid = 0;
			GetWindowThreadProcessId(gti.hwndFocus, &tpid);
			if (tpid == g_self_win_pid || (g_helper32_win_pid && tpid == g_helper32_win_pid)) {
				return false;
			}
			HWND cand = gti.hwndFocus;
			HWND cand_root = GetAncestor(cand, GA_ROOT);
			if (!cand_root || !IsWindow(cand_root)) {
				cand_root = cand;
			}
			HWND focus_root = events_resolve_effective_foreground(cand);
			if ((!IsWindowEnabled(cand) || !IsWindowEnabled(cand_root)) &&
				focus_root && IsWindow(focus_root) &&
				focus_root != cand_root && IsWindowEnabled(focus_root) &&
				events_is_activatable_foreground_root(focus_root)) {
				HWND redirected = focus_root;
				DWORD fr_tid = GetWindowThreadProcessId(focus_root, NULL);
				if (fr_tid && fr_tid != tid) {
					GUITHREADINFO fr_gti;
					memset(&fr_gti, 0, sizeof(fr_gti));
					fr_gti.cbSize = sizeof(fr_gti);
					if (GetGUIThreadInfo(fr_tid, &fr_gti) &&
						fr_gti.hwndFocus && IsWindow(fr_gti.hwndFocus) &&
						IsWindowEnabled(fr_gti.hwndFocus)) {
						HWND fr_root = GetAncestor(fr_gti.hwndFocus, GA_ROOT);
						if (fr_root == focus_root) {
							redirected = fr_gti.hwndFocus;
						}
					}
				}
				target = redirected;
				fg = focus_root;
				if (out_fg) {
					*out_fg = fg;
				}
			} else {
				target = cand;
				if (focus_root && IsWindow(focus_root) &&
					events_is_activatable_foreground_root(focus_root) &&
					(IsWindowEnabled(focus_root) || !IsWindowEnabled(fg))) {
					fg = focus_root;
					if (out_fg) {
						*out_fg = fg;
					}
				}
			}
		}
	}
	return bridge_resolve_focus_hwnd_snapshot(target, OBJID_CLIENT, 0, out_snap);
}

#define MAX_VBUF_SLOTS 32u

typedef struct {
	bool in_use;
	uint32_t seq;
	bool received;
	linda_vbuf_result_t res;
} vbuf_reply_slot_t;

typedef struct {
	volatile LONG ref_count;
	volatile LONG state; /* 0 = pending, 1 = completed by STA, 2 = abandoned by caller */
	HANDLE done_event;
	HWND hwnd;
	int64_t provider_lres;
	uint32_t provider_kind;
	int32_t child_id;
	char out_id[BRIDGE_ID_MAX];
	bool ok;
} vbuf_materialize_req_t;

typedef struct {
	volatile LONG ref_count;
	volatile LONG state; /* 0 = pending, 1 = completed by STA, 2 = abandoned by caller */
	HANDLE done_event;
	char object_id[BRIDGE_ID_MAX];
	HWND hwnd;
	HWND target_hwnd;
	uint32_t provider_kind;
	int64_t provider_lres;
	int32_t child_id;
	char stable_key[256];
	bool ok;
} vbuf_resolve_obj_req_t;

static vbuf_reply_slot_t g_vbuf_replies[MAX_VBUF_SLOTS];
static CRITICAL_SECTION g_vbuf_reply_cs;
static volatile LONG g_vbuf_reply_cs_init = 0;
static volatile LONG g_vbuf_seq = 1;

static void vbuf_discard_provider_lres(uint32_t kind, int64_t lres) {
	if (!lres) return;
	if (kind == 1) {
		uia_discard_lres(lres);
	} else if (kind == 2) {
		msaa_discard_lres(lres);
	}
}

static void vbuf_materialize_req_release(vbuf_materialize_req_t *mreq) {
	if (!mreq) return;
	if (InterlockedDecrement(&mreq->ref_count) == 0) {
		if (mreq->done_event) {
			CloseHandle(mreq->done_event);
		}
		free(mreq);
	}
}

static void vbuf_resolve_obj_req_release(vbuf_resolve_obj_req_t *rreq) {
	if (!rreq) return;
	if (InterlockedDecrement(&rreq->ref_count) == 0) {
		if (rreq->done_event) {
			CloseHandle(rreq->done_event);
		}
		free(rreq);
	}
}

static void vbuf_materialize_exec_on_sta(vbuf_materialize_req_t *mreq) {
	if (!mreq) return;
	/* *_snapshot_from_lres consume the lres whether or not they succeed: ObjectFromLresult deletes its atom
	 * before it unmarshals, so a second call could take another object's lres given the same atom since. */
	if (mreq->provider_kind == 1 && mreq->provider_lres != 0) {
		bridge_snapshot_t mat_snap;
		if (uia_snapshot_from_lres(mreq->hwnd, mreq->provider_lres, &mat_snap)) {
			snprintf(mreq->out_id, sizeof(mreq->out_id), "%s", mat_snap.id);
			mreq->ok = true;
		}
		mreq->provider_lres = 0;
	} else if (mreq->provider_kind == 2 && mreq->provider_lres != 0) {
		bridge_snapshot_t mat_snap;
		if (msaa_snapshot_from_lres(mreq->hwnd, mreq->provider_lres, mreq->child_id, &mat_snap)) {
			snprintf(mreq->out_id, sizeof(mreq->out_id), "%s", mat_snap.id);
			mreq->ok = true;
		}
		mreq->provider_lres = 0;
	}
}

static bool vbuf_materialize_sync(
	HWND hwnd,
	uint32_t provider_kind,
	int64_t provider_lres,
	int32_t child_id,
	char *out_id,
	size_t out_id_cap
) {
	if (out_id && out_id_cap > 0) {
		out_id[0] = '\0';
	}
	if (provider_lres == 0) {
		return false;
	}
	if (GetCurrentThreadId() == g_sta_thread_id) {
		vbuf_materialize_req_t local_req;
		memset(&local_req, 0, sizeof(local_req));
		local_req.hwnd = hwnd;
		local_req.provider_kind = provider_kind;
		local_req.provider_lres = provider_lres;
		local_req.child_id = child_id;
		vbuf_materialize_exec_on_sta(&local_req);
		if (local_req.ok && local_req.out_id[0] && out_id && out_id_cap > 0) {
			snprintf(out_id, out_id_cap, "%s", local_req.out_id);
		}
		return local_req.ok;
	}
	if (!g_sink_hwnd || !IsWindow(g_sink_hwnd)) {
		vbuf_discard_provider_lres(provider_kind, provider_lres);
		return false;
	}
	vbuf_materialize_req_t *mreq = (vbuf_materialize_req_t *)calloc(1, sizeof(vbuf_materialize_req_t));
	if (!mreq) {
		vbuf_discard_provider_lres(provider_kind, provider_lres);
		return false;
	}
	mreq->ref_count = 2;
	mreq->done_event = CreateEventW(NULL, TRUE, FALSE, NULL);
	mreq->hwnd = hwnd;
	mreq->provider_kind = provider_kind;
	mreq->provider_lres = provider_lres;
	mreq->child_id = child_id;
	if (!mreq->done_event || !PostMessageW(g_sink_hwnd, WM_LINDA_VBUF_MATERIALIZE, 0, (LPARAM)mreq)) {
		vbuf_discard_provider_lres(provider_kind, provider_lres);
		mreq->provider_lres = 0;
		mreq->ref_count = 1;
		vbuf_materialize_req_release(mreq);
		return false;
	}
	WaitForSingleObject(mreq->done_event, 500);
	bool ok = false;
	if (InterlockedCompareExchange(&mreq->state, 2, 0) != 0) {
		ok = mreq->ok;
		if (ok && mreq->out_id[0] && out_id && out_id_cap > 0) {
			snprintf(out_id, out_id_cap, "%s", mreq->out_id);
		}
	}
	vbuf_materialize_req_release(mreq);
	return ok;
}

static bool vbuf_resolve_obj_sync(int32_t dh, HWND hw, const char *obj_str, int32_t *out_nid) {
	if (!obj_str || !obj_str[0] || !out_nid || !g_sink_hwnd || !IsWindow(g_sink_hwnd)) {
		return false;
	}
	vbuf_resolve_obj_req_t *rreq = (vbuf_resolve_obj_req_t *)calloc(1, sizeof(vbuf_resolve_obj_req_t));
	if (!rreq) {
		return false;
	}
	rreq->ref_count = 2;
	rreq->done_event = CreateEventW(NULL, TRUE, FALSE, NULL);
	snprintf(rreq->object_id, sizeof(rreq->object_id), "%s", obj_str);
	rreq->hwnd = hw;
	if (!rreq->done_event || !PostMessageW(g_sink_hwnd, WM_LINDA_VBUF_RESOLVE_OBJ, 0, (LPARAM)rreq)) {
		rreq->ref_count = 1;
		vbuf_resolve_obj_req_release(rreq);
		return false;
	}
	WaitForSingleObject(rreq->done_event, 500);
	bool ok = false;
	if (InterlockedCompareExchange(&rreq->state, 2, 0) != 0) {
		if (rreq->ok) {
			ok = browse_bridge_get_node_id(
				dh,
				rreq->target_hwnd,
				rreq->provider_kind,
				rreq->provider_lres,
				rreq->child_id,
				rreq->stable_key,
				out_nid
			);
			rreq->provider_lres = 0;
		} else if (rreq->provider_lres != 0) {
			vbuf_discard_provider_lres(rreq->provider_kind, rreq->provider_lres);
			rreq->provider_lres = 0;
		}
	}
	vbuf_resolve_obj_req_release(rreq);
	return ok;
}

static const char *vbuf_action_literal(const char *s) {
	if (!s || !s[0]) return NULL;
	if (strcmp(s, "press") == 0) return "press";
	if (strcmp(s, "click") == 0) return "click";
	if (strcmp(s, "toggle") == 0) return "toggle";
	if (strcmp(s, "expand") == 0) return "expand";
	if (strcmp(s, "collapse") == 0) return "collapse";
	if (strcmp(s, "select") == 0) return "select";
	if (strcmp(s, "jump") == 0) return "jump";
	if (strcmp(s, "activate") == 0) return "activate";
	if (strcmp(s, "invoke") == 0) return "invoke";
	if (strcmp(s, "defaultAction") == 0) return "defaultAction";
	return NULL;
}

static bool vbuf_parse_vb_id(const char *id, int32_t *out_dh, int32_t *out_nid) {
	if (!id || strncmp(id, "vb:", 3) != 0) {
		return false;
	}
	char copy[BRIDGE_ID_MAX];
	snprintf(copy, sizeof(copy), "%s", id + 3);
	char *c1 = strchr(copy, ':');
	if (!c1) {
		return false;
	}
	*c1 = '\0';
	int32_t dh = (int32_t)strtol(copy, NULL, 10);
	int32_t nid = (int32_t)strtol(c1 + 1, NULL, 10);
	if (dh <= 0 || nid <= 0) {
		return false;
	}
	if (out_dh) *out_dh = dh;
	if (out_nid) *out_nid = nid;
	return true;
}

static void vbuf_wire_snap_to_bridge_snap(
	const linda_vbuf_wire_snap_t *ws,
	const char *id_str,
	bridge_snapshot_t *out_snap
) {
	if (!ws || !out_snap) {
		return;
	}
	HWND hw = (HWND)(uintptr_t)ws->hwnd;
	bridge_snapshot_init(out_snap, hw, id_str);
	snprintf(out_snap->api, sizeof(out_snap->api), "%s", ws->api[0] ? ws->api : "uia");
	snprintf(out_snap->role, sizeof(out_snap->role), "%s", ws->role[0] ? ws->role : "UNKNOWN");
	out_snap->vbuf_doc_handle = ws->doc_handle;
	out_snap->vbuf_id = ws->node_id;

	static const struct {
		uint8_t bit;
		const char *name;
	} k_state_bits[] = {
		{0, "UNAVAILABLE"},
		{1, "FOCUSED"},
		{2, "SELECTED"},
		{3, "BUSY"},
		{4, "PRESSED"},
		{5, "CHECKED"},
		{6, "HALFCHECKED"},
		{7, "READONLY"},
		{8, "EXPANDED"},
		{9, "COLLAPSED"},
		{10, "INVISIBLE"},
		{11, "VISITED"},
		{12, "LINKED"},
		{13, "HASPOPUP"},
		{14, "PROTECTED"},
		{15, "REQUIRED"},
		{17, "INVALID_ENTRY"},
		{19, "AUTOCOMPLETE"},
		{20, "MULTILINE"},
		{22, "OFFSCREEN"},
		{23, "SELECTABLE"},
		{24, "FOCUSABLE"},
		{25, "CLICKABLE"},
		{26, "EDITABLE"},
		{27, "CHECKABLE"},
		{31, "SORTED"},
		{32, "SORTED_ASCENDING"},
		{33, "SORTED_DESCENDING"},
		{34, "HASLONGDESC"},
		{46, "ON"},
		{52, "MULTISELECTABLE"},
	};
	for (size_t i = 0; i < sizeof(k_state_bits) / sizeof(k_state_bits[0]); ++i) {
		if (ws->states_mask & (1ULL << k_state_bits[i].bit)) {
			bridge_snapshot_add_state(out_snap, k_state_bits[i].name);
		}
	}

	out_snap->is_password = ws->is_password != 0;
	out_snap->has_text = ws->has_text != 0;
	if (ws->has_name) {
		wcsncpy(out_snap->name, ws->name, BRIDGE_NAME_MAX - 1);
		out_snap->name[BRIDGE_NAME_MAX - 1] = L'\0';
		out_snap->has_name = true;
		if (out_snap->is_password) {
			bridge_mask_wstr(out_snap->name);
		}
	}
	if (ws->has_value && !out_snap->is_password) {
		wcsncpy(out_snap->value, ws->value, BRIDGE_VALUE_MAX - 1);
		out_snap->value[BRIDGE_VALUE_MAX - 1] = L'\0';
		out_snap->has_value = true;
	}
	if (ws->has_description) {
		wcsncpy(out_snap->description, ws->description, BRIDGE_DESC_MAX - 1);
		out_snap->description[BRIDGE_DESC_MAX - 1] = L'\0';
		out_snap->has_description = true;
	}
	if (ws->has_shortcut) {
		wcsncpy(out_snap->shortcut, ws->shortcut, BRIDGE_SHORTCUT_MAX - 1);
		out_snap->shortcut[BRIDGE_SHORTCUT_MAX - 1] = L'\0';
		out_snap->has_shortcut = true;
	}
	if (ws->has_location) {
		out_snap->has_location = true;
		out_snap->left = ws->left;
		out_snap->top = ws->top;
		out_snap->width = ws->width;
		out_snap->height = ws->height;
	}
	if (ws->has_level) {
		out_snap->has_level = true;
		out_snap->level = ws->level;
	}
	if (ws->has_index_in_group) {
		out_snap->has_index_in_group = true;
		out_snap->index_in_group = ws->index_in_group;
	}
	if (ws->has_similar_items) {
		out_snap->has_similar_items = true;
		out_snap->similar_items_in_group = ws->similar_items;
	}
	for (uint8_t i = 0; i < ws->action_count && i < 4; ++i) {
		const char *lit = vbuf_action_literal(ws->actions[i]);
		if (lit) {
			bridge_snapshot_add_action(out_snap, lit);
		}
	}
	if (ws->live_politeness[0]) {
		snprintf(out_snap->live_politeness, sizeof(out_snap->live_politeness), "%s", ws->live_politeness);
	}
}

static bool vbuf_resolve_vb_id_snapshot(const char *id, bridge_snapshot_t *out_snap) {
	int32_t dh = 0, nid = 0;
	if (!out_snap || !vbuf_parse_vb_id(id, &dh, &nid)) {
		return false;
	}
	linda_vbuf_result_t res;
	memset(&res, 0, sizeof(res));
	if (!browse_bridge_get_object(dh, nid, &res) || !res.ok || !res.has_snap) {
		if (res.provider_lres != 0) {
			vbuf_discard_provider_lres(res.provider_kind, res.provider_lres);
		}
		if (res.units) free(res.units);
		return false;
	}
	char mat_id[BRIDGE_ID_MAX];
	mat_id[0] = '\0';
	if (res.provider_lres != 0) {
		vbuf_materialize_sync(
			(HWND)(uintptr_t)res.snap.hwnd,
			res.provider_kind,
			res.provider_lres,
			res.provider_child_id,
			mat_id,
			sizeof(mat_id)
		);
	}
	vbuf_wire_snap_to_bridge_snap(&res.snap, mat_id[0] ? mat_id : id, out_snap);
	if (res.units) free(res.units);
	return true;
}

static char *vbuf_base64_encode(const uint8_t *data, size_t len) {
	static const char tbl[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
	size_t out_len = ((len + 2u) / 3u) * 4u;
	char *out = (char *)malloc(out_len + 1u);
	if (!out) {
		return NULL;
	}
	size_t i = 0, j = 0;
	while (i + 3u <= len) {
		uint32_t v = ((uint32_t)data[i] << 16) | ((uint32_t)data[i + 1] << 8) | (uint32_t)data[i + 2];
		out[j++] = tbl[(v >> 18) & 0x3Fu];
		out[j++] = tbl[(v >> 12) & 0x3Fu];
		out[j++] = tbl[(v >> 6) & 0x3Fu];
		out[j++] = tbl[v & 0x3Fu];
		i += 3u;
	}
	size_t rem = len - i;
	if (rem == 1u) {
		uint32_t v = ((uint32_t)data[i] << 16);
		out[j++] = tbl[(v >> 18) & 0x3Fu];
		out[j++] = tbl[(v >> 12) & 0x3Fu];
		out[j++] = '=';
		out[j++] = '=';
	} else if (rem == 2u) {
		uint32_t v = ((uint32_t)data[i] << 16) | ((uint32_t)data[i + 1] << 8);
		out[j++] = tbl[(v >> 18) & 0x3Fu];
		out[j++] = tbl[(v >> 12) & 0x3Fu];
		out[j++] = tbl[(v >> 6) & 0x3Fu];
		out[j++] = '=';
	}
	out[j] = '\0';
	return out;
}

#define MAX_VBUF_STASH 8u

typedef struct {
	int32_t doc_handle;
	uint16_t *units;
	uint32_t unit_count;
} vbuf_stashed_stream_t;

static vbuf_stashed_stream_t g_vbuf_stash[MAX_VBUF_STASH];

static void vbuf_stash_clear_doc(int32_t doc_handle) {
	for (size_t i = 0; i < MAX_VBUF_STASH; ++i) {
		if (g_vbuf_stash[i].doc_handle == doc_handle) {
			free(g_vbuf_stash[i].units);
			memset(&g_vbuf_stash[i], 0, sizeof(g_vbuf_stash[i]));
		}
	}
}

static void vbuf_stash_clear_all(void) {
	for (size_t i = 0; i < MAX_VBUF_STASH; ++i) {
		free(g_vbuf_stash[i].units);
		memset(&g_vbuf_stash[i], 0, sizeof(g_vbuf_stash[i]));
	}
}

static void vbuf_stash_put(int32_t doc_handle, uint16_t *units, uint32_t unit_count) {
	vbuf_stash_clear_doc(doc_handle);
	for (size_t i = 0; i < MAX_VBUF_STASH; ++i) {
		if (g_vbuf_stash[i].doc_handle == 0) {
			g_vbuf_stash[i].doc_handle = doc_handle;
			g_vbuf_stash[i].units = units;
			g_vbuf_stash[i].unit_count = unit_count;
			return;
		}
	}
	free(g_vbuf_stash[0].units);
	g_vbuf_stash[0].doc_handle = doc_handle;
	g_vbuf_stash[0].units = units;
	g_vbuf_stash[0].unit_count = unit_count;
}

static bool vbuf_stash_take(int32_t doc_handle, uint16_t **out_units, uint32_t *out_count) {
	for (size_t i = 0; i < MAX_VBUF_STASH; ++i) {
		if (g_vbuf_stash[i].doc_handle == doc_handle && g_vbuf_stash[i].units) {
			*out_units = g_vbuf_stash[i].units;
			*out_count = g_vbuf_stash[i].unit_count;
			memset(&g_vbuf_stash[i], 0, sizeof(g_vbuf_stash[i]));
			return true;
		}
	}
	return false;
}

static bool vbuf_append_stream_payload(
	linda_json_buf_t *jb,
	int32_t doc_handle,
	uint16_t **io_units,
	uint32_t unit_count,
	const char *req_shm_path,
	uint64_t req_shm_bytes,
	bool allow_ipc_alloc
) {
	const uint16_t *units = io_units ? *io_units : NULL;
	uint32_t byte_len = unit_count * 2u;
	if (!units || byte_len == 0) {
		linda_json_buf_append_cstr(jb, ",\"streamB64\":\"\",\"shmPath\":null,\"shmBytes\":0");
		return !jb->error;
	}
	if (byte_len <= LINDA_VBUF_SHM_THRESHOLD) {
		char *b64 = vbuf_base64_encode((const uint8_t *)units, byte_len);
		if (!b64) {
			return false;
		}
		linda_json_buf_append_cstr(jb, ",\"streamB64\":");
		linda_json_buf_append_str(jb, b64);
		linda_json_buf_append_cstr(jb, ",\"shmPath\":null,\"shmBytes\":0");
		free(b64);
		return !jb->error;
	}

	char shm_path[MAX_PATH * 2];
	shm_path[0] = '\0';
	uint64_t shm_bytes = 0;
	if (req_shm_path && req_shm_path[0] && req_shm_bytes >= byte_len) {
		snprintf(shm_path, sizeof(shm_path), "%s", req_shm_path);
		shm_bytes = req_shm_bytes;
	} else if (allow_ipc_alloc && g_ipc_client) {
		char req_json[128];
		snprintf(req_json, sizeof(req_json), "{\"docHandle\":%d,\"minBytes\":%lu}",
			(int)doc_handle, (unsigned long)byte_len);
		char *res_json = NULL;
		char *err_json = NULL;
		if (linda_ipc_call(g_ipc_client, "vbuf.allocShm", req_json, 5000, &res_json, &err_json) == LINDA_IPC_OK &&
			res_json) {
			linda_json_value_t *rv = linda_json_parse(res_json, strlen(res_json));
			const char *sp = NULL;
			size_t spl = 0;
			uint64_t sb = 0;
			linda_json_as_str(linda_json_obj_get(rv, "shmPath"), &sp, &spl);
			linda_json_as_u64(linda_json_obj_get(rv, "shmBytes"), &sb);
			if (sp && sp[0] && sb >= byte_len) {
				snprintf(shm_path, sizeof(shm_path), "%s", sp);
				shm_bytes = sb;
			}
			linda_json_free(rv);
		}
		linda_ipc_free(res_json);
		linda_ipc_free(err_json);
	} else if (!allow_ipc_alloc && io_units && *io_units) {
		vbuf_stash_put(doc_handle, *io_units, unit_count);
		*io_units = NULL;
		linda_json_buf_append_cstr(jb, ",\"streamB64\":null,\"shmPath\":null,\"shmBytes\":0,\"needsShmBytes\":");
		linda_json_buf_append_u64(jb, (uint64_t)byte_len);
		return !jb->error;
	}
	if (!shm_path[0] || shm_bytes < byte_len) {
		return false;
	}
	linda_shm_t shm;
	memset(&shm, 0, sizeof(shm));
	if (linda_shm_open(shm_path, byte_len, true, &shm) != LINDA_IPC_OK || !shm.view) {
		linda_shm_close(&shm);
		return false;
	}
	memcpy(shm.view, units, byte_len);
	linda_shm_flush(&shm, 0, byte_len);
	linda_shm_close(&shm);

	linda_json_buf_append_cstr(jb, ",\"streamB64\":null,\"shmPath\":");
	linda_json_buf_append_str(jb, shm_path);
	linda_json_buf_append_cstr(jb, ",\"shmBytes\":");
	linda_json_buf_append_u64(jb, (uint64_t)byte_len);
	return !jb->error;
}

static void vbuf_on_copydata_reply(const COPYDATASTRUCT *cds) {
	if (!cds || !cds->lpData || cds->cbData < sizeof(linda_vbuf_copydata_reply_t)) {
		return;
	}
	const linda_vbuf_copydata_reply_t *rep = (const linda_vbuf_copydata_reply_t *)cds->lpData;
	linda_vbuf_result_t tmp_res;
	memset(&tmp_res, 0, sizeof(tmp_res));
	tmp_res.ok = rep->ok;
	tmp_res.doc_handle = rep->doc_handle;
	tmp_res.root_id = rep->root_id;
	tmp_res.node_id = rep->node_id;
	tmp_res.unit_count = rep->unit_count;
	tmp_res.truncated = rep->truncated;
	tmp_res.provider_lres = rep->provider_lres;
	tmp_res.provider_kind = rep->provider_kind;
	tmp_res.provider_child_id = rep->provider_child_id;
	snprintf(tmp_res.backend, sizeof(tmp_res.backend), "%s", rep->backend);
	snprintf(tmp_res.method, sizeof(tmp_res.method), "%s", rep->method);
	tmp_res.has_snap = rep->has_snap;
	if (rep->has_snap) {
		tmp_res.snap = rep->snap;
	}
	if (rep->byte_len > 0) {
		if (rep->map_name[0]) {
			HANDLE hmap = OpenFileMappingA(FILE_MAP_READ, FALSE, rep->map_name);
			if (hmap) {
				const void *view = MapViewOfFile(hmap, FILE_MAP_READ, 0, 0, rep->byte_len);
				if (view) {
					tmp_res.units = (uint16_t *)malloc(rep->byte_len);
					if (tmp_res.units) {
						memcpy(tmp_res.units, view, rep->byte_len);
					}
					UnmapViewOfFile(view);
				}
				CloseHandle(hmap);
			}
		} else if (rep->inline_bytes >= rep->byte_len &&
				   cds->cbData >= sizeof(linda_vbuf_copydata_reply_t) + rep->inline_bytes) {
			tmp_res.units = (uint16_t *)malloc(rep->byte_len);
			if (tmp_res.units) {
				memcpy(
					tmp_res.units,
					(const uint8_t *)rep + sizeof(linda_vbuf_copydata_reply_t),
					rep->byte_len
				);
			}
		}
		if (!tmp_res.units) {
			tmp_res.ok = 0;
			tmp_res.unit_count = 0;
		}
	}

	bool claimed = false;
	if (g_vbuf_reply_cs_init) {
		EnterCriticalSection(&g_vbuf_reply_cs);
		for (size_t i = 0; i < MAX_VBUF_SLOTS; ++i) {
			if (g_vbuf_replies[i].in_use && g_vbuf_replies[i].seq == rep->seq && !g_vbuf_replies[i].received) {
				g_vbuf_replies[i].res = tmp_res;
				g_vbuf_replies[i].received = true;
				claimed = true;
				break;
			}
		}
		LeaveCriticalSection(&g_vbuf_reply_cs);
	}
	if (!claimed) {
		if (tmp_res.units) free(tmp_res.units);
		if (tmp_res.provider_lres != 0) {
			vbuf_discard_provider_lres(tmp_res.provider_kind, tmp_res.provider_lres);
		}
	}
}

static bool vbuf_send_copydata_req(
	HWND target_hwnd,
	const linda_vbuf_copydata_req_t *req,
	linda_vbuf_result_t *out_res
) {
	if (!target_hwnd || !IsWindow(target_hwnd) || !req || !out_res || !g_vbuf_reply_cs_init) {
		return false;
	}
	memset(out_res, 0, sizeof(*out_res));
	if (!bridge_vbuf_ensure_hook(target_hwnd)) {
		return false;
	}
	HWND reply_hwnd = (GetCurrentThreadId() == g_vbuf_thread_id && g_vbuf_sink_hwnd && IsWindow(g_vbuf_sink_hwnd))
		? g_vbuf_sink_hwnd
		: g_sink_hwnd;
	if (!reply_hwnd || !IsWindow(reply_hwnd)) {
		return false;
	}

	uint32_t seq = (uint32_t)InterlockedIncrement(&g_vbuf_seq);
	if (seq == 0) seq = (uint32_t)InterlockedIncrement(&g_vbuf_seq);

	size_t slot = MAX_VBUF_SLOTS;
	EnterCriticalSection(&g_vbuf_reply_cs);
	for (size_t i = 0; i < MAX_VBUF_SLOTS; ++i) {
		size_t idx = (size_t)((seq + i) % MAX_VBUF_SLOTS);
		if (!g_vbuf_replies[idx].in_use) {
			slot = idx;
			memset(&g_vbuf_replies[slot], 0, sizeof(g_vbuf_replies[slot]));
			g_vbuf_replies[slot].in_use = true;
			g_vbuf_replies[slot].seq = seq;
			break;
		}
	}
	LeaveCriticalSection(&g_vbuf_reply_cs);
	if (slot >= MAX_VBUF_SLOTS) {
		return false;
	}

	linda_vbuf_copydata_req_t local_req = *req;
	local_req.seq = seq;
	local_req.reply_hwnd = (uint32_t)(uintptr_t)reply_hwnd;

	COPYDATASTRUCT cds;
	cds.dwData = (ULONG_PTR)LINDA_COPYDATA_VBUF_REQ;
	cds.cbData = sizeof(local_req);
	cds.lpData = &local_req;

	UINT timeout_ms = (local_req.op == LINDA_VBUF_OP_RENDER || local_req.op == LINDA_VBUF_OP_UPDATE)
		? 12000u
		: 2500u;
	DWORD_PTR smto_res = 0;
	SetLastError(0);
	LRESULT smto_ok = SendMessageTimeoutW(
		target_hwnd,
		WM_COPYDATA,
		(WPARAM)reply_hwnd,
		(LPARAM)&cds,
		SMTO_ABORTIFHUNG,
		timeout_ms,
		&smto_res
	);
	bool smto_timed_out = !smto_ok && GetLastError() == ERROR_TIMEOUT;

	EnterCriticalSection(&g_vbuf_reply_cs);
	bool recvd = g_vbuf_replies[slot].received;
	LeaveCriticalSection(&g_vbuf_reply_cs);
	if (!recvd) {
		ULONGLONG deadline = GetTickCount64() + 200;
		MSG m;
		while (!recvd && GetTickCount64() < deadline) {
			while (PeekMessageW(&m, reply_hwnd, WM_COPYDATA, WM_COPYDATA, PM_REMOVE)) {
				TranslateMessage(&m);
				DispatchMessageW(&m);
			}
			EnterCriticalSection(&g_vbuf_reply_cs);
			recvd = g_vbuf_replies[slot].received;
			LeaveCriticalSection(&g_vbuf_reply_cs);
			if (recvd) break;
			Sleep(2);
		}
	}

	EnterCriticalSection(&g_vbuf_reply_cs);
	bool ok = g_vbuf_replies[slot].received;
	if (ok) {
		*out_res = g_vbuf_replies[slot].res;
	} else if (g_vbuf_replies[slot].res.units) {
		free(g_vbuf_replies[slot].res.units);
	}
	memset(&g_vbuf_replies[slot], 0, sizeof(g_vbuf_replies[slot]));
	LeaveCriticalSection(&g_vbuf_reply_cs);
	if (!ok && smto_timed_out) {
		out_res->unanswered = 1;
	}
	return ok;
}

static bool vbuf_send_event_to_sink(const linda_vbuf_copydata_event_t *ev) {
	if (!ev || !g_vbuf_sink_hwnd || !IsWindow(g_vbuf_sink_hwnd)) {
		return false;
	}
	COPYDATASTRUCT cds;
	cds.dwData = (ULONG_PTR)LINDA_COPYDATA_VBUF_EVENT;
	cds.cbData = sizeof(*ev);
	cds.lpData = (PVOID)ev;
	DWORD_PTR res = 0;
	return SendMessageTimeoutW(
		g_vbuf_sink_hwnd,
		WM_COPYDATA,
		(WPARAM)GetCurrentProcessId(),
		(LPARAM)&cds,
		SMTO_ABORTIFHUNG,
		200,
		&res
	) != 0;
}

static void vbuf_emit_update_cb(int32_t doc_handle, const uint16_t *units, uint32_t unit_count) {
	if (!g_ipc_client || !units || unit_count == 0) {
		return;
	}
	uint64_t gen = (uint64_t)InterlockedIncrement64(&g_vbuf_update_gen);
	linda_json_buf_t jb;
	linda_json_buf_init(&jb);
	linda_json_buf_append_cstr(&jb, "{\"docHandle\":");
	linda_json_buf_append_i64(&jb, doc_handle);
	linda_json_buf_append_cstr(&jb, ",\"generation\":");
	linda_json_buf_append_u64(&jb, gen);
	linda_json_buf_append_cstr(&jb, ",\"unitCount\":");
	linda_json_buf_append_u64(&jb, unit_count);
	linda_json_buf_append_cstr(&jb, ",\"truncated\":false");
	uint16_t *u_ptr = (uint16_t *)units;
	bool ok = vbuf_append_stream_payload(&jb, doc_handle, &u_ptr, unit_count, NULL, 0, true);
	linda_json_buf_append_cstr(&jb, "}");
	if (ok && !jb.error) {
		linda_ipc_send_event(g_ipc_client, "vbuf.update", jb.data);
	}
	linda_json_buf_free(&jb);
}

static void vbuf_emit_destroy_cb(int32_t doc_handle) {
	if (!g_ipc_client) {
		return;
	}
	char buf[64];
	snprintf(buf, sizeof(buf), "{\"docHandle\":%d}", (int)doc_handle);
	linda_ipc_send_event(g_ipc_client, "vbuf.destroy", buf);
}

static void handle_vbuf_rpc_on_sta(pending_rpc_t *rpc) {
	linda_json_value_t *params = NULL;
	if (rpc->params_json && rpc->params_json[0]) {
		params = linda_json_parse(rpc->params_json, strlen(rpc->params_json));
	}
	linda_json_buf_t jb;
	linda_json_buf_init(&jb);

	if (strcmp(rpc->method, "vbuf.render") == 0) {
		uint64_t hw = 0;
		int64_t obj_id = 0, child_id = 0, req_dh = 0;
		const char *obj_str = NULL;
		const char *req_shm = NULL;
		size_t obj_len = 0, shm_len = 0;
		uint64_t req_shm_bytes = 0;
		linda_json_as_u64(linda_json_obj_get(params, "hwnd"), &hw);
		linda_json_as_i64(linda_json_obj_get(params, "objId"), &obj_id);
		linda_json_as_i64(linda_json_obj_get(params, "childId"), &child_id);
		linda_json_as_i64(linda_json_obj_get(params, "docHandle"), &req_dh);
		linda_json_as_str(linda_json_obj_get(params, "objectId"), &obj_str, &obj_len);
		linda_json_as_str(linda_json_obj_get(params, "shmPath"), &req_shm, &shm_len);
		linda_json_as_u64(linda_json_obj_get(params, "shmBytes"), &req_shm_bytes);

		HWND target = hw ? (HWND)(uintptr_t)hw : NULL;
		if ((!target || !IsWindow(target)) && obj_str && strncmp(obj_str, "w:", 2) == 0) {
			uint64_t parsed_hw = 0;
			bridge_parse_hex64(obj_str + 2, &parsed_hw);
			if (parsed_hw) target = (HWND)(uintptr_t)parsed_hw;
		}
		if (!obj_id) obj_id = OBJID_CLIENT;

		linda_vbuf_result_t res;
		memset(&res, 0, sizeof(res));
		bool got = (target && IsWindow(target))
			? browse_bridge_render(target, (LONG)obj_id, (LONG)child_id, (int32_t)req_dh, &res)
			: false;
		if (got && res.ok) {
			linda_json_buf_append_cstr(&jb, "{\"ok\":true,\"docHandle\":");
			linda_json_buf_append_i64(&jb, res.doc_handle);
			linda_json_buf_append_cstr(&jb, ",\"rootId\":");
			linda_json_buf_append_i64(&jb, res.root_id);
			linda_json_buf_append_cstr(&jb, ",\"backend\":");
			linda_json_buf_append_str(&jb, res.backend[0] ? res.backend : "uia");
			linda_json_buf_append_cstr(&jb, ",\"unitCount\":");
			linda_json_buf_append_u64(&jb, res.unit_count);
			linda_json_buf_append_cstr(&jb, ",\"truncated\":");
			linda_json_buf_append_bool(&jb, res.truncated != 0);
			bool stream_ok = vbuf_append_stream_payload(
				&jb, res.doc_handle, &res.units, res.unit_count, req_shm, req_shm_bytes, false
			);
			linda_json_buf_append_cstr(&jb, "}");
			rpc->ok = stream_ok && !jb.error;
			if (rpc->ok) {
				rpc->result_json = jb.data;
				jb.data = NULL;
			} else {
				rpc->err_code = 500;
				rpc->err_msg = _strdup("Failed to serialize vbuf stream");
			}
		} else {
			rpc->ok = false;
			rpc->err_code = 404;
			rpc->err_msg = _strdup("vbuf.render failed");
		}
		if (res.units) free(res.units);
	} else if (strcmp(rpc->method, "vbuf.update") == 0) {
		int64_t dh = 0;
		const char *req_shm = NULL;
		size_t shm_len = 0;
		uint64_t req_shm_bytes = 0;
		linda_json_as_i64(linda_json_obj_get(params, "docHandle"), &dh);
		linda_json_as_str(linda_json_obj_get(params, "shmPath"), &req_shm, &shm_len);
		linda_json_as_u64(linda_json_obj_get(params, "shmBytes"), &req_shm_bytes);
		linda_vbuf_result_t res;
		memset(&res, 0, sizeof(res));
		bool got = (dh > 0) ? browse_bridge_update((int32_t)dh, &res) : false;
		if (got && res.ok) {
			linda_json_buf_append_cstr(&jb, "{\"ok\":true,\"docHandle\":");
			linda_json_buf_append_i64(&jb, dh);
			linda_json_buf_append_cstr(&jb, ",\"unitCount\":");
			linda_json_buf_append_u64(&jb, res.unit_count);
			linda_json_buf_append_cstr(&jb, ",\"truncated\":");
			linda_json_buf_append_bool(&jb, res.truncated != 0);
			bool stream_ok = vbuf_append_stream_payload(
				&jb, (int32_t)dh, &res.units, res.unit_count, req_shm, req_shm_bytes, false
			);
			linda_json_buf_append_cstr(&jb, "}");
			rpc->ok = stream_ok && !jb.error;
			if (rpc->ok) {
				rpc->result_json = jb.data;
				jb.data = NULL;
			} else {
				rpc->err_code = 500;
				rpc->err_msg = _strdup("Failed to serialize vbuf update");
			}
		} else {
			linda_json_buf_append_cstr(&jb, "{\"ok\":false}");
			rpc->ok = !jb.error;
			rpc->result_json = jb.data;
			jb.data = NULL;
		}
		if (res.units) free(res.units);
	} else if (strcmp(rpc->method, "vbuf.fetchStream") == 0) {
		int64_t dh = 0;
		const char *shm_path = NULL;
		size_t shm_len = 0;
		uint64_t shm_bytes = 0;
		linda_json_as_i64(linda_json_obj_get(params, "docHandle"), &dh);
		linda_json_as_str(linda_json_obj_get(params, "shmPath"), &shm_path, &shm_len);
		linda_json_as_u64(linda_json_obj_get(params, "shmBytes"), &shm_bytes);
		uint16_t *stashed_units = NULL;
		uint32_t stashed_count = 0;
		bool ok = false;
		if (dh > 0 && shm_path && shm_path[0] &&
			vbuf_stash_take((int32_t)dh, &stashed_units, &stashed_count)) {
			uint32_t byte_len = stashed_count * 2u;
			if (shm_bytes >= byte_len) {
				linda_shm_t shm;
				memset(&shm, 0, sizeof(shm));
				if (linda_shm_open(shm_path, byte_len, true, &shm) == LINDA_IPC_OK && shm.view) {
					memcpy(shm.view, stashed_units, byte_len);
					linda_shm_flush(&shm, 0, byte_len);
					ok = true;
				}
				linda_shm_close(&shm);
				if (ok) {
					linda_json_buf_append_cstr(&jb, "{\"ok\":true,\"shmPath\":");
					linda_json_buf_append_str(&jb, shm_path);
					linda_json_buf_append_cstr(&jb, ",\"shmBytes\":");
					linda_json_buf_append_u64(&jb, (uint64_t)byte_len);
					linda_json_buf_append_cstr(&jb, "}");
				}
			}
			free(stashed_units);
		}
		if (ok && !jb.error) {
			rpc->ok = true;
			rpc->result_json = jb.data;
			jb.data = NULL;
		} else {
			rpc->ok = false;
			rpc->err_code = 500;
			rpc->err_msg = _strdup("vbuf.fetchStream failed");
		}
	} else if (strcmp(rpc->method, "vbuf.destroy") == 0) {
		int64_t dh = 0;
		linda_json_as_i64(linda_json_obj_get(params, "docHandle"), &dh);
		if (dh > 0) vbuf_stash_clear_doc((int32_t)dh);
		bool ok = (dh > 0) ? browse_bridge_destroy((int32_t)dh) : false;
		linda_json_buf_append_cstr(&jb, "{\"ok\":");
		linda_json_buf_append_bool(&jb, ok);
		linda_json_buf_append_cstr(&jb, "}");
		rpc->ok = !jb.error;
		rpc->result_json = jb.data;
		jb.data = NULL;
	} else if (strcmp(rpc->method, "vbuf.activateNode") == 0) {
		int64_t dh = 0, nid = 0;
		linda_json_as_i64(linda_json_obj_get(params, "docHandle"), &dh);
		linda_json_as_i64(linda_json_obj_get(params, "nodeId"), &nid);
		char method_buf[32];
		method_buf[0] = '\0';
		bool ok = (dh > 0 && nid > 0)
			? browse_bridge_activate_node((int32_t)dh, (int32_t)nid, method_buf, sizeof(method_buf))
			: false;
		linda_json_buf_append_cstr(&jb, "{\"ok\":");
		linda_json_buf_append_bool(&jb, ok);
		linda_json_buf_append_cstr(&jb, ",\"method\":");
		linda_json_buf_append_str(&jb, method_buf);
		linda_json_buf_append_cstr(&jb, "}");
		rpc->ok = !jb.error;
		rpc->result_json = jb.data;
		jb.data = NULL;
	} else if (strcmp(rpc->method, "vbuf.setFocus") == 0) {
		int64_t dh = 0, nid = 0;
		linda_json_as_i64(linda_json_obj_get(params, "docHandle"), &dh);
		linda_json_as_i64(linda_json_obj_get(params, "nodeId"), &nid);
		bool ok = (dh > 0 && nid > 0) ? browse_bridge_set_focus((int32_t)dh, (int32_t)nid) : false;
		linda_json_buf_append_cstr(&jb, "{\"ok\":");
		linda_json_buf_append_bool(&jb, ok);
		linda_json_buf_append_cstr(&jb, "}");
		rpc->ok = !jb.error;
		rpc->result_json = jb.data;
		jb.data = NULL;
	} else if (strcmp(rpc->method, "vbuf.setSelection") == 0) {
		int64_t dh = 0, sid = 0, soff = 0, eid = 0, eoff = 0;
		linda_json_as_i64(linda_json_obj_get(params, "docHandle"), &dh);
		linda_json_as_i64(linda_json_obj_get(params, "startId"), &sid);
		linda_json_as_i64(linda_json_obj_get(params, "startOffset"), &soff);
		linda_json_as_i64(linda_json_obj_get(params, "endId"), &eid);
		linda_json_as_i64(linda_json_obj_get(params, "endOffset"), &eoff);
		bool ok = (dh > 0 && sid > 0 && eid > 0)
			? browse_bridge_set_selection(
				  (int32_t)dh, (int32_t)sid, (int32_t)soff, (int32_t)eid, (int32_t)eoff
			  )
			: false;
		linda_json_buf_append_cstr(&jb, "{\"ok\":");
		linda_json_buf_append_bool(&jb, ok);
		linda_json_buf_append_cstr(&jb, "}");
		rpc->ok = !jb.error;
		rpc->result_json = jb.data;
		jb.data = NULL;
	} else if (strcmp(rpc->method, "vbuf.scrollToNode") == 0) {
		int64_t dh = 0, nid = 0;
		linda_json_as_i64(linda_json_obj_get(params, "docHandle"), &dh);
		linda_json_as_i64(linda_json_obj_get(params, "nodeId"), &nid);
		bool ok = (dh > 0 && nid > 0) ? browse_bridge_scroll_to_node((int32_t)dh, (int32_t)nid) : false;
		linda_json_buf_append_cstr(&jb, "{\"ok\":");
		linda_json_buf_append_bool(&jb, ok);
		linda_json_buf_append_cstr(&jb, "}");
		rpc->ok = !jb.error;
		rpc->result_json = jb.data;
		jb.data = NULL;
	} else if (strcmp(rpc->method, "vbuf.setValue") == 0) {
		int64_t dh = 0, nid = 0;
		const char *val = NULL;
		size_t vlen = 0;
		linda_json_as_i64(linda_json_obj_get(params, "docHandle"), &dh);
		linda_json_as_i64(linda_json_obj_get(params, "nodeId"), &nid);
		linda_json_as_str(linda_json_obj_get(params, "value"), &val, &vlen);
		bool ok = false;
		if (dh > 0 && nid > 0 && val) {
			wchar_t *wval = NULL;
			if (linda_utf8_to_utf16(val, &wval, NULL) && wval) {
				ok = browse_bridge_set_value((int32_t)dh, (int32_t)nid, wval);
				free(wval);
			}
		}
		linda_json_buf_append_cstr(&jb, "{\"ok\":");
		linda_json_buf_append_bool(&jb, ok);
		linda_json_buf_append_cstr(&jb, "}");
		rpc->ok = !jb.error;
		rpc->result_json = jb.data;
		jb.data = NULL;
	} else if (strcmp(rpc->method, "vbuf.getObject") == 0) {
		int64_t dh = 0, nid = 0;
		linda_json_as_i64(linda_json_obj_get(params, "docHandle"), &dh);
		linda_json_as_i64(linda_json_obj_get(params, "nodeId"), &nid);
		linda_vbuf_result_t res;
		memset(&res, 0, sizeof(res));
		bool got = (dh > 0 && nid > 0) ? browse_bridge_get_object((int32_t)dh, (int32_t)nid, &res) : false;
		if (got && res.ok && res.has_snap) {
			char vb_id[BRIDGE_ID_MAX];
			snprintf(vb_id, sizeof(vb_id), "vb:%d:%d", (int)dh, (int)nid);
			bridge_snapshot_t snap;
			vbuf_wire_snap_to_bridge_snap(&res.snap, vb_id, &snap);
			if (res.provider_lres != 0) {
				char mat_id[BRIDGE_ID_MAX];
				if (vbuf_materialize_sync(
						(HWND)(uintptr_t)res.snap.hwnd,
						res.provider_kind,
						res.provider_lres,
						res.provider_child_id,
						mat_id,
						sizeof(mat_id)
					) &&
					mat_id[0]) {
					snprintf(snap.id, sizeof(snap.id), "%s", mat_id);
				}
			}
			linda_json_buf_append_cstr(&jb, "{\"ok\":true,\"snapshot\":");
			bridge_snapshot_to_json(&snap, &jb);
			linda_json_buf_append_cstr(&jb, "}");
		} else {
			if (res.provider_lres != 0) {
				vbuf_discard_provider_lres(res.provider_kind, res.provider_lres);
			}
			linda_json_buf_append_cstr(&jb, "{\"ok\":false,\"snapshot\":null}");
		}
		if (res.units) free(res.units);
		rpc->ok = !jb.error;
		rpc->result_json = jb.data;
		jb.data = NULL;
	} else if (strcmp(rpc->method, "vbuf.getFocusNode") == 0) {
		int64_t dh = 0;
		linda_json_as_i64(linda_json_obj_get(params, "docHandle"), &dh);
		int32_t nid = 0;
		bool ok = (dh > 0) ? browse_bridge_get_focus_node((int32_t)dh, &nid) : false;
		linda_json_buf_append_cstr(&jb, "{\"ok\":");
		linda_json_buf_append_bool(&jb, ok);
		linda_json_buf_append_cstr(&jb, ",\"nodeId\":");
		linda_json_buf_append_i64(&jb, nid);
		linda_json_buf_append_cstr(&jb, "}");
		rpc->ok = !jb.error;
		rpc->result_json = jb.data;
		jb.data = NULL;
	} else if (strcmp(rpc->method, "vbuf.getNodeId") == 0) {
		int64_t dh = 0;
		uint64_t hw = 0;
		const char *obj_str = NULL;
		size_t obj_len = 0;
		linda_json_as_i64(linda_json_obj_get(params, "docHandle"), &dh);
		linda_json_as_u64(linda_json_obj_get(params, "hwnd"), &hw);
		linda_json_as_str(linda_json_obj_get(params, "objectId"), &obj_str, &obj_len);
		int32_t nid = 0;
		bool ok = false;
		if (dh > 0) {
			if (!obj_str || !obj_str[0]) {
				ok = browse_bridge_get_focus_node((int32_t)dh, &nid);
			} else if (strncmp(obj_str, "vb:", 3) == 0) {
				int32_t pdh = 0, pnid = 0;
				if (vbuf_parse_vb_id(obj_str, &pdh, &pnid) && pdh == (int32_t)dh && pnid > 0) {
					linda_vbuf_result_t obj_res;
					memset(&obj_res, 0, sizeof(obj_res));
					if (browse_bridge_get_object((int32_t)dh, pnid, &obj_res) && obj_res.ok) {
						nid = pnid;
						ok = true;
					}
					if (obj_res.provider_lres != 0) {
						vbuf_discard_provider_lres(obj_res.provider_kind, obj_res.provider_lres);
					}
					if (obj_res.units) free(obj_res.units);
				}
			} else if (g_sink_hwnd && IsWindow(g_sink_hwnd)) {
				ok = vbuf_resolve_obj_sync((int32_t)dh, (HWND)(uintptr_t)hw, obj_str, &nid);
			}
		}
		linda_json_buf_append_cstr(&jb, "{\"ok\":");
		linda_json_buf_append_bool(&jb, ok);
		linda_json_buf_append_cstr(&jb, ",\"nodeId\":");
		linda_json_buf_append_i64(&jb, nid);
		linda_json_buf_append_cstr(&jb, "}");
		rpc->ok = !jb.error;
		rpc->result_json = jb.data;
		jb.data = NULL;
	} else {
		rpc->ok = false;
		rpc->err_code = 404;
		rpc->err_msg = _strdup("Unknown vbuf method");
	}

	linda_json_buf_free(&jb);
	linda_json_free(params);
}

static LRESULT CALLBACK vbuf_wnd_proc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
	if (msg == WM_CREATE) {
		SetTimer(hwnd, 1, 50, NULL);
		return 0;
	}
	if (msg == WM_TIMER && wParam == 1) {
		browse_bridge_poll_mutations(vbuf_emit_update_cb, vbuf_emit_destroy_cb);
		return 0;
	}
	if (msg == WM_LINDA_VBUF_RPC && lParam != 0) {
		pending_rpc_t *rpc = (pending_rpc_t *)lParam;
		handle_vbuf_rpc_on_sta(rpc);
		if (g_ipc_client) {
			linda_ipc_send_response(
				g_ipc_client,
				rpc->id,
				rpc->ok,
				rpc->result_json ? rpc->result_json : "null",
				rpc->err_code,
				rpc->err_msg ? rpc->err_msg : "Request failed"
			);
		}
		pending_rpc_release(rpc);
		return 0;
	}
	if (msg == WM_LINDA_VBUF_DESTROY && lParam > 0) {
		int32_t dh = (int32_t)lParam;
		vbuf_stash_clear_doc(dh);
		browse_bridge_destroy(dh);
		return 0;
	}
	if (msg == WM_COPYDATA && lParam != 0) {
		const COPYDATASTRUCT *cds = (const COPYDATASTRUCT *)lParam;
		if (cds->dwData == LINDA_COPYDATA_VBUF_REPLY) {
			vbuf_on_copydata_reply(cds);
			return 1;
		}
		if (cds->dwData == LINDA_COPYDATA_VBUF_EVENT &&
			cds->cbData == sizeof(linda_vbuf_copydata_event_t) && cds->lpData) {
			const linda_vbuf_copydata_event_t *ev = (const linda_vbuf_copydata_event_t *)cds->lpData;
			if (ev->kind == 1) {
				browse_bridge_mark_remote_dirty(ev->doc_handle, ev->node_id);
			}
			return 1;
		}
		return 0;
	}
	if (msg == WM_DESTROY) {
		KillTimer(hwnd, 1);
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wParam, lParam);
}

static DWORD WINAPI vbuf_thread_proc(LPVOID param) {
	HINSTANCE hinst = (HINSTANCE)param;
	HRESULT hr = CoInitializeEx(NULL, COINIT_APARTMENTTHREADED);
	WNDCLASSEXW wc;
	memset(&wc, 0, sizeof(wc));
	wc.cbSize = sizeof(wc);
	wc.lpfnWndProc = vbuf_wnd_proc;
	wc.hInstance = hinst;
	wc.lpszClassName = LINDA_VBUF_SINK_WINDOW_CLASS;
	RegisterClassExW(&wc);

	g_vbuf_sink_hwnd = CreateWindowExW(
		WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
		LINDA_VBUF_SINK_WINDOW_CLASS,
		L"",
		WS_POPUP,
		0, 0, 0, 0,
		NULL, NULL, hinst, NULL
	);
	if (g_vbuf_ready_event) {
		SetEvent(g_vbuf_ready_event);
	}
	MSG msg;
	while (GetMessageW(&msg, NULL, 0, 0) > 0) {
		TranslateMessage(&msg);
		DispatchMessageW(&msg);
	}
	if (g_vbuf_sink_hwnd) {
		MSG drain;
		while (PeekMessageW(&drain, g_vbuf_sink_hwnd, WM_LINDA_VBUF_RPC, WM_LINDA_VBUF_RPC, PM_REMOVE)) {
			pending_rpc_t *rpc = (pending_rpc_t *)drain.lParam;
			if (rpc) {
				if (g_ipc_client) {
					linda_ipc_send_response(
						g_ipc_client, rpc->id, false, "null", 503, "VBuf worker shutting down"
					);
				}
				pending_rpc_release(rpc);
			}
		}
		DestroyWindow(g_vbuf_sink_hwnd);
		g_vbuf_sink_hwnd = NULL;
	}
	vbuf_stash_clear_all();
	if (g_vbuf_reply_cs_init) {
		EnterCriticalSection(&g_vbuf_reply_cs);
		for (size_t i = 0; i < MAX_VBUF_SLOTS; ++i) {
			if (g_vbuf_replies[i].res.units) {
				free(g_vbuf_replies[i].res.units);
				g_vbuf_replies[i].res.units = NULL;
			}
		}
		LeaveCriticalSection(&g_vbuf_reply_cs);
	}
	if (SUCCEEDED(hr)) {
		CoUninitialize();
	}
	return 0;
}

static void handle_rpc_on_sta(pending_rpc_t *rpc) {
	linda_json_value_t *params = NULL;
	if (rpc->params_json && rpc->params_json[0]) {
		params = linda_json_parse(rpc->params_json, strlen(rpc->params_json));
	}
	linda_json_buf_t jb;
	linda_json_buf_init(&jb);

	if (strcmp(rpc->method, "a11y.getFocused") == 0) {
		bridge_snapshot_t snap;
		HWND fg = NULL;
		bool got = bridge_get_focused_snapshot(&snap, &fg);
		linda_json_buf_append_cstr(&jb, "{\"snapshot\":");
		if (got) {
			bridge_snapshot_to_json(&snap, &jb);
		} else {
			linda_json_buf_append_cstr(&jb, "null");
		}
		linda_json_buf_append_cstr(&jb, ",\"foregroundHwnd\":");
		linda_json_buf_append_u64(&jb, (uint64_t)(uintptr_t)fg);
		linda_json_buf_append_cstr(&jb, "}");
		rpc->ok = !jb.error;
		rpc->result_json = jb.data;
		jb.data = NULL;
	} else if (strcmp(rpc->method, "a11y.getRoot") == 0) {
		uint64_t hw = 0;
		bool fg_mode = false;
		linda_json_as_u64(linda_json_obj_get(params, "hwnd"), &hw);
		linda_json_as_bool(linda_json_obj_get(params, "foreground"), &fg_mode);
		HWND target = hw ? (HWND)(uintptr_t)hw : NULL;
		if (fg_mode || !target) {
			HWND live_fg = GetForegroundWindow();
			if (live_fg && IsWindow(live_fg)) {
				target = live_fg;
			}
			HWND eff = events_resolve_effective_foreground(target);
			if (eff && IsWindow(eff)) {
				target = eff;
			}
			if (target && IsWindow(target)) {
				DWORD tid = GetWindowThreadProcessId(target, NULL);
				GUITHREADINFO gti;
				memset(&gti, 0, sizeof(gti));
				gti.cbSize = sizeof(gti);
				if (tid && GetGUIThreadInfo(tid, &gti) && gti.hwndFocus && IsWindow(gti.hwndFocus)) {
					HWND focus_root = events_resolve_effective_foreground(gti.hwndFocus);
					if (events_is_activatable_foreground_root(focus_root) &&
						(IsWindowEnabled(focus_root) || !IsWindowEnabled(target))) {
						target = focus_root;
					}
				}
			}
		} else {
			HWND eff = events_resolve_effective_foreground(target);
			if (eff && IsWindow(eff)) {
				target = eff;
			}
		}
		if (target == GetDesktopWindow()) {
			target = NULL;
		} else if (target && IsWindow(target)) {
			wchar_t cls[32];
			cls[0] = L'\0';
			if (GetClassNameW(target, cls, 32) > 0 && wcscmp(cls, L"#32769") == 0) {
				target = NULL;
			}
		}
		bridge_snapshot_t snap;
		bool got = (target && IsWindow(target))
			? bridge_resolve_hwnd_snapshot(target, OBJID_CLIENT, 0, &snap)
			: false;
		if (got && strcmp(snap.api, "uia") == 0 && target && IsWindow(target)) {
			wchar_t title[BRIDGE_NAME_MAX];
			title[0] = L'\0';
			GetWindowTextW(target, title, BRIDGE_NAME_MAX);
			if (title[0] && wcscmp(snap.name, title) != 0) {
				bridge_snapshot_t win_snap;
				if (bridge_resolve_hwnd_snapshot(target, OBJID_WINDOW, 0, &win_snap)) {
					snap = win_snap;
				}
			}
		}
		linda_json_buf_append_cstr(&jb, "{\"snapshot\":");
		if (got) {
			bridge_snapshot_to_json(&snap, &jb);
		} else {
			linda_json_buf_append_cstr(&jb, "null");
		}
		linda_json_buf_append_cstr(&jb, "}");
		rpc->ok = !jb.error;
		rpc->result_json = jb.data;
		jb.data = NULL;
	} else if (strcmp(rpc->method, "a11y.getObjectProps") == 0) {
		const char *id = NULL;
		size_t id_len = 0;
		linda_json_as_str(linda_json_obj_get(params, "id"), &id, &id_len);
		bridge_snapshot_t snap;
		if (id && bridge_resolve_id_snapshot(id, &snap)) {
			linda_json_buf_append_cstr(&jb, "{\"snapshot\":");
			bridge_snapshot_to_json(&snap, &jb);
			linda_json_buf_append_cstr(&jb, "}");
			rpc->ok = !jb.error;
			rpc->result_json = jb.data;
			jb.data = NULL;
		} else {
			rpc->ok = false;
			rpc->err_code = 404;
			rpc->err_msg = _strdup("Object not found");
		}
	} else if (strcmp(rpc->method, "a11y.navigate") == 0) {
		const char *id = NULL;
		const char *dir = NULL;
		size_t l1 = 0, l2 = 0;
		linda_json_as_str(linda_json_obj_get(params, "id"), &id, &l1);
		linda_json_as_str(linda_json_obj_get(params, "direction"), &dir, &l2);
		bridge_snapshot_t snap;
		bool got = false;
		if (id && dir) {
			bridge_cached_obj_t *cached = obj_cache_find(id);
			if (!cached) {
				bridge_snapshot_t tmp;
				if (bridge_resolve_id_snapshot(id, &tmp)) {
					cached = obj_cache_find(tmp.id);
				}
			}
			if (cached) {
				if (cached->kind == OBJ_KIND_MENU) {
					if ((strcmp(dir, "parent") == 0 || strcmp(dir, "simpleParent") == 0) &&
						cached->hwnd && IsWindow(cached->hwnd)) {
						got = bridge_resolve_hwnd_snapshot(cached->hwnd, OBJID_WINDOW, 0, &snap);
					}
				} else if (cached->kind == OBJ_KIND_UIA) {
					got = uia_navigate(cached, dir, &snap);
				} else if (cached->kind == OBJ_KIND_MSAA) {
					got = msaa_navigate(cached, dir, &snap);
				} else {
					got = win32_navigate(cached, dir, &snap);
				}
			}
		}
		linda_json_buf_append_cstr(&jb, "{\"snapshot\":");
		if (got) {
			bridge_snapshot_to_json(&snap, &jb);
		} else {
			linda_json_buf_append_cstr(&jb, "null");
		}
		linda_json_buf_append_cstr(&jb, "}");
		rpc->ok = !jb.error;
		rpc->result_json = jb.data;
		jb.data = NULL;
	} else if (strcmp(rpc->method, "a11y.doAction") == 0) {
		const char *id = NULL;
		const char *aname = NULL;
		size_t l1 = 0, l2 = 0;
		int64_t aidx = 0;
		linda_json_as_str(linda_json_obj_get(params, "id"), &id, &l1);
		linda_json_as_i64(linda_json_obj_get(params, "actionIndex"), &aidx);
		linda_json_as_str(linda_json_obj_get(params, "actionName"), &aname, &l2);
		bool ok = false;
		int32_t vb_dh = 0, vb_nid = 0;
		if (vbuf_parse_vb_id(id, &vb_dh, &vb_nid)) {
			char method_buf[32];
			ok = browse_bridge_activate_node(vb_dh, vb_nid, method_buf, sizeof(method_buf));
		} else {
			bridge_cached_obj_t *cached = id ? obj_cache_find(id) : NULL;
			if (!cached && id) {
				bridge_snapshot_t tmp;
				if (bridge_resolve_id_snapshot(id, &tmp)) cached = obj_cache_find(tmp.id);
			}
			if (cached) {
				if (cached->kind == OBJ_KIND_UIA) ok = uia_do_action(cached, (int32_t)aidx, aname);
				else if (cached->kind == OBJ_KIND_MSAA) ok = msaa_do_action(cached, (int32_t)aidx);
				else ok = win32_do_action(cached, (int32_t)aidx, aname);
			}
		}
		linda_json_buf_append_cstr(&jb, "{\"ok\":");
		linda_json_buf_append_bool(&jb, ok);
		linda_json_buf_append_cstr(&jb, "}");
		rpc->ok = !jb.error;
		rpc->result_json = jb.data;
		jb.data = NULL;
	} else if (strcmp(rpc->method, "a11y.setValue") == 0) {
		const char *id = NULL;
		const char *val = NULL;
		size_t l1 = 0, l2 = 0;
		linda_json_as_str(linda_json_obj_get(params, "id"), &id, &l1);
		linda_json_as_str(linda_json_obj_get(params, "value"), &val, &l2);
		bool ok = false;
		int32_t vb_dh = 0, vb_nid = 0;
		if (val && vbuf_parse_vb_id(id, &vb_dh, &vb_nid)) {
			wchar_t *wval = NULL;
			if (linda_utf8_to_utf16(val, &wval, NULL) && wval) {
				ok = browse_bridge_set_value(vb_dh, vb_nid, wval);
				free(wval);
			}
		} else {
			bridge_cached_obj_t *cached = id ? obj_cache_find(id) : NULL;
			if (!cached && id) {
				bridge_snapshot_t tmp;
				if (bridge_resolve_id_snapshot(id, &tmp)) cached = obj_cache_find(tmp.id);
			}
			if (cached && val) {
				wchar_t *wval = NULL;
				if (linda_utf8_to_utf16(val, &wval, NULL) && wval) {
					if (cached->kind == OBJ_KIND_UIA) ok = uia_set_value(cached, wval);
					else if (cached->kind == OBJ_KIND_MSAA) ok = msaa_set_value(cached, wval);
					else ok = win32_set_value(cached, wval);
					free(wval);
				}
			}
		}
		linda_json_buf_append_cstr(&jb, "{\"ok\":");
		linda_json_buf_append_bool(&jb, ok);
		linda_json_buf_append_cstr(&jb, "}");
		rpc->ok = !jb.error;
		rpc->result_json = jb.data;
		jb.data = NULL;
	} else if (strcmp(rpc->method, "a11y.setFocus") == 0) {
		const char *id = NULL;
		size_t l1 = 0;
		linda_json_as_str(linda_json_obj_get(params, "id"), &id, &l1);
		bool ok = false;
		int32_t vb_dh = 0, vb_nid = 0;
		if (vbuf_parse_vb_id(id, &vb_dh, &vb_nid)) {
			ok = browse_bridge_set_focus(vb_dh, vb_nid);
		} else {
			bridge_cached_obj_t *cached = id ? obj_cache_find(id) : NULL;
			if (!cached && id) {
				bridge_snapshot_t tmp;
				if (bridge_resolve_id_snapshot(id, &tmp)) cached = obj_cache_find(tmp.id);
			}
			if (cached) {
				if (cached->kind == OBJ_KIND_UIA) ok = uia_set_focus(cached);
				else if (cached->kind == OBJ_KIND_MSAA) ok = msaa_set_focus(cached);
				else ok = win32_set_focus(cached);
			}
		}
		linda_json_buf_append_cstr(&jb, "{\"ok\":");
		linda_json_buf_append_bool(&jb, ok);
		linda_json_buf_append_cstr(&jb, "}");
		rpc->ok = !jb.error;
		rpc->result_json = jb.data;
		jb.data = NULL;
	} else if (strcmp(rpc->method, "a11y.hitTest") == 0) {
		int64_t x = 0, y = 0;
		uint64_t hw = 0;
		linda_json_as_i64(linda_json_obj_get(params, "x"), &x);
		linda_json_as_i64(linda_json_obj_get(params, "y"), &y);
		linda_json_as_u64(linda_json_obj_get(params, "hwnd"), &hw);
		HWND target = hw ? (HWND)(uintptr_t)hw : WindowFromPoint((POINT){(LONG)x, (LONG)y});
		bridge_snapshot_t snap;
		bool got = false;
		if (target && IsWindow(target)) {
			if (!win32_is_known_control(target)) {
				got = uia_hit_test_provider(target, (int32_t)x, (int32_t)y, &snap);
			}
			if (!got) {
				got = msaa_hit_test(target, (int32_t)x, (int32_t)y, &snap);
				if (got && !win32_is_known_control(target) && is_unnamed_generic_msaa_pane(&snap)) {
					bridge_snapshot_t uia_snap;
					if (uia_hit_test_element_non_stub(target, (int32_t)x, (int32_t)y, &uia_snap)) {
						snap = uia_snap;
					}
				}
			}
			if (!got && !win32_is_known_control(target)) {
				got = uia_hit_test_element_non_stub(target, (int32_t)x, (int32_t)y, &snap);
			}
		}
		linda_json_buf_append_cstr(&jb, "{\"snapshot\":");
		if (got) {
			bridge_snapshot_to_json(&snap, &jb);
		} else {
			linda_json_buf_append_cstr(&jb, "null");
		}
		linda_json_buf_append_cstr(&jb, "}");
		rpc->ok = !jb.error;
		rpc->result_json = jb.data;
		jb.data = NULL;
	} else if (strcmp(rpc->method, "a11y.textInfoOp") == 0) {
		const char *id = NULL;
		const char *op = NULL;
		size_t l1 = 0, l2 = 0;
		linda_json_as_str(linda_json_obj_get(params, "id"), &id, &l1);
		linda_json_as_str(linda_json_obj_get(params, "op"), &op, &l2);
		bridge_cached_obj_t *cached = id ? obj_cache_find(id) : NULL;
		if (!cached && id) {
			bridge_snapshot_t tmp;
			if (bridge_resolve_id_snapshot(id, &tmp)) cached = obj_cache_find(tmp.id);
		}
		if (cached && op) {
			rpc->ok = text_handle_op(cached, op, params, &jb, &rpc->err_code, &rpc->err_msg);
			if (rpc->ok && !jb.error) {
				rpc->result_json = jb.data;
				jb.data = NULL;
			}
		} else {
			rpc->ok = false;
			rpc->err_code = 404;
			rpc->err_msg = _strdup("Object not found for textInfoOp");
		}
	} else {
		rpc->ok = false;
		rpc->err_code = 404;
		rpc->err_msg = _strdup("Unknown method");
	}

	linda_json_buf_free(&jb);
	linda_json_free(params);
}

static void on_ipc_event(void *user_data, const char *method, const char *params_json) {
	(void)user_data;
	if (!method) {
		return;
	}
	if (strcmp(method, "vbuf.destroy") == 0) {
		int64_t dh = 0;
		if (params_json && params_json[0]) {
			linda_json_value_t *p = linda_json_parse(params_json, strlen(params_json));
			if (p) {
				linda_json_as_i64(linda_json_obj_get(p, "docHandle"), &dh);
				linda_json_free(p);
			}
		}
		if (dh > 0 && g_vbuf_sink_hwnd && IsWindow(g_vbuf_sink_hwnd)) {
			PostMessageW(g_vbuf_sink_hwnd, WM_LINDA_VBUF_DESTROY, 0, (LPARAM)dh);
		}
	}
}

static DWORD WINAPI rpc_pull_thread_proc(LPVOID param) {
	(void)param;
	while (InterlockedCompareExchange(&g_rpc_stop, 0, 0) == 0) {
		uint64_t id = 0;
		char *method = NULL;
		char *params_json = NULL;
		linda_ipc_err_t err = linda_ipc_pull_request(g_ipc_client, 100, &id, &method, &params_json);
		if (err == LINDA_IPC_ERR_TIMEOUT) {
			continue;
		}
		if (err != LINDA_IPC_OK) {
			linda_ipc_free(method);
			linda_ipc_free(params_json);
			break;
		}

		bool is_vbuf = (method && strncmp(method, "vbuf.", 5) == 0);
		HWND target_hwnd = is_vbuf ? g_vbuf_sink_hwnd : g_sink_hwnd;
		UINT post_msg = is_vbuf ? WM_LINDA_VBUF_RPC : WM_LINDA_RPC;
		if (!target_hwnd || !IsWindow(target_hwnd)) {
			linda_ipc_send_response(g_ipc_client, id, false, "null", 503, "Bridge shutting down");
			linda_ipc_free(method);
			linda_ipc_free(params_json);
			continue;
		}

		pending_rpc_t *rpc = (pending_rpc_t *)calloc(1, sizeof(pending_rpc_t));
		if (!rpc) {
			linda_ipc_send_response(g_ipc_client, id, false, "null", 500, "Out of memory");
			linda_ipc_free(method);
			linda_ipc_free(params_json);
			continue;
		}
		rpc->ref_count = 1;
		rpc->id = id;
		rpc->method = _strdup(method ? method : "");
		rpc->params_json = _strdup(params_json ? params_json : "{}");
		linda_ipc_free(method);
		linda_ipc_free(params_json);

		if (!rpc->method || !rpc->params_json || !PostMessageW(target_hwnd, post_msg, 0, (LPARAM)rpc)) {
			pending_rpc_release(rpc);
			linda_ipc_send_response(g_ipc_client, id, false, "null", 503, "STA dispatch failed");
		}
	}
	return 0;
}

static void on_ipc_disconnect(void *user_data) {
	(void)user_data;
	InterlockedExchange(&g_rpc_stop, 1);
	if (g_sta_thread_id) {
		PostThreadMessageW(g_sta_thread_id, WM_QUIT, 0, 0);
	}
}

static LRESULT CALLBACK sink_wnd_proc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
	if (msg == WM_LINDA_RPC && lParam != 0) {
		pending_rpc_t *rpc = (pending_rpc_t *)lParam;
		handle_rpc_on_sta(rpc);
		if (g_ipc_client) {
			linda_ipc_send_response(
				g_ipc_client,
				rpc->id,
				rpc->ok,
				rpc->result_json ? rpc->result_json : "null",
				rpc->err_code,
				rpc->err_msg ? rpc->err_msg : "Request failed"
			);
		}
		pending_rpc_release(rpc);
		return 0;
	}
	if (msg == WM_LINDA_UIA_REPLY) {
		bridge_on_uia_reply((uint32_t)wParam, (LRESULT)lParam);
		return 1;
	}
	if (msg == WM_LINDA_DISCARD_UIA_LRES) {
		uia_discard_lres((int64_t)lParam);
		return 0;
	}
	if (msg == WM_LINDA_ENSURE_HOOK) {
		return bridge_ensure_thread_hooked((DWORD)wParam, (uint32_t)lParam) ? 1 : 0;
	}
	if (msg == WM_LINDA_VBUF_MATERIALIZE && lParam != 0) {
		vbuf_materialize_req_t *mreq = (vbuf_materialize_req_t *)lParam;
		if (InterlockedCompareExchange(&mreq->state, 0, 0) == 0) {
			vbuf_materialize_exec_on_sta(mreq);
		} else if (mreq->provider_lres != 0) {
			vbuf_discard_provider_lres(mreq->provider_kind, mreq->provider_lres);
			mreq->provider_lres = 0;
		}
		InterlockedCompareExchange(&mreq->state, 1, 0);
		if (mreq->done_event) {
			SetEvent(mreq->done_event);
		}
		vbuf_materialize_req_release(mreq);
		return 1;
	}
	if (msg == WM_LINDA_VBUF_RESOLVE_OBJ && lParam != 0) {
		vbuf_resolve_obj_req_t *rreq = (vbuf_resolve_obj_req_t *)lParam;
		if (InterlockedCompareExchange(&rreq->state, 0, 0) == 0) {
			bridge_cached_obj_t *cached = obj_cache_find(rreq->object_id);
			if (!cached && strncmp(rreq->object_id, "w:", 2) == 0) {
				char copy[BRIDGE_ID_MAX];
				snprintf(copy, sizeof(copy), "%s", rreq->object_id + 2);
				char *c1 = strchr(copy, ':');
				char *c2 = c1 ? strchr(c1 + 1, ':') : NULL;
				if (c1 && c2) {
					*c1 = '\0';
					*c2 = '\0';
					uint64_t hw = 0;
					if (bridge_parse_hex64(copy, &hw) && hw && IsWindow((HWND)(uintptr_t)hw)) {
						LONG oid = strtol(c1 + 1, NULL, 10);
						LONG cid = strtol(c2 + 1, NULL, 10);
						rreq->target_hwnd = (HWND)(uintptr_t)hw;
						rreq->child_id = (int32_t)cid;
						if (oid == OBJID_CLIENT && cid == 0) {
							rreq->provider_kind = 3;
						} else {
							rreq->provider_kind = 2;
						}
						rreq->ok = true;
					}
				}
			} else if (cached) {
				/* The calls below pump messages, whose handlers may free the cache entry */
				bridge_cached_obj_t held;
				obj_cache_hold(&held, cached);
				rreq->target_hwnd = held.hwnd;
				if (held.kind == OBJ_KIND_UIA && held.uia_elem) {
					rreq->provider_kind = 1;
					if (held.uia_is_provider) {
						rreq->provider_lres = uia_marshal_cached_provider(&held);
						rreq->ok = (rreq->provider_lres != 0);
					} else {
						rreq->ok = uia_cached_stable_key(&held, rreq->stable_key, sizeof(rreq->stable_key));
					}
				} else if (held.kind == OBJ_KIND_MSAA && held.pacc) {
					rreq->provider_kind = 2;
					rreq->child_id = (int32_t)held.child_id;
					msaa_cached_unique_id_key(&held, rreq->stable_key, sizeof(rreq->stable_key));
					rreq->provider_lres = (int64_t)LresultFromObject(&IID_IAccessible, 0, (LPUNKNOWN)held.pacc);
					rreq->ok = (rreq->provider_lres != 0 || rreq->stable_key[0] != '\0');
				} else if (held.kind == OBJ_KIND_WIN32) {
					rreq->provider_kind = 3;
					rreq->child_id = (int32_t)held.child_id;
					rreq->ok = true;
				}
				obj_cache_drop(&held);
			}
		}
		if (InterlockedCompareExchange(&rreq->state, 1, 0) != 0 && rreq->provider_lres != 0) {
			vbuf_discard_provider_lres(rreq->provider_kind, rreq->provider_lres);
			rreq->provider_lres = 0;
		}
		if (rreq->done_event) {
			SetEvent(rreq->done_event);
		}
		vbuf_resolve_obj_req_release(rreq);
		return 1;
	}
	if (msg == WM_LINDA_HELPER32_READY) {
		g_helper32_hwnd = (HWND)wParam;
		g_helper32_win_pid = (DWORD)lParam;
		return 0;
	}
	if (msg == (WM_APP + 111)) {
		PostQuitMessage(0);
		return 0;
	}
	if (msg == WM_LINDA_DEFERRED_UIA_EV && lParam != 0) {
		linda_hook_uia_msg_t *ev = (linda_hook_uia_msg_t *)lParam;
		events_handle_hook_uia(ev);
		free(ev);
		return 0;
	}
	if (msg == WM_COPYDATA && lParam != 0) {
		const COPYDATASTRUCT *cds = (const COPYDATASTRUCT *)lParam;
		if (cds->dwData == LINDA_COPYDATA_MENU_EVENT &&
			cds->cbData == sizeof(linda_hook_menu_msg_t) && cds->lpData) {
			events_handle_hook_menu((const linda_hook_menu_msg_t *)cds->lpData);
			return 1;
		}
		if (cds->dwData == LINDA_COPYDATA_UIA_VALUE_REPLY &&
			cds->cbData == sizeof(linda_hook_uia_value_reply_t) && cds->lpData) {
			bridge_on_uia_value_reply((const linda_hook_uia_value_reply_t *)cds->lpData);
			return 1;
		}
		if (cds->dwData == LINDA_COPYDATA_VBUF_REPLY) {
			vbuf_on_copydata_reply(cds);
			return 1;
		}
		if (cds->dwData == LINDA_COPYDATA_UIA_EVENT &&
			cds->cbData == sizeof(linda_hook_uia_msg_t) && cds->lpData) {
			/* Defer cross-process UIA queries off WM_COPYDATA to avoid SMTO_BLOCK deadlocks */
			const linda_hook_uia_msg_t *src = (const linda_hook_uia_msg_t *)cds->lpData;
			linda_hook_uia_msg_t *copy = (linda_hook_uia_msg_t *)malloc(sizeof(linda_hook_uia_msg_t));
			if (copy) {
				memcpy(copy, src, sizeof(linda_hook_uia_msg_t));
				if (!PostMessageW(hwnd, WM_LINDA_DEFERRED_UIA_EV, 0, (LPARAM)copy)) {
					uia_discard_lres(copy->provider_lres);
					free(copy);
				}
			} else {
				uia_discard_lres(src->provider_lres);
			}
			return 1;
		}
		return 0;
	}
	return DefWindowProcW(hwnd, msg, wParam, lParam);
}

static void load_hook64_and_spawn_helper32(HWND sink) {
	wchar_t dir[MAX_PATH];
	DWORD n = GetModuleFileNameW(NULL, dir, MAX_PATH);
	if (n == 0 || n >= MAX_PATH) {
		return;
	}
	wchar_t *slash = wcsrchr(dir, L'\\');
	if (!slash) {
		return;
	}
	*(slash + 1) = L'\0';

	wchar_t dll_path[MAX_PATH];
	_snwprintf(dll_path, MAX_PATH, L"%slinda_hook64.dll", dir);
	dll_path[MAX_PATH - 1] = L'\0';
	g_hook64_mod = LoadLibraryW(dll_path);
	if (g_hook64_mod) {
		FARPROC p = GetProcAddress(g_hook64_mod, "LindaHookProc");
		memcpy(&g_hook64_proc, &p, sizeof(g_hook64_proc));
	}

	wchar_t h32_path[MAX_PATH];
	_snwprintf(h32_path, MAX_PATH, L"%slinda_wine_helper32.exe", dir);
	h32_path[MAX_PATH - 1] = L'\0';
	if (GetFileAttributesW(h32_path) != INVALID_FILE_ATTRIBUTES) {
		char sink_hex[20];
		bridge_fmt_hex64(sink_hex, sizeof(sink_hex), (uint64_t)(uintptr_t)sink);
		wchar_t wsink[24];
		for (size_t i = 0; sink_hex[i] && i < 23; ++i) {
			wsink[i] = (wchar_t)sink_hex[i];
			wsink[i + 1] = L'\0';
		}
		wchar_t cmd[MAX_PATH + 32];
		_snwprintf(cmd, MAX_PATH + 32, L"\"%ls\" %ls", h32_path, wsink);
		cmd[MAX_PATH + 31] = L'\0';
		STARTUPINFOW si;
		PROCESS_INFORMATION pi;
		memset(&si, 0, sizeof(si));
		memset(&pi, 0, sizeof(pi));
		si.cb = sizeof(si);
		if (CreateProcessW(h32_path, cmd, NULL, NULL, FALSE, CREATE_NO_WINDOW, NULL, NULL, &si, &pi)) {
			CloseHandle(pi.hThread);
			g_helper32_proc = pi.hProcess;
			g_helper32_win_pid = pi.dwProcessId;
			ULONGLONG deadline = GetTickCount64() + 2000;
			while (!g_helper32_hwnd && GetTickCount64() < deadline) {
				MSG m;
				while (PeekMessageW(&m, sink, WM_LINDA_HELPER32_READY, WM_LINDA_HELPER32_READY, PM_REMOVE)) {
					TranslateMessage(&m);
					DispatchMessageW(&m);
				}
				if (g_helper32_hwnd || WaitForSingleObject(g_helper32_proc, 10) == WAIT_OBJECT_0) {
					break;
				}
			}
		}
	}
}

static void spawn_sibling_ncalrpc_host(void) {
	wchar_t dir[MAX_PATH];
	DWORD n = GetModuleFileNameW(NULL, dir, MAX_PATH);
	if (n == 0 || n >= MAX_PATH) {
		return;
	}
	wchar_t *slash = wcsrchr(dir, L'\\');
	if (!slash) {
		return;
	}
	*(slash + 1) = L'\0';

	wchar_t host_path[MAX_PATH];
	_snwprintf(host_path, MAX_PATH, L"%slinda_ncalrpc_host64.exe", dir);
	host_path[MAX_PATH - 1] = L'\0';
	if (GetFileAttributesW(host_path) == INVALID_FILE_ATTRIBUTES) {
		return;
	}

	wchar_t cmd[MAX_PATH + 32];
	_snwprintf(cmd, MAX_PATH + 32, L"\"%ls\" --system", host_path);
	cmd[MAX_PATH + 31] = L'\0';
	STARTUPINFOW si;
	PROCESS_INFORMATION pi;
	memset(&si, 0, sizeof(si));
	memset(&pi, 0, sizeof(pi));
	si.cb = sizeof(si);
	if (CreateProcessW(host_path, cmd, NULL, NULL, FALSE, CREATE_NO_WINDOW, NULL, NULL, &si, &pi)) {
		CloseHandle(pi.hThread);
		CloseHandle(pi.hProcess);
	}
}

static int bridge_run(HINSTANCE hInstance) {
	HANDLE inst_mutex = CreateMutexW(NULL, FALSE, L"Local\\LindaWineBridgeInstance");
	if (inst_mutex && GetLastError() == ERROR_ALREADY_EXISTS) {
		CloseHandle(inst_mutex);
		return 0;
	}

	HRESULT hr_co = CoInitializeEx(NULL, COINIT_APARTMENTTHREADED);
	g_sta_thread_id = GetCurrentThreadId();
	g_self_win_pid = GetCurrentProcessId();
	g_self_linux_pid = read_self_linux_pid();
	g_msg_get_uia = RegisterWindowMessageW(LINDA_GET_UIA_MESSAGE_NAME);
	memset(g_hook64_slots, 0, sizeof(g_hook64_slots));
	memset(g_hook32_slots, 0, sizeof(g_hook32_slots));
	memset(g_uia_replies, 0, sizeof(g_uia_replies));

	obj_cache_init();
	uia_init();

	WNDCLASSEXW wc;
	memset(&wc, 0, sizeof(wc));
	wc.cbSize = sizeof(wc);
	wc.lpfnWndProc = sink_wnd_proc;
	wc.hInstance = hInstance;
	wc.lpszClassName = LINDA_SINK_WINDOW_CLASS;
	RegisterClassExW(&wc);

	/* Invisible top-level WS_POPUP window so FindWindowW works across processes without stealing focus */
	g_sink_hwnd = CreateWindowExW(
		WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
		LINDA_SINK_WINDOW_CLASS,
		L"",
		WS_POPUP,
		0, 0, 0, 0,
		NULL, NULL, hInstance, NULL
	);
	if (!g_sink_hwnd) {
		uia_shutdown();
		obj_cache_shutdown();
		if (SUCCEEDED(hr_co)) CoUninitialize();
		if (inst_mutex) CloseHandle(inst_mutex);
		return 1;
	}

	InitializeCriticalSection(&g_vbuf_reply_cs);
	InterlockedExchange(&g_vbuf_reply_cs_init, 1);

	g_vbuf_ready_event = CreateEventW(NULL, TRUE, FALSE, NULL);
	g_vbuf_thread = CreateThread(NULL, 0, vbuf_thread_proc, hInstance, 0, &g_vbuf_thread_id);
	if (g_vbuf_ready_event) {
		WaitForSingleObject(g_vbuf_ready_event, 3000);
	}
	{
		linda_browse_host_hooks_t bhooks;
		bhooks.send_copydata_req = vbuf_send_copydata_req;
		bhooks.send_event_to_sink = vbuf_send_event_to_sink;
		browse_set_host_hooks(&bhooks);
	}

	linda_ipc_endpoint_t ep;
	if (linda_ipc_discover(&ep) != LINDA_IPC_OK) {
		if (g_vbuf_thread_id) PostThreadMessageW(g_vbuf_thread_id, WM_QUIT, 0, 0);
		if (g_vbuf_thread) {
			WaitForSingleObject(g_vbuf_thread, 2000);
			CloseHandle(g_vbuf_thread);
			g_vbuf_thread = NULL;
		}
		if (g_vbuf_ready_event) {
			CloseHandle(g_vbuf_ready_event);
			g_vbuf_ready_event = NULL;
		}
		browse_bridge_shutdown();
		DestroyWindow(g_sink_hwnd);
		g_sink_hwnd = NULL;
		if (InterlockedCompareExchange(&g_vbuf_reply_cs_init, 0, 1) == 1) {
			DeleteCriticalSection(&g_vbuf_reply_cs);
		}
		uia_shutdown();
		obj_cache_shutdown();
		if (SUCCEEDED(hr_co)) CoUninitialize();
		if (inst_mutex) CloseHandle(inst_mutex);
		return 2;
	}
	linda_ipc_config_t cfg;
	memset(&cfg, 0, sizeof(cfg));
	cfg.exe_name = "linda_wine_bridge64.exe";
	cfg.connect_timeout_ms = 5000;
	cfg.on_event = on_ipc_event;
	cfg.on_request = NULL;
	cfg.on_disconnect = on_ipc_disconnect;

	if (linda_ipc_connect(&ep, &cfg, &g_ipc_client) != LINDA_IPC_OK) {
		if (g_vbuf_thread_id) PostThreadMessageW(g_vbuf_thread_id, WM_QUIT, 0, 0);
		if (g_vbuf_thread) {
			WaitForSingleObject(g_vbuf_thread, 2000);
			CloseHandle(g_vbuf_thread);
			g_vbuf_thread = NULL;
		}
		if (g_vbuf_ready_event) {
			CloseHandle(g_vbuf_ready_event);
			g_vbuf_ready_event = NULL;
		}
		browse_bridge_shutdown();
		DestroyWindow(g_sink_hwnd);
		g_sink_hwnd = NULL;
		if (InterlockedCompareExchange(&g_vbuf_reply_cs_init, 0, 1) == 1) {
			DeleteCriticalSection(&g_vbuf_reply_cs);
		}
		uia_shutdown();
		obj_cache_shutdown();
		if (SUCCEEDED(hr_co)) CoUninitialize();
		if (inst_mutex) CloseHandle(inst_mutex);
		return 3;
	}
	g_session_id = linda_ipc_session_id(g_ipc_client);

	/* Only spawn helper32 after IPC connects so an unreachable host never leaves an extra process. */
	load_hook64_and_spawn_helper32(g_sink_hwnd);

	g_rpc_stop = 0;
	g_rpc_pull_thread = CreateThread(NULL, 0, rpc_pull_thread_proc, NULL, 0, NULL);

	events_init();

	/* Announce bridgeReady with resolved Linux PID */
	{
		linda_json_buf_t jb;
		linda_json_buf_init(&jb);
		linda_json_buf_append_cstr(&jb, "{\"kind\":\"bridgeReady\",\"bridgeWinPid\":");
		linda_json_buf_append_u64(&jb, (uint64_t)g_self_win_pid);
		linda_json_buf_append_cstr(&jb, ",\"linuxPid\":");
		if (g_self_linux_pid) {
			linda_json_buf_append_u64(&jb, g_self_linux_pid);
		} else {
			linda_json_buf_append_cstr(&jb, "null");
		}
		linda_json_buf_append_cstr(&jb, "}");
		if (!jb.error) {
			linda_ipc_send_event(g_ipc_client, "a11y.event", jb.data);
		}
		linda_json_buf_free(&jb);
	}

	/* Emit initial foreground + focus state if a Wine window is already active */
	HWND init_fg = GetForegroundWindow();
	if (init_fg && IsWindow(init_fg)) {
		events_emit_foreground(init_fg);
		GUITHREADINFO gti;
		memset(&gti, 0, sizeof(gti));
		gti.cbSize = sizeof(gti);
		DWORD tid = GetWindowThreadProcessId(init_fg, NULL);
		if (tid && GetGUIThreadInfo(tid, &gti) && gti.hwndFocus && IsWindow(gti.hwndFocus)) {
			events_emit_focus_hwnd(gti.hwndFocus, OBJID_CLIENT, 0);
		}
	}

	if (g_sys_exit_event) {
		bool running = true;
		while (running) {
			MSG msg;
			while (PeekMessageW(&msg, NULL, 0, 0, PM_REMOVE)) {
				if (msg.message == WM_QUIT) {
					running = false;
					break;
				}
				TranslateMessage(&msg);
				DispatchMessageW(&msg);
			}
			if (!running) {
				break;
			}
			DWORD wr = MsgWaitForMultipleObjects(1, &g_sys_exit_event, FALSE, INFINITE, QS_ALLINPUT);
			if (wr == WAIT_OBJECT_0 || wr == WAIT_FAILED) {
				break;
			}
		}
	} else {
		MSG msg;
		while (GetMessageW(&msg, NULL, 0, 0) > 0) {
			TranslateMessage(&msg);
			DispatchMessageW(&msg);
		}
	}

	InterlockedExchange(&g_rpc_stop, 1);
	if (g_rpc_pull_thread) {
		WaitForSingleObject(g_rpc_pull_thread, 1000);
		CloseHandle(g_rpc_pull_thread);
		g_rpc_pull_thread = NULL;
	}
	events_shutdown();
	browse_bridge_shutdown();
	if (g_vbuf_thread_id) {
		PostThreadMessageW(g_vbuf_thread_id, WM_QUIT, 0, 0);
	}
	if (g_vbuf_thread) {
		WaitForSingleObject(g_vbuf_thread, 2000);
		CloseHandle(g_vbuf_thread);
		g_vbuf_thread = NULL;
	}
	if (g_vbuf_ready_event) {
		CloseHandle(g_vbuf_ready_event);
		g_vbuf_ready_event = NULL;
	}
	for (size_t i = 0; i < MAX_HOOK_TIDS; ++i) {
		clear_hook64_slot(i, true);
		clear_hook32_slot(i);
	}
	if (g_helper32_hwnd && IsWindow(g_helper32_hwnd)) {
		PostMessageW(g_helper32_hwnd, WM_CLOSE, 0, 0);
	}
	if (g_helper32_proc) {
		if (WaitForSingleObject(g_helper32_proc, 1000) == WAIT_TIMEOUT) {
			TerminateProcess(g_helper32_proc, 0);
		}
		CloseHandle(g_helper32_proc);
		g_helper32_proc = NULL;
	}
	if (g_hook64_mod) {
		FreeLibrary(g_hook64_mod);
		g_hook64_mod = NULL;
	}
	if (g_sink_hwnd) {
		MSG drain;
		while (PeekMessageW(&drain, g_sink_hwnd, WM_LINDA_RPC, WM_LINDA_RPC, PM_REMOVE)) {
			pending_rpc_t *rpc = (pending_rpc_t *)drain.lParam;
			if (rpc) {
				if (g_ipc_client) {
					linda_ipc_send_response(
						g_ipc_client, rpc->id, false, "null", 503, "Bridge shutting down"
					);
				}
				pending_rpc_release(rpc);
			}
		}
		while (PeekMessageW(&drain, g_sink_hwnd, WM_LINDA_DISCARD_UIA_LRES, WM_LINDA_DISCARD_UIA_LRES, PM_REMOVE)) {
			uia_discard_lres((int64_t)drain.lParam);
		}
		while (PeekMessageW(&drain, g_sink_hwnd, WM_LINDA_DEFERRED_UIA_EV, WM_LINDA_DEFERRED_UIA_EV, PM_REMOVE)) {
			linda_hook_uia_msg_t *ev = (linda_hook_uia_msg_t *)drain.lParam;
			if (ev) {
				uia_discard_lres(ev->provider_lres);
				free(ev);
			}
		}
		while (PeekMessageW(&drain, g_sink_hwnd, WM_LINDA_VBUF_MATERIALIZE, WM_LINDA_VBUF_MATERIALIZE, PM_REMOVE)) {
			vbuf_materialize_req_t *mreq = (vbuf_materialize_req_t *)drain.lParam;
			if (mreq) {
				if (mreq->provider_lres != 0) {
					vbuf_discard_provider_lres(mreq->provider_kind, mreq->provider_lres);
					mreq->provider_lres = 0;
				}
				InterlockedCompareExchange(&mreq->state, 1, 0);
				if (mreq->done_event) SetEvent(mreq->done_event);
				vbuf_materialize_req_release(mreq);
			}
		}
		while (PeekMessageW(&drain, g_sink_hwnd, WM_LINDA_VBUF_RESOLVE_OBJ, WM_LINDA_VBUF_RESOLVE_OBJ, PM_REMOVE)) {
			vbuf_resolve_obj_req_t *rreq = (vbuf_resolve_obj_req_t *)drain.lParam;
			if (rreq) {
				if (rreq->provider_lres != 0) {
					vbuf_discard_provider_lres(rreq->provider_kind, rreq->provider_lres);
					rreq->provider_lres = 0;
				}
				InterlockedCompareExchange(&rreq->state, 1, 0);
				if (rreq->done_event) SetEvent(rreq->done_event);
				vbuf_resolve_obj_req_release(rreq);
			}
		}
		DestroyWindow(g_sink_hwnd);
		g_sink_hwnd = NULL;
	}
	if (g_ipc_client) {
		linda_ipc_close(g_ipc_client);
		g_ipc_client = NULL;
	}
	if (InterlockedCompareExchange(&g_vbuf_reply_cs_init, 0, 1) == 1) {
		DeleteCriticalSection(&g_vbuf_reply_cs);
	}
	uia_shutdown();
	obj_cache_shutdown();
	if (SUCCEEDED(hr_co)) {
		CoUninitialize();
	}
	if (inst_mutex) {
		CloseHandle(inst_mutex);
	}
	return 0;
}

static HINSTANCE g_service_hinst = NULL;
static SERVICE_STATUS_HANDLE g_service_status_handle = NULL;
static SERVICE_STATUS g_service_status;

static void bridge_report_service_state(DWORD state, DWORD exit_code, DWORD wait_hint) {
	if (!g_service_status_handle) {
		return;
	}
	g_service_status.dwServiceType = SERVICE_WIN32_OWN_PROCESS;
	g_service_status.dwCurrentState = state;
	g_service_status.dwControlsAccepted =
		(state == SERVICE_START_PENDING) ? 0 : (SERVICE_ACCEPT_STOP | SERVICE_ACCEPT_SHUTDOWN);
	g_service_status.dwWin32ExitCode = exit_code;
	g_service_status.dwWaitHint = wait_hint;
	SetServiceStatus(g_service_status_handle, &g_service_status);
}

static void WINAPI bridge_service_ctrl_handler(DWORD ctrl) {
	if (ctrl == SERVICE_CONTROL_STOP || ctrl == SERVICE_CONTROL_SHUTDOWN) {
		bridge_report_service_state(SERVICE_STOP_PENDING, 0, 2000);
		if (g_sink_hwnd) {
			PostMessageW(g_sink_hwnd, WM_APP + 111, 0, 0);
		} else if (g_sta_thread_id) {
			PostThreadMessageW(g_sta_thread_id, WM_QUIT, 0, 0);
		}
	}
}

static void WINAPI bridge_service_main(DWORD argc, LPWSTR *argv) {
	(void)argc;
	(void)argv;
	g_service_status_handle = RegisterServiceCtrlHandlerW(L"LindaWineBridge", bridge_service_ctrl_handler);
	if (!g_service_status_handle) {
		return;
	}
	memset(&g_service_status, 0, sizeof(g_service_status));
	bridge_report_service_state(SERVICE_RUNNING, 0, 0);
	int rc = bridge_run(g_service_hinst ? g_service_hinst : GetModuleHandleW(NULL));
	bridge_report_service_state(SERVICE_STOPPED, (rc == 0) ? 0 : ERROR_SERVICE_SPECIFIC_ERROR, 0);
}

int WINAPI wWinMain(HINSTANCE hInstance, HINSTANCE hPrevInstance, LPWSTR lpCmdLine, int nCmdShow) {
	(void)hPrevInstance;
	(void)nCmdShow;
	bool service_mode = (lpCmdLine && wcsstr(lpCmdLine, L"--service") != NULL);
	bool system_mode = (lpCmdLine && wcsstr(lpCmdLine, L"--system") != NULL);
	bool with_ncalrpc = (lpCmdLine && wcsstr(lpCmdLine, L"--with-ncalrpc") != NULL);
	if (service_mode) {
		g_service_hinst = hInstance;
		static wchar_t svc_name[] = L"LindaWineBridge";
		SERVICE_TABLE_ENTRYW table[] = {
			{svc_name, bridge_service_main},
			{NULL, NULL},
		};
		if (StartServiceCtrlDispatcherW(table)) {
			return 0;
		}
		if (GetLastError() != ERROR_FAILED_SERVICE_CONTROLLER_CONNECT) {
			return 1;
		}
	}
	if (system_mode) {
		/* Mark as Wine system process before creating windows so Proton's launch wrapper
		 * and wineserver -w never wait on Linda once the game exits (issue #107). */
		g_sys_exit_event = linda_wine_make_process_system();
	}
	if (with_ncalrpc) {
		spawn_sibling_ncalrpc_host();
	}
	int rc = bridge_run(hInstance);
	if (g_sys_exit_event) {
		CloseHandle(g_sys_exit_event);
		g_sys_exit_event = NULL;
	}
	return rc;
}
