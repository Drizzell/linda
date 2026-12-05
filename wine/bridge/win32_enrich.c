#include "bridge.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* Explicit bitness-aware Win32 / Common Control structs for VirtualAllocEx marshaling */
typedef struct {
	UINT mask;
	DWORD dwState;
	DWORD dwStateMask;
	uint32_t pszText;
	int cchTextMax;
	int iImage;
	uint32_t lParam;
} TCITEMW_32;

typedef struct {
	UINT mask;
	DWORD dwState;
	DWORD dwStateMask;
	uint32_t _pad1;
	uint64_t pszText;
	int cchTextMax;
	int iImage;
	uint32_t _pad2;
	uint64_t lParam;
} TCITEMW_64;

typedef struct {
	UINT mask;
	uint32_t hItem;
	UINT state;
	UINT stateMask;
	uint32_t pszText;
	int cchTextMax;
	int iImage;
	int iSelectedImage;
	int cChildren;
	uint32_t lParam;
} TVITEMW_32;

typedef struct {
	UINT mask;
	uint32_t _pad1;
	uint64_t hItem;
	UINT state;
	UINT stateMask;
	uint64_t pszText;
	int cchTextMax;
	int iImage;
	int iSelectedImage;
	int cChildren;
	uint32_t _pad2;
	uint64_t lParam;
} TVITEMW_64;

typedef struct {
	UINT mask;
	int iItem;
	int iSubItem;
	UINT state;
	UINT stateMask;
	uint32_t pszText;
	int cchTextMax;
	int iImage;
	uint32_t lParam;
	int iIndent;
	int iGroupId;
	UINT cColumns;
	uint32_t puColumns;
	uint32_t piColFmt;
	int iGroup;
} LVITEMW_32;

typedef struct {
	UINT mask;
	int iItem;
	int iSubItem;
	UINT state;
	UINT stateMask;
	uint32_t _pad1;
	uint64_t pszText;
	int cchTextMax;
	int iImage;
	uint32_t _pad2;
	uint64_t lParam;
	int iIndent;
	int iGroupId;
	UINT cColumns;
	uint32_t _pad3;
	uint64_t puColumns;
	uint64_t piColFmt;
	int iGroup;
	uint32_t _pad4;
} LVITEMW_64;

typedef struct {
	UINT mask;
	int cxy;
	uint32_t pszText;
	uint32_t hbm;
	int cchTextMax;
	int fmt;
	uint32_t lParam;
	int iImage;
	int iOrder;
	UINT type;
	uint32_t pvFilter;
	UINT state;
} HDITEMW_32;

typedef struct {
	UINT mask;
	int cxy;
	uint64_t pszText;
	uint64_t hbm;
	int cchTextMax;
	int fmt;
	uint32_t _pad1;
	uint64_t lParam;
	int iImage;
	int iOrder;
	UINT type;
	uint32_t _pad2;
	uint64_t pvFilter;
	UINT state;
	uint32_t _pad3;
} HDITEMW_64;

#ifndef BS_SPLITBUTTON
#define BS_SPLITBUTTON 0x0000000CL
#endif
#ifndef BS_DEFSPLITBUTTON
#define BS_DEFSPLITBUTTON 0x0000000DL
#endif
#ifndef BST_INDETERMINATE
#define BST_INDETERMINATE 0x0002
#endif
#ifndef BST_PUSHED
#define BST_PUSHED 0x0004
#endif
#ifndef BST_FOCUS
#define BST_FOCUS 0x0008
#endif
#ifndef TVIS_STATEIMAGEMASK
#define TVIS_STATEIMAGEMASK 0xF000
#endif
#ifndef GUI_INMENUMODE
#define GUI_INMENUMODE 0x00000004
#endif
#ifndef PBM_GETRANGE
#define PBM_GETRANGE (WM_USER + 7)
#endif
#ifndef PBM_GETPOS
#define PBM_GETPOS (WM_USER + 8)
#endif

static bool send_msg_timeout(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp, LRESULT *out_res) {
	DWORD_PTR res = 0;
	LRESULT ok = SendMessageTimeoutW(hwnd, msg, wp, lp, SMTO_ABORTIFHUNG | SMTO_BLOCK, 300, &res);
	if (out_res) {
		*out_res = (LRESULT)res;
	}
	return ok != 0;
}

static bool is_wow64_hwnd(HWND hwnd, HANDLE *out_proc) {
	if (out_proc) {
		*out_proc = NULL;
	}
	DWORD pid = 0;
	GetWindowThreadProcessId(hwnd, &pid);
	if (!pid) {
		return false;
	}
	bridge_proc_info_t info;
	bool wow64 = false;
	if (bridge_get_proc_info(pid, &info)) {
		wow64 = info.is_wow64;
	}
	if (out_proc) {
		*out_proc = OpenProcess(PROCESS_VM_OPERATION | PROCESS_VM_READ | PROCESS_VM_WRITE, FALSE, pid);
	}
	return wow64;
}

void win32_remote_read_wstr(HANDLE hproc, const void *remote_ptr, wchar_t *out, size_t max_chars) {
	if (!out || max_chars == 0) {
		return;
	}
	out[0] = L'\0';
	if (!hproc || !remote_ptr || max_chars < 2) {
		return;
	}
	SIZE_T bytes_read = 0;
	SIZE_T to_read = (max_chars - 1) * sizeof(wchar_t);
	if (ReadProcessMemory(hproc, remote_ptr, out, to_read, &bytes_read)) {
		size_t chars = bytes_read / sizeof(wchar_t);
		if (chars >= max_chars) {
			chars = max_chars - 1;
		}
		out[chars] = L'\0';
	}
}

static void get_window_text_safe(HWND hwnd, wchar_t *buf, size_t max_chars) {
	if (!buf || max_chars == 0) {
		return;
	}
	buf[0] = L'\0';
	if (!hwnd || !IsWindow(hwnd)) {
		return;
	}
	LRESULT len = 0;
	if (!send_msg_timeout(hwnd, WM_GETTEXTLENGTH, 0, 0, &len) || len <= 0) {
		return;
	}
	size_t cap = (size_t)len + 1;
	if (cap > max_chars) {
		cap = max_chars;
	}
	send_msg_timeout(hwnd, WM_GETTEXT, (WPARAM)cap, (LPARAM)buf, NULL);
	buf[max_chars - 1] = L'\0';
}

static void strip_mnemonic_and_extract_shortcut(
	const wchar_t *src,
	wchar_t *out_name,
	size_t name_cap,
	wchar_t *out_shortcut,
	size_t shortcut_cap
) {
	if (!src || !out_name || name_cap == 0) {
		return;
	}
	wchar_t accel = 0;
	size_t di = 0;
	for (size_t i = 0; src[i] != L'\0' && di + 1 < name_cap; ++i) {
		if (src[i] == L'&') {
			if (src[i + 1] == L'&') {
				out_name[di++] = L'&';
				++i;
			} else if (src[i + 1] != L'\0') {
				if (!accel) {
					accel = src[i + 1];
				}
			}
		} else {
			out_name[di++] = src[i];
		}
	}
	out_name[di] = L'\0';
	if (out_shortcut && shortcut_cap > 0) {
		if (accel) {
			wchar_t up = (wchar_t)(UINT_PTR)CharUpperW((LPWSTR)(UINT_PTR)accel);
			_snwprintf(out_shortcut, shortcut_cap, L"Alt+%lc", up);
			out_shortcut[shortcut_cap - 1] = L'\0';
		} else {
			out_shortcut[0] = L'\0';
		}
	}
}

static void add_base_hwnd_states(HWND hwnd, bridge_snapshot_t *snap) {
	LONG_PTR style = GetWindowLongPtrW(hwnd, GWL_STYLE);
	if (!(style & WS_VISIBLE)) {
		bridge_snapshot_add_state(snap, "INVISIBLE");
	}
	if (style & WS_DISABLED) {
		bridge_snapshot_add_state(snap, "UNAVAILABLE");
	}
	if (style & WS_TABSTOP) {
		bridge_snapshot_add_state(snap, "FOCUSABLE");
	}
	GUITHREADINFO gti;
	memset(&gti, 0, sizeof(gti));
	gti.cbSize = sizeof(gti);
	DWORD tid = GetWindowThreadProcessId(hwnd, NULL);
	if (tid && GetGUIThreadInfo(tid, &gti) && gti.hwndFocus == hwnd) {
		bridge_snapshot_add_state(snap, "FOCUSED");
	}
}

static void set_hwnd_rect(HWND hwnd, bridge_snapshot_t *snap) {
	RECT r;
	if (GetWindowRect(hwnd, &r)) {
		snap->has_location = true;
		snap->left = (int32_t)r.left;
		snap->top = (int32_t)r.top;
		snap->width = (int32_t)(r.right - r.left);
		snap->height = (int32_t)(r.bottom - r.top);
	}
}

static void set_client_rect(HWND hwnd, const RECT *cr, bridge_snapshot_t *snap) {
	POINT tl = {cr->left, cr->top};
	POINT br = {cr->right, cr->bottom};
	if (ClientToScreen(hwnd, &tl) && ClientToScreen(hwnd, &br)) {
		snap->has_location = true;
		snap->left = (int32_t)tl.x;
		snap->top = (int32_t)tl.y;
		snap->width = (int32_t)(br.x - tl.x);
		snap->height = (int32_t)(br.y - tl.y);
	}
}

static void normalize_cls_w(HWND hwnd, char *out, size_t cap) {
	wchar_t raw[128];
	raw[0] = L'\0';
	GetClassNameW(hwnd, raw, (int)(sizeof(raw) / sizeof(raw[0])));
	bridge_normalize_class_name(raw, out, cap);
}

