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

std::wstring to_lower_copy(const std::wstring &s) {
	std::wstring out;
	out.reserve(s.size());
	for (wchar_t c : s) {
		out.push_back(static_cast<wchar_t>(std::towlower(c)));
	}
	return out;
}

void parse_aria_properties(
	const std::wstring &raw,
	std::unordered_map<std::wstring, std::wstring> &out_map
) {
	/* Semicolon-separated key=value pairs (e.g. "level=2;readonly=true;required=true") */
	size_t pos = 0;
	while (pos < raw.size()) {
		size_t semi = raw.find(L';', pos);
		std::wstring token = (semi == std::wstring::npos) ? raw.substr(pos) : raw.substr(pos, semi - pos);
		size_t eq = token.find(L'=');
		if (eq != std::wstring::npos && eq > 0) {
			std::wstring k = to_lower_copy(token.substr(0, eq));
			std::wstring v = to_lower_copy(token.substr(eq + 1));
			/* Trim whitespace */
			while (!k.empty() && std::iswspace(k.front())) k.erase(k.begin());
			while (!k.empty() && std::iswspace(k.back())) k.pop_back();
			while (!v.empty() && std::iswspace(v.front())) v.erase(v.begin());
			while (!v.empty() && std::iswspace(v.back())) v.pop_back();
			if (!k.empty()) {
				out_map[k] = v;
			}
		}
		if (semi == std::wstring::npos) break;
		pos = semi + 1;
	}
}

bool get_prov_bstr(IRawElementProviderSimple *raw, PROPERTYID pid, std::wstring &out) {
	out.clear();
	VARIANT v;
	VariantInit(&v);
	if (SUCCEEDED(raw->GetPropertyValue(pid, &v)) && v.vt == VT_BSTR && v.bstrVal) {
		out.assign(v.bstrVal, SysStringLen(v.bstrVal));
		VariantClear(&v);
		return !out.empty();
	}
	VariantClear(&v);
	return false;
}

bool get_prov_i4(IRawElementProviderSimple *raw, PROPERTYID pid, long *out_val) {
	VARIANT v;
	VariantInit(&v);
	if (SUCCEEDED(raw->GetPropertyValue(pid, &v)) && v.vt == VT_I4) {
		*out_val = v.lVal;
		VariantClear(&v);
		return true;
	}
	VariantClear(&v);
	return false;
}

bool get_prov_bool(IRawElementProviderSimple *raw, PROPERTYID pid, bool *out_val) {
	VARIANT v;
	VariantInit(&v);
	if (SUCCEEDED(raw->GetPropertyValue(pid, &v)) && v.vt == VT_BOOL) {
		*out_val = (v.boolVal != VARIANT_FALSE);
		VariantClear(&v);
		return true;
	}
	VariantClear(&v);
	return false;
}

std::wstring lcid_to_lang_tag(long lcid) {
	if (lcid <= 0) {
		return std::wstring();
	}
	wchar_t lang[32];
	wchar_t ctry[32];
	lang[0] = L'\0';
	ctry[0] = L'\0';
	int lret = GetLocaleInfoW(static_cast<LCID>(lcid), LOCALE_SISO639LANGNAME, lang, 32);
	if (lret <= 1 || !lang[0]) {
		return std::wstring();
	}
	int cret = GetLocaleInfoW(static_cast<LCID>(lcid), LOCALE_SISO3166CTRYNAME, ctry, 32);
	if (cret > 1 && ctry[0]) {
		return std::wstring(lang) + L"_" + std::wstring(ctry);
	}
	return std::wstring(lang);
}

std::wstring get_range_lang_tag(ITextRangeProvider *rp) {
	if (!rp) {
		return std::wstring();
	}
	VARIANT v;
	VariantInit(&v);
	std::wstring out;
	if (SUCCEEDED(rp->GetAttributeValue(UIA_CultureAttributeId, &v))) {
		if (v.vt == VT_I4 && v.lVal > 0) {
			out = lcid_to_lang_tag(v.lVal);
		}
	}
	VariantClear(&v);
	return out;
}

std::string runtime_id_key(IRawElementProviderFragment *frag, IUnknown *unk, int32_t fallback_seq) {
	if (frag) {
		SAFEARRAY *sa = nullptr;
		if (SUCCEEDED(frag->GetRuntimeId(&sa)) && sa) {
			LONG lb = 0, ub = -1;
			SafeArrayGetLBound(sa, 1, &lb);
			SafeArrayGetUBound(sa, 1, &ub);
			if (ub >= lb) {
				std::string key = "uia:";
				for (LONG i = lb; i <= ub; ++i) {
					int val = 0;
					SafeArrayGetElement(sa, &i, &val);
					char buf[24];
					std::snprintf(buf, sizeof(buf), "%s%d", (i > lb) ? "." : "", val);
					key += buf;
				}
				SafeArrayDestroy(sa);
				return key;
			}
			SafeArrayDestroy(sa);
		}
	}
	char buf[48];
	if (unk) {
		std::snprintf(
			buf,
			sizeof(buf),
			"uiaptr:%llx",
			static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(unk))
		);
	} else {
		std::snprintf(buf, sizeof(buf), "uiaseq:%d", fallback_seq);
	}
	return std::string(buf);
}

std::string provider_stable_key(IRawElementProviderSimple *raw, int32_t fallback_seq) {
	if (!raw) return std::string();
	IUnknown *unk = nullptr;
	if (FAILED(raw->QueryInterface(IID_IUnknown, reinterpret_cast<void **>(&unk)))) {
		unk = nullptr;
	}
	IRawElementProviderFragment *frag = nullptr;
	if (FAILED(raw->QueryInterface(IID_IRawElementProviderFragment, reinterpret_cast<void **>(&frag)))) {
		frag = nullptr;
	}
	std::string key = runtime_id_key(frag, unk, fallback_seq);
	if (frag) frag->Release();
	if (unk) unk->Release();
	return key;
}

