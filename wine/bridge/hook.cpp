#include "bridge.h"
#include "browse.h"

#include <tlhelp32.h>
#include <uiautomation.h>

#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static HMODULE g_self_mod = NULL;
static DWORD g_tls_idx = TLS_OUT_OF_INDEXES;
static volatile LONG g_k32_patched = 0;
static volatile LONG g_uia_patched = 0;
static CRITICAL_SECTION g_patch_cs;
static volatile LONG g_patch_cs_init = 0;
static int g_patch_depth = 0;
static HMODULE g_last_uia_mod = NULL;
static volatile LONG g_self_pinned = 0;
static volatile UINT g_msg_get_uia = 0;

typedef LONG(NTAPI *pfn_LdrLockLoaderLock)(ULONG flags, ULONG *disposition, ULONG_PTR *cookie);
typedef LONG(NTAPI *pfn_LdrUnlockLoaderLock)(ULONG flags, ULONG_PTR cookie);
static pfn_LdrLockLoaderLock g_ldr_lock = NULL;
static pfn_LdrUnlockLoaderLock g_ldr_unlock = NULL;

typedef int(WINAPI *pfn_LindaBrowseDispatch)(const linda_vbuf_copydata_req_t *, linda_vbuf_result_t *);
typedef void(WINAPI *pfn_LindaBrowseNotifyUiaEvent)(HWND, void *, int32_t, int32_t);
typedef void(WINAPI *pfn_LindaBrowseReleaseAll)(void);
typedef void(WINAPI *pfn_LindaBrowseFree)(void *);

static HMODULE g_browse_mod = NULL;
static pfn_LindaBrowseDispatch g_browse_dispatch = NULL;
static pfn_LindaBrowseNotifyUiaEvent g_browse_notify_uia = NULL;
static pfn_LindaBrowseReleaseAll g_browse_release_all = NULL;
static pfn_LindaBrowseFree g_browse_free = NULL;
static volatile LONG g_browse_map_seq = 1;

typedef struct {
	int in_get_uia;
	bool has_result;
	LRESULT result;
} hook_tls_t;

typedef LRESULT(WINAPI *pfn_UiaReturnRawElementProvider)(
	HWND hwnd, WPARAM wParam, LPARAM lParam, IRawElementProviderSimple *elprov
);
typedef HRESULT(WINAPI *pfn_UiaRaiseAutomationEvent)(IRawElementProviderSimple *pProvider, EVENTID id);
typedef HRESULT(WINAPI *pfn_UiaRaiseAutomationPropertyChangedEvent)(
	IRawElementProviderSimple *pProvider, PROPERTYID id, VARIANT oldVal, VARIANT newVal
);
typedef HRESULT(WINAPI *pfn_UiaRaiseStructureChangedEvent)(
	IRawElementProviderSimple *pProvider, StructureChangeType changeType, int *pRuntimeId, int cRuntimeIdLen
);
typedef HRESULT(WINAPI *pfn_UiaRaiseNotificationEvent)(
	IRawElementProviderSimple *pProvider,
	int notificationKind,
	int notificationProcessing,
	BSTR displayString,
	BSTR activityId
);
typedef BOOL(WINAPI *pfn_UiaClientsAreListening)(void);
typedef FARPROC(WINAPI *pfn_GetProcAddress)(HMODULE hModule, LPCSTR lpProcName);
typedef HMODULE(WINAPI *pfn_LoadLibraryA)(LPCSTR lpLibFileName);
typedef HMODULE(WINAPI *pfn_LoadLibraryW)(LPCWSTR lpLibFileName);
typedef HMODULE(WINAPI *pfn_LoadLibraryExA)(LPCSTR lpLibFileName, HANDLE hFile, DWORD dwFlags);
typedef HMODULE(WINAPI *pfn_LoadLibraryExW)(LPCWSTR lpLibFileName, HANDLE hFile, DWORD dwFlags);

static pfn_UiaReturnRawElementProvider g_orig_UiaReturnRawElementProvider = NULL;
static pfn_UiaRaiseAutomationEvent g_orig_UiaRaiseAutomationEvent = NULL;
static pfn_UiaRaiseAutomationPropertyChangedEvent g_orig_UiaRaiseAutomationPropertyChangedEvent = NULL;
static pfn_UiaRaiseStructureChangedEvent g_orig_UiaRaiseStructureChangedEvent = NULL;
static pfn_UiaRaiseNotificationEvent g_orig_UiaRaiseNotificationEvent = NULL;
static pfn_UiaClientsAreListening g_orig_UiaClientsAreListening = NULL;
static pfn_GetProcAddress g_orig_GetProcAddress = NULL;
static pfn_LoadLibraryA g_orig_LoadLibraryA = NULL;
static pfn_LoadLibraryW g_orig_LoadLibraryW = NULL;
static pfn_LoadLibraryExA g_orig_LoadLibraryExA = NULL;
static pfn_LoadLibraryExW g_orig_LoadLibraryExW = NULL;

static void ensure_uia_patched(HMODULE extra_mod);
static HMODULE WINAPI My_LoadLibraryA(LPCSTR lpLibFileName);
static HMODULE WINAPI My_LoadLibraryW(LPCWSTR lpLibFileName);
static HMODULE WINAPI My_LoadLibraryExA(LPCSTR lpLibFileName, HANDLE hFile, DWORD dwFlags);
static HMODULE WINAPI My_LoadLibraryExW(LPCWSTR lpLibFileName, HANDLE hFile, DWORD dwFlags);

static void reset_uia_orig_ptrs(void) {
	g_orig_UiaReturnRawElementProvider = NULL;
	g_orig_UiaRaiseAutomationEvent = NULL;
	g_orig_UiaRaiseAutomationPropertyChangedEvent = NULL;
	g_orig_UiaRaiseStructureChangedEvent = NULL;
	g_orig_UiaRaiseNotificationEvent = NULL;
	g_orig_UiaClientsAreListening = NULL;
}

static hook_tls_t *get_tls(void) {
	if (g_tls_idx == TLS_OUT_OF_INDEXES) {
		return NULL;
	}
	hook_tls_t *t = (hook_tls_t *)TlsGetValue(g_tls_idx);
	if (!t) {
		t = (hook_tls_t *)calloc(1, sizeof(hook_tls_t));
		if (t) {
			TlsSetValue(g_tls_idx, t);
		}
	}
	return t;
}

static HWND get_sink_hwnd(void) {
	return FindWindowW(LINDA_SINK_WINDOW_CLASS, NULL);
}

static void discard_local_lres(int64_t lres) {
	if (!lres) {
		return;
	}
	IRawElementProviderSimple *raw = NULL;
	if (SUCCEEDED(ObjectFromLresult((LRESULT)lres, IID_IRawElementProviderSimple, 0, (void **)&raw)) && raw) {
		raw->Release();
	}
}

static bool send_copydata(DWORD tag, const void *data, DWORD size, bool *out_timed_out) {
	if (out_timed_out) {
		*out_timed_out = false;
	}
	HWND sink = get_sink_hwnd();
	if (!sink) {
		return false;
	}
	COPYDATASTRUCT cds;
	cds.dwData = (ULONG_PTR)tag;
	cds.cbData = size;
	cds.lpData = (PVOID)data;
	DWORD_PTR res = 0;
	/* SMTO_ABORTIFHUNG without SMTO_BLOCK prevents mutual deadlock with the bridge's UIA root query */
	SetLastError(0);
	LRESULT ok = SendMessageTimeoutW(
		sink, WM_COPYDATA, (WPARAM)GetCurrentProcessId(), (LPARAM)&cds, SMTO_ABORTIFHUNG, 200, &res
	);
	if (!ok && out_timed_out && GetLastError() == ERROR_TIMEOUT) {
		*out_timed_out = true;
	}
	return ok != 0;
}

static HWND extract_hwnd_from_provider(IRawElementProviderSimple *p, int depth) {
	if (!p || depth > 2) {
		return NULL;
	}
	VARIANT v;
	VariantInit(&v);
	HWND hw = NULL;
	if (SUCCEEDED(p->GetPropertyValue(UIA_NativeWindowHandlePropertyId, &v))) {
		if (v.vt == VT_I4 && v.lVal != 0) {
			hw = (HWND)(intptr_t)v.lVal;
		} else if (v.vt == VT_I8 && v.llVal != 0) {
			hw = (HWND)(intptr_t)v.llVal;
		}
	}
	VariantClear(&v);
	if (hw && IsWindow(hw)) {
		return hw;
	}
	IOleWindow *ow = NULL;
	if (SUCCEEDED(p->QueryInterface(IID_IOleWindow, (void **)&ow)) && ow) {
		HWND owh = NULL;
		if (SUCCEEDED(ow->GetWindow(&owh)) && owh && IsWindow(owh)) {
			hw = owh;
		}
		ow->Release();
		if (hw) {
			return hw;
		}
	}
	IRawElementProviderSimple *host = NULL;
	if (SUCCEEDED(p->get_HostRawElementProvider(&host)) && host) {
		hw = extract_hwnd_from_provider(host, depth + 1);
		host->Release();
		if (hw) {
			return hw;
		}
	}
	return NULL;
}

