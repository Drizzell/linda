#include "bridge.h"
#include "browse.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifndef EVENT_OBJECT_LIVEREGIONCHANGED
#define EVENT_OBJECT_LIVEREGIONCHANGED 0x8019
#endif
#ifndef OBJID_TITLEBAR
#define OBJID_TITLEBAR ((LONG)0xFFFFFFFE)
#endif
#ifndef OBJID_VSCROLL
#define OBJID_VSCROLL ((LONG)0xFFFFFFFB)
#endif
#ifndef OBJID_HSCROLL
#define OBJID_HSCROLL ((LONG)0xFFFFFFFA)
#endif
#ifndef OBJID_SIZEGRIP
#define OBJID_SIZEGRIP ((LONG)0xFFFFFFF9)
#endif
#ifndef OBJID_CURSOR
#define OBJID_CURSOR ((LONG)0xFFFFFFF7)
#endif
#ifndef OBJID_SOUND
#define OBJID_SOUND ((LONG)0xFFFFFFF5)
#endif

/* IA2 event IDs */
#define LINDA_IA2_EVENT_ACTIVE_DESCENDANT_CHANGED 0x0101
#define LINDA_IA2_EVENT_DOCUMENT_LOAD_COMPLETE 0x0105
#define LINDA_IA2_EVENT_TEXT_CARET_MOVED 0x011B
#define LINDA_IA2_EVENT_TEXT_INSERTED 0x011E
#define LINDA_IA2_EVENT_TEXT_REMOVED 0x011F

static HWINEVENTHOOK g_win_event_hook = NULL;
static HWND g_last_fg_hwnd = NULL;
static HWND g_last_focus_hwnd = NULL;
static LONG g_last_focus_obj_id = 0;
static LONG g_last_focus_child_id = 0;
static ULONGLONG g_last_focus_tick = 0;
static char g_last_emitted_focus_id[BRIDGE_ID_MAX] = "";
static wchar_t g_last_emitted_focus_name[BRIDGE_NAME_MAX] = L"";
static wchar_t g_last_emitted_focus_value[BRIDGE_VALUE_MAX] = L"";
static ULONGLONG g_last_emitted_focus_tick = 0;
static char g_active_menu_id[BRIDGE_ID_MAX] = "";
static DWORD g_active_menu_pid = 0;
static HWND g_caret_probe_hwnd = NULL;

void events_set_caret_probe_hwnd(HWND hwnd) {
	g_caret_probe_hwnd = hwnd;
}

static void emit_snapshot_event(const char *method, const char *kind, const bridge_snapshot_t *snap) {
	if (!g_ipc_client || !linda_ipc_is_connected(g_ipc_client) || !snap) {
		return;
	}
	linda_json_buf_t jb;
	linda_json_buf_init(&jb);
	if (strcmp(method, "a11y.focus") == 0) {
		linda_json_buf_append_cstr(&jb, "{\"snapshot\":");
		bridge_snapshot_to_json(snap, &jb);
		linda_json_buf_append_cstr(&jb, "}");
	} else {
		linda_json_buf_append_cstr(&jb, "{\"kind\":");
		linda_json_buf_append_str(&jb, kind ? kind : "event");
		linda_json_buf_append_cstr(&jb, ",\"hwnd\":");
		linda_json_buf_append_u64(&jb, snap->hwnd);
		linda_json_buf_append_cstr(&jb, ",\"id\":");
		linda_json_buf_append_str(&jb, snap->id);
		linda_json_buf_append_cstr(&jb, ",\"winPid\":");
		linda_json_buf_append_u64(&jb, snap->win_pid);
		linda_json_buf_append_cstr(&jb, ",\"snapshot\":");
		bridge_snapshot_to_json(snap, &jb);
		linda_json_buf_append_cstr(&jb, "}");
	}
	if (!jb.error) {
		linda_ipc_send_event(g_ipc_client, method, jb.data);
	}
	linda_json_buf_free(&jb);
}

static void emit_focus_snapshot_dedup(const bridge_snapshot_t *snap) {
	if (!snap) {
		return;
	}
	ULONGLONG now = GetTickCount64();
	const wchar_t *sname = snap->has_name ? snap->name : L"";
	const wchar_t *sval = snap->has_value ? snap->value : L"";
	if (snap->id[0] &&
		strcmp(snap->id, g_last_emitted_focus_id) == 0 &&
		wcscmp(sname, g_last_emitted_focus_name) == 0 &&
		wcscmp(sval, g_last_emitted_focus_value) == 0 &&
		(now - g_last_emitted_focus_tick) < 150) {
		return;
	}
	snprintf(g_last_emitted_focus_id, sizeof(g_last_emitted_focus_id), "%s", snap->id);
	wcsncpy(g_last_emitted_focus_name, sname, BRIDGE_NAME_MAX - 1);
	g_last_emitted_focus_name[BRIDGE_NAME_MAX - 1] = L'\0';
	wcsncpy(g_last_emitted_focus_value, sval, BRIDGE_VALUE_MAX - 1);
	g_last_emitted_focus_value[BRIDGE_VALUE_MAX - 1] = L'\0';
	g_last_emitted_focus_tick = now;
	emit_snapshot_event("a11y.focus", "focus", snap);
}

static void emit_simple_event(const char *kind, HWND hwnd, DWORD win_pid, const char *id) {
	if (!g_ipc_client || !linda_ipc_is_connected(g_ipc_client)) {
		return;
	}
	linda_json_buf_t jb;
	linda_json_buf_init(&jb);
	linda_json_buf_append_cstr(&jb, "{\"kind\":");
	linda_json_buf_append_str(&jb, kind);
	linda_json_buf_append_cstr(&jb, ",\"hwnd\":");
	linda_json_buf_append_u64(&jb, (uint64_t)(uintptr_t)hwnd);
	if (win_pid) {
		linda_json_buf_append_cstr(&jb, ",\"winPid\":");
		linda_json_buf_append_u64(&jb, (uint64_t)win_pid);
	}
	if (id && id[0]) {
		linda_json_buf_append_cstr(&jb, ",\"id\":");
		linda_json_buf_append_str(&jb, id);
	}
	linda_json_buf_append_cstr(&jb, "}");
	if (!jb.error) {
		linda_ipc_send_event(g_ipc_client, "a11y.event", jb.data);
	}
	linda_json_buf_free(&jb);
}

