#define LINDA_BROWSE_BUILD_DLL 1
#include "browse.h"
#include "browse_uia_defs.h"
#include "doc_registry.h"
#include "walkers.h"

#include <cstdlib>
#include <cstring>

using namespace linda_browse;

namespace {

CRITICAL_SECTION g_dll_cs;
INIT_ONCE g_dll_cs_once = INIT_ONCE_STATIC_INIT;
volatile LONG g_dll_cs_ready = 0;
PVOID volatile g_vbuf_sink_hwnd = nullptr;

BOOL CALLBACK init_dll_cs_cb(PINIT_ONCE once, PVOID param, PVOID *ctx) {
	(void)once;
	(void)param;
	(void)ctx;
	InitializeCriticalSection(&g_dll_cs);
	InterlockedExchange(&g_dll_cs_ready, 1);
	return TRUE;
}

void ensure_cs() {
	InitOnceExecuteOnce(&g_dll_cs_once, init_dll_cs_cb, nullptr, nullptr);
}

void send_event_to_vbuf_sink(HWND doc_hwnd, int32_t doc_handle, int32_t node_id) {
	HWND prev_sink = static_cast<HWND>(
		InterlockedCompareExchangePointer(&g_vbuf_sink_hwnd, nullptr, nullptr)
	);
	HWND sink = prev_sink;
	if (!sink || !IsWindow(sink)) {
		sink = FindWindowW(L"LindaWineVbufSink", nullptr);
		if (sink && IsWindow(sink)) {
			InterlockedCompareExchangePointer(
				&g_vbuf_sink_hwnd, static_cast<PVOID>(sink), static_cast<PVOID>(prev_sink)
			);
		} else if (prev_sink) {
			InterlockedCompareExchangePointer(
				&g_vbuf_sink_hwnd, nullptr, static_cast<PVOID>(prev_sink)
			);
		}
	}
	if (!sink || !IsWindow(sink)) return;

	linda_vbuf_copydata_event_t ev;
	std::memset(&ev, 0, sizeof(ev));
	ev.hwnd = static_cast<uint32_t>(reinterpret_cast<uintptr_t>(doc_hwnd));
	ev.doc_handle = doc_handle;
	ev.node_id = node_id;
	ev.kind = 1;

	COPYDATASTRUCT cds;
	cds.dwData = static_cast<ULONG_PTR>(LINDA_COPYDATA_VBUF_EVENT);
	cds.cbData = sizeof(ev);
	cds.lpData = &ev;
	DWORD_PTR res = 0;
	SendMessageTimeoutW(
		sink, WM_COPYDATA, static_cast<WPARAM>(GetCurrentProcessId()), reinterpret_cast<LPARAM>(&cds),
		SMTO_ABORTIFHUNG, 150, &res
	);
}

bool render_with_offered(
	const linda_vbuf_copydata_req_t *req,
	IRawElementProviderSimple *offered,
	linda_vbuf_result_t *out_res
);

/* An lres is a marshalled object behind a global atom, freed only by unmarshalling it */
void discard_lres(uint32_t kind, int64_t lres) {
	if (!lres) return;
	if (kind == 2) {
		IAccessible *pacc = nullptr;
		if (SUCCEEDED(ObjectFromLresult(static_cast<LRESULT>(lres), IID_IAccessible, 0, reinterpret_cast<void **>(&pacc))) &&
			pacc) {
			pacc->Release();
		}
		return;
	}
	IRawElementProviderSimple *raw = nullptr;
	if (SUCCEEDED(ObjectFromLresult(
			static_cast<LRESULT>(lres), IID_IRawElementProviderSimple, 0, reinterpret_cast<void **>(&raw)
		)) &&
		raw) {
		raw->Release();
	}
}

bool render_inproc_doc(const linda_vbuf_copydata_req_t *req, linda_vbuf_result_t *out_res) {
	/* The UIA provider the request offers is taken now, so that it is released whichever walker renders */
	IRawElementProviderSimple *offered = nullptr;
	if (req->extra_lres != 0 &&
		(FAILED(ObjectFromLresult(
			 static_cast<LRESULT>(req->extra_lres),
			 IID_IRawElementProviderSimple,
			 0,
			 reinterpret_cast<void **>(&offered)
		 )) ||
		 !offered)) {
		offered = nullptr;
	}
	bool ok = render_with_offered(req, offered, out_res);
	if (offered) offered->Release();
	return ok;
}

bool render_with_offered(
	const linda_vbuf_copydata_req_t *req,
	IRawElementProviderSimple *offered,
	linda_vbuf_result_t *out_res
) {
	HWND hwnd = reinterpret_cast<HWND>(static_cast<uintptr_t>(req->hwnd));
	if (!hwnd || !IsWindow(hwnd)) return false;

	DocRegistry &reg = DocRegistry::instance();
	if (req->doc_handle > 0) {
		reg.remove_doc(req->doc_handle);
	}

	/* 1. Try MSHTML */
	{
		BrowseDoc *doc = reg.create_doc(req->doc_handle, hwnd, "mshtml", false);
		StreamBuffer stream;
		if (walk_mshtml_render(hwnd, *doc, stream, 0, false)) {
			out_res->ok = 1;
			out_res->doc_handle = doc->doc_handle;
			out_res->root_id = 1;
			out_res->truncated = stream.truncated() ? 1u : 0u;
			std::snprintf(out_res->backend, sizeof(out_res->backend), "%s", "mshtml");
			out_res->units = stream.take_heap_copy(&out_res->unit_count);
			return out_res->units != nullptr;
		}
		reg.remove_doc(doc->doc_handle);
	}

	/* 2. Try UIA in-proc provider if extra_lres or WM_GETOBJECT returned one */
	if (offered) {
		IRawElementProviderSimple *raw = offered;
		raw->AddRef();
		{
			BrowseDoc *doc = reg.create_doc(req->doc_handle, hwnd, "uia", false);
			doc->doc_com_ptr = raw; /* Takes ownership of ref */
			StreamBuffer stream;
			if (walk_uia_render(hwnd, true, *doc, stream, 0, false)) {
				out_res->ok = 1;
				out_res->doc_handle = doc->doc_handle;
				out_res->root_id = 1;
				out_res->truncated = stream.truncated() ? 1u : 0u;
				std::snprintf(out_res->backend, sizeof(out_res->backend), "%s", "uia");
				out_res->units = stream.take_heap_copy(&out_res->unit_count);
				return out_res->units != nullptr;
			}
			reg.remove_doc(doc->doc_handle);
		}
	}

	/* 3. Try IA2 / MSAA */
	{
		BrowseDoc *doc = reg.create_doc(req->doc_handle, hwnd, "ia2", false);
		StreamBuffer stream;
		if (walk_ia2_render(hwnd, req->obj_id ? req->obj_id : OBJID_CLIENT, req->child_id, *doc, stream, 0, false)) {
			out_res->ok = 1;
			out_res->doc_handle = doc->doc_handle;
			out_res->root_id = 1;
			out_res->truncated = stream.truncated() ? 1u : 0u;
			std::snprintf(out_res->backend, sizeof(out_res->backend), "%s", "ia2");
			out_res->units = stream.take_heap_copy(&out_res->unit_count);
			return out_res->units != nullptr;
		}
		reg.remove_doc(doc->doc_handle);
	}

	/* 4. Try Read-only Win32 RichEdit/Edit */
	{
		BrowseDoc *doc = reg.create_doc(req->doc_handle, hwnd, "richedit", false);
		StreamBuffer stream;
		if (walk_win32_text_render(hwnd, *doc, stream, 0, false)) {
			out_res->ok = 1;
			out_res->doc_handle = doc->doc_handle;
			out_res->root_id = 1;
			out_res->truncated = stream.truncated() ? 1u : 0u;
			std::snprintf(out_res->backend, sizeof(out_res->backend), "%s", "richedit");
			out_res->units = stream.take_heap_copy(&out_res->unit_count);
			return out_res->units != nullptr;
		}
		reg.remove_doc(doc->doc_handle);
	}

	return false;
}

}  // namespace