static bool is_known_cls_name(const char *cls) {
	return _stricmp(cls, "Button") == 0 ||
		_stricmp(cls, "Static") == 0 ||
		_stricmp(cls, "Edit") == 0 ||
		_stricmp(cls, "RICHEDIT50W") == 0 ||
		_stricmp(cls, "RichEdit20W") == 0 ||
		_stricmp(cls, "RichEdit20A") == 0 ||
		_stricmp(cls, "RichEdit") == 0 ||
		_stricmp(cls, "ListBox") == 0 ||
		_stricmp(cls, "ComboLBox") == 0 ||
		_stricmp(cls, "ComboBox") == 0 ||
		_stricmp(cls, "SysTabControl32") == 0 ||
		_stricmp(cls, "SysTreeView32") == 0 ||
		_stricmp(cls, "SysListView32") == 0 ||
		_stricmp(cls, "SysHeader32") == 0 ||
		_stricmp(cls, "msctls_trackbar32") == 0 ||
		_stricmp(cls, "msctls_updown32") == 0 ||
		_stricmp(cls, "msctls_statusbar32") == 0 ||
		_stricmp(cls, "msctls_progress32") == 0 ||
		strcmp(cls, "#32770") == 0 ||
		strcmp(cls, "#32768") == 0;
}

bool win32_is_known_control(HWND hwnd) {
	if (!hwnd || !IsWindow(hwnd)) {
		return false;
	}
	char cls[BRIDGE_CLASS_MAX];
	normalize_cls_w(hwnd, cls, sizeof(cls));
	return is_known_cls_name(cls);
}

static void set_parent_id_from_hwnd(HWND hwnd, bridge_snapshot_t *snap) {
	HWND parent = GetAncestor(hwnd, GA_PARENT);
	HWND desktop = GetDesktopWindow();
	if (!parent || parent == desktop) {
		snap->parent_id[0] = '\0';
		snap->is_top_level = true;
		return;
	}
	snap->is_top_level = false;
	char hhex[20];
	bridge_fmt_hex64(hhex, sizeof(hhex), (uint64_t)(uintptr_t)parent);
	snprintf(snap->parent_id, sizeof(snap->parent_id), "w:%s:-4:0", hhex);
}

static void set_container_parent_id(HWND hwnd, bridge_snapshot_t *snap) {
	snap->is_top_level = false;
	char hhex[20];
	bridge_fmt_hex64(hhex, sizeof(hhex), (uint64_t)(uintptr_t)hwnd);
	snprintf(snap->parent_id, sizeof(snap->parent_id), "w:%s:-4:0", hhex);
}

static bool enrich_button(HWND hwnd, bridge_snapshot_t *snap) {
	LONG_PTR style = GetWindowLongPtrW(hwnd, GWL_STYLE);
	LONG_PTR btype = style & BS_TYPEMASK;
	bool checkable = false;
	if (btype == BS_CHECKBOX || btype == BS_AUTOCHECKBOX || btype == BS_3STATE || btype == BS_AUTO3STATE) {
		snprintf(snap->role, sizeof(snap->role), "%s", "CHECKBOX");
		checkable = true;
	} else if (btype == BS_RADIOBUTTON || btype == BS_AUTORADIOBUTTON) {
		snprintf(snap->role, sizeof(snap->role), "%s", "RADIOBUTTON");
		checkable = true;
	} else if (btype == BS_GROUPBOX) {
		snprintf(snap->role, sizeof(snap->role), "%s", "GROUPING");
	} else if (btype == BS_SPLITBUTTON || btype == BS_DEFSPLITBUTTON) {
		snprintf(snap->role, sizeof(snap->role), "%s", "SPLITBUTTON");
	} else {
		snprintf(snap->role, sizeof(snap->role), "%s", "BUTTON");
	}
	if (checkable) {
		bridge_snapshot_add_state(snap, "CHECKABLE");
		LRESULT chk = 0;
		if (send_msg_timeout(hwnd, BM_GETCHECK, 0, 0, &chk)) {
			if (chk == BST_CHECKED) {
				bridge_snapshot_add_state(snap, "CHECKED");
			} else if (chk == BST_INDETERMINATE) {
				bridge_snapshot_add_state(snap, "HALFCHECKED");
			}
		}
	}
	LRESULT bst = 0;
	if (send_msg_timeout(hwnd, BM_GETSTATE, 0, 0, &bst)) {
		if (bst & BST_PUSHED) {
			bridge_snapshot_add_state(snap, "PRESSED");
		}
		if (bst & BST_FOCUS) {
			bridge_snapshot_add_state(snap, "FOCUSED");
		}
	}
	wchar_t raw_txt[BRIDGE_NAME_MAX];
	get_window_text_safe(hwnd, raw_txt, BRIDGE_NAME_MAX);
	if (raw_txt[0]) {
		wchar_t sc[BRIDGE_SHORTCUT_MAX];
		strip_mnemonic_and_extract_shortcut(raw_txt, snap->name, BRIDGE_NAME_MAX, sc, BRIDGE_SHORTCUT_MAX);
		snap->has_name = true;
		if (sc[0]) {
			wcsncpy(snap->shortcut, sc, BRIDGE_SHORTCUT_MAX - 1);
			snap->shortcut[BRIDGE_SHORTCUT_MAX - 1] = L'\0';
			snap->has_shortcut = true;
		}
	}
	if (btype != BS_GROUPBOX) {
		bridge_snapshot_add_action(snap, checkable ? "toggle" : "press");
	}
	if (btype == BS_RADIOBUTTON || btype == BS_AUTORADIOBUTTON) {
		HWND parent = GetParent(hwnd);
		if (parent && IsWindow(parent)) {
			int cur_idx = 0;
			int grp_total = 0;
			int found_idx = 0;
			int found_total = 0;
			bool in_target_group = false;
			for (HWND sib = GetWindow(parent, GW_CHILD); sib; sib = GetWindow(sib, GW_HWNDNEXT)) {
				LONG_PTR sstyle = GetWindowLongPtrW(sib, GWL_STYLE);
				if (sstyle & WS_GROUP) {
					if (in_target_group) {
						found_total = grp_total;
						break;
					}
					cur_idx = 0;
					grp_total = 0;
				}
				char scls[BRIDGE_CLASS_MAX];
				normalize_cls_w(sib, scls, sizeof(scls));
				if (strcmp(scls, "Button") == 0) {
					LONG_PTR sbtype = sstyle & BS_TYPEMASK;
					if (sbtype == BS_RADIOBUTTON || sbtype == BS_AUTORADIOBUTTON) {
						++grp_total;
						++cur_idx;
						if (sib == hwnd) {
							in_target_group = true;
							found_idx = cur_idx;
						}
					}
				}
			}
			if (in_target_group && !found_total) {
				found_total = grp_total;
			}
			if (in_target_group && found_idx > 0 && found_total > 0) {
				snap->has_index_in_group = true;
				snap->index_in_group = found_idx;
				snap->has_similar_items = true;
				snap->similar_items_in_group = found_total;
			}
		}
	}
	return true;
}

static bool enrich_static(HWND hwnd, bridge_snapshot_t *snap) {
	LONG_PTR style = GetWindowLongPtrW(hwnd, GWL_STYLE);
	LONG_PTR stype = style & SS_TYPEMASK;
	if (stype == SS_ETCHEDHORZ || stype == SS_ETCHEDVERT) {
		snprintf(snap->role, sizeof(snap->role), "%s", "SEPARATOR");
	} else if (stype == SS_BLACKFRAME || stype == SS_GRAYFRAME || stype == SS_WHITEFRAME ||
			   stype == SS_BLACKRECT || stype == SS_GRAYRECT || stype == SS_WHITERECT ||
			   stype == SS_ETCHEDFRAME) {
		snprintf(snap->role, sizeof(snap->role), "%s", "BORDER");
	} else if (stype == SS_ICON || stype == SS_BITMAP) {
		snprintf(snap->role, sizeof(snap->role), "%s", "GRAPHIC");
	} else {
		snprintf(snap->role, sizeof(snap->role), "%s", "STATICTEXT");
		get_window_text_safe(hwnd, snap->name, BRIDGE_NAME_MAX);
		if (snap->name[0]) {
			snap->has_name = true;
		}
	}
	return true;
}