static HWND get_thread_focus_hwnd(HWND ref_hwnd) {
	if (!ref_hwnd || !IsWindow(ref_hwnd)) {
		return NULL;
	}
	DWORD tid = GetWindowThreadProcessId(ref_hwnd, NULL);
	if (!tid) {
		return NULL;
	}
	GUITHREADINFO gti;
	memset(&gti, 0, sizeof(gti));
	gti.cbSize = sizeof(gti);
	if (GetGUIThreadInfo(tid, &gti) && gti.hwndFocus && IsWindow(gti.hwndFocus)) {
		return gti.hwndFocus;
	}
	return NULL;
}

static void restore_focus_after_menu_or_dialog(HWND ref_hwnd) {
	HWND nfg = (ref_hwnd && IsWindow(ref_hwnd)) ? events_resolve_effective_foreground(ref_hwnd) : NULL;
	if (!nfg || !IsWindow(nfg)) {
		nfg = events_resolve_effective_foreground(GetForegroundWindow());
	}
	if (!nfg || !IsWindow(nfg)) {
		return;
	}
	DWORD tid = GetWindowThreadProcessId(nfg, NULL);
	if (!tid) {
		return;
	}
	GUITHREADINFO gti;
	memset(&gti, 0, sizeof(gti));
	gti.cbSize = sizeof(gti);
	if (GetGUIThreadInfo(tid, &gti) &&
		!(gti.flags & (GUI_INMENUMODE | GUI_SYSTEMMENUMODE | GUI_POPUPMENUMODE)) &&
		gti.hwndFocus && IsWindow(gti.hwndFocus)) {
		events_emit_focus_hwnd(gti.hwndFocus, OBJID_CLIENT, 0);
	}
}

static bool is_desktop_window(HWND hwnd) {
	if (!hwnd || hwnd == GetDesktopWindow()) {
		return true;
	}
	wchar_t cls[32];
	cls[0] = L'\0';
	GetClassNameW(hwnd, cls, 32);
	return wcscmp(cls, L"#32769") == 0;
}

bool events_is_activatable_foreground_root(HWND hwnd) {
	if (!hwnd || !IsWindow(hwnd) || !IsWindowVisible(hwnd) || hwnd == GetDesktopWindow()) {
		return false;
	}
	wchar_t cls[32];
	cls[0] = L'\0';
	GetClassNameW(hwnd, cls, 32);
	if (wcscmp(cls, L"#32768") == 0 || wcscmp(cls, L"#32769") == 0) {
		return false;
	}
	LONG_PTR exs = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
	return !(exs & WS_EX_NOACTIVATE);
}

static bool is_window_owned_by(HWND candidate, HWND owner) {
	HWND cur = candidate;
	for (int hop = 0; hop < 8 && cur && IsWindow(cur); ++hop) {
		HWND up = GetWindow(cur, GW_OWNER);
		if (!up || !IsWindow(up) || up == cur) {
			return false;
		}
		if (up == owner) {
			return true;
		}
		cur = up;
	}
	return false;
}

typedef struct {
	HWND owner;
	HWND live_fg;
	HWND focus_root;
	HWND best_fg;
	HWND best_dlg;
	HWND best_any;
	int visited;
} owned_popup_ctx_t;

static BOOL CALLBACK enum_owned_popup_cb(HWND w, LPARAM lp) {
	owned_popup_ctx_t *ctx = (owned_popup_ctx_t *)lp;
	if (!ctx || ++ctx->visited > 512) {
		return FALSE;
	}
	if (!w || w == ctx->owner || !IsWindow(w)) {
		return TRUE;
	}
	LONG_PTR style = GetWindowLongPtrW(w, GWL_STYLE);
	if ((style & WS_CHILD) || IsIconic(w) || !IsWindowEnabled(w)) {
		return TRUE;
	}
	if (!events_is_activatable_foreground_root(w)) {
		return TRUE;
	}
	DWORD pid = 0;
	GetWindowThreadProcessId(w, &pid);
	if (pid == g_self_win_pid || (g_helper32_win_pid && pid == g_helper32_win_pid)) {
		return TRUE;
	}
	if (!is_window_owned_by(w, ctx->owner)) {
		return TRUE;
	}
	if (w == ctx->live_fg || (ctx->focus_root && w == ctx->focus_root)) {
		ctx->best_fg = w;
		return FALSE;
	}
	wchar_t cls[16];
	cls[0] = L'\0';
	GetClassNameW(w, cls, 16);
	if (!ctx->best_dlg && wcscmp(cls, L"#32770") == 0) {
		ctx->best_dlg = w;
	} else if (!ctx->best_any) {
		ctx->best_any = w;
	}
	return TRUE;
}

static HWND find_enabled_owned_popup(HWND owner) {
	owned_popup_ctx_t ctx;
	memset(&ctx, 0, sizeof(ctx));
	ctx.owner = owner;
	ctx.live_fg = GetForegroundWindow();
	DWORD tid = GetWindowThreadProcessId(owner, NULL);
	GUITHREADINFO gti;
	memset(&gti, 0, sizeof(gti));
	gti.cbSize = sizeof(gti);
	if (tid && GetGUIThreadInfo(tid, &gti) && gti.hwndFocus && IsWindow(gti.hwndFocus)) {
		HWND froot = GetAncestor(gti.hwndFocus, GA_ROOT);
		if (froot && froot != owner && IsWindow(froot)) {
			ctx.focus_root = froot;
		}
	}
	EnumWindows(enum_owned_popup_cb, (LPARAM)&ctx);
	if (ctx.best_fg) {
		return ctx.best_fg;
	}
	if (ctx.best_dlg) {
		return ctx.best_dlg;
	}
	return ctx.best_any;
}

