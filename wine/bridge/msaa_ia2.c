#include "bridge.h"

#include <servprov.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* Explicit IAccessible2 / IAccessibleText / IAccessibleEditableText COM definitions */
static const GUID LINDA_IID_IAccessible2 = {
	0xE89F726E, 0xC4F4, 0x4C19, {0xBB, 0x19, 0xB6, 0x47, 0xD7, 0xFA, 0x84, 0x78}
};
static const GUID LINDA_IID_IAccessibleText = {
	0x24FD2FFB, 0x3AAD, 0x4A08, {0x83, 0x35, 0xA3, 0xAD, 0x89, 0xC0, 0xFB, 0x4B}
};
static const GUID LINDA_IID_IAccessibleEditableText = {
	0xA59AAAFE, 0xD49B, 0x4D61, {0xB0, 0x13, 0x96, 0x53, 0xB9, 0x62, 0xA5, 0x3D}
};

typedef struct LindaIA2Locale {
	BSTR language;
	BSTR country;
	BSTR variant;
} LindaIA2Locale;

typedef struct LindaIA2TextSegment {
	BSTR text;
	long start;
	long end;
} LindaIA2TextSegment;

typedef struct LindaIAccessible2Vtbl {
	/* IUnknown */
	HRESULT(STDMETHODCALLTYPE *QueryInterface)(void *This, REFIID riid, void **ppvObject);
	ULONG(STDMETHODCALLTYPE *AddRef)(void *This);
	ULONG(STDMETHODCALLTYPE *Release)(void *This);
	/* IDispatch */
	HRESULT(STDMETHODCALLTYPE *GetTypeInfoCount)(void *This, UINT *pctinfo);
	HRESULT(STDMETHODCALLTYPE *GetTypeInfo)(void *This, UINT iTInfo, LCID lcid, ITypeInfo **ppTInfo);
	HRESULT(STDMETHODCALLTYPE *GetIDsOfNames)(
		void *This, REFIID riid, LPOLESTR *rgszNames, UINT cNames, LCID lcid, DISPID *rgDispId
	);
	HRESULT(STDMETHODCALLTYPE *Invoke)(
		void *This, DISPID dispIdMember, REFIID riid, LCID lcid, WORD wFlags,
		DISPPARAMS *pDispParams, VARIANT *pVarResult, EXCEPINFO *pExcepInfo, UINT *puArgErr
	);
	/* IAccessible (21 methods) */
	HRESULT(STDMETHODCALLTYPE *get_accParent)(void *This, IDispatch **ppdispParent);
	HRESULT(STDMETHODCALLTYPE *get_accChildCount)(void *This, long *pcountChildren);
	HRESULT(STDMETHODCALLTYPE *get_accChild)(void *This, VARIANT varChild, IDispatch **ppdispChild);
	HRESULT(STDMETHODCALLTYPE *get_accName)(void *This, VARIANT varChild, BSTR *pszName);
	HRESULT(STDMETHODCALLTYPE *get_accValue)(void *This, VARIANT varChild, BSTR *pszValue);
	HRESULT(STDMETHODCALLTYPE *get_accDescription)(void *This, VARIANT varChild, BSTR *pszDescription);
	HRESULT(STDMETHODCALLTYPE *get_accRole)(void *This, VARIANT varChild, VARIANT *pvarRole);
	HRESULT(STDMETHODCALLTYPE *get_accState)(void *This, VARIANT varChild, VARIANT *pvarState);
	HRESULT(STDMETHODCALLTYPE *get_accHelp)(void *This, VARIANT varChild, BSTR *pszHelp);
	HRESULT(STDMETHODCALLTYPE *get_accHelpTopic)(
		void *This, BSTR *pszHelpFile, VARIANT varChild, long *pidTopic
	);
	HRESULT(STDMETHODCALLTYPE *get_accKeyboardShortcut)(void *This, VARIANT varChild, BSTR *pszKeyboardShortcut);
	HRESULT(STDMETHODCALLTYPE *get_accFocus)(void *This, VARIANT *pvarChild);
	HRESULT(STDMETHODCALLTYPE *get_accSelection)(void *This, VARIANT *pvarChildren);
	HRESULT(STDMETHODCALLTYPE *get_accDefaultAction)(void *This, VARIANT varChild, BSTR *pszDefaultAction);
	HRESULT(STDMETHODCALLTYPE *accSelect)(void *This, long flagsSelect, VARIANT varChild);
	HRESULT(STDMETHODCALLTYPE *accLocation)(
		void *This, long *pxLeft, long *pyTop, long *pcxWidth, long *pcyHeight, VARIANT varChild
	);
	HRESULT(STDMETHODCALLTYPE *accNavigate)(void *This, long navDir, VARIANT varStart, VARIANT *pvarEndUpAt);
	HRESULT(STDMETHODCALLTYPE *accHitTest)(void *This, long xLeft, long yTop, VARIANT *pvarChild);
	HRESULT(STDMETHODCALLTYPE *accDoDefaultAction)(void *This, VARIANT varChild);
	HRESULT(STDMETHODCALLTYPE *put_accName)(void *This, VARIANT varChild, BSTR szName);
	HRESULT(STDMETHODCALLTYPE *put_accValue)(void *This, VARIANT varChild, BSTR szValue);
	/* IAccessible2 */
	HRESULT(STDMETHODCALLTYPE *get_nRelations)(void *This, long *nRelations);
	HRESULT(STDMETHODCALLTYPE *get_relation)(void *This, long relationIndex, void **relation);
	HRESULT(STDMETHODCALLTYPE *get_relations)(void *This, long maxRelations, void **relations, long *nRelations);
	HRESULT(STDMETHODCALLTYPE *role)(void *This, long *role);
	HRESULT(STDMETHODCALLTYPE *scrollTo)(void *This, long scrollType);
	HRESULT(STDMETHODCALLTYPE *scrollToPoint)(void *This, long coordinateType, long x, long y);
	HRESULT(STDMETHODCALLTYPE *get_groupPosition)(
		void *This, long *groupLevel, long *similarItemsInGroup, long *positionInGroup
	);
	HRESULT(STDMETHODCALLTYPE *get_states)(void *This, long *states);
	HRESULT(STDMETHODCALLTYPE *get_extendedRole)(void *This, BSTR *extendedRole);
	HRESULT(STDMETHODCALLTYPE *get_localizedExtendedRole)(void *This, BSTR *localizedExtendedRole);
	HRESULT(STDMETHODCALLTYPE *get_nExtendedStates)(void *This, long *nExtendedStates);
	HRESULT(STDMETHODCALLTYPE *get_extendedStates)(
		void *This, long maxExtendedStates, BSTR **extendedStates, long *nExtendedStates
	);
	HRESULT(STDMETHODCALLTYPE *get_localizedExtendedStates)(
		void *This, long maxLocalizedExtendedStates, BSTR **localizedExtendedStates, long *nLocalizedExtendedStates
	);
	HRESULT(STDMETHODCALLTYPE *get_uniqueID)(void *This, long *uniqueID);
	HRESULT(STDMETHODCALLTYPE *get_windowHandle)(void *This, HWND *windowHandle);
	HRESULT(STDMETHODCALLTYPE *get_indexInParent)(void *This, long *indexInParent);
	HRESULT(STDMETHODCALLTYPE *get_locale)(void *This, LindaIA2Locale *locale);
	HRESULT(STDMETHODCALLTYPE *get_attributes)(void *This, BSTR *attributes);
} LindaIAccessible2Vtbl;

