#include "walkers.h"
#include "role_map.h"

#include <richedit.h>
#include <cstdio>
#include <vector>

namespace linda_browse {

namespace {

bool is_read_only_text_hwnd(HWND hwnd) {
	if (!hwnd || !IsWindow(hwnd)) return false;
	wchar_t cls[64];
	cls[0] = L'\0';
	GetClassNameW(hwnd, cls, 64);
	bool is_edit = (_wcsicmp(cls, L"Edit") == 0);
	bool is_rich = (_wcsicmp(cls, L"RICHEDIT50W") == 0 || _wcsicmp(cls, L"RichEdit20W") == 0 ||
		_wcsicmp(cls, L"RichEdit20A") == 0 || _wcsicmp(cls, L"RichEdit") == 0);
	if (!is_edit && !is_rich) return false;
	LONG_PTR style = GetWindowLongPtrW(hwnd, GWL_STYLE);
	return (style & ES_READONLY) != 0;
}

}  // namespace

bool walk_win32_text_render(
	HWND hwnd,
	BrowseDoc &doc,
	StreamBuffer &out_stream,
	int32_t subtree_root_id,
	bool is_update
) {
	if (!is_read_only_text_hwnd(hwnd)) {
		return false;
	}
	int len = GetWindowTextLengthW(hwnd);
	if (len < 0) len = 0;
	if (len > 512 * 1024) len = 512 * 1024;
	std::wstring text(static_cast<size_t>(len) + 1, L'\0');
	if (len > 0) {
		int copied = GetWindowTextW(hwnd, &text[0], len + 1);
		text.resize(copied >= 0 ? static_cast<size_t>(copied) : 0);
	} else {
		text.clear();
	}

	uint32_t mark = out_stream.unit_count();
	if (is_update && subtree_root_id > 0) {
		if (!out_stream.begin_update(doc.doc_handle, subtree_root_id)) return false;
	}

	int32_t root_id = (is_update && subtree_root_id > 0) ? subtree_root_id : 1;
	std::vector<StreamAttr> doc_attrs;
	append_role_and_states_attrs(NVDA_ROLE_DOCUMENT, NVDA_STATE_READONLY | NVDA_STATE_FOCUSABLE, doc_attrs);
	if (!out_stream.open_control(doc.doc_handle, root_id, 1u, doc_attrs)) {
		if (is_update) {
			out_stream.end_update();
			out_stream.truncate(mark);
		}
		return false;
	}

	auto rnode = std::make_unique<BrowseNode>();
	rnode->id = root_id;
	rnode->parent_id = 0;
	rnode->backend = NodeBackend::Win32Text;
	rnode->hwnd = hwnd;
	rnode->role = NVDA_ROLE_DOCUMENT;
	rnode->states_mask = NVDA_STATE_READONLY | NVDA_STATE_FOCUSABLE;
	rnode->has_text = true;
	rnode->stable_key = "win32doc:1";
	BrowseNode *stored_root = doc.add_node(std::move(rnode));

	size_t pos = 0;
	int32_t line_idx = 0;
	while (pos <= text.size()) {
		size_t nl = text.find(L'\n', pos);
		std::wstring line = (nl == std::wstring::npos) ? text.substr(pos) : text.substr(pos, nl - pos);
		if (!line.empty() && line.back() == L'\r') {
			line.pop_back();
		}
		char kbuf[32];
		std::snprintf(kbuf, sizeof(kbuf), "win32line:%d", line_idx);
		int32_t lid = doc.reserve_node_id(kbuf);
		std::vector<StreamAttr> pattrs;
		append_role_and_states_attrs(NVDA_ROLE_PARAGRAPH, 0, pattrs);
		if (out_stream.open_control(doc.doc_handle, lid, 1u, pattrs)) {
			auto pnode = std::make_unique<BrowseNode>();
			pnode->id = lid;
			pnode->parent_id = root_id;
			pnode->backend = NodeBackend::Win32Text;
			pnode->hwnd = hwnd;
			pnode->line_index = line_idx;
			pnode->role = NVDA_ROLE_PARAGRAPH;
			pnode->stable_key = kbuf;
			doc.add_node(std::move(pnode));
			if (stored_root) stored_root->add_child(lid);
			out_stream.add_text(line.empty() ? L" " : line);
			out_stream.close_control();
		}
		line_idx++;
		if (nl == std::wstring::npos) break;
		pos = nl + 1;
	}

	out_stream.close_control();
	if (is_update) {
		out_stream.end_update();
	}
	return out_stream.unit_count() > 0;
}

}  // namespace linda_browse