HWND events_resolve_effective_foreground(HWND hwnd) {
	if (!hwnd || !IsWindow(hwnd) || is_desktop_window(hwnd)) {
		return NULL;
	}
	HWND root = GetAncestor(hwnd, GA_ROOT);
	if (root && IsWindow(root)) {
		hwnd = root;
	}
	if (is_desktop_window(hwnd)) {
		return NULL;
	}
	for (int depth = 0; depth < 8; ++depth) {
		HWND popup = GetLastActivePopup(hwnd);
		if (popup && popup != hwnd && events_is_activatable_foreground_root(popup) &&
			IsWindowEnabled(popup)) {
			if (!IsWindowEnabled(hwnd) || GetForegroundWindow() == popup) {
				hwnd = popup;
				continue;
			}
			break;
		}
		if (!IsWindowEnabled(hwnd)) {
			HWND owned = find_enabled_owned_popup(hwnd);
			if (owned && owned != hwnd) {
				hwnd = owned;
				continue;
			}
		}
		break;
	}
	return hwnd;
}

bool events_get_active_menu_snapshot(DWORD win_pid, bridge_snapshot_t *out_snap) {
	if (!out_snap || !g_active_menu_id[0] || !g_active_menu_pid || g_active_menu_pid != win_pid) {
		return false;
	}
	bridge_cached_obj_t *cached = obj_cache_find(g_active_menu_id);
	if (!cached || cached->kind != OBJ_KIND_MENU) {
		g_active_menu_id[0] = '\0';
		g_active_menu_pid = 0;
		return false;
	}
	bridge_build_menu_snapshot(&cached->menu_info, cached->id, out_snap);
	return true;
}

void events_emit_foreground(HWND hwnd) {
	if (!g_ipc_client || !linda_ipc_is_connected(g_ipc_client)) {
		return;
	}
	if (!hwnd || !IsWindow(hwnd)) {
		g_last_fg_hwnd = NULL;
		g_last_emitted_focus_id[0] = '\0';
		linda_json_buf_t jb;
		linda_json_buf_init(&jb);
		linda_json_buf_append_cstr(
			&jb,
			"{\"hwnd\":0,\"active\":false,\"winPid\":0,\"linuxPid\":null,\"exeName\":\"\",\"arch\":\"x64\",\"title\":\"\",\"snapshot\":null}"
		);
		if (!jb.error) {
			linda_ipc_send_event(g_ipc_client, "a11y.foregroundWindow", jb.data);
		}
		linda_json_buf_free(&jb);
		return;
	}
	HWND eff = events_resolve_effective_foreground(hwnd);
	if (!eff || !IsWindow(eff)) {
		return;
	}
	hwnd = eff;
	DWORD pid = 0;
	DWORD tid = GetWindowThreadProcessId(hwnd, &pid);
	if (pid == g_self_win_pid || (g_helper32_win_pid && pid == g_helper32_win_pid)) {
		return;
	}
	if (hwnd != g_last_fg_hwnd) {
		g_last_emitted_focus_id[0] = '\0';
	}
	g_last_fg_hwnd = hwnd;
	if (g_active_menu_pid && g_active_menu_pid != pid) {
		g_active_menu_id[0] = '\0';
		g_active_menu_pid = 0;
	}
	if (tid && pid) {
		bridge_ensure_thread_hooked(tid, pid);
	}
	bridge_proc_info_t pinfo;
	memset(&pinfo, 0, sizeof(pinfo));
	if (!bridge_get_proc_info(pid, &pinfo)) {
		snprintf(pinfo.exe_name, sizeof(pinfo.exe_name), "%s", "wine.exe");
		snprintf(pinfo.arch, sizeof(pinfo.arch), "%s", "x64");
	}
	wchar_t title[512];
	title[0] = L'\0';
	GetWindowTextW(hwnd, title, 512);

	bridge_snapshot_t snap;
	bool has_snap = bridge_resolve_hwnd_snapshot(hwnd, OBJID_CLIENT, 0, &snap);
	if (has_snap && strcmp(snap.api, "uia") == 0 && title[0] && wcscmp(snap.name, title) != 0) {
		bridge_snapshot_t win_snap;
		if (bridge_resolve_hwnd_snapshot(hwnd, OBJID_WINDOW, 0, &win_snap)) {
			snap = win_snap;
		}
	}

	linda_json_buf_t jb;
	linda_json_buf_init(&jb);
	linda_json_buf_append_cstr(&jb, "{\"hwnd\":");
	linda_json_buf_append_u64(&jb, (uint64_t)(uintptr_t)hwnd);
	linda_json_buf_append_cstr(&jb, ",\"active\":true,\"winPid\":");
	linda_json_buf_append_u64(&jb, (uint64_t)pid);
	linda_json_buf_append_cstr(&jb, ",\"linuxPid\":");
	if (pinfo.linux_pid) {
		linda_json_buf_append_u64(&jb, pinfo.linux_pid);
	} else {
		linda_json_buf_append_cstr(&jb, "null");
	}
	linda_json_buf_append_cstr(&jb, ",\"exeName\":");
	linda_json_buf_append_str(&jb, pinfo.exe_name);
	linda_json_buf_append_cstr(&jb, ",\"arch\":");
	linda_json_buf_append_str(&jb, pinfo.arch);
	linda_json_buf_append_cstr(&jb, ",\"title\":");
	bridge_json_append_wstr(&jb, title);
	linda_json_buf_append_cstr(&jb, ",\"snapshot\":");
	if (has_snap) {
		bridge_snapshot_to_json(&snap, &jb);
	} else {
		linda_json_buf_append_cstr(&jb, "null");
	}
	linda_json_buf_append_cstr(&jb, "}");
	if (!jb.error) {
		linda_ipc_send_event(g_ipc_client, "a11y.foregroundWindow", jb.data);
	}
	linda_json_buf_free(&jb);
}