typedef struct {
	const LindaIAccessible2Vtbl *lpVtbl;
} LindaIAccessible2;

#ifndef NAVDIR_FIRSTCHILD
#define NAVDIR_FIRSTCHILD 7
#endif
#ifndef NAVDIR_LASTCHILD
#define NAVDIR_LASTCHILD 8
#endif
#ifndef NAVDIR_NEXT
#define NAVDIR_NEXT 5
#endif
#ifndef NAVDIR_PREVIOUS
#define NAVDIR_PREVIOUS 6
#endif

#ifndef ROLE_SYSTEM_SPLITBUTTON
#define ROLE_SYSTEM_SPLITBUTTON 62
#endif
#ifndef ROLE_SYSTEM_IPADDRESS
#define ROLE_SYSTEM_IPADDRESS 63
#endif
#ifndef ROLE_SYSTEM_OUTLINEBUTTON
#define ROLE_SYSTEM_OUTLINEBUTTON 64
#endif

static const char *map_msaa_role(long role) {
	switch (role) {
	case ROLE_SYSTEM_TITLEBAR: return "TITLEBAR";
	case ROLE_SYSTEM_MENUBAR: return "MENUBAR";
	case ROLE_SYSTEM_SCROLLBAR: return "SCROLLBAR";
	case ROLE_SYSTEM_GRIP: return "GRIP";
	case ROLE_SYSTEM_SOUND: return "SOUND";
	case ROLE_SYSTEM_CURSOR: return "CURSOR";
	case ROLE_SYSTEM_CARET: return "CARET";
	case ROLE_SYSTEM_ALERT: return "ALERT";
	case ROLE_SYSTEM_WINDOW: return "WINDOW";
	case ROLE_SYSTEM_CLIENT: return "PANE";
	case ROLE_SYSTEM_MENUPOPUP: return "POPUPMENU";
	case ROLE_SYSTEM_MENUITEM: return "MENUITEM";
	case ROLE_SYSTEM_TOOLTIP: return "TOOLTIP";
	case ROLE_SYSTEM_APPLICATION: return "APPLICATION";
	case ROLE_SYSTEM_DOCUMENT: return "DOCUMENT";
	case ROLE_SYSTEM_PANE: return "PANE";
	case ROLE_SYSTEM_CHART: return "CHART";
	case ROLE_SYSTEM_DIALOG: return "DIALOG";
	case ROLE_SYSTEM_BORDER: return "BORDER";
	case ROLE_SYSTEM_GROUPING: return "GROUPING";
	case ROLE_SYSTEM_SEPARATOR: return "SEPARATOR";
	case ROLE_SYSTEM_TOOLBAR: return "TOOLBAR";
	case ROLE_SYSTEM_STATUSBAR: return "STATUSBAR";
	case ROLE_SYSTEM_TABLE: return "TABLE";
	case ROLE_SYSTEM_COLUMNHEADER: return "TABLECOLUMNHEADER";
	case ROLE_SYSTEM_ROWHEADER: return "TABLEROWHEADER";
	case ROLE_SYSTEM_COLUMN: return "TABLECOLUMN";
	case ROLE_SYSTEM_ROW: return "TABLEROW";
	case ROLE_SYSTEM_CELL: return "TABLECELL";
	case ROLE_SYSTEM_LINK: return "LINK";
	case ROLE_SYSTEM_HELPBALLOON: return "HELPBALLOON";
	case ROLE_SYSTEM_CHARACTER: return "CHARACTER";
	case ROLE_SYSTEM_LIST: return "LIST";
	case ROLE_SYSTEM_LISTITEM: return "LISTITEM";
	case ROLE_SYSTEM_OUTLINE: return "TREEVIEW";
	case ROLE_SYSTEM_OUTLINEITEM: return "TREEVIEWITEM";
	case ROLE_SYSTEM_PAGETAB: return "TAB";
	case ROLE_SYSTEM_PROPERTYPAGE: return "PROPERTYPAGE";
	case ROLE_SYSTEM_INDICATOR: return "INDICATOR";
	case ROLE_SYSTEM_GRAPHIC: return "GRAPHIC";
	case ROLE_SYSTEM_STATICTEXT: return "STATICTEXT";
	case ROLE_SYSTEM_TEXT: return "EDITABLETEXT";
	case ROLE_SYSTEM_PUSHBUTTON: return "BUTTON";
	case ROLE_SYSTEM_CHECKBUTTON: return "CHECKBOX";
	case ROLE_SYSTEM_RADIOBUTTON: return "RADIOBUTTON";
	case ROLE_SYSTEM_COMBOBOX: return "COMBOBOX";
	case ROLE_SYSTEM_DROPLIST: return "DROPLIST";
	case ROLE_SYSTEM_PROGRESSBAR: return "PROGRESSBAR";
	case ROLE_SYSTEM_DIAL: return "DIAL";
	case ROLE_SYSTEM_HOTKEYFIELD: return "HOTKEYFIELD";
	case ROLE_SYSTEM_SLIDER: return "SLIDER";
	case ROLE_SYSTEM_SPINBUTTON: return "SPINBUTTON";
	case ROLE_SYSTEM_DIAGRAM: return "DIAGRAM";
	case ROLE_SYSTEM_ANIMATION: return "ANIMATION";
	case ROLE_SYSTEM_EQUATION: return "MATH";
	case ROLE_SYSTEM_BUTTONDROPDOWN: return "DROPDOWNBUTTON";
	case ROLE_SYSTEM_BUTTONMENU: return "MENUBUTTON";
	case ROLE_SYSTEM_BUTTONDROPDOWNGRID: return "DROPDOWNBUTTONGRID";
	case ROLE_SYSTEM_WHITESPACE: return "WHITESPACE";
	case ROLE_SYSTEM_PAGETABLIST: return "TABCONTROL";
	case ROLE_SYSTEM_CLOCK: return "CLOCK";
	case ROLE_SYSTEM_SPLITBUTTON: return "SPLITBUTTON";
	case ROLE_SYSTEM_IPADDRESS: return "IPADDRESS";
	case ROLE_SYSTEM_OUTLINEBUTTON: return "TREEVIEWBUTTON";
	default: break;
	}
	/* Common IA2 roles */
	switch (role) {
	case 0x401: return "CANVAS";
	case 0x402: return "CAPTION";
	case 0x403: return "CHECKMENUITEM";
	case 0x404: return "COLORCHOOSER";
	case 0x405: return "DATEEDITOR";
	case 0x406: return "ICON";
	case 0x407: return "DIRECTORYPANE";
	case 0x408: return "EDITBAR";
	case 0x409: return "EMBEDDEDOBJECT";
	case 0x40A: return "ENDNOTE";
	case 0x40B: return "FILECHOOSER";
	case 0x40C: return "FONTCHOOSER";
	case 0x40D: return "FOOTER";
	case 0x40E: return "FOOTNOTE";
	case 0x40F: return "FORM";
	case 0x410: return "FRAME";
	case 0x411: return "GLASSPANE";
	case 0x412: return "HEADER";
	case 0x413: return "HEADING";
	case 0x414: return "IMAGEMAP";
	case 0x415: return "INPUTWINDOW";
	case 0x416: return "LABEL";
	case 0x417: return "LAYEREDPANE";
	case 0x418: return "NOTE";
	case 0x419: return "OPTIONPANE";
	case 0x41A: return "PAGE";
	case 0x41B: return "PARAGRAPH";
	case 0x41C: return "RADIOMENUITEM";
	case 0x41D: return "REDUNDANTOBJECT";
	case 0x41E: return "ROOTPANE";
	case 0x41F: return "RULER";
	case 0x420: return "SCROLLPANE";
	case 0x421: return "SECTION";
	case 0x422: return "SHAPE";
	case 0x423: return "SPLITPANE";
	case 0x424: return "TEAROFFMENU";
	case 0x425: return "TERMINAL";
	case 0x426: return "TEXTFRAME";
	case 0x427: return "TOGGLEBUTTON";
	case 0x428: return "VIEWPORT";
	case 0x429: return "LANDMARK";
	default: return "UNKNOWN";
	}
}