static bool enrich_edit(HWND hwnd, bridge_snapshot_t *snap) {
	LONG_PTR style = GetWindowLongPtrW(hwnd, GWL_STYLE);
	snprintf(snap->role, sizeof(snap->role), "%s", "EDITABLETEXT");
	snap->has_text = true;
	bridge_snapshot_add_state(snap, "FOCUSABLE");
	if (style & ES_MULTILINE) {
		bridge_snapshot_add_state(snap, "MULTILINE");
	}
	if (style & ES_READONLY) {
		bridge_snapshot_add_state(snap, "READONLY");
	} else {
		bridge_snapshot_add_state(snap, "EDITABLE");
	}
	bool prot = bridge_is_hwnd_password(hwnd);
	snap->is_password = prot;
	if (prot) {
		bridge_snapshot_add_state(snap, "PROTECTED");
	}
	wchar_t tmp[BRIDGE_VALUE_MAX];
	get_window_text_safe(hwnd, tmp, BRIDGE_VALUE_MAX);
	if (prot) {
		bridge_mask_wstr(tmp);
	}
	if (tmp[0]) {
		wcsncpy(snap->value, tmp, BRIDGE_VALUE_MAX - 1);
		snap->value[BRIDGE_VALUE_MAX - 1] = L'\0';
		snap->has_value = true;
	}
	/* Also check preceding static label in parent dialog */
	HWND prev = GetWindow(hwnd, GW_HWNDPREV);
	if (prev && IsWindow(prev)) {
		char pcls[BRIDGE_CLASS_MAX];
		normalize_cls_w(prev, pcls, sizeof(pcls));
		if (strcmp(pcls, "Static") == 0) {
			wchar_t lbl[BRIDGE_NAME_MAX];
			get_window_text_safe(prev, lbl, BRIDGE_NAME_MAX);
			if (lbl[0]) {
				wchar_t sc[BRIDGE_SHORTCUT_MAX];
				strip_mnemonic_and_extract_shortcut(lbl, snap->name, BRIDGE_NAME_MAX, sc, BRIDGE_SHORTCUT_MAX);
				snap->has_name = true;
				if (sc[0]) {
					wcsncpy(snap->shortcut, sc, BRIDGE_SHORTCUT_MAX - 1);
					snap->shortcut[BRIDGE_SHORTCUT_MAX - 1] = L'\0';
					snap->has_shortcut = true;
				}
			}
		}
	}
	return true;
}

static bool enrich_listbox(HWND hwnd, LONG child_id, bridge_snapshot_t *snap) {
	LONG_PTR style = GetWindowLongPtrW(hwnd, GWL_STYLE);
	LRESULT count = 0;
	send_msg_timeout(hwnd, LB_GETCOUNT, 0, 0, &count);
	if (count < 0) {
		count = 0;
	}
	if (child_id <= 0) {
		snprintf(snap->role, sizeof(snap->role), "%s", "LIST");
		if (style & (LBS_MULTIPLESEL | LBS_EXTENDEDSEL)) {
			bridge_snapshot_add_state(snap, "MULTISELECTABLE");
		}
		return true;
	}
	int idx = (int)(child_id - 1);
	if (idx >= (int)count) {
		return false;
	}
	snprintf(snap->role, sizeof(snap->role), "%s", "LISTITEM");
	set_container_parent_id(hwnd, snap);
	bridge_snapshot_add_state(snap, "FOCUSABLE");
	bridge_snapshot_add_state(snap, "SELECTABLE");
	bool is_multi = (style & (LBS_MULTIPLESEL | LBS_EXTENDEDSEL)) != 0;
	if (is_multi) {
		LRESULT sel = 0;
		if (send_msg_timeout(hwnd, LB_GETSEL, (WPARAM)idx, 0, &sel) && sel > 0) {
			bridge_snapshot_add_state(snap, "SELECTED");
		}
	} else {
		LRESULT cur = -1;
		if (send_msg_timeout(hwnd, LB_GETCURSEL, 0, 0, &cur) && cur == idx) {
			bridge_snapshot_add_state(snap, "SELECTED");
		}
	}
	LRESULT cur_focus = -1;
	if (bridge_snapshot_has_state(snap, "FOCUSED")) {
		UINT focus_msg = is_multi ? LB_GETCARETINDEX : LB_GETCURSEL;
		if (!send_msg_timeout(hwnd, focus_msg, 0, 0, &cur_focus) || cur_focus != idx) {
			/* Remove FOCUSED if not current item */
			for (size_t i = 0; i < snap->state_count; ++i) {
				if (strcmp(snap->states[i], "FOCUSED") == 0) {
					snap->states[i] = snap->states[--snap->state_count];
					break;
				}
			}
		}
	}
	/* Caller-local buffers ONLY for LB_GETTEXT and LB_GETITEMRECT */
	bool ownerdraw = (style & (LBS_OWNERDRAWFIXED | LBS_OWNERDRAWVARIABLE)) != 0;
	bool has_strings = (style & LBS_HASSTRINGS) != 0;
	if (!ownerdraw || has_strings) {
		LRESULT tlen = 0;
		if (send_msg_timeout(hwnd, LB_GETTEXTLEN, (WPARAM)idx, 0, &tlen) && tlen >= 0 && tlen <= 1048576) {
			if (tlen < BRIDGE_NAME_MAX) {
				if (send_msg_timeout(hwnd, LB_GETTEXT, (WPARAM)idx, (LPARAM)snap->name, NULL)) {
					snap->name[BRIDGE_NAME_MAX - 1] = L'\0';
					snap->has_name = true;
				}
			} else {
				wchar_t *tmp = (wchar_t *)calloc((size_t)tlen + 1, sizeof(wchar_t));
				if (tmp) {
					if (send_msg_timeout(hwnd, LB_GETTEXT, (WPARAM)idx, (LPARAM)tmp, NULL)) {
						wcsncpy(snap->name, tmp, BRIDGE_NAME_MAX - 1);
						snap->name[BRIDGE_NAME_MAX - 1] = L'\0';
						snap->has_name = true;
					}
					free(tmp);
				}
			}
		}
	}
	RECT cr;
	memset(&cr, 0, sizeof(cr));
	LRESULT r_ok = 0;
	if (send_msg_timeout(hwnd, LB_GETITEMRECT, (WPARAM)idx, (LPARAM)&cr, &r_ok) && r_ok != LB_ERR) {
		set_client_rect(hwnd, &cr, snap);
	}
	snap->has_index_in_group = true;
	snap->index_in_group = idx + 1;
	snap->has_similar_items = true;
	snap->similar_items_in_group = (int32_t)count;
	bridge_snapshot_add_action(snap, "select");
	return true;
}

static bool enrich_combobox(HWND hwnd, bridge_snapshot_t *snap) {
	snprintf(snap->role, sizeof(snap->role), "%s", "COMBOBOX");
	bridge_snapshot_add_state(snap, "FOCUSABLE");
	bridge_snapshot_add_state(snap, "HASPOPUP");
	LRESULT dropped = 0;
	if (send_msg_timeout(hwnd, CB_GETDROPPEDSTATE, 0, 0, &dropped) && dropped) {
		bridge_snapshot_add_state(snap, "EXPANDED");
	} else {
		bridge_snapshot_add_state(snap, "COLLAPSED");
	}
	wchar_t val[BRIDGE_VALUE_MAX] = {0};
	/* An owner-drawn combobox without CBS_HASSTRINGS keeps item data, not text: CB_GETLBTEXT, and
	 * WM_GETTEXT on a drop-down list, copy that data in its place, so only an edit's text is read. */
	DWORD style = (DWORD)GetWindowLongPtrW(hwnd, GWL_STYLE);
	bool ownerdraw = (style & (CBS_OWNERDRAWFIXED | CBS_OWNERDRAWVARIABLE)) != 0;
	bool item_text = !ownerdraw || (style & CBS_HASSTRINGS) != 0;
	bool has_edit = (style & 3u) != CBS_DROPDOWNLIST;
	LRESULT cur = -1;
	if (item_text && send_msg_timeout(hwnd, CB_GETCURSEL, 0, 0, &cur) && cur >= 0) {
		LRESULT clen = 0;
		if (send_msg_timeout(hwnd, CB_GETLBTEXTLEN, (WPARAM)cur, 0, &clen) && clen >= 0 && clen <= 1048576) {
			if (clen < BRIDGE_VALUE_MAX) {
				send_msg_timeout(hwnd, CB_GETLBTEXT, (WPARAM)cur, (LPARAM)val, NULL);
				val[BRIDGE_VALUE_MAX - 1] = L'\0';
			} else {
				wchar_t *tmp = (wchar_t *)calloc((size_t)clen + 1, sizeof(wchar_t));
				if (tmp) {
					if (send_msg_timeout(hwnd, CB_GETLBTEXT, (WPARAM)cur, (LPARAM)tmp, NULL)) {
						wcsncpy(val, tmp, BRIDGE_VALUE_MAX - 1);
						val[BRIDGE_VALUE_MAX - 1] = L'\0';
					}
					free(tmp);
				}
			}
		}
	}
	if (!val[0] && (item_text || has_edit)) {
		get_window_text_safe(hwnd, val, BRIDGE_VALUE_MAX);
	}
	if (val[0]) {
		wcsncpy(snap->value, val, BRIDGE_VALUE_MAX - 1);
		snap->value[BRIDGE_VALUE_MAX - 1] = L'\0';
		snap->has_value = true;
	}
	bridge_snapshot_add_action(snap, dropped ? "collapse" : "expand");
	return true;
}

