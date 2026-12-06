#include "browse.h"
#include "browse_uia_defs.h"
#include "doc_registry.h"
#include "walkers.h"

#include <oleacc.h>
#include <cstdlib>
#include <cstring>

using namespace linda_browse;

namespace {

linda_browse_host_hooks_t g_hooks = {nullptr, nullptr};
CRITICAL_SECTION g_bridge_cs;
INIT_ONCE g_bridge_cs_once = INIT_ONCE_STATIC_INIT;

BOOL CALLBACK init_bridge_cs_cb(PINIT_ONCE once, PVOID param, PVOID *ctx) {
	(void)once;
	(void)param;
	(void)ctx;
	InitializeCriticalSection(&g_bridge_cs);
	return TRUE;
}

void ensure_bridge_cs() {
	InitOnceExecuteOnce(&g_bridge_cs_once, init_bridge_cs_cb, nullptr, nullptr);
}

void discard_lres(uint32_t kind, int64_t lres) {
	if (!lres) return;
	if (kind == 1 || kind == 0) {
		IRawElementProviderSimple *raw = nullptr;
		if (SUCCEEDED(ObjectFromLresult(
				static_cast<LRESULT>(lres), IID_IRawElementProviderSimple, 0, reinterpret_cast<void **>(&raw)
			)) &&
			raw) {
			raw->Release();
			return;
		}
	}
	if (kind == 2 || kind == 0) {
		IAccessible *pacc = nullptr;
		if (SUCCEEDED(ObjectFromLresult(
				static_cast<LRESULT>(lres), IID_IAccessible, 0, reinterpret_cast<void **>(&pacc)
			)) &&
			pacc) {
			pacc->Release();
		}
	}
}

bool send_remote_req(HWND hwnd, const linda_vbuf_copydata_req_t *req, linda_vbuf_result_t *out_res) {
	if (!g_hooks.send_copydata_req || !hwnd || !IsWindow(hwnd)) {
		return false;
	}
	return g_hooks.send_copydata_req(hwnd, req, out_res);
}

}  // namespace

