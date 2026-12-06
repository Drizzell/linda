#include "bridge.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define OBJ_CACHE_CAP 512u

static bridge_cached_obj_t g_cache[OBJ_CACHE_CAP];
static bool g_cache_used[OBJ_CACHE_CAP];
static uint64_t g_lru_seq = 1;
static uint64_t g_uia_seq = 1;
/* Taken by the vbuf thread's snapshots as well as the STA thread's */
static volatile LONG64 g_snap_gen = 1;

static void free_slot(size_t idx) {
	if (idx >= OBJ_CACHE_CAP || !g_cache_used[idx]) {
		return;
	}
	bridge_cached_obj_t *entry = &g_cache[idx];
	IAccessible *pacc = entry->pacc;
	void *pia2 = entry->pia2;
	void *pia2_text = entry->pia2_text;
	void *pia2_edit = entry->pia2_edit;
	void *uia_elem = entry->uia_elem;
	bool uia_is_provider = entry->uia_is_provider;

	/* Clear slot metadata BEFORE Release() because STA COM Release() pumps window messages */
	memset(entry, 0, sizeof(*entry));
	g_cache_used[idx] = false;

	if (pacc) {
		pacc->lpVtbl->Release(pacc);
	}
	if (pia2) {
		((IUnknown *)pia2)->lpVtbl->Release((IUnknown *)pia2);
	}
	if (pia2_text) {
		((IUnknown *)pia2_text)->lpVtbl->Release((IUnknown *)pia2_text);
	}
	if (pia2_edit) {
		((IUnknown *)pia2_edit)->lpVtbl->Release((IUnknown *)pia2_edit);
	}
	if (uia_elem) {
		uia_release_obj(uia_elem, uia_is_provider);
	}
}

void obj_cache_init(void) {
	memset(g_cache, 0, sizeof(g_cache));
	memset(g_cache_used, 0, sizeof(g_cache_used));
	g_lru_seq = 1;
	g_uia_seq = 1;
	InterlockedExchange64(&g_snap_gen, 1);
}

void obj_cache_shutdown(void) {
	for (size_t i = 0; i < OBJ_CACHE_CAP; ++i) {
		free_slot(i);
	}
}

uint64_t obj_cache_next_gen(void) {
	return (uint64_t)InterlockedIncrement64(&g_snap_gen) - 1u;
}

static size_t alloc_slot(void) {
	size_t oldest_idx = 0;
	uint64_t oldest_seq = UINT64_MAX;
	for (size_t i = 0; i < OBJ_CACHE_CAP; ++i) {
		if (!g_cache_used[i]) {
			g_cache_used[i] = true;
			memset(&g_cache[i], 0, sizeof(g_cache[i]));
			g_cache[i].last_used_seq = UINT64_MAX;
			return i;
		}
		if (g_cache[i].last_used_seq < oldest_seq) {
			oldest_seq = g_cache[i].last_used_seq;
			oldest_idx = i;
		}
	}
	/* Reserve oldest_idx before releasing its COM pointers so STA re-entrancy cannot reuse it */
	bridge_cached_obj_t *entry = &g_cache[oldest_idx];
	IAccessible *pacc = entry->pacc;
	void *pia2 = entry->pia2;
	void *pia2_text = entry->pia2_text;
	void *pia2_edit = entry->pia2_edit;
	void *uia_elem = entry->uia_elem;
	bool uia_is_provider = entry->uia_is_provider;

	memset(entry, 0, sizeof(*entry));
	g_cache_used[oldest_idx] = true;
	entry->last_used_seq = UINT64_MAX;

	if (pacc) {
		pacc->lpVtbl->Release(pacc);
	}
	if (pia2) {
		((IUnknown *)pia2)->lpVtbl->Release((IUnknown *)pia2);
	}
	if (pia2_text) {
		((IUnknown *)pia2_text)->lpVtbl->Release((IUnknown *)pia2_text);
	}
	if (pia2_edit) {
		((IUnknown *)pia2_edit)->lpVtbl->Release((IUnknown *)pia2_edit);
	}
	if (uia_elem) {
		uia_release_obj(uia_elem, uia_is_provider);
	}
	return oldest_idx;
}

