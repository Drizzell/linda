#include "bridge.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifndef EM_EXGETSEL
#define EM_EXGETSEL (WM_USER + 52)
#endif
#ifndef EM_EXLINEFROMCHAR
#define EM_EXLINEFROMCHAR (WM_USER + 54)
#endif
#ifndef EM_EXSETSEL
#define EM_EXSETSEL (WM_USER + 55)
#endif
#ifndef EM_GETCHARFORMAT
#define EM_GETCHARFORMAT (WM_USER + 58)
#endif
#ifndef EM_GETTEXTRANGE
#define EM_GETTEXTRANGE (WM_USER + 75)
#endif
#ifndef EM_GETTEXTLENGTHEX
#define EM_GETTEXTLENGTHEX (WM_USER + 95)
#endif

#ifndef GTL_NUMCHARS
#define GTL_NUMCHARS 8
#endif
#ifndef SCF_SELECTION
#define SCF_SELECTION 0x0001
#endif

typedef struct {
	LONG cpMin;
	LONG cpMax;
} LINDA_CHARRANGE;

typedef struct {
	LINDA_CHARRANGE chrg;
	uint32_t lpstrText;
} LINDA_TEXTRANGEW_32;

typedef struct {
	LINDA_CHARRANGE chrg;
	uint64_t lpstrText;
} LINDA_TEXTRANGEW_64;

typedef struct {
	DWORD flags;
	UINT codepage;
} LINDA_GETTEXTLENGTHEX;

/* IA2Text COM vtable */
typedef struct LindaIAccessibleTextVtbl {
	HRESULT(STDMETHODCALLTYPE *QueryInterface)(void *This, REFIID riid, void **ppvObject);
	ULONG(STDMETHODCALLTYPE *AddRef)(void *This);
	ULONG(STDMETHODCALLTYPE *Release)(void *This);
	HRESULT(STDMETHODCALLTYPE *addSelection)(void *This, long startOffset, long endOffset);
	HRESULT(STDMETHODCALLTYPE *get_attributes)(
		void *This, long offset, long *startOffset, long *endOffset, BSTR *textAttributes
	);
	HRESULT(STDMETHODCALLTYPE *get_caretOffset)(void *This, long *offset);
	HRESULT(STDMETHODCALLTYPE *get_characterExtents)(
		void *This, long offset, long coordType, long *x, long *y, long *width, long *height
	);
	HRESULT(STDMETHODCALLTYPE *get_nSelections)(void *This, long *nSelections);
	HRESULT(STDMETHODCALLTYPE *get_offsetAtPoint)(void *This, long x, long y, long coordType, long *offset);
	HRESULT(STDMETHODCALLTYPE *get_selection)(
		void *This, long selectionIndex, long *startOffset, long *endOffset
	);
	HRESULT(STDMETHODCALLTYPE *get_text)(void *This, long startOffset, long endOffset, BSTR *text);
	HRESULT(STDMETHODCALLTYPE *get_textBeforeOffset)(
		void *This, long offset, long boundaryType, long *startOffset, long *endOffset, BSTR *text
	);
	HRESULT(STDMETHODCALLTYPE *get_textAfterOffset)(
		void *This, long offset, long boundaryType, long *startOffset, long *endOffset, BSTR *text
	);
	HRESULT(STDMETHODCALLTYPE *get_textAtOffset)(
		void *This, long offset, long boundaryType, long *startOffset, long *endOffset, BSTR *text
	);
	HRESULT(STDMETHODCALLTYPE *removeSelection)(void *This, long selectionIndex);
	HRESULT(STDMETHODCALLTYPE *setCaretOffset)(void *This, long offset);
	HRESULT(STDMETHODCALLTYPE *setSelection)(void *This, long selectionIndex, long startOffset, long endOffset);
	HRESULT(STDMETHODCALLTYPE *get_nCharacters)(void *This, long *nCharacters);
	HRESULT(STDMETHODCALLTYPE *scrollSubstringTo)(void *This, long startIndex, long endIndex, long scrollType);
	HRESULT(STDMETHODCALLTYPE *scrollSubstringToPoint)(
		void *This, long startIndex, long endIndex, long coordinateType, long x, long y
	);
	HRESULT(STDMETHODCALLTYPE *get_newText)(void *This, void *newText);
	HRESULT(STDMETHODCALLTYPE *get_oldText)(void *This, void *oldText);
} LindaIAccessibleTextVtbl;

typedef struct {
	const LindaIAccessibleTextVtbl *lpVtbl;
} LindaIAccessibleText;

typedef struct LindaIAccessibleEditableTextVtbl {
	HRESULT(STDMETHODCALLTYPE *QueryInterface)(void *This, REFIID riid, void **ppvObject);
	ULONG(STDMETHODCALLTYPE *AddRef)(void *This);
	ULONG(STDMETHODCALLTYPE *Release)(void *This);
	HRESULT(STDMETHODCALLTYPE *copyText)(void *This, long startOffset, long endOffset);
	HRESULT(STDMETHODCALLTYPE *deleteText)(void *This, long startOffset, long endOffset);
	HRESULT(STDMETHODCALLTYPE *insertText)(void *This, long offset, BSTR *text);
	HRESULT(STDMETHODCALLTYPE *cutText)(void *This, long startOffset, long endOffset);
	HRESULT(STDMETHODCALLTYPE *pasteText)(void *This, long offset);
	HRESULT(STDMETHODCALLTYPE *replaceText)(void *This, long startOffset, long endOffset, BSTR *text);
	HRESULT(STDMETHODCALLTYPE *setAttributes)(void *This, long startOffset, long endOffset, BSTR *attributes);
} LindaIAccessibleEditableTextVtbl;

typedef struct {
	const LindaIAccessibleEditableTextVtbl *lpVtbl;
} LindaIAccessibleEditableText;