static HWND resolve_provider_hwnd(IRawElementProviderSimple *raw) {
	if (raw) {
		HWND hw = extract_hwnd_from_provider(raw, 0);
		if (hw) {
			return hw;
		}
		IRawElementProviderFragment *frag = NULL;
		if (SUCCEEDED(raw->QueryInterface(IID_IRawElementProviderFragment, (void **)&frag)) && frag) {
			IRawElementProviderFragmentRoot *froot = NULL;
			if (SUCCEEDED(frag->get_FragmentRoot(&froot)) && froot) {
				IRawElementProviderSimple *rraw = NULL;
				if (SUCCEEDED(froot->QueryInterface(IID_IRawElementProviderSimple, (void **)&rraw)) && rraw) {
					hw = extract_hwnd_from_provider(rraw, 0);
					rraw->Release();
				}
				froot->Release();
			}
			frag->Release();
		}
		if (hw) {
			return hw;
		}
	}
	HWND hwnd = GetFocus();
	if (!hwnd) {
		hwnd = GetActiveWindow();
	}
	return hwnd;
}

static void fill_provider_basic(IRawElementProviderSimple *raw, linda_hook_uia_msg_t *msg) {
	if (!raw) {
		return;
	}
	VARIANT v;
	VariantInit(&v);
	bool is_pw = false;
	if (SUCCEEDED(raw->GetPropertyValue(UIA_IsPasswordPropertyId, &v)) && v.vt == VT_BOOL &&
		v.boolVal != VARIANT_FALSE) {
		is_pw = true;
	}
	VariantClear(&v);
	if (SUCCEEDED(raw->GetPropertyValue(UIA_ControlTypePropertyId, &v)) && v.vt == VT_I4) {
		msg->control_type = (int32_t)v.lVal;
	}
	VariantClear(&v);
	if (SUCCEEDED(raw->GetPropertyValue(UIA_NamePropertyId, &v)) && v.vt == VT_BSTR && v.bstrVal) {
		wcsncpy(msg->name, v.bstrVal, 255);
		msg->name[255] = L'\0';
		if (is_pw) {
			for (size_t i = 0; msg->name[i]; ++i) msg->name[i] = L'*';
		}
	}
	VariantClear(&v);
}

static LRESULT WINAPI My_UiaReturnRawElementProvider(
	HWND hwnd, WPARAM wParam, LPARAM lParam, IRawElementProviderSimple *elprov
) {
	hook_tls_t *t = get_tls();
	if (t && t->in_get_uia > 0 && elprov) {
		LRESULT lres = LresultFromObject(IID_IRawElementProviderSimple, 0, (LPUNKNOWN)elprov);
		t->result = lres;
		t->has_result = true;
		return 0;
	}
	if (g_orig_UiaReturnRawElementProvider &&
		GetModuleHandleW(L"uiautomationcore.dll") == g_last_uia_mod) {
		return g_orig_UiaReturnRawElementProvider(hwnd, wParam, lParam, elprov);
	}
	return 0;
}

static HRESULT WINAPI My_UiaRaiseAutomationEvent(IRawElementProviderSimple *pProvider, EVENTID id) {
	if (get_sink_hwnd()) {
		linda_hook_uia_msg_t msg;
		memset(&msg, 0, sizeof(msg));
		msg.event_kind = LINDA_UIA_EV_AUTOMATION;
		msg.hwnd = (uint64_t)(uintptr_t)resolve_provider_hwnd(pProvider);
		msg.win_pid = GetCurrentProcessId();
		msg.thread_id = GetCurrentThreadId();
		msg.uia_event_id = (int32_t)id;
		fill_provider_basic(pProvider, &msg);
		if (pProvider) {
			msg.provider_lres = (int64_t)LresultFromObject(IID_IRawElementProviderSimple, 0, (LPUNKNOWN)pProvider);
		}
		bool timed_out = false;
		if (!send_copydata(LINDA_COPYDATA_UIA_EVENT, &msg, sizeof(msg), &timed_out) && !timed_out) {
			discard_local_lres(msg.provider_lres);
		}
		if (g_browse_notify_uia) {
			g_browse_notify_uia((HWND)(uintptr_t)msg.hwnd, pProvider, (int32_t)id, 0);
		}
	}
	if (g_orig_UiaRaiseAutomationEvent &&
		GetModuleHandleW(L"uiautomationcore.dll") == g_last_uia_mod) {
		return g_orig_UiaRaiseAutomationEvent(pProvider, id);
	}
	return S_OK;
}

static HRESULT WINAPI My_UiaRaiseAutomationPropertyChangedEvent(
	IRawElementProviderSimple *pProvider, PROPERTYID id, VARIANT oldVal, VARIANT newVal
) {
	if (get_sink_hwnd()) {
		linda_hook_uia_msg_t msg;
		memset(&msg, 0, sizeof(msg));
		msg.event_kind = LINDA_UIA_EV_PROPCHANGED;
		msg.hwnd = (uint64_t)(uintptr_t)resolve_provider_hwnd(pProvider);
		msg.win_pid = GetCurrentProcessId();
		msg.thread_id = GetCurrentThreadId();
		msg.prop_id = (int32_t)id;
		fill_provider_basic(pProvider, &msg);

		bool is_pw = false;
		if (pProvider) {
			VARIANT vpw;
			VariantInit(&vpw);
			if (SUCCEEDED(pProvider->GetPropertyValue(UIA_IsPasswordPropertyId, &vpw)) &&
				vpw.vt == VT_BOOL && vpw.boolVal != VARIANT_FALSE) {
				is_pw = true;
			}
			VariantClear(&vpw);
		}
		if (newVal.vt == VT_BSTR && newVal.bstrVal) {
			wcsncpy(msg.str_val, newVal.bstrVal, 511);
			msg.str_val[511] = L'\0';
			if (is_pw) {
				for (size_t i = 0; msg.str_val[i]; ++i) msg.str_val[i] = L'*';
			}
		} else if (newVal.vt == VT_I4) {
			msg.has_num = 1;
			msg.num_val = (double)newVal.lVal;
		} else if (newVal.vt == VT_R8) {
			msg.has_num = 1;
			msg.num_val = newVal.dblVal;
		} else if (newVal.vt == VT_BOOL) {
			msg.has_bool = 1;
			msg.bool_val = (newVal.boolVal != VARIANT_FALSE) ? 1 : 0;
		}
		if (pProvider) {
			msg.provider_lres = (int64_t)LresultFromObject(IID_IRawElementProviderSimple, 0, (LPUNKNOWN)pProvider);
		}
		bool timed_out = false;
		if (!send_copydata(LINDA_COPYDATA_UIA_EVENT, &msg, sizeof(msg), &timed_out) && !timed_out) {
			discard_local_lres(msg.provider_lres);
		}
		if (g_browse_notify_uia) {
			g_browse_notify_uia((HWND)(uintptr_t)msg.hwnd, pProvider, 20004 /* PropertyChanged */, (int32_t)id);
		}
	}
	if (g_orig_UiaRaiseAutomationPropertyChangedEvent &&
		GetModuleHandleW(L"uiautomationcore.dll") == g_last_uia_mod) {
		return g_orig_UiaRaiseAutomationPropertyChangedEvent(pProvider, id, oldVal, newVal);
	}
	return S_OK;
}

static HRESULT WINAPI My_UiaRaiseStructureChangedEvent(
	IRawElementProviderSimple *pProvider, StructureChangeType changeType, int *pRuntimeId, int cRuntimeIdLen
) {
	if (get_sink_hwnd()) {
		linda_hook_uia_msg_t msg;
		memset(&msg, 0, sizeof(msg));
		msg.event_kind = LINDA_UIA_EV_STRUCTURE;
		msg.hwnd = (uint64_t)(uintptr_t)resolve_provider_hwnd(pProvider);
		msg.win_pid = GetCurrentProcessId();
		msg.thread_id = GetCurrentThreadId();
		msg.struct_change_type = (int32_t)changeType;
		fill_provider_basic(pProvider, &msg);
		if (pProvider) {
			msg.provider_lres = (int64_t)LresultFromObject(IID_IRawElementProviderSimple, 0, (LPUNKNOWN)pProvider);
		}
		bool timed_out = false;
		if (!send_copydata(LINDA_COPYDATA_UIA_EVENT, &msg, sizeof(msg), &timed_out) && !timed_out) {
			discard_local_lres(msg.provider_lres);
		}
		if (g_browse_notify_uia) {
			g_browse_notify_uia((HWND)(uintptr_t)msg.hwnd, pProvider, 20015 /* StructureChanged */, 0);
		}
	}
	if (g_orig_UiaRaiseStructureChangedEvent &&
		GetModuleHandleW(L"uiautomationcore.dll") == g_last_uia_mod) {
		return g_orig_UiaRaiseStructureChangedEvent(pProvider, changeType, pRuntimeId, cRuntimeIdLen);
	}
	return S_OK;
}