bridge_cached_obj_t *obj_cache_find(const char *id) {
	if (!id || !id[0]) {
		return NULL;
	}
	for (size_t i = 0; i < OBJ_CACHE_CAP; ++i) {
		if (g_cache_used[i] && strcmp(g_cache[i].id, id) == 0) {
			if (g_cache[i].hwnd && !IsWindow(g_cache[i].hwnd)) {
				free_slot(i);
				return NULL;
			}
			g_cache[i].last_used_seq = g_lru_seq++;
			return &g_cache[i];
		}
	}
	return NULL;
}

static void make_win32_id(HWND hwnd, LONG obj_id, LONG child_id, uint64_t htree_item, char *out, size_t cap) {
	char hhex[20];
	bridge_fmt_hex64(hhex, sizeof(hhex), (uint64_t)(uintptr_t)hwnd);
	if (htree_item != 0) {
		char thex[20];
		bridge_fmt_hex64(thex, sizeof(thex), htree_item);
		snprintf(out, cap, "tv:%s:%s", hhex, thex);
	} else {
		char o_str[24];
		char c_str[24];
		bridge_fmt_i64(o_str, sizeof(o_str), (int64_t)obj_id);
		bridge_fmt_i64(c_str, sizeof(c_str), (int64_t)child_id);
		snprintf(out, cap, "w:%s:%s:%s", hhex, o_str, c_str);
	}
}

bridge_cached_obj_t *obj_cache_upsert_win32(HWND hwnd, LONG obj_id, LONG child_id, uint64_t htree_item) {
	char id[BRIDGE_ID_MAX];
	make_win32_id(hwnd, obj_id, child_id, htree_item, id, sizeof(id));
	bridge_cached_obj_t *existing = obj_cache_find(id);
	if (existing) {
		return existing;
	}
	size_t idx = alloc_slot();
	bridge_cached_obj_t *entry = &g_cache[idx];
	snprintf(entry->id, sizeof(entry->id), "%s", id);
	entry->kind = OBJ_KIND_WIN32;
	entry->hwnd = hwnd;
	entry->obj_id = obj_id;
	entry->child_id = child_id;
	entry->htree_item = htree_item;
	if (hwnd && IsWindow(hwnd)) {
		DWORD pid = 0;
		DWORD tid = GetWindowThreadProcessId(hwnd, &pid);
		entry->win_pid = (uint32_t)pid;
		entry->thread_id = (uint32_t)tid;
	}
	entry->is_password = bridge_is_hwnd_password(hwnd);
	entry->last_used_seq = g_lru_seq++;
	return entry;
}

bridge_cached_obj_t *obj_cache_upsert_msaa(
	HWND hwnd,
	LONG obj_id,
	LONG child_id,
	IAccessible *pacc,
	void *pia2,
	void *pia2_text,
	void *pia2_edit
) {
	char id[BRIDGE_ID_MAX];
	make_win32_id(hwnd, obj_id, child_id, 0, id, sizeof(id));
	bridge_cached_obj_t *entry = obj_cache_find(id);
	IAccessible *old_pacc = NULL;
	void *old_pia2 = NULL;
	void *old_pia2_text = NULL;
	void *old_pia2_edit = NULL;
	if (!entry) {
		size_t idx = alloc_slot();
		entry = &g_cache[idx];
		snprintf(entry->id, sizeof(entry->id), "%s", id);
	} else {
		if (entry->pacc && entry->pacc != pacc) {
			old_pacc = entry->pacc;
			entry->pacc = NULL;
		}
		if (entry->pia2 && entry->pia2 != pia2) {
			old_pia2 = entry->pia2;
			entry->pia2 = NULL;
		}
		if (entry->pia2_text && entry->pia2_text != pia2_text) {
			old_pia2_text = entry->pia2_text;
			entry->pia2_text = NULL;
		}
		if (entry->pia2_edit && entry->pia2_edit != pia2_edit) {
			old_pia2_edit = entry->pia2_edit;
			entry->pia2_edit = NULL;
		}
	}
	entry->kind = OBJ_KIND_MSAA;
	entry->hwnd = hwnd;
	entry->obj_id = obj_id;
	entry->child_id = child_id;
	if (hwnd && IsWindow(hwnd)) {
		DWORD pid = 0;
		DWORD tid = GetWindowThreadProcessId(hwnd, &pid);
		entry->win_pid = (uint32_t)pid;
		entry->thread_id = (uint32_t)tid;
	}
	if (pacc && entry->pacc != pacc) {
		pacc->lpVtbl->AddRef(pacc);
		entry->pacc = pacc;
	}
	if (pia2 && entry->pia2 != pia2) {
		((IUnknown *)pia2)->lpVtbl->AddRef((IUnknown *)pia2);
		entry->pia2 = pia2;
	}
	if (pia2_text && entry->pia2_text != pia2_text) {
		((IUnknown *)pia2_text)->lpVtbl->AddRef((IUnknown *)pia2_text);
		entry->pia2_text = pia2_text;
	}
	if (pia2_edit && entry->pia2_edit != pia2_edit) {
		((IUnknown *)pia2_edit)->lpVtbl->AddRef((IUnknown *)pia2_edit);
		entry->pia2_edit = pia2_edit;
	}
	entry->is_password = bridge_is_hwnd_password(hwnd);
	entry->last_used_seq = g_lru_seq++;

	if (old_pacc) {
		old_pacc->lpVtbl->Release(old_pacc);
	}
	if (old_pia2) {
		((IUnknown *)old_pia2)->lpVtbl->Release((IUnknown *)old_pia2);
	}
	if (old_pia2_text) {
		((IUnknown *)old_pia2_text)->lpVtbl->Release((IUnknown *)old_pia2_text);
	}
	if (old_pia2_edit) {
		((IUnknown *)old_pia2_edit)->lpVtbl->Release((IUnknown *)old_pia2_edit);
	}
	if (!old_pacc && !old_pia2 && !old_pia2_text && !old_pia2_edit) {
		return entry;
	}
	return obj_cache_find(id);
}

