#include "linda_utf.h"

#include <windows.h>

#include <ctype.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

bool linda_utf8_to_utf16(const char *utf8, wchar_t **out, size_t *out_cch) {
	if (!utf8 || !out) {
		return false;
	}
	*out = NULL;
	if (out_cch) {
		*out_cch = 0;
	}
	int needed = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, utf8, -1, NULL, 0);
	if (needed <= 0) {
		return false;
	}
	wchar_t *buf = (wchar_t *)malloc((size_t)needed * sizeof(wchar_t));
	if (!buf) {
		return false;
	}
	int written = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, utf8, -1, buf, needed);
	if (written <= 0) {
		free(buf);
		return false;
	}
	*out = buf;
	if (out_cch) {
		*out_cch = (size_t)(written - 1);
	}
	return true;
}

bool linda_utf16_to_utf8(const wchar_t *utf16, char **out, size_t *out_len) {
	if (!utf16 || !out) {
		return false;
	}
	*out = NULL;
	if (out_len) {
		*out_len = 0;
	}
	int needed = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, utf16, -1, NULL, 0, NULL, NULL);
	if (needed <= 0) {
		return false;
	}
	char *buf = (char *)malloc((size_t)needed);
	if (!buf) {
		return false;
	}
	int written = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, utf16, -1, buf, needed, NULL, NULL);
	if (written <= 0) {
		free(buf);
		return false;
	}
	*out = buf;
	if (out_len) {
		*out_len = (size_t)(written - 1);
	}
	return true;
}

typedef LPWSTR(__cdecl *linda_wine_get_dos_file_name_fn)(LPCSTR str);

bool linda_path_posix_to_win(const char *path_utf8, wchar_t *out_wpath, size_t out_cch) {
	if (!path_utf8 || !path_utf8[0] || !out_wpath || out_cch < 4) {
		return false;
	}
	if (path_utf8[0] == '/') {
		HMODULE k32 = GetModuleHandleW(L"kernel32.dll");
		if (k32) {
			FARPROC proc = GetProcAddress(k32, "wine_get_dos_file_name");
			if (proc) {
				linda_wine_get_dos_file_name_fn fn;
				memcpy(&fn, &proc, sizeof(fn));
				LPWSTR dos = fn(path_utf8);
				if (dos) {
					size_t len = wcslen(dos);
					bool ok = len < out_cch;
					if (ok) {
						memcpy(out_wpath, dos, (len + 1) * sizeof(wchar_t));
					}
					HeapFree(GetProcessHeap(), 0, dos);
					if (ok) {
						return true;
					}
					return false;
				}
			}
		}
		wchar_t *wrest = NULL;
		size_t wrest_len = 0;
		if (!linda_utf8_to_utf16(path_utf8, &wrest, &wrest_len)) {
			return false;
		}
		if (2 + wrest_len + 1 > out_cch) {
			free(wrest);
			return false;
		}
		out_wpath[0] = L'Z';
		out_wpath[1] = L':';
		for (size_t i = 0; i <= wrest_len; ++i) {
			out_wpath[2 + i] = (wrest[i] == L'/') ? L'\\' : wrest[i];
		}
		free(wrest);
		return true;
	}

	wchar_t *wpath = NULL;
	size_t wlen = 0;
	if (!linda_utf8_to_utf16(path_utf8, &wpath, &wlen)) {
		return false;
	}
	if (wlen + 1 > out_cch) {
		free(wpath);
		return false;
	}
	for (size_t i = 0; i <= wlen; ++i) {
		out_wpath[i] = (wpath[i] == L'/') ? L'\\' : wpath[i];
	}
	free(wpath);
	return true;
}

typedef HDESK(WINAPI *linda_get_thread_desktop_fn)(DWORD dwThreadId);
typedef BOOL(WINAPI *linda_get_user_obj_info_w_fn)(HANDLE hObj, int nIndex, PVOID pvInfo, DWORD nLength, LPDWORD lpnLengthNeeded);

bool linda_desktop_namespace(char *out_buf, size_t cap) {
	if (!out_buf || cap == 0) {
		return false;
	}
	DWORD session_id = 0;
	if (!ProcessIdToSessionId(GetCurrentProcessId(), &session_id)) {
		session_id = 0;
	}
	char *desk_utf8 = NULL;
	HMODULE u32 = GetModuleHandleW(L"user32.dll");
	if (!u32) {
		u32 = LoadLibraryW(L"user32.dll");
	}
	if (u32) {
		FARPROC proc_desk = GetProcAddress(u32, "GetThreadDesktop");
		FARPROC proc_info = GetProcAddress(u32, "GetUserObjectInformationW");
		if (proc_desk && proc_info) {
			linda_get_thread_desktop_fn get_desk;
			linda_get_user_obj_info_w_fn get_info;
			memcpy(&get_desk, &proc_desk, sizeof(get_desk));
			memcpy(&get_info, &proc_info, sizeof(get_info));
			HDESK hdesk = get_desk(GetCurrentThreadId());
			if (hdesk) {
				wchar_t wname[256];
				DWORD needed = 0;
				if (get_info(hdesk, UOI_NAME, wname, sizeof(wname), &needed) && wname[0] != L'\0') {
					linda_utf16_to_utf8(wname, &desk_utf8, NULL);
				}
			}
		}
	}
	const char *desk_name = desk_utf8 ? desk_utf8 : "Default";
	int n = snprintf(out_buf, cap, "%lu.%s", (unsigned long)session_id, desk_name);
	free(desk_utf8);
	return n > 0 && (size_t)n < cap;
}