void events_emit_focus_hwnd(HWND hwnd, LONG obj_id, LONG child_id) {
	if (!hwnd || !IsWindow(hwnd) || is_desktop_window(hwnd)) {
		return;
	}
	DWORD pid = 0;
	DWORD tid = GetWindowThreadProcessId(hwnd, &pid);
	if (pid == g_self_win_pid || (g_helper32_win_pid && pid == g_helper32_win_pid)) {
		return;
	}
	if (tid && pid) {
		bridge_ensure_thread_hooked(tid, pid);
	}
	HWND hwnd_root = GetAncestor(hwnd, GA_ROOT);
	if (!hwnd_root || !IsWindow(hwnd_root)) {
		hwnd_root = hwnd;
	}
	wchar_t cls_buf[32];
	cls_buf[0] = L'\0';
	GetClassNameW(hwnd, cls_buf, 32);
	if (!IsWindowVisible(hwnd)) {
		if (_wcsicmp(cls_buf, L"ComboLBox") == 0 || get_thread_focus_hwnd(hwnd) != hwnd) {
			return;
		}
	}
	/* Suppress dying #32770 dialog frames during EndDialog teardown. */
	if (wcscmp(cls_buf, L"#32770") == 0 && GetWindowTextLengthW(hwnd) == 0) {
		return;
	}
	GUITHREADINFO focus_gti;
	memset(&focus_gti, 0, sizeof(focus_gti));
	focus_gti.cbSize = sizeof(focus_gti);
	bool has_focus_gti = (tid && GetGUIThreadInfo(tid, &focus_gti));
	bool in_menu_mode =
		has_focus_gti && (focus_gti.flags & (GUI_INMENUMODE | GUI_SYSTEMMENUMODE | GUI_POPUPMENUMODE)) != 0;
	bool skip_focus_match =
		in_menu_mode || obj_id == OBJID_MENU || obj_id == OBJID_SYSMENU ||
		_wcsicmp(cls_buf, L"ComboLBox") == 0 || wcscmp(cls_buf, L"#32768") == 0;
	if (!skip_focus_match && has_focus_gti) {
		if (focus_gti.hwndFocus && IsWindow(focus_gti.hwndFocus) && focus_gti.hwndFocus != hwnd &&
			!IsChild(focus_gti.hwndFocus, hwnd) && !IsChild(hwnd, focus_gti.hwndFocus)) {
			return;
		}
		if (!focus_gti.hwndFocus) {
			HWND fg_now = GetForegroundWindow();
			if (fg_now && IsWindow(fg_now) && fg_now != hwnd_root &&
				!is_window_owned_by(hwnd_root, fg_now) && !is_window_owned_by(fg_now, hwnd_root)) {
				return;
			}
		}
	}
	HWND target_fg = events_resolve_effective_foreground(hwnd);
	if (!target_fg || !IsWindow(target_fg)) {
		target_fg = events_resolve_effective_foreground(GetForegroundWindow());
	}
	if (target_fg && IsWindow(target_fg) && target_fg != g_last_fg_hwnd) {
		if (events_is_activatable_foreground_root(target_fg)) {
			events_emit_foreground(target_fg);
		}
	}
	if (!IsWindowEnabled(hwnd) || !IsWindowEnabled(hwnd_root)) {
		if (target_fg && IsWindow(target_fg) && target_fg != hwnd_root && IsWindowEnabled(target_fg)) {
			HWND redirected = target_fg;
			DWORD fg_tid = GetWindowThreadProcessId(target_fg, NULL);
			GUITHREADINFO fg_gti;
			memset(&fg_gti, 0, sizeof(fg_gti));
			fg_gti.cbSize = sizeof(fg_gti);
			if (fg_tid && GetGUIThreadInfo(fg_tid, &fg_gti) &&
				fg_gti.hwndFocus && IsWindow(fg_gti.hwndFocus) && IsWindowEnabled(fg_gti.hwndFocus)) {
				HWND f_root = GetAncestor(fg_gti.hwndFocus, GA_ROOT);
				if (f_root == target_fg) {
					redirected = fg_gti.hwndFocus;
				}
			}
			hwnd = redirected;
			obj_id = OBJID_CLIENT;
			child_id = 0;
		}
	}
	ULONGLONG now_tick = GetTickCount64();
	if (obj_id == OBJID_CLIENT && child_id == 0 && !win32_is_known_control(hwnd) &&
		hwnd == g_last_focus_hwnd && obj_id == g_last_focus_obj_id && child_id == g_last_focus_child_id &&
		(now_tick - g_last_focus_tick) < 50) {
		return;
	}
	bridge_snapshot_t snap;
	if (bridge_resolve_focus_hwnd_snapshot(hwnd, obj_id, child_id, &snap)) {
		if (strcmp(snap.window_class_name, "#32770") == 0 && !snap.has_name) {
			return;
		}
		if (!skip_focus_match) {
			DWORD post_tid = GetWindowThreadProcessId(hwnd, NULL);
			GUITHREADINFO post_gti;
			memset(&post_gti, 0, sizeof(post_gti));
			post_gti.cbSize = sizeof(post_gti);
			if (post_tid && GetGUIThreadInfo(post_tid, &post_gti) &&
				!(post_gti.flags & (GUI_INMENUMODE | GUI_SYSTEMMENUMODE | GUI_POPUPMENUMODE)) &&
				post_gti.hwndFocus && IsWindow(post_gti.hwndFocus) && post_gti.hwndFocus != hwnd &&
				!IsChild(post_gti.hwndFocus, hwnd) && !IsChild(hwnd, post_gti.hwndFocus)) {
				return;
			}
		}
		g_last_focus_hwnd = hwnd;
		g_last_focus_obj_id = obj_id;
		g_last_focus_child_id = child_id;
		g_last_focus_tick = now_tick;
		emit_focus_snapshot_dedup(&snap);
	}
}

