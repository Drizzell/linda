#include "uia_defs.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef HANDLE LINDA_HUIANODE;
typedef HRESULT(WINAPI *pfn_UiaNodeFromHandle)(HWND hwnd, LINDA_HUIANODE *phnode);
typedef HRESULT(WINAPI *pfn_UiaGetPropertyValue)(LINDA_HUIANODE hnode, PROPERTYID propId, VARIANT *pResult);
typedef BOOL(WINAPI *pfn_UiaNodeRelease)(LINDA_HUIANODE hnode);

static IUIAutomation *g_uia = NULL;
static IUIAutomationTreeWalker *g_true_walker = NULL;
static HMODULE g_uia_core = NULL;
static pfn_UiaNodeFromHandle g_UiaNodeFromHandle = NULL;
static pfn_UiaGetPropertyValue g_UiaGetPropertyValue = NULL;
static pfn_UiaNodeRelease g_UiaNodeRelease = NULL;

static void resolve_uia_capi(void) {
	if (g_uia_core) {
		return;
	}
	g_uia_core = LoadLibraryW(L"uiautomationcore.dll");
	if (g_uia_core) {
		g_UiaNodeFromHandle = (pfn_UiaNodeFromHandle)(void *)GetProcAddress(g_uia_core, "UiaNodeFromHandle");
		g_UiaGetPropertyValue = (pfn_UiaGetPropertyValue)(void *)GetProcAddress(g_uia_core, "UiaGetPropertyValue");
		g_UiaNodeRelease = (pfn_UiaNodeRelease)(void *)GetProcAddress(g_uia_core, "UiaNodeRelease");
	}
}

void uia_init(void) {
	resolve_uia_capi();
	if (!g_uia) {
		HRESULT hr = CoCreateInstance(
			CLSID_CUIAutomation, NULL, CLSCTX_INPROC_SERVER, IID_IUIAutomation, (void **)&g_uia
		);
		if (FAILED(hr)) {
			g_uia = NULL;
			return;
		}
	}
	if (g_uia && !g_true_walker) {
		IUIAutomationCondition *true_cond = NULL;
		if (SUCCEEDED(g_uia->CreateTrueCondition(&true_cond)) && true_cond) {
			/* Use CreateTreeWalker(trueCondition) — Wine's get_*ViewWalker returns E_NOTIMPL */
			if (FAILED(g_uia->CreateTreeWalker(true_cond, &g_true_walker))) {
				g_true_walker = NULL;
			}
			true_cond->Release();
		}
	}
}

void uia_shutdown(void) {
	text_uia_shutdown();
	if (g_true_walker) {
		g_true_walker->Release();
		g_true_walker = NULL;
	}
	if (g_uia) {
		g_uia->Release();
		g_uia = NULL;
	}
	if (g_uia_core) {
		FreeLibrary(g_uia_core);
		g_uia_core = NULL;
	}
	g_UiaNodeFromHandle = NULL;
	g_UiaGetPropertyValue = NULL;
	g_UiaNodeRelease = NULL;
}

bool uia_is_available(void) {
	return g_uia != NULL;
}

void uia_release_obj(void *uia_ptr, bool is_provider) {
	(void)is_provider;
	if (uia_ptr) {
		((IUnknown *)uia_ptr)->Release();
	}
}

static const char *map_uia_control_type(long ct) {
	switch (ct) {
	case UIA_ButtonControlTypeId: return "BUTTON";
	case UIA_CalendarControlTypeId: return "CALENDAR";
	case UIA_CheckBoxControlTypeId: return "CHECKBOX";
	case UIA_ComboBoxControlTypeId: return "COMBOBOX";
	case UIA_EditControlTypeId: return "EDITABLETEXT";
	case UIA_HyperlinkControlTypeId: return "LINK";
	case UIA_ImageControlTypeId: return "GRAPHIC";
	case UIA_ListItemControlTypeId: return "LISTITEM";
	case UIA_ListControlTypeId: return "LIST";
	case UIA_MenuControlTypeId: return "POPUPMENU";
	case UIA_MenuBarControlTypeId: return "MENUBAR";
	case UIA_MenuItemControlTypeId: return "MENUITEM";
	case UIA_ProgressBarControlTypeId: return "PROGRESSBAR";
	case UIA_RadioButtonControlTypeId: return "RADIOBUTTON";
	case UIA_ScrollBarControlTypeId: return "SCROLLBAR";
	case UIA_SliderControlTypeId: return "SLIDER";
	case UIA_SpinnerControlTypeId: return "SPINBUTTON";
	case UIA_StatusBarControlTypeId: return "STATUSBAR";
	case UIA_TabControlTypeId: return "TABCONTROL";
	case UIA_TabItemControlTypeId: return "TAB";
	case UIA_TextControlTypeId: return "STATICTEXT";
	case UIA_ToolBarControlTypeId: return "TOOLBAR";
	case UIA_ToolTipControlTypeId: return "TOOLTIP";
	case UIA_TreeControlTypeId: return "TREEVIEW";
	case UIA_TreeItemControlTypeId: return "TREEVIEWITEM";
	case UIA_CustomControlTypeId: return "UNKNOWN";
	case UIA_GroupControlTypeId: return "GROUPING";
	case UIA_ThumbControlTypeId: return "THUMB";
	case UIA_DataGridControlTypeId: return "TABLE";
	case UIA_DataItemControlTypeId: return "DATAITEM";
	case UIA_DocumentControlTypeId: return "DOCUMENT";
	case UIA_SplitButtonControlTypeId: return "SPLITBUTTON";
	case UIA_WindowControlTypeId: return "WINDOW";
	case UIA_PaneControlTypeId: return "PANE";
	case UIA_HeaderControlTypeId: return "HEADER";
	case UIA_HeaderItemControlTypeId: return "TABLECOLUMNHEADER";
	case UIA_TableControlTypeId: return "TABLE";
	case UIA_TitleBarControlTypeId: return "TITLEBAR";
	case UIA_SeparatorControlTypeId: return "SEPARATOR";
	default: return "UNKNOWN";
	}
}

static bool get_prov_prop_bstr(IRawElementProviderSimple *raw, PROPERTYID pid, wchar_t *out, size_t cap) {
	out[0] = L'\0';
	VARIANT v;
	VariantInit(&v);
	if (SUCCEEDED(raw->GetPropertyValue(pid, &v)) && v.vt == VT_BSTR && v.bstrVal) {
		wcsncpy(out, v.bstrVal, cap - 1);
		out[cap - 1] = L'\0';
		VariantClear(&v);
		return out[0] != L'\0';
	}
	VariantClear(&v);
	return false;
}

