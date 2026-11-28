#include "walkers.h"
#include "browse_uia_defs.h"
#include "role_map.h"

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <cwctype>

namespace linda_browse {

namespace {

std::wstring to_lower_copy(const std::wstring &s) {
	std::wstring out;
	out.reserve(s.size());
	for (wchar_t c : s) {
		out.push_back(static_cast<wchar_t>(std::towlower(c)));
	}
	return out;
}

std::wstring get_elem_attr(IHTMLElement *elem, const wchar_t *name) {
	if (!elem || !name) return std::wstring();
	BSTR bname = SysAllocString(name);
	if (!bname) return std::wstring();
	VARIANT v;
	VariantInit(&v);
	std::wstring out;
	if (SUCCEEDED(elem->getAttribute(bname, 0, &v))) {
		if (v.vt == VT_BSTR && v.bstrVal) {
			out.assign(v.bstrVal, SysStringLen(v.bstrVal));
		}
	}
	VariantClear(&v);
	SysFreeString(bname);
	return out;
}

struct MshtmlWalkCtx {
	BrowseDoc *doc = nullptr;
	StreamBuffer *stream = nullptr;
	HWND root_hwnd = nullptr;
	int32_t active_table_id = 0;
	int32_t table_row_idx = 0;
	int32_t table_col_idx = 0;
	int32_t table_rows = 0;
	int32_t table_cols = 0;
	size_t visited = 0;
};

void count_table_dims(IHTMLDOMNode *table_node, int32_t &out_rows, int32_t &out_cols) {
	out_rows = 0;
	out_cols = 0;
	if (!table_node) return;
	/* Walk TR descendants up to 1000 */
	std::vector<IHTMLDOMNode *> stack;
	table_node->AddRef();
	stack.push_back(table_node);
	size_t guard = 0;
	while (!stack.empty() && guard < 2048) {
		guard++;
		IHTMLDOMNode *cur = stack.back();
		stack.pop_back();
		IHTMLElement *el = nullptr;
		if (SUCCEEDED(cur->QueryInterface(IID_IHTMLElement, reinterpret_cast<void **>(&el))) && el) {
			BSTR btag = nullptr;
			if (SUCCEEDED(el->get_tagName(&btag)) && btag) {
				std::wstring tag = to_lower_copy(std::wstring(btag, SysStringLen(btag)));
				SysFreeString(btag);
				if (tag == L"tr") {
					out_rows++;
					long cols_in_row = 0;
					IHTMLDOMNode *child = nullptr;
					if (SUCCEEDED(cur->get_firstChild(&child)) && child) {
						while (child) {
							IHTMLElement *cel = nullptr;
							if (SUCCEEDED(child->QueryInterface(IID_IHTMLElement, reinterpret_cast<void **>(&cel))) &&
								cel) {
								BSTR ct = nullptr;
								if (SUCCEEDED(cel->get_tagName(&ct)) && ct) {
									std::wstring ctag = to_lower_copy(std::wstring(ct, SysStringLen(ct)));
									SysFreeString(ct);
									if (ctag == L"td" || ctag == L"th") cols_in_row++;
								}
								cel->Release();
							}
							IHTMLDOMNode *nx = nullptr;
							HRESULT nhr = child->get_nextSibling(&nx);
							child->Release();
							child = SUCCEEDED(nhr) ? nx : nullptr;
						}
					}
					if (cols_in_row > out_cols) out_cols = static_cast<int32_t>(cols_in_row);
					el->Release();
					cur->Release();
					continue;
				}
			}
			el->Release();
		}
		IHTMLDOMNode *ch = nullptr;
		if (SUCCEEDED(cur->get_firstChild(&ch)) && ch) {
			std::vector<IHTMLDOMNode *> rev;
			while (ch) {
				rev.push_back(ch);
				IHTMLDOMNode *nx = nullptr;
				HRESULT nhr = ch->get_nextSibling(&nx);
				ch = SUCCEEDED(nhr) ? nx : nullptr;
			}
			for (auto it = rev.rbegin(); it != rev.rend(); ++it) {
				stack.push_back(*it);
			}
		}
		cur->Release();
	}
	while (!stack.empty()) {
		stack.back()->Release();
		stack.pop_back();
	}
}

void walk_dom_node(
	MshtmlWalkCtx &ctx,
	IHTMLDOMNode *dom_node,
	int32_t parent_id,
	int32_t forced_id,
	uint32_t depth
) {
	if (!dom_node) {
		return;
	}
	if (depth >= kMaxWalkDepth || ctx.visited >= kMaxWalkNodes) {
		ctx.stream->set_truncated();
		return;
	}
	long ntype = 0;
	if (FAILED(dom_node->get_nodeType(&ntype))) return;

	if (ntype == 3 /* TEXT_NODE */) {
		VARIANT v;
		VariantInit(&v);
		if (SUCCEEDED(dom_node->get_nodeValue(&v)) && v.vt == VT_BSTR && v.bstrVal) {
			std::wstring txt(v.bstrVal, SysStringLen(v.bstrVal));
			ctx.stream->add_text(txt);
		}
		VariantClear(&v);
		return;
	}

	if (ntype != 1 /* ELEMENT_NODE */) {
		return;
	}

	IHTMLElement *elem = nullptr;
	if (FAILED(dom_node->QueryInterface(IID_IHTMLElement, reinterpret_cast<void **>(&elem))) || !elem) {
		return;
	}
	ctx.visited++;

	BSTR btag = nullptr;
	std::wstring tag;
	if (SUCCEEDED(elem->get_tagName(&btag)) && btag) {
		tag = to_lower_copy(std::wstring(btag, SysStringLen(btag)));
		SysFreeString(btag);
	}
	if (tag == L"script" || tag == L"style" || tag == L"head" || tag == L"noscript") {
		elem->Release();
		return;
	}

	std::wstring input_type = (tag == L"input") ? get_elem_attr(elem, L"type") : std::wstring();
	std::wstring aria_role = to_lower_copy(get_elem_attr(elem, L"role"));
	std::wstring aria_hidden = to_lower_copy(get_elem_attr(elem, L"aria-hidden"));
	if (aria_hidden == L"true") {
		elem->Release();
		return;
	}

	int32_t role = map_html_tag_to_nvda_role(tag, input_type);
	if (!aria_role.empty()) {
		int32_t ar = map_aria_role_to_nvda_role(aria_role);
		if (ar != NVDA_ROLE_UNKNOWN) role = ar;
	}
	if (forced_id == 1) {
		role = NVDA_ROLE_DOCUMENT;
	}
	if (role == NVDA_ROLE_UNKNOWN) {
		elem->Release();
		return;
	}

	char key_buf[48];
	std::snprintf(
		key_buf,
		sizeof(key_buf),
		"mshtml:%llx",
		static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(dom_node))
	);
	int32_t node_id = (forced_id > 0) ? forced_id : ctx.doc->reserve_node_id(key_buf);