extern "C" {

void browse_set_host_hooks(const linda_browse_host_hooks_t *hooks) {
	if (hooks) {
		g_hooks = *hooks;
	} else {
		std::memset(&g_hooks, 0, sizeof(g_hooks));
	}
}

bool browse_bridge_render(
	HWND hwnd,
	LONG obj_id,
	LONG child_id,
	int32_t requested_doc_handle,
	linda_vbuf_result_t *out_res
) {
	if (!hwnd || !IsWindow(hwnd) || !out_res) return false;
	std::memset(out_res, 0, sizeof(*out_res));
	ensure_bridge_cs();

	EnterCriticalSection(&g_bridge_cs);
	DocRegistry &reg = DocRegistry::instance();
	int32_t dh = reg.allocate_handle(requested_doc_handle);
	LeaveCriticalSection(&g_bridge_cs);

	/* 1. Try in-proc hook DLL (linda_hook{64,32}.dll -> linda_browse{64,32}.dll) */
	linda_vbuf_copydata_req_t req;
	std::memset(&req, 0, sizeof(req));
	req.op = LINDA_VBUF_OP_RENDER;
	req.hwnd = static_cast<uint32_t>(reinterpret_cast<uintptr_t>(hwnd));
	req.obj_id = obj_id;
	req.child_id = child_id;
	req.doc_handle = dh;

	if (send_remote_req(hwnd, &req, out_res) && out_res->ok && out_res->units && out_res->unit_count > 0) {
		EnterCriticalSection(&g_bridge_cs);
		reg.remove_doc(dh);
		reg.create_doc(dh, hwnd, out_res->backend, true);
		LeaveCriticalSection(&g_bridge_cs);
		out_res->doc_handle = dh;
		return true;
	}
	bool unanswered = out_res->unanswered != 0;
	if (out_res->units) {
		std::free(out_res->units);
		out_res->units = nullptr;
	}
	std::memset(out_res, 0, sizeof(*out_res));

	/* 2. Out-of-proc fallback inside bridge64. Its calls into the application wait for it with
	 * g_bridge_cs held, which every other document operation needs, so a window that has stopped
	 * answering is not walked: one that left the request to it unanswered, or that Wine counts as
	 * hung, which it does not always do for a thread that has stopped taking messages. */
	if (unanswered || IsHungAppWindow(hwnd)) {
		EnterCriticalSection(&g_bridge_cs);
		reg.remove_doc(dh);
		LeaveCriticalSection(&g_bridge_cs);
		return false;
	}
	EnterCriticalSection(&g_bridge_cs);
	reg.remove_doc(dh);

	{
		BrowseDoc *doc = reg.create_doc(dh, hwnd, "ia2", false);
		StreamBuffer stream;
		if (walk_ia2_render(hwnd, obj_id ? obj_id : OBJID_CLIENT, child_id, *doc, stream, 0, false)) {
			out_res->ok = 1;
			out_res->doc_handle = doc->doc_handle;
			out_res->root_id = 1;
			out_res->truncated = stream.truncated() ? 1u : 0u;
			std::snprintf(out_res->backend, sizeof(out_res->backend), "%s", "ia2");
			out_res->units = stream.take_heap_copy(&out_res->unit_count);
			LeaveCriticalSection(&g_bridge_cs);
			return out_res->units != nullptr;
		}
		reg.remove_doc(doc->doc_handle);
	}

	{
		BrowseDoc *doc = reg.create_doc(dh, hwnd, "uia", false);
		StreamBuffer stream;
		if (walk_uia_render(hwnd, false, *doc, stream, 0, false)) {
			out_res->ok = 1;
			out_res->doc_handle = doc->doc_handle;
			out_res->root_id = 1;
			out_res->truncated = stream.truncated() ? 1u : 0u;
			std::snprintf(out_res->backend, sizeof(out_res->backend), "%s", "uia");
			out_res->units = stream.take_heap_copy(&out_res->unit_count);
			LeaveCriticalSection(&g_bridge_cs);
			return out_res->units != nullptr;
		}
		reg.remove_doc(doc->doc_handle);
	}

	{
		BrowseDoc *doc = reg.create_doc(dh, hwnd, "richedit", false);
		StreamBuffer stream;
		if (walk_win32_text_render(hwnd, *doc, stream, 0, false)) {
			out_res->ok = 1;
			out_res->doc_handle = doc->doc_handle;
			out_res->root_id = 1;
			out_res->truncated = stream.truncated() ? 1u : 0u;
			std::snprintf(out_res->backend, sizeof(out_res->backend), "%s", "richedit");
			out_res->units = stream.take_heap_copy(&out_res->unit_count);
			LeaveCriticalSection(&g_bridge_cs);
			return out_res->units != nullptr;
		}
		reg.remove_doc(doc->doc_handle);
	}

	LeaveCriticalSection(&g_bridge_cs);
	return false;
}

bool browse_bridge_update(int32_t doc_handle, linda_vbuf_result_t *out_res) {
	if (!out_res) return false;
	std::memset(out_res, 0, sizeof(*out_res));
	ensure_bridge_cs();

	EnterCriticalSection(&g_bridge_cs);
	BrowseDoc *doc = DocRegistry::instance().find_doc(doc_handle);
	if (!doc) {
		LeaveCriticalSection(&g_bridge_cs);
		return false;
	}
	HWND hwnd = doc->hwnd;
	bool is_remote = doc->is_remote;
	if (is_remote) {
		doc->dirty_nodes.clear();
		LeaveCriticalSection(&g_bridge_cs);
		linda_vbuf_copydata_req_t req;
		std::memset(&req, 0, sizeof(req));
		req.op = LINDA_VBUF_OP_UPDATE;
		req.hwnd = static_cast<uint32_t>(reinterpret_cast<uintptr_t>(hwnd));
		req.doc_handle = doc_handle;
		bool ok = send_remote_req(hwnd, &req, out_res) && out_res->ok && out_res->units && out_res->unit_count > 0;
		if (!ok && out_res->units) {
			std::free(out_res->units);
			out_res->units = nullptr;
			out_res->unit_count = 0;
		}
		return ok;
	}

	bool ok = false;
	if (doc->dirty_nodes.empty()) doc->mark_dirty(1);
	StreamBuffer stream;
	if (mutations_build_update(*doc, stream)) {
		out_res->ok = 1;
		out_res->doc_handle = doc_handle;
		out_res->truncated = stream.truncated() ? 1u : 0u;
		out_res->units = stream.take_heap_copy(&out_res->unit_count);
		ok = (out_res->units != nullptr);
	}
	LeaveCriticalSection(&g_bridge_cs);
	return ok;
}

bool browse_bridge_destroy(int32_t doc_handle) {
	ensure_bridge_cs();
	HWND hwnd = nullptr;
	bool is_remote = false;
	bool found = browse_bridge_get_doc_hwnd(doc_handle, &hwnd, &is_remote);
	if (found && is_remote && hwnd && IsWindow(hwnd)) {
		linda_vbuf_copydata_req_t req;
		std::memset(&req, 0, sizeof(req));
		req.op = LINDA_VBUF_OP_DESTROY;
		req.hwnd = static_cast<uint32_t>(reinterpret_cast<uintptr_t>(hwnd));
		req.doc_handle = doc_handle;
		linda_vbuf_result_t res;
		std::memset(&res, 0, sizeof(res));
		send_remote_req(hwnd, &req, &res);
		if (res.units) std::free(res.units);
	}
	EnterCriticalSection(&g_bridge_cs);
	DocRegistry::instance().remove_doc(doc_handle);
	LeaveCriticalSection(&g_bridge_cs);
	return true;
}

bool browse_bridge_activate_node(int32_t doc_handle, int32_t node_id, char *out_method, size_t method_cap) {
	if (out_method && method_cap > 0) out_method[0] = '\0';
	ensure_bridge_cs();
	HWND hwnd = nullptr;
	bool is_remote = false;
	if (!browse_bridge_get_doc_hwnd(doc_handle, &hwnd, &is_remote)) return false;
	if (is_remote) {
		linda_vbuf_copydata_req_t req;
		std::memset(&req, 0, sizeof(req));
		req.op = LINDA_VBUF_OP_ACTIVATE_NODE;
		req.hwnd = static_cast<uint32_t>(reinterpret_cast<uintptr_t>(hwnd));
		req.doc_handle = doc_handle;
		req.node_id = node_id;
		linda_vbuf_result_t res;
		std::memset(&res, 0, sizeof(res));
		bool ok = send_remote_req(hwnd, &req, &res) && res.ok;
		if (ok && out_method && method_cap > 0) {
			std::snprintf(out_method, method_cap, "%s", res.method);
		}
		if (res.units) std::free(res.units);
		return ok;
	}
	EnterCriticalSection(&g_bridge_cs);
	BrowseDoc *doc = DocRegistry::instance().find_doc(doc_handle);
	bool ok = doc ? actions_activate_node(*doc, node_id, out_method, method_cap) : false;
	LeaveCriticalSection(&g_bridge_cs);
	return ok;
}

bool browse_bridge_set_focus(int32_t doc_handle, int32_t node_id) {
	ensure_bridge_cs();
	HWND hwnd = nullptr;
	bool is_remote = false;
	if (!browse_bridge_get_doc_hwnd(doc_handle, &hwnd, &is_remote)) return false;
	if (is_remote) {
		linda_vbuf_copydata_req_t req;
		std::memset(&req, 0, sizeof(req));
		req.op = LINDA_VBUF_OP_SET_FOCUS;
		req.hwnd = static_cast<uint32_t>(reinterpret_cast<uintptr_t>(hwnd));
		req.doc_handle = doc_handle;
		req.node_id = node_id;
		linda_vbuf_result_t res;
		std::memset(&res, 0, sizeof(res));
		bool ok = send_remote_req(hwnd, &req, &res) && res.ok;
		if (res.units) std::free(res.units);
		return ok;
	}
	EnterCriticalSection(&g_bridge_cs);
	BrowseDoc *doc = DocRegistry::instance().find_doc(doc_handle);
	bool ok = doc ? actions_set_focus(*doc, node_id) : false;
	LeaveCriticalSection(&g_bridge_cs);
	return ok;
}

bool browse_bridge_set_selection(
	int32_t doc_handle,
	int32_t start_id,
	int32_t start_offset,
	int32_t end_id,
	int32_t end_offset
) {
	ensure_bridge_cs();
	HWND hwnd = nullptr;
	bool is_remote = false;
	if (!browse_bridge_get_doc_hwnd(doc_handle, &hwnd, &is_remote)) return false;
	if (is_remote) {
		linda_vbuf_copydata_req_t req;
		std::memset(&req, 0, sizeof(req));
		req.op = LINDA_VBUF_OP_SET_SELECTION;
		req.hwnd = static_cast<uint32_t>(reinterpret_cast<uintptr_t>(hwnd));
		req.doc_handle = doc_handle;
		req.node_id = start_id;
		req.start_offset = start_offset;
		req.end_id = end_id;
		req.end_offset = end_offset;
		linda_vbuf_result_t res;
		std::memset(&res, 0, sizeof(res));
		bool ok = send_remote_req(hwnd, &req, &res) && res.ok;
		if (res.units) std::free(res.units);
		return ok;
	}
	EnterCriticalSection(&g_bridge_cs);
	BrowseDoc *doc = DocRegistry::instance().find_doc(doc_handle);
	bool ok = doc ? actions_set_selection(*doc, start_id, start_offset, end_id, end_offset) : false;
	LeaveCriticalSection(&g_bridge_cs);
	return ok;
}

bool browse_bridge_scroll_to_node(int32_t doc_handle, int32_t node_id) {
	ensure_bridge_cs();
	HWND hwnd = nullptr;
	bool is_remote = false;
	if (!browse_bridge_get_doc_hwnd(doc_handle, &hwnd, &is_remote)) return false;
	if (is_remote) {
		linda_vbuf_copydata_req_t req;
		std::memset(&req, 0, sizeof(req));
		req.op = LINDA_VBUF_OP_SCROLL_TO_NODE;
		req.hwnd = static_cast<uint32_t>(reinterpret_cast<uintptr_t>(hwnd));
		req.doc_handle = doc_handle;
		req.node_id = node_id;
		linda_vbuf_result_t res;
		std::memset(&res, 0, sizeof(res));
		bool ok = send_remote_req(hwnd, &req, &res) && res.ok;
		if (res.units) std::free(res.units);
		return ok;
	}
	EnterCriticalSection(&g_bridge_cs);
	BrowseDoc *doc = DocRegistry::instance().find_doc(doc_handle);
	bool ok = doc ? actions_scroll_to_node(*doc, node_id) : false;
	LeaveCriticalSection(&g_bridge_cs);
	return ok;
}

bool browse_bridge_set_value(int32_t doc_handle, int32_t node_id, const wchar_t *val) {
	if (!val) return false;
	ensure_bridge_cs();
	HWND hwnd = nullptr;
	bool is_remote = false;
	if (!browse_bridge_get_doc_hwnd(doc_handle, &hwnd, &is_remote)) return false;
	if (is_remote) {
		linda_vbuf_copydata_req_t req;
		std::memset(&req, 0, sizeof(req));
		req.op = LINDA_VBUF_OP_SET_VALUE;
		req.hwnd = static_cast<uint32_t>(reinterpret_cast<uintptr_t>(hwnd));
		req.doc_handle = doc_handle;
		req.node_id = node_id;
		/* A value longer than the request holds is refused rather than set cut short */
		const size_t cap = sizeof(req.text_arg) / sizeof(req.text_arg[0]);
		if (wcsnlen(val, cap) >= cap) return false;
		wcscpy(req.text_arg, val);
		linda_vbuf_result_t res;
		std::memset(&res, 0, sizeof(res));
		bool ok = send_remote_req(hwnd, &req, &res) && res.ok;
		if (res.units) std::free(res.units);
		return ok;
	}
	EnterCriticalSection(&g_bridge_cs);
	BrowseDoc *doc = DocRegistry::instance().find_doc(doc_handle);
	bool ok = doc ? actions_set_value(*doc, node_id, val) : false;
	LeaveCriticalSection(&g_bridge_cs);
	return ok;
}

bool browse_bridge_get_object(int32_t doc_handle, int32_t node_id, linda_vbuf_result_t *out_res) {
	if (!out_res) return false;
	std::memset(out_res, 0, sizeof(*out_res));
	ensure_bridge_cs();
	HWND hwnd = nullptr;
	bool is_remote = false;
	if (!browse_bridge_get_doc_hwnd(doc_handle, &hwnd, &is_remote)) return false;
	if (is_remote) {
		linda_vbuf_copydata_req_t req;
		std::memset(&req, 0, sizeof(req));
		req.op = LINDA_VBUF_OP_GET_OBJECT;
		req.hwnd = static_cast<uint32_t>(reinterpret_cast<uintptr_t>(hwnd));
		req.doc_handle = doc_handle;
		req.node_id = node_id;
		return send_remote_req(hwnd, &req, out_res) && out_res->ok;
	}
	EnterCriticalSection(&g_bridge_cs);
	BrowseDoc *doc = DocRegistry::instance().find_doc(doc_handle);
	bool ok = doc ? actions_get_object(*doc, node_id, out_res) : false;
	LeaveCriticalSection(&g_bridge_cs);
	return ok;
}

bool browse_bridge_get_focus_node(int32_t doc_handle, int32_t *out_node_id) {
	if (!out_node_id) return false;
	*out_node_id = 0;
	ensure_bridge_cs();
	HWND hwnd = nullptr;
	bool is_remote = false;
	if (!browse_bridge_get_doc_hwnd(doc_handle, &hwnd, &is_remote)) return false;
	if (is_remote) {
		linda_vbuf_copydata_req_t req;
		std::memset(&req, 0, sizeof(req));
		req.op = LINDA_VBUF_OP_GET_FOCUS_NODE;
		req.hwnd = static_cast<uint32_t>(reinterpret_cast<uintptr_t>(hwnd));
		req.doc_handle = doc_handle;
		linda_vbuf_result_t res;
		std::memset(&res, 0, sizeof(res));
		bool ok = send_remote_req(hwnd, &req, &res) && res.ok;
		if (ok) *out_node_id = res.node_id;
		if (res.units) std::free(res.units);
		return ok;
	}
	EnterCriticalSection(&g_bridge_cs);
	BrowseDoc *doc = DocRegistry::instance().find_doc(doc_handle);
	bool ok = false;
	if (doc) {
		*out_node_id = actions_get_focus_node(*doc);
		ok = true;
	}
	LeaveCriticalSection(&g_bridge_cs);
	return ok;
}

bool browse_bridge_get_node_id(
	int32_t doc_handle,
	HWND hwnd,
	uint32_t provider_kind,
	int64_t provider_lres,
	int32_t child_id,
	const char *stable_key_hint,
	int32_t *out_node_id
) {
	if (!out_node_id) {
		discard_lres(provider_kind, provider_lres);
		return false;
	}
	*out_node_id = 0;
	ensure_bridge_cs();
	HWND doc_hwnd = nullptr;
	bool is_remote = false;
	if (!browse_bridge_get_doc_hwnd(doc_handle, &doc_hwnd, &is_remote)) {
		discard_lres(provider_kind, provider_lres);
		return false;
	}
	if (is_remote) {
		if (!doc_hwnd || !IsWindow(doc_hwnd)) {
			discard_lres(provider_kind, provider_lres);
			return false;
		}
		linda_vbuf_copydata_req_t req;
		std::memset(&req, 0, sizeof(req));
		req.op = LINDA_VBUF_OP_GET_NODE_ID;
		req.hwnd = static_cast<uint32_t>(reinterpret_cast<uintptr_t>(hwnd ? hwnd : doc_hwnd));
		req.obj_id = static_cast<int32_t>(provider_kind);
		req.child_id = child_id;
		req.doc_handle = doc_handle;
		req.extra_lres = provider_lres;
		if (stable_key_hint && stable_key_hint[0]) {
			MultiByteToWideChar(CP_UTF8, 0, stable_key_hint, -1, req.text_arg, 1024);
			req.text_arg[1023] = L'\0';
		}
		linda_vbuf_result_t res;
		std::memset(&res, 0, sizeof(res));
		bool sent = send_remote_req(doc_hwnd, &req, &res);
		bool ok = sent && res.ok && res.node_id > 0;
		if (ok) *out_node_id = res.node_id;
		if (!sent && provider_lres != 0) {
			discard_lres(provider_kind, provider_lres);
		}
		if (res.units) std::free(res.units);
		return ok;
	}
	EnterCriticalSection(&g_bridge_cs);
	BrowseDoc *doc = DocRegistry::instance().find_doc(doc_handle);
	int32_t nid = doc
		? actions_get_node_id(*doc, hwnd, provider_kind, provider_lres, child_id, stable_key_hint)
		: 0;
	if (!doc) {
		discard_lres(provider_kind, provider_lres);
	}
	LeaveCriticalSection(&g_bridge_cs);
	if (nid > 0) {
		*out_node_id = nid;
		return true;
	}
	return false;
}

void browse_bridge_on_win_event(DWORD event, HWND hwnd, LONG id_object, LONG id_child) {
	(void)id_object;
	(void)id_child;
	if (!hwnd || !IsWindow(hwnd)) return;
	if (event != EVENT_OBJECT_REORDER && event != EVENT_OBJECT_CREATE &&
		event != EVENT_OBJECT_DESTROY && event != EVENT_OBJECT_NAMECHANGE &&
		event != EVENT_OBJECT_VALUECHANGE && event != EVENT_OBJECT_STATECHANGE &&
		event != 0x8019 /* LIVEREGIONCHANGED */ &&
		event != 0x011E /* IA2_TEXT_INSERTED */ && event != 0x011F /* IA2_TEXT_REMOVED */) {
		return;
	}
	ensure_bridge_cs();
	EnterCriticalSection(&g_bridge_cs);
	DocRegistry &reg = DocRegistry::instance();
	std::vector<int32_t> handles = reg.find_docs_by_hwnd(hwnd);
	for (int32_t dh : handles) {
		BrowseDoc *doc = reg.find_doc(dh);
		if (doc && !doc->destroyed) {
			doc->mark_dirty(1);
		}
	}
	LeaveCriticalSection(&g_bridge_cs);
}

void browse_bridge_on_uia_event(HWND hwnd, int32_t event_id, int32_t prop_id, void *provider_ptr) {
	(void)prop_id;
	(void)provider_ptr;
	if (!hwnd || !IsWindow(hwnd)) return;
	if (event_id != 20024 && event_id != 20015 && event_id != 0 && event_id != 20012) {
		return;
	}
	ensure_bridge_cs();
	EnterCriticalSection(&g_bridge_cs);
	DocRegistry &reg = DocRegistry::instance();
	std::vector<int32_t> handles = reg.find_docs_by_hwnd(hwnd);
	for (int32_t dh : handles) {
		BrowseDoc *doc = reg.find_doc(dh);
		if (doc && !doc->destroyed) {
			if (doc->is_remote && doc->backend == "uia") {
				continue;
			}
			doc->mark_dirty(1);
		}
	}
	LeaveCriticalSection(&g_bridge_cs);
}

void browse_bridge_on_window_destroy(HWND hwnd) {
	if (!hwnd) return;
	ensure_bridge_cs();
	EnterCriticalSection(&g_bridge_cs);
	DocRegistry &reg = DocRegistry::instance();
	std::vector<int32_t> handles = reg.find_docs_by_hwnd(hwnd);
	for (int32_t dh : handles) {
		BrowseDoc *doc = reg.find_doc(dh);
		if (doc) doc->destroyed = true;
	}
	LeaveCriticalSection(&g_bridge_cs);
}

void browse_bridge_mark_remote_dirty(int32_t doc_handle, int32_t node_id) {
	ensure_bridge_cs();
	EnterCriticalSection(&g_bridge_cs);
	BrowseDoc *doc = DocRegistry::instance().find_doc(doc_handle);
	if (doc && !doc->destroyed) {
		doc->mark_dirty(node_id);
	}
	LeaveCriticalSection(&g_bridge_cs);
}

void browse_bridge_poll_mutations(
	void (*emit_update_cb)(int32_t doc_handle, const uint16_t *units, uint32_t unit_count),
	void (*emit_destroy_cb)(int32_t doc_handle)
) {
	ensure_bridge_cs();
	std::vector<int32_t> to_destroy;
	std::vector<int32_t> to_update;

	EnterCriticalSection(&g_bridge_cs);
	ULONGLONG now = GetTickCount64();
	DocRegistry &reg = DocRegistry::instance();
	for (int32_t dh : reg.all_handles()) {
		BrowseDoc *doc = reg.find_doc(dh);
		if (!doc) continue;
		if (doc->destroyed || (doc->hwnd && !IsWindow(doc->hwnd))) {
			to_destroy.push_back(dh);
			continue;
		}
		if (!doc->dirty_nodes.empty() && now >= doc->last_mutation_tick && (now - doc->last_mutation_tick >= 50)) {
			to_update.push_back(dh);
		}
	}
	LeaveCriticalSection(&g_bridge_cs);

	for (int32_t dh : to_destroy) {
		if (emit_destroy_cb) emit_destroy_cb(dh);
		browse_bridge_destroy(dh);
	}

	for (int32_t dh : to_update) {
		linda_vbuf_result_t res;
		if (browse_bridge_update(dh, &res)) {
			if (emit_update_cb && res.units && res.unit_count > 0) {
				emit_update_cb(dh, res.units, res.unit_count);
			}
			if (res.units) std::free(res.units);
		}
	}
}

void browse_bridge_register_remote_doc(int32_t doc_handle, HWND hwnd, const char *backend) {
	ensure_bridge_cs();
	EnterCriticalSection(&g_bridge_cs);
	DocRegistry &reg = DocRegistry::instance();
	reg.remove_doc(doc_handle);
	reg.create_doc(doc_handle, hwnd, backend ? backend : "uia", true);
	LeaveCriticalSection(&g_bridge_cs);
}

bool browse_bridge_get_doc_hwnd(int32_t doc_handle, HWND *out_hwnd, bool *out_is_remote) {
	ensure_bridge_cs();
	EnterCriticalSection(&g_bridge_cs);
	BrowseDoc *doc = DocRegistry::instance().find_doc(doc_handle);
	bool found = false;
	if (doc) {
		if (out_hwnd) *out_hwnd = doc->hwnd;
		if (out_is_remote) *out_is_remote = doc->is_remote;
		found = true;
	}
	LeaveCriticalSection(&g_bridge_cs);
	return found;
}

int32_t browse_bridge_find_doc_for_hwnd(HWND hwnd) {
	if (!hwnd) return 0;
	ensure_bridge_cs();
	EnterCriticalSection(&g_bridge_cs);
	BrowseDoc *doc = DocRegistry::instance().find_doc_by_hwnd(hwnd);
	int32_t dh = doc ? doc->doc_handle : 0;
	LeaveCriticalSection(&g_bridge_cs);
	return dh;
}

void browse_bridge_shutdown(void) {
	ensure_bridge_cs();
	EnterCriticalSection(&g_bridge_cs);
	DocRegistry::instance().remove_all();
	LeaveCriticalSection(&g_bridge_cs);
}

}  // extern "C"