static bool send_edit_msg(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp, LRESULT *out_res) {
	DWORD_PTR res = 0;
	LRESULT ok = SendMessageTimeoutW(hwnd, msg, wp, lp, SMTO_ABORTIFHUNG | SMTO_BLOCK, 300, &res);
	if (out_res) {
		*out_res = (LRESULT)res;
	}
	return ok != 0;
}

static bool is_richedit_cls(const char *cls) {
	return _stricmp(cls, "RICHEDIT50W") == 0 ||
		_stricmp(cls, "RichEdit20W") == 0 ||
		_stricmp(cls, "RichEdit20A") == 0 ||
		_stricmp(cls, "RichEdit") == 0;
}

static bool is_edit_cls(const char *cls) {
	return _stricmp(cls, "Edit") == 0;
}

static void get_cls(HWND hwnd, char *out, size_t cap) {
	wchar_t raw[128];
	raw[0] = L'\0';
	if (hwnd && IsWindow(hwnd)) {
		GetClassNameW(hwnd, raw, (int)(sizeof(raw) / sizeof(raw[0])));
	}
	bridge_normalize_class_name(raw, out, cap);
}

static int64_t edit_get_story_length(HWND hwnd, bool richedit) {
	if (richedit) {
		DWORD pid = 0;
		GetWindowThreadProcessId(hwnd, &pid);
		HANDLE hproc = pid ? OpenProcess(PROCESS_VM_OPERATION | PROCESS_VM_WRITE, FALSE, pid) : NULL;
		if (hproc) {
			void *remote = VirtualAllocEx(hproc, NULL, sizeof(LINDA_GETTEXTLENGTHEX), MEM_COMMIT, PAGE_READWRITE);
			if (remote) {
				LINDA_GETTEXTLENGTHEX gtl = {GTL_NUMCHARS, 1200u};
				LRESULT res = -1;
				if (WriteProcessMemory(hproc, remote, &gtl, sizeof(gtl), NULL) &&
					send_edit_msg(hwnd, EM_GETTEXTLENGTHEX, (WPARAM)remote, 0, &res) && res >= 0) {
					VirtualFreeEx(hproc, remote, 0, MEM_RELEASE);
					CloseHandle(hproc);
					return (int64_t)res;
				}
				VirtualFreeEx(hproc, remote, 0, MEM_RELEASE);
			}
			CloseHandle(hproc);
		}
	}
	LRESULT len = 0;
	if (!send_edit_msg(hwnd, WM_GETTEXTLENGTH, 0, 0, &len) || len < 0) {
		return 0;
	}
	return (int64_t)len;
}

static wchar_t *edit_get_text_range(HWND hwnd, bool richedit, int64_t start, int64_t end, bool is_protected) {
	if (end <= start) {
		wchar_t *empty = (wchar_t *)calloc(1, sizeof(wchar_t));
		return empty;
	}
	int64_t story_len = edit_get_story_length(hwnd, richedit);
	if (start < 0) start = 0;
	if (end > story_len) end = story_len;
	if (end <= start) {
		wchar_t *empty = (wchar_t *)calloc(1, sizeof(wchar_t));
		return empty;
	}
	size_t count = (size_t)(end - start);
	if (count > 1048576u) {
		count = 1048576u;
	}
	if (is_protected) {
		wchar_t *masked = (wchar_t *)malloc((count + 1) * sizeof(wchar_t));
		if (masked) {
			for (size_t i = 0; i < count; ++i) {
				masked[i] = L'*';
			}
			masked[count] = L'\0';
		}
		return masked;
	}
	if (richedit) {
		DWORD pid = 0;
		GetWindowThreadProcessId(hwnd, &pid);
		bridge_proc_info_t pinfo;
		bool wow64 = bridge_get_proc_info(pid, &pinfo) && pinfo.is_wow64;
		HANDLE hproc = pid ? OpenProcess(PROCESS_VM_OPERATION | PROCESS_VM_READ | PROCESS_VM_WRITE, FALSE, pid) : NULL;
		if (hproc) {
			SIZE_T tr_sz = wow64 ? sizeof(LINDA_TEXTRANGEW_32) : sizeof(LINDA_TEXTRANGEW_64);
			SIZE_T buf_bytes = (count + 2) * sizeof(wchar_t);
			void *remote = VirtualAllocEx(hproc, NULL, tr_sz + buf_bytes, MEM_COMMIT, PAGE_READWRITE);
			if (remote) {
				void *remote_buf = (uint8_t *)remote + tr_sz;
				bool wrote = false;
				if (wow64) {
					if ((uintptr_t)remote_buf <= 0xFFFFFFFFULL) {
						LINDA_TEXTRANGEW_32 tr;
						tr.chrg.cpMin = (LONG)start;
						tr.chrg.cpMax = (LONG)(start + (int64_t)count);
						tr.lpstrText = (uint32_t)(uintptr_t)remote_buf;
						wrote = WriteProcessMemory(hproc, remote, &tr, sizeof(tr), NULL) != 0;
					}
				} else {
					LINDA_TEXTRANGEW_64 tr;
					tr.chrg.cpMin = (LONG)start;
					tr.chrg.cpMax = (LONG)(start + (int64_t)count);
					tr.lpstrText = (uint64_t)(uintptr_t)remote_buf;
					wrote = WriteProcessMemory(hproc, remote, &tr, sizeof(tr), NULL) != 0;
				}
				LRESULT copied = 0;
				wchar_t *out = NULL;
				if (wrote && send_edit_msg(hwnd, EM_GETTEXTRANGE, 0, (LPARAM)remote, &copied) && copied >= 0) {
					size_t cc = (size_t)copied;
					if (cc > count) cc = count;
					out = (wchar_t *)calloc(cc + 1, sizeof(wchar_t));
					if (out && cc > 0) {
						ReadProcessMemory(hproc, remote_buf, out, cc * sizeof(wchar_t), NULL);
						out[cc] = L'\0';
					}
				}
				VirtualFreeEx(hproc, remote, 0, MEM_RELEASE);
				CloseHandle(hproc);
				if (out) {
					return out;
				}
			} else {
				CloseHandle(hproc);
			}
		}
	}
	/* Standard Edit or fallback: WM_GETTEXT into caller-local buffer */
	LRESULT full_len = 0;
	send_edit_msg(hwnd, WM_GETTEXTLENGTH, 0, 0, &full_len);
	if (full_len <= 0) {
		return (wchar_t *)calloc(1, sizeof(wchar_t));
	}
	size_t fl = (size_t)full_len;
	if (fl > 2097152u) fl = 2097152u;
	wchar_t *full = (wchar_t *)calloc(fl + 2, sizeof(wchar_t));
	if (!full) {
		return NULL;
	}
	send_edit_msg(hwnd, WM_GETTEXT, (WPARAM)(fl + 1), (LPARAM)full, NULL);
	full[fl] = L'\0';
	size_t actual = wcslen(full);
	size_t s = (size_t)start;
	size_t e = (size_t)end;
	if (s > actual) s = actual;
	if (e > actual) e = actual;
	size_t out_cc = (e > s) ? (e - s) : 0;
	wchar_t *sub = (wchar_t *)calloc(out_cc + 1, sizeof(wchar_t));
	if (sub && out_cc > 0) {
		memcpy(sub, full + s, out_cc * sizeof(wchar_t));
		sub[out_cc] = L'\0';
	}
	free(full);
	return sub;
}