	uint64_t states = 0;
	if (role == NVDA_ROLE_LINK) {
		if (!get_elem_attr(elem, L"href").empty() || aria_role == L"link") {
			states |= NVDA_STATE_LINKED | NVDA_STATE_FOCUSABLE;
		}
	}
	if (role == NVDA_ROLE_BUTTON || role == NVDA_ROLE_EDITABLETEXT || role == NVDA_ROLE_CHECKBOX ||
		role == NVDA_ROLE_RADIOBUTTON || role == NVDA_ROLE_COMBOBOX) {
		states |= NVDA_STATE_FOCUSABLE;
	}
	if (role == NVDA_ROLE_EDITABLETEXT) {
		if (to_lower_copy(input_type) == L"password") states |= NVDA_STATE_PROTECTED;
		if (tag == L"textarea") states |= NVDA_STATE_MULTILINE;
		states |= NVDA_STATE_EDITABLE;
	}
	if (role == NVDA_ROLE_CHECKBOX || role == NVDA_ROLE_RADIOBUTTON) {
		states |= NVDA_STATE_CHECKABLE;
		if (!get_elem_attr(elem, L"checked").empty()) {
			states |= NVDA_STATE_CHECKED;
		}
	}
	if (!get_elem_attr(elem, L"disabled").empty()) {
		states |= NVDA_STATE_UNAVAILABLE;
	}
	if (role == NVDA_ROLE_LIST || role == NVDA_ROLE_LISTITEM) {
		states |= NVDA_STATE_READONLY;
	}