static void CALLBACK win_event_proc(
	HWINEVENTHOOK hook,
	DWORD event,
	HWND hwnd,
	LONG id_object,
	LONG id_child,
	DWORD event_thread,
	DWORD event_time
) {
	(void)hook;
	(void)event_time;
	if (!g_ipc_client || !linda_ipc_is_connected(g_ipc_client)) {
		return;
	}
	/* Ignore non-content window chrome objects (e.g. scrollbars firing valueChange on every LB_ADDSTRING). */
	if (id_object == OBJID_VSCROLL || id_object == OBJID_HSCROLL ||
		id_object == OBJID_SIZEGRIP || id_object == OBJID_TITLEBAR ||
		id_object == OBJID_CURSOR || id_object == OBJID_SOUND) {
		return;
	}
	DWORD pid = 0;
	if (hwnd && IsWindow(hwnd)) {
		GetWindowThreadProcessId(hwnd, &pid);
	}
	if (pid && (pid == g_self_win_pid || (g_helper32_win_pid && pid == g_helper32_win_pid))) {
		return;
	}

	if (event == EVENT_SYSTEM_FOREGROUND) {
		if (hwnd && IsWindow(hwnd)) {
			HWND eff = events_resolve_effective_foreground(hwnd);
			HWND fg_target = (eff && IsWindow(eff)) ? eff : hwnd;
			GUITHREADINFO gti;
			memset(&gti, 0, sizeof(gti));
			gti.cbSize = sizeof(gti);
			DWORD tid = GetWindowThreadProcessId(fg_target, NULL);
			bool has_focus = (tid && GetGUIThreadInfo(tid, &gti) && gti.hwndFocus && IsWindow(gti.hwndFocus));
			if (has_focus) {
				HWND focus_root = events_resolve_effective_foreground(gti.hwndFocus);
				if (events_is_activatable_foreground_root(focus_root) &&
					(IsWindowEnabled(focus_root) || !IsWindowEnabled(fg_target))) {
					fg_target = focus_root;
				}
			}
			events_emit_foreground(fg_target);
			if (has_focus) {
				events_emit_focus_hwnd(gti.hwndFocus, OBJID_CLIENT, 0);
			}
		}
		return;
	}

	if (event == EVENT_SYSTEM_DIALOGSTART) {
		if (hwnd && IsWindow(hwnd)) {
			HWND eff = events_resolve_effective_foreground(hwnd);
			HWND dlg_target = (eff && IsWindow(eff)) ? eff : hwnd;
			GUITHREADINFO gti;
			memset(&gti, 0, sizeof(gti));
			gti.cbSize = sizeof(gti);
			DWORD tid = GetWindowThreadProcessId(dlg_target, NULL);
			bool has_focus = (
				tid && GetGUIThreadInfo(tid, &gti) && gti.hwndFocus && IsWindow(gti.hwndFocus)
			);
			if (events_is_activatable_foreground_root(dlg_target) && dlg_target != g_last_fg_hwnd) {
				events_emit_foreground(dlg_target);
			}
			if (has_focus) {
				events_emit_focus_hwnd(gti.hwndFocus, OBJID_CLIENT, 0);
			}
		}
		return;
	}
	if (event == EVENT_SYSTEM_DIALOGEND) {
		if (hwnd == g_last_fg_hwnd) {
			g_last_fg_hwnd = NULL;
		}
		HWND nfg = GetForegroundWindow();
		if (nfg && IsWindow(nfg) && nfg != g_last_fg_hwnd) {
			events_emit_foreground(nfg);
		}
		restore_focus_after_menu_or_dialog(nfg);
		return;
	}
	if (event == EVENT_SYSTEM_DESKTOPSWITCH) {
		emit_simple_event("desktopSwitch", hwnd, pid, NULL);
		return;
	}
	if (event == EVENT_SYSTEM_MENUSTART) {
		if (event_thread && pid) bridge_ensure_thread_hooked(event_thread, pid);
		emit_simple_event("menuStart", hwnd, pid, NULL);
		return;
	}
	if (event == EVENT_SYSTEM_MENUEND) {
		if (!pid || pid == g_active_menu_pid) {
			g_active_menu_id[0] = '\0';
			g_active_menu_pid = 0;
		}
		emit_simple_event("menuEnd", hwnd, pid, NULL);
		restore_focus_after_menu_or_dialog(hwnd);
		return;
	}
	if (event == EVENT_SYSTEM_MENUPOPUPSTART) {
		if (event_thread && pid) bridge_ensure_thread_hooked(event_thread, pid);
		emit_simple_event("menuPopupStart", hwnd, pid, NULL);
		return;
	}
	if (event == EVENT_SYSTEM_MENUPOPUPEND) {
		emit_simple_event("menuPopupEnd", hwnd, pid, NULL);
		return;
	}

	if (event == EVENT_OBJECT_DESTROY) {
		if (hwnd && id_object == OBJID_WINDOW && id_child == CHILDID_SELF) {
			if (hwnd == g_last_fg_hwnd) {
				g_last_fg_hwnd = NULL;
			}
			if (pid && pid == g_active_menu_pid) {
				g_active_menu_id[0] = '\0';
				g_active_menu_pid = 0;
			}
			char hhex[20];
			char wid[BRIDGE_ID_MAX];
			bridge_fmt_hex64(hhex, sizeof(hhex), (uint64_t)(uintptr_t)hwnd);
			snprintf(wid, sizeof(wid), "w:%s:-4:0", hhex);
			obj_cache_purge_hwnd(hwnd);
			browse_bridge_on_window_destroy(hwnd);
			emit_simple_event("windowDestroy", hwnd, pid, wid);
		}
		return;
	}

	if (event == EVENT_OBJECT_HIDE) {
		if (hwnd && id_object == OBJID_WINDOW && id_child == CHILDID_SELF) {
			if (!IsWindow(hwnd)) {
				obj_cache_purge_hwnd(hwnd);
			}
			emit_simple_event("hide", hwnd, pid, NULL);
		}
		return;
	}

	if (event == EVENT_OBJECT_LOCATIONCHANGE) {
		if (id_object == OBJID_CARET && hwnd && IsWindow(hwnd)) {
			if (hwnd == g_caret_probe_hwnd) {
				return;
			}
			char hhex[20];
			char wid[BRIDGE_ID_MAX];
			bridge_fmt_hex64(hhex, sizeof(hhex), (uint64_t)(uintptr_t)hwnd);
			snprintf(wid, sizeof(wid), "w:%s:-4:0", hhex);
			emit_simple_event("caretMove", hwnd, pid, wid);
		}
		return;
	}

	if (!hwnd || !IsWindow(hwnd)) {
		return;
	}

	if (event == EVENT_OBJECT_FOCUS) {
		events_emit_focus_hwnd(hwnd, id_object, id_child);
		return;
	}

	if (event == EVENT_SYSTEM_ALERT || event == EVENT_OBJECT_SHOW) {
		if (event == EVENT_OBJECT_SHOW && id_object == OBJID_CARET) {
			return;
		}
		bridge_snapshot_t snap;
		if (bridge_resolve_hwnd_snapshot(hwnd, id_object, id_child, &snap)) {
			const char *kind = (event == EVENT_SYSTEM_ALERT) ? "alert" : "show";
			if (event == EVENT_OBJECT_SHOW && strcmp(snap.role, "POPUPMENU") == 0) {
				if (event_thread && pid) bridge_ensure_thread_hooked(event_thread, pid);
			}
			emit_snapshot_event("a11y.event", kind, &snap);
		}
		return;
	}

	if (event == EVENT_OBJECT_NAMECHANGE || event == EVENT_OBJECT_STATECHANGE ||
		event == EVENT_OBJECT_VALUECHANGE || event == EVENT_OBJECT_DESCRIPTIONCHANGE ||
		event == EVENT_OBJECT_LIVEREGIONCHANGED) {
		const char *kind = "stateChange";
		if (event == EVENT_OBJECT_NAMECHANGE) kind = "nameChange";
		else if (event == EVENT_OBJECT_VALUECHANGE) kind = "valueChange";
		else if (event == EVENT_OBJECT_DESCRIPTIONCHANGE) kind = "descriptionChange";
		else if (event == EVENT_OBJECT_LIVEREGIONCHANGED) kind = "liveRegion";
		browse_bridge_on_win_event(event, hwnd, id_object, id_child);
		bridge_snapshot_t snap;
		if (bridge_resolve_hwnd_snapshot(hwnd, id_object, id_child, &snap)) {
			if (event == EVENT_OBJECT_LIVEREGIONCHANGED) {
				if (!snap.live_politeness[0]) {
					snprintf(snap.live_politeness, sizeof(snap.live_politeness), "%s", "polite");
				}
				if (!snap.has_name && !snap.has_live_text && snap.has_value && snap.value[0]) {
					wcsncpy(snap.live_text, snap.value, BRIDGE_VALUE_MAX - 1);
					snap.live_text[BRIDGE_VALUE_MAX - 1] = L'\0';
					snap.has_live_text = true;
				}
			}
			emit_snapshot_event("a11y.event", kind, &snap);
		}
		return;
	}

	if (event == EVENT_OBJECT_SELECTION || event == EVENT_OBJECT_SELECTIONADD ||
		event == EVENT_OBJECT_SELECTIONREMOVE || event == EVENT_OBJECT_SELECTIONWITHIN) {
		wchar_t sel_cls[32];
		sel_cls[0] = L'\0';
		GetClassNameW(hwnd, sel_cls, 32);
		if (event == EVENT_OBJECT_SELECTION && _wcsicmp(sel_cls, L"ComboLBox") == 0) {
			HWND cand[3] = {GetParent(hwnd), GetWindow(hwnd, GW_OWNER), get_thread_focus_hwnd(hwnd)};
			for (int ci = 0; ci < 3; ++ci) {
				HWND combo = cand[ci];
				if (!combo || !IsWindow(combo) || !IsWindowVisible(combo)) {
					continue;
				}
				wchar_t ccls[32];
				ccls[0] = L'\0';
				if (GetClassNameW(combo, ccls, 32) && _wcsicmp(ccls, L"ComboBox") == 0) {
					if (ci == 2) {
						COMBOBOXINFO cbi;
						memset(&cbi, 0, sizeof(cbi));
						cbi.cbSize = sizeof(cbi);
						if (!GetComboBoxInfo(combo, &cbi) || cbi.hwndList != hwnd) {
							continue;
						}
					}
					HWND croot = GetAncestor(combo, GA_ROOT);
					if ((!croot || croot == GetForegroundWindow()) &&
						get_thread_focus_hwnd(combo) == combo) {
						bridge_snapshot_t csnap;
						if (win32_get_focused_in_hwnd(combo, &csnap)) {
							emit_snapshot_event("a11y.event", "valueChange", &csnap);
						}
					}
					return;
				}
			}
		}
		if (!IsWindowVisible(hwnd)) {
			return;
		}
		HWND root = GetAncestor(hwnd, GA_ROOT);
		if (root && !IsWindowVisible(root)) {
			return;
		}
		bridge_snapshot_t snap;
		if (event == EVENT_OBJECT_SELECTION && win32_is_known_control(hwnd)) {
			if (win32_get_focused_in_hwnd(hwnd, &snap)) {
				emit_snapshot_event("a11y.event", "selectionChange", &snap);
				if (get_thread_focus_hwnd(hwnd) == hwnd && (!root || root == GetForegroundWindow())) {
					if (strcmp(snap.role, "COMBOBOX") == 0) {
						emit_snapshot_event("a11y.event", "valueChange", &snap);
					}
					emit_focus_snapshot_dedup(&snap);
				}
				return;
			}
		}
		if (bridge_resolve_hwnd_snapshot(hwnd, id_object, id_child, &snap)) {
			emit_snapshot_event("a11y.event", "selectionChange", &snap);
		}
		return;
	}

	if (event == LINDA_IA2_EVENT_TEXT_CARET_MOVED || event == LINDA_IA2_EVENT_TEXT_INSERTED ||
		event == LINDA_IA2_EVENT_TEXT_REMOVED || event == LINDA_IA2_EVENT_ACTIVE_DESCENDANT_CHANGED ||
		event == LINDA_IA2_EVENT_DOCUMENT_LOAD_COMPLETE) {
		browse_bridge_on_win_event(event, hwnd, id_object, id_child);
		const char *kind = "caretMove";
		if (event == LINDA_IA2_EVENT_TEXT_INSERTED) kind = "textInsert";
		else if (event == LINDA_IA2_EVENT_TEXT_REMOVED) kind = "textRemove";
		else if (event == LINDA_IA2_EVENT_ACTIVE_DESCENDANT_CHANGED) kind = "activeDescendant";
		else if (event == LINDA_IA2_EVENT_DOCUMENT_LOAD_COMPLETE) kind = "documentLoadComplete";
		bridge_snapshot_t snap;
		if (bridge_resolve_hwnd_snapshot(hwnd, id_object, id_child, &snap)) {
			if (event == LINDA_IA2_EVENT_ACTIVE_DESCENDANT_CHANGED) {
				emit_focus_snapshot_dedup(&snap);
			} else {
				emit_snapshot_event("a11y.event", kind, &snap);
			}
		}
	}
}