static void map_msaa_states(long st, bridge_snapshot_t *snap) {
	if (st & STATE_SYSTEM_UNAVAILABLE) bridge_snapshot_add_state(snap, "UNAVAILABLE");
	if (st & STATE_SYSTEM_SELECTED) bridge_snapshot_add_state(snap, "SELECTED");
	if (st & STATE_SYSTEM_FOCUSED) bridge_snapshot_add_state(snap, "FOCUSED");
	if (st & STATE_SYSTEM_PRESSED) bridge_snapshot_add_state(snap, "PRESSED");
	if (st & STATE_SYSTEM_CHECKED) bridge_snapshot_add_state(snap, "CHECKED");
	if (st & STATE_SYSTEM_MIXED) bridge_snapshot_add_state(snap, "HALFCHECKED");
	if (st & STATE_SYSTEM_READONLY) bridge_snapshot_add_state(snap, "READONLY");
	if (st & STATE_SYSTEM_EXPANDED) bridge_snapshot_add_state(snap, "EXPANDED");
	if (st & STATE_SYSTEM_COLLAPSED) bridge_snapshot_add_state(snap, "COLLAPSED");
	if (st & STATE_SYSTEM_BUSY) bridge_snapshot_add_state(snap, "BUSY");
	if (st & STATE_SYSTEM_INVISIBLE) bridge_snapshot_add_state(snap, "INVISIBLE");
	if (st & STATE_SYSTEM_SELECTABLE) bridge_snapshot_add_state(snap, "SELECTABLE");
	if (st & STATE_SYSTEM_FOCUSABLE) bridge_snapshot_add_state(snap, "FOCUSABLE");
	if (st & STATE_SYSTEM_MULTISELECTABLE) bridge_snapshot_add_state(snap, "MULTISELECTABLE");
	if (st & STATE_SYSTEM_OFFSCREEN) bridge_snapshot_add_state(snap, "OFFSCREEN");
	if (st & STATE_SYSTEM_PROTECTED) {
		bridge_snapshot_add_state(snap, "PROTECTED");
		snap->is_password = true;
	}
	if (st & STATE_SYSTEM_HASPOPUP) bridge_snapshot_add_state(snap, "HASPOPUP");
	if (st & STATE_SYSTEM_LINKED) bridge_snapshot_add_state(snap, "LINKED");
	if (st & STATE_SYSTEM_TRAVERSED) bridge_snapshot_add_state(snap, "VISITED");
}