bridge_cached_obj_t *obj_cache_upsert_msaa_lres(
	HWND hwnd,
	LONG child_id,
	IAccessible *pacc,
	void *pia2,
	void *pia2_text,
	void *pia2_edit
) {
	if (!pacc) {
		return NULL;
	}
	IUnknown *new_unk = NULL;
	if (FAILED(pacc->lpVtbl->QueryInterface(pacc, &IID_IUnknown, (void **)&new_unk))) {
		new_unk = NULL;
	}
	char matched_id[BRIDGE_ID_MAX];
	matched_id[0] = '\0';
	for (size_t i = 0; i < OBJ_CACHE_CAP; ++i) {
		if (!g_cache_used[i]) {
			continue;
		}
		if (g_cache[i].hwnd && !IsWindow(g_cache[i].hwnd)) {
			free_slot(i);
			continue;
		}
		if (g_cache[i].kind != OBJ_KIND_MSAA || g_cache[i].child_id != child_id) {
			continue;
		}
		bool same = (g_cache[i].pacc == pacc);
		if (!same && new_unk && g_cache[i].pacc) {
			IUnknown *cur_unk = NULL;
			if (SUCCEEDED(g_cache[i].pacc->lpVtbl->QueryInterface(
					g_cache[i].pacc, &IID_IUnknown, (void **)&cur_unk
				)) &&
				cur_unk) {
				same = (cur_unk == new_unk);
				cur_unk->lpVtbl->Release(cur_unk);
			}
		}
		if (same) {
			g_cache[i].last_used_seq = g_lru_seq++;
			snprintf(matched_id, sizeof(matched_id), "%s", g_cache[i].id);
			break;
		}
	}
	if (new_unk) {
		new_unk->lpVtbl->Release(new_unk);
	}
	if (matched_id[0]) {
		bridge_cached_obj_t *found = obj_cache_find(matched_id);
		if (found) {
			if (pia2 && !found->pia2) {
				((IUnknown *)pia2)->lpVtbl->AddRef((IUnknown *)pia2);
				found->pia2 = pia2;
			}
			if (pia2_text && !found->pia2_text) {
				((IUnknown *)pia2_text)->lpVtbl->AddRef((IUnknown *)pia2_text);
				found->pia2_text = pia2_text;
			}
			if (pia2_edit && !found->pia2_edit) {
				((IUnknown *)pia2_edit)->lpVtbl->AddRef((IUnknown *)pia2_edit);
				found->pia2_edit = pia2_edit;
			}
			return found;
		}
	}
	size_t idx = alloc_slot();
	bridge_cached_obj_t *entry = &g_cache[idx];
	char hhex[20];
	char shex[20];
	bridge_fmt_hex64(hhex, sizeof(hhex), (uint64_t)(uintptr_t)hwnd);
	bridge_fmt_hex64(shex, sizeof(shex), g_uia_seq++);
	snprintf(entry->id, sizeof(entry->id), "a2:%s:%s", hhex, shex);
	entry->kind = OBJ_KIND_MSAA;
	entry->hwnd = hwnd;
	entry->obj_id = OBJID_CLIENT;
	entry->child_id = child_id;
	if (hwnd && IsWindow(hwnd)) {
		DWORD pid = 0;
		DWORD tid = GetWindowThreadProcessId(hwnd, &pid);
		entry->win_pid = (uint32_t)pid;
		entry->thread_id = (uint32_t)tid;
	}
	pacc->lpVtbl->AddRef(pacc);
	entry->pacc = pacc;
	if (pia2) {
		((IUnknown *)pia2)->lpVtbl->AddRef((IUnknown *)pia2);
		entry->pia2 = pia2;
	}
	if (pia2_text) {
		((IUnknown *)pia2_text)->lpVtbl->AddRef((IUnknown *)pia2_text);
		entry->pia2_text = pia2_text;
	}
	if (pia2_edit) {
		((IUnknown *)pia2_edit)->lpVtbl->AddRef((IUnknown *)pia2_edit);
		entry->pia2_edit = pia2_edit;
	}
	entry->is_password = bridge_is_hwnd_password(hwnd);
	entry->last_used_seq = g_lru_seq++;
	return entry;
}

