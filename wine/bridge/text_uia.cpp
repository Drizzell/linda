#include "uia_defs.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define UIA_RANGE_CAP 256u

typedef struct {
	uint64_t range_id;
	HWND hwnd;
	bool is_provider;
	bool is_password;
	void *range_ptr; /* ITextRangeProvider* or IUIAutomationTextRange* */
	uint64_t lru_seq;
} uia_range_entry_t;

static uia_range_entry_t g_ranges[UIA_RANGE_CAP];
static bool g_ranges_used[UIA_RANGE_CAP];
static uint64_t g_next_range_id = 1;
static uint64_t g_range_lru = 1;

static void release_range_slot(size_t idx) {
	if (idx >= UIA_RANGE_CAP || !g_ranges_used[idx]) {
		return;
	}
	void *ptr = g_ranges[idx].range_ptr;
	memset(&g_ranges[idx], 0, sizeof(g_ranges[idx]));
	g_ranges_used[idx] = false;
	if (ptr) {
		((IUnknown *)ptr)->Release();
	}
}

void text_uia_shutdown(void) {
	for (size_t i = 0; i < UIA_RANGE_CAP; ++i) {
		release_range_slot(i);
	}
}

void text_uia_purge_hwnd(HWND hwnd) {
	if (!hwnd) {
		return;
	}
	for (size_t i = 0; i < UIA_RANGE_CAP; ++i) {
		if (g_ranges_used[i] &&
			(g_ranges[i].hwnd == hwnd || (g_ranges[i].hwnd && !IsWindow(g_ranges[i].hwnd)))) {
			release_range_slot(i);
		}
	}
}

static uint64_t insert_range(HWND hwnd, bool is_provider, bool is_password, void *ptr) {
	if (!ptr) {
		return 0;
	}
	size_t oldest_idx = 0;
	uint64_t oldest_seq = UINT64_MAX;
	size_t slot = UIA_RANGE_CAP;
	for (size_t i = 0; i < UIA_RANGE_CAP; ++i) {
		if (!g_ranges_used[i]) {
			slot = i;
			break;
		}
		if (g_ranges[i].lru_seq < oldest_seq) {
			oldest_seq = g_ranges[i].lru_seq;
			oldest_idx = i;
		}
	}
	void *evicted_ptr = NULL;
	if (slot == UIA_RANGE_CAP) {
		slot = oldest_idx;
		evicted_ptr = g_ranges[slot].range_ptr;
		memset(&g_ranges[slot], 0, sizeof(g_ranges[slot]));
	}
	g_ranges_used[slot] = true;
	g_ranges[slot].range_id = g_next_range_id++;
	g_ranges[slot].hwnd = hwnd;
	g_ranges[slot].is_provider = is_provider;
	g_ranges[slot].is_password = is_password;
	g_ranges[slot].range_ptr = ptr;
	g_ranges[slot].lru_seq = g_range_lru++;
	uint64_t rid = g_ranges[slot].range_id;
	if (evicted_ptr) {
		((IUnknown *)evicted_ptr)->Release();
	}
	return rid;
}

static uia_range_entry_t *find_range(uint64_t range_id) {
	if (!range_id) {
		return NULL;
	}
	for (size_t i = 0; i < UIA_RANGE_CAP; ++i) {
		if (g_ranges_used[i] && g_ranges[i].range_id == range_id) {
			g_ranges[i].lru_seq = g_range_lru++;
			return &g_ranges[i];
		}
	}
	return NULL;
}

static TextUnit map_text_unit(const char *unit) {
	if (!unit) return TextUnit_Character;
	if (strcmp(unit, "character") == 0) return TextUnit_Character;
	if (strcmp(unit, "formatField") == 0) return TextUnit_Format;
	if (strcmp(unit, "word") == 0) return TextUnit_Word;
	if (strcmp(unit, "line") == 0) return TextUnit_Line;
	if (strcmp(unit, "paragraph") == 0) return TextUnit_Paragraph;
	if (strcmp(unit, "page") == 0) return TextUnit_Page;
	if (strcmp(unit, "story") == 0) return TextUnit_Document;
	return TextUnit_Character;
}

static TextPatternRangeEndpoint map_endpoint(const char *ep) {
	if (ep && strcmp(ep, "end") == 0) {
		return TextPatternRangeEndpoint_End;
	}
	return TextPatternRangeEndpoint_Start;
}

