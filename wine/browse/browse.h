#ifndef LINDA_WINE_BROWSE_H
#define LINDA_WINE_BROWSE_H

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif

#include <windows.h>

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Cross-bitness (x64 <-> x86 WoW64) COPYDATA tags and operations */
#define LINDA_COPYDATA_VBUF_REQ 0x4C445631u /* 'LDV1' */
#define LINDA_COPYDATA_VBUF_REPLY 0x4C445632u /* 'LDV2' */
#define LINDA_COPYDATA_VBUF_EVENT 0x4C445633u /* 'LDV3' */

#define LINDA_VBUF_OP_RENDER 1u
#define LINDA_VBUF_OP_UPDATE 2u
#define LINDA_VBUF_OP_DESTROY 3u
#define LINDA_VBUF_OP_ACTIVATE_NODE 4u
#define LINDA_VBUF_OP_SET_FOCUS 5u
#define LINDA_VBUF_OP_SET_SELECTION 6u
#define LINDA_VBUF_OP_SCROLL_TO_NODE 7u
#define LINDA_VBUF_OP_GET_OBJECT 8u
#define LINDA_VBUF_OP_GET_FOCUS_NODE 9u
#define LINDA_VBUF_OP_GET_NODE_ID 10u
#define LINDA_VBUF_OP_SET_VALUE 11u

#define LINDA_VBUF_BACKEND_MAX 16u
#define LINDA_VBUF_MAPNAME_MAX 64u
#define LINDA_VBUF_INLINE_MAX (64u * 1024u)

#define LINDA_VBUF_SHM_THRESHOLD (256u * 1024u)

#pragma pack(push, 1)
/* Fixed-width POD for WM_COPYDATA across 64-bit bridge and 32/64-bit hooks */
typedef struct {
	uint32_t seq;
	uint32_t op;
	uint32_t hwnd;
	int32_t obj_id;
	int32_t child_id;
	int32_t doc_handle;
	int32_t node_id;
	int32_t start_offset;
	int32_t end_id;
	int32_t end_offset;
	uint32_t reply_hwnd;
	int64_t extra_lres;
	wchar_t text_arg[1024];
} linda_vbuf_copydata_req_t;

typedef struct {
	char role[32];
	char api[16];
	uint64_t states_mask;
	uint32_t hwnd;
	int32_t doc_handle;
	int32_t node_id;
	int32_t left;
	int32_t top;
	int32_t width;
	int32_t height;
	int32_t level;
	int32_t index_in_group;
	int32_t similar_items;
	uint8_t has_location;
	uint8_t has_level;
	uint8_t has_index_in_group;
	uint8_t has_similar_items;
	uint8_t has_text;
	uint8_t is_password;
	uint8_t has_name;
	uint8_t has_value;
	uint8_t has_description;
	uint8_t has_shortcut;
	uint8_t action_count;
	char actions[4][16];
	char live_politeness[16];
	wchar_t name[512];
	wchar_t value[512];
	wchar_t description[256];
	wchar_t shortcut[64];
} linda_vbuf_wire_snap_t;

typedef struct {
	uint32_t seq;
	uint32_t op;
	int32_t ok;
	int32_t doc_handle;
	int32_t root_id;
	int32_t node_id;
	uint32_t unit_count;
	uint32_t byte_len;
	uint32_t inline_bytes;
	uint32_t truncated;
	int64_t provider_lres;
	uint32_t provider_kind; /* 0 = none, 1 = UIA IRawElementProviderSimple, 2 = MSAA IAccessible */
	int32_t provider_child_id;
	char backend[LINDA_VBUF_BACKEND_MAX];
	char method[32];
	char map_name[LINDA_VBUF_MAPNAME_MAX]; /* Optional Local\... Win32 file mapping for > 64 KiB */
	uint8_t has_snap;
	linda_vbuf_wire_snap_t snap;
	/* Followed by inline_bytes UTF-16LE bytes when inline_bytes > 0 */
} linda_vbuf_copydata_reply_t;

typedef struct {
	uint32_t hwnd;
	int32_t doc_handle;
	int32_t node_id;
	uint32_t kind; /* 1 = dirty/mutation */
} linda_vbuf_copydata_event_t;
#pragma pack(pop)