static bool enrich_tab(HWND hwnd, LONG child_id, bridge_snapshot_t *snap) {
	LRESULT count = 0;
	send_msg_timeout(hwnd, TCM_GETITEMCOUNT, 0, 0, &count);
	if (count < 0) {
		count = 0;
	}
	if (child_id <= 0) {
		snprintf(snap->role, sizeof(snap->role), "%s", "TABCONTROL");
		return true;
	}
	int idx = (int)(child_id - 1);
	if (idx >= (int)count) {
		return false;
	}
	snprintf(snap->role, sizeof(snap->role), "%s", "TAB");
	set_container_parent_id(hwnd, snap);
	bridge_snapshot_add_state(snap, "FOCUSABLE");
	bridge_snapshot_add_state(snap, "SELECTABLE");
	LRESULT cur = -1;
	send_msg_timeout(hwnd, TCM_GETCURSEL, 0, 0, &cur);
	if (cur == idx) {
		bridge_snapshot_add_state(snap, "SELECTED");
	} else {
		for (size_t i = 0; i < snap->state_count; ++i) {
			if (strcmp(snap->states[i], "FOCUSED") == 0) {
				snap->states[i] = snap->states[--snap->state_count];
				break;
			}
		}
	}
	HANDLE hproc = NULL;
	bool wow64 = is_wow64_hwnd(hwnd, &hproc);
	if (hproc) {
		SIZE_T struct_sz = wow64 ? sizeof(TCITEMW_32) : sizeof(TCITEMW_64);
		SIZE_T text_bytes = 512 * sizeof(wchar_t);
		void *remote = VirtualAllocEx(hproc, NULL, struct_sz + text_bytes + sizeof(RECT), MEM_COMMIT, PAGE_READWRITE);
		if (remote) {
			void *remote_txt = (uint8_t *)remote + struct_sz;
			void *remote_rect = (uint8_t *)remote_txt + text_bytes;
			bool ok_write = false;
			if (wow64) {
				if ((uintptr_t)remote_txt <= 0xFFFFFFFFULL) {
					TCITEMW_32 tc;
					memset(&tc, 0, sizeof(tc));
					tc.mask = TCIF_TEXT;
					tc.pszText = (uint32_t)(uintptr_t)remote_txt;
					tc.cchTextMax = 512;
					ok_write = WriteProcessMemory(hproc, remote, &tc, sizeof(tc), NULL) != 0;
				}
			} else {
				TCITEMW_64 tc;
				memset(&tc, 0, sizeof(tc));
				tc.mask = TCIF_TEXT;
				tc.pszText = (uint64_t)(uintptr_t)remote_txt;
				tc.cchTextMax = 512;
				ok_write = WriteProcessMemory(hproc, remote, &tc, sizeof(tc), NULL) != 0;
			}
			LRESULT got = 0;
			if (ok_write && send_msg_timeout(hwnd, TCM_GETITEMW, (WPARAM)idx, (LPARAM)remote, &got) && got) {
				win32_remote_read_wstr(hproc, remote_txt, snap->name, BRIDGE_NAME_MAX);
				if (snap->name[0]) {
					snap->has_name = true;
				}
			}
			LRESULT rok = 0;
			if (send_msg_timeout(hwnd, TCM_GETITEMRECT, (WPARAM)idx, (LPARAM)remote_rect, &rok) && rok) {
				RECT cr;
				if (ReadProcessMemory(hproc, remote_rect, &cr, sizeof(cr), NULL)) {
					set_client_rect(hwnd, &cr, snap);
				}
			}
			VirtualFreeEx(hproc, remote, 0, MEM_RELEASE);
		}
		CloseHandle(hproc);
	}
	snap->has_index_in_group = true;
	snap->index_in_group = idx + 1;
	snap->has_similar_items = true;
	snap->similar_items_in_group = (int32_t)count;
	bridge_snapshot_add_action(snap, "select");
	return true;
}

static bool enrich_treeview(HWND hwnd, uint64_t htree_item, bridge_snapshot_t *snap) {
	if (htree_item == 0) {
		snprintf(snap->role, sizeof(snap->role), "%s", "TREEVIEW");
		return true;
	}
	snprintf(snap->role, sizeof(snap->role), "%s", "TREEVIEWITEM");
	/* Determine parent: TVGN_PARENT or container hwnd */
	LRESULT parent_item = 0;
	send_msg_timeout(hwnd, TVM_GETNEXTITEM, TVGN_PARENT, (LPARAM)(uintptr_t)htree_item, &parent_item);
	char hhex[20];
	bridge_fmt_hex64(hhex, sizeof(hhex), (uint64_t)(uintptr_t)hwnd);
	if (parent_item) {
		char phex[20];
		bridge_fmt_hex64(phex, sizeof(phex), (uint64_t)(uintptr_t)parent_item);
		snprintf(snap->parent_id, sizeof(snap->parent_id), "tv:%s:%s", hhex, phex);
	} else {
		set_container_parent_id(hwnd, snap);
	}
	/* Compute tree level via ancestor walk */
	int32_t lvl = 1;
	LRESULT cur_anc = parent_item;
	while (cur_anc && lvl < 64) {
		++lvl;
		LRESULT next_anc = 0;
		if (!send_msg_timeout(hwnd, TVM_GETNEXTITEM, TVGN_PARENT, (LPARAM)cur_anc, &next_anc)) {
			break;
		}
		cur_anc = next_anc;
	}
	snap->has_level = true;
	snap->level = lvl;

	bridge_snapshot_add_state(snap, "FOCUSABLE");
	bridge_snapshot_add_state(snap, "SELECTABLE");

	LRESULT caret_item = 0;
	send_msg_timeout(hwnd, TVM_GETNEXTITEM, TVGN_CARET, 0, &caret_item);
	if (!bridge_snapshot_has_state(snap, "FOCUSED") || (uint64_t)(uintptr_t)caret_item != htree_item) {
		for (size_t i = 0; i < snap->state_count; ++i) {
			if (strcmp(snap->states[i], "FOCUSED") == 0) {
				snap->states[i] = snap->states[--snap->state_count];
				break;
			}
		}
	}

	HANDLE hproc = NULL;
	bool wow64 = is_wow64_hwnd(hwnd, &hproc);
	if (hproc) {
		SIZE_T struct_sz = wow64 ? sizeof(TVITEMW_32) : sizeof(TVITEMW_64);
		SIZE_T text_bytes = 512 * sizeof(wchar_t);
		void *remote = VirtualAllocEx(hproc, NULL, struct_sz + text_bytes + sizeof(RECT), MEM_COMMIT, PAGE_READWRITE);
		if (remote) {
			void *remote_txt = (uint8_t *)remote + struct_sz;
			void *remote_rect = (uint8_t *)remote_txt + text_bytes;
			UINT state = 0;
			int c_children = 0;
			bool got_item = false;
			if (wow64) {
				if ((uintptr_t)remote_txt <= 0xFFFFFFFFULL) {
					TVITEMW_32 tv;
					memset(&tv, 0, sizeof(tv));
					tv.mask = TVIF_TEXT | TVIF_STATE | TVIF_CHILDREN;
					tv.hItem = (uint32_t)htree_item;
					tv.stateMask = TVIS_SELECTED | TVIS_EXPANDED | TVIS_STATEIMAGEMASK;
					tv.pszText = (uint32_t)(uintptr_t)remote_txt;
					tv.cchTextMax = 512;
					LRESULT ok = 0;
					if (WriteProcessMemory(hproc, remote, &tv, sizeof(tv), NULL) &&
						send_msg_timeout(hwnd, TVM_GETITEMW, 0, (LPARAM)remote, &ok) && ok) {
						if (ReadProcessMemory(hproc, remote, &tv, sizeof(tv), NULL)) {
							state = tv.state;
							c_children = tv.cChildren;
							got_item = true;
						}
					}
				}
			} else {
				TVITEMW_64 tv;
				memset(&tv, 0, sizeof(tv));
				tv.mask = TVIF_TEXT | TVIF_STATE | TVIF_CHILDREN;
				tv.hItem = htree_item;
				tv.stateMask = TVIS_SELECTED | TVIS_EXPANDED | TVIS_STATEIMAGEMASK;
				tv.pszText = (uint64_t)(uintptr_t)remote_txt;
				tv.cchTextMax = 512;
				LRESULT ok = 0;
				if (WriteProcessMemory(hproc, remote, &tv, sizeof(tv), NULL) &&
					send_msg_timeout(hwnd, TVM_GETITEMW, 0, (LPARAM)remote, &ok) && ok) {
					if (ReadProcessMemory(hproc, remote, &tv, sizeof(tv), NULL)) {
						state = tv.state;
						c_children = tv.cChildren;
						got_item = true;
					}
				}
			}
			if (got_item) {
				win32_remote_read_wstr(hproc, remote_txt, snap->name, BRIDGE_NAME_MAX);
				if (snap->name[0]) {
					snap->has_name = true;
				}
				if (state & TVIS_SELECTED) {
					bridge_snapshot_add_state(snap, "SELECTED");
				}
				if (c_children > 0) {
					bridge_snapshot_add_state(snap, (state & TVIS_EXPANDED) ? "EXPANDED" : "COLLAPSED");
					bridge_snapshot_add_action(snap, (state & TVIS_EXPANDED) ? "collapse" : "expand");
				}
				LONG_PTR style = GetWindowLongPtrW(hwnd, GWL_STYLE);
				if (style & TVS_CHECKBOXES) {
					UINT sim = (state & TVIS_STATEIMAGEMASK) >> 12;
					if (sim >= 1) {
						bridge_snapshot_add_state(snap, "CHECKABLE");
						if (sim == 2) {
							bridge_snapshot_add_state(snap, "CHECKED");
						} else if (sim == 3) {
							bridge_snapshot_add_state(snap, "HALFCHECKED");
						}
					}
				}
			}
			/* TVM_GETITEMRECT: write HTREEITEM into RECT[0..sizeof(ptr)-1] */
			uint64_t rect_buf[4];
			memset(rect_buf, 0, sizeof(rect_buf));
			rect_buf[0] = htree_item;
			LRESULT rok = 0;
			if (WriteProcessMemory(hproc, remote_rect, rect_buf, wow64 ? 4 : 8, NULL) &&
				send_msg_timeout(hwnd, TVM_GETITEMRECT, FALSE, (LPARAM)remote_rect, &rok) && rok) {
				RECT cr;
				if (ReadProcessMemory(hproc, remote_rect, &cr, sizeof(cr), NULL)) {
					set_client_rect(hwnd, &cr, snap);
				}
			}
			VirtualFreeEx(hproc, remote, 0, MEM_RELEASE);
		}
		CloseHandle(hproc);
	}
	return true;
}

