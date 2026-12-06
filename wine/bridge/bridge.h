#ifndef LINDA_WINE_BRIDGE_H
#define LINDA_WINE_BRIDGE_H

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif

#include <windows.h>
#include <oleacc.h>
#include <commctrl.h>
#include <richedit.h>

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "linda_ipc.h"
#include "linda_json.h"
#include "linda_utf.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Shared window / IPC constants between bridge64, helper32, and linda_hook{64,32}.dll */
#define LINDA_SINK_WINDOW_CLASS L"LindaWineBridgeSink"
#define LINDA_VBUF_SINK_WINDOW_CLASS L"LindaWineVbufSink"
#define LINDA_HELPER32_WINDOW_CLASS L"LindaWineHelper32"

/* Asks a hooked thread for a window's UIA root provider. It is sent to application windows, whose own
 * window procedure receives it too, so it is a registered message rather than a WM_APP one, which an
 * application may use for one of its own. */
#define LINDA_GET_UIA_MESSAGE_NAME L"LindaWineGetUia"

#define WM_LINDA_RPC (WM_APP + 100)
#define WM_LINDA_UIA_REPLY (WM_APP + 102)
#define WM_LINDA_HELPER32_READY (WM_APP + 103)
#define WM_LINDA_HOOK_THREAD (WM_APP + 104)
#define WM_LINDA_DEFERRED_UIA_EV (WM_APP + 105)
#define WM_LINDA_VBUF_RPC (WM_APP + 106)
#define WM_LINDA_ENSURE_HOOK (WM_APP + 107)
#define WM_LINDA_VBUF_MATERIALIZE (WM_APP + 108)
#define WM_LINDA_VBUF_DESTROY (WM_APP + 109)
#define WM_LINDA_VBUF_RESOLVE_OBJ (WM_APP + 110)
#define WM_LINDA_DISCARD_UIA_LRES (WM_APP + 112)

#define LINDA_COPYDATA_MENU_EVENT 0x4C4D4E55u /* 'LMNU' */
#define LINDA_COPYDATA_UIA_EVENT 0x4C554941u /* 'LUIA' */
#define LINDA_COPYDATA_UIA_VALUE_OP 0x4C55564Fu /* 'LUVO' */
#define LINDA_COPYDATA_UIA_VALUE_REPLY 0x4C555652u /* 'LUVR' */

#define LINDA_UIA_VALUE_GET 1u
#define LINDA_UIA_VALUE_SET 2u
#define LINDA_UIA_TABLE_HEADERS_GET 3u

#define LINDA_MENU_FLAG_SUBMENU 0x01u
#define LINDA_MENU_FLAG_CHECKED 0x02u
#define LINDA_MENU_FLAG_RADIO 0x04u
#define LINDA_MENU_FLAG_DISABLED 0x08u
#define LINDA_MENU_FLAG_SEPARATOR 0x10u
#define LINDA_MENU_FLAG_MENUBAR 0x20u

#define LINDA_MENU_EV_SELECT 1u
#define LINDA_MENU_EV_ENTER 2u
#define LINDA_MENU_EV_EXIT 3u
#define LINDA_MENU_EV_POPUP_START 4u
#define LINDA_MENU_EV_POPUP_END 5u

#define LINDA_UIA_EV_AUTOMATION 1u
#define LINDA_UIA_EV_PROPCHANGED 2u
#define LINDA_UIA_EV_STRUCTURE 3u

#pragma pack(push, 1)
typedef struct {
	uint32_t event_kind;
	uint64_t hwnd;
	uint64_t hmenu;
	uint32_t win_pid;
	uint32_t thread_id;
	uint32_t item_id;
	uint32_t item_pos;
	uint32_t flags;
	int32_t left;
	int32_t top;
	int32_t right;
	int32_t bottom;
	wchar_t text[256];
	wchar_t shortcut[64];
} linda_hook_menu_msg_t;