static void query_ia2_service(IServiceProvider *psp, const IID *riid, void **out) {
	IUnknown *raw = NULL;
	if (!psp || !riid || !out || *out) {
		return;
	}
	if (SUCCEEDED(psp->lpVtbl->QueryService(psp, &LINDA_IID_IAccessible2, riid, (void **)&raw)) && raw) {
		if (FAILED(raw->lpVtbl->QueryInterface(raw, riid, out))) {
			*out = NULL;
		}
		raw->lpVtbl->Release(raw);
	}
}

static void query_ia2_services(
	IAccessible *pacc,
	void **out_ia2,
	void **out_ia2_text,
	void **out_ia2_edit
) {
	*out_ia2 = NULL;
	*out_ia2_text = NULL;
	*out_ia2_edit = NULL;
	if (!pacc) {
		return;
	}
	IServiceProvider *psp = NULL;
	HRESULT hr = pacc->lpVtbl->QueryInterface(pacc, &IID_IServiceProvider, (void **)&psp);
	if (FAILED(hr) || !psp) {
		return;
	}
	query_ia2_service(psp, &LINDA_IID_IAccessible2, out_ia2);
	query_ia2_service(psp, &LINDA_IID_IAccessibleText, out_ia2_text);
	query_ia2_service(psp, &LINDA_IID_IAccessibleEditableText, out_ia2_edit);
	psp->lpVtbl->Release(psp);
}

static bool acquire_msaa_for_hwnd(HWND hwnd, LONG obj_id, LONG child_id, IAccessible **out_pacc, VARIANT *out_var) {
	VariantInit(out_var);
	*out_pacc = NULL;
	if (AccessibleObjectFromEvent(hwnd, (DWORD)obj_id, (DWORD)child_id, out_pacc, out_var) == S_OK && *out_pacc) {
		return true;
	}
	VariantClear(out_var);
	if (AccessibleObjectFromWindow(hwnd, (DWORD)obj_id, &IID_IAccessible, (void **)out_pacc) == S_OK && *out_pacc) {
		out_var->vt = VT_I4;
		out_var->lVal = child_id;
		return true;
	}
	DWORD_PTR lres = 0;
	if (SendMessageTimeoutW(hwnd, WM_GETOBJECT, 0, (LPARAM)obj_id, SMTO_ABORTIFHUNG, 300, &lres) && lres) {
		if (ObjectFromLresult((LRESULT)lres, &IID_IAccessible, 0, (void **)out_pacc) == S_OK && *out_pacc) {
			out_var->vt = VT_I4;
			out_var->lVal = child_id;
			return true;
		}
	}
	return false;
}

