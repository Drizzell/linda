#ifndef LINDA_WINE_BROWSE_WALKERS_H
#define LINDA_WINE_BROWSE_WALKERS_H

#include "browse.h"
#include "doc_registry.h"
#include "stream_buf.h"

namespace linda_browse {

constexpr size_t kMaxWalkNodes = 32768;

/* MSHTML walker (in-proc IHTMLDocument2 via WM_HTML_GETOBJECT / QueryService) */
bool walk_mshtml_render(
	HWND hwnd,
	BrowseDoc &doc,
	StreamBuffer &out_stream,
	int32_t subtree_root_id,
	bool is_update
);

/* IA2 / MSAA walker */
bool walk_ia2_render(
	HWND hwnd,
	LONG obj_id,
	LONG child_id,
	BrowseDoc &doc,
	StreamBuffer &out_stream,
	int32_t subtree_root_id,
	bool is_update
);

/* UIA walker (in-proc IRawElementProviderSimple or out-of-proc IUIAutomationElement) */
bool walk_uia_render(
	HWND hwnd,
	bool prefer_provider,
	BrowseDoc &doc,
	StreamBuffer &out_stream,
	int32_t subtree_root_id,
	bool is_update
);

/* Win32 RichEdit / Edit read-only fallback */
bool walk_win32_text_render(
	HWND hwnd,
	BrowseDoc &doc,
	StreamBuffer &out_stream,
	int32_t subtree_root_id,
	bool is_update
);

/* Actions & queries */
bool actions_activate_node(BrowseDoc &doc, int32_t node_id, char *out_method, size_t method_cap);
bool actions_set_focus(BrowseDoc &doc, int32_t node_id);
bool actions_set_selection(
	BrowseDoc &doc,
	int32_t start_id,
	int32_t start_offset,
	int32_t end_id,
	int32_t end_offset
);
bool actions_scroll_to_node(BrowseDoc &doc, int32_t node_id);
bool actions_set_value(BrowseDoc &doc, int32_t node_id, const wchar_t *val);
bool actions_get_object(
	BrowseDoc &doc,
	int32_t node_id,
	linda_vbuf_result_t *out_res
);
int32_t actions_get_focus_node(BrowseDoc &doc);
int32_t actions_get_node_id_for_lres(BrowseDoc &doc, int64_t lres);
int32_t actions_get_node_id(
	BrowseDoc &doc,
	HWND hwnd,
	uint32_t provider_kind,
	int64_t lres,
	int32_t child_id,
	const char *stable_key_hint
);

/* Mutations / incremental updates */
bool mutations_build_update(BrowseDoc &doc, StreamBuffer &out_stream);

/* Shared helper to check if a UIA RuntimeId / IUnknown matches */
std::string uia_provider_stable_key(void *raw_provider, int32_t fallback_index);

}  // namespace linda_browse

#endif /* LINDA_WINE_BROWSE_WALKERS_H */