	int32_t level = 0;
	if (tag.size() == 2 && tag[0] == L'h' && tag[1] >= L'1' && tag[1] <= L'6') {
		level = static_cast<int32_t>(tag[1] - L'0');
	} else {
		std::wstring al = get_elem_attr(elem, L"aria-level");
		if (!al.empty()) level = static_cast<int32_t>(wcstol(al.c_str(), nullptr, 10));
	}

	std::wstring name = get_elem_attr(elem, L"aria-label");
	if (name.empty() && role == NVDA_ROLE_GRAPHIC) {
		name = get_elem_attr(elem, L"alt");
	}
	if (name.empty()) {
		BSTR btitle = nullptr;
		if (SUCCEEDED(elem->get_title(&btitle)) && btitle) {
			name.assign(btitle, SysStringLen(btitle));
			SysFreeString(btitle);
		}
	}
	std::wstring val = get_elem_attr(elem, L"value");

	uint32_t flags = is_block_role(role) ? 1u : 0u;
	std::vector<StreamAttr> attrs;
	if (!tag.empty()) attrs.push_back({L"tag", tag});
	if (!aria_role.empty()) attrs.push_back({L"xml-roles", aria_role});
	else if (tag == L"nav") attrs.push_back({L"xml-roles", L"navigation"});
	else if (tag == L"main") attrs.push_back({L"xml-roles", L"main"});
	else if (tag == L"header") attrs.push_back({L"xml-roles", L"banner"});
	else if (tag == L"footer") attrs.push_back({L"xml-roles", L"contentinfo"});
	else if (tag == L"aside") attrs.push_back({L"xml-roles", L"complementary"});

	if (level > 0) {
		wchar_t lbuf[16];
		_snwprintf(lbuf, 16, L"%d", level);
		lbuf[15] = L'\0';
		attrs.push_back({L"level", lbuf});
	}

	int32_t prev_table_id = ctx.active_table_id;
	int32_t prev_row = ctx.table_row_idx;
	int32_t prev_col = ctx.table_col_idx;
	if (role == NVDA_ROLE_TABLE) {
		int32_t r = 0, c = 0;
		count_table_dims(dom_node, r, c);
		wchar_t ibuf[24];
		_snwprintf(ibuf, 24, L"%d", node_id);
		ibuf[23] = L'\0';
		attrs.push_back({L"table-id", ibuf});
		_snwprintf(ibuf, 24, L"%d", r);
		ibuf[23] = L'\0';
		attrs.push_back({L"table-rowcount", ibuf});
		_snwprintf(ibuf, 24, L"%d", c);
		ibuf[23] = L'\0';
		attrs.push_back({L"table-columncount", ibuf});
		if (aria_role == L"presentation" || aria_role == L"none") {
			attrs.push_back({L"table-layout", L"1"});
		}
		ctx.active_table_id = node_id;
		ctx.table_row_idx = 0;
		ctx.table_col_idx = 0;
	} else if (role == NVDA_ROLE_TABLEROW && ctx.active_table_id > 0) {
		ctx.table_row_idx++;
		ctx.table_col_idx = 0;
	} else if (
		(role == NVDA_ROLE_TABLECELL || role == NVDA_ROLE_TABLECOLUMNHEADER || role == NVDA_ROLE_TABLEROWHEADER) &&
		ctx.active_table_id > 0
	) {
		ctx.table_col_idx++;
		wchar_t ibuf[24];
		_snwprintf(ibuf, 24, L"%d", ctx.active_table_id);
		ibuf[23] = L'\0';
		attrs.push_back({L"table-id", ibuf});
		_snwprintf(ibuf, 24, L"%d", ctx.table_row_idx > 0 ? ctx.table_row_idx : 1);
		ibuf[23] = L'\0';
		attrs.push_back({L"table-rownumber", ibuf});
		_snwprintf(ibuf, 24, L"%d", ctx.table_col_idx);
		ibuf[23] = L'\0';
		attrs.push_back({L"table-columnnumber", ibuf});
	}

	if (!name.empty()) {
		attrs.push_back({L"name", name});
		if (role == NVDA_ROLE_CHECKBOX || role == NVDA_ROLE_RADIOBUTTON ||
			role == NVDA_ROLE_EDITABLETEXT || role == NVDA_ROLE_COMBOBOX) {
			attrs.push_back({L"alwaysReportName", L"true"});
		}
	}
	append_role_and_states_attrs(role, states, attrs);