static bool fill_snapshot_from_cached(
	HWND hwnd,
	LONG child_id,
	IAccessible *pacc,
	void *pia2,
	void *pia2_text,
	bridge_cached_obj_t *cached,
	bridge_snapshot_t *snap
) {
	if (!cached) {
		return false;
	}
	bridge_snapshot_init(snap, hwnd, cached->id);
	/* Read now: the calls below pump messages, whose handlers may free the entry */
	bool by_identity = msaa_is_identity_id(cached->id);
	snprintf(snap->api, sizeof(snap->api), "%s", pia2 ? "ia2" : "msaa");

	VARIANT vchild;
	VariantInit(&vchild);
	vchild.vt = VT_I4;
	vchild.lVal = child_id;

	long msaa_role = ROLE_SYSTEM_CLIENT;
	VARIANT vrole;
	VariantInit(&vrole);
	if (pacc->lpVtbl->get_accRole(pacc, vchild, &vrole) == S_OK) {
		if (vrole.vt == VT_I4) {
			msaa_role = vrole.lVal;
		}
	}
	VariantClear(&vrole);

	if (pia2) {
		LindaIAccessible2 *ia2 = (LindaIAccessible2 *)pia2;
		long ia2_role = 0;
		if (ia2->lpVtbl->role(ia2, &ia2_role) == S_OK && ia2_role != 0) {
			msaa_role = ia2_role;
		}
		long ia2_states = 0;
		if (ia2->lpVtbl->get_states(ia2, &ia2_states) == S_OK) {
			if (ia2_states & 0x00000040L) bridge_snapshot_add_state(snap, "EDITABLE");
			if (ia2_states & 0x00000800L) bridge_snapshot_add_state(snap, "MULTILINE");
			if (ia2_states & 0x00000002L) bridge_snapshot_add_state(snap, "ACTIVE");
		}
		long grp_lvl = 0, grp_sim = 0, grp_pos = 0;
		if (ia2->lpVtbl->get_groupPosition(ia2, &grp_lvl, &grp_sim, &grp_pos) == S_OK) {
			if (grp_lvl > 0) {
				snap->has_level = true;
				snap->level = (int32_t)grp_lvl;
			}
			if (grp_pos > 0) {
				snap->has_index_in_group = true;
				snap->index_in_group = (int32_t)grp_pos;
			}
			if (grp_sim > 0) {
				snap->has_similar_items = true;
				snap->similar_items_in_group = (int32_t)grp_sim;
			}
		}
		BSTR batt = NULL;
		if (ia2->lpVtbl->get_attributes(ia2, &batt) == S_OK && batt) {
			if (wcsstr(batt, L"live:assertive") || wcsstr(batt, L"container-live:assertive")) {
				snprintf(snap->live_politeness, sizeof(snap->live_politeness), "%s", "assertive");
			} else if (wcsstr(batt, L"live:polite") || wcsstr(batt, L"container-live:polite")) {
				snprintf(snap->live_politeness, sizeof(snap->live_politeness), "%s", "polite");
			} else if (wcsstr(batt, L"live:off")) {
				snprintf(snap->live_politeness, sizeof(snap->live_politeness), "%s", "off");
			}
			SysFreeString(batt);
		}
	}
	snprintf(snap->role, sizeof(snap->role), "%s", map_msaa_role(msaa_role));
	if (!snap->live_politeness[0] && strcmp(snap->role, "ALERT") == 0) {
		snprintf(snap->live_politeness, sizeof(snap->live_politeness), "%s", "assertive");
	}

	VARIANT vstate;
	VariantInit(&vstate);
	if (pacc->lpVtbl->get_accState(pacc, vchild, &vstate) == S_OK && vstate.vt == VT_I4) {
		map_msaa_states(vstate.lVal, snap);
	}
	VariantClear(&vstate);

	if (bridge_is_hwnd_password(hwnd)) {
		snap->is_password = true;
		bridge_snapshot_add_state(snap, "PROTECTED");
	}

	BSTR bstr = NULL;
	if (pacc->lpVtbl->get_accName(pacc, vchild, &bstr) == S_OK && bstr) {
		wcsncpy(snap->name, bstr, BRIDGE_NAME_MAX - 1);
		snap->name[BRIDGE_NAME_MAX - 1] = L'\0';
		if (snap->is_password) {
			bridge_mask_wstr(snap->name);
		}
		snap->has_name = true;
		SysFreeString(bstr);
		bstr = NULL;
	}
	if (!snap->is_password) {
		if (pacc->lpVtbl->get_accValue(pacc, vchild, &bstr) == S_OK && bstr) {
			wcsncpy(snap->value, bstr, BRIDGE_VALUE_MAX - 1);
			snap->value[BRIDGE_VALUE_MAX - 1] = L'\0';
			snap->has_value = true;
			SysFreeString(bstr);
			bstr = NULL;
		}
	}
	if (pacc->lpVtbl->get_accDescription(pacc, vchild, &bstr) == S_OK && bstr) {
		wcsncpy(snap->description, bstr, BRIDGE_DESC_MAX - 1);
		snap->description[BRIDGE_DESC_MAX - 1] = L'\0';
		snap->has_description = true;
		SysFreeString(bstr);
		bstr = NULL;
	}
	if (pacc->lpVtbl->get_accKeyboardShortcut(pacc, vchild, &bstr) == S_OK && bstr) {
		wcsncpy(snap->shortcut, bstr, BRIDGE_SHORTCUT_MAX - 1);
		snap->shortcut[BRIDGE_SHORTCUT_MAX - 1] = L'\0';
		snap->has_shortcut = true;
		SysFreeString(bstr);
		bstr = NULL;
	}
	if (pacc->lpVtbl->get_accDefaultAction(pacc, vchild, &bstr) == S_OK && bstr) {
		char *utf = NULL;
		if (linda_utf16_to_utf8(bstr, &utf, NULL) && utf && utf[0]) {
			/* Keep literal static name if possible, else "defaultAction" */
			if (_stricmp(utf, "press") == 0) bridge_snapshot_add_action(snap, "press");
			else if (_stricmp(utf, "click") == 0) bridge_snapshot_add_action(snap, "click");
			else if (_stricmp(utf, "toggle") == 0) bridge_snapshot_add_action(snap, "toggle");
			else if (_stricmp(utf, "activate") == 0) bridge_snapshot_add_action(snap, "activate");
			else if (_stricmp(utf, "expand") == 0) bridge_snapshot_add_action(snap, "expand");
			else if (_stricmp(utf, "collapse") == 0) bridge_snapshot_add_action(snap, "collapse");
			else if (_stricmp(utf, "select") == 0) bridge_snapshot_add_action(snap, "select");
			else if (_stricmp(utf, "check") == 0) bridge_snapshot_add_action(snap, "check");
			else if (_stricmp(utf, "uncheck") == 0) bridge_snapshot_add_action(snap, "uncheck");
			else bridge_snapshot_add_action(snap, "defaultAction");
		}
		free(utf);
		SysFreeString(bstr);
		bstr = NULL;
	}
	long lx = 0, ly = 0, lw = 0, lh = 0;
	if (pacc->lpVtbl->accLocation(pacc, &lx, &ly, &lw, &lh, vchild) == S_OK && (lw > 0 || lh > 0)) {
		snap->has_location = true;
		snap->left = (int32_t)lx;
		snap->top = (int32_t)ly;
		snap->width = (int32_t)lw;
		snap->height = (int32_t)lh;
	}

	if (pia2_text && text_ia2_query_has_text(pia2_text)) {
		snap->has_text = true;
	} else if (strcmp(snap->role, "EDITABLETEXT") == 0) {
		snap->has_text = true;
	}

	HWND parent_hwnd = hwnd ? GetAncestor(hwnd, GA_PARENT) : NULL;
	if (by_identity && hwnd) {
		/* One of the objects inside hwnd rather than hwnd's own: its parent is found by navigation */
		char hhex[20];
		bridge_fmt_hex64(hhex, sizeof(hhex), (uint64_t)(uintptr_t)hwnd);
		snprintf(snap->parent_id, sizeof(snap->parent_id), "w:%s:-4:0", hhex);
	} else if (child_id == 0 && (!parent_hwnd || parent_hwnd == GetDesktopWindow())) {
		snap->is_top_level = true;
		snap->parent_id[0] = '\0';
	} else if (child_id != 0 && hwnd) {
		char hhex[20];
		bridge_fmt_hex64(hhex, sizeof(hhex), (uint64_t)(uintptr_t)hwnd);
		snprintf(snap->parent_id, sizeof(snap->parent_id), "w:%s:-4:0", hhex);
	} else if (parent_hwnd && parent_hwnd != GetDesktopWindow()) {
		char hhex[20];
		bridge_fmt_hex64(hhex, sizeof(hhex), (uint64_t)(uintptr_t)parent_hwnd);
		snprintf(snap->parent_id, sizeof(snap->parent_id), "w:%s:-4:0", hhex);
	}
	return true;
}