static bool enrich_listview(HWND hwnd, LONG child_id, bridge_snapshot_t *snap) {
	LONG_PTR style = GetWindowLongPtrW(hwnd, GWL_STYLE);
	LRESULT count = 0;
	send_msg_timeout(hwnd, LVM_GETITEMCOUNT, 0, 0, &count);
	if (count < 0) {
		count = 0;
	}
	LRESULT hdr = 0;
	LRESULT col_count = 0;
	if ((style & LVS_TYPEMASK) == LVS_REPORT && send_msg_timeout(hwnd, LVM_GETHEADER, 0, 0, &hdr) && hdr) {
		send_msg_timeout((HWND)(uintptr_t)hdr, HDM_GETITEMCOUNT, 0, 0, &col_count);
	}
	if (child_id <= 0) {
		snprintf(snap->role, sizeof(snap->role), "%s", (col_count > 1) ? "TABLE" : "LIST");
		if (!(style & LVS_SINGLESEL)) {
			bridge_snapshot_add_state(snap, "MULTISELECTABLE");
		}
		return true;
	}
	int idx = (int)(child_id - 1);
	if (idx >= (int)count) {
		return false;
	}
	snprintf(snap->role, sizeof(snap->role), "%s", (col_count > 1) ? "TABLEROW" : "LISTITEM");
	set_container_parent_id(hwnd, snap);
	bridge_snapshot_add_state(snap, "FOCUSABLE");
	bridge_snapshot_add_state(snap, "SELECTABLE");

	HANDLE hproc = NULL;
	bool wow64 = is_wow64_hwnd(hwnd, &hproc);
	if (hproc) {
		SIZE_T struct_sz = wow64 ? sizeof(LVITEMW_32) : sizeof(LVITEMW_64);
		SIZE_T text_bytes = 512 * sizeof(wchar_t);
		void *remote = VirtualAllocEx(hproc, NULL, struct_sz + text_bytes + sizeof(RECT), MEM_COMMIT, PAGE_READWRITE);
		if (remote) {
			void *remote_txt = (uint8_t *)remote + struct_sz;
			void *remote_rect = (uint8_t *)remote_txt + text_bytes;
			int cols_to_read = (col_count > 1) ? (int)col_count : 1;
			if (cols_to_read > 8) {
				cols_to_read = 8;
			}
			wchar_t combined[BRIDGE_NAME_MAX];
			combined[0] = L'\0';
			UINT state = 0;
			for (int c = 0; c < cols_to_read; ++c) {
				wchar_t cell[256];
				cell[0] = L'\0';
				bool ok_msg = false;
				if (wow64) {
					if ((uintptr_t)remote_txt <= 0xFFFFFFFFULL) {
						LVITEMW_32 lv;
						memset(&lv, 0, sizeof(lv));
						lv.mask = LVIF_TEXT | (c == 0 ? LVIF_STATE : 0);
						lv.iItem = idx;
						lv.iSubItem = c;
						lv.stateMask = LVIS_SELECTED | LVIS_FOCUSED;
						lv.pszText = (uint32_t)(uintptr_t)remote_txt;
						lv.cchTextMax = 512;
						LRESULT got = 0;
						if (WriteProcessMemory(hproc, remote, &lv, sizeof(lv), NULL) &&
							send_msg_timeout(hwnd, LVM_GETITEMW, 0, (LPARAM)remote, &got) && got) {
							ok_msg = true;
							if (c == 0 && ReadProcessMemory(hproc, remote, &lv, sizeof(lv), NULL)) {
								state = lv.state;
							}
						}
					}
				} else {
					LVITEMW_64 lv;
					memset(&lv, 0, sizeof(lv));
					lv.mask = LVIF_TEXT | (c == 0 ? LVIF_STATE : 0);
					lv.iItem = idx;
					lv.iSubItem = c;
					lv.stateMask = LVIS_SELECTED | LVIS_FOCUSED;
					lv.pszText = (uint64_t)(uintptr_t)remote_txt;
					lv.cchTextMax = 512;
					LRESULT got = 0;
					if (WriteProcessMemory(hproc, remote, &lv, sizeof(lv), NULL) &&
						send_msg_timeout(hwnd, LVM_GETITEMW, 0, (LPARAM)remote, &got) && got) {
						ok_msg = true;
						if (c == 0 && ReadProcessMemory(hproc, remote, &lv, sizeof(lv), NULL)) {
							state = lv.state;
						}
					}
				}
				if (ok_msg) {
					win32_remote_read_wstr(hproc, remote_txt, cell, 256);
					if (cell[0]) {
						if (combined[0]) {
							wcsncat(combined, L"; ", BRIDGE_NAME_MAX - wcslen(combined) - 1);
						}
						wcsncat(combined, cell, BRIDGE_NAME_MAX - wcslen(combined) - 1);
					}
				}
			}
			if (combined[0]) {
				wcsncpy(snap->name, combined, BRIDGE_NAME_MAX - 1);
				snap->name[BRIDGE_NAME_MAX - 1] = L'\0';
				snap->has_name = true;
			}
			if (state & LVIS_SELECTED) {
				bridge_snapshot_add_state(snap, "SELECTED");
			}
			if (!(state & LVIS_FOCUSED)) {
				for (size_t i = 0; i < snap->state_count; ++i) {
					if (strcmp(snap->states[i], "FOCUSED") == 0) {
						snap->states[i] = snap->states[--snap->state_count];
						break;
					}
				}
			}
			RECT cr;
			memset(&cr, 0, sizeof(cr));
			cr.left = LVIR_BOUNDS;
			LRESULT rok = 0;
			if (WriteProcessMemory(hproc, remote_rect, &cr, sizeof(cr), NULL) &&
				send_msg_timeout(hwnd, LVM_GETITEMRECT, (WPARAM)idx, (LPARAM)remote_rect, &rok) && rok) {
				if (ReadProcessMemory(hproc, remote_rect, &cr, sizeof(cr), NULL)) {
					set_client_rect(hwnd, &cr, snap);
				}
			}
			VirtualFreeEx(hproc, remote, 0, MEM_RELEASE);
		}
		CloseHandle(hproc);
	}
	snap->has_index_in_group = true;
	snap->index_in_group = idx + 1;
	snap->has_similar_items = true;
	snap->similar_items_in_group = (int32_t)count;
	bridge_snapshot_add_action(snap, "select");
	return true;
}

static bool enrich_header(HWND hwnd, LONG child_id, bridge_snapshot_t *snap) {
	LRESULT count = 0;
	send_msg_timeout(hwnd, HDM_GETITEMCOUNT, 0, 0, &count);
	if (child_id <= 0) {
		snprintf(snap->role, sizeof(snap->role), "%s", "HEADER");
		return true;
	}
	int idx = (int)(child_id - 1);
	if (idx >= (int)count) {
		return false;
	}
	snprintf(snap->role, sizeof(snap->role), "%s", "TABLECOLUMNHEADER");
	set_container_parent_id(hwnd, snap);
	HANDLE hproc = NULL;
	bool wow64 = is_wow64_hwnd(hwnd, &hproc);
	if (hproc) {
		SIZE_T struct_sz = wow64 ? sizeof(HDITEMW_32) : sizeof(HDITEMW_64);
		SIZE_T text_bytes = 256 * sizeof(wchar_t);
		void *remote = VirtualAllocEx(hproc, NULL, struct_sz + text_bytes, MEM_COMMIT, PAGE_READWRITE);
		if (remote) {
			void *remote_txt = (uint8_t *)remote + struct_sz;
			bool ok_msg = false;
			if (wow64) {
				if ((uintptr_t)remote_txt <= 0xFFFFFFFFULL) {
					HDITEMW_32 hd;
					memset(&hd, 0, sizeof(hd));
					hd.mask = HDI_TEXT;
					hd.pszText = (uint32_t)(uintptr_t)remote_txt;
					hd.cchTextMax = 256;
					LRESULT got = 0;
					if (WriteProcessMemory(hproc, remote, &hd, sizeof(hd), NULL) &&
						send_msg_timeout(hwnd, HDM_GETITEMW, (WPARAM)idx, (LPARAM)remote, &got) && got) {
						ok_msg = true;
					}
				}
			} else {
				HDITEMW_64 hd;
				memset(&hd, 0, sizeof(hd));
				hd.mask = HDI_TEXT;
				hd.pszText = (uint64_t)(uintptr_t)remote_txt;
				hd.cchTextMax = 256;
				LRESULT got = 0;
				if (WriteProcessMemory(hproc, remote, &hd, sizeof(hd), NULL) &&
					send_msg_timeout(hwnd, HDM_GETITEMW, (WPARAM)idx, (LPARAM)remote, &got) && got) {
					ok_msg = true;
				}
			}
			if (ok_msg) {
				win32_remote_read_wstr(hproc, remote_txt, snap->name, BRIDGE_NAME_MAX);
				if (snap->name[0]) {
					snap->has_name = true;
				}
			}
			VirtualFreeEx(hproc, remote, 0, MEM_RELEASE);
		}
		CloseHandle(hproc);
	}
	return true;
}