	if (!ctx.stream->open_control(ctx.doc->doc_handle, node_id, flags, attrs)) {
		ctx.active_table_id = prev_table_id;
		ctx.table_row_idx = prev_row;
		ctx.table_col_idx = prev_col;
		elem->Release();
		return;
	}

	auto bnode = std::make_unique<BrowseNode>();
	bnode->id = node_id;
	bnode->parent_id = parent_id;
	bnode->backend = NodeBackend::Mshtml;
	bnode->hwnd = ctx.root_hwnd;
	elem->AddRef();
	bnode->com_ptr = elem;
	bnode->role = role;
	bnode->states_mask = states;
	bnode->level = level;
	bnode->table_id = ctx.active_table_id;
	bnode->table_row_idx =
		((role == NVDA_ROLE_TABLECELL || role == NVDA_ROLE_TABLECOLUMNHEADER || role == NVDA_ROLE_TABLEROWHEADER) &&
		 ctx.active_table_id > 0)
			? (ctx.table_row_idx > 0 ? ctx.table_row_idx : 1)
			: ctx.table_row_idx;
	bnode->table_col_idx = ctx.table_col_idx;
	bnode->is_password = (states & NVDA_STATE_PROTECTED) != 0;
	bnode->has_text = (role == NVDA_ROLE_EDITABLETEXT);
	bnode->name = name;
	bnode->value = val;
	bnode->stable_key = key_buf;
	BrowseNode *stored = ctx.doc->add_node(std::move(bnode));
	if (parent_id > 0 && stored) {
		BrowseNode *pnode = ctx.doc->find_node(parent_id);
		if (pnode) pnode->add_child(stored->id);
	}

	uint32_t before_units = ctx.stream->unit_count();
	IHTMLDOMNode *child = nullptr;
	if (SUCCEEDED(dom_node->get_firstChild(&child)) && child) {
		while (child) {
			walk_dom_node(ctx, child, node_id, 0, depth + 1);
			IHTMLDOMNode *nx = nullptr;
			HRESULT nhr = child->get_nextSibling(&nx);
			child->Release();
			child = SUCCEEDED(nhr) ? nx : nullptr;
		}
	}
	if (ctx.stream->unit_count() == before_units) {
		if (role == NVDA_ROLE_EDITABLETEXT && !val.empty()) {
			std::wstring shown = (states & NVDA_STATE_PROTECTED) ? std::wstring(val.size(), L'*') : val;
			ctx.stream->add_text(shown);
		} else if (role == NVDA_ROLE_BUTTON && !val.empty()) {
			ctx.stream->add_text(val);
		} else if (!name.empty() && (role == NVDA_ROLE_GRAPHIC || role == NVDA_ROLE_BUTTON || role == NVDA_ROLE_LINK)) {
			ctx.stream->add_text(name);
		}
	}
	if (ctx.stream->unit_count() == before_units && needs_empty_space_text(role, name)) {
		ctx.stream->add_text(L" ");
	}

	if (role == NVDA_ROLE_TABLE) {
		ctx.active_table_id = prev_table_id;
		ctx.table_row_idx = prev_row;
		ctx.table_col_idx = prev_col;
	}

	ctx.stream->close_control();
	elem->Release();
}

}  // namespace