struct WalkCtx {
	BrowseDoc *doc = nullptr;
	StreamBuffer *stream = nullptr;
	HWND root_hwnd = nullptr;
	ITextProvider *root_tp = nullptr;
	std::wstring root_doc_text;
	int32_t active_table_id = 0;
	bool in_link = false;
	bool is_update = false;
	size_t visited = 0;
	std::unordered_map<std::string, int32_t> *reusable_children = nullptr;
};

void walk_provider_node(
	WalkCtx &ctx,
	IRawElementProviderSimple *raw,
	int32_t parent_id,
	int32_t forced_id,
	uint32_t depth
) {
	if (!raw || depth >= kMaxWalkDepth || ctx.visited >= kMaxWalkNodes) {
		if (ctx.visited >= kMaxWalkNodes || depth >= kMaxWalkDepth) {
			ctx.stream->set_truncated();
		}
		return;
	}
	ctx.visited++;

	std::string stable_key = provider_stable_key(raw, static_cast<int32_t>(ctx.visited));
	if (ctx.is_update && forced_id <= 0 && ctx.reusable_children && ctx.stream->depth() >= 1) {
		auto rit = ctx.reusable_children->find(stable_key);
		if (rit != ctx.reusable_children->end() && rit->second > 1) {
			if (ctx.stream->emit_reuse(ctx.doc->doc_handle, rit->second)) {
				BrowseNode *parent_node = ctx.doc->find_node(parent_id);
				if (parent_node) {
					parent_node->add_child(rit->second);
				}
				return;
			}
		}
	}

	int32_t node_id = (forced_id > 0) ? forced_id : ctx.doc->reserve_node_id(stable_key);

	long ct = UIA_CustomControlTypeId;
	get_prov_i4(raw, UIA_ControlTypePropertyId, &ct);
	int32_t role = map_uia_control_type_to_nvda_role(ct);

	std::wstring aria_role;
	get_prov_bstr(raw, UIA_AriaRolePropertyId, aria_role);
	std::wstring aria_props_raw;
	get_prov_bstr(raw, UIA_AriaPropertiesPropertyId, aria_props_raw);
	std::unordered_map<std::wstring, std::wstring> aria_props;
	if (!aria_props_raw.empty()) {
		parse_aria_properties(aria_props_raw, aria_props);
	}

	std::wstring xml_roles = to_lower_copy(aria_role);
	if (!aria_role.empty()) {
		int32_t mapped = map_aria_role_to_nvda_role(aria_role);
		if (mapped != NVDA_ROLE_UNKNOWN) {
			role = mapped;
		}
	}

	long landmark_type = 0;
	if (get_prov_i4(raw, UIA_LandmarkTypePropertyId, &landmark_type) && landmark_type != 0) {
		const char *lm = map_uia_landmark_type_to_xml_role(landmark_type);
		if (lm) {
			std::wstring wlm;
			for (size_t i = 0; lm[i]; ++i) wlm.push_back(static_cast<wchar_t>(lm[i]));
			xml_roles = wlm;
			role = NVDA_ROLE_LANDMARK;
		} else if (landmark_type == UIA_CustomLandmarkTypeId) {
			if (xml_roles == L"region") {
				role = NVDA_ROLE_REGION;
			} else if (!xml_roles.empty()) {
				role = NVDA_ROLE_LANDMARK;
			} else {
				std::wstring loc_lm;
				if (get_prov_bstr(raw, UIA_LocalizedLandmarkTypePropertyId, loc_lm)) {
					xml_roles = to_lower_copy(loc_lm);
				}
				role = NVDA_ROLE_LANDMARK;
			}
		}
	}

	if (role == NVDA_ROLE_UNKNOWN) {
		role = NVDA_ROLE_SECTION;
	}
	if (ctx.active_table_id > 0 && (role == NVDA_ROLE_TABLEROW || role == NVDA_ROLE_SECTION)) {
		IUnknown *cell_pat = nullptr;
		if (SUCCEEDED(raw->GetPatternProvider(UIA_GridItemPatternId, &cell_pat)) && cell_pat) {
			role = NVDA_ROLE_TABLECELL;
			cell_pat->Release();
		} else if (SUCCEEDED(raw->GetPatternProvider(UIA_TableItemPatternId, &cell_pat)) && cell_pat) {
			role = NVDA_ROLE_TABLECELL;
			cell_pat->Release();
		}
	}

	int32_t heading_level = 0;
	long hl_prop = 0;
	if (get_prov_i4(raw, UIA_HeadingLevelPropertyId, &hl_prop) &&
		hl_prop >= LINDA_HeadingLevel_1 && hl_prop <= LINDA_HeadingLevel_9) {
		heading_level = static_cast<int32_t>(hl_prop - LINDA_HeadingLevel_None);
		role = NVDA_ROLE_HEADING;
	} else {
		long style_id = 0;
		if (get_prov_i4(raw, UIA_StylesStyleIdPropertyId, &style_id) &&
			style_id >= LINDA_StyleId_Heading1 && style_id <= LINDA_StyleId_Heading9) {
			heading_level = static_cast<int32_t>(style_id - LINDA_StyleId_Heading1 + 1);
			role = NVDA_ROLE_HEADING;
		}
	}
	if (heading_level == 0) {
		auto lit = aria_props.find(L"level");
		if (lit != aria_props.end()) {
			long lv = wcstol(lit->second.c_str(), nullptr, 10);
			if (lv > 0 && lv <= 9) {
				heading_level = static_cast<int32_t>(lv);
			}
		}
	}
	if (heading_level == 0) {
		long lv = 0;
		if (get_prov_i4(raw, UIA_LevelPropertyId, &lv) && lv > 0) {
			heading_level = static_cast<int32_t>(lv);
		}
	}

	std::wstring name;
	get_prov_bstr(raw, UIA_NamePropertyId, name);
	std::wstring desc;
	if (!get_prov_bstr(raw, UIA_FullDescriptionPropertyId, desc)) {
		get_prov_bstr(raw, UIA_HelpTextPropertyId, desc);
	}
	std::wstring shortcut;
	if (!get_prov_bstr(raw, UIA_AcceleratorKeyPropertyId, shortcut)) {
		get_prov_bstr(raw, UIA_AccessKeyPropertyId, shortcut);
	}

	uint64_t states = 0;
	bool bval = false;
	if (get_prov_bool(raw, UIA_IsEnabledPropertyId, &bval) && !bval) {
		states |= NVDA_STATE_UNAVAILABLE;
	}
	if (get_prov_bool(raw, UIA_IsKeyboardFocusablePropertyId, &bval) && bval) {
		states |= NVDA_STATE_FOCUSABLE;
	}
	if (get_prov_bool(raw, UIA_HasKeyboardFocusPropertyId, &bval) && bval) {
		states |= NVDA_STATE_FOCUSED;
	}
	if (get_prov_bool(raw, UIA_IsOffscreenPropertyId, &bval) && bval) {
		states |= NVDA_STATE_OFFSCREEN;
	}
	bool is_password = false;
	if (get_prov_bool(raw, UIA_IsPasswordPropertyId, &bval) && bval) {
		is_password = true;
		states |= NVDA_STATE_PROTECTED;
	}
	if (get_prov_bool(raw, UIA_IsRequiredForFormPropertyId, &bval) && bval) {
		states |= NVDA_STATE_REQUIRED;
	}
	if (get_prov_bool(raw, UIA_IsDataValidForFormPropertyId, &bval) && !bval) {
		states |= NVDA_STATE_INVALID_ENTRY;
	}
	if (get_prov_bool(raw, UIA_ValueIsReadOnlyPropertyId, &bval) && bval) {
		states |= NVDA_STATE_READONLY;
	}

	if (aria_props[L"required"] == L"true") states |= NVDA_STATE_REQUIRED;
	if (aria_props[L"invalid"] == L"true") states |= NVDA_STATE_INVALID_ENTRY;
	if (aria_props[L"readonly"] == L"true") states |= NVDA_STATE_READONLY;
	if (aria_props[L"multiline"] == L"true") states |= NVDA_STATE_MULTILINE;
	if (aria_props[L"visited"] == L"true") states |= NVDA_STATE_VISITED;

	uint32_t flags = is_block_role(role) ? 1u : 0u;
	if (aria_props[L"hidden"] == L"true") {
		flags |= 2u;
		states |= NVDA_STATE_INVISIBLE;
	}

	if (role == NVDA_ROLE_LINK) {
		states |= NVDA_STATE_LINKED;
	}

	std::wstring value;
	get_prov_bstr(raw, UIA_ValueValuePropertyId, value);
	std::string action_name;
	bool has_text_pattern = false;

	IUnknown *pat = nullptr;
	if (SUCCEEDED(raw->GetPatternProvider(UIA_InvokePatternId, &pat)) && pat) {
		action_name = "invoke";
		if (role != NVDA_ROLE_LINK && role != NVDA_ROLE_BUTTON && role != NVDA_ROLE_TOGGLEBUTTON &&
			role != NVDA_ROLE_MENUBUTTON && role != NVDA_ROLE_HEADING && role != NVDA_ROLE_DOCUMENT) {
			states |= NVDA_STATE_CLICKABLE;
		}
		pat->Release();
		pat = nullptr;
	}
	if (SUCCEEDED(raw->GetPatternProvider(UIA_TogglePatternId, &pat)) && pat) {
		if (action_name.empty()) action_name = "toggle";
		if (role == NVDA_ROLE_BUTTON) role = NVDA_ROLE_TOGGLEBUTTON;
		if (role == NVDA_ROLE_SWITCH) {
			states &= ~(NVDA_STATE_CHECKABLE | NVDA_STATE_PRESSED);
		} else if (role == NVDA_ROLE_TOGGLEBUTTON) {
			/* Toggle button uses PRESSED */
		} else {
			states |= NVDA_STATE_CHECKABLE;
		}
		IToggleProvider *tp = nullptr;
		if (SUCCEEDED(pat->QueryInterface(IID_IToggleProvider, reinterpret_cast<void **>(&tp))) && tp) {
			ToggleState ts = ToggleState_Off;
			if (SUCCEEDED(tp->get_ToggleState(&ts))) {
				if (role == NVDA_ROLE_SWITCH) {
					if (ts == ToggleState_On) states |= NVDA_STATE_ON;
				} else if (role == NVDA_ROLE_TOGGLEBUTTON) {
					if (ts == ToggleState_On) states |= NVDA_STATE_PRESSED;
				} else {
					if (ts == ToggleState_On) states |= NVDA_STATE_CHECKED;
					else if (ts == ToggleState_Indeterminate) states |= NVDA_STATE_HALFCHECKED;
				}
			}
			tp->Release();
		}
		pat->Release();
		pat = nullptr;
	}
	if (SUCCEEDED(raw->GetPatternProvider(UIA_ExpandCollapsePatternId, &pat)) && pat) {
		IExpandCollapseProvider *ec = nullptr;
		if (SUCCEEDED(pat->QueryInterface(IID_IExpandCollapseProvider, reinterpret_cast<void **>(&ec))) && ec) {
			ExpandCollapseState ecs = ExpandCollapseState_Collapsed;
			if (SUCCEEDED(ec->get_ExpandCollapseState(&ecs))) {
				if (ecs == ExpandCollapseState_Expanded || ecs == ExpandCollapseState_PartiallyExpanded) {
					states |= NVDA_STATE_EXPANDED;
				} else if (ecs == ExpandCollapseState_Collapsed) {
					states |= NVDA_STATE_COLLAPSED;
				}
			}
			ec->Release();
		}
		pat->Release();
		pat = nullptr;
	}
	if (SUCCEEDED(raw->GetPatternProvider(UIA_SelectionItemPatternId, &pat)) && pat) {
		if (action_name.empty()) action_name = "select";
		states |= NVDA_STATE_SELECTABLE;
		if (role == NVDA_ROLE_RADIOBUTTON) {
			states |= NVDA_STATE_CHECKABLE;
		}
		ISelectionItemProvider *si = nullptr;
		if (SUCCEEDED(pat->QueryInterface(IID_ISelectionItemProvider, reinterpret_cast<void **>(&si))) && si) {
			BOOL sel = FALSE;
			if (SUCCEEDED(si->get_IsSelected(&sel)) && sel) {
				if (role == NVDA_ROLE_RADIOBUTTON) states |= NVDA_STATE_CHECKED;
				else states |= NVDA_STATE_SELECTED;
			}
			si->Release();
		}
		pat->Release();
		pat = nullptr;
	}
	if (SUCCEEDED(raw->GetPatternProvider(UIA_ValuePatternId, &pat)) && pat) {
		IValueProvider *vp = nullptr;
		if (SUCCEEDED(pat->QueryInterface(IID_IValueProvider, reinterpret_cast<void **>(&vp))) && vp) {
			BOOL ro = FALSE;
			if (SUCCEEDED(vp->get_IsReadOnly(&ro))) {
				if (ro) states |= NVDA_STATE_READONLY;
				else if (role == NVDA_ROLE_EDITABLETEXT || role == NVDA_ROLE_COMBOBOX) {
					states |= NVDA_STATE_EDITABLE;
				}
			}
			if (value.empty()) {
				BSTR bv = nullptr;
				if (SUCCEEDED(vp->get_Value(&bv)) && bv) {
					value.assign(bv, SysStringLen(bv));
					SysFreeString(bv);
				}
			}
			vp->Release();
		}
		pat->Release();
		pat = nullptr;
	} else if (role == NVDA_ROLE_EDITABLETEXT && !(states & NVDA_STATE_READONLY)) {
		states |= NVDA_STATE_EDITABLE;
	}

	if (role == NVDA_ROLE_LIST && !(states & NVDA_STATE_SELECTABLE) && !(states & NVDA_STATE_FOCUSABLE)) {
		states |= NVDA_STATE_READONLY;
	}
	if (role == NVDA_ROLE_LISTITEM && !(states & NVDA_STATE_SELECTABLE) && !(states & NVDA_STATE_FOCUSABLE)) {
		states |= NVDA_STATE_READONLY;
	}
	if (role == NVDA_ROLE_COMBOBOX) {
		states |= NVDA_STATE_HASPOPUP;
	}

	std::wstring doc_range_text;
	std::wstring node_lang;
	long prov_lcid = 0;
	if (get_prov_i4(raw, UIA_CulturePropertyId, &prov_lcid) && prov_lcid > 0) {
		node_lang = lcid_to_lang_tag(prov_lcid);
	}
	ITextProvider *node_tp = nullptr;
	if (SUCCEEDED(raw->GetPatternProvider(UIA_TextPatternId, &pat)) && pat) {
		has_text_pattern = true;
		ITextProvider *tp = nullptr;
		if (SUCCEEDED(pat->QueryInterface(IID_ITextProvider, reinterpret_cast<void **>(&tp))) && tp) {
			ITextRangeProvider *rp = nullptr;
			if (SUCCEEDED(tp->get_DocumentRange(&rp)) && rp) {
				BSTR bt = nullptr;
				if (SUCCEEDED(rp->GetText(-1, &bt)) && bt) {
					doc_range_text.assign(bt, SysStringLen(bt));
					SysFreeString(bt);
				}
				if (node_lang.empty()) {
					node_lang = get_range_lang_tag(rp);
				}
				rp->Release();
			}
			node_tp = tp;
		}
		pat->Release();
		pat = nullptr;
	}
	if (depth > 0 && ctx.root_tp && (role == NVDA_ROLE_STATICTEXT || node_lang.empty())) {
		ITextRangeProvider *rp = nullptr;
		if (SUCCEEDED(ctx.root_tp->RangeFromChild(raw, &rp)) && rp) {
			if (doc_range_text.empty() && role == NVDA_ROLE_STATICTEXT) {
				BSTR bt = nullptr;
				if (SUCCEEDED(rp->GetText(-1, &bt)) && bt) {
					std::wstring candidate(bt, SysStringLen(bt));
					SysFreeString(bt);
					if (!candidate.empty() && candidate != ctx.root_doc_text) {
						doc_range_text = std::move(candidate);
					}
				}
			}
			if (node_lang.empty()) {
				node_lang = get_range_lang_tag(rp);
			}
			rp->Release();
		}
	}

	std::vector<StreamAttr> attrs;
	if (flags & 2u) {
		attrs.push_back({L"isHidden", L"1"});
	}
	if (!xml_roles.empty()) {
		attrs.push_back({L"xml-roles", xml_roles});
	}
	if (heading_level > 0) {
		wchar_t lbuf[16];
		_snwprintf(lbuf, 16, L"%d", heading_level);
		lbuf[15] = L'\0';
		attrs.push_back({L"level", lbuf});
	}
	if (!desc.empty()) {
		attrs.push_back({L"description", desc});
	}
	if (!shortcut.empty()) {
		attrs.push_back({L"keyboardShortcut", shortcut});
	}
	auto ph_it = aria_props.find(L"placeholder");
	if (ph_it != aria_props.end() && !ph_it->second.empty()) {
		attrs.push_back({L"placeholder-text", ph_it->second});
	}
	auto cur_it = aria_props.find(L"current");
	if (cur_it != aria_props.end() && !cur_it->second.empty() && cur_it->second != L"false") {
		attrs.push_back({L"current", cur_it->second});
	}
	auto hp_it = aria_props.find(L"haspopup");
	if (hp_it != aria_props.end() && !hp_it->second.empty() && hp_it->second != L"false") {
		attrs.push_back({L"haspopup", hp_it->second});
		states |= NVDA_STATE_HASPOPUP;
	}
	auto sort_it = aria_props.find(L"sort");
	if (sort_it != aria_props.end() && !sort_it->second.empty() && sort_it->second != L"none") {
		attrs.push_back({L"sort", sort_it->second});
	}
	if (states & NVDA_STATE_CLICKABLE) {
		attrs.push_back({L"clickable", L"1"});
	}

	/* Table & cell attributes */
	int32_t next_table_id = ctx.active_table_id;
	if (role == NVDA_ROLE_TABLE) {
		long rows = 0, cols = 0;
		IUnknown *gpat = nullptr;
		if (SUCCEEDED(raw->GetPatternProvider(UIA_GridPatternId, &gpat)) && gpat) {
			IGridProvider *gp = nullptr;
			if (SUCCEEDED(gpat->QueryInterface(IID_IGridProvider, reinterpret_cast<void **>(&gp))) && gp) {
				int r = 0, c = 0;
				if (SUCCEEDED(gp->get_RowCount(&r))) rows = r;
				if (SUCCEEDED(gp->get_ColumnCount(&c))) cols = c;
				gp->Release();
			}
			gpat->Release();
		}
		bool is_layout = (aria_role == L"presentation" || aria_role == L"none" ||
			aria_props[L"layout"] == L"true" || aria_props[L"layout-guess"] == L"true");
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
		if (is_layout) {
			attrs.push_back({L"table-layout", L"1"});
		}
		next_table_id = node_id;
	} else if (
		(role == NVDA_ROLE_TABLECELL || role == NVDA_ROLE_TABLECOLUMNHEADER || role == NVDA_ROLE_TABLEROWHEADER) &&
		ctx.active_table_id > 0
	) {
		wchar_t ibuf[24];
		_snwprintf(ibuf, 24, L"%d", ctx.active_table_id);
		ibuf[23] = L'\0';
		attrs.push_back({L"table-id", ibuf});

		IUnknown *gipat = nullptr;
		if (SUCCEEDED(raw->GetPatternProvider(UIA_GridItemPatternId, &gipat)) && gipat) {
			IGridItemProvider *gip = nullptr;
			if (SUCCEEDED(gipat->QueryInterface(IID_IGridItemProvider, reinterpret_cast<void **>(&gip))) && gip) {
				int r = 0, c = 0, rs = 1, cs = 1;
				if (SUCCEEDED(gip->get_Row(&r))) {
					_snwprintf(ibuf, 24, L"%d", r + 1);
					ibuf[23] = L'\0';
					attrs.push_back({L"table-rownumber", ibuf});
				}
				if (SUCCEEDED(gip->get_Column(&c))) {
					_snwprintf(ibuf, 24, L"%d", c + 1);
					ibuf[23] = L'\0';
					attrs.push_back({L"table-columnnumber", ibuf});
				}
				if (SUCCEEDED(gip->get_RowSpan(&rs)) && rs > 1) {
					_snwprintf(ibuf, 24, L"%d", rs);
					ibuf[23] = L'\0';
					attrs.push_back({L"table-rowsspanned", ibuf});
				}
				if (SUCCEEDED(gip->get_ColumnSpan(&cs)) && cs > 1) {
					_snwprintf(ibuf, 24, L"%d", cs);
					ibuf[23] = L'\0';
					attrs.push_back({L"table-columnsspanned", ibuf});
				}
				gip->Release();
			}
			gipat->Release();
		}

		IUnknown *tipat = nullptr;
		if (SUCCEEDED(raw->GetPatternProvider(UIA_TableItemPatternId, &tipat)) && tipat) {
			ITableItemProvider *tip = nullptr;
			if (SUCCEEDED(tipat->QueryInterface(IID_ITableItemProvider, reinterpret_cast<void **>(&tip))) && tip) {
				for (int axis = 0; axis < 2; ++axis) {
					SAFEARRAY *sa = nullptr;
					HRESULT hhr = (axis == 0) ? tip->GetRowHeaderItems(&sa) : tip->GetColumnHeaderItems(&sa);
					if (SUCCEEDED(hhr) && sa) {
						LONG lb = 0, ub = -1;
						SafeArrayGetLBound(sa, 1, &lb);
						SafeArrayGetUBound(sa, 1, &ub);
						std::wstring hdr_refs;
						for (LONG hi = lb; hi <= ub; ++hi) {
							IUnknown *hunk = nullptr;
							if (SUCCEEDED(SafeArrayGetElement(sa, &hi, &hunk)) && hunk) {
								IRawElementProviderSimple *hraw = nullptr;
								if (SUCCEEDED(hunk->QueryInterface(
										IID_IRawElementProviderSimple, reinterpret_cast<void **>(&hraw)
									)) &&
									hraw) {
									std::string hkey = provider_stable_key(hraw, 0);
									int32_t hid = ctx.doc->reserve_node_id(hkey);
									if (hid > 0 && hid != node_id) {
										wchar_t rbuf[40];
										_snwprintf(rbuf, 40, L"%d,%d;", ctx.doc->doc_handle, hid);
										rbuf[39] = L'\0';
										hdr_refs += rbuf;
									}
									hraw->Release();
								}
								hunk->Release();
							}
						}
						SafeArrayDestroy(sa);
						if (!hdr_refs.empty()) {
							attrs.push_back({
								(axis == 0) ? L"table-rowheadercells" : L"table-columnheadercells",
								hdr_refs,
							});
						}
					}
				}
				tip->Release();
			}
			tipat->Release();
		}
	}

	bool is_embedded_app = (depth > 0 && role == NVDA_ROLE_APPLICATION);
	bool name_is_content = is_embedded_app ||
		(role == NVDA_ROLE_LINK || role == NVDA_ROLE_BUTTON || role == NVDA_ROLE_TOGGLEBUTTON ||
		 role == NVDA_ROLE_MENUBUTTON || role == NVDA_ROLE_SPLITBUTTON || role == NVDA_ROLE_HEADING ||
		 role == NVDA_ROLE_TAB || role == NVDA_ROLE_STATICTEXT || role == NVDA_ROLE_GRAPHIC);

	if (!name.empty() && !name_is_content) {
		attrs.push_back({L"name", name});
		if (role == NVDA_ROLE_CHECKBOX || role == NVDA_ROLE_SWITCH || role == NVDA_ROLE_RADIOBUTTON ||
			role == NVDA_ROLE_EDITABLETEXT || role == NVDA_ROLE_COMBOBOX ||
			role == NVDA_ROLE_SLIDER || role == NVDA_ROLE_SPINBUTTON) {
			attrs.push_back({L"alwaysReportName", L"true"});
		}
	} else if (!name.empty() && (role == NVDA_ROLE_BUTTON || role == NVDA_ROLE_LINK || role == NVDA_ROLE_GRAPHIC)) {
		/* Also keep name for ElementsListDialog / label fallback */
		attrs.push_back({L"name", name});
	}

	append_role_and_states_attrs(role, states, attrs);

	if (!ctx.stream->open_control(ctx.doc->doc_handle, node_id, flags, attrs)) {
		if (node_tp) {
			node_tp->Release();
		}
		return;
	}

	auto bnode = std::make_unique<BrowseNode>();
	bnode->id = node_id;
	bnode->parent_id = parent_id;
	bnode->backend = NodeBackend::UiaProvider;
	bnode->hwnd = ctx.root_hwnd;
	raw->AddRef();
	bnode->com_ptr = raw;
	bnode->role = role;
	bnode->states_mask = states;
	bnode->level = heading_level;
	bnode->has_text = has_text_pattern;
	bnode->is_password = is_password;
	bnode->name = name;
	bnode->value = value;
	bnode->description = desc;
	bnode->shortcut = shortcut;
	bnode->action_name = action_name;
	bnode->stable_key = stable_key;

	long live_setting = 0;
	if (get_prov_i4(raw, UIA_LiveSettingPropertyId, &live_setting)) {
		if (live_setting == 2) bnode->live_politeness = "assertive";
		else if (live_setting == 1) bnode->live_politeness = "polite";
		else bnode->live_politeness = "off";
	} else if (role == NVDA_ROLE_ALERT) {
		bnode->live_politeness = "assertive";
	}

	IRawElementProviderFragment *frag = nullptr;
	if (SUCCEEDED(raw->QueryInterface(IID_IRawElementProviderFragment, reinterpret_cast<void **>(&frag))) &&
		frag) {
		UiaRect ur;
		std::memset(&ur, 0, sizeof(ur));
		if (SUCCEEDED(frag->get_BoundingRectangle(&ur)) && (ur.width > 0 || ur.height > 0)) {
			bnode->has_location = true;
			bnode->left = static_cast<int32_t>(ur.left);
			bnode->top = static_cast<int32_t>(ur.top);
			bnode->width = static_cast<int32_t>(ur.width);
			bnode->height = static_cast<int32_t>(ur.height);
		}
	}

	BrowseNode *stored = ctx.doc->add_node(std::move(bnode));
	if (parent_id > 0 && stored) {
		BrowseNode *parent_node = ctx.doc->find_node(parent_id);
		if (parent_node) {
			parent_node->add_child(stored->id);
		}
	}

	/* Collect direct child fragments (leave embedded application content opaque to the buffer) */
	std::vector<IRawElementProviderSimple *> children;
	if (frag) {
		if (!is_embedded_app) {
			IRawElementProviderFragment *child = nullptr;
			if (SUCCEEDED(frag->Navigate(NavigateDirection_FirstChild, &child)) && child) {
				size_t guard = 0;
				while (child && guard < 4096) {
					guard++;
					IRawElementProviderSimple *craw = nullptr;
					if (SUCCEEDED(child->QueryInterface(
							IID_IRawElementProviderSimple, reinterpret_cast<void **>(&craw)
						)) &&
						craw) {
						children.push_back(craw);
					}
					IRawElementProviderFragment *next = nullptr;
					HRESULT nhr = child->Navigate(NavigateDirection_NextSibling, &next);
					child->Release();
					child = SUCCEEDED(nhr) ? next : nullptr;
				}
				if (child) child->Release();
			}
		}
		frag->Release();
	}

	uint32_t before_units = ctx.stream->unit_count();

	if (!children.empty()) {
		int32_t prev_table_id = ctx.active_table_id;
		bool prev_in_link = ctx.in_link;
		ITextProvider *prev_root_tp = ctx.root_tp;
		std::wstring prev_root_doc_text;
		bool switched_tp = false;
		if (node_tp && ctx.root_tp == nullptr) {
			ctx.root_tp = node_tp;
			prev_root_doc_text = ctx.root_doc_text;
			ctx.root_doc_text = doc_range_text;
			switched_tp = true;
		}
		ctx.active_table_id = next_table_id;
		if (role == NVDA_ROLE_LINK) ctx.in_link = true;
		for (IRawElementProviderSimple *craw : children) {
			walk_provider_node(ctx, craw, node_id, 0, depth + 1);
			craw->Release();
		}
		ctx.active_table_id = prev_table_id;
		ctx.in_link = prev_in_link;
		if (switched_tp) {
			ctx.root_tp = prev_root_tp;
			ctx.root_doc_text = std::move(prev_root_doc_text);
		}
	} else {
		/* Leaf or text-only node */
		if (role == NVDA_ROLE_EDITABLETEXT || role == NVDA_ROLE_COMBOBOX ||
			role == NVDA_ROLE_SLIDER || role == NVDA_ROLE_SPINBUTTON) {
			std::wstring shown = value;
			if (is_password && !shown.empty()) {
				shown.assign(shown.size(), L'*');
			}
			if (!shown.empty()) {
				ctx.stream->add_text(shown, node_lang);
			} else if (!doc_range_text.empty() && !is_password) {
				ctx.stream->add_text(doc_range_text, node_lang);
			}
		} else if (role == NVDA_ROLE_STATICTEXT) {
			if (!doc_range_text.empty()) {
				ctx.stream->add_text(doc_range_text, node_lang);
			} else if (!name.empty()) {
				ctx.stream->add_text(name, node_lang);
			} else if (!value.empty()) {
				ctx.stream->add_text(value, node_lang);
			}
		} else if (
			name_is_content || role == NVDA_ROLE_LISTITEM || role == NVDA_ROLE_TABLECELL ||
			role == NVDA_ROLE_TABLECOLUMNHEADER || role == NVDA_ROLE_TABLEROWHEADER ||
			role == NVDA_ROLE_TABLEROW
		) {
			if ((role == NVDA_ROLE_LISTITEM || role == NVDA_ROLE_TABLECELL ||
				 role == NVDA_ROLE_TABLECOLUMNHEADER || role == NVDA_ROLE_TABLEROWHEADER ||
				 role == NVDA_ROLE_TABLEROW) &&
				!doc_range_text.empty()) {
				ctx.stream->add_text(doc_range_text, node_lang);
			} else if (!name.empty()) {
				ctx.stream->add_text(name, node_lang);
			} else if (!doc_range_text.empty()) {
				ctx.stream->add_text(doc_range_text, node_lang);
			}
		} else if (!doc_range_text.empty()) {
			ctx.stream->add_text(doc_range_text, node_lang);
		}
	}

	if (node_tp) {
		node_tp->Release();
		node_tp = nullptr;
	}
	if (ctx.stream->unit_count() == before_units && needs_empty_space_text(role, name)) {
		ctx.stream->add_text(L" ");
	}

	ctx.stream->close_control();
}