static bool edit_get_selection(HWND hwnd, bool richedit, int64_t *out_start, int64_t *out_end) {
	if (richedit) {
		DWORD pid = 0;
		GetWindowThreadProcessId(hwnd, &pid);
		HANDLE hproc = pid ? OpenProcess(PROCESS_VM_OPERATION | PROCESS_VM_READ, FALSE, pid) : NULL;
		if (hproc) {
			void *remote = VirtualAllocEx(hproc, NULL, sizeof(LINDA_CHARRANGE), MEM_COMMIT, PAGE_READWRITE);
			if (remote) {
				LINDA_CHARRANGE cr = {0, 0};
				if (send_edit_msg(hwnd, EM_EXGETSEL, 0, (LPARAM)remote, NULL) &&
					ReadProcessMemory(hproc, remote, &cr, sizeof(cr), NULL)) {
					*out_start = (int64_t)(cr.cpMin < cr.cpMax ? cr.cpMin : cr.cpMax);
					*out_end = (int64_t)(cr.cpMin < cr.cpMax ? cr.cpMax : cr.cpMin);
					VirtualFreeEx(hproc, remote, 0, MEM_RELEASE);
					CloseHandle(hproc);
					return true;
				}
				VirtualFreeEx(hproc, remote, 0, MEM_RELEASE);
			}
			CloseHandle(hproc);
		}
	}
	DWORD s = 0, e = 0;
	if (send_edit_msg(hwnd, EM_GETSEL, (WPARAM)&s, (LPARAM)&e, NULL)) {
		*out_start = (int64_t)(s <= e ? s : e);
		*out_end = (int64_t)(s <= e ? e : s);
		return true;
	}
	return false;
}

static bool edit_set_selection(HWND hwnd, bool richedit, int64_t start, int64_t end) {
	if (richedit) {
		DWORD pid = 0;
		GetWindowThreadProcessId(hwnd, &pid);
		HANDLE hproc = pid ? OpenProcess(PROCESS_VM_OPERATION | PROCESS_VM_WRITE, FALSE, pid) : NULL;
		if (hproc) {
			void *remote = VirtualAllocEx(hproc, NULL, sizeof(LINDA_CHARRANGE), MEM_COMMIT, PAGE_READWRITE);
			if (remote) {
				LINDA_CHARRANGE cr = {(LONG)start, (LONG)end};
				bool ok = WriteProcessMemory(hproc, remote, &cr, sizeof(cr), NULL) &&
					send_edit_msg(hwnd, EM_EXSETSEL, 0, (LPARAM)remote, NULL);
				VirtualFreeEx(hproc, remote, 0, MEM_RELEASE);
				CloseHandle(hproc);
				return ok;
			}
			CloseHandle(hproc);
		}
	}
	return send_edit_msg(hwnd, EM_SETSEL, (WPARAM)start, (LPARAM)end, NULL);
}

static void append_color_rgb(linda_json_buf_t *jb, const char *key, COLORREF cr, bool *first) {
	uint32_t r = (uint32_t)GetRValue(cr);
	uint32_t g = (uint32_t)GetGValue(cr);
	uint32_t b = (uint32_t)GetBValue(cr);
	char key_buf[64];
	if (!*first) {
		linda_json_buf_append_cstr(jb, ",");
	}
	snprintf(key_buf, sizeof(key_buf), "\"%s\":[", key);
	linda_json_buf_append_cstr(jb, key_buf);
	linda_json_buf_append_u64(jb, r);
	linda_json_buf_append_cstr(jb, ",");
	linda_json_buf_append_u64(jb, g);
	linda_json_buf_append_cstr(jb, ",");
	linda_json_buf_append_u64(jb, b);
	linda_json_buf_append_cstr(jb, "]");
	*first = false;
}