typedef struct {
	uint32_t event_kind;
	uint64_t hwnd;
	uint32_t win_pid;
	uint32_t thread_id;
	int32_t uia_event_id;
	int32_t prop_id;
	int32_t struct_change_type;
	int32_t control_type;
	int32_t bool_val;
	int32_t has_bool;
	double num_val;
	int32_t has_num;
	int64_t provider_lres;
	wchar_t name[256];
	wchar_t str_val[512];
} linda_hook_uia_msg_t;

typedef struct {
	uint32_t seq;
	uint32_t op;
	int64_t provider_lres;
	wchar_t value[2048];
} linda_hook_uia_value_req_t;

typedef struct {
	uint32_t seq;
	int32_t ok;
	int32_t has_value;
	int32_t is_readonly;
	int32_t has_readonly;
	wchar_t value[2048];
	int32_t has_extra;
	wchar_t extra[1024];
} linda_hook_uia_value_reply_t;
#pragma pack(pop)

/* Canonical ObjectSnapshot field limits */
#define BRIDGE_ID_MAX 96
#define BRIDGE_ROLE_MAX 32
#define BRIDGE_NAME_MAX 1024
#define BRIDGE_VALUE_MAX 2048
#define BRIDGE_DESC_MAX 1024
#define BRIDGE_SHORTCUT_MAX 128
#define BRIDGE_CLASS_MAX 128
#define BRIDGE_EXE_MAX 260
#define BRIDGE_MAX_STATES 24
#define BRIDGE_MAX_ACTIONS 4

typedef struct {
	char id[BRIDGE_ID_MAX];
	uint64_t session_id;
	char api[16]; /* "win32", "msaa", "ia2", "uia" */
	uint64_t hwnd;
	uint32_t win_pid;
	uint64_t linux_pid; /* 0 if unknown */
	char exe_name[BRIDGE_EXE_MAX];
	char arch[8]; /* "x86" or "x64" */
	char window_class_name[BRIDGE_CLASS_MAX];
	int32_t control_id;
	uint32_t window_style;
	uint32_t window_ex_style;
	uint32_t thread_id;

	char role[BRIDGE_ROLE_MAX];
	const char *states[BRIDGE_MAX_STATES];
	size_t state_count;

	bool has_name;
	wchar_t name[BRIDGE_NAME_MAX];
	bool has_value;
	wchar_t value[BRIDGE_VALUE_MAX];
	bool has_description;
	wchar_t description[BRIDGE_DESC_MAX];
	bool has_shortcut;
	wchar_t shortcut[BRIDGE_SHORTCUT_MAX];

	bool has_location;
	int32_t left;
	int32_t top;
	int32_t width;
	int32_t height;

	bool has_level;
	int32_t level;
	bool has_index_in_group;
	int32_t index_in_group;
	bool has_similar_items;
	int32_t similar_items_in_group;

	const char *actions[BRIDGE_MAX_ACTIONS];
	size_t action_count;

	bool has_text;
	bool is_password;
	char parent_id[BRIDGE_ID_MAX];
	bool is_top_level;
	uint64_t snapshot_gen;

	char live_politeness[16];
	bool has_live_text;
	wchar_t live_text[BRIDGE_VALUE_MAX];
	int32_t vbuf_doc_handle;
	int32_t vbuf_id;

	bool has_row_number;
	int32_t row_number;
	bool has_column_number;
	int32_t column_number;
	bool has_row_span;
	int32_t row_span;
	bool has_column_span;
	int32_t column_span;
	bool has_row_count;
	int32_t row_count;
	bool has_column_count;
	int32_t column_count;
	char table_id[BRIDGE_ID_MAX];
	bool has_row_header_text;
	wchar_t row_header_text[BRIDGE_DESC_MAX];
	bool has_column_header_text;
	wchar_t column_header_text[BRIDGE_DESC_MAX];
} bridge_snapshot_t;