static bool get_prov_prop_i4(IRawElementProviderSimple *raw, PROPERTYID pid, long *out_val) {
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

static bool get_prov_prop_bool(IRawElementProviderSimple *raw, PROPERTYID pid, bool *out_val) {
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

static HWND resolve_hwnd_from_provider(HWND fallback_hwnd, IRawElementProviderSimple *raw) {
	if (fallback_hwnd && IsWindow(fallback_hwnd)) {
		return fallback_hwnd;
	}
	if (!raw) {
		return NULL;
	}
	VARIANT v;
	VariantInit(&v);
	HWND hw = NULL;
	if (SUCCEEDED(raw->GetPropertyValue(UIA_NativeWindowHandlePropertyId, &v))) {
		if (v.vt == VT_I4 && v.lVal != 0) hw = (HWND)(intptr_t)v.lVal;
		else if (v.vt == VT_I8 && v.llVal != 0) hw = (HWND)(intptr_t)v.llVal;
	}
	VariantClear(&v);
	if (hw && IsWindow(hw)) {
		return hw;
	}
	IRawElementProviderFragment *frag = NULL;
	if (SUCCEEDED(raw->QueryInterface(IID_IRawElementProviderFragment, (void **)&frag)) && frag) {
		IRawElementProviderFragmentRoot *froot = NULL;
		if (SUCCEEDED(frag->get_FragmentRoot(&froot)) && froot) {
			IRawElementProviderSimple *rraw = NULL;
			if (SUCCEEDED(froot->QueryInterface(IID_IRawElementProviderSimple, (void **)&rraw)) && rraw) {
				VariantInit(&v);
				if (SUCCEEDED(rraw->GetPropertyValue(UIA_NativeWindowHandlePropertyId, &v))) {
					if (v.vt == VT_I4 && v.lVal != 0) hw = (HWND)(intptr_t)v.lVal;
					else if (v.vt == VT_I8 && v.llVal != 0) hw = (HWND)(intptr_t)v.llVal;
				}
				VariantClear(&v);
				rraw->Release();
			}
			froot->Release();
		}
		frag->Release();
	}
	return (hw && IsWindow(hw)) ? hw : NULL;
}

static void collect_header_text_from_sa(
	IRawElementProviderSimple *self_raw,
	SAFEARRAY *sa,
	wchar_t *out,
	size_t cap,
	bool *has_out
) {
	if (!sa) {
		return;
	}
	VARTYPE vt = VT_EMPTY;
	if (FAILED(SafeArrayGetVartype(sa, &vt)) || (vt != VT_UNKNOWN && vt != VT_DISPATCH)) {
		SafeArrayDestroy(sa);
		return;
	}
	if (SafeArrayGetDim(sa) != 1) {
		SafeArrayDestroy(sa);
		return;
	}
	LONG lb = 0, ub = -1;
	if (FAILED(SafeArrayGetLBound(sa, 1, &lb)) || FAILED(SafeArrayGetUBound(sa, 1, &ub)) || ub < lb) {
		SafeArrayDestroy(sa);
		return;
	}
	size_t used = 0;
	out[0] = L'\0';
	for (LONG idx = lb; idx <= ub && used + 2 < cap; ++idx) {
		IUnknown *unk = NULL;
		if (FAILED(SafeArrayGetElement(sa, &idx, &unk)) || !unk) {
			continue;
		}
		IRawElementProviderSimple *hraw = NULL;
		if (SUCCEEDED(unk->QueryInterface(IID_IRawElementProviderSimple, (void **)&hraw)) && hraw) {
			if (hraw != self_raw) {
				wchar_t hname[BRIDGE_NAME_MAX];
				if (get_prov_prop_bstr(hraw, UIA_NamePropertyId, hname, BRIDGE_NAME_MAX)) {
					size_t hlen = wcslen(hname);
					if (hlen > 0) {
						if (used > 0 && used + 1 < cap) {
							out[used++] = L' ';
						}
						size_t avail = (cap - 1) - used;
						size_t take = (hlen < avail) ? hlen : avail;
						memcpy(out + used, hname, take * sizeof(wchar_t));
						used += take;
						out[used] = L'\0';
					}
				}
			}
			hraw->Release();
		}
		unk->Release();
	}
	SafeArrayDestroy(sa);
	if (used > 0) {
		*has_out = true;
	}
}

static void extract_provider_patterns(HWND hwnd, IRawElementProviderSimple *raw, bridge_snapshot_t *snap) {
	IUnknown *pat = NULL;
	if (SUCCEEDED(raw->GetPatternProvider(UIA_InvokePatternId, &pat)) && pat) {
		bridge_snapshot_add_action(snap, "invoke");
		pat->Release();
		pat = NULL;
	}
	if (SUCCEEDED(raw->GetPatternProvider(UIA_TogglePatternId, &pat)) && pat) {
		bridge_snapshot_add_state(snap, "CHECKABLE");
		bridge_snapshot_add_action(snap, "toggle");
		IToggleProvider *tp = NULL;
		if (SUCCEEDED(pat->QueryInterface(IID_IToggleProvider, (void **)&tp)) && tp) {
			ToggleState ts = ToggleState_Off;
			if (SUCCEEDED(tp->get_ToggleState(&ts))) {
				if (ts == ToggleState_On) bridge_snapshot_add_state(snap, "CHECKED");
				else if (ts == ToggleState_Indeterminate) bridge_snapshot_add_state(snap, "HALFCHECKED");
			}
			tp->Release();
		}
		pat->Release();
		pat = NULL;
	}
	if (SUCCEEDED(raw->GetPatternProvider(UIA_ExpandCollapsePatternId, &pat)) && pat) {
		IExpandCollapseProvider *ec = NULL;
		if (SUCCEEDED(pat->QueryInterface(IID_IExpandCollapseProvider, (void **)&ec)) && ec) {
			ExpandCollapseState ecs = ExpandCollapseState_Collapsed;
			if (SUCCEEDED(ec->get_ExpandCollapseState(&ecs))) {
				if (ecs == ExpandCollapseState_Expanded || ecs == ExpandCollapseState_PartiallyExpanded) {
					bridge_snapshot_add_state(snap, "EXPANDED");
					bridge_snapshot_add_action(snap, "collapse");
				} else if (ecs == ExpandCollapseState_Collapsed) {
					bridge_snapshot_add_state(snap, "COLLAPSED");
					bridge_snapshot_add_action(snap, "expand");
				}
			}
			ec->Release();
		}
		pat->Release();
		pat = NULL;
	}
	if (SUCCEEDED(raw->GetPatternProvider(UIA_SelectionItemPatternId, &pat)) && pat) {
		bridge_snapshot_add_state(snap, "SELECTABLE");
		bridge_snapshot_add_action(snap, "select");
		ISelectionItemProvider *si = NULL;
		if (SUCCEEDED(pat->QueryInterface(IID_ISelectionItemProvider, (void **)&si)) && si) {
			BOOL sel = FALSE;
			if (SUCCEEDED(si->get_IsSelected(&sel)) && sel) {
				bridge_snapshot_add_state(snap, "SELECTED");
			}
			si->Release();
		}
		pat->Release();
		pat = NULL;
	}
	if (SUCCEEDED(raw->GetPatternProvider(UIA_ValuePatternId, &pat)) && pat) {
		IValueProvider *vp = NULL;
		if (SUCCEEDED(pat->QueryInterface(IID_IValueProvider, (void **)&vp)) && vp) {
			BOOL ro = FALSE;
			if (SUCCEEDED(vp->get_IsReadOnly(&ro)) && ro) {
				bridge_snapshot_add_state(snap, "READONLY");
			}
			if (!snap->has_value && !snap->is_password) {
				BSTR bv = NULL;
				if (SUCCEEDED(vp->get_Value(&bv)) && bv) {
					wcsncpy(snap->value, bv, BRIDGE_VALUE_MAX - 1);
					snap->value[BRIDGE_VALUE_MAX - 1] = L'\0';
					snap->has_value = true;
					SysFreeString(bv);
				}
			}
			vp->Release();
		} else {
			HWND target_hwnd = resolve_hwnd_from_provider(hwnd, raw);
			if (target_hwnd && bridge_prepare_uia_value_op(target_hwnd)) {
				LRESULT lres = LresultFromObject(IID_IRawElementProviderSimple, 0, (LPUNKNOWN)raw);
				if (lres != 0) {
					linda_hook_uia_value_reply_t reply;
					bool maybe_consumed = false;
					bool sent_ok = bridge_send_uia_value_op(
						target_hwnd, (int64_t)lres, LINDA_UIA_VALUE_GET, NULL, &reply, &maybe_consumed
					);
					if (!sent_ok && !maybe_consumed) {
						uia_discard_lres((int64_t)lres);
					}
					if (sent_ok && reply.ok) {
						if (reply.has_readonly && reply.is_readonly) {
							bridge_snapshot_add_state(snap, "READONLY");
						}
						if (!snap->has_value && !snap->is_password && reply.has_value) {
							wcsncpy(snap->value, reply.value, BRIDGE_VALUE_MAX - 1);
							snap->value[BRIDGE_VALUE_MAX - 1] = L'\0';
							snap->has_value = true;
						}
					}
				}
			}
		}
		pat->Release();
		pat = NULL;
	}
	if (SUCCEEDED(raw->GetPatternProvider(UIA_RangeValuePatternId, &pat)) && pat) {
		IRangeValueProvider *rv = NULL;
		if (SUCCEEDED(pat->QueryInterface(IID_IRangeValueProvider, (void **)&rv)) && rv) {
			BOOL ro = FALSE;
			if (SUCCEEDED(rv->get_IsReadOnly(&ro)) && ro) {
				bridge_snapshot_add_state(snap, "READONLY");
			}
			double val = 0.0;
			if (!snap->has_value && SUCCEEDED(rv->get_Value(&val))) {
				_snwprintf(snap->value, BRIDGE_VALUE_MAX, L"%g", val);
				snap->value[BRIDGE_VALUE_MAX - 1] = L'\0';
				snap->has_value = true;
			}
			rv->Release();
		}
		pat->Release();
		pat = NULL;
	}
	if (SUCCEEDED(raw->GetPatternProvider(UIA_SelectionPatternId, &pat)) && pat) {
		ISelectionProvider *sp = NULL;
		if (SUCCEEDED(pat->QueryInterface(IID_ISelectionProvider, (void **)&sp)) && sp) {
			BOOL multi = FALSE;
			if (SUCCEEDED(sp->get_CanSelectMultiple(&multi)) && multi) {
				bridge_snapshot_add_state(snap, "MULTISELECTABLE");
			}
			sp->Release();
		}
		pat->Release();
		pat = NULL;
	}
	if (SUCCEEDED(raw->GetPatternProvider(UIA_TextPatternId, &pat)) && pat) {
		snap->has_text = true;
		pat->Release();
		pat = NULL;
	}
	if (SUCCEEDED(raw->GetPatternProvider(LINDA_UIA_ScrollPatternId, &pat)) && pat) {
		IScrollProvider *sc = NULL;
		if (SUCCEEDED(pat->QueryInterface(IID_IScrollProvider, (void **)&sc)) && sc) {
			BOOL vscroll = FALSE;
			if (SUCCEEDED(sc->get_VerticallyScrollable(&vscroll)) && vscroll && !snap->has_value) {
				double pct = 0.0;
				if (SUCCEEDED(sc->get_VerticalScrollPercent(&pct)) && pct >= 0.0) {
					_snwprintf(snap->value, BRIDGE_VALUE_MAX, L"%g%%", pct);
					snap->value[BRIDGE_VALUE_MAX - 1] = L'\0';
					snap->has_value = true;
				}
			}
			sc->Release();
		}
		pat->Release();
		pat = NULL;
	}
	if (SUCCEEDED(raw->GetPatternProvider(LINDA_UIA_GridPatternId, &pat)) && pat) {
		if (strcmp(snap->role, "UNKNOWN") == 0 || strcmp(snap->role, "PANE") == 0) {
			snprintf(snap->role, sizeof(snap->role), "%s", "TABLE");
		}
		IGridProvider *gp = NULL;
		if (SUCCEEDED(pat->QueryInterface(IID_IGridProvider, (void **)&gp)) && gp) {
			int rc = 0, cc = 0;
			if (SUCCEEDED(gp->get_RowCount(&rc)) && rc >= 0) {
				snap->has_row_count = true;
				snap->row_count = (int32_t)rc;
			}
			if (SUCCEEDED(gp->get_ColumnCount(&cc)) && cc >= 0) {
				snap->has_column_count = true;
				snap->column_count = (int32_t)cc;
			}
			gp->Release();
		}
		pat->Release();
		pat = NULL;
	}
	if (SUCCEEDED(raw->GetPatternProvider(LINDA_UIA_TablePatternId, &pat)) && pat) {
		if (strcmp(snap->role, "UNKNOWN") == 0 || strcmp(snap->role, "PANE") == 0) {
			snprintf(snap->role, sizeof(snap->role), "%s", "TABLE");
		}
		pat->Release();
		pat = NULL;
	}
	if (SUCCEEDED(raw->GetPatternProvider(LINDA_UIA_GridItemPatternId, &pat)) && pat) {
		IGridItemProvider *gip = NULL;
		if (SUCCEEDED(pat->QueryInterface(IID_IGridItemProvider, (void **)&gip)) && gip) {
			int r = -1, c = -1, rs = 0, cs = 0;
			if (SUCCEEDED(gip->get_Row(&r)) && r >= 0) {
				snap->has_row_number = true;
				snap->row_number = (int32_t)r + 1;
			}
			if (SUCCEEDED(gip->get_Column(&c)) && c >= 0) {
				snap->has_column_number = true;
				snap->column_number = (int32_t)c + 1;
			}
			if (SUCCEEDED(gip->get_RowSpan(&rs)) && rs > 0) {
				snap->has_row_span = true;
				snap->row_span = (int32_t)rs;
			}
			if (SUCCEEDED(gip->get_ColumnSpan(&cs)) && cs > 0) {
				snap->has_column_span = true;
				snap->column_span = (int32_t)cs;
			}
			IRawElementProviderSimple *grid_raw = NULL;
			if (SUCCEEDED(gip->get_ContainingGrid(&grid_raw)) && grid_raw) {
				bridge_cached_obj_t *grid_cached = obj_cache_upsert_uia(hwnd, grid_raw, true, false);
				if (grid_cached) {
					snprintf(snap->table_id, sizeof(snap->table_id), "%s", grid_cached->id);
				}
				grid_raw->Release();
			}
			gip->Release();
		}
		pat->Release();
		pat = NULL;
	}
	if (SUCCEEDED(raw->GetPatternProvider(LINDA_UIA_TableItemPatternId, &pat)) && pat) {
		ITableItemProvider *tip = NULL;
		bool got_direct = false;
		if (SUCCEEDED(pat->QueryInterface(IID_ITableItemProvider, (void **)&tip)) && tip) {
			SAFEARRAY *sa_row = NULL;
			if (SUCCEEDED(tip->GetRowHeaderItems(&sa_row)) && sa_row) {
				collect_header_text_from_sa(
					raw, sa_row, snap->row_header_text, BRIDGE_DESC_MAX, &snap->has_row_header_text
				);
			}
			SAFEARRAY *sa_col = NULL;
			if (SUCCEEDED(tip->GetColumnHeaderItems(&sa_col)) && sa_col) {
				collect_header_text_from_sa(
					raw, sa_col, snap->column_header_text, BRIDGE_DESC_MAX, &snap->has_column_header_text
				);
			}
			got_direct = true;
			tip->Release();
		}
		if (!got_direct || (!snap->has_column_header_text && !snap->has_row_header_text)) {
			HWND target_hwnd = resolve_hwnd_from_provider(hwnd, raw);
			if (target_hwnd && bridge_prepare_uia_value_op(target_hwnd)) {
				LRESULT lres = LresultFromObject(IID_IRawElementProviderSimple, 0, (LPUNKNOWN)raw);
				if (lres != 0) {
					linda_hook_uia_value_reply_t reply;
					bool maybe_consumed = false;
					bool sent_ok = bridge_send_uia_value_op(
						target_hwnd,
						(int64_t)lres,
						LINDA_UIA_TABLE_HEADERS_GET,
						NULL,
						&reply,
						&maybe_consumed
					);
					if (!sent_ok && !maybe_consumed) {
						uia_discard_lres((int64_t)lres);
					}
					if (sent_ok && reply.ok) {
						if (reply.has_value && reply.value[0]) {
							wcsncpy(snap->column_header_text, reply.value, BRIDGE_DESC_MAX - 1);
							snap->column_header_text[BRIDGE_DESC_MAX - 1] = L'\0';
							snap->has_column_header_text = true;
						}
						if (reply.has_extra && reply.extra[0]) {
							wcsncpy(snap->row_header_text, reply.extra, BRIDGE_DESC_MAX - 1);
							snap->row_header_text[BRIDGE_DESC_MAX - 1] = L'\0';
							snap->has_row_header_text = true;
						}
					}
				}
			}
		}
		pat->Release();
		pat = NULL;
	}
}

static void gather_provider_text_rec(
	IRawElementProviderSimple *raw,
	wchar_t *out,
	size_t cap,
	size_t *io_len,
	int depth,
	int *io_budget
);

bool uia_fill_snapshot_from_provider(
	HWND hwnd,
	IRawElementProviderSimple *raw,
	bridge_snapshot_t *snap,
	bridge_cached_obj_t **out_cached
) {
	if (!raw || !snap) {
		return false;
	}
	HWND host_hwnd = hwnd;
	VARIANT vnh;
	VariantInit(&vnh);
	if (SUCCEEDED(raw->GetPropertyValue(UIA_NativeWindowHandlePropertyId, &vnh))) {
		HWND nh = NULL;
		if (vnh.vt == VT_I4 && vnh.lVal != 0) nh = (HWND)(intptr_t)vnh.lVal;
		else if (vnh.vt == VT_I8 && vnh.llVal != 0) nh = (HWND)(intptr_t)vnh.llVal;
		if (nh && IsWindow(nh)) {
			hwnd = nh;
		}
	}
	VariantClear(&vnh);
	bool is_pw = bridge_is_hwnd_password(hwnd);
	bool bval = false;
	if (get_prov_prop_bool(raw, UIA_IsPasswordPropertyId, &bval) && bval) {
		is_pw = true;
	}
	bridge_cached_obj_t *cached = obj_cache_upsert_uia(hwnd, raw, true, is_pw);
	if (!cached) {
		return false;
	}
	if (out_cached) {
		*out_cached = cached;
	}
	bridge_snapshot_init(snap, hwnd, cached->id);
	snprintf(snap->api, sizeof(snap->api), "%s", "uia");
	snap->is_password = is_pw;
	if (is_pw) {
		bridge_snapshot_add_state(snap, "PROTECTED");
	}

	long ct = UIA_CustomControlTypeId;
	if (get_prov_prop_i4(raw, UIA_ControlTypePropertyId, &ct)) {
		bool is_dlg = false;
		if (ct == UIA_WindowControlTypeId &&
			get_prov_prop_bool(raw, LINDA_UIA_IsDialogPropertyId, &is_dlg) && is_dlg) {
			snprintf(snap->role, sizeof(snap->role), "%s", "DIALOG");
		} else {
			snprintf(snap->role, sizeof(snap->role), "%s", map_uia_control_type(ct));
		}
	} else {
		snprintf(snap->role, sizeof(snap->role), "%s", "PANE");
	}
	{
		wchar_t aria_role_buf[64];
		if (get_prov_prop_bstr(raw, 30101 /* UIA_AriaRolePropertyId */, aria_role_buf, 64)) {
			if (_wcsicmp(aria_role_buf, L"application") == 0) {
				snprintf(snap->role, sizeof(snap->role), "%s", "APPLICATION");
			}
		}
	}

	if (get_prov_prop_bstr(raw, UIA_NamePropertyId, snap->name, BRIDGE_NAME_MAX)) {
		if (is_pw) bridge_mask_wstr(snap->name);
		snap->has_name = true;
	}
	if (get_prov_prop_bstr(raw, UIA_HelpTextPropertyId, snap->description, BRIDGE_DESC_MAX)) {
		snap->has_description = true;
	}
	if (get_prov_prop_bstr(raw, UIA_AcceleratorKeyPropertyId, snap->shortcut, BRIDGE_SHORTCUT_MAX) ||
		get_prov_prop_bstr(raw, UIA_AccessKeyPropertyId, snap->shortcut, BRIDGE_SHORTCUT_MAX)) {
		snap->has_shortcut = true;
	}
	if (get_prov_prop_bool(raw, UIA_IsEnabledPropertyId, &bval) && !bval) {
		bridge_snapshot_add_state(snap, "UNAVAILABLE");
	}
	if (get_prov_prop_bool(raw, UIA_IsKeyboardFocusablePropertyId, &bval) && bval) {
		bridge_snapshot_add_state(snap, "FOCUSABLE");
	}
	if (get_prov_prop_bool(raw, UIA_HasKeyboardFocusPropertyId, &bval) && bval) {
		bridge_snapshot_add_state(snap, "FOCUSED");
	}
	if (get_prov_prop_bool(raw, UIA_IsOffscreenPropertyId, &bval) && bval) {
		bridge_snapshot_add_state(snap, "OFFSCREEN");
	}
	if (get_prov_prop_bstr(raw, UIA_ValueValuePropertyId, snap->value, BRIDGE_VALUE_MAX)) {
		if (is_pw) bridge_mask_wstr(snap->value);
		snap->has_value = true;
	}
	if (get_prov_prop_bool(raw, UIA_ValueIsReadOnlyPropertyId, &bval) && bval) {
		bridge_snapshot_add_state(snap, "READONLY");
	}
	long pos_val = 0;
	if (get_prov_prop_i4(raw, LINDA_UIA_LevelPropertyId, &pos_val) && pos_val > 0) {
		snap->has_level = true;
		snap->level = (int32_t)pos_val;
	}
	if (get_prov_prop_i4(raw, LINDA_UIA_PositionInSetPropertyId, &pos_val) && pos_val > 0) {
		snap->has_index_in_group = true;
		snap->index_in_group = (int32_t)pos_val;
	}
	if (get_prov_prop_i4(raw, LINDA_UIA_SizeOfSetPropertyId, &pos_val) && pos_val > 0) {
		snap->has_similar_items = true;
		snap->similar_items_in_group = (int32_t)pos_val;
	}
	if (get_prov_prop_i4(raw, UIA_ToggleToggleStatePropertyId, &pos_val)) {
		bridge_snapshot_add_state(snap, "CHECKABLE");
		if (pos_val == ToggleState_On) bridge_snapshot_add_state(snap, "CHECKED");
		else if (pos_val == ToggleState_Indeterminate) bridge_snapshot_add_state(snap, "HALFCHECKED");
	}
	if (get_prov_prop_i4(raw, UIA_ExpandCollapseExpandCollapseStatePropertyId, &pos_val)) {
		if (pos_val == ExpandCollapseState_Expanded || pos_val == ExpandCollapseState_PartiallyExpanded) {
			bridge_snapshot_add_state(snap, "EXPANDED");
		} else if (pos_val == ExpandCollapseState_Collapsed) {
			bridge_snapshot_add_state(snap, "COLLAPSED");
		}
	}
	if (get_prov_prop_bool(raw, UIA_SelectionItemIsSelectedPropertyId, &bval) && bval) {
		bridge_snapshot_add_state(snap, "SELECTABLE");
		bridge_snapshot_add_state(snap, "SELECTED");
	}
	long live_val = -1;
	if (get_prov_prop_i4(raw, 30135 /* UIA_LiveSettingPropertyId */, &live_val)) {
		if (live_val == 2) snprintf(snap->live_politeness, sizeof(snap->live_politeness), "%s", "assertive");
		else if (live_val == 1) snprintf(snap->live_politeness, sizeof(snap->live_politeness), "%s", "polite");
		else if (live_val == 0) snprintf(snap->live_politeness, sizeof(snap->live_politeness), "%s", "off");
	}
	if (!snap->live_politeness[0]) {
		wchar_t aria_buf[256];
		if (get_prov_prop_bstr(raw, 30101 /* UIA_AriaRolePropertyId */, aria_buf, 256)) {
			if (_wcsicmp(aria_buf, L"alert") == 0) {
				snprintf(snap->live_politeness, sizeof(snap->live_politeness), "%s", "assertive");
			} else if (_wcsicmp(aria_buf, L"status") == 0 || _wcsicmp(aria_buf, L"log") == 0) {
				snprintf(snap->live_politeness, sizeof(snap->live_politeness), "%s", "polite");
			}
		}
	}
	if (!snap->live_politeness[0]) {
		wchar_t ap_buf[512];
		if (get_prov_prop_bstr(raw, 30102 /* UIA_AriaPropertiesPropertyId */, ap_buf, 512)) {
			if (wcsstr(ap_buf, L"live=assertive")) {
				snprintf(snap->live_politeness, sizeof(snap->live_politeness), "%s", "assertive");
			} else if (wcsstr(ap_buf, L"live=polite")) {
				snprintf(snap->live_politeness, sizeof(snap->live_politeness), "%s", "polite");
			} else if (wcsstr(ap_buf, L"live=off")) {
				snprintf(snap->live_politeness, sizeof(snap->live_politeness), "%s", "off");
			}
		}
	}
	if (!snap->live_politeness[0] && strcmp(snap->role, "ALERT") == 0) {
		snprintf(snap->live_politeness, sizeof(snap->live_politeness), "%s", "assertive");
	}
	if (!snap->has_name && snap->live_politeness[0] && strcmp(snap->live_politeness, "off") != 0) {
		size_t lt_len = 0;
		int lt_budget = 64;
		gather_provider_text_rec(raw, snap->live_text, BRIDGE_VALUE_MAX, &lt_len, 0, &lt_budget);
		if (lt_len > 0) {
			if (is_pw) bridge_mask_wstr(snap->live_text);
			snap->has_live_text = true;
		}
	}

	IRawElementProviderFragment *frag = NULL;
	if (SUCCEEDED(raw->QueryInterface(IID_IRawElementProviderFragment, (void **)&frag)) && frag) {
		IRawElementProviderFragment *par_frag = NULL;
		if (SUCCEEDED(frag->Navigate(NavigateDirection_Parent, &par_frag)) && par_frag) {
			snap->is_top_level = false;
			HWND par_hwnd = NULL;
			if (host_hwnd && host_hwnd != hwnd && IsWindow(host_hwnd)) {
				par_hwnd = host_hwnd;
			}
			if (!par_hwnd && hwnd && IsWindow(hwnd) && (GetWindowLongPtrW(hwnd, GWL_STYLE) & WS_CHILD)) {
				HWND anc = GetAncestor(hwnd, GA_PARENT);
				if (anc && anc != hwnd && anc != GetDesktopWindow() && IsWindow(anc)) {
					par_hwnd = anc;
				}
				if (!par_hwnd) {
					IRawElementProviderFragmentRoot *froot = NULL;
					if (SUCCEEDED(frag->get_FragmentRoot(&froot)) && froot) {
						IRawElementProviderSimple *froot_raw = NULL;
						if (SUCCEEDED(froot->QueryInterface(IID_IRawElementProviderSimple, (void **)&froot_raw)) &&
							froot_raw) {
							VARIANT vfr;
							VariantInit(&vfr);
							if (SUCCEEDED(froot_raw->GetPropertyValue(UIA_NativeWindowHandlePropertyId, &vfr))) {
								if (vfr.vt == VT_I4 && vfr.lVal != 0) par_hwnd = (HWND)(intptr_t)vfr.lVal;
								else if (vfr.vt == VT_I8 && vfr.llVal != 0) par_hwnd = (HWND)(intptr_t)vfr.llVal;
							}
							VariantClear(&vfr);
							froot_raw->Release();
						}
						froot->Release();
					}
				}
			}
			if (par_hwnd && par_hwnd != hwnd && IsWindow(par_hwnd)) {
				char hhex[20];
				bridge_fmt_hex64(hhex, sizeof(hhex), (uint64_t)(uintptr_t)par_hwnd);
				snprintf(snap->parent_id, sizeof(snap->parent_id), "w:%s:-4:0", hhex);
			}
			par_frag->Release();
		} else if (hwnd && IsWindow(hwnd) && !(GetWindowLongPtrW(hwnd, GWL_STYLE) & WS_CHILD)) {
			wchar_t wtitle[BRIDGE_NAME_MAX];
			wtitle[0] = L'\0';
			GetWindowTextW(hwnd, wtitle, BRIDGE_NAME_MAX);
			if (wtitle[0] && snap->has_name && wcscmp(wtitle, snap->name) != 0) {
				char hhex[20];
				bridge_fmt_hex64(hhex, sizeof(hhex), (uint64_t)(uintptr_t)hwnd);
				snprintf(snap->parent_id, sizeof(snap->parent_id), "w:%s:-1:0", hhex);
				snap->is_top_level = false;
			}
		}
		UiaRect ur;
		memset(&ur, 0, sizeof(ur));
		if (SUCCEEDED(frag->get_BoundingRectangle(&ur)) && (ur.width > 0 || ur.height > 0)) {
			snap->has_location = true;
			snap->left = (int32_t)ur.left;
			snap->top = (int32_t)ur.top;
			snap->width = (int32_t)ur.width;
			snap->height = (int32_t)ur.height;
		}
		frag->Release();
	}
	if (hwnd && IsWindow(hwnd) &&
		(_stricmp(snap->window_class_name, "Edit") == 0 ||
		 _stricmp(snap->window_class_name, "RICHEDIT50W") == 0 ||
		 _stricmp(snap->window_class_name, "RichEdit20W") == 0 ||
		 _stricmp(snap->window_class_name, "RichEdit20A") == 0 ||
		 _stricmp(snap->window_class_name, "RichEdit") == 0)) {
		if (GetWindowLongPtrW(hwnd, GWL_STYLE) & ES_MULTILINE) {
			bridge_snapshot_add_state(snap, "MULTILINE");
		}
	}
	extract_provider_patterns(host_hwnd ? host_hwnd : hwnd, raw, snap);
	return true;
}

bool uia_fill_snapshot_from_element(
	HWND hwnd,
	IUIAutomationElement *elem,
	bridge_snapshot_t *snap,
	bridge_cached_obj_t **out_cached
) {
	if (!elem || !snap) {
		return false;
	}
	HWND elem_hwnd = hwnd;
	UIA_HWND u_hwnd = NULL;
	if (!elem_hwnd && SUCCEEDED(elem->get_CurrentNativeWindowHandle(&u_hwnd)) && u_hwnd) {
		elem_hwnd = (HWND)u_hwnd;
	}
	bool is_pw = bridge_is_hwnd_password(elem_hwnd);
	BOOL bpw = FALSE;
	if (SUCCEEDED(elem->get_CurrentIsPassword(&bpw)) && bpw) {
		is_pw = true;
	}
	bridge_cached_obj_t *cached = obj_cache_upsert_uia(elem_hwnd, elem, false, is_pw);
	if (!cached) {
		return false;
	}
	if (out_cached) {
		*out_cached = cached;
	}
	bridge_snapshot_init(snap, elem_hwnd, cached->id);
	snprintf(snap->api, sizeof(snap->api), "%s", "uia");
	snap->is_password = is_pw;
	if (is_pw) {
		bridge_snapshot_add_state(snap, "PROTECTED");
	}

	CONTROLTYPEID ct = UIA_CustomControlTypeId;
	if (SUCCEEDED(elem->get_CurrentControlType(&ct))) {
		snprintf(snap->role, sizeof(snap->role), "%s", map_uia_control_type((long)ct));
	}
	BSTR bstr = NULL;
	if (SUCCEEDED(elem->get_CurrentName(&bstr)) && bstr) {
		wcsncpy(snap->name, bstr, BRIDGE_NAME_MAX - 1);
		snap->name[BRIDGE_NAME_MAX - 1] = L'\0';
		if (is_pw) bridge_mask_wstr(snap->name);
		snap->has_name = snap->name[0] != L'\0';
		SysFreeString(bstr);
		bstr = NULL;
	}
	if (SUCCEEDED(elem->get_CurrentHelpText(&bstr)) && bstr) {
		wcsncpy(snap->description, bstr, BRIDGE_DESC_MAX - 1);
		snap->description[BRIDGE_DESC_MAX - 1] = L'\0';
		snap->has_description = snap->description[0] != L'\0';
		SysFreeString(bstr);
		bstr = NULL;
	}
	if (SUCCEEDED(elem->get_CurrentAcceleratorKey(&bstr)) && bstr && bstr[0]) {
		wcsncpy(snap->shortcut, bstr, BRIDGE_SHORTCUT_MAX - 1);
		snap->shortcut[BRIDGE_SHORTCUT_MAX - 1] = L'\0';
		snap->has_shortcut = true;
		SysFreeString(bstr);
		bstr = NULL;
	} else if (bstr) {
		SysFreeString(bstr);
		bstr = NULL;
	}
	BOOL bval = FALSE;
	if (SUCCEEDED(elem->get_CurrentIsEnabled(&bval)) && !bval) {
		bridge_snapshot_add_state(snap, "UNAVAILABLE");
	}
	if (SUCCEEDED(elem->get_CurrentIsOffscreen(&bval)) && bval) {
		bridge_snapshot_add_state(snap, "OFFSCREEN");
	}
	RECT br;
	memset(&br, 0, sizeof(br));
	if (SUCCEEDED(elem->get_CurrentBoundingRectangle(&br)) && (br.right > br.left || br.bottom > br.top)) {
		snap->has_location = true;
		snap->left = (int32_t)br.left;
		snap->top = (int32_t)br.top;
		snap->width = (int32_t)(br.right - br.left);
		snap->height = (int32_t)(br.bottom - br.top);
	}
	/* Supplement with UiaNodeFromHandle / UiaGetPropertyValue where IUIAutomationElement returns E_NOTIMPL */
	if (elem_hwnd && g_UiaNodeFromHandle && g_UiaGetPropertyValue && g_UiaNodeRelease) {
		LINDA_HUIANODE hnode = NULL;
		if (SUCCEEDED(g_UiaNodeFromHandle(elem_hwnd, &hnode)) && hnode) {
			VARIANT vh;
			VariantInit(&vh);
			if (SUCCEEDED(g_UiaGetPropertyValue(hnode, UIA_HasKeyboardFocusPropertyId, &vh))) {
				if ((vh.vt == VT_BOOL && vh.boolVal != VARIANT_FALSE) || (vh.vt == VT_I4 && vh.lVal != 0)) {
					bridge_snapshot_add_state(snap, "FOCUSED");
				}
			}
			VariantClear(&vh);
			if (SUCCEEDED(g_UiaGetPropertyValue(hnode, UIA_IsKeyboardFocusablePropertyId, &vh))) {
				if ((vh.vt == VT_BOOL && vh.boolVal != VARIANT_FALSE) || (vh.vt == VT_I4 && vh.lVal != 0)) {
					bridge_snapshot_add_state(snap, "FOCUSABLE");
				}
			}
			VariantClear(&vh);
			g_UiaNodeRelease(hnode);
		}
	}
	return true;
}

static bool acquire_tier2_provider(HWND hwnd, IRawElementProviderSimple **out_raw) {
	*out_raw = NULL;
	if (!hwnd || !IsWindow(hwnd)) {
		return false;
	}
	LRESULT lr = 0;
	if (!bridge_send_uia_hook_query(hwnd, &lr) || lr == 0) {
		return false;
	}
	HRESULT hr = ObjectFromLresult(lr, IID_IRawElementProviderSimple, 0, (void **)out_raw);
	return SUCCEEDED(hr) && *out_raw != NULL;
}

bool uia_has_provider(HWND hwnd) {
	IRawElementProviderSimple *raw = NULL;
	if (acquire_tier2_provider(hwnd, &raw)) {
		raw->Release();
		return true;
	}
	return false;
}

bool uia_query_provider_snapshot(HWND hwnd, bridge_snapshot_t *out_snap) {
	if (!hwnd || !IsWindow(hwnd) || !out_snap) {
		return false;
	}
	IRawElementProviderSimple *raw = NULL;
	if (acquire_tier2_provider(hwnd, &raw)) {
		bool ok = uia_fill_snapshot_from_provider(hwnd, raw, out_snap, NULL);
		raw->Release();
		return ok;
	}
	return false;
}

bool uia_query_element_snapshot(HWND hwnd, bridge_snapshot_t *out_snap) {
	if (!hwnd || !IsWindow(hwnd) || !out_snap || !g_uia || win32_is_known_control(hwnd)) {
		return false;
	}
	IUIAutomationElement *elem = NULL;
	if (SUCCEEDED(g_uia->ElementFromHandle(hwnd, &elem)) && elem) {
		bool ok = uia_fill_snapshot_from_element(hwnd, elem, out_snap, NULL);
		elem->Release();
		return ok;
	}
	return false;
}

bool uia_query_hwnd_snapshot(HWND hwnd, bridge_snapshot_t *out_snap) {
	if (uia_query_provider_snapshot(hwnd, out_snap)) {
		return true;
	}
	return uia_query_element_snapshot(hwnd, out_snap);
}

bool uia_query_cached_snapshot(bridge_cached_obj_t *cached, bridge_snapshot_t *out_snap) {
	if (!cached || !cached->uia_elem || !out_snap) {
		return false;
	}
	HWND hwnd = cached->hwnd;
	bool is_provider = cached->uia_is_provider;
	IUnknown *unk = (IUnknown *)cached->uia_elem;
	unk->AddRef();
	bool ok = is_provider
		? uia_fill_snapshot_from_provider(hwnd, (IRawElementProviderSimple *)unk, out_snap, NULL)
		: uia_fill_snapshot_from_element(hwnd, (IUIAutomationElement *)unk, out_snap, NULL);
	unk->Release();
	return ok;
}

static bool is_non_stub_uia_element(IUIAutomationElement *elem) {
	if (!elem) {
		return false;
	}
	CONTROLTYPEID ct = UIA_CustomControlTypeId;
	if (SUCCEEDED(elem->get_CurrentControlType(&ct))) {
		const char *role = map_uia_control_type((long)ct);
		if (strcmp(role, "PANE") != 0 && strcmp(role, "WINDOW") != 0 && strcmp(role, "UNKNOWN") != 0) {
			return true;
		}
	}
	BSTR bstr = NULL;
	if (SUCCEEDED(elem->get_CurrentName(&bstr)) && bstr) {
		bool non_empty = (bstr[0] != L'\0');
		SysFreeString(bstr);
		if (non_empty) return true;
	}
	bstr = NULL;
	if (SUCCEEDED(elem->get_CurrentHelpText(&bstr)) && bstr) {
		bool non_empty = (bstr[0] != L'\0');
		SysFreeString(bstr);
		if (non_empty) return true;
	}
	bstr = NULL;
	if (SUCCEEDED(elem->get_CurrentAcceleratorKey(&bstr)) && bstr) {
		bool non_empty = (bstr[0] != L'\0');
		SysFreeString(bstr);
		if (non_empty) return true;
	}
	return false;
}

bool uia_query_focused_provider(HWND hwnd, bridge_snapshot_t *out_snap) {
	if (!hwnd || !IsWindow(hwnd) || !out_snap || win32_is_known_control(hwnd)) {
		return false;
	}
	IRawElementProviderSimple *raw = NULL;
	if (!acquire_tier2_provider(hwnd, &raw)) {
		return false;
	}
	IRawElementProviderFragmentRoot *root = NULL;
	IRawElementProviderFragment *focus_frag = NULL;
	if (SUCCEEDED(raw->QueryInterface(IID_IRawElementProviderFragmentRoot, (void **)&root)) && root) {
		if (SUCCEEDED(root->GetFocus(&focus_frag)) && focus_frag) {
			IRawElementProviderSimple *focus_raw = NULL;
			if (SUCCEEDED(focus_frag->QueryInterface(IID_IRawElementProviderSimple, (void **)&focus_raw)) &&
				focus_raw) {
				bool ok = uia_fill_snapshot_from_provider(hwnd, focus_raw, out_snap, NULL);
				focus_raw->Release();
				focus_frag->Release();
				root->Release();
				raw->Release();
				if (ok) {
					return true;
				}
				return false;
			}
			focus_frag->Release();
		}
		root->Release();
	}
	bool ok = uia_fill_snapshot_from_provider(hwnd, raw, out_snap, NULL);
	raw->Release();
	return ok;
}

bool uia_query_focused_element_non_stub(HWND hwnd, bridge_snapshot_t *out_snap) {
	if (!out_snap || !g_uia) {
		return false;
	}
	IUIAutomationElement *focused = NULL;
	if (FAILED(g_uia->GetFocusedElement(&focused)) || !focused) {
		return false;
	}
	UIA_HWND u_hwnd = NULL;
	HWND fhwnd = hwnd;
	if (SUCCEEDED(focused->get_CurrentNativeWindowHandle(&u_hwnd)) && u_hwnd) {
		fhwnd = (HWND)u_hwnd;
	}
	if (hwnd && fhwnd && fhwnd != hwnd) {
		focused->Release();
		return false;
	}
	if (fhwnd && win32_is_known_control(fhwnd)) {
		focused->Release();
		return false;
	}
	if (!is_non_stub_uia_element(focused)) {
		focused->Release();
		return false;
	}
	bool ok = uia_fill_snapshot_from_element(fhwnd, focused, out_snap, NULL);
	focused->Release();
	return ok;
}

bool uia_get_focused(HWND fg_hwnd, bridge_snapshot_t *out_snap) {
	if (uia_query_focused_provider(fg_hwnd, out_snap)) {
		return true;
	}
	return uia_query_focused_element_non_stub(fg_hwnd, out_snap);
}

bool uia_snapshot_from_lres(HWND hwnd, int64_t provider_lres, bridge_snapshot_t *out_snap) {
	if (!provider_lres || !out_snap) {
		return false;
	}
	IRawElementProviderSimple *raw = NULL;
	if (FAILED(ObjectFromLresult((LRESULT)provider_lres, IID_IRawElementProviderSimple, 0, (void **)&raw)) || !raw) {
		return false;
	}
	HWND target_hwnd = resolve_hwnd_from_provider(hwnd, raw);
	bool ok = false;
	if (target_hwnd && IsWindow(target_hwnd)) {
		ok = uia_fill_snapshot_from_provider(target_hwnd, raw, out_snap, NULL);
	}
	raw->Release();
	return ok;
}

void uia_discard_lres(int64_t provider_lres) {
	if (!provider_lres) {
		return;
	}
	IRawElementProviderSimple *raw = NULL;
	if (SUCCEEDED(ObjectFromLresult((LRESULT)provider_lres, IID_IRawElementProviderSimple, 0, (void **)&raw)) && raw) {
		raw->Release();
	}
}

bool uia_cached_stable_key(const bridge_cached_obj_t *cached, char *out_key, size_t cap) {
	if (!cached || !cached->uia_elem || cached->uia_is_provider || !out_key || cap == 0) {
		return false;
	}
	out_key[0] = '\0';
	IUIAutomationElement *elem = (IUIAutomationElement *)cached->uia_elem;
	SAFEARRAY *sa = NULL;
	if (SUCCEEDED(elem->GetRuntimeId(&sa)) && sa) {
		LONG lb = 0, ub = -1;
		SafeArrayGetLBound(sa, 1, &lb);
		SafeArrayGetUBound(sa, 1, &ub);
		if (ub >= lb) {
			size_t pos = (size_t)snprintf(out_key, cap, "uia:");
			for (LONG i = lb; i <= ub && pos + 1 < cap; ++i) {
				int val = 0;
				SafeArrayGetElement(sa, &i, &val);
				int n = snprintf(out_key + pos, cap - pos, "%s%d", (i > lb) ? "." : "", val);
				if (n < 0 || (size_t)n >= cap - pos) {
					pos = cap - 1;
					break;
				}
				pos += (size_t)n;
			}
			SafeArrayDestroy(sa);
			return true;
		}
		SafeArrayDestroy(sa);
	}
	return false;
}

static void gather_provider_text_rec(
	IRawElementProviderSimple *raw,
	wchar_t *out,
	size_t cap,
	size_t *io_len,
	int depth,
	int *io_budget
) {
	if (!raw || depth > 6 || *io_budget <= 0 || *io_len + 2 >= cap) return;
	(*io_budget)--;
	wchar_t buf[512];
	if (get_prov_prop_bstr(raw, UIA_NamePropertyId, buf, 512)) {
		size_t bl = wcslen(buf);
		if (bl > 0) {
			if (*io_len > 0 && *io_len + 1 < cap) {
				out[(*io_len)++] = L' ';
			}
			size_t avail = (cap - 1) - *io_len;
			size_t take = (bl < avail) ? bl : avail;
			memcpy(out + *io_len, buf, take * sizeof(wchar_t));
			*io_len += take;
			out[*io_len] = L'\0';
		}
	}
	IRawElementProviderFragment *frag = NULL;
	if (SUCCEEDED(raw->QueryInterface(IID_IRawElementProviderFragment, (void **)&frag)) && frag) {
		IRawElementProviderFragment *child = NULL;
		if (SUCCEEDED(frag->Navigate(NavigateDirection_FirstChild, &child)) && child) {
			while (child && *io_budget > 0 && *io_len + 2 < cap) {
				IRawElementProviderSimple *craw = NULL;
				if (SUCCEEDED(child->QueryInterface(IID_IRawElementProviderSimple, (void **)&craw)) && craw) {
					gather_provider_text_rec(craw, out, cap, io_len, depth + 1, io_budget);
					craw->Release();
				}
				IRawElementProviderFragment *next = NULL;
				HRESULT nhr = child->Navigate(NavigateDirection_NextSibling, &next);
				child->Release();
				child = SUCCEEDED(nhr) ? next : NULL;
			}
			if (child) child->Release();
		}
		frag->Release();
	}
}

void uia_extract_lres_live_text(int64_t provider_lres, wchar_t *out, size_t cap) {
	if (!out || cap == 0) return;
	out[0] = L'\0';
	if (!provider_lres) return;
	IRawElementProviderSimple *raw = NULL;
	if (FAILED(ObjectFromLresult((LRESULT)provider_lres, IID_IRawElementProviderSimple, 0, (void **)&raw)) || !raw) {
		return;
	}
	size_t len = 0;
	int budget = 64;
	gather_provider_text_rec(raw, out, cap, &len, 0, &budget);
	raw->Release();
}

bool uia_find_fragment_by_name(HWND hwnd, const wchar_t *name, bridge_snapshot_t *out_snap) {
	if (!hwnd || !IsWindow(hwnd) || !name || !name[0] || !out_snap) {
		return false;
	}
	IRawElementProviderSimple *root_raw = NULL;
	if (!acquire_tier2_provider(hwnd, &root_raw)) {
		return false;
	}
	IRawElementProviderFragment *queue[64];
	size_t head = 0, tail = 0;
	IRawElementProviderFragment *root_frag = NULL;
	bool found = false;
	if (SUCCEEDED(root_raw->QueryInterface(IID_IRawElementProviderFragment, (void **)&root_frag)) && root_frag) {
		queue[tail++] = root_frag;
		while (head < tail) {
			IRawElementProviderFragment *cur = queue[head++];
			IRawElementProviderSimple *cur_raw = NULL;
			if (SUCCEEDED(cur->QueryInterface(IID_IRawElementProviderSimple, (void **)&cur_raw)) && cur_raw) {
				wchar_t cur_name[BRIDGE_NAME_MAX];
				if (get_prov_prop_bstr(cur_raw, UIA_NamePropertyId, cur_name, BRIDGE_NAME_MAX) &&
					wcscmp(cur_name, name) == 0) {
					found = uia_fill_snapshot_from_provider(hwnd, cur_raw, out_snap, NULL);
					cur_raw->Release();
					break;
				}
				cur_raw->Release();
			}
			IRawElementProviderFragment *child = NULL;
			if (SUCCEEDED(cur->Navigate(NavigateDirection_FirstChild, &child)) && child) {
				if (tail < 64) queue[tail++] = child;
				else child->Release();
			}
			IRawElementProviderFragment *sib = NULL;
			if (SUCCEEDED(cur->Navigate(NavigateDirection_NextSibling, &sib)) && sib) {
				if (tail < 64) queue[tail++] = sib;
				else sib->Release();
			}
		}
		for (size_t i = 0; i < tail; ++i) {
			queue[i]->Release();
		}
	}
	root_raw->Release();
	return found;
}

static bool is_hwnd_root_provider(IRawElementProviderSimple *raw, IRawElementProviderFragment *frag) {
	if (!frag) {
		return true;
	}
	IRawElementProviderSimple *host = NULL;
	if (SUCCEEDED(raw->get_HostRawElementProvider(&host)) && host) {
		host->Release();
		return true;
	}
	IRawElementProviderFragmentRoot *froot = NULL;
	if (SUCCEEDED(frag->get_FragmentRoot(&froot)) && froot) {
		IUnknown *u_raw = NULL;
		IUnknown *u_root = NULL;
		bool same = false;
		if (SUCCEEDED(raw->QueryInterface(IID_IUnknown, (void **)&u_raw)) &&
			SUCCEEDED(froot->QueryInterface(IID_IUnknown, (void **)&u_root))) {
			same = (u_raw == u_root);
		}
		if (u_raw) u_raw->Release();
		if (u_root) u_root->Release();
		froot->Release();
		if (same) {
			return true;
		}
	}
	IRawElementProviderFragment *par = NULL;
	if (FAILED(frag->Navigate(NavigateDirection_Parent, &par)) || !par) {
		return true;
	}
	par->Release();
	return false;
}

bool uia_navigate(const bridge_cached_obj_t *obj, const char *direction, bridge_snapshot_t *out_snap) {
	if (!obj || !obj->uia_elem || !direction || !out_snap) {
		return false;
	}
	bridge_cached_obj_t obj_copy = *obj;
	IUnknown *held_unk = (IUnknown *)obj->uia_elem;
	held_unk->AddRef();
	if (obj_copy.uia_is_provider) {
		IRawElementProviderSimple *raw = (IRawElementProviderSimple *)held_unk;
		IRawElementProviderFragment *frag = NULL;
		if (FAILED(raw->QueryInterface(IID_IRawElementProviderFragment, (void **)&frag)) || !frag) {
			held_unk->Release();
			if (obj_copy.hwnd && IsWindow(obj_copy.hwnd)) {
				return win32_navigate(&obj_copy, direction, out_snap);
			}
			return false;
		}
		NavigateDirection nd = NavigateDirection_Parent;
		if (strcmp(direction, "parent") == 0 || strcmp(direction, "simpleParent") == 0) {
			nd = NavigateDirection_Parent;
		} else if (strcmp(direction, "firstChild") == 0 || strcmp(direction, "simpleFirstChild") == 0) {
			nd = NavigateDirection_FirstChild;
		} else if (strcmp(direction, "lastChild") == 0) {
			nd = NavigateDirection_LastChild;
		} else if (strcmp(direction, "next") == 0 || strcmp(direction, "simpleNext") == 0) {
			nd = NavigateDirection_NextSibling;
		} else if (strcmp(direction, "previous") == 0 || strcmp(direction, "simplePrevious") == 0) {
			nd = NavigateDirection_PreviousSibling;
		} else {
			frag->Release();
			held_unk->Release();
			return false;
		}
		bool is_root = is_hwnd_root_provider(raw, frag);
		IRawElementProviderFragment *target = NULL;
		HRESULT hr = frag->Navigate(nd, &target);
		frag->Release();
		/* raw is read again below, so held_unk is kept until the provider branch is done with it */
		bool ok = false;
		if (SUCCEEDED(hr) && target) {
			IRawElementProviderSimple *traw = NULL;
			if (SUCCEEDED(target->QueryInterface(IID_IRawElementProviderSimple, (void **)&traw)) && traw) {
				ok = uia_fill_snapshot_from_provider(obj_copy.hwnd, traw, out_snap, NULL);
				traw->Release();
			}
			target->Release();
		} else if (nd == NavigateDirection_Parent && obj_copy.hwnd && IsWindow(obj_copy.hwnd)) {
			HWND par = GetAncestor(obj_copy.hwnd, GA_PARENT);
			if (par && par != GetDesktopWindow()) {
				ok = bridge_resolve_hwnd_snapshot(par, OBJID_CLIENT, 0, out_snap);
			} else if (is_root) {
				wchar_t wtitle[BRIDGE_NAME_MAX];
				wtitle[0] = L'\0';
				GetWindowTextW(obj_copy.hwnd, wtitle, BRIDGE_NAME_MAX);
				wchar_t uname[BRIDGE_NAME_MAX];
				uname[0] = L'\0';
				if (get_prov_prop_bstr(raw, UIA_NamePropertyId, uname, BRIDGE_NAME_MAX) &&
					wtitle[0] && wcscmp(wtitle, uname) != 0) {
					ok = bridge_resolve_hwnd_snapshot(obj_copy.hwnd, OBJID_WINDOW, 0, out_snap);
				}
			}
		} else if (is_root && obj_copy.hwnd && IsWindow(obj_copy.hwnd)) {
			ok = win32_navigate(&obj_copy, direction, out_snap);
		}
		held_unk->Release();
		return ok;
	}

	if (!g_true_walker) {
		held_unk->Release();
		return false;
	}
	IUIAutomationElement *elem = (IUIAutomationElement *)held_unk;
	IUIAutomationElement *target = NULL;
	HRESULT hr = E_FAIL;
	if (strcmp(direction, "parent") == 0 || strcmp(direction, "simpleParent") == 0) {
		hr = g_true_walker->GetParentElement(elem, &target);
	} else if (strcmp(direction, "firstChild") == 0 || strcmp(direction, "simpleFirstChild") == 0) {
		hr = g_true_walker->GetFirstChildElement(elem, &target);
	} else if (strcmp(direction, "lastChild") == 0) {
		hr = g_true_walker->GetLastChildElement(elem, &target);
	} else if (strcmp(direction, "next") == 0 || strcmp(direction, "simpleNext") == 0) {
		hr = g_true_walker->GetNextSiblingElement(elem, &target);
	} else if (strcmp(direction, "previous") == 0 || strcmp(direction, "simplePrevious") == 0) {
		hr = g_true_walker->GetPreviousSiblingElement(elem, &target);
	}
	held_unk->Release();
	if (SUCCEEDED(hr) && target) {
		bool ok = uia_fill_snapshot_from_element(NULL, target, out_snap, NULL);
		target->Release();
		return ok;
	}
	if (obj_copy.hwnd && IsWindow(obj_copy.hwnd)) {
		return win32_navigate(&obj_copy, direction, out_snap);
	}
	return false;
}

bool uia_do_action(const bridge_cached_obj_t *obj, int32_t action_index, const char *action_name) {
	(void)action_index;
	(void)action_name;
	if (!obj || !obj->uia_elem) {
		return false;
	}
	bool is_provider = obj->uia_is_provider;
	IUnknown *held_unk = (IUnknown *)obj->uia_elem;
	held_unk->AddRef();
	if (!is_provider) {
		IUIAutomationElement *elem = (IUIAutomationElement *)held_unk;
		IUnknown *pat = NULL;
		if (SUCCEEDED(elem->GetCurrentPattern(UIA_InvokePatternId, &pat)) && pat) {
			IUIAutomationInvokePattern *inv = NULL;
			bool ok = SUCCEEDED(pat->QueryInterface(IID_IUIAutomationInvokePattern, (void **)&inv)) &&
				inv && SUCCEEDED(inv->Invoke());
			if (inv) inv->Release();
			pat->Release();
			if (ok) {
				held_unk->Release();
				return true;
			}
		}
		if (SUCCEEDED(elem->GetCurrentPattern(UIA_TogglePatternId, &pat)) && pat) {
			IUIAutomationTogglePattern *tp = NULL;
			bool ok = SUCCEEDED(pat->QueryInterface(IID_IUIAutomationTogglePattern, (void **)&tp)) &&
				tp && SUCCEEDED(tp->Toggle());
			if (tp) tp->Release();
			pat->Release();
			if (ok) {
				held_unk->Release();
				return true;
			}
		}
		if (SUCCEEDED(elem->GetCurrentPattern(UIA_ExpandCollapsePatternId, &pat)) && pat) {
			IUIAutomationExpandCollapsePattern *ec = NULL;
			bool ok = false;
			if (SUCCEEDED(pat->QueryInterface(IID_IUIAutomationExpandCollapsePattern, (void **)&ec)) && ec) {
				ExpandCollapseState ecs = ExpandCollapseState_Collapsed;
				if (SUCCEEDED(ec->get_CurrentExpandCollapseState(&ecs))) {
					ok = (ecs == ExpandCollapseState_Expanded)
						? SUCCEEDED(ec->Collapse())
						: SUCCEEDED(ec->Expand());
				}
				ec->Release();
			}
			pat->Release();
			if (ok) {
				held_unk->Release();
				return true;
			}
		}
		if (SUCCEEDED(elem->GetCurrentPattern(UIA_SelectionItemPatternId, &pat)) && pat) {
			IUIAutomationSelectionItemPattern *si = NULL;
			bool ok = SUCCEEDED(pat->QueryInterface(IID_IUIAutomationSelectionItemPattern, (void **)&si)) &&
				si && SUCCEEDED(si->Select());
			if (si) si->Release();
			pat->Release();
			if (ok) {
				held_unk->Release();
				return true;
			}
		}
		held_unk->Release();
		return false;
	}
	IRawElementProviderSimple *raw = (IRawElementProviderSimple *)held_unk;
	IUnknown *pat = NULL;
	if (SUCCEEDED(raw->GetPatternProvider(UIA_InvokePatternId, &pat)) && pat) {
		IInvokeProvider *inv = NULL;
		bool ok = SUCCEEDED(pat->QueryInterface(IID_IInvokeProvider, (void **)&inv)) &&
			inv && SUCCEEDED(inv->Invoke());
		if (inv) inv->Release();
		pat->Release();
		if (ok) {
			held_unk->Release();
			return true;
		}
	}
	if (SUCCEEDED(raw->GetPatternProvider(UIA_TogglePatternId, &pat)) && pat) {
		IToggleProvider *tp = NULL;
		bool ok = SUCCEEDED(pat->QueryInterface(IID_IToggleProvider, (void **)&tp)) &&
			tp && SUCCEEDED(tp->Toggle());
		if (tp) tp->Release();
		pat->Release();
		if (ok) {
			held_unk->Release();
			return true;
		}
	}
	if (SUCCEEDED(raw->GetPatternProvider(UIA_ExpandCollapsePatternId, &pat)) && pat) {
		IExpandCollapseProvider *ec = NULL;
		bool ok = false;
		if (SUCCEEDED(pat->QueryInterface(IID_IExpandCollapseProvider, (void **)&ec)) && ec) {
			ExpandCollapseState ecs = ExpandCollapseState_Collapsed;
			if (SUCCEEDED(ec->get_ExpandCollapseState(&ecs))) {
				ok = (ecs == ExpandCollapseState_Expanded)
					? SUCCEEDED(ec->Collapse())
					: SUCCEEDED(ec->Expand());
			}
			ec->Release();
		}
		pat->Release();
		if (ok) {
			held_unk->Release();
			return true;
		}
	}
	if (SUCCEEDED(raw->GetPatternProvider(UIA_SelectionItemPatternId, &pat)) && pat) {
		ISelectionItemProvider *si = NULL;
		bool ok = SUCCEEDED(pat->QueryInterface(IID_ISelectionItemProvider, (void **)&si)) &&
			si && SUCCEEDED(si->Select());
		if (si) si->Release();
		pat->Release();
		if (ok) {
			held_unk->Release();
			return true;
		}
	}
	held_unk->Release();
	return false;
}

bool uia_set_value(const bridge_cached_obj_t *obj, const wchar_t *value) {
	if (!obj || !obj->uia_elem || !value) {
		return false;
	}
	HWND hwnd = obj->hwnd;
	bool is_provider = obj->uia_is_provider;
	IUnknown *held_unk = (IUnknown *)obj->uia_elem;
	held_unk->AddRef();
	if (!is_provider) {
		IUIAutomationElement *elem = (IUIAutomationElement *)held_unk;
		IUnknown *pat = NULL;
		if (SUCCEEDED(elem->GetCurrentPattern(UIA_ValuePatternId, &pat)) && pat) {
			IUIAutomationValuePattern *vp = NULL;
			bool ok = false;
			if (SUCCEEDED(pat->QueryInterface(IID_IUIAutomationValuePattern, (void **)&vp)) && vp) {
				BSTR b = SysAllocString(value);
				if (b) {
					ok = SUCCEEDED(vp->SetValue(b));
					SysFreeString(b);
				}
				vp->Release();
			}
			pat->Release();
			if (ok) {
				held_unk->Release();
				return true;
			}
		}
		if (SUCCEEDED(elem->GetCurrentPattern(UIA_RangeValuePatternId, &pat)) && pat) {
			IUIAutomationRangeValuePattern *rv = NULL;
			bool ok = false;
			if (SUCCEEDED(pat->QueryInterface(IID_IUIAutomationRangeValuePattern, (void **)&rv)) && rv) {
				double d = wcstod(value, NULL);
				ok = SUCCEEDED(rv->SetValue(d));
				rv->Release();
			}
			pat->Release();
			if (ok) {
				held_unk->Release();
				return true;
			}
		}
		held_unk->Release();
		return false;
	}
	IRawElementProviderSimple *raw = (IRawElementProviderSimple *)held_unk;
	IUnknown *pat = NULL;
	if (SUCCEEDED(raw->GetPatternProvider(UIA_ValuePatternId, &pat)) && pat) {
		IValueProvider *vp = NULL;
		bool ok = false;
		if (SUCCEEDED(pat->QueryInterface(IID_IValueProvider, (void **)&vp)) && vp) {
			BSTR b = SysAllocString(value);
			if (b) {
				ok = SUCCEEDED(vp->SetValue(b));
				SysFreeString(b);
			}
			vp->Release();
		} else {
			HWND target_hwnd = resolve_hwnd_from_provider(hwnd, raw);
			if (target_hwnd && bridge_prepare_uia_value_op(target_hwnd)) {
				LRESULT lres = LresultFromObject(IID_IRawElementProviderSimple, 0, (LPUNKNOWN)raw);
				if (lres != 0) {
					linda_hook_uia_value_reply_t reply;
					bool maybe_consumed = false;
					bool sent_ok = bridge_send_uia_value_op(
						target_hwnd, (int64_t)lres, LINDA_UIA_VALUE_SET, value, &reply, &maybe_consumed
					);
					if (!sent_ok && !maybe_consumed) {
						uia_discard_lres((int64_t)lres);
					}
					if (sent_ok && reply.ok) {
						ok = true;
					}
				}
			}
		}
		pat->Release();
		if (ok) {
			held_unk->Release();
			return true;
		}
	}
	if (SUCCEEDED(raw->GetPatternProvider(UIA_RangeValuePatternId, &pat)) && pat) {
		IRangeValueProvider *rv = NULL;
		bool ok = false;
		if (SUCCEEDED(pat->QueryInterface(IID_IRangeValueProvider, (void **)&rv)) && rv) {
			double d = wcstod(value, NULL);
			ok = SUCCEEDED(rv->SetValue(d));
			rv->Release();
		}
		pat->Release();
		if (ok) {
			held_unk->Release();
			return true;
		}
	}
	held_unk->Release();
	return false;
}

bool uia_set_focus(const bridge_cached_obj_t *obj) {
	if (!obj || !obj->uia_elem) {
		return false;
	}
	bridge_cached_obj_t obj_copy = *obj;
	IUnknown *held_unk = (IUnknown *)obj->uia_elem;
	held_unk->AddRef();
	if (!obj_copy.uia_is_provider) {
		bool ok = SUCCEEDED(((IUIAutomationElement *)held_unk)->SetFocus());
		held_unk->Release();
		return ok;
	}
	IRawElementProviderSimple *raw = (IRawElementProviderSimple *)held_unk;
	IRawElementProviderFragment *frag = NULL;
	if (SUCCEEDED(raw->QueryInterface(IID_IRawElementProviderFragment, (void **)&frag)) && frag) {
		HRESULT hr = frag->SetFocus();
		if (SUCCEEDED(hr)) {
			frag->Release();
			held_unk->Release();
			return true;
		}
		/* Non-focusable containers (e.g. embedded role="application"): focus first focusable descendant. */
		IRawElementProviderFragment *queue[64];
		size_t head = 0, tail = 0;
		IRawElementProviderFragment *first_child = NULL;
		if (SUCCEEDED(frag->Navigate(NavigateDirection_FirstChild, &first_child)) && first_child) {
			queue[tail++] = first_child;
		}
		bool focused_child = false;
		while (head < tail && !focused_child) {
			IRawElementProviderFragment *cur = queue[head++];
			if (SUCCEEDED(cur->SetFocus())) {
				focused_child = true;
				break;
			}
			IRawElementProviderFragment *c = NULL;
			if (SUCCEEDED(cur->Navigate(NavigateDirection_FirstChild, &c)) && c) {
				if (tail < 64) queue[tail++] = c;
				else c->Release();
			}
			IRawElementProviderFragment *s = NULL;
			if (SUCCEEDED(cur->Navigate(NavigateDirection_NextSibling, &s)) && s) {
				if (tail < 64) queue[tail++] = s;
				else s->Release();
			}
		}
		for (size_t i = 0; i < tail; ++i) {
			queue[i]->Release();
		}
		frag->Release();
		if (focused_child) {
			held_unk->Release();
			return true;
		}
	}
	held_unk->Release();
	return obj_copy.hwnd ? win32_set_focus(&obj_copy) : false;
}

bool uia_hit_test_provider(HWND hwnd, int32_t x, int32_t y, bridge_snapshot_t *out_snap) {
	if (!out_snap || !hwnd || !IsWindow(hwnd) || win32_is_known_control(hwnd)) {
		return false;
	}
	IRawElementProviderSimple *raw = NULL;
	if (!acquire_tier2_provider(hwnd, &raw)) {
		return false;
	}
	IRawElementProviderFragmentRoot *root = NULL;
	if (SUCCEEDED(raw->QueryInterface(IID_IRawElementProviderFragmentRoot, (void **)&root)) && root) {
		IRawElementProviderFragment *frag = NULL;
		if (SUCCEEDED(root->ElementProviderFromPoint((double)x, (double)y, &frag)) && frag) {
			IRawElementProviderSimple *hit_raw = NULL;
			bool ok = false;
			if (SUCCEEDED(frag->QueryInterface(IID_IRawElementProviderSimple, (void **)&hit_raw)) &&
				hit_raw) {
				ok = uia_fill_snapshot_from_provider(hwnd, hit_raw, out_snap, NULL);
				hit_raw->Release();
			}
			frag->Release();
			root->Release();
			raw->Release();
			return ok;
		}
		root->Release();
	}
	raw->Release();
	return false;
}

bool uia_hit_test_element_non_stub(HWND hwnd, int32_t x, int32_t y, bridge_snapshot_t *out_snap) {
	if (!out_snap || !g_uia || (hwnd && win32_is_known_control(hwnd))) {
		return false;
	}
	POINT pt = {x, y};
	IUIAutomationElement *elem = NULL;
	if (SUCCEEDED(g_uia->ElementFromPoint(pt, &elem)) && elem) {
		UIA_HWND u_hwnd = NULL;
		HWND ehwnd = hwnd;
		if (SUCCEEDED(elem->get_CurrentNativeWindowHandle(&u_hwnd)) && u_hwnd) {
			ehwnd = (HWND)u_hwnd;
		}
		if (hwnd && ehwnd && ehwnd != hwnd) {
			elem->Release();
			return false;
		}
		if (ehwnd && win32_is_known_control(ehwnd)) {
			elem->Release();
			return false;
		}
		if (!is_non_stub_uia_element(elem)) {
			elem->Release();
			return false;
		}
		bool ok = uia_fill_snapshot_from_element(ehwnd, elem, out_snap, NULL);
		elem->Release();
		return ok;
	}
	return false;
}

bool uia_hit_test(HWND hwnd, int32_t x, int32_t y, bridge_snapshot_t *out_snap) {
	if (uia_hit_test_provider(hwnd, x, y, out_snap)) {
		return true;
	}
	return uia_hit_test_element_non_stub(hwnd, x, y, out_snap);
}

int64_t uia_marshal_cached_provider(const bridge_cached_obj_t *cached) {
	if (!cached || cached->kind != OBJ_KIND_UIA || !cached->uia_is_provider || !cached->uia_elem) {
		return 0;
	}
	return (int64_t)LresultFromObject(IID_IRawElementProviderSimple, 0, (LPUNKNOWN)cached->uia_elem);
}