static bool handle_edit_op(
	const bridge_cached_obj_t *obj,
	const char *op,
	const linda_json_value_t *params,
	linda_json_buf_t *out_res,
	int32_t *out_err_code,
	char **out_err_msg
) {
	HWND hwnd = obj->hwnd;
	if (!hwnd || !IsWindow(hwnd)) {
		*out_err_code = 404;
		*out_err_msg = _strdup("Window gone");
		return false;
	}
	char cls[BRIDGE_CLASS_MAX];
	get_cls(hwnd, cls, sizeof(cls));
	bool richedit = is_richedit_cls(cls);
	bool prot = obj->is_password || bridge_is_hwnd_password(hwnd);
	LONG_PTR style = GetWindowLongPtrW(hwnd, GWL_STYLE);

	if (strcmp(op, "getCaps") == 0) {
		linda_json_buf_append_cstr(out_res, "{\"backend\":");
		linda_json_buf_append_str(out_res, richedit ? "richedit" : "edit");
		linda_json_buf_append_cstr(out_res, ",\"isProtected\":");
		linda_json_buf_append_bool(out_res, prot);
		linda_json_buf_append_cstr(out_res, ",\"isReadOnly\":");
		linda_json_buf_append_bool(out_res, (style & ES_READONLY) != 0);
		linda_json_buf_append_cstr(out_res, ",\"isMultiline\":");
		linda_json_buf_append_bool(out_res, (style & ES_MULTILINE) != 0);
		linda_json_buf_append_cstr(out_res, ",\"encoding\":\"utf_16_le\",\"supportsFormatting\":");
		linda_json_buf_append_bool(out_res, richedit);
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}
	if (strcmp(op, "getStoryLength") == 0) {
		int64_t len = edit_get_story_length(hwnd, richedit);
		linda_json_buf_append_cstr(out_res, "{\"length\":");
		linda_json_buf_append_i64(out_res, len);
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}
	if (strcmp(op, "getTextRange") == 0) {
		int64_t s = 0, e = 0;
		linda_json_as_i64(linda_json_obj_get(params, "start"), &s);
		linda_json_as_i64(linda_json_obj_get(params, "end"), &e);
		wchar_t *txt = edit_get_text_range(hwnd, richedit, s, e, prot);
		linda_json_buf_append_cstr(out_res, "{\"text\":");
		bridge_json_append_wstr(out_res, txt ? txt : L"");
		linda_json_buf_append_cstr(out_res, "}");
		free(txt);
		return true;
	}
	if (strcmp(op, "getCaret") == 0) {
		int64_t s = 0, e = 0;
		edit_get_selection(hwnd, richedit, &s, &e);
		/* Caret is at selection start/end; for collapsed selection s == e */
		linda_json_buf_append_cstr(out_res, "{\"offset\":");
		linda_json_buf_append_i64(out_res, e);
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}
	if (strcmp(op, "setCaret") == 0) {
		int64_t off = 0;
		linda_json_as_i64(linda_json_obj_get(params, "offset"), &off);
		bool ok = edit_set_selection(hwnd, richedit, off, off);
		linda_json_buf_append_cstr(out_res, "{\"ok\":");
		linda_json_buf_append_bool(out_res, ok);
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}
	if (strcmp(op, "getSelection") == 0) {
		int64_t s = 0, e = 0;
		edit_get_selection(hwnd, richedit, &s, &e);
		linda_json_buf_append_cstr(out_res, "{\"start\":");
		linda_json_buf_append_i64(out_res, s);
		linda_json_buf_append_cstr(out_res, ",\"end\":");
		linda_json_buf_append_i64(out_res, e);
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}
	if (strcmp(op, "setSelection") == 0) {
		int64_t s = 0, e = 0;
		linda_json_as_i64(linda_json_obj_get(params, "start"), &s);
		linda_json_as_i64(linda_json_obj_get(params, "end"), &e);
		bool ok = edit_set_selection(hwnd, richedit, s, e);
		linda_json_buf_append_cstr(out_res, "{\"ok\":");
		linda_json_buf_append_bool(out_res, ok);
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}
	if (strcmp(op, "getLineOffsets") == 0) {
		int64_t off = 0;
		linda_json_as_i64(linda_json_obj_get(params, "offset"), &off);
		int64_t story_len = edit_get_story_length(hwnd, richedit);
		if (off < 0) off = 0;
		LRESULT lcount = 1;
		send_edit_msg(hwnd, EM_GETLINECOUNT, 0, 0, &lcount);
		if (lcount < 1) lcount = 1;
		LRESULT lnum = 0;
		if (richedit) {
			send_edit_msg(hwnd, EM_EXLINEFROMCHAR, 0, (LPARAM)off, &lnum);
		} else {
			send_edit_msg(hwnd, EM_LINEFROMCHAR, (WPARAM)off, 0, &lnum);
		}
		if (lnum < 0) lnum = 0;
		if (lnum >= lcount) lnum = lcount - 1;
		LRESULT lstart = 0;
		send_edit_msg(hwnd, EM_LINEINDEX, (WPARAM)lnum, 0, &lstart);
		if (lstart < 0) lstart = 0;
		LRESULT llen = 0;
		send_edit_msg(hwnd, EM_LINELENGTH, (WPARAM)lstart, 0, &llen);
		int64_t lend = (int64_t)lstart + (int64_t)(llen > 0 ? llen : 0);
		if (lend <= off && off < story_len) {
			lend = off + 1;
		}
		/* Advance past trailing CR/LF belonging to this line */
		while (lend < story_len) {
			LRESULT nl_num = 0;
			if (richedit) {
				send_edit_msg(hwnd, EM_EXLINEFROMCHAR, 0, (LPARAM)lend, &nl_num);
			} else {
				send_edit_msg(hwnd, EM_LINEFROMCHAR, (WPARAM)lend, 0, &nl_num);
			}
			if (nl_num != lnum) {
				break;
			}
			++lend;
		}
		if (lend > story_len) lend = story_len;
		if (lend < lstart) lend = lstart;
		wchar_t *txt = edit_get_text_range(hwnd, richedit, (int64_t)lstart, lend, prot);
		linda_json_buf_append_cstr(out_res, "{\"start\":");
		linda_json_buf_append_i64(out_res, (int64_t)lstart);
		linda_json_buf_append_cstr(out_res, ",\"end\":");
		linda_json_buf_append_i64(out_res, lend);
		linda_json_buf_append_cstr(out_res, ",\"lineNum\":");
		linda_json_buf_append_i64(out_res, (int64_t)lnum);
		linda_json_buf_append_cstr(out_res, ",\"lineCount\":");
		linda_json_buf_append_i64(out_res, (int64_t)lcount);
		linda_json_buf_append_cstr(out_res, ",\"text\":");
		bridge_json_append_wstr(out_res, txt ? txt : L"");
		linda_json_buf_append_cstr(out_res, "}");
		free(txt);
		return true;
	}
	if (strcmp(op, "getBoundingRect") == 0) {
		int64_t off = 0;
		linda_json_as_i64(linda_json_obj_get(params, "offset"), &off);
		POINT pt = {0, 0};
		bool ok = false;
		if (richedit) {
			DWORD pid = 0;
			GetWindowThreadProcessId(hwnd, &pid);
			HANDLE hproc = pid ? OpenProcess(PROCESS_VM_OPERATION | PROCESS_VM_READ | PROCESS_VM_WRITE, FALSE, pid) : NULL;
			if (hproc) {
				void *remote = VirtualAllocEx(hproc, NULL, sizeof(POINTL), MEM_COMMIT, PAGE_READWRITE);
				if (remote) {
					POINTL ptl = {0, 0};
					if (WriteProcessMemory(hproc, remote, &ptl, sizeof(ptl), NULL)) {
						send_edit_msg(hwnd, EM_POSFROMCHAR, (WPARAM)remote, (LPARAM)off, NULL);
						if (ReadProcessMemory(hproc, remote, &ptl, sizeof(ptl), NULL)) {
							pt.x = ptl.x;
							pt.y = ptl.y;
							ok = true;
						}
					}
					VirtualFreeEx(hproc, remote, 0, MEM_RELEASE);
				}
				CloseHandle(hproc);
			}
		} else {
			LRESULT packed = 0;
			if (send_edit_msg(hwnd, EM_POSFROMCHAR, (WPARAM)off, 0, &packed) && packed != -1) {
				pt.x = (short)LOWORD(packed);
				pt.y = (short)HIWORD(packed);
				ok = true;
			}
		}
		if (ok && ClientToScreen(hwnd, &pt)) {
			linda_json_buf_append_cstr(out_res, "{\"left\":");
			linda_json_buf_append_i64(out_res, (int64_t)pt.x);
			linda_json_buf_append_cstr(out_res, ",\"top\":");
			linda_json_buf_append_i64(out_res, (int64_t)pt.y);
			linda_json_buf_append_cstr(out_res, ",\"width\":1,\"height\":16}");
			return true;
		}
		linda_json_buf_append_cstr(out_res, "{\"left\":0,\"top\":0,\"width\":0,\"height\":0}");
		return true;
	}
	if (strcmp(op, "getOffsetFromPoint") == 0) {
		int64_t x = 0, y = 0;
		linda_json_as_i64(linda_json_obj_get(params, "x"), &x);
		linda_json_as_i64(linda_json_obj_get(params, "y"), &y);
		POINT pt = {(LONG)x, (LONG)y};
		int64_t off = -1;
		if (ScreenToClient(hwnd, &pt)) {
			if (richedit) {
				DWORD pid = 0;
				GetWindowThreadProcessId(hwnd, &pid);
				HANDLE hproc = pid ? OpenProcess(PROCESS_VM_OPERATION | PROCESS_VM_WRITE, FALSE, pid) : NULL;
				if (hproc) {
					void *remote = VirtualAllocEx(hproc, NULL, sizeof(POINTL), MEM_COMMIT, PAGE_READWRITE);
					if (remote) {
						POINTL ptl = {pt.x, pt.y};
						LRESULT res = -1;
						if (WriteProcessMemory(hproc, remote, &ptl, sizeof(ptl), NULL) &&
							send_edit_msg(hwnd, EM_CHARFROMPOS, 0, (LPARAM)remote, &res)) {
							off = (int64_t)res;
						}
						VirtualFreeEx(hproc, remote, 0, MEM_RELEASE);
					}
					CloseHandle(hproc);
				}
			} else {
				LRESULT res = -1;
				if (send_edit_msg(hwnd, EM_CHARFROMPOS, 0, MAKELPARAM(pt.x, pt.y), &res) && res != -1) {
					off = (int64_t)LOWORD(res);
				}
			}
		}
		linda_json_buf_append_cstr(out_res, "{\"offset\":");
		linda_json_buf_append_i64(out_res, off);
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}
	if (strcmp(op, "getFormatField") == 0) {
		int64_t off = 0;
		linda_json_as_i64(linda_json_obj_get(params, "offset"), &off);
		linda_json_buf_append_cstr(out_res, "{\"start\":");
		linda_json_buf_append_i64(out_res, off);
		linda_json_buf_append_cstr(out_res, ",\"end\":");
		linda_json_buf_append_i64(out_res, off + 1);
		linda_json_buf_append_cstr(out_res, ",\"format\":{");
		bool first = true;
		if (richedit) {
			int64_t orig_s = 0, orig_e = 0;
			bool have_orig = edit_get_selection(hwnd, true, &orig_s, &orig_e);
			int64_t story_len = edit_get_story_length(hwnd, true);
			int64_t probe_s = off < 0 ? 0 : off;
			if (probe_s > story_len) probe_s = story_len;
			int64_t probe_e = (probe_s + 1 <= story_len) ? (probe_s + 1) : probe_s;
			bool changed_sel = have_orig && (orig_s != probe_s || orig_e != probe_e);
			if (changed_sel) {
				events_set_caret_probe_hwnd(hwnd);
				edit_set_selection(hwnd, true, probe_s, probe_e);
			}
			DWORD pid = 0;
			GetWindowThreadProcessId(hwnd, &pid);
			HANDLE hproc = pid ? OpenProcess(PROCESS_VM_OPERATION | PROCESS_VM_READ | PROCESS_VM_WRITE, FALSE, pid) : NULL;
			if (hproc) {
				void *remote = VirtualAllocEx(hproc, NULL, sizeof(CHARFORMAT2W), MEM_COMMIT, PAGE_READWRITE);
				if (remote) {
					CHARFORMAT2W cf;
					memset(&cf, 0, sizeof(cf));
					cf.cbSize = sizeof(cf);
					if (WriteProcessMemory(hproc, remote, &cf, sizeof(cf), NULL) &&
						send_edit_msg(hwnd, EM_GETCHARFORMAT, SCF_SELECTION, (LPARAM)remote, NULL) &&
						ReadProcessMemory(hproc, remote, &cf, sizeof(cf), NULL)) {
						if ((cf.dwMask & CFM_FACE) && cf.szFaceName[0]) {
							linda_json_buf_append_cstr(out_res, "\"font-name\":");
							bridge_json_append_wstr(out_res, cf.szFaceName);
							first = false;
						}
						if (cf.dwMask & CFM_SIZE) {
							if (!first) linda_json_buf_append_cstr(out_res, ",");
							char szbuf[32];
							snprintf(szbuf, sizeof(szbuf), "%ldpt", (long)(cf.yHeight / 20));
							linda_json_buf_append_cstr(out_res, "\"font-size\":");
							linda_json_buf_append_str(out_res, szbuf);
							first = false;
						}
						if (cf.dwMask & CFM_BOLD) {
							if (!first) linda_json_buf_append_cstr(out_res, ",");
							linda_json_buf_append_cstr(out_res, "\"bold\":");
							linda_json_buf_append_bool(out_res, (cf.dwEffects & CFE_BOLD) != 0);
							first = false;
						}
						if (cf.dwMask & CFM_ITALIC) {
							if (!first) linda_json_buf_append_cstr(out_res, ",");
							linda_json_buf_append_cstr(out_res, "\"italic\":");
							linda_json_buf_append_bool(out_res, (cf.dwEffects & CFE_ITALIC) != 0);
							first = false;
						}
						if (cf.dwMask & CFM_UNDERLINE) {
							if (!first) linda_json_buf_append_cstr(out_res, ",");
							linda_json_buf_append_cstr(out_res, "\"underline\":");
							linda_json_buf_append_bool(out_res, (cf.dwEffects & CFE_UNDERLINE) != 0);
							first = false;
						}
						if (cf.dwMask & CFM_STRIKEOUT) {
							if (!first) linda_json_buf_append_cstr(out_res, ",");
							linda_json_buf_append_cstr(out_res, "\"strikethrough\":");
							linda_json_buf_append_bool(out_res, (cf.dwEffects & CFE_STRIKEOUT) != 0);
							first = false;
						}
						if ((cf.dwMask & CFM_COLOR) && !(cf.dwEffects & CFE_AUTOCOLOR)) {
							append_color_rgb(out_res, "color", cf.crTextColor, &first);
						}
					}
					VirtualFreeEx(hproc, remote, 0, MEM_RELEASE);
				}
				CloseHandle(hproc);
			}
			if (changed_sel) {
				int64_t after_s = 0, after_e = 0;
				if (!edit_get_selection(hwnd, true, &after_s, &after_e) ||
					(after_s == probe_s && after_e == probe_e)) {
					edit_set_selection(hwnd, true, orig_s, orig_e);
				}
				events_set_caret_probe_hwnd(NULL);
			}
		}
		(void)first;
		linda_json_buf_append_cstr(out_res, "}}");
		return true;
	}
	if (strcmp(op, "replaceText") == 0) {
		if (style & ES_READONLY) {
			linda_json_buf_append_cstr(out_res, "{\"ok\":false}");
			return true;
		}
		int64_t s = 0, e = 0;
		linda_json_as_i64(linda_json_obj_get(params, "start"), &s);
		linda_json_as_i64(linda_json_obj_get(params, "end"), &e);
		const char *new_utf8 = NULL;
		size_t new_len = 0;
		linda_json_as_str(linda_json_obj_get(params, "text"), &new_utf8, &new_len);
		wchar_t *wnew = NULL;
		if (new_utf8) {
			linda_utf8_to_utf16(new_utf8, &wnew, NULL);
		}
		bool ok = edit_set_selection(hwnd, richedit, s, e) &&
			send_edit_msg(hwnd, EM_REPLACESEL, TRUE, (LPARAM)(wnew ? wnew : L""), NULL);
		free(wnew);
		linda_json_buf_append_cstr(out_res, "{\"ok\":");
		linda_json_buf_append_bool(out_res, ok);
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}

	*out_err_code = 404;
	*out_err_msg = _strdup("Unsupported textInfoOp for edit");
	return false;
}