/* Cached object entry in obj_cache.c */
typedef enum {
	OBJ_KIND_WIN32 = 1,
	OBJ_KIND_MSAA = 2,
	OBJ_KIND_UIA = 3,
	OBJ_KIND_MENU = 4
} bridge_obj_kind_t;

typedef struct {
	char id[BRIDGE_ID_MAX];
	bridge_obj_kind_t kind;
	HWND hwnd;
	LONG obj_id;
	LONG child_id;
	uint64_t htree_item;
	uint32_t win_pid;
	uint32_t thread_id;
	bool is_password;
	IAccessible *pacc;
	void *pia2;
	void *pia2_text;
	void *pia2_edit;
	void *uia_elem; /* IUIAutomationElement* or IRawElementProviderSimple* */
	bool uia_is_provider;
	linda_hook_menu_msg_t menu_info;
	uint64_t last_used_seq;
} bridge_cached_obj_t;

/* Process info cache */
typedef struct {
	uint32_t win_pid;
	uint64_t linux_pid;
	bool is_wow64;
	char exe_name[BRIDGE_EXE_MAX];
	char arch[8];
} bridge_proc_info_t;

/* Global bridge state (owned by main.c, STA UI thread only) */
extern linda_ipc_client_t *g_ipc_client;
extern uint64_t g_session_id;
extern uint64_t g_self_linux_pid;
extern DWORD g_self_win_pid;
extern DWORD g_helper32_win_pid;
extern HWND g_sink_hwnd;
extern HWND g_helper32_hwnd;
extern HMODULE g_hook64_mod;
extern HOOKPROC g_hook64_proc;

/* Common utility helpers (main.c) */
void bridge_fmt_hex64(char *out, size_t cap, uint64_t v);
void bridge_fmt_i64(char *out, size_t cap, int64_t v);
bool bridge_parse_hex64(const char *s, uint64_t *out);
void bridge_mask_wstr(wchar_t *s);
bool bridge_is_hwnd_password(HWND hwnd);
void bridge_normalize_class_name(const wchar_t *raw_cls, char *out_utf8, size_t cap);
bool bridge_get_proc_info(uint32_t win_pid, bridge_proc_info_t *out_info);
void bridge_snapshot_init(bridge_snapshot_t *snap, HWND hwnd, const char *id);
void bridge_snapshot_add_state(bridge_snapshot_t *snap, const char *state_name);
bool bridge_snapshot_has_state(const bridge_snapshot_t *snap, const char *state_name);
void bridge_snapshot_add_action(bridge_snapshot_t *snap, const char *action_name);
void bridge_json_append_wstr(linda_json_buf_t *jb, const wchar_t *ws);
void bridge_snapshot_to_json(const bridge_snapshot_t *snap, linda_json_buf_t *jb);
bool bridge_ensure_thread_hooked(DWORD tid, uint32_t win_pid);
bool bridge_vbuf_ensure_hook(HWND hwnd);
bool bridge_send_uia_hook_query(HWND hwnd, LRESULT *out_lres);
void bridge_on_uia_reply(uint32_t seq, LRESULT lres);
bool bridge_prepare_uia_value_op(HWND hwnd);
bool bridge_send_uia_value_op(
	HWND hwnd,
	int64_t provider_lres,
	uint32_t op,
	const wchar_t *set_val,
	linda_hook_uia_value_reply_t *out_reply,
	bool *out_maybe_consumed
);
void bridge_on_uia_value_reply(const linda_hook_uia_value_reply_t *reply);
void bridge_build_menu_snapshot(const linda_hook_menu_msg_t *msg, const char *id, bridge_snapshot_t *snap);