bridge_cached_obj_t *obj_cache_upsert_uia(HWND hwnd, void *uia_ptr, bool is_provider, bool is_password) {
	if (!uia_ptr) {
		return NULL;
	}
	IUnknown *new_unk = NULL;
	if (FAILED(((IUnknown *)uia_ptr)->lpVtbl->QueryInterface((IUnknown *)uia_ptr, &IID_IUnknown, (void **)&new_unk))) {
		new_unk = NULL;
	}
	char matched_id[BRIDGE_ID_MAX];
	matched_id[0] = '\0';
	for (size_t i = 0; i < OBJ_CACHE_CAP; ++i) {
		if (!g_cache_used[i]) {
			continue;
		}
		if (g_cache[i].hwnd && !IsWindow(g_cache[i].hwnd)) {
			free_slot(i);
			continue;
		}
		if (g_cache[i].kind != OBJ_KIND_UIA || g_cache[i].uia_is_provider != is_provider) {
			continue;
		}
		bool same = (g_cache[i].uia_elem == uia_ptr);
		if (!same && new_unk && g_cache[i].uia_elem) {
			IUnknown *cur_unk = NULL;
			HRESULT qi_hr = ((IUnknown *)g_cache[i].uia_elem)->lpVtbl->QueryInterface(
				(IUnknown *)g_cache[i].uia_elem, &IID_IUnknown, (void **)&cur_unk
			);
			if (SUCCEEDED(qi_hr) && cur_unk) {
				same = (cur_unk == new_unk);
				cur_unk->lpVtbl->Release(cur_unk);
			} else if (FAILED(qi_hr)) {
				free_slot(i);
				continue;
			}
		}
		if (!g_cache_used[i] || g_cache[i].kind != OBJ_KIND_UIA) {
			continue;
		}
		if (same) {
			g_cache[i].last_used_seq = g_lru_seq++;
			if (is_password) {
				g_cache[i].is_password = true;
			}
			snprintf(matched_id, sizeof(matched_id), "%s", g_cache[i].id);
			break;
		}
	}
	if (new_unk) {
		new_unk->lpVtbl->Release(new_unk);
	}
	if (matched_id[0]) {
		bridge_cached_obj_t *found = obj_cache_find(matched_id);
		if (found) {
			return found;
		}
	}
	size_t idx = alloc_slot();
	bridge_cached_obj_t *entry = &g_cache[idx];
	char hhex[20];
	char shex[20];
	bridge_fmt_hex64(hhex, sizeof(hhex), (uint64_t)(uintptr_t)hwnd);
	bridge_fmt_hex64(shex, sizeof(shex), g_uia_seq++);
	snprintf(entry->id, sizeof(entry->id), "u:%s:%s", hhex, shex);
	entry->kind = OBJ_KIND_UIA;
	entry->hwnd = hwnd;
	((IUnknown *)uia_ptr)->lpVtbl->AddRef((IUnknown *)uia_ptr);
	entry->uia_elem = uia_ptr;
	entry->uia_is_provider = is_provider;
	entry->is_password = is_password || bridge_is_hwnd_password(hwnd);
	if (hwnd && IsWindow(hwnd)) {
		DWORD pid = 0;
		DWORD tid = GetWindowThreadProcessId(hwnd, &pid);
		entry->win_pid = (uint32_t)pid;
		entry->thread_id = (uint32_t)tid;
	}
	entry->last_used_seq = g_lru_seq++;
	return entry;
}