extern "C" {

LINDA_BROWSE_EXPORT int WINAPI LindaBrowseDispatch(
	const linda_vbuf_copydata_req_t *req,
	linda_vbuf_result_t *out_res
) {
	if (!req || !out_res) return 0;
	std::memset(out_res, 0, sizeof(*out_res));
	ensure_cs();

	/* The request comes by WM_COPYDATA, which any process may send: its text is ended here */
	linda_vbuf_copydata_req_t terminated = *req;
	terminated.text_arg[sizeof(terminated.text_arg) / sizeof(terminated.text_arg[0]) - 1] = L'\0';
	req = &terminated;

	if (req->reply_hwnd) {
		HWND rhw = reinterpret_cast<HWND>(static_cast<uintptr_t>(req->reply_hwnd));
		wchar_t cls[64] = {};
		if (rhw && IsWindow(rhw) && GetClassNameW(rhw, cls, 64) > 0 && wcscmp(cls, L"LindaWineVbufSink") == 0) {
			InterlockedExchangePointer(&g_vbuf_sink_hwnd, static_cast<PVOID>(rhw));
		}
	}

	EnterCriticalSection(&g_dll_cs);
	DocRegistry &reg = DocRegistry::instance();
	reg.prune_dead_hwnds();
	bool ok = false;

	switch (req->op) {
	case LINDA_VBUF_OP_RENDER:
		ok = render_inproc_doc(req, out_res);
		break;
	case LINDA_VBUF_OP_UPDATE: {
		BrowseDoc *doc = reg.find_doc(req->doc_handle);
		if (doc) {
			if (doc->dirty_nodes.empty()) {
				doc->mark_dirty(1);
			}
			StreamBuffer stream;
			if (mutations_build_update(*doc, stream)) {
				out_res->ok = 1;
				out_res->doc_handle = doc->doc_handle;
				out_res->truncated = stream.truncated() ? 1u : 0u;
				out_res->units = stream.take_heap_copy(&out_res->unit_count);
				ok = (out_res->units != nullptr);
			}
		}
		break;
	}
	case LINDA_VBUF_OP_DESTROY:
		if (req->doc_handle > 0) {
			reg.remove_doc(req->doc_handle);
		} else if (req->hwnd != 0) {
			reg.remove_docs_by_hwnd(reinterpret_cast<HWND>(static_cast<uintptr_t>(req->hwnd)));
		}
		out_res->ok = 1;
		out_res->doc_handle = req->doc_handle;
		ok = true;
		break;
	case LINDA_VBUF_OP_ACTIVATE_NODE: {
		BrowseDoc *doc = reg.find_doc(req->doc_handle);
		if (doc && actions_activate_node(*doc, req->node_id, out_res->method, sizeof(out_res->method))) {
			out_res->ok = 1;
			out_res->doc_handle = doc->doc_handle;
			out_res->node_id = req->node_id;
			ok = true;
		}
		break;
	}
	case LINDA_VBUF_OP_SET_FOCUS: {
		BrowseDoc *doc = reg.find_doc(req->doc_handle);
		if (doc && actions_set_focus(*doc, req->node_id)) {
			out_res->ok = 1;
			out_res->doc_handle = doc->doc_handle;
			out_res->node_id = req->node_id;
			ok = true;
		}
		break;
	}
	case LINDA_VBUF_OP_SET_SELECTION: {
		BrowseDoc *doc = reg.find_doc(req->doc_handle);
		if (doc &&
			actions_set_selection(*doc, req->node_id, req->start_offset, req->end_id, req->end_offset)) {
			out_res->ok = 1;
			out_res->doc_handle = doc->doc_handle;
			ok = true;
		}
		break;
	}
	case LINDA_VBUF_OP_SCROLL_TO_NODE: {
		BrowseDoc *doc = reg.find_doc(req->doc_handle);
		if (doc && actions_scroll_to_node(*doc, req->node_id)) {
			out_res->ok = 1;
			out_res->doc_handle = doc->doc_handle;
			out_res->node_id = req->node_id;
			ok = true;
		}
		break;
	}
	case LINDA_VBUF_OP_GET_OBJECT: {
		BrowseDoc *doc = reg.find_doc(req->doc_handle);
		if (doc && actions_get_object(*doc, req->node_id, out_res)) {
			ok = true;
		}
		break;
	}
	case LINDA_VBUF_OP_GET_FOCUS_NODE: {
		BrowseDoc *doc = reg.find_doc(req->doc_handle);
		if (doc) {
			out_res->ok = 1;
			out_res->doc_handle = doc->doc_handle;
			out_res->node_id = actions_get_focus_node(*doc);
			ok = true;
		}
		break;
	}
	case LINDA_VBUF_OP_GET_NODE_ID: {
		BrowseDoc *doc = reg.find_doc(req->doc_handle);
		if (!doc) {
			discard_lres(static_cast<uint32_t>(req->obj_id), req->extra_lres);
		}
		if (doc) {
			char key_hint[1024];
			key_hint[0] = '\0';
			if (req->text_arg[0] != L'\0') {
				WideCharToMultiByte(CP_UTF8, 0, req->text_arg, -1, key_hint, sizeof(key_hint), nullptr, nullptr);
				key_hint[sizeof(key_hint) - 1] = '\0';
			}
			HWND target_hwnd = reinterpret_cast<HWND>(static_cast<uintptr_t>(req->hwnd));
			int32_t nid = actions_get_node_id(
				*doc,
				target_hwnd,
				static_cast<uint32_t>(req->obj_id),
				req->extra_lres,
				req->child_id,
				key_hint
			);
			if (nid > 0) {
				out_res->ok = 1;
				out_res->doc_handle = doc->doc_handle;
				out_res->node_id = nid;
				ok = true;
			}
		}
		break;
	}
	case LINDA_VBUF_OP_SET_VALUE: {
		BrowseDoc *doc = reg.find_doc(req->doc_handle);
		if (doc && actions_set_value(*doc, req->node_id, req->text_arg)) {
			out_res->ok = 1;
			out_res->doc_handle = doc->doc_handle;
			out_res->node_id = req->node_id;
			ok = true;
		}
		break;
	}
	default:
		break;
	}

	LeaveCriticalSection(&g_dll_cs);
	return ok ? 1 : 0;
}

LINDA_BROWSE_EXPORT void WINAPI LindaBrowseNotifyUiaEvent(
	HWND hwnd,
	void *provider_ptr,
	int32_t event_id,
	int32_t prop_id
) {
	(void)prop_id;
	/* Only structure, text, name, value, toggle, selection, or live region events invalidate VBuf */
	if (event_id != 0 && event_id != UIA_LiveRegionChangedEventId &&
		event_id != UIA_Text_TextChangedEventId &&
		event_id != UIA_StructureChangedEventId &&
		event_id != UIA_AutomationPropertyChangedEventId &&
		event_id != 20012 /* SelectionItem_ElementSelected */) {
		return;
	}
	ensure_cs();
	EnterCriticalSection(&g_dll_cs);
	DocRegistry &reg = DocRegistry::instance();
	std::vector<int32_t> handles = reg.find_docs_by_hwnd(hwnd);
	std::vector<std::pair<int32_t, int32_t>> to_notify;
	for (int32_t dh : handles) {
		BrowseDoc *doc = reg.find_doc(dh);
		if (!doc) continue;
		int32_t nid = 1;
		if (provider_ptr) {
			std::string key = uia_provider_stable_key(provider_ptr, 0);
			int32_t found = doc->find_id_by_key(key);
			if (found > 0) nid = found;
		}
		doc->mark_dirty(nid);
		to_notify.emplace_back(dh, nid);
	}
	LeaveCriticalSection(&g_dll_cs);

	for (const auto &p : to_notify) {
		send_event_to_vbuf_sink(hwnd, p.first, p.second);
	}
}

LINDA_BROWSE_EXPORT void WINAPI LindaBrowseReleaseDoc(int32_t doc_handle) {
	ensure_cs();
	EnterCriticalSection(&g_dll_cs);
	DocRegistry::instance().remove_doc(doc_handle);
	LeaveCriticalSection(&g_dll_cs);
}

LINDA_BROWSE_EXPORT void WINAPI LindaBrowseReleaseAll(void) {
	ensure_cs();
	EnterCriticalSection(&g_dll_cs);
	DocRegistry::instance().remove_all();
	LeaveCriticalSection(&g_dll_cs);
}

LINDA_BROWSE_EXPORT void WINAPI LindaBrowseFree(void *ptr) {
	std::free(ptr);
}

BOOL WINAPI DllMain(HINSTANCE hinstDLL, DWORD fdwReason, LPVOID lpvReserved) {
	(void)hinstDLL;
	if (fdwReason == DLL_PROCESS_ATTACH) {
		ensure_cs();
		DisableThreadLibraryCalls(hinstDLL);
	} else if (fdwReason == DLL_PROCESS_DETACH && lpvReserved == nullptr) {
		if (InterlockedCompareExchange(&g_dll_cs_ready, 0, 1) == 1) {
			DocRegistry::instance().remove_all();
			DeleteCriticalSection(&g_dll_cs);
		}
	}
	return TRUE;
}

}  // extern "C"