static bool fill_snapshot_from_iacc(
	HWND hwnd,
	LONG obj_id,
	LONG child_id,
	IAccessible *pacc,
	void *pia2,
	void *pia2_text,
	void *pia2_edit,
	bridge_snapshot_t *snap,
	bridge_cached_obj_t **out_cached
) {
	/* pia2_edit goes into the entry here: after the snapshot's cross-process calls the entry may be gone */
	bridge_cached_obj_t *cached = obj_cache_upsert_msaa(
		hwnd, obj_id, child_id, pacc, pia2, pia2_text, pia2_edit
	);
	if (!cached) {
		return false;
	}
	if (out_cached) {
		*out_cached = cached;
	}
	return fill_snapshot_from_cached(hwnd, child_id, pacc, pia2, pia2_text, cached, snap);
}

/* Every object in a browser-like window is a full IAccessible of its own in one HWND, so such objects are
 * cached by their identity (with the child id, for a simple element of one) under an "a2:" id, and not by
 * the window's "w:" id, which belongs to its root. */
bool msaa_is_identity_id(const char *id) {
	return id && strncmp(id, "a2:", 3) == 0;
}

static bool snapshot_by_identity(HWND hwnd, LONG child_id, IAccessible *pacc, bridge_snapshot_t *snap) {
	void *pia2 = NULL;
	void *pia2_text = NULL;
	void *pia2_edit = NULL;
	if (child_id == CHILDID_SELF) {
		query_ia2_services(pacc, &pia2, &pia2_text, &pia2_edit);
	}
	bridge_cached_obj_t *cached = obj_cache_upsert_msaa_lres(hwnd, child_id, pacc, pia2, pia2_text, pia2_edit);
	bool ok = cached && fill_snapshot_from_cached(hwnd, child_id, pacc, pia2, pia2_text, cached, snap);
	if (pia2) ((IUnknown *)pia2)->lpVtbl->Release((IUnknown *)pia2);
	if (pia2_text) ((IUnknown *)pia2_text)->lpVtbl->Release((IUnknown *)pia2_text);
	if (pia2_edit) ((IUnknown *)pia2_edit)->lpVtbl->Release((IUnknown *)pia2_edit);
	return ok;
}

bool msaa_query_cached_snapshot(const bridge_cached_obj_t *cached, bridge_snapshot_t *out_snap) {
	if (!cached || !cached->pacc || !out_snap) {
		return false;
	}
	bridge_cached_obj_t held;
	obj_cache_hold(&held, cached);
	VARIANT vc;
	VARIANT vrole;
	VariantInit(&vc);
	VariantInit(&vrole);
	vc.vt = VT_I4;
	vc.lVal = held.child_id;
	/* An object that has gone answers nothing, and is not described with defaults */
	bool ok = SUCCEEDED(held.pacc->lpVtbl->get_accRole(held.pacc, vc, &vrole)) &&
		fill_snapshot_from_cached(held.hwnd, held.child_id, held.pacc, held.pia2, held.pia2_text, &held, out_snap);
	VariantClear(&vrole);
	obj_cache_drop(&held);
	return ok;
}

bool msaa_query_snapshot(
	HWND hwnd,
	LONG obj_id,
	LONG child_id,
	bridge_snapshot_t *out_snap,
	bridge_cached_obj_t **out_cached
) {
	if (!hwnd || !IsWindow(hwnd) || !out_snap) {
		return false;
	}
	IAccessible *pacc = NULL;
	VARIANT vchild;
	if (!acquire_msaa_for_hwnd(hwnd, obj_id, child_id, &pacc, &vchild)) {
		return false;
	}
	LONG resolved_cid = (vchild.vt == VT_I4) ? vchild.lVal : child_id;
	/* AccessibleObjectFromEvent gave the child as an object of its own rather than its window's root */
	bool full_child = (child_id != CHILDID_SELF && resolved_cid == CHILDID_SELF);
	VariantClear(&vchild);

	void *pia2 = NULL;
	void *pia2_text = NULL;
	void *pia2_edit = NULL;
	query_ia2_services(pacc, &pia2, &pia2_text, &pia2_edit);

	/* If Wine oleacc returned generic ROLE_SYSTEM_CLIENT and no IA2, prefer Win32 enrichment if known */
	bool use_win32 = false;
	if (!pia2 && win32_is_known_control(hwnd)) {
		VARIANT vrole;
		VARIANT vc;
		VariantInit(&vrole);
		VariantInit(&vc);
		vc.vt = VT_I4;
		vc.lVal = resolved_cid;
		if (pacc->lpVtbl->get_accRole(pacc, vc, &vrole) == S_OK && vrole.vt == VT_I4) {
			if (vrole.lVal == ROLE_SYSTEM_CLIENT || vrole.lVal == ROLE_SYSTEM_TEXT) {
				use_win32 = true;
			}
		} else {
			use_win32 = true;
		}
		VariantClear(&vrole);
	}

	bool ok = false;
	if (use_win32) {
		ok = win32_enrich_snapshot(hwnd, obj_id, resolved_cid, 0, out_snap);
	} else if (full_child) {
		ok = snapshot_by_identity(hwnd, CHILDID_SELF, pacc, out_snap);
		if (out_cached) {
			*out_cached = NULL;
		}
	} else {
		bridge_cached_obj_t *cached = NULL;
		ok = fill_snapshot_from_iacc(
			hwnd, obj_id, resolved_cid, pacc, pia2, pia2_text, pia2_edit, out_snap, &cached
		);
		if (out_cached) {
			*out_cached = cached;
		}
	}

	if (pia2) ((IUnknown *)pia2)->lpVtbl->Release((IUnknown *)pia2);
	if (pia2_text) ((IUnknown *)pia2_text)->lpVtbl->Release((IUnknown *)pia2_text);
	if (pia2_edit) ((IUnknown *)pia2_edit)->lpVtbl->Release((IUnknown *)pia2_edit);
	pacc->lpVtbl->Release(pacc);
	return ok;
}