/* Out-of-proc IUIAutomationElement fallback */
std::string elem_stable_key(IUIAutomationElement *elem, int32_t fallback_seq) {
	SAFEARRAY *sa = nullptr;
	if (SUCCEEDED(elem->GetRuntimeId(&sa)) && sa) {
		LONG lb = 0, ub = -1;
		SafeArrayGetLBound(sa, 1, &lb);
		SafeArrayGetUBound(sa, 1, &ub);
		if (ub >= lb) {
			std::string key = "uia:";
			for (LONG i = lb; i <= ub; ++i) {
				int val = 0;
				SafeArrayGetElement(sa, &i, &val);
				char buf[24];
				std::snprintf(buf, sizeof(buf), "%s%d", (i > lb) ? "." : "", val);
				key += buf;
			}
			SafeArrayDestroy(sa);
			return key;
		}
		SafeArrayDestroy(sa);
	}
	char buf[32];
	std::snprintf(buf, sizeof(buf), "uiaelem:%d", fallback_seq);
	return std::string(buf);
}

void walk_element_node(
	WalkCtx &ctx,
	IUIAutomation *uia,
	IUIAutomationTreeWalker *walker,
	IUIAutomationElement *elem,
	int32_t parent_id,
	int32_t forced_id,
	uint32_t depth
) {
	if (!elem || depth >= kMaxWalkDepth || ctx.visited >= kMaxWalkNodes) {
		if (depth >= kMaxWalkDepth || ctx.visited >= kMaxWalkNodes) {
			ctx.stream->set_truncated();
		}
		return;
	}
	ctx.visited++;
	std::string stable_key = elem_stable_key(elem, static_cast<int32_t>(ctx.visited));
	int32_t node_id = (forced_id > 0) ? forced_id : ctx.doc->reserve_node_id(stable_key);

	CONTROLTYPEID ct = UIA_CustomControlTypeId;
	elem->get_CurrentControlType(&ct);
	int32_t role = map_uia_control_type_to_nvda_role(static_cast<long>(ct));
	if (role == NVDA_ROLE_UNKNOWN) role = NVDA_ROLE_SECTION;

	std::wstring name;
	BSTR bstr = nullptr;
	if (SUCCEEDED(elem->get_CurrentName(&bstr)) && bstr) {
		name.assign(bstr, SysStringLen(bstr));
		SysFreeString(bstr);
	}

	uint64_t states = 0;
	BOOL bval = TRUE;
	if (SUCCEEDED(elem->get_CurrentIsEnabled(&bval)) && !bval) states |= NVDA_STATE_UNAVAILABLE;
	if (SUCCEEDED(elem->get_CurrentIsKeyboardFocusable(&bval)) && bval) states |= NVDA_STATE_FOCUSABLE;
	if (SUCCEEDED(elem->get_CurrentHasKeyboardFocus(&bval)) && bval) states |= NVDA_STATE_FOCUSED;
	if (SUCCEEDED(elem->get_CurrentIsOffscreen(&bval)) && bval) states |= NVDA_STATE_OFFSCREEN;
	if (role == NVDA_ROLE_LINK) states |= NVDA_STATE_LINKED;

	uint32_t flags = is_block_role(role) ? 1u : 0u;
	std::vector<StreamAttr> attrs;
	if (!name.empty() && role != NVDA_ROLE_STATICTEXT && role != NVDA_ROLE_HEADING && role != NVDA_ROLE_LINK &&
		role != NVDA_ROLE_BUTTON) {
		attrs.push_back({L"name", name});
	}
	append_role_and_states_attrs(role, states, attrs);

	if (!ctx.stream->open_control(ctx.doc->doc_handle, node_id, flags, attrs)) {
		return;
	}

	auto bnode = std::make_unique<BrowseNode>();
	bnode->id = node_id;
	bnode->parent_id = parent_id;
	bnode->backend = NodeBackend::UiaElement;
	bnode->hwnd = ctx.root_hwnd;
	elem->AddRef();
	bnode->com_ptr = elem;
	bnode->role = role;
	bnode->states_mask = states;
	bnode->name = name;
	bnode->stable_key = stable_key;
	BrowseNode *stored = ctx.doc->add_node(std::move(bnode));
	if (parent_id > 0 && stored) {
		BrowseNode *parent_node = ctx.doc->find_node(parent_id);
		if (parent_node) parent_node->add_child(stored->id);
	}

	uint32_t before_units = ctx.stream->unit_count();
	IUIAutomationElement *child = nullptr;
	if (walker && SUCCEEDED(walker->GetFirstChildElement(elem, &child)) && child) {
		size_t guard = 0;
		while (child && guard < 4096) {
			guard++;
			walk_element_node(ctx, uia, walker, child, node_id, 0, depth + 1);
			IUIAutomationElement *next = nullptr;
			HRESULT nhr = walker->GetNextSiblingElement(child, &next);
			child->Release();
			child = SUCCEEDED(nhr) ? next : nullptr;
		}
		if (child) child->Release();
	} else if (!name.empty() && (role == NVDA_ROLE_STATICTEXT || role == NVDA_ROLE_HEADING ||
								 role == NVDA_ROLE_LINK || role == NVDA_ROLE_BUTTON)) {
		ctx.stream->add_text(name);
	}
	if (ctx.stream->unit_count() == before_units && needs_empty_space_text(role, name)) {
		ctx.stream->add_text(L" ");
	}
	ctx.stream->close_control();
}

}  // namespace