static bool enrich_trackbar(HWND hwnd, bridge_snapshot_t *snap) {
	snprintf(snap->role, sizeof(snap->role), "%s", "SLIDER");
	bridge_snapshot_add_state(snap, "FOCUSABLE");
	wchar_t raw_txt[BRIDGE_NAME_MAX];
	get_window_text_safe(hwnd, raw_txt, BRIDGE_NAME_MAX);
	if (!raw_txt[0]) {
		HWND prev = GetWindow(hwnd, GW_HWNDPREV);
		if (prev && IsWindow(prev)) {
			char pcls[BRIDGE_CLASS_MAX];
			normalize_cls_w(prev, pcls, sizeof(pcls));
			if (strcmp(pcls, "Static") == 0) {
				get_window_text_safe(prev, raw_txt, BRIDGE_NAME_MAX);
			}
		}
	}
	if (raw_txt[0]) {
		wchar_t sc[BRIDGE_SHORTCUT_MAX];
		strip_mnemonic_and_extract_shortcut(raw_txt, snap->name, BRIDGE_NAME_MAX, sc, BRIDGE_SHORTCUT_MAX);
		snap->has_name = snap->name[0] != L'\0';
		if (sc[0]) {
			wcsncpy(snap->shortcut, sc, BRIDGE_SHORTCUT_MAX - 1);
			snap->shortcut[BRIDGE_SHORTCUT_MAX - 1] = L'\0';
			snap->has_shortcut = true;
		}
	}
	LRESULT pos = 0;
	LRESULT rmin = 0;
	LRESULT rmax = 100;
	send_msg_timeout(hwnd, TBM_GETPOS, 0, 0, &pos);
	send_msg_timeout(hwnd, TBM_GETRANGEMIN, 0, 0, &rmin);
	send_msg_timeout(hwnd, TBM_GETRANGEMAX, 0, 0, &rmax);
	if (rmax > rmin) {
		long pct = (long)(((pos - rmin) * 100) / (rmax - rmin));
		_snwprintf(snap->value, BRIDGE_VALUE_MAX, L"%ld%%", pct);
	} else {
		_snwprintf(snap->value, BRIDGE_VALUE_MAX, L"%ld", (long)pos);
	}
	snap->value[BRIDGE_VALUE_MAX - 1] = L'\0';
	snap->has_value = true;
	return true;
}

static bool enrich_updown(HWND hwnd, bridge_snapshot_t *snap) {
	snprintf(snap->role, sizeof(snap->role), "%s", "SPINBUTTON");
	bridge_snapshot_add_state(snap, "FOCUSABLE");
	HANDLE hproc = NULL;
	(void)is_wow64_hwnd(hwnd, &hproc);
	int pos = 0;
	if (hproc) {
		void *remote = VirtualAllocEx(hproc, NULL, sizeof(BOOL), MEM_COMMIT, PAGE_READWRITE);
		if (remote) {
			LRESULT res = 0;
			if (send_msg_timeout(hwnd, UDM_GETPOS32, 0, (LPARAM)remote, &res)) {
				BOOL err = TRUE;
				if (ReadProcessMemory(hproc, remote, &err, sizeof(err), NULL) && !err) {
					pos = (int)res;
				}
			}
			VirtualFreeEx(hproc, remote, 0, MEM_RELEASE);
		}
		CloseHandle(hproc);
	}
	_snwprintf(snap->value, BRIDGE_VALUE_MAX, L"%d", pos);
	snap->value[BRIDGE_VALUE_MAX - 1] = L'\0';
	snap->has_value = true;
	return true;
}

static bool enrich_statusbar(HWND hwnd, LONG child_id, bridge_snapshot_t *snap) {
	LRESULT nparts = 0;
	send_msg_timeout(hwnd, SB_GETPARTS, 0, 0, &nparts);
	if (nparts <= 0) {
		nparts = 1;
	}
	if (nparts > 16) {
		nparts = 16;
	}
	wchar_t parts[16][256];
	memset(parts, 0, sizeof(parts));
	HANDLE hproc = NULL;
	(void)is_wow64_hwnd(hwnd, &hproc);
	if (hproc) {
		/* SB_GETTEXTW copies a part's whole text with no bound, so the buffer is sized for the longest part */
		WORD part_len[16];
		size_t max_len = 0;
		for (int i = 0; i < (int)nparts; ++i) {
			LRESULT len_res = 0;
			part_len[i] = send_msg_timeout(hwnd, SB_GETTEXTLENGTHW, (WPARAM)i, 0, &len_res) ? LOWORD(len_res) : 0;
			if (part_len[i] > max_len) {
				max_len = part_len[i];
			}
		}
		void *remote = (max_len > 0)
			? VirtualAllocEx(hproc, NULL, (max_len + 1) * sizeof(wchar_t), MEM_COMMIT, PAGE_READWRITE)
			: NULL;
		if (remote) {
			for (int i = 0; i < (int)nparts; ++i) {
				if (part_len[i] > 0 && send_msg_timeout(hwnd, SB_GETTEXTW, (WPARAM)i, (LPARAM)remote, NULL)) {
					win32_remote_read_wstr(hproc, remote, parts[i], 256);
				}
			}
			VirtualFreeEx(hproc, remote, 0, MEM_RELEASE);
		}
		CloseHandle(hproc);
	}
	if (child_id <= 0) {
		snprintf(snap->role, sizeof(snap->role), "%s", "STATUSBAR");
		wchar_t joined[BRIDGE_VALUE_MAX];
		joined[0] = L'\0';
		for (int i = 0; i < (int)nparts; ++i) {
			if (parts[i][0]) {
				if (joined[0]) {
					wcsncat(joined, L" ", BRIDGE_VALUE_MAX - wcslen(joined) - 1);
				}
				wcsncat(joined, parts[i], BRIDGE_VALUE_MAX - wcslen(joined) - 1);
			}
		}
		if (joined[0]) {
			wcsncpy(snap->value, joined, BRIDGE_VALUE_MAX - 1);
			snap->value[BRIDGE_VALUE_MAX - 1] = L'\0';
			snap->has_value = true;
		}
		return true;
	}
	int idx = (int)(child_id - 1);
	if (idx >= (int)nparts) {
		return false;
	}
	snprintf(snap->role, sizeof(snap->role), "%s", "STATICTEXT");
	set_container_parent_id(hwnd, snap);
	if (parts[idx][0]) {
		wcsncpy(snap->name, parts[idx], BRIDGE_NAME_MAX - 1);
		snap->name[BRIDGE_NAME_MAX - 1] = L'\0';
		snap->has_name = true;
	}
	return true;
}

static bool enrich_progress(HWND hwnd, bridge_snapshot_t *snap) {
	snprintf(snap->role, sizeof(snap->role), "%s", "PROGRESSBAR");
	LRESULT pos = 0;
	send_msg_timeout(hwnd, PBM_GETPOS, 0, 0, &pos);
	int rmin = 0;
	int rmax = 100;
	HANDLE hproc = NULL;
	(void)is_wow64_hwnd(hwnd, &hproc);
	if (hproc) {
		void *remote = VirtualAllocEx(hproc, NULL, sizeof(PBRANGE), MEM_COMMIT, PAGE_READWRITE);
		if (remote) {
			PBRANGE pr = {0, 100};
			if (send_msg_timeout(hwnd, PBM_GETRANGE, FALSE, (LPARAM)remote, NULL) &&
				ReadProcessMemory(hproc, remote, &pr, sizeof(pr), NULL)) {
				rmin = pr.iLow;
				rmax = pr.iHigh;
			}
			VirtualFreeEx(hproc, remote, 0, MEM_RELEASE);
		}
		CloseHandle(hproc);
	}
	int pct = (rmax > rmin) ? (int)(((pos - rmin) * 100) / (rmax - rmin)) : (int)pos;
	if (pct < 0) {
		pct = 0;
	}
	if (pct > 100) {
		pct = 100;
	}
	_snwprintf(snap->value, BRIDGE_VALUE_MAX, L"%d%%", pct);
	snap->value[BRIDGE_VALUE_MAX - 1] = L'\0';
	snap->has_value = true;
	return true;
}

static bool enrich_dialog(HWND hwnd, bridge_snapshot_t *snap) {
	snprintf(snap->role, sizeof(snap->role), "%s", "DIALOG");
	get_window_text_safe(hwnd, snap->name, BRIDGE_NAME_MAX);
	if (snap->name[0]) {
		snap->has_name = true;
	}
	return true;
}

static bool enrich_popup_menu(HWND hwnd, bridge_snapshot_t *snap) {
	snprintf(snap->role, sizeof(snap->role), "%s", "POPUPMENU");
	get_window_text_safe(hwnd, snap->name, BRIDGE_NAME_MAX);
	if (snap->name[0]) {
		snap->has_name = true;
	}
	return true;
}