static HRESULT WINAPI My_UiaRaiseNotificationEvent(
	IRawElementProviderSimple *pProvider,
	int notificationKind,
	int notificationProcessing,
	BSTR displayString,
	BSTR activityId
) {
	(void)notificationKind;
	(void)activityId;
	if (get_sink_hwnd()) {
		linda_hook_uia_msg_t msg;
		memset(&msg, 0, sizeof(msg));
		msg.event_kind = LINDA_UIA_EV_AUTOMATION;
		msg.hwnd = (uint64_t)(uintptr_t)resolve_provider_hwnd(pProvider);
		msg.win_pid = GetCurrentProcessId();
		msg.thread_id = GetCurrentThreadId();
		msg.uia_event_id = 20024; /* UIA_LiveRegionChangedEventId */
		msg.prop_id = notificationProcessing;
		msg.has_num = 1;
		msg.num_val = (double)notificationKind;
		fill_provider_basic(pProvider, &msg);
		if (displayString && displayString[0]) {
			wcsncpy(msg.str_val, displayString, 511);
			msg.str_val[511] = L'\0';
		}
		if (pProvider) {
			msg.provider_lres = (int64_t)LresultFromObject(IID_IRawElementProviderSimple, 0, (LPUNKNOWN)pProvider);
		}
		bool timed_out = false;
		if (!send_copydata(LINDA_COPYDATA_UIA_EVENT, &msg, sizeof(msg), &timed_out) && !timed_out) {
			discard_local_lres(msg.provider_lres);
		}
	}
	if (g_orig_UiaRaiseNotificationEvent &&
		GetModuleHandleW(L"uiautomationcore.dll") == g_last_uia_mod) {
		return g_orig_UiaRaiseNotificationEvent(
			pProvider, notificationKind, notificationProcessing, displayString, activityId
		);
	}
	return S_OK;
}

static BOOL WINAPI My_UiaClientsAreListening(void) {
	if (get_sink_hwnd()) {
		return TRUE;
	}
	if (g_orig_UiaClientsAreListening &&
		GetModuleHandleW(L"uiautomationcore.dll") == g_last_uia_mod) {
		return g_orig_UiaClientsAreListening();
	}
	return FALSE;
}

static FARPROC WINAPI My_GetProcAddress(HMODULE hModule, LPCSTR lpProcName) {
	FARPROC orig = g_orig_GetProcAddress ? g_orig_GetProcAddress(hModule, lpProcName) : NULL;
	if (!orig || ((ULONG_PTR)lpProcName >> 16) == 0) {
		return orig;
	}
	HMODULE uia_mod = GetModuleHandleW(L"uiautomationcore.dll");
	if (uia_mod && hModule == uia_mod) {
		if (uia_mod != g_last_uia_mod) {
			ensure_uia_patched(NULL);
		}
		if (strcmp(lpProcName, "UiaReturnRawElementProvider") == 0) {
			if (!g_orig_UiaReturnRawElementProvider) {
				g_orig_UiaReturnRawElementProvider = (pfn_UiaReturnRawElementProvider)(void *)orig;
			}
			return (FARPROC)(void *)My_UiaReturnRawElementProvider;
		}
		if (strcmp(lpProcName, "UiaRaiseAutomationEvent") == 0) {
			if (!g_orig_UiaRaiseAutomationEvent) {
				g_orig_UiaRaiseAutomationEvent = (pfn_UiaRaiseAutomationEvent)(void *)orig;
			}
			return (FARPROC)(void *)My_UiaRaiseAutomationEvent;
		}
		if (strcmp(lpProcName, "UiaRaiseAutomationPropertyChangedEvent") == 0) {
			if (!g_orig_UiaRaiseAutomationPropertyChangedEvent) {
				g_orig_UiaRaiseAutomationPropertyChangedEvent =
					(pfn_UiaRaiseAutomationPropertyChangedEvent)(void *)orig;
			}
			return (FARPROC)(void *)My_UiaRaiseAutomationPropertyChangedEvent;
		}
		if (strcmp(lpProcName, "UiaRaiseStructureChangedEvent") == 0) {
			if (!g_orig_UiaRaiseStructureChangedEvent) {
				g_orig_UiaRaiseStructureChangedEvent = (pfn_UiaRaiseStructureChangedEvent)(void *)orig;
			}
			return (FARPROC)(void *)My_UiaRaiseStructureChangedEvent;
		}
		if (strcmp(lpProcName, "UiaRaiseNotificationEvent") == 0) {
			if (!g_orig_UiaRaiseNotificationEvent) {
				g_orig_UiaRaiseNotificationEvent = (pfn_UiaRaiseNotificationEvent)(void *)orig;
			}
			return (FARPROC)(void *)My_UiaRaiseNotificationEvent;
		}
		if (strcmp(lpProcName, "UiaClientsAreListening") == 0) {
			if (!g_orig_UiaClientsAreListening) {
				g_orig_UiaClientsAreListening = (pfn_UiaClientsAreListening)(void *)orig;
			}
			return (FARPROC)(void *)My_UiaClientsAreListening;
		}
	}
	HMODULE k32_mod = GetModuleHandleW(L"kernel32.dll");
	HMODULE kbase_mod = GetModuleHandleW(L"kernelbase.dll");
	if ((k32_mod && hModule == k32_mod) || (kbase_mod && hModule == kbase_mod)) {
		if (strcmp(lpProcName, "GetProcAddress") == 0 && g_orig_GetProcAddress) {
			return (FARPROC)(void *)My_GetProcAddress;
		}
		if (strcmp(lpProcName, "LoadLibraryA") == 0 && g_orig_LoadLibraryA) {
			return (FARPROC)(void *)My_LoadLibraryA;
		}
		if (strcmp(lpProcName, "LoadLibraryW") == 0 && g_orig_LoadLibraryW) {
			return (FARPROC)(void *)My_LoadLibraryW;
		}
		if (strcmp(lpProcName, "LoadLibraryExA") == 0 && g_orig_LoadLibraryExA) {
			return (FARPROC)(void *)My_LoadLibraryExA;
		}
		if (strcmp(lpProcName, "LoadLibraryExW") == 0 && g_orig_LoadLibraryExW) {
			return (FARPROC)(void *)My_LoadLibraryExW;
		}
	}
	return orig;
}

#ifndef LOAD_LIBRARY_AS_DATAFILE_EXCLUSIVE
#define LOAD_LIBRARY_AS_DATAFILE_EXCLUSIVE 0x00000040
#endif
#ifndef LOAD_LIBRARY_AS_IMAGE_RESOURCE
#define LOAD_LIBRARY_AS_IMAGE_RESOURCE 0x00000020
#endif
static const DWORD LINDA_DATAFILE_FLAGS =
	LOAD_LIBRARY_AS_DATAFILE | LOAD_LIBRARY_AS_DATAFILE_EXCLUSIVE | LOAD_LIBRARY_AS_IMAGE_RESOURCE;

static void maybe_patch_after_load(HMODULE loaded) {
	if (!loaded || (((ULONG_PTR)loaded & (ULONG_PTR)3) != 0)) {
		return;
	}
	ensure_uia_patched(loaded);
}

static HMODULE WINAPI My_LoadLibraryA(LPCSTR lpLibFileName) {
	HMODULE mod = g_orig_LoadLibraryA ? g_orig_LoadLibraryA(lpLibFileName) : NULL;
	maybe_patch_after_load(mod);
	return mod;
}

static HMODULE WINAPI My_LoadLibraryW(LPCWSTR lpLibFileName) {
	HMODULE mod = g_orig_LoadLibraryW ? g_orig_LoadLibraryW(lpLibFileName) : NULL;
	maybe_patch_after_load(mod);
	return mod;
}

static HMODULE WINAPI My_LoadLibraryExA(LPCSTR lpLibFileName, HANDLE hFile, DWORD dwFlags) {
	HMODULE mod = g_orig_LoadLibraryExA ? g_orig_LoadLibraryExA(lpLibFileName, hFile, dwFlags) : NULL;
	if (!(dwFlags & LINDA_DATAFILE_FLAGS)) {
		maybe_patch_after_load(mod);
	}
	return mod;
}

static HMODULE WINAPI My_LoadLibraryExW(LPCWSTR lpLibFileName, HANDLE hFile, DWORD dwFlags) {
	HMODULE mod = g_orig_LoadLibraryExW ? g_orig_LoadLibraryExW(lpLibFileName, hFile, dwFlags) : NULL;
	if (!(dwFlags & LINDA_DATAFILE_FLAGS)) {
		maybe_patch_after_load(mod);
	}
	return mod;
}

static void patch_iat_entry(IMAGE_THUNK_DATA *thunk, void *replacement) {
	DWORD old_prot = 0;
	if (VirtualProtect(&thunk->u1.Function, sizeof(ULONG_PTR), PAGE_READWRITE, &old_prot)) {
		thunk->u1.Function = (ULONG_PTR)replacement;
		VirtualProtect(&thunk->u1.Function, sizeof(ULONG_PTR), old_prot, &old_prot);
	}
}

static bool rva_in_image(uint64_t rva, size_t len, size_t img_size) {
	return rva <= (uint64_t)img_size && len <= img_size - (size_t)rva;
}

static bool cstr_in_image(const uint8_t *base, uint64_t rva, size_t img_size, const char **out_str) {
	if (rva >= (uint64_t)img_size) {
		return false;
	}
	const char *s = (const char *)(base + (size_t)rva);
	if (!memchr(s, '\0', img_size - (size_t)rva)) {
		return false;
	}
	*out_str = s;
	return true;
}