bool text_uia_has_text(void *uia_ptr, bool is_provider) {
	if (!uia_ptr) {
		return false;
	}
	IUnknown *pat = NULL;
	if (is_provider) {
		IRawElementProviderSimple *raw = (IRawElementProviderSimple *)uia_ptr;
		if (SUCCEEDED(raw->GetPatternProvider(UIA_TextPatternId, &pat)) && pat) {
			pat->Release();
			return true;
		}
		return false;
	}
	IUIAutomationElement *elem = (IUIAutomationElement *)uia_ptr;
	if (SUCCEEDED(elem->GetCurrentPattern(UIA_TextPatternId, &pat)) && pat) {
		pat->Release();
		return true;
	}
	return false;
}

static ITextProvider *get_text_provider(const bridge_cached_obj_t *obj) {
	if (!obj || !obj->uia_elem || !obj->uia_is_provider) {
		return NULL;
	}
	IRawElementProviderSimple *raw = (IRawElementProviderSimple *)obj->uia_elem;
	IUnknown *pat = NULL;
	if (FAILED(raw->GetPatternProvider(UIA_TextPatternId, &pat)) || !pat) {
		return NULL;
	}
	ITextProvider *tp = NULL;
	if (FAILED(pat->QueryInterface(IID_ITextProvider, (void **)&tp))) {
		tp = NULL;
	}
	pat->Release();
	return tp;
}

static bool handle_range_op(
	ITextRangeProvider *rp,
	HWND range_hwnd,
	bool range_is_password,
	bool prot,
	const char *op,
	const linda_json_value_t *params,
	linda_json_buf_t *out_res,
	int32_t *out_err_code,
	char **out_err_msg
);

bool text_uia_handle_op(
	const bridge_cached_obj_t *obj,
	const char *op,
	const linda_json_value_t *params,
	linda_json_buf_t *out_res,
	int32_t *out_err_code,
	char **out_err_msg
) {
	bool prot = obj->is_password || bridge_is_hwnd_password(obj->hwnd);

	if (strcmp(op, "getCaps") == 0) {
		linda_json_buf_append_cstr(out_res, "{\"backend\":\"uia\",\"isProtected\":");
		linda_json_buf_append_bool(out_res, prot);
		linda_json_buf_append_cstr(out_res, ",\"encoding\":\"utf_16_le\",\"supportsFormatting\":true}");
		return true;
	}

	if (strcmp(op, "createRange") == 0) {
		ITextProvider *tp = get_text_provider(obj);
		if (!tp) {
			*out_err_code = 404;
			*out_err_msg = _strdup("No UIA TextProvider");
			return false;
		}
		const char *pos = "first";
		size_t plen = 0;
		linda_json_as_str(linda_json_obj_get(params, "position"), &pos, &plen);
		ITextRangeProvider *rp = NULL;
		if (strcmp(pos, "all") == 0 || strcmp(pos, "first") == 0) {
			tp->get_DocumentRange(&rp);
			if (rp && strcmp(pos, "first") == 0) {
				rp->MoveEndpointByRange(TextPatternRangeEndpoint_End, rp, TextPatternRangeEndpoint_Start);
			}
		} else if (strcmp(pos, "last") == 0) {
			tp->get_DocumentRange(&rp);
			if (rp) {
				rp->MoveEndpointByRange(TextPatternRangeEndpoint_Start, rp, TextPatternRangeEndpoint_End);
				rp->Move(TextUnit_Character, -1, NULL);
			}
		} else if (strcmp(pos, "selection") == 0 || strcmp(pos, "caret") == 0) {
			SAFEARRAY *sa = NULL;
			if (SUCCEEDED(tp->GetSelection(&sa)) && sa) {
				LONG lb = 0, ub = -1;
				SafeArrayGetLBound(sa, 1, &lb);
				SafeArrayGetUBound(sa, 1, &ub);
				if (ub >= lb) {
					IUnknown **data = NULL;
					if (SUCCEEDED(SafeArrayAccessData(sa, (void **)&data)) && data && data[0]) {
						data[0]->QueryInterface(IID_ITextRangeProvider, (void **)&rp);
						SafeArrayUnaccessData(sa);
					}
				}
				SafeArrayDestroy(sa);
			}
			if (!rp) {
				tp->get_DocumentRange(&rp);
				if (rp) {
					rp->MoveEndpointByRange(TextPatternRangeEndpoint_End, rp, TextPatternRangeEndpoint_Start);
				}
			}
			if (rp && strcmp(pos, "caret") == 0) {
				rp->MoveEndpointByRange(TextPatternRangeEndpoint_End, rp, TextPatternRangeEndpoint_Start);
			}
		} else if (strcmp(pos, "point") == 0) {
			int64_t x = 0, y = 0;
			linda_json_as_i64(linda_json_obj_get(params, "x"), &x);
			linda_json_as_i64(linda_json_obj_get(params, "y"), &y);
			UiaPoint pt = {(double)x, (double)y};
			tp->RangeFromPoint(pt, &rp);
		} else {
			tp->get_DocumentRange(&rp);
		}
		tp->Release();
		if (!rp) {
			*out_err_code = 500;
			*out_err_msg = _strdup("Failed to create UIA range");
			return false;
		}
		uint64_t rid = insert_range(obj->hwnd, true, prot, rp);
		linda_json_buf_append_cstr(out_res, "{\"rangeId\":");
		linda_json_buf_append_u64(out_res, rid);
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}

	if (strcmp(op, "releaseRange") == 0) {
		uint64_t rid = 0;
		linda_json_as_u64(linda_json_obj_get(params, "rangeId"), &rid);
		for (size_t i = 0; i < UIA_RANGE_CAP; ++i) {
			if (g_ranges_used[i] && g_ranges[i].range_id == rid) {
				release_range_slot(i);
				break;
			}
		}
		linda_json_buf_append_cstr(out_res, "{\"ok\":true}");
		return true;
	}

	uint64_t rid = 0;
	linda_json_as_u64(linda_json_obj_get(params, "rangeId"), &rid);
	uia_range_entry_t *re = find_range(rid);
	if (!re || !re->range_ptr || !re->is_provider) {
		*out_err_code = 404;
		*out_err_msg = _strdup("Unknown rangeId");
		return false;
	}
	/* The range's cross-process calls pump messages, whose handlers may evict or purge its entry */
	ITextRangeProvider *rp = (ITextRangeProvider *)re->range_ptr;
	rp->AddRef();
	bool ok = handle_range_op(rp, re->hwnd, re->is_password, prot, op, params, out_res, out_err_code, out_err_msg);
	rp->Release();
	return ok;
}