bool win32_enrich_snapshot(HWND hwnd, LONG obj_id, LONG child_id, uint64_t htree_item, bridge_snapshot_t *snap) {
	if (!hwnd || !IsWindow(hwnd) || !snap) {
		return false;
	}
	bridge_cached_obj_t *cached = obj_cache_upsert_win32(hwnd, obj_id, child_id, htree_item);
	if (!cached) {
		return false;
	}
	bridge_snapshot_init(snap, hwnd, cached->id);
	snprintf(snap->api, sizeof(snap->api), "%s", "win32");
	set_parent_id_from_hwnd(hwnd, snap);
	add_base_hwnd_states(hwnd, snap);
	set_hwnd_rect(hwnd, snap);

	const char *cls = snap->window_class_name;
	if (strcmp(cls, "Button") == 0) {
		return enrich_button(hwnd, snap);
	}
	if (strcmp(cls, "Static") == 0) {
		return enrich_static(hwnd, snap);
	}
	if (_stricmp(cls, "Edit") == 0 || _stricmp(cls, "RICHEDIT50W") == 0 ||
		_stricmp(cls, "RichEdit20W") == 0 || _stricmp(cls, "RichEdit20A") == 0 ||
		_stricmp(cls, "RichEdit") == 0) {
		return enrich_edit(hwnd, snap);
	}
	if (strcmp(cls, "ListBox") == 0 || strcmp(cls, "ComboLBox") == 0) {
		return enrich_listbox(hwnd, child_id, snap);
	}
	if (strcmp(cls, "ComboBox") == 0) {
		return enrich_combobox(hwnd, snap);
	}
	if (strcmp(cls, "SysTabControl32") == 0) {
		return enrich_tab(hwnd, child_id, snap);
	}
	if (strcmp(cls, "SysTreeView32") == 0) {
		return enrich_treeview(hwnd, htree_item, snap);
	}
	if (strcmp(cls, "SysListView32") == 0) {
		return enrich_listview(hwnd, child_id, snap);
	}
	if (strcmp(cls, "SysHeader32") == 0) {
		return enrich_header(hwnd, child_id, snap);
	}
	if (strcmp(cls, "msctls_trackbar32") == 0) {
		return enrich_trackbar(hwnd, snap);
	}
	if (strcmp(cls, "msctls_updown32") == 0) {
		return enrich_updown(hwnd, snap);
	}
	if (strcmp(cls, "msctls_statusbar32") == 0) {
		return enrich_statusbar(hwnd, child_id, snap);
	}
	if (strcmp(cls, "msctls_progress32") == 0) {
		return enrich_progress(hwnd, snap);
	}
	if (strcmp(cls, "#32770") == 0) {
		return enrich_dialog(hwnd, snap);
	}
	if (strcmp(cls, "#32768") == 0) {
		return enrich_popup_menu(hwnd, snap);
	}
	return false;
}

static HWND first_usable_child(HWND parent) {
	HWND ch = GetWindow(parent, GW_CHILD);
	while (ch && !IsWindowVisible(ch)) {
		ch = GetWindow(ch, GW_HWNDNEXT);
	}
	return ch;
}

static HWND last_usable_child(HWND parent) {
	HWND ch = GetWindow(parent, GW_CHILD);
	if (!ch) {
		return NULL;
	}
	HWND last = ch;
	while ((ch = GetWindow(last, GW_HWNDNEXT)) != NULL) {
		last = ch;
	}
	while (last && !IsWindowVisible(last)) {
		last = GetWindow(last, GW_HWNDPREV);
	}
	return last;
}

bool win32_navigate(const bridge_cached_obj_t *obj, const char *direction, bridge_snapshot_t *out_snap) {
	if (!obj || !direction || !out_snap || !obj->hwnd || !IsWindow(obj->hwnd)) {
		return false;
	}
	HWND hwnd = obj->hwnd;
	char cls[BRIDGE_CLASS_MAX];
	normalize_cls_w(hwnd, cls, sizeof(cls));

	/* Virtual item navigation inside TreeView */
	if (strcmp(cls, "SysTreeView32") == 0) {
		if (obj->htree_item == 0) {
			if (strcmp(direction, "firstChild") == 0 || strcmp(direction, "simpleFirstChild") == 0) {
				LRESULT root = 0;
				if (send_msg_timeout(hwnd, TVM_GETNEXTITEM, TVGN_ROOT, 0, &root) && root) {
					return win32_enrich_snapshot(hwnd, OBJID_CLIENT, 0, (uint64_t)(uintptr_t)root, out_snap);
				}
				return false;
			}
		} else {
			uint64_t target = 0;
			if (strcmp(direction, "parent") == 0 || strcmp(direction, "simpleParent") == 0) {
				LRESULT par = 0;
				send_msg_timeout(hwnd, TVM_GETNEXTITEM, TVGN_PARENT, (LPARAM)(uintptr_t)obj->htree_item, &par);
				return win32_enrich_snapshot(hwnd, OBJID_CLIENT, 0, (uint64_t)(uintptr_t)par, out_snap);
			}
			if (strcmp(direction, "firstChild") == 0 || strcmp(direction, "simpleFirstChild") == 0) {
				LRESULT ch = 0;
				send_msg_timeout(hwnd, TVM_GETNEXTITEM, TVGN_CHILD, (LPARAM)(uintptr_t)obj->htree_item, &ch);
				target = (uint64_t)(uintptr_t)ch;
			} else if (strcmp(direction, "next") == 0 || strcmp(direction, "simpleNext") == 0) {
				LRESULT nx = 0;
				send_msg_timeout(hwnd, TVM_GETNEXTITEM, TVGN_NEXT, (LPARAM)(uintptr_t)obj->htree_item, &nx);
				target = (uint64_t)(uintptr_t)nx;
			} else if (strcmp(direction, "previous") == 0 || strcmp(direction, "simplePrevious") == 0) {
				LRESULT pv = 0;
				send_msg_timeout(hwnd, TVM_GETNEXTITEM, TVGN_PREVIOUS, (LPARAM)(uintptr_t)obj->htree_item, &pv);
				target = (uint64_t)(uintptr_t)pv;
			}
			if (target) {
				return win32_enrich_snapshot(hwnd, OBJID_CLIENT, 0, target, out_snap);
			}
			return false;
		}
	}

	/* Virtual item navigation inside ListBox, SysTabControl32, SysListView32, SysHeader32, StatusBar */
	LONG virtual_count = 0;
	if (strcmp(cls, "ListBox") == 0 || strcmp(cls, "ComboLBox") == 0) {
		LRESULT cnt = 0;
		send_msg_timeout(hwnd, LB_GETCOUNT, 0, 0, &cnt);
		virtual_count = (LONG)cnt;
	} else if (strcmp(cls, "SysTabControl32") == 0) {
		LRESULT cnt = 0;
		send_msg_timeout(hwnd, TCM_GETITEMCOUNT, 0, 0, &cnt);
		virtual_count = (LONG)cnt;
	} else if (strcmp(cls, "SysListView32") == 0) {
		LRESULT cnt = 0;
		send_msg_timeout(hwnd, LVM_GETITEMCOUNT, 0, 0, &cnt);
		virtual_count = (LONG)cnt;
	} else if (strcmp(cls, "SysHeader32") == 0) {
		LRESULT cnt = 0;
		send_msg_timeout(hwnd, HDM_GETITEMCOUNT, 0, 0, &cnt);
		virtual_count = (LONG)cnt;
	} else if (strcmp(cls, "msctls_statusbar32") == 0) {
		LRESULT cnt = 0;
		send_msg_timeout(hwnd, SB_GETPARTS, 0, 0, &cnt);
		virtual_count = (LONG)cnt;
	}

	if (virtual_count > 0) {
		if (obj->child_id <= 0) {
			if (strcmp(direction, "firstChild") == 0 || strcmp(direction, "simpleFirstChild") == 0) {
				return win32_enrich_snapshot(hwnd, OBJID_CLIENT, 1, 0, out_snap);
			}
			if (strcmp(direction, "lastChild") == 0) {
				return win32_enrich_snapshot(hwnd, OBJID_CLIENT, virtual_count, 0, out_snap);
			}
		} else {
			if (strcmp(direction, "parent") == 0 || strcmp(direction, "simpleParent") == 0) {
				return win32_enrich_snapshot(hwnd, OBJID_CLIENT, 0, 0, out_snap);
			}
			if ((strcmp(direction, "next") == 0 || strcmp(direction, "simpleNext") == 0) &&
				obj->child_id < virtual_count) {
				return win32_enrich_snapshot(hwnd, OBJID_CLIENT, obj->child_id + 1, 0, out_snap);
			}
			if ((strcmp(direction, "previous") == 0 || strcmp(direction, "simplePrevious") == 0) &&
				obj->child_id > 1) {
				return win32_enrich_snapshot(hwnd, OBJID_CLIENT, obj->child_id - 1, 0, out_snap);
			}
			return false;
		}
	}

	/* Standard HWND tree navigation */
	HWND target = NULL;
	if (strcmp(direction, "parent") == 0 || strcmp(direction, "simpleParent") == 0) {
		HWND par = GetAncestor(hwnd, GA_PARENT);
		if (!par || par == GetDesktopWindow()) {
			return false;
		}
		target = par;
	} else if (strcmp(direction, "firstChild") == 0 || strcmp(direction, "simpleFirstChild") == 0) {
		target = first_usable_child(hwnd);
	} else if (strcmp(direction, "lastChild") == 0) {
		target = last_usable_child(hwnd);
	} else if (strcmp(direction, "next") == 0 || strcmp(direction, "simpleNext") == 0) {
		target = GetWindow(hwnd, GW_HWNDNEXT);
		while (target && !IsWindowVisible(target)) {
			target = GetWindow(target, GW_HWNDNEXT);
		}
	} else if (strcmp(direction, "previous") == 0 || strcmp(direction, "simplePrevious") == 0) {
		target = GetWindow(hwnd, GW_HWNDPREV);
		while (target && !IsWindowVisible(target)) {
			target = GetWindow(target, GW_HWNDPREV);
		}
	}
	if (!target) {
		return false;
	}
	return bridge_resolve_hwnd_snapshot(target, OBJID_CLIENT, 0, out_snap);
}