static void patch_iat_without_oft(
	const uint8_t *base,
	size_t img_size,
	IMAGE_THUNK_DATA *ft,
	bool is_uia,
	bool is_k32,
	HMODULE kbase_mod
) {
	pfn_GetProcAddress gpa = g_orig_GetProcAddress ? g_orig_GetProcAddress : GetProcAddress;
	ULONG_PTR kb_gpa = 0, kb_lla = 0, kb_llw = 0, kb_llea = 0, kb_llew = 0;
	if (is_k32 && kbase_mod) {
		kb_gpa = (ULONG_PTR)(void *)gpa(kbase_mod, "GetProcAddress");
		kb_lla = (ULONG_PTR)(void *)gpa(kbase_mod, "LoadLibraryA");
		kb_llw = (ULONG_PTR)(void *)gpa(kbase_mod, "LoadLibraryW");
		kb_llea = (ULONG_PTR)(void *)gpa(kbase_mod, "LoadLibraryExA");
		kb_llew = (ULONG_PTR)(void *)gpa(kbase_mod, "LoadLibraryExW");
	}
	for (; rva_in_image((uint64_t)((const uint8_t *)ft - base), sizeof(IMAGE_THUNK_DATA), img_size) &&
		   ft->u1.Function;
		 ++ft) {
		ULONG_PTR cur = ft->u1.Function;
		if (is_uia) {
			if (g_orig_UiaReturnRawElementProvider &&
				cur == (ULONG_PTR)(void *)g_orig_UiaReturnRawElementProvider &&
				cur != (ULONG_PTR)(void *)My_UiaReturnRawElementProvider) {
				patch_iat_entry(ft, (void *)My_UiaReturnRawElementProvider);
			} else if (g_orig_UiaRaiseAutomationEvent &&
					   cur == (ULONG_PTR)(void *)g_orig_UiaRaiseAutomationEvent &&
					   cur != (ULONG_PTR)(void *)My_UiaRaiseAutomationEvent) {
				patch_iat_entry(ft, (void *)My_UiaRaiseAutomationEvent);
			} else if (g_orig_UiaRaiseAutomationPropertyChangedEvent &&
					   cur == (ULONG_PTR)(void *)g_orig_UiaRaiseAutomationPropertyChangedEvent &&
					   cur != (ULONG_PTR)(void *)My_UiaRaiseAutomationPropertyChangedEvent) {
				patch_iat_entry(ft, (void *)My_UiaRaiseAutomationPropertyChangedEvent);
			} else if (g_orig_UiaRaiseStructureChangedEvent &&
					   cur == (ULONG_PTR)(void *)g_orig_UiaRaiseStructureChangedEvent &&
					   cur != (ULONG_PTR)(void *)My_UiaRaiseStructureChangedEvent) {
				patch_iat_entry(ft, (void *)My_UiaRaiseStructureChangedEvent);
			} else if (g_orig_UiaRaiseNotificationEvent &&
					   cur == (ULONG_PTR)(void *)g_orig_UiaRaiseNotificationEvent &&
					   cur != (ULONG_PTR)(void *)My_UiaRaiseNotificationEvent) {
				patch_iat_entry(ft, (void *)My_UiaRaiseNotificationEvent);
			} else if (g_orig_UiaClientsAreListening &&
					   cur == (ULONG_PTR)(void *)g_orig_UiaClientsAreListening &&
					   cur != (ULONG_PTR)(void *)My_UiaClientsAreListening) {
				patch_iat_entry(ft, (void *)My_UiaClientsAreListening);
			}
		} else if (is_k32) {
			if (((g_orig_GetProcAddress && cur == (ULONG_PTR)(void *)g_orig_GetProcAddress) ||
				 (kb_gpa && cur == kb_gpa)) &&
				cur != (ULONG_PTR)(void *)My_GetProcAddress) {
				patch_iat_entry(ft, (void *)My_GetProcAddress);
			} else if (((g_orig_LoadLibraryA && cur == (ULONG_PTR)(void *)g_orig_LoadLibraryA) ||
						(kb_lla && cur == kb_lla)) &&
					   cur != (ULONG_PTR)(void *)My_LoadLibraryA) {
				patch_iat_entry(ft, (void *)My_LoadLibraryA);
			} else if (((g_orig_LoadLibraryW && cur == (ULONG_PTR)(void *)g_orig_LoadLibraryW) ||
						(kb_llw && cur == kb_llw)) &&
					   cur != (ULONG_PTR)(void *)My_LoadLibraryW) {
				patch_iat_entry(ft, (void *)My_LoadLibraryW);
			} else if (((g_orig_LoadLibraryExA && cur == (ULONG_PTR)(void *)g_orig_LoadLibraryExA) ||
						(kb_llea && cur == kb_llea)) &&
					   cur != (ULONG_PTR)(void *)My_LoadLibraryExA) {
				patch_iat_entry(ft, (void *)My_LoadLibraryExA);
			} else if (((g_orig_LoadLibraryExW && cur == (ULONG_PTR)(void *)g_orig_LoadLibraryExW) ||
						(kb_llew && cur == kb_llew)) &&
					   cur != (ULONG_PTR)(void *)My_LoadLibraryExW) {
				patch_iat_entry(ft, (void *)My_LoadLibraryExW);
			}
		}
	}
}