bool msaa_navigate(const bridge_cached_obj_t *obj, const char *direction, bridge_snapshot_t *out_snap) {
	if (!obj || !direction || !out_snap) {
		return false;
	}
	bridge_cached_obj_t obj_copy = *obj;
	if (!obj_copy.pacc) {
		return win32_navigate(&obj_copy, direction, out_snap);
	}
	IAccessible *pacc = obj_copy.pacc;
	pacc->lpVtbl->AddRef(pacc);
	VARIANT vstart;
	VariantInit(&vstart);
	vstart.vt = VT_I4;
	vstart.lVal = obj_copy.child_id;

	/* A simple element's siblings and parent belong to the object it is an element of, which is the
	 * window's root only for an object cached by the window's own id */
	bool by_identity = msaa_is_identity_id(obj_copy.id);
	if (strcmp(direction, "parent") == 0 || strcmp(direction, "simpleParent") == 0) {
		if (obj_copy.child_id != CHILDID_SELF) {
			bool ok = by_identity
				? snapshot_by_identity(obj_copy.hwnd, CHILDID_SELF, pacc, out_snap)
				: msaa_query_snapshot(obj_copy.hwnd, obj_copy.obj_id, 0, out_snap, NULL);
			pacc->lpVtbl->Release(pacc);
			return ok;
		}
		IDispatch *pdisp = NULL;
		if (pacc->lpVtbl->get_accParent(pacc, &pdisp) == S_OK && pdisp) {
			IAccessible *par_acc = NULL;
			if (pdisp->lpVtbl->QueryInterface(pdisp, &IID_IAccessible, (void **)&par_acc) == S_OK && par_acc) {
				HWND par_hwnd = NULL;
				WindowFromAccessibleObject(par_acc, &par_hwnd);
				if (!par_hwnd) {
					par_hwnd = obj_copy.hwnd;
				}
				if (par_hwnd && par_hwnd != GetDesktopWindow()) {
					bool ok = snapshot_by_identity(par_hwnd, CHILDID_SELF, par_acc, out_snap);
					par_acc->lpVtbl->Release(par_acc);
					pdisp->lpVtbl->Release(pdisp);
					pacc->lpVtbl->Release(pacc);
					return ok;
				}
				par_acc->lpVtbl->Release(par_acc);
			}
			pdisp->lpVtbl->Release(pdisp);
		}
		pacc->lpVtbl->Release(pacc);
		return win32_navigate(&obj_copy, direction, out_snap);
	}

	long nav_dir = 0;
	if (strcmp(direction, "firstChild") == 0 || strcmp(direction, "simpleFirstChild") == 0) {
		nav_dir = NAVDIR_FIRSTCHILD;
	} else if (strcmp(direction, "lastChild") == 0) {
		nav_dir = NAVDIR_LASTCHILD;
	} else if (strcmp(direction, "next") == 0 || strcmp(direction, "simpleNext") == 0) {
		nav_dir = NAVDIR_NEXT;
	} else if (strcmp(direction, "previous") == 0 || strcmp(direction, "simplePrevious") == 0) {
		nav_dir = NAVDIR_PREVIOUS;
	} else {
		pacc->lpVtbl->Release(pacc);
		return false;
	}

	VARIANT vres;
	VariantInit(&vres);
	if (pacc->lpVtbl->accNavigate(pacc, nav_dir, vstart, &vres) == S_OK) {
		if (vres.vt == VT_I4 && vres.lVal > 0 && obj_copy.hwnd) {
			LONG cid = vres.lVal;
			VariantClear(&vres);
			bool ok = by_identity
				? snapshot_by_identity(obj_copy.hwnd, cid, pacc, out_snap)
				: msaa_query_snapshot(obj_copy.hwnd, obj_copy.obj_id, cid, out_snap, NULL);
			pacc->lpVtbl->Release(pacc);
			return ok;
		}
		if ((vres.vt == VT_DISPATCH || vres.vt == VT_UNKNOWN) && vres.punkVal) {
			IAccessible *target_acc = NULL;
			if (vres.punkVal->lpVtbl->QueryInterface(vres.punkVal, &IID_IAccessible, (void **)&target_acc) == S_OK &&
				target_acc) {
				HWND thwnd = NULL;
				WindowFromAccessibleObject(target_acc, &thwnd);
				if (!thwnd) {
					thwnd = obj_copy.hwnd;
				}
				bool ok = snapshot_by_identity(thwnd, CHILDID_SELF, target_acc, out_snap);
				target_acc->lpVtbl->Release(target_acc);
				VariantClear(&vres);
				pacc->lpVtbl->Release(pacc);
				return ok;
			}
		}
	}
	VariantClear(&vres);
	pacc->lpVtbl->Release(pacc);
	return win32_navigate(&obj_copy, direction, out_snap);
}

bool msaa_do_action(const bridge_cached_obj_t *obj, int32_t action_index) {
	if (!obj) {
		return false;
	}
	bridge_cached_obj_t obj_copy = *obj;
	if (obj_copy.pacc) {
		IAccessible *pacc = obj_copy.pacc;
		pacc->lpVtbl->AddRef(pacc);
		VARIANT vc;
		VariantInit(&vc);
		vc.vt = VT_I4;
		vc.lVal = obj_copy.child_id;
		HRESULT hr = pacc->lpVtbl->accDoDefaultAction(pacc, vc);
		pacc->lpVtbl->Release(pacc);
		if (hr == S_OK) {
			return true;
		}
	}
	return win32_do_action(&obj_copy, action_index, NULL);
}