bool text_ia2_query_has_text(void *pia2_text) {
	if (!pia2_text) {
		return false;
	}
	LindaIAccessibleText *it = (LindaIAccessibleText *)pia2_text;
	long n = 0;
	return SUCCEEDED(it->lpVtbl->get_nCharacters(it, &n));
}

static long map_ia2_boundary(const char *unit) {
	if (!unit) return 0;
	if (strcmp(unit, "character") == 0) return 0; /* IA2_TEXT_BOUNDARY_CHAR */
	if (strcmp(unit, "word") == 0) return 1;      /* IA2_TEXT_BOUNDARY_WORD */
	if (strcmp(unit, "sentence") == 0) return 2;  /* IA2_TEXT_BOUNDARY_SENTENCE */
	if (strcmp(unit, "paragraph") == 0) return 3; /* IA2_TEXT_BOUNDARY_PARAGRAPH */
	if (strcmp(unit, "line") == 0) return 4;      /* IA2_TEXT_BOUNDARY_LINE */
	if (strcmp(unit, "story") == 0) return 5;     /* IA2_TEXT_BOUNDARY_ALL */
	return 0;
}

static bool handle_ia2_op(
	const bridge_cached_obj_t *obj,
	const char *op,
	const linda_json_value_t *params,
	linda_json_buf_t *out_res,
	int32_t *out_err_code,
	char **out_err_msg
) {
	LindaIAccessibleText *it = (LindaIAccessibleText *)obj->pia2_text;
	bool prot = obj->is_password || bridge_is_hwnd_password(obj->hwnd);

	if (strcmp(op, "getCaps") == 0) {
		linda_json_buf_append_cstr(out_res, "{\"backend\":\"ia2\",\"isProtected\":");
		linda_json_buf_append_bool(out_res, prot);
		linda_json_buf_append_cstr(
			out_res, ",\"isReadOnly\":false,\"isMultiline\":true,\"encoding\":\"utf_16_le\",\"supportsFormatting\":true}"
		);
		return true;
	}
	if (strcmp(op, "getStoryLength") == 0) {
		long n = 0;
		it->lpVtbl->get_nCharacters(it, &n);
		linda_json_buf_append_cstr(out_res, "{\"length\":");
		linda_json_buf_append_i64(out_res, (int64_t)(n > 0 ? n : 0));
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}
	if (strcmp(op, "getTextRange") == 0) {
		int64_t s = 0, e = 0;
		linda_json_as_i64(linda_json_obj_get(params, "start"), &s);
		linda_json_as_i64(linda_json_obj_get(params, "end"), &e);
		BSTR b = NULL;
		if (e > s && it->lpVtbl->get_text(it, (long)s, (long)e, &b) == S_OK && b) {
			if (prot) {
				bridge_mask_wstr(b);
			}
			linda_json_buf_append_cstr(out_res, "{\"text\":");
			bridge_json_append_wstr(out_res, b);
			linda_json_buf_append_cstr(out_res, "}");
			SysFreeString(b);
		} else {
			linda_json_buf_append_cstr(out_res, "{\"text\":\"\"}");
		}
		return true;
	}
	if (strcmp(op, "getCaret") == 0) {
		long off = 0;
		if (FAILED(it->lpVtbl->get_caretOffset(it, &off))) {
			off = 0;
		}
		linda_json_buf_append_cstr(out_res, "{\"offset\":");
		linda_json_buf_append_i64(out_res, (int64_t)off);
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}
	if (strcmp(op, "setCaret") == 0) {
		int64_t off = 0;
		linda_json_as_i64(linda_json_obj_get(params, "offset"), &off);
		bool ok = SUCCEEDED(it->lpVtbl->setCaretOffset(it, (long)off));
		linda_json_buf_append_cstr(out_res, "{\"ok\":");
		linda_json_buf_append_bool(out_res, ok);
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}
	if (strcmp(op, "getSelection") == 0) {
		long nsel = 0, s = 0, e = 0;
		if (SUCCEEDED(it->lpVtbl->get_nSelections(it, &nsel)) && nsel > 0 &&
			SUCCEEDED(it->lpVtbl->get_selection(it, 0, &s, &e))) {
			if (s > e) { long t = s; s = e; e = t; }
		} else {
			it->lpVtbl->get_caretOffset(it, &s);
			if (s < 0) s = 0;
			e = s;
		}
		linda_json_buf_append_cstr(out_res, "{\"start\":");
		linda_json_buf_append_i64(out_res, (int64_t)s);
		linda_json_buf_append_cstr(out_res, ",\"end\":");
		linda_json_buf_append_i64(out_res, (int64_t)e);
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}
	if (strcmp(op, "setSelection") == 0) {
		int64_t s = 0, e = 0;
		linda_json_as_i64(linda_json_obj_get(params, "start"), &s);
		linda_json_as_i64(linda_json_obj_get(params, "end"), &e);
		long nsel = 0;
		if (SUCCEEDED(it->lpVtbl->get_nSelections(it, &nsel))) {
			for (long i = nsel - 1; i >= 0; --i) {
				it->lpVtbl->removeSelection(it, i);
			}
		}
		bool ok = (s == e)
			? SUCCEEDED(it->lpVtbl->setCaretOffset(it, (long)s))
			: SUCCEEDED(it->lpVtbl->addSelection(it, (long)s, (long)e));
		linda_json_buf_append_cstr(out_res, "{\"ok\":");
		linda_json_buf_append_bool(out_res, ok);
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}
	if (strcmp(op, "getLineOffsets") == 0 || strcmp(op, "getUnitOffsets") == 0) {
		int64_t off = 0;
		linda_json_as_i64(linda_json_obj_get(params, "offset"), &off);
		const char *unit_str = "line";
		size_t ulen = 0;
		if (strcmp(op, "getUnitOffsets") == 0) {
			linda_json_as_str(linda_json_obj_get(params, "unit"), &unit_str, &ulen);
		}
		long bnd = map_ia2_boundary(unit_str);
		long s = 0, e = 0;
		BSTR b = NULL;
		if (SUCCEEDED(it->lpVtbl->get_textAtOffset(it, (long)off, bnd, &s, &e, &b))) {
			if (b && prot) {
				bridge_mask_wstr(b);
			}
			linda_json_buf_append_cstr(out_res, "{\"start\":");
			linda_json_buf_append_i64(out_res, (int64_t)s);
			linda_json_buf_append_cstr(out_res, ",\"end\":");
			linda_json_buf_append_i64(out_res, (int64_t)e);
			linda_json_buf_append_cstr(out_res, ",\"text\":");
			bridge_json_append_wstr(out_res, b ? b : L"");
			linda_json_buf_append_cstr(out_res, "}");
			if (b) SysFreeString(b);
			return true;
		}
		linda_json_buf_append_cstr(out_res, "{\"start\":0,\"end\":0,\"text\":\"\"}");
		return true;
	}
	if (strcmp(op, "getBoundingRect") == 0) {
		int64_t off = 0;
		linda_json_as_i64(linda_json_obj_get(params, "offset"), &off);
		long x = 0, y = 0, w = 0, h = 0;
		if (SUCCEEDED(it->lpVtbl->get_characterExtents(it, (long)off, 0 /*IA2_COORDTYPE_SCREEN_RELATIVE*/, &x, &y, &w, &h))) {
			linda_json_buf_append_cstr(out_res, "{\"left\":");
			linda_json_buf_append_i64(out_res, (int64_t)x);
			linda_json_buf_append_cstr(out_res, ",\"top\":");
			linda_json_buf_append_i64(out_res, (int64_t)y);
			linda_json_buf_append_cstr(out_res, ",\"width\":");
			linda_json_buf_append_i64(out_res, (int64_t)w);
			linda_json_buf_append_cstr(out_res, ",\"height\":");
			linda_json_buf_append_i64(out_res, (int64_t)h);
			linda_json_buf_append_cstr(out_res, "}");
			return true;
		}
		linda_json_buf_append_cstr(out_res, "{\"left\":0,\"top\":0,\"width\":0,\"height\":0}");
		return true;
	}
	if (strcmp(op, "getOffsetFromPoint") == 0) {
		int64_t x = 0, y = 0;
		linda_json_as_i64(linda_json_obj_get(params, "x"), &x);
		linda_json_as_i64(linda_json_obj_get(params, "y"), &y);
		long off = -1;
		it->lpVtbl->get_offsetAtPoint(it, (long)x, (long)y, 0, &off);
		linda_json_buf_append_cstr(out_res, "{\"offset\":");
		linda_json_buf_append_i64(out_res, (int64_t)off);
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}
	if (strcmp(op, "getFormatField") == 0) {
		int64_t off = 0;
		linda_json_as_i64(linda_json_obj_get(params, "offset"), &off);
		long s = (long)off, e = (long)(off + 1);
		BSTR attrs = NULL;
		it->lpVtbl->get_attributes(it, (long)off, &s, &e, &attrs);
		linda_json_buf_append_cstr(out_res, "{\"start\":");
		linda_json_buf_append_i64(out_res, (int64_t)s);
		linda_json_buf_append_cstr(out_res, ",\"end\":");
		linda_json_buf_append_i64(out_res, (int64_t)e);
		linda_json_buf_append_cstr(out_res, ",\"ia2Attributes\":");
		bridge_json_append_wstr(out_res, attrs ? attrs : L"");
		linda_json_buf_append_cstr(out_res, "}");
		if (attrs) SysFreeString(attrs);
		return true;
	}
	if (strcmp(op, "replaceText") == 0) {
		bool ok = false;
		if (obj->pia2_edit) {
			int64_t s = 0, e = 0;
			linda_json_as_i64(linda_json_obj_get(params, "start"), &s);
			linda_json_as_i64(linda_json_obj_get(params, "end"), &e);
			const char *new_utf8 = NULL;
			size_t new_len = 0;
			linda_json_as_str(linda_json_obj_get(params, "text"), &new_utf8, &new_len);
			wchar_t *wnew = NULL;
			if (new_utf8) {
				linda_utf8_to_utf16(new_utf8, &wnew, NULL);
			}
			BSTR b = SysAllocString(wnew ? wnew : L"");
			free(wnew);
			if (b) {
				LindaIAccessibleEditableText *ed = (LindaIAccessibleEditableText *)obj->pia2_edit;
				ok = SUCCEEDED(ed->lpVtbl->replaceText(ed, (long)s, (long)e, &b));
				SysFreeString(b);
			}
		}
		linda_json_buf_append_cstr(out_res, "{\"ok\":");
		linda_json_buf_append_bool(out_res, ok);
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}

	*out_err_code = 404;
	*out_err_msg = _strdup("Unsupported textInfoOp for ia2");
	return false;
}