static void patch_module_iat(
	HMODULE mod,
	HMODULE uia_mod,
	HMODULE k32_mod,
	HMODULE kbase_mod,
	HMODULE ntdll_mod
) {
	if (!mod || (((ULONG_PTR)mod & (ULONG_PTR)3) != 0) ||
		mod == g_self_mod || mod == uia_mod ||
		mod == k32_mod || mod == kbase_mod || mod == ntdll_mod) {
		return;
	}
	uint8_t *base = (uint8_t *)mod;
	IMAGE_DOS_HEADER *dos = (IMAGE_DOS_HEADER *)base;
	if (dos->e_magic != IMAGE_DOS_SIGNATURE || dos->e_lfanew <= 0 || dos->e_lfanew > 0x100000) {
		return;
	}
	IMAGE_NT_HEADERS *nt = (IMAGE_NT_HEADERS *)(base + dos->e_lfanew);
	if (nt->Signature != IMAGE_NT_SIGNATURE ||
		nt->OptionalHeader.Magic != IMAGE_NT_OPTIONAL_HDR_MAGIC ||
		nt->OptionalHeader.NumberOfRvaAndSizes <= IMAGE_DIRECTORY_ENTRY_IMPORT) {
		return;
	}
	size_t img_size = (size_t)nt->OptionalHeader.SizeOfImage;
	if (img_size < (size_t)dos->e_lfanew + sizeof(IMAGE_NT_HEADERS)) {
		return;
	}
	IMAGE_DATA_DIRECTORY dir = nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT];
	if (!dir.VirtualAddress || !dir.Size ||
		!rva_in_image(dir.VirtualAddress, sizeof(IMAGE_IMPORT_DESCRIPTOR), img_size)) {
		return;
	}
	IMAGE_IMPORT_DESCRIPTOR *imp = (IMAGE_IMPORT_DESCRIPTOR *)(base + dir.VirtualAddress);
	for (; rva_in_image((uint64_t)((const uint8_t *)imp - base), sizeof(IMAGE_IMPORT_DESCRIPTOR), img_size) &&
		   imp->Name;
		 ++imp) {
		const char *dll_name = NULL;
		if (!cstr_in_image(base, imp->Name, img_size, &dll_name)) {
			continue;
		}
		bool is_uia = (uia_mod != NULL) && (_stricmp(dll_name, "uiautomationcore.dll") == 0);
		bool is_k32 = (_stricmp(dll_name, "kernel32.dll") == 0 ||
					   _stricmp(dll_name, "kernelbase.dll") == 0 ||
					   _strnicmp(dll_name, "api-ms-win-core-libraryloader-", 30) == 0);
		if (!is_uia && !is_k32) {
			continue;
		}
		if (!imp->FirstThunk || !rva_in_image(imp->FirstThunk, sizeof(IMAGE_THUNK_DATA), img_size)) {
			continue;
		}
		IMAGE_THUNK_DATA *ft = (IMAGE_THUNK_DATA *)(base + imp->FirstThunk);
		if (!imp->OriginalFirstThunk) {
			/* Without an OriginalFirstThunk table, FirstThunk holds resolved addresses rather than
			 * IMAGE_IMPORT_BY_NAME RVAs; never dereference them as image-relative offsets. */
			patch_iat_without_oft(base, img_size, ft, is_uia, is_k32, kbase_mod);
			continue;
		}
		if (!rva_in_image(imp->OriginalFirstThunk, sizeof(IMAGE_THUNK_DATA), img_size)) {
			continue;
		}
		IMAGE_THUNK_DATA *oft = (IMAGE_THUNK_DATA *)(base + imp->OriginalFirstThunk);
		for (; rva_in_image((uint64_t)((const uint8_t *)oft - base), sizeof(IMAGE_THUNK_DATA), img_size) &&
			   rva_in_image((uint64_t)((const uint8_t *)ft - base), sizeof(IMAGE_THUNK_DATA), img_size) &&
			   oft->u1.AddressOfData && ft->u1.Function;
			 ++oft, ++ft) {
			if (IMAGE_SNAP_BY_ORDINAL(oft->u1.Ordinal)) {
				continue;
			}
			uint64_t name_rva = (uint64_t)oft->u1.AddressOfData + offsetof(IMAGE_IMPORT_BY_NAME, Name);
			const char *fn = NULL;
			if (!rva_in_image(oft->u1.AddressOfData, sizeof(IMAGE_IMPORT_BY_NAME), img_size) ||
				!cstr_in_image(base, name_rva, img_size, &fn)) {
				continue;
			}
			if (is_uia) {
				if (strcmp(fn, "UiaReturnRawElementProvider") == 0 &&
					ft->u1.Function != (ULONG_PTR)My_UiaReturnRawElementProvider) {
					if (!g_orig_UiaReturnRawElementProvider) {
						g_orig_UiaReturnRawElementProvider =
							(pfn_UiaReturnRawElementProvider)(void *)ft->u1.Function;
					}
					patch_iat_entry(ft, (void *)My_UiaReturnRawElementProvider);
				} else if (strcmp(fn, "UiaRaiseAutomationEvent") == 0 &&
						   ft->u1.Function != (ULONG_PTR)My_UiaRaiseAutomationEvent) {
					if (!g_orig_UiaRaiseAutomationEvent) {
						g_orig_UiaRaiseAutomationEvent =
							(pfn_UiaRaiseAutomationEvent)(void *)ft->u1.Function;
					}
					patch_iat_entry(ft, (void *)My_UiaRaiseAutomationEvent);
				} else if (strcmp(fn, "UiaRaiseAutomationPropertyChangedEvent") == 0 &&
						   ft->u1.Function != (ULONG_PTR)My_UiaRaiseAutomationPropertyChangedEvent) {
					if (!g_orig_UiaRaiseAutomationPropertyChangedEvent) {
						g_orig_UiaRaiseAutomationPropertyChangedEvent =
							(pfn_UiaRaiseAutomationPropertyChangedEvent)(void *)ft->u1.Function;
					}
					patch_iat_entry(ft, (void *)My_UiaRaiseAutomationPropertyChangedEvent);
				} else if (strcmp(fn, "UiaRaiseStructureChangedEvent") == 0 &&
						   ft->u1.Function != (ULONG_PTR)My_UiaRaiseStructureChangedEvent) {
					if (!g_orig_UiaRaiseStructureChangedEvent) {
						g_orig_UiaRaiseStructureChangedEvent =
							(pfn_UiaRaiseStructureChangedEvent)(void *)ft->u1.Function;
					}
					patch_iat_entry(ft, (void *)My_UiaRaiseStructureChangedEvent);
				} else if (strcmp(fn, "UiaRaiseNotificationEvent") == 0 &&
						   ft->u1.Function != (ULONG_PTR)My_UiaRaiseNotificationEvent) {
					if (!g_orig_UiaRaiseNotificationEvent) {
						g_orig_UiaRaiseNotificationEvent =
							(pfn_UiaRaiseNotificationEvent)(void *)ft->u1.Function;
					}
					patch_iat_entry(ft, (void *)My_UiaRaiseNotificationEvent);
				} else if (strcmp(fn, "UiaClientsAreListening") == 0 &&
						   ft->u1.Function != (ULONG_PTR)My_UiaClientsAreListening) {
					if (!g_orig_UiaClientsAreListening) {
						g_orig_UiaClientsAreListening =
							(pfn_UiaClientsAreListening)(void *)ft->u1.Function;
					}
					patch_iat_entry(ft, (void *)My_UiaClientsAreListening);
				}
			} else if (is_k32) {
				if (strcmp(fn, "GetProcAddress") == 0 && ft->u1.Function != (ULONG_PTR)My_GetProcAddress) {
					if (!g_orig_GetProcAddress) {
						g_orig_GetProcAddress = (pfn_GetProcAddress)(void *)ft->u1.Function;
					}
					patch_iat_entry(ft, (void *)My_GetProcAddress);
				} else if (strcmp(fn, "LoadLibraryA") == 0 && ft->u1.Function != (ULONG_PTR)My_LoadLibraryA) {
					if (!g_orig_LoadLibraryA) {
						g_orig_LoadLibraryA = (pfn_LoadLibraryA)(void *)ft->u1.Function;
					}
					patch_iat_entry(ft, (void *)My_LoadLibraryA);
				} else if (strcmp(fn, "LoadLibraryW") == 0 && ft->u1.Function != (ULONG_PTR)My_LoadLibraryW) {
					if (!g_orig_LoadLibraryW) {
						g_orig_LoadLibraryW = (pfn_LoadLibraryW)(void *)ft->u1.Function;
					}
					patch_iat_entry(ft, (void *)My_LoadLibraryW);
				} else if (strcmp(fn, "LoadLibraryExA") == 0 && ft->u1.Function != (ULONG_PTR)My_LoadLibraryExA) {
					if (!g_orig_LoadLibraryExA) {
						g_orig_LoadLibraryExA = (pfn_LoadLibraryExA)(void *)ft->u1.Function;
					}
					patch_iat_entry(ft, (void *)My_LoadLibraryExA);
				} else if (strcmp(fn, "LoadLibraryExW") == 0 && ft->u1.Function != (ULONG_PTR)My_LoadLibraryExW) {
					if (!g_orig_LoadLibraryExW) {
						g_orig_LoadLibraryExW = (pfn_LoadLibraryExW)(void *)ft->u1.Function;
					}
					patch_iat_entry(ft, (void *)My_LoadLibraryExW);
				}
			}
		}
	}
}

static void ensure_uia_patched(HMODULE extra_mod) {
	if (!g_patch_cs_init) {
		return;
	}
	/* Patching takes the loader lock, to find and pin modules, while holding g_patch_cs. A thread that
	 * already holds the loader lock, as in a DllMain, comes here from a hooked LoadLibrary and would wait
	 * on g_patch_cs while the patching thread waits on it, so the loader lock is taken first. */
	ULONG_PTR ldr_cookie = 0;
	bool ldr_locked = g_ldr_lock && g_ldr_unlock && g_ldr_lock(0, NULL, &ldr_cookie) >= 0;
	EnterCriticalSection(&g_patch_cs);
	if (g_patch_depth > 0) {
		LeaveCriticalSection(&g_patch_cs);
		if (ldr_locked) {
			g_ldr_unlock(0, ldr_cookie);
		}
		return;
	}
	g_patch_depth++;

	HMODULE k32 = GetModuleHandleW(L"kernel32.dll");
	HMODULE kbase = GetModuleHandleW(L"kernelbase.dll");
	HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
	if (k32) {
		if (!g_orig_GetProcAddress) {
			g_orig_GetProcAddress = (pfn_GetProcAddress)(void *)GetProcAddress(k32, "GetProcAddress");
		}
		if (!g_orig_LoadLibraryA) {
			g_orig_LoadLibraryA = (pfn_LoadLibraryA)(void *)GetProcAddress(k32, "LoadLibraryA");
		}
		if (!g_orig_LoadLibraryW) {
			g_orig_LoadLibraryW = (pfn_LoadLibraryW)(void *)GetProcAddress(k32, "LoadLibraryW");
		}
		if (!g_orig_LoadLibraryExA) {
			g_orig_LoadLibraryExA = (pfn_LoadLibraryExA)(void *)GetProcAddress(k32, "LoadLibraryExA");
		}
		if (!g_orig_LoadLibraryExW) {
			g_orig_LoadLibraryExW = (pfn_LoadLibraryExW)(void *)GetProcAddress(k32, "LoadLibraryExW");
		}
	}
	HMODULE uia_mod = GetModuleHandleW(L"uiautomationcore.dll");
	if (uia_mod != g_last_uia_mod) {
		reset_uia_orig_ptrs();
		g_last_uia_mod = uia_mod;
		InterlockedExchange(&g_uia_patched, 0);
	}
	if (uia_mod) {
		pfn_GetProcAddress gpa = g_orig_GetProcAddress ? g_orig_GetProcAddress : GetProcAddress;
		if (!g_orig_UiaReturnRawElementProvider) {
			g_orig_UiaReturnRawElementProvider =
				(pfn_UiaReturnRawElementProvider)(void *)gpa(uia_mod, "UiaReturnRawElementProvider");
		}
		if (!g_orig_UiaRaiseAutomationEvent) {
			g_orig_UiaRaiseAutomationEvent =
				(pfn_UiaRaiseAutomationEvent)(void *)gpa(uia_mod, "UiaRaiseAutomationEvent");
		}
		if (!g_orig_UiaRaiseAutomationPropertyChangedEvent) {
			g_orig_UiaRaiseAutomationPropertyChangedEvent =
				(pfn_UiaRaiseAutomationPropertyChangedEvent)(void *)gpa(
					uia_mod, "UiaRaiseAutomationPropertyChangedEvent"
				);
		}
		if (!g_orig_UiaRaiseStructureChangedEvent) {
			g_orig_UiaRaiseStructureChangedEvent =
				(pfn_UiaRaiseStructureChangedEvent)(void *)gpa(uia_mod, "UiaRaiseStructureChangedEvent");
		}
		if (!g_orig_UiaRaiseNotificationEvent) {
			g_orig_UiaRaiseNotificationEvent =
				(pfn_UiaRaiseNotificationEvent)(void *)gpa(uia_mod, "UiaRaiseNotificationEvent");
		}
		if (!g_orig_UiaClientsAreListening) {
			g_orig_UiaClientsAreListening =
				(pfn_UiaClientsAreListening)(void *)gpa(uia_mod, "UiaClientsAreListening");
		}
	}

	if (g_self_mod && InterlockedCompareExchange(&g_self_pinned, 1, 0) == 0) {
		HMODULE pin_self = NULL;
		if (!GetModuleHandleExW(
				GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_PIN,
				(LPCWSTR)g_self_mod,
				&pin_self
			)) {
			InterlockedExchange(&g_self_pinned, 0);
		}
	}

	HMODULE to_release[512];
	size_t release_count = 0;
	bool extra_seen = (extra_mod == NULL);

	HANDLE snap = CreateToolhelp32Snapshot(TH32CS_SNAPMODULE, GetCurrentProcessId());
	if (snap != INVALID_HANDLE_VALUE) {
		MODULEENTRY32W me;
		me.dwSize = sizeof(me);
		if (Module32FirstW(snap, &me)) {
			do {
				if (me.hModule == extra_mod) {
					extra_seen = true;
				}
				if (!me.hModule || me.hModule == g_self_mod || me.hModule == uia_mod ||
					me.hModule == k32 || me.hModule == kbase || me.hModule == ntdll) {
					continue;
				}
				HMODULE pinned = NULL;
				if (GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS, (LPCWSTR)me.hModule, &pinned) &&
					pinned) {
					patch_module_iat(pinned, uia_mod, k32, kbase, ntdll);
					if (release_count < 512) {
						to_release[release_count++] = pinned;
					} else {
						FreeLibrary(pinned);
					}
				}
			} while (Module32NextW(snap, &me));
		}
		CloseHandle(snap);
	}
	if (!extra_seen && extra_mod && extra_mod != g_self_mod && extra_mod != uia_mod &&
		extra_mod != k32 && extra_mod != kbase && extra_mod != ntdll) {
		HMODULE pinned_extra = NULL;
		if (GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS, (LPCWSTR)extra_mod, &pinned_extra) &&
			pinned_extra) {
			patch_module_iat(pinned_extra, uia_mod, k32, kbase, ntdll);
			if (release_count < 512) {
				to_release[release_count++] = pinned_extra;
			} else {
				FreeLibrary(pinned_extra);
			}
		}
	}
	InterlockedExchange(&g_k32_patched, 1);
	if (uia_mod) {
		InterlockedExchange(&g_uia_patched, 1);
	}
	g_patch_depth--;
	LeaveCriticalSection(&g_patch_cs);
	if (ldr_locked) {
		g_ldr_unlock(0, ldr_cookie);
	}

	for (size_t i = 0; i < release_count; ++i) {
		FreeLibrary(to_release[i]);
	}
}