bool walk_mshtml_render(
	HWND hwnd,
	BrowseDoc &doc,
	StreamBuffer &out_stream,
	int32_t subtree_root_id,
	bool is_update
) {
	if (!hwnd || !IsWindow(hwnd)) return false;

	IHTMLDOMNode *target_node = nullptr;
	int32_t parent_id = 0;

	if (is_update && subtree_root_id > 1) {
		BrowseNode *existing = doc.find_node(subtree_root_id);
		if (!existing || existing->backend != NodeBackend::Mshtml || !existing->com_ptr) {
			return false;
		}
		parent_id = existing->parent_id;
		auto *el = static_cast<IHTMLElement *>(existing->com_ptr);
		if (FAILED(el->QueryInterface(IID_IHTMLDOMNode, reinterpret_cast<void **>(&target_node))) || !target_node) {
			return false;
		}
	} else {
		IHTMLDocument2 *html_doc = nullptr;
		UINT wm_html = RegisterWindowMessageW(L"WM_HTML_GETOBJECT");
		if (wm_html) {
			DWORD_PTR lres = 0;
			if (SendMessageTimeoutW(hwnd, wm_html, 0, 0, SMTO_ABORTIFHUNG, 300, &lres) && lres) {
				ObjectFromLresult(lres, IID_IHTMLDocument2, 0, reinterpret_cast<void **>(&html_doc));
			}
		}
		if (!html_doc) {
			IServiceProvider *psp = nullptr;
			if (AccessibleObjectFromWindow(
					hwnd, OBJID_CLIENT, IID_IServiceProvider, reinterpret_cast<void **>(&psp)
				) == S_OK &&
				psp) {
				IUnknown *raw_doc = nullptr;
				if (SUCCEEDED(psp->QueryService(
						IID_IHTMLDocument2, IID_IHTMLDocument2, reinterpret_cast<void **>(&raw_doc)
					)) &&
					raw_doc) {
					if (FAILED(raw_doc->QueryInterface(IID_IHTMLDocument2, reinterpret_cast<void **>(&html_doc)))) {
						html_doc = nullptr;
					}
					raw_doc->Release();
				}
				psp->Release();
			}
		}
		if (!html_doc) {
			return false;
		}

		IHTMLElement *body = nullptr;
		if (FAILED(html_doc->get_body(&body)) || !body) {
			html_doc->Release();
			return false;
		}
		if (FAILED(body->QueryInterface(IID_IHTMLDOMNode, reinterpret_cast<void **>(&target_node))) || !target_node) {
			body->Release();
			html_doc->Release();
			return false;
		}
		body->Release();

		if (doc.doc_com_ptr) {
			static_cast<IUnknown *>(doc.doc_com_ptr)->Release();
		}
		doc.doc_com_ptr = html_doc; /* Takes ref */
	}

	MshtmlWalkCtx ctx;
	ctx.doc = &doc;
	ctx.stream = &out_stream;
	ctx.root_hwnd = hwnd;
	if (is_update && subtree_root_id > 1) {
		BrowseNode *existing = doc.find_node(subtree_root_id);
		if (existing) {
			if (existing->role == NVDA_ROLE_TABLE) {
				BrowseNode *p = doc.find_node(existing->parent_id);
				if (p && p->table_id > 0) {
					ctx.active_table_id = p->table_id;
					ctx.table_row_idx = p->table_row_idx;
					ctx.table_col_idx = p->table_col_idx;
				}
			} else if (existing->table_id > 0) {
				ctx.active_table_id = existing->table_id;
				if (existing->role == NVDA_ROLE_TABLEROW) {
					ctx.table_row_idx = (existing->table_row_idx > 0) ? (existing->table_row_idx - 1) : 0;
					ctx.table_col_idx = 0;
				} else if (
					existing->role == NVDA_ROLE_TABLECELL ||
					existing->role == NVDA_ROLE_TABLECOLUMNHEADER ||
					existing->role == NVDA_ROLE_TABLEROWHEADER
				) {
					ctx.table_row_idx = existing->table_row_idx;
					ctx.table_col_idx = (existing->table_col_idx > 0) ? (existing->table_col_idx - 1) : 0;
				} else {
					ctx.table_row_idx = existing->table_row_idx;
					ctx.table_col_idx = existing->table_col_idx;
				}
			}
		}
	}

	uint32_t mark = out_stream.unit_count();
	uint32_t after_header = mark;
	if (is_update && subtree_root_id > 0) {
		if (!out_stream.begin_update(doc.doc_handle, subtree_root_id)) {
			target_node->Release();
			return false;
		}
		after_header = out_stream.unit_count();
	}
	walk_dom_node(ctx, target_node, parent_id, is_update ? subtree_root_id : 1, (is_update && subtree_root_id > 1) ? 1u : 0u);
	if (is_update) {
		out_stream.end_update();
		if (out_stream.unit_count() == after_header) {
			out_stream.truncate(mark);
			target_node->Release();
			return false;
		}
	}
	target_node->Release();
	return out_stream.unit_count() > 0;
}

}  // namespace linda_browse