void bridge_build_menu_snapshot(const linda_hook_menu_msg_t *msg, const char *id, bridge_snapshot_t *snap) {
	if (!msg || !snap) {
		return;
	}
	HWND hwnd = (HWND)(uintptr_t)msg->hwnd;
	bridge_snapshot_init(snap, hwnd, id);
	snprintf(snap->api, sizeof(snap->api), "%s", "win32");
	snap->win_pid = msg->win_pid;
	snap->thread_id = msg->thread_id;
	bridge_proc_info_t pinfo;
	if (bridge_get_proc_info(msg->win_pid, &pinfo)) {
		snprintf(snap->exe_name, sizeof(snap->exe_name), "%s", pinfo.exe_name);
		snprintf(snap->arch, sizeof(snap->arch), "%s", pinfo.arch);
		snap->linux_pid = pinfo.linux_pid;
	}
	if (msg->flags & LINDA_MENU_FLAG_SEPARATOR) {
		snprintf(snap->role, sizeof(snap->role), "%s", "SEPARATOR");
	} else if (msg->flags & LINDA_MENU_FLAG_RADIO) {
		snprintf(snap->role, sizeof(snap->role), "%s", "RADIOMENUITEM");
		bridge_snapshot_add_state(snap, "CHECKABLE");
	} else if (msg->flags & LINDA_MENU_FLAG_CHECKED) {
		snprintf(snap->role, sizeof(snap->role), "%s", "CHECKMENUITEM");
		bridge_snapshot_add_state(snap, "CHECKABLE");
	} else {
		snprintf(snap->role, sizeof(snap->role), "%s", "MENUITEM");
	}
	bridge_snapshot_add_state(snap, "FOCUSED");
	bridge_snapshot_add_state(snap, "FOCUSABLE");
	if (msg->flags & LINDA_MENU_FLAG_CHECKED) {
		bridge_snapshot_add_state(snap, "CHECKED");
	}
	if (msg->flags & LINDA_MENU_FLAG_DISABLED) {
		bridge_snapshot_add_state(snap, "UNAVAILABLE");
	}
	if (msg->flags & LINDA_MENU_FLAG_SUBMENU) {
		bridge_snapshot_add_state(snap, "HASPOPUP");
	}
	/* Strip '&' mnemonic from menu text */
	size_t di = 0;
	for (size_t i = 0; msg->text[i] && di + 1 < BRIDGE_NAME_MAX; ++i) {
		if (msg->text[i] == L'&' && msg->text[i + 1] != L'&') {
			continue;
		}
		if (msg->text[i] == L'&' && msg->text[i + 1] == L'&') {
			++i;
		}
		snap->name[di++] = msg->text[i];
	}
	snap->name[di] = L'\0';
	snap->has_name = (di > 0);
	if (msg->shortcut[0]) {
		wcsncpy(snap->shortcut, msg->shortcut, BRIDGE_SHORTCUT_MAX - 1);
		snap->shortcut[BRIDGE_SHORTCUT_MAX - 1] = L'\0';
		snap->has_shortcut = true;
	}
	if (msg->right > msg->left && msg->bottom > msg->top) {
		snap->has_location = true;
		snap->left = msg->left;
		snap->top = msg->top;
		snap->width = msg->right - msg->left;
		snap->height = msg->bottom - msg->top;
	}
}