std::string uia_provider_stable_key(void *raw_provider, int32_t fallback_index) {
	return provider_stable_key(static_cast<IRawElementProviderSimple *>(raw_provider), fallback_index);
}

bool walk_uia_render(
	HWND hwnd,
	bool prefer_provider,
	BrowseDoc &doc,
	StreamBuffer &out_stream,
	int32_t subtree_root_id,
	bool is_update
) {
	if (!hwnd || !IsWindow(hwnd)) {
		return false;
	}

	IRawElementProviderSimple *root_raw = nullptr;
	IUIAutomationElement *update_elem = nullptr;
	int32_t parent_id = 0;
	std::unordered_map<std::string, int32_t> reusable_children;

	if (is_update && subtree_root_id > 0) {
		BrowseNode *existing = doc.find_node(subtree_root_id);
		if (!existing) return false;
		parent_id = existing->parent_id;
		for (int32_t cid : existing->children) {
			BrowseNode *cn = doc.find_node(cid);
			if (cn && !cn->stable_key.empty()) {
				reusable_children[cn->stable_key] = cid;
			}
		}
		if (existing->backend == NodeBackend::UiaProvider && existing->com_ptr) {
			root_raw = static_cast<IRawElementProviderSimple *>(existing->com_ptr);
			root_raw->AddRef();
		} else if (existing->backend == NodeBackend::UiaElement && existing->com_ptr) {
			update_elem = static_cast<IUIAutomationElement *>(existing->com_ptr);
			update_elem->AddRef();
		}
	} else if (doc.doc_com_ptr && prefer_provider) {
		root_raw = static_cast<IRawElementProviderSimple *>(doc.doc_com_ptr);
		root_raw->AddRef();
	}

	if (root_raw) {
		uint32_t mark = out_stream.unit_count();
		uint32_t after_header = mark;
		if (is_update) {
			/* Detach old subtree nodes except keep reusable children's stable mapping?
			 * Actually storage.cpp moves reused nodes in-place; in our registry we keep reusable
			 * children in doc.nodes if reused, or remove replaced subtree first when non-reuse. */
			if (!out_stream.begin_update(doc.doc_handle, subtree_root_id)) {
				root_raw->Release();
				return false;
			}
			after_header = out_stream.unit_count();
		}
		WalkCtx ctx;
		ctx.doc = &doc;
		ctx.stream = &out_stream;
		ctx.root_hwnd = hwnd;
		ctx.is_update = is_update;
		ctx.reusable_children = is_update ? &reusable_children : nullptr;

		/* The document's root is walked at depth 0 when updated too, or an APPLICATION root would be taken
		 * for an application embedded in the document and left unwalked */
		uint32_t root_depth = (is_update && subtree_root_id != 1) ? 1u : 0u;
		walk_provider_node(ctx, root_raw, parent_id, is_update ? subtree_root_id : 1, root_depth);
		if (is_update) {
			out_stream.end_update();
			if (out_stream.unit_count() == after_header) {
				out_stream.truncate(mark);
				root_raw->Release();
				return false;
			}
		}
		root_raw->Release();
		return out_stream.unit_count() > 0;
	}

	if (prefer_provider || (is_update && !update_elem)) {
		/* Caller (dll_main) populates doc.doc_com_ptr from extra_lres before calling */
		if (update_elem) update_elem->Release();
		return false;
	}

	/* Out-of-proc IUIAutomationElement fallback */
	IUIAutomation *uia = nullptr;
	if (FAILED(CoCreateInstance(
			CLSID_CUIAutomation, nullptr, CLSCTX_INPROC_SERVER, IID_IUIAutomation, reinterpret_cast<void **>(&uia)
		)) ||
		!uia) {
		if (update_elem) update_elem->Release();
		return false;
	}
	IUIAutomationCondition *true_cond = nullptr;
	IUIAutomationTreeWalker *walker = nullptr;
	if (SUCCEEDED(uia->CreateTrueCondition(&true_cond)) && true_cond) {
		uia->CreateTreeWalker(true_cond, &walker);
		true_cond->Release();
	}
	IUIAutomationElement *root_elem = nullptr;
	bool ok = false;
	if (update_elem) {
		/* An update replaces the target's subtree, and so is framed as one, as the provider walk does */
		uint32_t mark = out_stream.unit_count();
		if (out_stream.begin_update(doc.doc_handle, subtree_root_id)) {
			uint32_t after_header = out_stream.unit_count();
			WalkCtx ctx;
			ctx.doc = &doc;
			ctx.stream = &out_stream;
			ctx.root_hwnd = hwnd;
			ctx.is_update = true;
			walk_element_node(ctx, uia, walker, update_elem, parent_id, subtree_root_id, 0);
			out_stream.end_update();
			if (out_stream.unit_count() == after_header) {
				out_stream.truncate(mark);
			} else {
				ok = true;
			}
		}
		update_elem->Release();
	} else if (SUCCEEDED(uia->ElementFromHandle(hwnd, &root_elem)) && root_elem) {
		WalkCtx ctx;
		ctx.doc = &doc;
		ctx.stream = &out_stream;
		ctx.root_hwnd = hwnd;
		ctx.is_update = false;
		walk_element_node(ctx, uia, walker, root_elem, 0, 1, 0);
		root_elem->Release();
		ok = out_stream.unit_count() > 0;
	}
	if (walker) walker->Release();
	uia->Release();
	return ok;
}

}  // namespace linda_browse