static void handle_menu_select(HWND hwnd, WPARAM wParam, LPARAM lParam) {
	UINT item = LOWORD(wParam);
	UINT mflags = HIWORD(wParam);
	HMENU hmenu = (HMENU)lParam;
	if (mflags == 0xFFFF && hmenu == NULL) {
		linda_hook_menu_msg_t msg;
		memset(&msg, 0, sizeof(msg));
		msg.event_kind = LINDA_MENU_EV_EXIT;
		msg.hwnd = (uint64_t)(uintptr_t)hwnd;
		msg.win_pid = GetCurrentProcessId();
		msg.thread_id = GetCurrentThreadId();
		send_copydata(LINDA_COPYDATA_MENU_EVENT, &msg, sizeof(msg), NULL);
		return;
	}
	if (!hmenu) {
		return;
	}
	MENUITEMINFOW mii;
	memset(&mii, 0, sizeof(mii));
	mii.cbSize = sizeof(mii);
	wchar_t raw_txt[256];
	raw_txt[0] = L'\0';
	mii.fMask = MIIM_STRING | MIIM_STATE | MIIM_FTYPE | MIIM_SUBMENU | MIIM_ID;
	mii.dwTypeData = raw_txt;
	mii.cch = 255;
	BOOL by_pos = (mflags & MF_POPUP) != 0;
	if (!GetMenuItemInfoW(hmenu, item, by_pos, &mii)) {
		return;
	}
	UINT pos = item;
	if (!by_pos) {
		int cnt = GetMenuItemCount(hmenu);
		for (int i = 0; i < cnt; ++i) {
			MENUITEMINFOW pm;
			memset(&pm, 0, sizeof(pm));
			pm.cbSize = sizeof(pm);
			pm.fMask = MIIM_ID | MIIM_FTYPE;
			if (GetMenuItemInfoW(hmenu, (UINT)i, TRUE, &pm) &&
				!(pm.fType & MFT_SEPARATOR) &&
				pm.wID == mii.wID) {
				pos = (UINT)i;
				break;
			}
		}
	}

	linda_hook_menu_msg_t msg;
	memset(&msg, 0, sizeof(msg));
	msg.event_kind = LINDA_MENU_EV_SELECT;
	msg.hwnd = (uint64_t)(uintptr_t)hwnd;
	msg.hmenu = (uint64_t)(uintptr_t)hmenu;
	msg.win_pid = GetCurrentProcessId();
	msg.thread_id = GetCurrentThreadId();
	msg.item_id = mii.wID;
	msg.item_pos = pos;
	if (mii.hSubMenu || (mflags & MF_POPUP)) msg.flags |= LINDA_MENU_FLAG_SUBMENU;
	if (mii.fState & MFS_CHECKED) msg.flags |= LINDA_MENU_FLAG_CHECKED;
	if (mii.fType & MFT_RADIOCHECK) msg.flags |= LINDA_MENU_FLAG_RADIO;
	if (mii.fState & (MFS_DISABLED | MFS_GRAYED)) msg.flags |= LINDA_MENU_FLAG_DISABLED;
	if (mii.fType & MFT_SEPARATOR) msg.flags |= LINDA_MENU_FLAG_SEPARATOR;
	if (GetMenu(hwnd) == hmenu) msg.flags |= LINDA_MENU_FLAG_MENUBAR;

	/* Split '\t' accelerator from display text */
	wchar_t *tab = wcschr(raw_txt, L'\t');
	if (tab) {
		*tab = L'\0';
		wcsncpy(msg.shortcut, tab + 1, 63);
		msg.shortcut[63] = L'\0';
	}
	wcsncpy(msg.text, raw_txt, 255);
	msg.text[255] = L'\0';

	RECT rc;
	memset(&rc, 0, sizeof(rc));
	if (GetMenuItemRect(hwnd, hmenu, pos, &rc) || GetMenuItemRect(NULL, hmenu, pos, &rc)) {
		msg.left = (int32_t)rc.left;
		msg.top = (int32_t)rc.top;
		msg.right = (int32_t)rc.right;
		msg.bottom = (int32_t)rc.bottom;
	}
	send_copydata(LINDA_COPYDATA_MENU_EVENT, &msg, sizeof(msg), NULL);
}

static void hook_collect_sa_names(
	IRawElementProviderSimple *self_raw,
	SAFEARRAY *sa,
	wchar_t *out,
	size_t cap,
	int32_t *has_out
) {
	if (!sa) {
		return;
	}
	if (SafeArrayGetDim(sa) == 1) {
		LONG lb = 0, ub = -1;
		if (SUCCEEDED(SafeArrayGetLBound(sa, 1, &lb)) && SUCCEEDED(SafeArrayGetUBound(sa, 1, &ub)) &&
			ub >= lb) {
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
						VARIANT v;
						VariantInit(&v);
						if (SUCCEEDED(hraw->GetPropertyValue(UIA_NamePropertyId, &v)) &&
							v.vt == VT_BSTR && v.bstrVal && v.bstrVal[0]) {
							size_t hlen = wcslen(v.bstrVal);
							if (used > 0 && used + 1 < cap) {
								out[used++] = L' ';
							}
							size_t avail = (cap - 1) - used;
							size_t take = (hlen < avail) ? hlen : avail;
							memcpy(out + used, v.bstrVal, take * sizeof(wchar_t));
							used += take;
							out[used] = L'\0';
						}
						VariantClear(&v);
					}
					hraw->Release();
				}
				unk->Release();
			}
			if (used > 0) {
				*has_out = 1;
			}
		}
	}
	SafeArrayDestroy(sa);
}