static bool handle_range_op(
	ITextRangeProvider *rp,
	HWND range_hwnd,
	bool range_is_password,
	bool prot,
	const char *op,
	const linda_json_value_t *params,
	linda_json_buf_t *out_res,
	int32_t *out_err_code,
	char **out_err_msg
) {
	if (strcmp(op, "cloneRange") == 0) {
		ITextRangeProvider *cloned = NULL;
		if (FAILED(rp->Clone(&cloned)) || !cloned) {
			*out_err_code = 500;
			*out_err_msg = _strdup("Clone failed");
			return false;
		}
		uint64_t new_id = insert_range(range_hwnd, true, range_is_password, cloned);
		linda_json_buf_append_cstr(out_res, "{\"rangeId\":");
		linda_json_buf_append_u64(out_res, new_id);
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}
	if (strcmp(op, "collapseRange") == 0) {
		bool to_end = false;
		linda_json_as_bool(linda_json_obj_get(params, "end"), &to_end);
		HRESULT hr = to_end
			? rp->MoveEndpointByRange(TextPatternRangeEndpoint_Start, rp, TextPatternRangeEndpoint_End)
			: rp->MoveEndpointByRange(TextPatternRangeEndpoint_End, rp, TextPatternRangeEndpoint_Start);
		linda_json_buf_append_cstr(out_res, "{\"ok\":");
		linda_json_buf_append_bool(out_res, SUCCEEDED(hr));
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}
	if (strcmp(op, "expandRange") == 0) {
		const char *unit_str = "character";
		size_t ulen = 0;
		linda_json_as_str(linda_json_obj_get(params, "unit"), &unit_str, &ulen);
		HRESULT hr = rp->ExpandToEnclosingUnit(map_text_unit(unit_str));
		linda_json_buf_append_cstr(out_res, "{\"ok\":");
		linda_json_buf_append_bool(out_res, SUCCEEDED(hr));
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}
	if (strcmp(op, "moveRange") == 0) {
		const char *unit_str = "character";
		size_t ulen = 0;
		linda_json_as_str(linda_json_obj_get(params, "unit"), &unit_str, &ulen);
		int64_t count = 0;
		linda_json_as_i64(linda_json_obj_get(params, "count"), &count);
		int moved = 0;
		rp->Move(map_text_unit(unit_str), (int)count, &moved);
		linda_json_buf_append_cstr(out_res, "{\"moved\":");
		linda_json_buf_append_i64(out_res, (int64_t)moved);
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}
	if (strcmp(op, "moveEndpointByUnit") == 0) {
		const char *ep_str = "start";
		const char *unit_str = "character";
		size_t elen = 0, ulen = 0;
		linda_json_as_str(linda_json_obj_get(params, "endpoint"), &ep_str, &elen);
		linda_json_as_str(linda_json_obj_get(params, "unit"), &unit_str, &ulen);
		int64_t count = 0;
		linda_json_as_i64(linda_json_obj_get(params, "count"), &count);
		int moved = 0;
		rp->MoveEndpointByUnit(map_endpoint(ep_str), map_text_unit(unit_str), (int)count, &moved);
		linda_json_buf_append_cstr(out_res, "{\"moved\":");
		linda_json_buf_append_i64(out_res, (int64_t)moved);
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}
	if (strcmp(op, "moveEndpointByRange") == 0 || strcmp(op, "compareEndpoints") == 0) {
		const char *ep1 = "start";
		const char *ep2 = "start";
		size_t l1 = 0, l2 = 0;
		linda_json_as_str(linda_json_obj_get(params, "endpoint"), &ep1, &l1);
		linda_json_as_str(linda_json_obj_get(params, "otherEndpoint"), &ep2, &l2);
		uint64_t other_id = 0;
		linda_json_as_u64(linda_json_obj_get(params, "otherRangeId"), &other_id);
		uia_range_entry_t *other = find_range(other_id);
		if (!other || !other->range_ptr || !other->is_provider) {
			*out_err_code = 404;
			*out_err_msg = _strdup("Unknown otherRangeId");
			return false;
		}
		ITextRangeProvider *orp = (ITextRangeProvider *)other->range_ptr;
		orp->AddRef();
		if (strcmp(op, "moveEndpointByRange") == 0) {
			HRESULT hr = rp->MoveEndpointByRange(map_endpoint(ep1), orp, map_endpoint(ep2));
			orp->Release();
			linda_json_buf_append_cstr(out_res, "{\"ok\":");
			linda_json_buf_append_bool(out_res, SUCCEEDED(hr));
			linda_json_buf_append_cstr(out_res, "}");
			return true;
		}
		int cmp = 0;
		rp->CompareEndpoints(map_endpoint(ep1), orp, map_endpoint(ep2), &cmp);
		orp->Release();
		linda_json_buf_append_cstr(out_res, "{\"cmp\":");
		linda_json_buf_append_i64(out_res, (int64_t)cmp);
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}
	if (strcmp(op, "getRangeText") == 0) {
		int64_t max_len = -1;
		linda_json_as_i64(linda_json_obj_get(params, "maxLength"), &max_len);
		BSTR b = NULL;
		if (SUCCEEDED(rp->GetText((int)max_len, &b)) && b) {
			if (range_is_password || prot) {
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
	if (strcmp(op, "getRangeBoundingRects") == 0) {
		SAFEARRAY *sa = NULL;
		linda_json_buf_append_cstr(out_res, "{\"rects\":[");
		if (SUCCEEDED(rp->GetBoundingRectangles(&sa)) && sa) {
			LONG lb = 0, ub = -1;
			SafeArrayGetLBound(sa, 1, &lb);
			SafeArrayGetUBound(sa, 1, &ub);
			LONG count = ub - lb + 1;
			double *vals = NULL;
			if (count >= 4 && SUCCEEDED(SafeArrayAccessData(sa, (void **)&vals)) && vals) {
				bool first = true;
				for (LONG i = 0; i + 3 < count; i += 4) {
					if (!first) linda_json_buf_append_cstr(out_res, ",");
					first = false;
					linda_json_buf_append_cstr(out_res, "[");
					linda_json_buf_append_i64(out_res, (int64_t)vals[i]);
					linda_json_buf_append_cstr(out_res, ",");
					linda_json_buf_append_i64(out_res, (int64_t)vals[i + 1]);
					linda_json_buf_append_cstr(out_res, ",");
					linda_json_buf_append_i64(out_res, (int64_t)vals[i + 2]);
					linda_json_buf_append_cstr(out_res, ",");
					linda_json_buf_append_i64(out_res, (int64_t)vals[i + 3]);
					linda_json_buf_append_cstr(out_res, "]");
				}
				SafeArrayUnaccessData(sa);
			}
			SafeArrayDestroy(sa);
		}
		linda_json_buf_append_cstr(out_res, "]}");
		return true;
	}
	if (strcmp(op, "selectRange") == 0) {
		HRESULT hr = rp->Select();
		linda_json_buf_append_cstr(out_res, "{\"ok\":");
		linda_json_buf_append_bool(out_res, SUCCEEDED(hr));
		linda_json_buf_append_cstr(out_res, "}");
		return true;
	}

	*out_err_code = 404;
	*out_err_msg = _strdup("Unsupported textInfoOp for uia");
	return false;
}