void events_handle_hook_menu(const linda_hook_menu_msg_t *msg) {
	if (!msg || !g_ipc_client || !linda_ipc_is_connected(g_ipc_client)) {
		return;
	}
	HWND hwnd = (HWND)(uintptr_t)msg->hwnd;
	if (msg->event_kind == LINDA_MENU_EV_ENTER) {
		emit_simple_event("menuStart", hwnd, msg->win_pid, NULL);
		return;
	}
	if (msg->event_kind == LINDA_MENU_EV_EXIT) {
		if (g_active_menu_pid == msg->win_pid) {
			g_active_menu_id[0] = '\0';
			g_active_menu_pid = 0;
		}
		emit_simple_event("menuEnd", hwnd, msg->win_pid, NULL);
		restore_focus_after_menu_or_dialog(hwnd);
		return;
	}
	if (msg->event_kind == LINDA_MENU_EV_POPUP_START) {
		emit_simple_event("menuPopupStart", hwnd, msg->win_pid, NULL);
		return;
	}
	if (msg->event_kind == LINDA_MENU_EV_POPUP_END) {
		emit_simple_event("menuPopupEnd", hwnd, msg->win_pid, NULL);
		return;
	}
	if (msg->event_kind == LINDA_MENU_EV_SELECT) {
		bridge_cached_obj_t *cached = obj_cache_upsert_menu(msg);
		if (!cached) {
			return;
		}
		snprintf(g_active_menu_id, sizeof(g_active_menu_id), "%s", cached->id);
		g_active_menu_pid = msg->win_pid;
		bridge_snapshot_t snap;
		bridge_build_menu_snapshot(msg, cached->id, &snap);
		emit_focus_snapshot_dedup(&snap);
	}
}

static bool resolve_hook_uia_target(HWND hwnd, const linda_hook_uia_msg_t *msg, bridge_snapshot_t *out_snap) {
	if (msg->provider_lres != 0) {
		if (uia_snapshot_from_lres(hwnd, msg->provider_lres, out_snap)) {
			return true;
		}
	}
	if (hwnd && uia_get_focused(hwnd, out_snap)) {
		if (!msg->name[0] || wcscmp(out_snap->name, msg->name) == 0 ||
			(msg->prop_id == 30005 && msg->str_val[0] && wcscmp(out_snap->name, msg->str_val) == 0)) {
			return true;
		}
	}
	if (hwnd && msg->name[0] && uia_find_fragment_by_name(hwnd, msg->name, out_snap)) {
		return true;
	}
	if (hwnd && msg->prop_id == 30005 && msg->str_val[0] &&
		uia_find_fragment_by_name(hwnd, msg->str_val, out_snap)) {
		return true;
	}
	if (hwnd && uia_query_hwnd_snapshot(hwnd, out_snap)) {
		return true;
	}
	return false;
}