bridge_cached_obj_t *obj_cache_upsert_menu(const linda_hook_menu_msg_t *msg) {
	if (!msg) {
		return NULL;
	}
	char hhex[20];
	char mhex[20];
	bridge_fmt_hex64(hhex, sizeof(hhex), msg->hwnd);
	bridge_fmt_hex64(mhex, sizeof(mhex), msg->hmenu);
	char id[BRIDGE_ID_MAX];
	snprintf(id, sizeof(id), "m:%s:%s:%u", hhex, mhex, (unsigned)msg->item_pos);
	bridge_cached_obj_t *entry = obj_cache_find(id);
	if (!entry) {
		size_t idx = alloc_slot();
		entry = &g_cache[idx];
		snprintf(entry->id, sizeof(entry->id), "%s", id);
	}
	entry->kind = OBJ_KIND_MENU;
	entry->hwnd = (HWND)(uintptr_t)msg->hwnd;
	entry->win_pid = msg->win_pid;
	entry->thread_id = msg->thread_id;
	entry->menu_info = *msg;
	entry->last_used_seq = g_lru_seq++;
	return entry;
}

void obj_cache_hold(bridge_cached_obj_t *copy, const bridge_cached_obj_t *entry) {
	*copy = *entry;
	if (copy->pacc) {
		copy->pacc->lpVtbl->AddRef(copy->pacc);
	}
	if (copy->pia2) {
		((IUnknown *)copy->pia2)->lpVtbl->AddRef((IUnknown *)copy->pia2);
	}
	if (copy->pia2_text) {
		((IUnknown *)copy->pia2_text)->lpVtbl->AddRef((IUnknown *)copy->pia2_text);
	}
	if (copy->pia2_edit) {
		((IUnknown *)copy->pia2_edit)->lpVtbl->AddRef((IUnknown *)copy->pia2_edit);
	}
	if (copy->uia_elem) {
		((IUnknown *)copy->uia_elem)->lpVtbl->AddRef((IUnknown *)copy->uia_elem);
	}
}

void obj_cache_drop(bridge_cached_obj_t *copy) {
	if (copy->pacc) {
		copy->pacc->lpVtbl->Release(copy->pacc);
	}
	if (copy->pia2) {
		((IUnknown *)copy->pia2)->lpVtbl->Release((IUnknown *)copy->pia2);
	}
	if (copy->pia2_text) {
		((IUnknown *)copy->pia2_text)->lpVtbl->Release((IUnknown *)copy->pia2_text);
	}
	if (copy->pia2_edit) {
		((IUnknown *)copy->pia2_edit)->lpVtbl->Release((IUnknown *)copy->pia2_edit);
	}
	if (copy->uia_elem) {
		uia_release_obj(copy->uia_elem, copy->uia_is_provider);
	}
	memset(copy, 0, sizeof(*copy));
}

void obj_cache_purge_hwnd(HWND hwnd) {
	if (!hwnd) {
		return;
	}
	text_uia_purge_hwnd(hwnd);
	for (size_t i = 0; i < OBJ_CACHE_CAP; ++i) {
		if (g_cache_used[i] &&
			(g_cache[i].hwnd == hwnd || (g_cache[i].hwnd && !IsWindow(g_cache[i].hwnd)))) {
			free_slot(i);
		}
	}
}

void obj_cache_purge_pid(uint32_t win_pid) {
	if (!win_pid) {
		return;
	}
	for (size_t i = 0; i < OBJ_CACHE_CAP; ++i) {
		if (g_cache_used[i] && g_cache[i].win_pid == win_pid) {
			free_slot(i);
		}
	}
}
