#ifndef LINDA_WINE_SYS_H
#define LINDA_WINE_SYS_H

#include <windows.h>
#include <string.h>

/* Wine-specific PROCESSINFOCLASS (Wine include/winternl.h) that marks the current process
 * as a system process so it does not keep wineserver alive once all non-system Windows
 * processes exit, and returns a waitable event signaled on prefix shutdown.
 * On real Windows NtSetInformationProcess returns STATUS_INVALID_INFO_CLASS and we return NULL.
 *
 * Call this at process startup before creating windows or binding a thread desktop, because
 * wineserver's make_process_system handler releases existing thread desktop references. */
#define LINDA_WINE_MAKE_PROCESS_SYSTEM 1000u

typedef LONG(WINAPI *linda_nt_set_info_proc_fn)(
	HANDLE process_handle,
	ULONG info_class,
	PVOID info,
	ULONG info_len
);

static inline HANDLE linda_wine_make_process_system(void) {
	HMODULE ntdll = GetModuleHandleW(L"ntdll.dll");
	if (!ntdll) {
		return NULL;
	}
	FARPROC p = GetProcAddress(ntdll, "NtSetInformationProcess");
	if (!p) {
		return NULL;
	}
	linda_nt_set_info_proc_fn fn = NULL;
	memcpy(&fn, &p, sizeof(fn));
	HANDLE shutdown_event = NULL;
	LONG status = fn(
		GetCurrentProcess(),
		LINDA_WINE_MAKE_PROCESS_SYSTEM,
		&shutdown_event,
		(ULONG)sizeof(shutdown_event)
	);
	if (status != 0) {
		return NULL;
	}
	return shutdown_event;
}

#endif /* LINDA_WINE_SYS_H */
