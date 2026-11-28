#ifndef LINDA_UTF_H
#define LINDA_UTF_H

#include <stdbool.h>
#include <stddef.h>
#include <wchar.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Converts a NUL-terminated UTF-8 string to a newly allocated UTF-16LE string.
 * Caller must free *out with free(). out_cch (optional) excludes the NUL terminator. */
bool linda_utf8_to_utf16(const char *utf8, wchar_t **out, size_t *out_cch);

/* Converts a NUL-terminated UTF-16LE string to a newly allocated UTF-8 string.
 * Caller must free *out with free(). out_len (optional) excludes the NUL terminator. */
bool linda_utf16_to_utf8(const wchar_t *utf16, char **out, size_t *out_len);

/* Converts a POSIX or Windows UTF-8 path to a Windows UTF-16LE path suitable for CreateFileW.
 * Uses kernel32's wine_get_dos_file_name when available, falling back to Z:\ mapping. */
bool linda_path_posix_to_win(const char *path_utf8, wchar_t *out_wpath, size_t out_cch);

/* Formats "<sessionId>.<desktopName>" matching NVDA's generateDesktopSpecificNamespace. */
bool linda_desktop_namespace(char *out_buf, size_t cap);

#ifdef __cplusplus
}
#endif

#endif /* LINDA_UTF_H */