static bool handle_held_op(
	const bridge_cached_obj_t *obj,
	const char *op,
	const linda_json_value_t *params,
	linda_json_buf_t *out_res,
	int32_t *out_err_code,
	char **out_err_msg
);

bool text_handle_op(
	const bridge_cached_obj_t *obj,
	const char *op,
	const linda_json_value_t *params,
	linda_json_buf_t *out_res,
	int32_t *out_err_code,
	char **out_err_msg
) {
	if (!obj || !op || !out_res) {
		*out_err_code = 422;
		*out_err_msg = _strdup("Invalid textInfoOp arguments");
		return false;
	}
	/* The op's cross-process calls pump messages, whose handlers may free the cache entry */
	bridge_cached_obj_t held;
	obj_cache_hold(&held, obj);
	bool ok = handle_held_op(&held, op, params, out_res, out_err_code, out_err_msg);
	obj_cache_drop(&held);
	return ok;
}

static bool handle_held_op(
	const bridge_cached_obj_t *obj,
	const char *op,
	const linda_json_value_t *params,
	linda_json_buf_t *out_res,
	int32_t *out_err_code,
	char **out_err_msg
) {
	if (obj->kind == OBJ_KIND_UIA) {
		if (text_uia_handle_op(obj, op, params, out_res, out_err_code, out_err_msg)) {
			return true;
		}
		if (obj->hwnd && IsWindow(obj->hwnd)) {
			char cls[BRIDGE_CLASS_MAX];
			get_cls(obj->hwnd, cls, sizeof(cls));
			if (is_edit_cls(cls) || is_richedit_cls(cls)) {
				if (out_err_msg && *out_err_msg) {
					free(*out_err_msg);
					*out_err_msg = NULL;
				}
				if (out_err_code) {
					*out_err_code = 0;
				}
				linda_json_buf_free(out_res);
				linda_json_buf_init(out_res);
				return handle_edit_op(obj, op, params, out_res, out_err_code, out_err_msg);
			}
		}
		return false;
	}
	if (obj->pia2_text) {
		return handle_ia2_op(obj, op, params, out_res, out_err_code, out_err_msg);
	}
	if (obj->hwnd && IsWindow(obj->hwnd)) {
		char cls[BRIDGE_CLASS_MAX];
		get_cls(obj->hwnd, cls, sizeof(cls));
		if (is_edit_cls(cls) || is_richedit_cls(cls)) {
			return handle_edit_op(obj, op, params, out_res, out_err_code, out_err_msg);
		}
	}
	*out_err_code = 404;
	*out_err_msg = _strdup("Object does not support textInfoOp");
	return false;
}