bool win32_do_action(const bridge_cached_obj_t *obj, int32_t action_index, const char *action_name) {
	(void)action_index;
	(void)action_name;
	if (!obj || !obj->hwnd || !IsWindow(obj->hwnd)) {
		return false;
	}
	HWND hwnd = obj->hwnd;
	char cls[BRIDGE_CLASS_MAX];
	normalize_cls_w(hwnd, cls, sizeof(cls));
	if (strcmp(cls, "Button") == 0) {
		return send_msg_timeout(hwnd, BM_CLICK, 0, 0, NULL);
	}
	if (strcmp(cls, "ComboBox") == 0) {
		LRESULT dropped = 0;
		send_msg_timeout(hwnd, CB_GETDROPPEDSTATE, 0, 0, &dropped);
		return send_msg_timeout(hwnd, CB_SHOWDROPDOWN, dropped ? FALSE : TRUE, 0, NULL);
	}
	if ((strcmp(cls, "ListBox") == 0 || strcmp(cls, "ComboLBox") == 0) && obj->child_id > 0) {
		int idx = (int)(obj->child_id - 1);
		LONG_PTR style = GetWindowLongPtrW(hwnd, GWL_STYLE);
		if (style & (LBS_MULTIPLESEL | LBS_EXTENDEDSEL)) {
			return send_msg_timeout(hwnd, LB_SETSEL, TRUE, (LPARAM)idx, NULL);
		}
		return send_msg_timeout(hwnd, LB_SETCURSEL, (WPARAM)idx, 0, NULL);
	}
	if (strcmp(cls, "SysTabControl32") == 0 && obj->child_id > 0) {
		int idx = (int)(obj->child_id - 1);
		send_msg_timeout(hwnd, TCM_SETCURFOCUS, (WPARAM)idx, 0, NULL);
		return send_msg_timeout(hwnd, TCM_SETCURSEL, (WPARAM)idx, 0, NULL);
	}
	if (strcmp(cls, "SysTreeView32") == 0 && obj->htree_item != 0) {
		return send_msg_timeout(hwnd, TVM_EXPAND, TVE_TOGGLE, (LPARAM)(uintptr_t)obj->htree_item, NULL);
	}
	if (strcmp(cls, "SysListView32") == 0 && obj->child_id > 0) {
		int idx = (int)(obj->child_id - 1);
		HANDLE hproc = NULL;
		bool wow64 = is_wow64_hwnd(hwnd, &hproc);
		bool ok = false;
		if (hproc) {
			SIZE_T sz = wow64 ? sizeof(LVITEMW_32) : sizeof(LVITEMW_64);
			void *remote = VirtualAllocEx(hproc, NULL, sz, MEM_COMMIT, PAGE_READWRITE);
			if (remote) {
				if (wow64) {
					LVITEMW_32 lv;
					memset(&lv, 0, sizeof(lv));
					lv.stateMask = LVIS_SELECTED | LVIS_FOCUSED;
					lv.state = LVIS_SELECTED | LVIS_FOCUSED;
					if (WriteProcessMemory(hproc, remote, &lv, sizeof(lv), NULL)) {
						ok = send_msg_timeout(hwnd, LVM_SETITEMSTATE, (WPARAM)idx, (LPARAM)remote, NULL);
					}
				} else {
					LVITEMW_64 lv;
					memset(&lv, 0, sizeof(lv));
					lv.stateMask = LVIS_SELECTED | LVIS_FOCUSED;
					lv.state = LVIS_SELECTED | LVIS_FOCUSED;
					if (WriteProcessMemory(hproc, remote, &lv, sizeof(lv), NULL)) {
						ok = send_msg_timeout(hwnd, LVM_SETITEMSTATE, (WPARAM)idx, (LPARAM)remote, NULL);
					}
				}
				VirtualFreeEx(hproc, remote, 0, MEM_RELEASE);
			}
			CloseHandle(hproc);
		}
		return ok;
	}
	return false;
}

bool win32_set_value(const bridge_cached_obj_t *obj, const wchar_t *value) {
	if (!obj || !value || !obj->hwnd || !IsWindow(obj->hwnd)) {
		return false;
	}
	HWND hwnd = obj->hwnd;
	char cls[BRIDGE_CLASS_MAX];
	normalize_cls_w(hwnd, cls, sizeof(cls));
	if (_stricmp(cls, "Edit") == 0 || _stricmp(cls, "RICHEDIT50W") == 0 ||
		_stricmp(cls, "RichEdit20W") == 0 || _stricmp(cls, "RichEdit20A") == 0 ||
		_stricmp(cls, "RichEdit") == 0) {
		if (GetWindowLongPtrW(hwnd, GWL_STYLE) & ES_READONLY) {
			return false;
		}
		return send_msg_timeout(hwnd, WM_SETTEXT, 0, (LPARAM)value, NULL);
	}
	if (strcmp(cls, "msctls_trackbar32") == 0) {
		long v = wcstol(value, NULL, 10);
		return send_msg_timeout(hwnd, TBM_SETPOS, TRUE, (LPARAM)v, NULL);
	}
	if (strcmp(cls, "msctls_updown32") == 0) {
		long v = wcstol(value, NULL, 10);
		return send_msg_timeout(hwnd, UDM_SETPOS32, 0, (LPARAM)v, NULL);
	}
	return false;
}

bool win32_set_focus(const bridge_cached_obj_t *obj) {
	if (!obj || !obj->hwnd || !IsWindow(obj->hwnd)) {
		return false;
	}
	HWND hwnd = obj->hwnd;
	char cls[BRIDGE_CLASS_MAX];
	normalize_cls_w(hwnd, cls, sizeof(cls));
	if (strcmp(cls, "SysTreeView32") == 0 && obj->htree_item != 0) {
		send_msg_timeout(hwnd, TVM_SELECTITEM, TVGN_CARET, (LPARAM)(uintptr_t)obj->htree_item, NULL);
	} else if ((strcmp(cls, "ListBox") == 0 || strcmp(cls, "ComboLBox") == 0) && obj->child_id > 0) {
		send_msg_timeout(hwnd, LB_SETCURSEL, (WPARAM)(obj->child_id - 1), 0, NULL);
	} else if (strcmp(cls, "SysTabControl32") == 0 && obj->child_id > 0) {
		send_msg_timeout(hwnd, TCM_SETCURSEL, (WPARAM)(obj->child_id - 1), 0, NULL);
	}
	DWORD target_tid = GetWindowThreadProcessId(hwnd, NULL);
	DWORD self_tid = GetCurrentThreadId();
	if (target_tid && target_tid != self_tid) {
		AttachThreadInput(self_tid, target_tid, TRUE);
		SetFocus(hwnd);
		AttachThreadInput(self_tid, target_tid, FALSE);
	} else {
		SetFocus(hwnd);
	}
	return true;
}

bool win32_hit_test(HWND hwnd, int32_t x, int32_t y, bridge_snapshot_t *out_snap) {
	if (!hwnd || !IsWindow(hwnd) || !out_snap) {
		return false;
	}
	char cls[BRIDGE_CLASS_MAX];
	normalize_cls_w(hwnd, cls, sizeof(cls));
	if (strcmp(cls, "ListBox") == 0 || strcmp(cls, "ComboLBox") == 0) {
		POINT pt = {x, y};
		if (ScreenToClient(hwnd, &pt)) {
			LRESULT res = 0;
			if (send_msg_timeout(hwnd, LB_ITEMFROMPOINT, 0, MAKELPARAM(pt.x, pt.y), &res) && HIWORD(res) == 0) {
				return win32_enrich_snapshot(hwnd, OBJID_CLIENT, (LONG)LOWORD(res) + 1, 0, out_snap);
			}
		}
	}
	return win32_enrich_snapshot(hwnd, OBJID_CLIENT, 0, 0, out_snap);
}

bool win32_get_focused_in_hwnd(HWND hwnd, bridge_snapshot_t *out_snap) {
	if (!hwnd || !IsWindow(hwnd) || !out_snap) {
		return false;
	}
	char cls[BRIDGE_CLASS_MAX];
	normalize_cls_w(hwnd, cls, sizeof(cls));
	if (strcmp(cls, "ListBox") == 0 || strcmp(cls, "ComboLBox") == 0) {
		LONG_PTR style = GetWindowLongPtrW(hwnd, GWL_STYLE);
		UINT msg = (style & (LBS_MULTIPLESEL | LBS_EXTENDEDSEL)) ? LB_GETCARETINDEX : LB_GETCURSEL;
		LRESULT cur = -1;
		if (send_msg_timeout(hwnd, msg, 0, 0, &cur) && cur >= 0) {
			return win32_enrich_snapshot(hwnd, OBJID_CLIENT, (LONG)cur + 1, 0, out_snap);
		}
	} else if (strcmp(cls, "SysTabControl32") == 0) {
		LRESULT cur = -1;
		if (send_msg_timeout(hwnd, TCM_GETCURSEL, 0, 0, &cur) && cur >= 0) {
			return win32_enrich_snapshot(hwnd, OBJID_CLIENT, (LONG)cur + 1, 0, out_snap);
		}
	} else if (strcmp(cls, "SysTreeView32") == 0) {
		LRESULT caret = 0;
		if (send_msg_timeout(hwnd, TVM_GETNEXTITEM, TVGN_CARET, 0, &caret) && caret) {
			return win32_enrich_snapshot(hwnd, OBJID_CLIENT, 0, (uint64_t)(uintptr_t)caret, out_snap);
		}
	} else if (strcmp(cls, "SysListView32") == 0) {
		LRESULT sel = -1;
		send_msg_timeout(hwnd, LVM_GETNEXTITEM, (WPARAM)-1, LVNI_FOCUSED, &sel);
		if (sel < 0) {
			send_msg_timeout(hwnd, LVM_GETNEXTITEM, (WPARAM)-1, LVNI_SELECTED, &sel);
		}
		if (sel >= 0) {
			return win32_enrich_snapshot(hwnd, OBJID_CLIENT, (LONG)sel + 1, 0, out_snap);
		}
	}
	return win32_enrich_snapshot(hwnd, OBJID_CLIENT, 0, 0, out_snap);
}