static void handle_uia_value_op(HWND sender_sink, const linda_hook_uia_value_req_t *req) {
	if (!req) {
		return;
	}
	linda_hook_uia_value_reply_t reply;
	memset(&reply, 0, sizeof(reply));
	reply.seq = req->seq;
	IRawElementProviderSimple *raw = NULL;
	if (req->provider_lres != 0 &&
		SUCCEEDED(ObjectFromLresult((LRESULT)req->provider_lres, IID_IRawElementProviderSimple, 0, (void **)&raw)) &&
		raw) {
		if (req->op == LINDA_UIA_TABLE_HEADERS_GET) {
			IUnknown *pat = NULL;
			if (SUCCEEDED(raw->GetPatternProvider(UIA_TableItemPatternId, &pat)) && pat) {
				ITableItemProvider *tip = NULL;
				if (SUCCEEDED(pat->QueryInterface(IID_ITableItemProvider, (void **)&tip)) && tip) {
					SAFEARRAY *sa_col = NULL;
					if (SUCCEEDED(tip->GetColumnHeaderItems(&sa_col)) && sa_col) {
						hook_collect_sa_names(raw, sa_col, reply.value, 2048, &reply.has_value);
					}
					SAFEARRAY *sa_row = NULL;
					if (SUCCEEDED(tip->GetRowHeaderItems(&sa_row)) && sa_row) {
						hook_collect_sa_names(raw, sa_row, reply.extra, 1024, &reply.has_extra);
					}
					reply.ok = 1;
					tip->Release();
				}
				pat->Release();
			}
		} else {
			bool is_pw = false;
			VARIANT vpw;
			VariantInit(&vpw);
			if (SUCCEEDED(raw->GetPropertyValue(UIA_IsPasswordPropertyId, &vpw)) &&
				vpw.vt == VT_BOOL && vpw.boolVal != VARIANT_FALSE) {
				is_pw = true;
			}
			VariantClear(&vpw);

			IUnknown *pat = NULL;
			if (SUCCEEDED(raw->GetPatternProvider(UIA_ValuePatternId, &pat)) && pat) {
				IValueProvider *vp = NULL;
				if (SUCCEEDED(pat->QueryInterface(IID_IValueProvider, (void **)&vp)) && vp) {
					if (req->op == LINDA_UIA_VALUE_GET) {
						BOOL ro = FALSE;
						if (SUCCEEDED(vp->get_IsReadOnly(&ro))) {
							reply.has_readonly = 1;
							reply.is_readonly = ro ? 1 : 0;
						}
						if (!is_pw) {
							BSTR bv = NULL;
							if (SUCCEEDED(vp->get_Value(&bv)) && bv) {
								wcsncpy(reply.value, bv, 2047);
								reply.value[2047] = L'\0';
								reply.has_value = 1;
								SysFreeString(bv);
							}
						}
						reply.ok = 1;
					} else if (req->op == LINDA_UIA_VALUE_SET) {
						BSTR b = SysAllocString(req->value);
						if (b) {
							if (SUCCEEDED(vp->SetValue(b))) {
								reply.ok = 1;
							}
							SysFreeString(b);
						}
					}
					vp->Release();
				}
				pat->Release();
			}
		}
		raw->Release();
	}
	HWND sink = (sender_sink && IsWindow(sender_sink)) ? sender_sink : get_sink_hwnd();
	if (sink) {
		COPYDATASTRUCT rcds;
		rcds.dwData = (ULONG_PTR)LINDA_COPYDATA_UIA_VALUE_REPLY;
		rcds.cbData = sizeof(reply);
		rcds.lpData = &reply;
		DWORD_PTR r = 0;
		SendMessageTimeoutW(sink, WM_COPYDATA, (WPARAM)GetCurrentProcessId(), (LPARAM)&rcds,
			SMTO_ABORTIFHUNG, 200, &r);
	}
}

static bool ensure_browse_loaded(void) {
	if (g_browse_dispatch) {
		return true;
	}
	if (!g_self_mod) {
		return false;
	}
	wchar_t path[MAX_PATH];
	DWORD n = GetModuleFileNameW(g_self_mod, path, MAX_PATH);
	if (n == 0 || n >= MAX_PATH) {
		return false;
	}
	wchar_t *slash = wcsrchr(path, L'\\');
	if (!slash) {
		return false;
	}
	*(slash + 1) = L'\0';
#ifdef _WIN64
	wcsncat(path, L"linda_browse64.dll", MAX_PATH - wcslen(path) - 1);
#else
	wcsncat(path, L"linda_browse32.dll", MAX_PATH - wcslen(path) - 1);
#endif
	pfn_LoadLibraryW load_w = g_orig_LoadLibraryW ? g_orig_LoadLibraryW : LoadLibraryW;
	pfn_GetProcAddress gpa = g_orig_GetProcAddress ? g_orig_GetProcAddress : GetProcAddress;
	HMODULE mod = load_w(path);
	if (!mod) {
		return false;
	}
	pfn_LindaBrowseDispatch disp = NULL;
	pfn_LindaBrowseNotifyUiaEvent notify = NULL;
	pfn_LindaBrowseReleaseAll rel_all = NULL;
	pfn_LindaBrowseFree free_fn = NULL;
	FARPROC p1 = gpa(mod, "LindaBrowseDispatch");
	FARPROC p2 = gpa(mod, "LindaBrowseNotifyUiaEvent");
	FARPROC p3 = gpa(mod, "LindaBrowseReleaseAll");
	FARPROC p4 = gpa(mod, "LindaBrowseFree");
	memcpy(&disp, &p1, sizeof(disp));
	memcpy(&notify, &p2, sizeof(notify));
	memcpy(&rel_all, &p3, sizeof(rel_all));
	memcpy(&free_fn, &p4, sizeof(free_fn));
	if (!disp || !free_fn) {
		FreeLibrary(mod);
		return false;
	}
	g_browse_mod = mod;
	g_browse_notify_uia = notify;
	g_browse_release_all = rel_all;
	g_browse_free = free_fn;
	g_browse_dispatch = disp;
	return true;
}

static void handle_vbuf_req(HWND sender_sink, HWND target_hwnd, const linda_vbuf_copydata_req_t *req) {
	if (!req) {
		return;
	}
	linda_vbuf_copydata_req_t local_req = *req;
	linda_vbuf_result_t res;
	memset(&res, 0, sizeof(res));

	if (ensure_browse_loaded()) {
		if (local_req.op == LINDA_VBUF_OP_RENDER && local_req.extra_lres == 0 &&
			target_hwnd && IsWindow(target_hwnd)) {
			hook_tls_t *t = get_tls();
			if (t) {
				bool prev_has = t->has_result;
				LRESULT prev_res = t->result;
				t->in_get_uia++;
				t->has_result = false;
				t->result = 0;
				SendMessageW(target_hwnd, WM_GETOBJECT, 0, (LPARAM)UiaRootObjectId);
				t->in_get_uia--;
				if (t->has_result) {
					local_req.extra_lres = (int64_t)t->result;
				}
				t->has_result = prev_has;
				t->result = prev_res;
			}
		}
		g_browse_dispatch(&local_req, &res);
	}

	uint32_t byte_len = res.unit_count * 2u;
	uint32_t inline_bytes = (res.units && byte_len <= LINDA_VBUF_INLINE_MAX) ? byte_len : 0u;
	HANDLE map_handle = NULL;
	char map_name_utf8[LINDA_VBUF_MAPNAME_MAX];
	map_name_utf8[0] = '\0';

	if (res.units && byte_len > LINDA_VBUF_INLINE_MAX) {
		LONG seq_id = InterlockedIncrement(&g_browse_map_seq);
		snprintf(map_name_utf8, sizeof(map_name_utf8), "Local\\LindaVbuf_%lu_%ld",
			(unsigned long)GetCurrentProcessId(), (long)seq_id);
		wchar_t wmap[LINDA_VBUF_MAPNAME_MAX];
		for (size_t i = 0; map_name_utf8[i] && i + 1 < LINDA_VBUF_MAPNAME_MAX; ++i) {
			wmap[i] = (wchar_t)(unsigned char)map_name_utf8[i];
			wmap[i + 1] = L'\0';
		}
		map_handle = CreateFileMappingW(INVALID_HANDLE_VALUE, NULL, PAGE_READWRITE, 0, byte_len, wmap);
		if (map_handle) {
			void *view = MapViewOfFile(map_handle, FILE_MAP_WRITE, 0, 0, byte_len);
			if (view) {
				memcpy(view, res.units, byte_len);
				UnmapViewOfFile(view);
			} else {
				CloseHandle(map_handle);
				map_handle = NULL;
				map_name_utf8[0] = '\0';
			}
		} else {
			map_name_utf8[0] = '\0';
		}
	}

	size_t total_size = sizeof(linda_vbuf_copydata_reply_t) + inline_bytes;
	linda_vbuf_copydata_reply_t *reply = (linda_vbuf_copydata_reply_t *)calloc(1, total_size);
	if (reply) {
		reply->seq = local_req.seq;
		reply->op = local_req.op;
		reply->ok = res.ok;
		reply->doc_handle = res.doc_handle;
		reply->root_id = res.root_id;
		reply->node_id = res.node_id;
		reply->unit_count = res.unit_count;
		reply->byte_len = byte_len;
		reply->inline_bytes = inline_bytes;
		reply->truncated = res.truncated;
		reply->provider_lres = res.provider_lres;
		reply->provider_kind = res.provider_kind;
		reply->provider_child_id = res.provider_child_id;
		snprintf(reply->backend, sizeof(reply->backend), "%s", res.backend);
		snprintf(reply->method, sizeof(reply->method), "%s", res.method);
		snprintf(reply->map_name, sizeof(reply->map_name), "%s", map_name_utf8);
		reply->has_snap = res.has_snap;
		if (res.has_snap) {
			reply->snap = res.snap;
		}
		if (inline_bytes > 0 && res.units) {
			memcpy((uint8_t *)reply + sizeof(linda_vbuf_copydata_reply_t), res.units, inline_bytes);
		}

		HWND reply_hwnd = (local_req.reply_hwnd)
			? (HWND)(uintptr_t)local_req.reply_hwnd
			: ((sender_sink && IsWindow(sender_sink)) ? sender_sink : FindWindowW(LINDA_VBUF_SINK_WINDOW_CLASS, NULL));
		bool delivered = false;
		bool timed_out = false;
		if (reply_hwnd && IsWindow(reply_hwnd)) {
			COPYDATASTRUCT rcds;
			rcds.dwData = (ULONG_PTR)LINDA_COPYDATA_VBUF_REPLY;
			rcds.cbData = (DWORD)total_size;
			rcds.lpData = reply;
			DWORD_PTR rr = 0;
			SetLastError(0);
			LRESULT smto_ok = SendMessageTimeoutW(
				reply_hwnd, WM_COPYDATA, (WPARAM)GetCurrentProcessId(), (LPARAM)&rcds,
				SMTO_ABORTIFHUNG, 5000, &rr
			);
			delivered = (smto_ok != 0);
			if (!delivered && GetLastError() == ERROR_TIMEOUT) {
				timed_out = true;
			}
		}
		if (!delivered && !timed_out && res.provider_lres != 0) {
			if (res.provider_kind == 1) {
				discard_local_lres(res.provider_lres);
			} else if (res.provider_kind == 2) {
				IAccessible *pacc = NULL;
				if (SUCCEEDED(ObjectFromLresult((LRESULT)res.provider_lres, IID_IAccessible, 0, (void **)&pacc)) &&
					pacc) {
					pacc->Release();
				}
			}
		}
		free(reply);
	} else if (res.provider_lres != 0) {
		if (res.provider_kind == 1) {
			discard_local_lres(res.provider_lres);
		} else if (res.provider_kind == 2) {
			IAccessible *pacc = NULL;
			if (SUCCEEDED(ObjectFromLresult((LRESULT)res.provider_lres, IID_IAccessible, 0, (void **)&pacc)) &&
				pacc) {
				pacc->Release();
			}
		}
	}
	if (map_handle) {
		CloseHandle(map_handle);
	}
	if (res.units && g_browse_free) {
		g_browse_free(res.units);
	}
}

