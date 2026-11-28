#include "linda_ipc.h"

#include <windows.h>

#include "linda_utf.h"

#include <stdint.h>
#include <string.h>

static bool is_path_sep(char c) {
	return c == '/' || c == '\\';
}

static bool has_parent_traversal(const char *path) {
	const char *p = path;
	if (((p[0] >= 'A' && p[0] <= 'Z') || (p[0] >= 'a' && p[0] <= 'z')) && p[1] == ':') {
		p += 2;
	}
	while (*p) {
		while (*p && is_path_sep(*p)) {
			++p;
		}
		if (!*p) {
			break;
		}
		const char *seg = p;
		while (*p && !is_path_sep(*p)) {
			++p;
		}
		size_t seg_len = (size_t)(p - seg);
		if (seg_len == 2 && seg[0] == '.' && seg[1] == '.') {
			return true;
		}
	}
	return false;
}

linda_ipc_err_t linda_shm_open(const char *path_utf8, size_t min_size, bool writable, linda_shm_t *out_shm) {
	if (!path_utf8 || !path_utf8[0] || !out_shm) {
		return LINDA_IPC_ERR_INVALID_ARG;
	}
	memset(out_shm, 0, sizeof(*out_shm));
	if (has_parent_traversal(path_utf8)) {
		return LINDA_IPC_ERR_INVALID_ARG;
	}

	wchar_t wpath[1024];
	if (!linda_path_posix_to_win(path_utf8, wpath, sizeof(wpath) / sizeof(wpath[0]))) {
		return LINDA_IPC_ERR_INVALID_ARG;
	}

	HANDLE fh = CreateFileW(
		wpath,
		writable ? (GENERIC_READ | GENERIC_WRITE) : GENERIC_READ,
		FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
		NULL,
		OPEN_EXISTING,
		FILE_ATTRIBUTE_NORMAL,
		NULL
	);
	if (fh == INVALID_HANDLE_VALUE) {
		return LINDA_IPC_ERR_NOT_FOUND;
	}

	LARGE_INTEGER fsz;
	if (!GetFileSizeEx(fh, &fsz) || fsz.QuadPart <= 0) {
		CloseHandle(fh);
		return LINDA_IPC_ERR_IO;
	}
	uint64_t u64_size = (uint64_t)fsz.QuadPart;
	if (u64_size < (uint64_t)min_size || u64_size > (uint64_t)SIZE_MAX) {
		CloseHandle(fh);
		return LINDA_IPC_ERR_INVALID_ARG;
	}

	HANDLE mh = CreateFileMappingW(
		fh,
		NULL,
		writable ? PAGE_READWRITE : PAGE_READONLY,
		0,
		0,
		NULL
	);
	if (!mh) {
		CloseHandle(fh);
		return LINDA_IPC_ERR_IO;
	}

	void *view = MapViewOfFile(
		mh,
		writable ? FILE_MAP_ALL_ACCESS : FILE_MAP_READ,
		0,
		0,
		0
	);
	if (!view) {
		CloseHandle(mh);
		CloseHandle(fh);
		return LINDA_IPC_ERR_IO;
	}

	out_shm->view = view;
	out_shm->size = (size_t)u64_size;
	out_shm->file_handle = fh;
	out_shm->map_handle = mh;
	return LINDA_IPC_OK;
}

linda_ipc_err_t linda_shm_flush(linda_shm_t *shm, size_t offset, size_t len) {
	if (!shm || !shm->view) {
		return LINDA_IPC_ERR_INVALID_ARG;
	}
	if (offset > shm->size || len > shm->size - offset) {
		return LINDA_IPC_ERR_INVALID_ARG;
	}
	if (len == 0 && offset > 0) {
		MemoryBarrier();
		return LINDA_IPC_OK;
	}
	if (!FlushViewOfFile((const uint8_t *)shm->view + offset, len)) {
		return LINDA_IPC_ERR_IO;
	}
	MemoryBarrier();
	return LINDA_IPC_OK;
}

void linda_shm_close(linda_shm_t *shm) {
	if (!shm) {
		return;
	}
	if (shm->view) {
		UnmapViewOfFile(shm->view);
		shm->view = NULL;
	}
	if (shm->map_handle) {
		CloseHandle((HANDLE)shm->map_handle);
		shm->map_handle = NULL;
	}
	if (shm->file_handle) {
		CloseHandle((HANDLE)shm->file_handle);
		shm->file_handle = NULL;
	}
	shm->size = 0;
}