/* Callback invoked by in-proc hook / bridge to request a reply via WM_COPYDATA or out-of-proc */
typedef struct {
	int32_t ok;
	int32_t doc_handle;
	int32_t root_id;
	int32_t node_id;
	uint32_t unit_count;
	uint32_t truncated;
	int64_t provider_lres;
	uint32_t provider_kind;
	int32_t provider_child_id;
	char backend[LINDA_VBUF_BACKEND_MAX];
	char method[32];
	uint16_t *units; /* Heap-allocated UTF-16LE buffer, freed by caller via LindaBrowseFree */
	uint8_t has_snap;
	linda_vbuf_wire_snap_t snap;
	uint8_t unanswered; /* Set by send_copydata_req when the application did not answer in time */
} linda_vbuf_result_t;

#ifdef LINDA_BROWSE_BUILD_DLL
#define LINDA_BROWSE_EXPORT __declspec(dllexport)
#else
#define LINDA_BROWSE_EXPORT
#endif

/* Exported DLL functions (linda_browse64.dll / linda_browse32.dll) */
LINDA_BROWSE_EXPORT int WINAPI LindaBrowseDispatch(
	const linda_vbuf_copydata_req_t *req,
	linda_vbuf_result_t *out_res
);
LINDA_BROWSE_EXPORT void WINAPI LindaBrowseNotifyUiaEvent(
	HWND hwnd,
	void *provider_ptr,
	int32_t event_id,
	int32_t prop_id
);
LINDA_BROWSE_EXPORT void WINAPI LindaBrowseReleaseDoc(int32_t doc_handle);
LINDA_BROWSE_EXPORT void WINAPI LindaBrowseReleaseAll(void);
LINDA_BROWSE_EXPORT void WINAPI LindaBrowseFree(void *ptr);

/* Static library API linked into linda_wine_bridge64.exe (liblinda_browse64.a) */
bool browse_bridge_render(
	HWND hwnd,
	LONG obj_id,
	LONG child_id,
	int32_t requested_doc_handle,
	linda_vbuf_result_t *out_res
);
bool browse_bridge_update(int32_t doc_handle, linda_vbuf_result_t *out_res);
bool browse_bridge_destroy(int32_t doc_handle);
bool browse_bridge_activate_node(int32_t doc_handle, int32_t node_id, char *out_method, size_t method_cap);
bool browse_bridge_set_focus(int32_t doc_handle, int32_t node_id);
bool browse_bridge_set_selection(
	int32_t doc_handle,
	int32_t start_id,
	int32_t start_offset,
	int32_t end_id,
	int32_t end_offset
);
bool browse_bridge_scroll_to_node(int32_t doc_handle, int32_t node_id);
bool browse_bridge_get_object(int32_t doc_handle, int32_t node_id, linda_vbuf_result_t *out_res);
bool browse_bridge_get_focus_node(int32_t doc_handle, int32_t *out_node_id);
bool browse_bridge_get_node_id(
	int32_t doc_handle,
	HWND hwnd,
	uint32_t provider_kind,
	int64_t provider_lres,
	int32_t child_id,
	const char *stable_key_hint,
	int32_t *out_node_id
);
bool browse_bridge_set_value(int32_t doc_handle, int32_t node_id, const wchar_t *val);
void browse_bridge_on_win_event(DWORD event, HWND hwnd, LONG id_object, LONG id_child);
void browse_bridge_on_uia_event(HWND hwnd, int32_t event_id, int32_t prop_id, void *provider_ptr);
void browse_bridge_on_window_destroy(HWND hwnd);
void browse_bridge_poll_mutations(
	void (*emit_update_cb)(int32_t doc_handle, const uint16_t *units, uint32_t unit_count),
	void (*emit_destroy_cb)(int32_t doc_handle)
);
void browse_bridge_register_remote_doc(int32_t doc_handle, HWND hwnd, const char *backend);
bool browse_bridge_get_doc_hwnd(int32_t doc_handle, HWND *out_hwnd, bool *out_is_remote);
int32_t browse_bridge_find_doc_for_hwnd(HWND hwnd);
void browse_bridge_mark_remote_dirty(int32_t doc_handle, int32_t node_id);
void browse_bridge_shutdown(void);

/* Callback table implemented by bridge64 (or default no-op in DLL) */
typedef struct {
	bool (*send_copydata_req)(HWND target_hwnd, const linda_vbuf_copydata_req_t *req, linda_vbuf_result_t *out_res);
	bool (*send_event_to_sink)(const linda_vbuf_copydata_event_t *ev);
} linda_browse_host_hooks_t;

void browse_set_host_hooks(const linda_browse_host_hooks_t *hooks);

#ifdef __cplusplus
}
#endif

#endif /* LINDA_WINE_BROWSE_H */