static bool is_get_uia_message(UINT message) {
	if (message < 0xC000) {
		return false;
	}
	UINT registered = g_msg_get_uia;
	if (!registered) {
		registered = RegisterWindowMessageW(LINDA_GET_UIA_MESSAGE_NAME);
		g_msg_get_uia = registered;
	}
	return registered != 0 && message == registered;
}

extern "C" LRESULT CALLBACK LindaHookProc(int code, WPARAM wParam, LPARAM lParam) {
	if (code == HC_ACTION && lParam != 0) {
		CWPSTRUCT *cwp = (CWPSTRUCT *)lParam;
		HMODULE cur_uia = GetModuleHandleW(L"uiautomationcore.dll");
		if (!g_k32_patched || cur_uia != g_last_uia_mod || (!g_uia_patched && cur_uia != NULL)) {
			ensure_uia_patched(NULL);
		}
		if (cwp->message == WM_NCDESTROY && g_browse_dispatch != NULL) {
			linda_vbuf_copydata_req_t dreq;
			memset(&dreq, 0, sizeof(dreq));
			dreq.op = LINDA_VBUF_OP_DESTROY;
			dreq.hwnd = (uint32_t)(uintptr_t)cwp->hwnd;
			linda_vbuf_result_t dres;
			memset(&dres, 0, sizeof(dres));
			g_browse_dispatch(&dreq, &dres);
			if (dres.units && g_browse_free) {
				g_browse_free(dres.units);
			}
		}
		if (cwp->message == WM_COPYDATA && cwp->lParam != 0) {
			const COPYDATASTRUCT *cds = (const COPYDATASTRUCT *)cwp->lParam;
			if (cds->dwData == LINDA_COPYDATA_UIA_VALUE_OP &&
				cds->cbData == sizeof(linda_hook_uia_value_req_t) && cds->lpData) {
				handle_uia_value_op((HWND)cwp->wParam, (const linda_hook_uia_value_req_t *)cds->lpData);
			} else if (cds->dwData == LINDA_COPYDATA_VBUF_REQ &&
					   cds->cbData == sizeof(linda_vbuf_copydata_req_t) && cds->lpData) {
				handle_vbuf_req((HWND)cwp->wParam, cwp->hwnd, (const linda_vbuf_copydata_req_t *)cds->lpData);
			}
		} else if (is_get_uia_message(cwp->message)) {
			ensure_uia_patched(NULL);
			HWND sink = cwp->wParam ? (HWND)(uintptr_t)cwp->wParam : get_sink_hwnd();
			uint32_t seq = (uint32_t)cwp->lParam;
			hook_tls_t *t = get_tls();
			if (t) {
				bool prev_has = t->has_result;
				LRESULT prev_res = t->result;
				t->in_get_uia++;
				t->has_result = false;
				t->result = 0;
				SendMessageW(cwp->hwnd, WM_GETOBJECT, 0, (LPARAM)UiaRootObjectId);
				t->in_get_uia--;
				if (t->has_result) {
					if (sink) {
						DWORD_PTR rres = 0;
						SetLastError(0);
						LRESULT rok = SendMessageTimeoutW(
							sink, WM_LINDA_UIA_REPLY, (WPARAM)seq, t->result, SMTO_ABORTIFHUNG, 200, &rres
						);
						if (!rok && GetLastError() != ERROR_TIMEOUT) {
							discard_local_lres((int64_t)t->result);
						}
					} else {
						discard_local_lres((int64_t)t->result);
					}
				}
				t->has_result = prev_has;
				t->result = prev_res;
			}
		} else if (cwp->message == WM_MENUSELECT) {
			handle_menu_select(cwp->hwnd, cwp->wParam, cwp->lParam);
		} else if (cwp->message == WM_ENTERMENULOOP || cwp->message == WM_EXITMENULOOP ||
				   cwp->message == WM_INITMENUPOPUP) {
			linda_hook_menu_msg_t msg;
			memset(&msg, 0, sizeof(msg));
			if (cwp->message == WM_ENTERMENULOOP) msg.event_kind = LINDA_MENU_EV_ENTER;
			else if (cwp->message == WM_EXITMENULOOP) msg.event_kind = LINDA_MENU_EV_EXIT;
			else {
				msg.event_kind = LINDA_MENU_EV_POPUP_START;
				msg.hmenu = (uint64_t)(uintptr_t)cwp->wParam;
			}
			msg.hwnd = (uint64_t)(uintptr_t)cwp->hwnd;
			msg.win_pid = GetCurrentProcessId();
			msg.thread_id = GetCurrentThreadId();
			send_copydata(LINDA_COPYDATA_MENU_EVENT, &msg, sizeof(msg), NULL);
		}
	}
	return CallNextHookEx(NULL, code, wParam, lParam);
}

extern "C" LRESULT CALLBACK LindaGetMsgProc(int code, WPARAM wParam, LPARAM lParam) {
	if (code == HC_ACTION) {
		HMODULE cur_uia = GetModuleHandleW(L"uiautomationcore.dll");
		if (!g_k32_patched || cur_uia != g_last_uia_mod || (!g_uia_patched && cur_uia != NULL)) {
			ensure_uia_patched(NULL);
		}
	}
	return CallNextHookEx(NULL, code, wParam, lParam);
}

BOOL WINAPI DllMain(HINSTANCE hinstDLL, DWORD fdwReason, LPVOID lpvReserved) {
	if (fdwReason == DLL_PROCESS_ATTACH) {
		g_self_mod = (HMODULE)hinstDLL;
		HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
		if (ntdll) {
			FARPROC lock = GetProcAddress(ntdll, "LdrLockLoaderLock");
			FARPROC unlock = GetProcAddress(ntdll, "LdrUnlockLoaderLock");
			memcpy(&g_ldr_lock, &lock, sizeof(g_ldr_lock));
			memcpy(&g_ldr_unlock, &unlock, sizeof(g_ldr_unlock));
		}
		InitializeCriticalSection(&g_patch_cs);
		InterlockedExchange(&g_patch_cs_init, 1);
		g_tls_idx = TlsAlloc();
		DisableThreadLibraryCalls(hinstDLL);
	} else if (fdwReason == DLL_PROCESS_DETACH) {
		if (lpvReserved == NULL) {
			if (g_browse_release_all) {
				g_browse_release_all();
			}
			if (g_browse_mod) {
				FreeLibrary(g_browse_mod);
				g_browse_mod = NULL;
			}
			g_browse_dispatch = NULL;
			g_browse_notify_uia = NULL;
			g_browse_release_all = NULL;
			g_browse_free = NULL;
		}
		if (g_tls_idx != TLS_OUT_OF_INDEXES) {
			TlsFree(g_tls_idx);
			g_tls_idx = TLS_OUT_OF_INDEXES;
		}
		if (lpvReserved == NULL && InterlockedCompareExchange(&g_patch_cs_init, 0, 1) == 1) {
			DeleteCriticalSection(&g_patch_cs);
		}
	}
	return TRUE;
}