void events_handle_hook_uia(const linda_hook_uia_msg_t *msg) {
	if (!msg) {
		return;
	}
	if (!g_ipc_client || !linda_ipc_is_connected(g_ipc_client)) {
		uia_discard_lres(msg->provider_lres);
		return;
	}
	HWND hwnd = (HWND)(uintptr_t)msg->hwnd;
	if (msg->event_kind == LINDA_UIA_EV_AUTOMATION) {
		if (msg->uia_event_id == 20005 /* UIA_AutomationFocusChangedEventId */) {
			bridge_snapshot_t snap;
			bool got = false;
			if (msg->provider_lres != 0) {
				got = uia_snapshot_from_lres(hwnd, msg->provider_lres, &snap);
			}
			if (!got && hwnd) {
				got = uia_get_focused(hwnd, &snap);
			}
			if (got) {
				emit_focus_snapshot_dedup(&snap);
			}
			return;
		}
		if (msg->uia_event_id == 20024 /* UIA_LiveRegionChangedEventId */ ||
			msg->uia_event_id == 20012 /* UIA_SelectionItem_ElementSelectedEventId */) {
			const char *kind = (msg->uia_event_id == 20024) ? "liveRegion" : "selectionChange";
			browse_bridge_on_uia_event(hwnd, msg->uia_event_id, msg->prop_id, NULL);
			bridge_snapshot_t snap;
			if (resolve_hook_uia_target(hwnd, msg, &snap)) {
				if (msg->name[0] && !snap.has_name) {
					wcsncpy(snap.name, msg->name, BRIDGE_NAME_MAX - 1);
					snap.name[BRIDGE_NAME_MAX - 1] = L'\0';
					if (snap.is_password) bridge_mask_wstr(snap.name);
					snap.has_name = true;
				}
				if (msg->uia_event_id == 20024) {
					if (msg->has_num) {
						if (msg->prop_id == 1 /* ImportantAll */ ||
							msg->prop_id == 2 /* ImportantMostRecent */) {
							snprintf(snap.live_politeness, sizeof(snap.live_politeness), "%s", "assertive");
						} else if (!snap.live_politeness[0]) {
							snprintf(snap.live_politeness, sizeof(snap.live_politeness), "%s", "polite");
						}
					} else if (!snap.live_politeness[0]) {
						snprintf(snap.live_politeness, sizeof(snap.live_politeness), "%s", "polite");
					}
					if (msg->str_val[0]) {
						wcsncpy(snap.live_text, msg->str_val, BRIDGE_VALUE_MAX - 1);
						snap.live_text[BRIDGE_VALUE_MAX - 1] = L'\0';
						if (snap.is_password) bridge_mask_wstr(snap.live_text);
						snap.has_live_text = true;
					} else if (!snap.has_name && !snap.has_live_text && snap.has_value && snap.value[0]) {
						wcsncpy(snap.live_text, snap.value, BRIDGE_VALUE_MAX - 1);
						snap.live_text[BRIDGE_VALUE_MAX - 1] = L'\0';
						snap.has_live_text = true;
					}
				}
				emit_snapshot_event("a11y.event", kind, &snap);
			} else {
				emit_simple_event(kind, hwnd, msg->win_pid, NULL);
			}
			return;
		}
		browse_bridge_on_uia_event(hwnd, msg->uia_event_id, msg->prop_id, NULL);
		uia_discard_lres(msg->provider_lres);
		return;
	}
	if (msg->event_kind == LINDA_UIA_EV_STRUCTURE) {
		browse_bridge_on_uia_event(hwnd, 20015 /* UIA_StructureChangedEventId */, 0, NULL);
		bridge_snapshot_t snap;
		if (resolve_hook_uia_target(hwnd, msg, &snap)) {
			emit_snapshot_event("a11y.event", "structureChange", &snap);
		} else {
			emit_simple_event("structureChange", hwnd, msg->win_pid, NULL);
		}
		return;
	}
	if (msg->event_kind == LINDA_UIA_EV_PROPCHANGED) {
		browse_bridge_on_uia_event(hwnd, 0, msg->prop_id, NULL);
		const char *kind = "stateChange";
		if (msg->prop_id == 30005 /* Name */) kind = "nameChange";
		else if (msg->prop_id == 30045 /* Value */ || msg->prop_id == 30047 /* RangeValue */) kind = "valueChange";
		else if (msg->prop_id == 30079 /* SelectionItemIsSelected */) kind = "selectionChange";
		bridge_snapshot_t snap;
		if (resolve_hook_uia_target(hwnd, msg, &snap)) {
			if (msg->prop_id == 30005 && msg->str_val[0] && !snap.has_name) {
				wcsncpy(snap.name, msg->str_val, BRIDGE_NAME_MAX - 1);
				snap.name[BRIDGE_NAME_MAX - 1] = L'\0';
				if (snap.is_password) bridge_mask_wstr(snap.name);
				snap.has_name = true;
			} else if (msg->prop_id == 30045 && msg->str_val[0] && !snap.has_value && !snap.is_password) {
				wcsncpy(snap.value, msg->str_val, BRIDGE_VALUE_MAX - 1);
				snap.value[BRIDGE_VALUE_MAX - 1] = L'\0';
				snap.has_value = true;
			}
			emit_snapshot_event("a11y.event", kind, &snap);
		} else {
			emit_simple_event(kind, hwnd, msg->win_pid, NULL);
		}
		return;
	}
	uia_discard_lres(msg->provider_lres);
}

void events_init(void) {
	if (!g_win_event_hook) {
		g_win_event_hook = SetWinEventHook(
			EVENT_MIN,
			EVENT_MAX,
			NULL,
			win_event_proc,
			0,
			0,
			WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS
		);
	}
}

void events_shutdown(void) {
	if (g_win_event_hook) {
		UnhookWinEvent(g_win_event_hook);
		g_win_event_hook = NULL;
	}
	g_active_menu_id[0] = '\0';
	g_active_menu_pid = 0;
	g_last_emitted_focus_id[0] = '\0';
}
