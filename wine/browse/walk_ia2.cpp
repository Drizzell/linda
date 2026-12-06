#include "walkers.h"
#include "browse_uia_defs.h"
#include "role_map.h"

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <cwctype>
#include <unordered_map>

namespace linda_browse {

namespace {

constexpr wchar_t kEmbeddedObjChar = 0xFFFC;

std::wstring to_lower_copy(const std::wstring &s) {
	std::wstring out;
	out.reserve(s.size());
	for (wchar_t c : s) {
		out.push_back(static_cast<wchar_t>(std::towlower(c)));
	}
	return out;
}

void parse_ia2_attributes(
	const std::wstring &raw,
	std::unordered_map<std::wstring, std::wstring> &out_map
) {
	/* Semicolon-separated key:value pairs with optional backslash escapes */
	std::wstring cur_key, cur_val;
	bool in_val = false;
	for (size_t i = 0; i < raw.size(); ++i) {
		wchar_t c = raw[i];
		if (c == L'\\' && i + 1 < raw.size()) {
			wchar_t next = raw[++i];
			if (in_val) cur_val.push_back(next);
			else cur_key.push_back(next);
			continue;
		}
		if (!in_val && c == L':') {
			in_val = true;
			continue;
		}
		if (c == L';') {
			if (!cur_key.empty()) {
				out_map[to_lower_copy(cur_key)] = cur_val;
			}
			cur_key.clear();
			cur_val.clear();
			in_val = false;
			continue;
		}
		if (in_val) cur_val.push_back(c);
		else cur_key.push_back(c);
	}
	if (!cur_key.empty()) {
		out_map[to_lower_copy(cur_key)] = cur_val;
	}
}

template <typename T>
void query_ia2_service(IServiceProvider *psp, const GUID &riid, T **out) {
	if (!psp || !out || *out) return;
	IUnknown *raw = nullptr;
	if (SUCCEEDED(psp->QueryService(LINDA_BROWSE_IID_IAccessible2, riid, reinterpret_cast<void **>(&raw))) &&
		raw) {
		if (FAILED(raw->QueryInterface(riid, reinterpret_cast<void **>(out)))) {
			*out = nullptr;
		}
		raw->Release();
	}
}

void query_ia2_interfaces(
	IAccessible *pacc,
	LindaIA2 **out_ia2,
	LindaIA2Text **out_text,
	LindaIA2Table2 **out_table2,
	LindaIA2TableCell **out_cell,
	LindaIA2Action **out_action
) {
	*out_ia2 = nullptr;
	*out_text = nullptr;
	*out_table2 = nullptr;
	*out_cell = nullptr;
	*out_action = nullptr;
	if (!pacc) return;

	IServiceProvider *psp = nullptr;
	if (SUCCEEDED(pacc->QueryInterface(IID_IServiceProvider, reinterpret_cast<void **>(&psp))) && psp) {
		query_ia2_service(psp, LINDA_BROWSE_IID_IAccessible2, out_ia2);
		query_ia2_service(psp, LINDA_BROWSE_IID_IAccessibleText, out_text);
		query_ia2_service(psp, LINDA_BROWSE_IID_IAccessibleTable2, out_table2);
		query_ia2_service(psp, LINDA_BROWSE_IID_IAccessibleTableCell, out_cell);
		query_ia2_service(psp, LINDA_BROWSE_IID_IAccessibleAction, out_action);
		psp->Release();
	}
	if (!*out_ia2) {
		pacc->QueryInterface(LINDA_BROWSE_IID_IAccessible2, reinterpret_cast<void **>(out_ia2));
	}
	IUnknown *base = *out_ia2 ? static_cast<IUnknown *>(*out_ia2) : static_cast<IUnknown *>(pacc);
	if (!*out_text) {
		base->QueryInterface(LINDA_BROWSE_IID_IAccessibleText, reinterpret_cast<void **>(out_text));
	}
	if (!*out_table2) {
		base->QueryInterface(LINDA_BROWSE_IID_IAccessibleTable2, reinterpret_cast<void **>(out_table2));
	}
	if (!*out_cell) {
		base->QueryInterface(LINDA_BROWSE_IID_IAccessibleTableCell, reinterpret_cast<void **>(out_cell));
	}
	if (!*out_action) {
		base->QueryInterface(LINDA_BROWSE_IID_IAccessibleAction, reinterpret_cast<void **>(out_action));
	}
}

std::string ia2_stable_key(IAccessible *pacc, LindaIA2 *ia2, LONG child_id, int32_t fallback_seq) {
	if (ia2 && child_id == CHILDID_SELF) {
		long uid = 0;
		if (SUCCEEDED(ia2->get_uniqueID(&uid)) && uid != 0) {
			char buf[32];
			std::snprintf(buf, sizeof(buf), "ia2uid:%ld", uid);
			return std::string(buf);
		}
	}
	if (pacc) {
		IUnknown *unk = nullptr;
		if (SUCCEEDED(pacc->QueryInterface(IID_IUnknown, reinterpret_cast<void **>(&unk))) && unk) {
			char buf[64];
			std::snprintf(
				buf,
				sizeof(buf),
				"ia2ptr:%llx:%ld",
				static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(unk)),
				child_id
			);
			unk->Release();
			return std::string(buf);
		}
	}
	char buf[32];
	std::snprintf(buf, sizeof(buf), "ia2seq:%d", fallback_seq);
	return std::string(buf);
}

uint64_t map_msaa_state_bits(long st) {
	uint64_t out = 0;
	if (st & STATE_SYSTEM_UNAVAILABLE) out |= NVDA_STATE_UNAVAILABLE;
	if (st & STATE_SYSTEM_SELECTED) out |= NVDA_STATE_SELECTED;
	if (st & STATE_SYSTEM_FOCUSED) out |= NVDA_STATE_FOCUSED;
	if (st & STATE_SYSTEM_PRESSED) out |= NVDA_STATE_PRESSED;
	if (st & STATE_SYSTEM_CHECKED) out |= NVDA_STATE_CHECKED;
	if (st & STATE_SYSTEM_MIXED) out |= NVDA_STATE_HALFCHECKED;
	if (st & STATE_SYSTEM_READONLY) out |= NVDA_STATE_READONLY;
	if (st & STATE_SYSTEM_EXPANDED) out |= NVDA_STATE_EXPANDED;
	if (st & STATE_SYSTEM_COLLAPSED) out |= NVDA_STATE_COLLAPSED;
	if (st & STATE_SYSTEM_BUSY) out |= NVDA_STATE_BUSY;
	if (st & STATE_SYSTEM_INVISIBLE) out |= NVDA_STATE_INVISIBLE;
	if (st & STATE_SYSTEM_SELECTABLE) out |= NVDA_STATE_SELECTABLE;
	if (st & STATE_SYSTEM_FOCUSABLE) out |= NVDA_STATE_FOCUSABLE;
	if (st & STATE_SYSTEM_MULTISELECTABLE) out |= NVDA_STATE_MULTISELECTABLE;
	if (st & STATE_SYSTEM_OFFSCREEN) out |= NVDA_STATE_OFFSCREEN;
	if (st & STATE_SYSTEM_PROTECTED) out |= NVDA_STATE_PROTECTED;
	if (st & STATE_SYSTEM_HASPOPUP) out |= NVDA_STATE_HASPOPUP;
	if (st & STATE_SYSTEM_LINKED) out |= NVDA_STATE_LINKED;
	if (st & STATE_SYSTEM_TRAVERSED) out |= NVDA_STATE_VISITED;
	return out;
}

IAccessible *embedded_object_at(LindaIA2Hypertext *hypertext, long offset) {
	long index = -1;
	if (FAILED(hypertext->get_hyperlinkIndex(offset, &index)) || index < 0) return nullptr;
	IUnknown *link = nullptr;
	if (FAILED(hypertext->get_hyperlink(index, &link)) || !link) return nullptr;
	IAccessible *acc = nullptr;
	if (FAILED(link->QueryInterface(IID_IAccessible, reinterpret_cast<void **>(&acc)))) acc = nullptr;
	link->Release();
	return acc;
}

struct Ia2Child {
	IAccessible *pacc = nullptr;
	LONG child_id = CHILDID_SELF;
};

void collect_children(IAccessible *pacc, std::vector<Ia2Child> &out_children) {
	long count = 0;
	if (FAILED(pacc->get_accChildCount(&count)) || count <= 0) {
		return;
	}
	if (count > 8192) count = 8192;
	for (long i = 1; i <= count; ++i) {
		VARIANT vc;
		VariantInit(&vc);
		vc.vt = VT_I4;
		vc.lVal = i;
		IDispatch *disp = nullptr;
		HRESULT hr = pacc->get_accChild(vc, &disp);
		if (SUCCEEDED(hr) && disp) {
			IAccessible *cacc = nullptr;
			if (SUCCEEDED(disp->QueryInterface(IID_IAccessible, reinterpret_cast<void **>(&cacc))) && cacc) {
				out_children.push_back({cacc, CHILDID_SELF});
			}
			disp->Release();
		} else {
			pacc->AddRef();
			out_children.push_back({pacc, i});
		}
	}
}

struct Ia2WalkCtx {
	BrowseDoc *doc = nullptr;
	StreamBuffer *stream = nullptr;
	HWND root_hwnd = nullptr;
	int32_t active_table_id = 0;
	int32_t table_row_idx = 0;
	int32_t table_col_idx = 0;
	bool is_update = false;
	size_t visited = 0;
	std::unordered_map<std::string, int32_t> *reusable_children = nullptr;
};

void walk_ia2_node(
	Ia2WalkCtx &ctx,
	IAccessible *pacc,
	LONG child_id,
	int32_t parent_id,
	int32_t forced_id,
	uint32_t depth
) {
	if (!pacc || depth >= kMaxWalkDepth || ctx.visited >= kMaxWalkNodes) {
		if (ctx.visited >= kMaxWalkNodes || depth >= kMaxWalkDepth) {
			ctx.stream->set_truncated();
		}
		return;
	}
	ctx.visited++;

	LindaIA2 *ia2 = nullptr;
	LindaIA2Text *ia2_text = nullptr;
	LindaIA2Table2 *ia2_table2 = nullptr;
	LindaIA2TableCell *ia2_cell = nullptr;
	LindaIA2Action *ia2_action = nullptr;
	if (child_id == CHILDID_SELF) {
		query_ia2_interfaces(pacc, &ia2, &ia2_text, &ia2_table2, &ia2_cell, &ia2_action);
	}

	auto release_ifaces = [&]() {
		if (ia2_action) ia2_action->Release();
		if (ia2_cell) ia2_cell->Release();
		if (ia2_table2) ia2_table2->Release();
		if (ia2_text) ia2_text->Release();
		if (ia2) ia2->Release();
	};

	std::string stable_key = ia2_stable_key(pacc, ia2, child_id, static_cast<int32_t>(ctx.visited));
	if (ctx.is_update && forced_id <= 0 && ctx.reusable_children && ctx.stream->depth() >= 1) {
		auto rit = ctx.reusable_children->find(stable_key);
		if (rit != ctx.reusable_children->end() && rit->second > 1) {
			if (ctx.stream->emit_reuse(ctx.doc->doc_handle, rit->second)) {
				BrowseNode *parent_node = ctx.doc->find_node(parent_id);
				if (parent_node) parent_node->add_child(rit->second);
				release_ifaces();
				return;
			}
		}
	}

	int32_t node_id = (forced_id > 0) ? forced_id : ctx.doc->reserve_node_id(stable_key);

	VARIANT vc;
	VariantInit(&vc);
	vc.vt = VT_I4;
	vc.lVal = child_id;

	long raw_role = ROLE_SYSTEM_CLIENT;
	VARIANT vrole;
	VariantInit(&vrole);
	if (pacc->get_accRole(vc, &vrole) == S_OK && vrole.vt == VT_I4) {
		raw_role = vrole.lVal;
	}
	VariantClear(&vrole);
	if (ia2) {
		long r2 = 0;
		if (ia2->role(&r2) == S_OK && r2 != 0) {
			raw_role = r2;
		}
	}
	int32_t role = map_ia2_role_to_nvda_role(raw_role);

	std::unordered_map<std::wstring, std::wstring> ia2_attribs;
	if (ia2) {
		BSTR batt = nullptr;
		if (ia2->get_attributes(&batt) == S_OK && batt) {
			parse_ia2_attributes(std::wstring(batt, SysStringLen(batt)), ia2_attribs);
			SysFreeString(batt);
		}
	}

	std::wstring tag = to_lower_copy(ia2_attribs[L"tag"]);
	std::wstring xml_roles = to_lower_copy(ia2_attribs[L"xml-roles"]);
	if (tag == L"blockquote" || xml_roles == L"blockquote") {
		role = NVDA_ROLE_BLOCKQUOTE;
	} else if (tag == L"img" && role == NVDA_ROLE_STATICTEXT) {
		role = NVDA_ROLE_GRAPHIC;
	} else if (xml_roles == L"application") {
		role = NVDA_ROLE_APPLICATION;
	} else if (xml_roles == L"article") {
		role = NVDA_ROLE_ARTICLE;
	} else if (xml_roles == L"figure") {
		role = NVDA_ROLE_FIGURE;
	} else if (xml_roles == L"region") {
		role = NVDA_ROLE_REGION;
	} else if (xml_roles == L"switch") {
		role = NVDA_ROLE_SWITCH;
	} else if (!xml_roles.empty() && role == NVDA_ROLE_UNKNOWN) {
		int32_t ar = map_aria_role_to_nvda_role(xml_roles);
		if (ar != NVDA_ROLE_UNKNOWN) role = ar;
	}
	if (role == NVDA_ROLE_UNKNOWN) {
		role = NVDA_ROLE_SECTION;
	}

	uint64_t states = 0;
	VARIANT vst;
	VariantInit(&vst);
	if (pacc->get_accState(vc, &vst) == S_OK && vst.vt == VT_I4) {
		states |= map_msaa_state_bits(vst.lVal);
	}
	VariantClear(&vst);
	if (ia2) {
		long st2 = 0;
		if (ia2->get_states(&st2) == S_OK) {
			if (st2 & LINDA_IA2_STATE_EDITABLE) states |= NVDA_STATE_EDITABLE;
			if (st2 & LINDA_IA2_STATE_MULTI_LINE) states |= NVDA_STATE_MULTILINE;
		}
	}
	if (role == NVDA_ROLE_SWITCH) {
		states &= ~(NVDA_STATE_PRESSED | NVDA_STATE_CHECKABLE);
		if (states & NVDA_STATE_CHECKED) {
			states &= ~NVDA_STATE_CHECKED;
			states |= NVDA_STATE_ON;
		}
	}
	if (role == NVDA_ROLE_LINK) {
		states |= NVDA_STATE_LINKED;
	}
	if (role == NVDA_ROLE_CHECKBOX || role == NVDA_ROLE_RADIOBUTTON) {
		states |= NVDA_STATE_CHECKABLE;
	}
	if (role == NVDA_ROLE_LIST && !(states & NVDA_STATE_SELECTABLE) && !(states & NVDA_STATE_FOCUSABLE)) {
		states |= NVDA_STATE_READONLY;
	}
	if (role == NVDA_ROLE_LISTITEM && !(states & NVDA_STATE_SELECTABLE) && !(states & NVDA_STATE_FOCUSABLE)) {
		states |= NVDA_STATE_READONLY;
	}

	int32_t level = 0;
	if (!ia2_attribs[L"level"].empty()) {
		level = static_cast<int32_t>(wcstol(ia2_attribs[L"level"].c_str(), nullptr, 10));
	} else if (ia2) {
		long gl = 0, sim = 0, pos = 0;
		if (ia2->get_groupPosition(&gl, &sim, &pos) == S_OK && gl > 0) {
			level = static_cast<int32_t>(gl);
		}
	}

	std::wstring name, value, desc, shortcut;
	BSTR bs = nullptr;
	if (pacc->get_accName(vc, &bs) == S_OK && bs) {
		name.assign(bs, SysStringLen(bs));
		SysFreeString(bs);
	}
	if (pacc->get_accValue(vc, &bs) == S_OK && bs) {
		value.assign(bs, SysStringLen(bs));
		SysFreeString(bs);
	}
	if (pacc->get_accDescription(vc, &bs) == S_OK && bs) {
		desc.assign(bs, SysStringLen(bs));
		SysFreeString(bs);
	}
	if (pacc->get_accKeyboardShortcut(vc, &bs) == S_OK && bs) {
		shortcut.assign(bs, SysStringLen(bs));
		SysFreeString(bs);
	}

	std::string action_name;
	if (ia2_action) {
		long na = 0;
		if (SUCCEEDED(ia2_action->nActions(&na)) && na > 0) {
			BSTR aname = nullptr;
			if (SUCCEEDED(ia2_action->get_name(0, &aname)) && aname) {
				if (_wcsicmp(aname, L"click") == 0) {
					action_name = "click";
					if (role != NVDA_ROLE_LINK && role != NVDA_ROLE_BUTTON &&
						role != NVDA_ROLE_HEADING && role != NVDA_ROLE_DOCUMENT) {
						states |= NVDA_STATE_CLICKABLE;
					}
				} else {
					action_name = "defaultAction";
				}
				SysFreeString(aname);
			}
		}
	} else if (pacc->get_accDefaultAction(vc, &bs) == S_OK && bs) {
		if (SysStringLen(bs) > 0) {
			action_name = "defaultAction";
			if (_wcsicmp(bs, L"click") == 0 && role != NVDA_ROLE_LINK && role != NVDA_ROLE_BUTTON &&
				role != NVDA_ROLE_HEADING && role != NVDA_ROLE_DOCUMENT) {
				states |= NVDA_STATE_CLICKABLE;
			}
		}
		SysFreeString(bs);
	}

	uint32_t flags = is_block_role(role) ? 1u : 0u;
	if (ia2_attribs[L"hidden"] == L"true") {
		flags |= 2u;
	}

	std::vector<StreamAttr> attrs;
	if (flags & 2u) attrs.push_back({L"isHidden", L"1"});
	if (!xml_roles.empty()) attrs.push_back({L"xml-roles", xml_roles});
	if (!tag.empty()) attrs.push_back({L"tag", tag});
	if (level > 0) {
		wchar_t lbuf[16];
		_snwprintf(lbuf, 16, L"%d", level);
		lbuf[15] = L'\0';
		attrs.push_back({L"level", lbuf});
	}
	if (!desc.empty()) attrs.push_back({L"description", desc});
	if (!shortcut.empty()) attrs.push_back({L"keyboardShortcut", shortcut});
	if (!ia2_attribs[L"placeholder-text"].empty()) {
		attrs.push_back({L"placeholder-text", ia2_attribs[L"placeholder-text"]});
	}
	if (!ia2_attribs[L"current"].empty() && ia2_attribs[L"current"] != L"false") {
		attrs.push_back({L"current", ia2_attribs[L"current"]});
	}
	if (!ia2_attribs[L"haspopup"].empty() && ia2_attribs[L"haspopup"] != L"false") {
		attrs.push_back({L"haspopup", ia2_attribs[L"haspopup"]});
		states |= NVDA_STATE_HASPOPUP;
	}
	if (!ia2_attribs[L"sort"].empty() && ia2_attribs[L"sort"] != L"none") {
		attrs.push_back({L"sort", ia2_attribs[L"sort"]});
	}
	if (states & NVDA_STATE_CLICKABLE) {
		attrs.push_back({L"clickable", L"1"});
	}

	int32_t next_table_id = ctx.active_table_id;
	int32_t saved_row_idx = ctx.table_row_idx;
	int32_t saved_col_idx = ctx.table_col_idx;
	if (role == NVDA_ROLE_TABLE) {
		long rows = 0, cols = 0;
		if (ia2_table2) {
			ia2_table2->get_nRows(&rows);
			ia2_table2->get_nColumns(&cols);
		}
		if (rows == 0 && cols == 0 && child_id == CHILDID_SELF) {
			std::vector<Ia2Child> tchildren;
			collect_children(pacc, tchildren);
			for (auto &tc : tchildren) {
				VARIANT tvc, tvr;
				VariantInit(&tvc);
				VariantInit(&tvr);
				tvc.vt = VT_I4;
				tvc.lVal = tc.child_id;
				if (tc.pacc->get_accRole(tvc, &tvr) == S_OK && tvr.vt == VT_I4 && tvr.lVal == ROLE_SYSTEM_ROW) {
					rows++;
					if (tc.child_id == CHILDID_SELF) {
						long cc = 0;
						tc.pacc->get_accChildCount(&cc);
						if (cc > cols) cols = cc;
					}
				}
				VariantClear(&tvr);
				tc.pacc->Release();
			}
		}
		bool is_layout = (ia2_attribs[L"layout-guess"] == L"true" || xml_roles == L"presentation");
		wchar_t ibuf[24];
		_snwprintf(ibuf, 24, L"%d", node_id);
		ibuf[23] = L'\0';
		attrs.push_back({L"table-id", ibuf});
		_snwprintf(ibuf, 24, L"%ld", rows);
		ibuf[23] = L'\0';
		attrs.push_back({L"table-rowcount", ibuf});
		_snwprintf(ibuf, 24, L"%ld", cols);
		ibuf[23] = L'\0';
		attrs.push_back({L"table-columncount", ibuf});
		if (is_layout) attrs.push_back({L"table-layout", L"1"});
		next_table_id = node_id;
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
		bool got_coords = false;
		if (ia2_cell) {
			long r = 0, c = 0, rs = 1, cs = 1;
			unsigned char sel = 0;
			if (SUCCEEDED(ia2_cell->get_rowColumnExtents(&r, &c, &rs, &cs, &sel))) {
				got_coords = true;
				_snwprintf(ibuf, 24, L"%ld", r + 1);
				ibuf[23] = L'\0';
				attrs.push_back({L"table-rownumber", ibuf});
				_snwprintf(ibuf, 24, L"%ld", c + 1);
				ibuf[23] = L'\0';
				attrs.push_back({L"table-columnnumber", ibuf});
				if (rs > 1) {
					_snwprintf(ibuf, 24, L"%ld", rs);
					ibuf[23] = L'\0';
					attrs.push_back({L"table-rowsspanned", ibuf});
				}
				if (cs > 1) {
					_snwprintf(ibuf, 24, L"%ld", cs);
					ibuf[23] = L'\0';
					attrs.push_back({L"table-columnsspanned", ibuf});
				}
			}
			for (int axis = 0; axis < 2; ++axis) {
				IUnknown **hcells = nullptr;
				long nh = 0;
				HRESULT hhr = (axis == 0)
					? ia2_cell->get_rowHeaderCells(&hcells, &nh)
					: ia2_cell->get_columnHeaderCells(&hcells, &nh);
				if (SUCCEEDED(hhr) && hcells) {
					std::wstring hdr_refs;
					for (long hi = 0; hi < nh; ++hi) {
						if (!hcells[hi]) continue;
						IAccessible *ha = nullptr;
						LindaIA2 *h2 = nullptr;
						hcells[hi]->QueryInterface(IID_IAccessible, reinterpret_cast<void **>(&ha));
						hcells[hi]->QueryInterface(LINDA_BROWSE_IID_IAccessible2, reinterpret_cast<void **>(&h2));
						std::string hkey = ia2_stable_key(ha, h2, CHILDID_SELF, 0);
						int32_t hid = ctx.doc->reserve_node_id(hkey);
						if (hid > 0 && hid != node_id) {
							wchar_t rbuf[40];
							_snwprintf(rbuf, 40, L"%d,%d;", ctx.doc->doc_handle, hid);
							rbuf[39] = L'\0';
							hdr_refs += rbuf;
						}
						if (h2) h2->Release();
						if (ha) ha->Release();
						hcells[hi]->Release();
					}
					CoTaskMemFree(hcells);
					if (!hdr_refs.empty()) {
						attrs.push_back({
							(axis == 0) ? L"table-rowheadercells" : L"table-columnheadercells",
							hdr_refs,
						});
					}
				}
			}
		}
		if (!got_coords && ctx.table_row_idx > 0 && ctx.table_col_idx > 0) {
			_snwprintf(ibuf, 24, L"%d", ctx.table_row_idx);
			ibuf[23] = L'\0';
			attrs.push_back({L"table-rownumber", ibuf});
			_snwprintf(ibuf, 24, L"%d", ctx.table_col_idx);
			ibuf[23] = L'\0';
			attrs.push_back({L"table-columnnumber", ibuf});
		}
	}

	bool name_is_content =
		(role == NVDA_ROLE_LINK || role == NVDA_ROLE_BUTTON || role == NVDA_ROLE_TOGGLEBUTTON ||
		 role == NVDA_ROLE_MENUBUTTON || role == NVDA_ROLE_SPLITBUTTON || role == NVDA_ROLE_HEADING ||
		 role == NVDA_ROLE_TAB || role == NVDA_ROLE_STATICTEXT || role == NVDA_ROLE_GRAPHIC ||
		 role == NVDA_ROLE_APPLICATION);

	if (!name.empty() && !name_is_content) {
		attrs.push_back({L"name", name});
		if (role == NVDA_ROLE_CHECKBOX || role == NVDA_ROLE_SWITCH || role == NVDA_ROLE_RADIOBUTTON ||
			role == NVDA_ROLE_EDITABLETEXT || role == NVDA_ROLE_COMBOBOX ||
			role == NVDA_ROLE_SLIDER || role == NVDA_ROLE_SPINBUTTON) {
			attrs.push_back({L"alwaysReportName", L"true"});
		}
	} else if (!name.empty() && (role == NVDA_ROLE_BUTTON || role == NVDA_ROLE_LINK || role == NVDA_ROLE_GRAPHIC)) {
		attrs.push_back({L"name", name});
	}

	append_role_and_states_attrs(role, states, attrs);

	if (!ctx.stream->open_control(ctx.doc->doc_handle, node_id, flags, attrs)) {
		release_ifaces();
		return;
	}

	auto bnode = std::make_unique<BrowseNode>();
	bnode->id = node_id;
	bnode->parent_id = parent_id;
	bnode->backend = NodeBackend::Ia2;
	bnode->hwnd = ctx.root_hwnd;
	pacc->AddRef();
	bnode->com_ptr = pacc;
	bnode->child_id = child_id;
	if (ia2) { ia2->AddRef(); bnode->ia2_ptr = ia2; }
	if (ia2_text) { ia2_text->AddRef(); bnode->ia2_text_ptr = ia2_text; }
	if (ia2_table2) { ia2_table2->AddRef(); bnode->ia2_table2_ptr = ia2_table2; }
	if (ia2_cell) { ia2_cell->AddRef(); bnode->ia2_table_cell_ptr = ia2_cell; }
	if (ia2_action) { ia2_action->AddRef(); bnode->ia2_action_ptr = ia2_action; }
	bnode->role = role;
	bnode->states_mask = states;
	bnode->level = level;
	bnode->has_text = (ia2_text != nullptr) || (role == NVDA_ROLE_EDITABLETEXT);
	bnode->is_password = (states & NVDA_STATE_PROTECTED) != 0;
	bnode->name = name;
	bnode->value = value;
	bnode->description = desc;
	bnode->shortcut = shortcut;
	bnode->action_name = action_name;
	bnode->stable_key = stable_key;

	std::wstring live_attr = to_lower_copy(ia2_attribs[L"live"]);
	if (live_attr.empty()) live_attr = to_lower_copy(ia2_attribs[L"container-live"]);
	if (live_attr == L"assertive") bnode->live_politeness = "assertive";
	else if (live_attr == L"polite") bnode->live_politeness = "polite";
	else if (live_attr == L"off") bnode->live_politeness = "off";
	else if (role == NVDA_ROLE_ALERT) bnode->live_politeness = "assertive";

	long lx = 0, ly = 0, lw = 0, lh = 0;
	if (pacc->accLocation(&lx, &ly, &lw, &lh, vc) == S_OK && (lw > 0 || lh > 0)) {
		bnode->has_location = true;
		bnode->left = static_cast<int32_t>(lx);
		bnode->top = static_cast<int32_t>(ly);
		bnode->width = static_cast<int32_t>(lw);
		bnode->height = static_cast<int32_t>(lh);
	}

	BrowseNode *stored = ctx.doc->add_node(std::move(bnode));
	if (parent_id > 0 && stored) {
		BrowseNode *parent_node = ctx.doc->find_node(parent_id);
		if (parent_node) {
			parent_node->add_child(stored->id);
		}
	}

	std::vector<Ia2Child> children;
	if (child_id == CHILDID_SELF) {
		collect_children(pacc, children);
	}

	std::wstring ia2_text_str;
	if (ia2_text) {
		BSTR bt = nullptr;
		if (ia2_text->get_text(0, -1, &bt) == S_OK && bt) {
			ia2_text_str.assign(bt, SysStringLen(bt));
			SysFreeString(bt);
		}
	}

	uint32_t before_units = ctx.stream->unit_count();
	int32_t prev_table_id = ctx.active_table_id;
	ctx.active_table_id = next_table_id;

	LindaIA2Hypertext *hypertext = nullptr;
	if (ia2_text && !ia2_text_str.empty() && ia2_text_str.find(kEmbeddedObjChar) != std::wstring::npos &&
		FAILED(ia2_text->QueryInterface(LINDA_BROWSE_IID_IAccessibleHypertext, reinterpret_cast<void **>(&hypertext)))) {
		hypertext = nullptr;
	}

	if (hypertext) {
		/* Each 0xFFFC stands for the object its hyperlink names. The MSAA children also count the text
		 * runs between embedded objects, as browsers expose them, so they are not paired with them. */
		std::wstring chunk;
		for (size_t offset = 0; offset < ia2_text_str.size(); ++offset) {
			if (ia2_text_str[offset] != kEmbeddedObjChar) {
				chunk.push_back(ia2_text_str[offset]);
				continue;
			}
			if (!chunk.empty()) {
				ctx.stream->add_text(chunk);
				chunk.clear();
			}
			IAccessible *embedded = embedded_object_at(hypertext, static_cast<long>(offset));
			if (embedded) {
				walk_ia2_node(ctx, embedded, CHILDID_SELF, node_id, 0, depth + 1);
				embedded->Release();
			}
		}
		if (!chunk.empty()) {
			ctx.stream->add_text(chunk);
		}
		hypertext->Release();
	} else if (!ia2_text_str.empty() && ia2_text_str.find(kEmbeddedObjChar) != std::wstring::npos) {
		/* Without hypertext, interleave text spans and embedded child subtrees at 0xFFFC */
		size_t child_idx = 0;
		std::wstring chunk;
		for (wchar_t c : ia2_text_str) {
			if (c != kEmbeddedObjChar) {
				chunk.push_back(c);
				continue;
			}
			if (!chunk.empty()) {
				ctx.stream->add_text(chunk);
				chunk.clear();
			}
			if (child_idx < children.size()) {
				walk_ia2_node(ctx, children[child_idx].pacc, children[child_idx].child_id, node_id, 0, depth + 1);
				child_idx++;
			}
		}
		if (!chunk.empty()) {
			ctx.stream->add_text(chunk);
		}
		while (child_idx < children.size()) {
			walk_ia2_node(ctx, children[child_idx].pacc, children[child_idx].child_id, node_id, 0, depth + 1);
			child_idx++;
		}
	} else if (!children.empty()) {
		for (auto &ch : children) {
			walk_ia2_node(ctx, ch.pacc, ch.child_id, node_id, 0, depth + 1);
		}
		if (ctx.stream->unit_count() == before_units && !ia2_text_str.empty()) {
			ctx.stream->add_text(ia2_text_str);
		}
	} else if (!ia2_text_str.empty()) {
		if (states & NVDA_STATE_PROTECTED) {
			ia2_text_str.assign(ia2_text_str.size(), L'*');
		}
		ctx.stream->add_text(ia2_text_str);
	} else if (role == NVDA_ROLE_EDITABLETEXT || role == NVDA_ROLE_COMBOBOX ||
			   role == NVDA_ROLE_SLIDER || role == NVDA_ROLE_SPINBUTTON) {
		std::wstring shown = value;
		if ((states & NVDA_STATE_PROTECTED) && !shown.empty()) {
			shown.assign(shown.size(), L'*');
		}
		if (!shown.empty()) ctx.stream->add_text(shown);
	} else if (
		(name_is_content || role == NVDA_ROLE_LISTITEM || role == NVDA_ROLE_TABLECELL ||
		 role == NVDA_ROLE_TABLECOLUMNHEADER || role == NVDA_ROLE_TABLEROWHEADER) &&
		!name.empty()
	) {
		ctx.stream->add_text(name);
	}

	ctx.active_table_id = prev_table_id;
	if (role == NVDA_ROLE_TABLE) {
		ctx.table_row_idx = saved_row_idx;
		ctx.table_col_idx = saved_col_idx;
	}

	for (auto &ch : children) {
		if (ch.pacc) ch.pacc->Release();
	}

	if (ctx.stream->unit_count() == before_units && needs_empty_space_text(role, name)) {
		ctx.stream->add_text(L" ");
	}

	ctx.stream->close_control();
	release_ifaces();
}

bool is_win32_readonly_text_control(HWND hwnd) {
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

bool walk_ia2_render(
	HWND hwnd,
	LONG obj_id,
	LONG child_id,
	BrowseDoc &doc,
	StreamBuffer &out_stream,
	int32_t subtree_root_id,
	bool is_update
) {
	if (!hwnd || !IsWindow(hwnd)) return false;

	IAccessible *root_pacc = nullptr;
	LONG root_cid = child_id;
	std::unordered_map<std::string, int32_t> reusable_children;
	int32_t parent_id = 0;

	if (is_update && subtree_root_id > 0) {
		BrowseNode *existing = doc.find_node(subtree_root_id);
		if (!existing || existing->backend != NodeBackend::Ia2 || !existing->com_ptr) {
			return false;
		}
		parent_id = existing->parent_id;
		for (int32_t cid : existing->children) {
			BrowseNode *cn = doc.find_node(cid);
			if (cn && !cn->stable_key.empty()) {
				reusable_children[cn->stable_key] = cid;
			}
		}
		root_pacc = static_cast<IAccessible *>(existing->com_ptr);
		root_pacc->AddRef();
		root_cid = existing->child_id;
	} else {
		/* What AccessibleObjectFromWindow does, but with a bound on the wait for WM_GETOBJECT, which it
		 * sends with none: out of process, a hung window would hold the bridge's document lock for good. */
		DWORD_PTR lres = 0;
		if (!SendMessageTimeoutW(
				hwnd, WM_GETOBJECT, 0, static_cast<LPARAM>(obj_id), SMTO_ABORTIFHUNG, 2000, &lres
			)) {
			return false;
		}
		if (lres) {
			ObjectFromLresult(lres, IID_IAccessible, 0, reinterpret_cast<void **>(&root_pacc));
		} else {
			CreateStdAccessibleObject(hwnd, obj_id, IID_IAccessible, reinterpret_cast<void **>(&root_pacc));
		}
		if (!root_pacc) return false;

		/* Reject Wine's default oleacc stub (ROLE_SYSTEM_CLIENT, 0 children, no IA2) */
		LindaIA2 *ia2_probe = nullptr;
		IServiceProvider *psp = nullptr;
		if (SUCCEEDED(root_pacc->QueryInterface(IID_IServiceProvider, reinterpret_cast<void **>(&psp))) && psp) {
			query_ia2_service(psp, LINDA_BROWSE_IID_IAccessible2, &ia2_probe);
			psp->Release();
		}
		if (!ia2_probe) {
			root_pacc->QueryInterface(LINDA_BROWSE_IID_IAccessible2, reinterpret_cast<void **>(&ia2_probe));
		}
		VARIANT vc, vr;
		VariantInit(&vc);
		VariantInit(&vr);
		vc.vt = VT_I4;
		vc.lVal = root_cid;
		long r = ROLE_SYSTEM_CLIENT;
		if (root_pacc->get_accRole(vc, &vr) == S_OK && vr.vt == VT_I4) {
			r = vr.lVal;
		}
		VariantClear(&vr);
		long cc = 0;
		root_pacc->get_accChildCount(&cc);
		bool is_stub = (!ia2_probe && ((r == ROLE_SYSTEM_CLIENT && cc <= 0) || is_win32_readonly_text_control(hwnd)));
		if (ia2_probe) ia2_probe->Release();
		if (is_stub) {
			root_pacc->Release();
			return false;
		}
	}

	uint32_t mark = out_stream.unit_count();
	uint32_t after_header = mark;
	if (is_update) {
		if (!out_stream.begin_update(doc.doc_handle, subtree_root_id)) {
			root_pacc->Release();
			return false;
		}
		after_header = out_stream.unit_count();
	}

	Ia2WalkCtx ctx;
	ctx.doc = &doc;
	ctx.stream = &out_stream;
	ctx.root_hwnd = hwnd;
	ctx.is_update = is_update;
	ctx.reusable_children = is_update ? &reusable_children : nullptr;

	walk_ia2_node(ctx, root_pacc, root_cid, parent_id, is_update ? subtree_root_id : 1, is_update ? 1u : 0u);
	if (is_update) {
		out_stream.end_update();
		if (out_stream.unit_count() == after_header) {
			out_stream.truncate(mark);
			root_pacc->Release();
			return false;
		}
	}
	root_pacc->Release();
	return out_stream.unit_count() > 0;
}

}  // namespace linda_browse