/* obj_cache.c */
void obj_cache_init(void);
void obj_cache_shutdown(void);
bridge_cached_obj_t *obj_cache_find(const char *id);
bridge_cached_obj_t *obj_cache_upsert_win32(HWND hwnd, LONG obj_id, LONG child_id, uint64_t htree_item);
bridge_cached_obj_t *obj_cache_upsert_msaa(
	HWND hwnd,
	LONG obj_id,
	LONG child_id,
	IAccessible *pacc,
	void *pia2,
	void *pia2_text,
	void *pia2_edit
);
bridge_cached_obj_t *obj_cache_upsert_msaa_lres(
	HWND hwnd,
	LONG child_id,
	IAccessible *pacc,
	void *pia2,
	void *pia2_text,
	void *pia2_edit
);
bridge_cached_obj_t *obj_cache_upsert_uia(HWND hwnd, void *uia_ptr, bool is_provider, bool is_password);
bridge_cached_obj_t *obj_cache_upsert_menu(const linda_hook_menu_msg_t *msg);
/* A copy of a cache entry whose COM pointers it holds a reference on of its own. A call that may pump
 * messages, as every cross-process COM call and SendMessage does, can run a WinEvent or RPC handler that
 * replaces or frees the entry, releasing the pointers it held; a held copy outlives that. */
void obj_cache_hold(bridge_cached_obj_t *copy, const bridge_cached_obj_t *entry);
void obj_cache_drop(bridge_cached_obj_t *copy);
void obj_cache_purge_hwnd(HWND hwnd);
void obj_cache_purge_pid(uint32_t win_pid);
uint64_t obj_cache_next_gen(void);

/* win32_enrich.c (F8) */
bool win32_is_known_control(HWND hwnd);
bool win32_enrich_snapshot(HWND hwnd, LONG obj_id, LONG child_id, uint64_t htree_item, bridge_snapshot_t *snap);
bool win32_navigate(
	const bridge_cached_obj_t *obj,
	const char *direction,
	bridge_snapshot_t *out_snap
);
bool win32_do_action(const bridge_cached_obj_t *obj, int32_t action_index, const char *action_name);
bool win32_set_value(const bridge_cached_obj_t *obj, const wchar_t *value);
bool win32_set_focus(const bridge_cached_obj_t *obj);
bool win32_hit_test(HWND hwnd, int32_t x, int32_t y, bridge_snapshot_t *out_snap);
bool win32_get_focused_in_hwnd(HWND hwnd, bridge_snapshot_t *out_snap);
void win32_remote_read_wstr(HANDLE hproc, const void *remote_ptr, wchar_t *out, size_t max_chars);

/* msaa_ia2.c (F7) */
bool msaa_query_snapshot(
	HWND hwnd,
	LONG obj_id,
	LONG child_id,
	bridge_snapshot_t *out_snap,
	bridge_cached_obj_t **out_cached
);
bool msaa_navigate(const bridge_cached_obj_t *obj, const char *direction, bridge_snapshot_t *out_snap);
bool msaa_do_action(const bridge_cached_obj_t *obj, int32_t action_index);
bool msaa_set_value(const bridge_cached_obj_t *obj, const wchar_t *value);
bool msaa_set_focus(const bridge_cached_obj_t *obj);
bool msaa_hit_test(HWND hwnd, int32_t x, int32_t y, bridge_snapshot_t *out_snap);
bool msaa_snapshot_from_lres(HWND hwnd, int64_t provider_lres, int32_t child_id, bridge_snapshot_t *out_snap);
void msaa_discard_lres(int64_t provider_lres);
bool msaa_cached_unique_id_key(const bridge_cached_obj_t *cached, char *out_key, size_t cap);
bool msaa_is_identity_id(const char *id);
bool msaa_query_cached_snapshot(const bridge_cached_obj_t *cached, bridge_snapshot_t *out_snap);