bool msaa_set_value(const bridge_cached_obj_t *obj, const wchar_t *value) {
	if (!obj || !value) {
		return false;
	}
	bridge_cached_obj_t obj_copy = *obj;
	if (obj_copy.pacc) {
		IAccessible *pacc = obj_copy.pacc;
		pacc->lpVtbl->AddRef(pacc);
		VARIANT vc;
		VariantInit(&vc);
		vc.vt = VT_I4;
		vc.lVal = obj_copy.child_id;
		BSTR bval = SysAllocString(value);
		if (bval) {
			HRESULT hr = pacc->lpVtbl->put_accValue(pacc, vc, bval);
			SysFreeString(bval);
			if (hr == S_OK) {
				pacc->lpVtbl->Release(pacc);
				return true;
			}
		}
		pacc->lpVtbl->Release(pacc);
	}
	return win32_set_value(&obj_copy, value);
}

bool msaa_set_focus(const bridge_cached_obj_t *obj) {
	if (!obj) {
		return false;
	}
	bridge_cached_obj_t obj_copy = *obj;
	if (obj_copy.pacc) {
		IAccessible *pacc = obj_copy.pacc;
		pacc->lpVtbl->AddRef(pacc);
		VARIANT vc;
		VariantInit(&vc);
		vc.vt = VT_I4;
		vc.lVal = obj_copy.child_id;
		HRESULT hr = pacc->lpVtbl->accSelect(pacc, SELFLAG_TAKEFOCUS, vc);
		pacc->lpVtbl->Release(pacc);
		if (hr == S_OK) {
			return true;
		}
	}
	return win32_set_focus(&obj_copy);
}

bool msaa_hit_test(HWND hwnd, int32_t x, int32_t y, bridge_snapshot_t *out_snap) {
	if (!hwnd || !IsWindow(hwnd) || !out_snap) {
		return false;
	}
	if (win32_is_known_control(hwnd)) {
		return win32_hit_test(hwnd, x, y, out_snap);
	}
	IAccessible *pacc = NULL;
	VARIANT vchild;
	if (!acquire_msaa_for_hwnd(hwnd, OBJID_CLIENT, 0, &pacc, &vchild)) {
		return false;
	}
	VariantClear(&vchild);
	VARIANT vhit;
	VariantInit(&vhit);
	bool ok = false;
	if (pacc->lpVtbl->accHitTest(pacc, (long)x, (long)y, &vhit) == S_OK) {
		if (vhit.vt == VT_I4 && vhit.lVal > 0) {
			ok = msaa_query_snapshot(hwnd, OBJID_CLIENT, vhit.lVal, out_snap, NULL);
		} else if ((vhit.vt == VT_DISPATCH || vhit.vt == VT_UNKNOWN) && vhit.punkVal) {
			IAccessible *hit_acc = NULL;
			if (vhit.punkVal->lpVtbl->QueryInterface(vhit.punkVal, &IID_IAccessible, (void **)&hit_acc) == S_OK &&
				hit_acc) {
				HWND hhwnd = NULL;
				WindowFromAccessibleObject(hit_acc, &hhwnd);
				if (!hhwnd) {
					hhwnd = hwnd;
				}
				ok = snapshot_by_identity(hhwnd, CHILDID_SELF, hit_acc, out_snap);
				hit_acc->lpVtbl->Release(hit_acc);
			}
		}
	}
	VariantClear(&vhit);
	pacc->lpVtbl->Release(pacc);
	if (!ok) {
		return msaa_query_snapshot(hwnd, OBJID_CLIENT, 0, out_snap, NULL);
	}
	return true;
}

bool msaa_snapshot_from_lres(HWND hwnd, int64_t provider_lres, int32_t child_id, bridge_snapshot_t *out_snap) {
	if (!provider_lres || !out_snap) {
		return false;
	}
	IAccessible *pacc = NULL;
	if (FAILED(ObjectFromLresult((LRESULT)provider_lres, &IID_IAccessible, 0, (void **)&pacc)) || !pacc) {
		return false;
	}
	HWND target_hwnd = hwnd;
	HWND obj_hwnd = NULL;
	if (WindowFromAccessibleObject(pacc, &obj_hwnd) == S_OK && obj_hwnd && IsWindow(obj_hwnd)) {
		target_hwnd = obj_hwnd;
	}
	void *pia2 = NULL;
	void *pia2_text = NULL;
	void *pia2_edit = NULL;
	query_ia2_services(pacc, &pia2, &pia2_text, &pia2_edit);
	bridge_cached_obj_t *cached = obj_cache_upsert_msaa_lres(
		target_hwnd, (LONG)child_id, pacc, pia2, pia2_text, pia2_edit
	);
	bool ok = cached
		? fill_snapshot_from_cached(target_hwnd, (LONG)child_id, pacc, pia2, pia2_text, cached, out_snap)
		: false;
	if (pia2) ((IUnknown *)pia2)->lpVtbl->Release((IUnknown *)pia2);
	if (pia2_text) ((IUnknown *)pia2_text)->lpVtbl->Release((IUnknown *)pia2_text);
	if (pia2_edit) ((IUnknown *)pia2_edit)->lpVtbl->Release((IUnknown *)pia2_edit);
	pacc->lpVtbl->Release(pacc);
	return ok;
}

void msaa_discard_lres(int64_t provider_lres) {
	if (!provider_lres) {
		return;
	}
	IAccessible *pacc = NULL;
	if (SUCCEEDED(ObjectFromLresult((LRESULT)provider_lres, &IID_IAccessible, 0, (void **)&pacc)) && pacc) {
		pacc->lpVtbl->Release(pacc);
	}
}

bool msaa_cached_unique_id_key(const bridge_cached_obj_t *cached, char *out_key, size_t cap) {
	if (!cached || !out_key || cap == 0 || !cached->pia2) {
		return false;
	}
	out_key[0] = '\0';
	LindaIAccessible2 *ia2 = (LindaIAccessible2 *)cached->pia2;
	long uid = 0;
	if (SUCCEEDED(ia2->lpVtbl->get_uniqueID(ia2, &uid)) && uid != 0) {
		snprintf(out_key, cap, "ia2uid:%ld", uid);
		return true;
	}
	return false;
}