/* uia.cpp (F9) */
void uia_init(void);
void uia_shutdown(void);
bool uia_is_available(void);
bool uia_has_provider(HWND hwnd);
bool uia_query_provider_snapshot(HWND hwnd, bridge_snapshot_t *out_snap);
bool uia_query_element_snapshot(HWND hwnd, bridge_snapshot_t *out_snap);
bool uia_query_hwnd_snapshot(HWND hwnd, bridge_snapshot_t *out_snap);
bool uia_query_cached_snapshot(bridge_cached_obj_t *cached, bridge_snapshot_t *out_snap);
bool uia_query_focused_provider(HWND hwnd, bridge_snapshot_t *out_snap);
bool uia_query_focused_element_non_stub(HWND hwnd, bridge_snapshot_t *out_snap);
bool uia_get_focused(HWND fg_hwnd, bridge_snapshot_t *out_snap);
bool uia_navigate(const bridge_cached_obj_t *obj, const char *direction, bridge_snapshot_t *out_snap);
bool uia_do_action(const bridge_cached_obj_t *obj, int32_t action_index, const char *action_name);
bool uia_set_value(const bridge_cached_obj_t *obj, const wchar_t *value);
bool uia_set_focus(const bridge_cached_obj_t *obj);
bool uia_hit_test_provider(HWND hwnd, int32_t x, int32_t y, bridge_snapshot_t *out_snap);
bool uia_hit_test_element_non_stub(HWND hwnd, int32_t x, int32_t y, bridge_snapshot_t *out_snap);
bool uia_hit_test(HWND hwnd, int32_t x, int32_t y, bridge_snapshot_t *out_snap);
void uia_release_obj(void *uia_ptr, bool is_provider);
bool uia_snapshot_from_lres(HWND hwnd, int64_t provider_lres, bridge_snapshot_t *out_snap);
void uia_extract_lres_live_text(int64_t provider_lres, wchar_t *out, size_t cap);
void uia_discard_lres(int64_t provider_lres);
bool uia_find_fragment_by_name(HWND hwnd, const wchar_t *name, bridge_snapshot_t *out_snap);
bool uia_cached_stable_key(const bridge_cached_obj_t *cached, char *out_key, size_t cap);
int64_t uia_marshal_cached_provider(const bridge_cached_obj_t *cached);

/* text.c (F10 Edit/RichEdit/IA2) */
bool text_handle_op(
	const bridge_cached_obj_t *obj,
	const char *op,
	const linda_json_value_t *params,
	linda_json_buf_t *out_res,
	int32_t *out_err_code,
	char **out_err_msg
);
bool text_ia2_query_has_text(void *pia2_text);

/* text_uia.cpp (F10 UIA TextPattern) */
void text_uia_shutdown(void);
void text_uia_purge_hwnd(HWND hwnd);
bool text_uia_has_text(void *uia_ptr, bool is_provider);
bool text_uia_handle_op(
	const bridge_cached_obj_t *obj,
	const char *op,
	const linda_json_value_t *params,
	linda_json_buf_t *out_res,
	int32_t *out_err_code,
	char **out_err_msg
);

/* events.c (F6) */
void events_init(void);
void events_shutdown(void);
bool events_is_activatable_foreground_root(HWND hwnd);
HWND events_resolve_effective_foreground(HWND hwnd);
bool events_get_active_menu_snapshot(DWORD win_pid, bridge_snapshot_t *out_snap);
void events_emit_foreground(HWND hwnd);
void events_emit_focus_hwnd(HWND hwnd, LONG obj_id, LONG child_id);
void events_set_caret_probe_hwnd(HWND hwnd);
void events_handle_hook_menu(const linda_hook_menu_msg_t *msg);
void events_handle_hook_uia(const linda_hook_uia_msg_t *msg);

/* Unified object resolver used by main.c RPCs and events.c */
bool bridge_resolve_hwnd_snapshot(HWND hwnd, LONG obj_id, LONG child_id, bridge_snapshot_t *out_snap);
bool bridge_resolve_focus_hwnd_snapshot(HWND hwnd, LONG obj_id, LONG child_id, bridge_snapshot_t *out_snap);
bool bridge_resolve_id_snapshot(const char *id, bridge_snapshot_t *out_snap);
bool bridge_get_focused_snapshot(bridge_snapshot_t *out_snap, HWND *out_fg);

#ifdef __cplusplus
}
#endif

#endif /* LINDA_WINE_BRIDGE_H */
