#ifndef LINDA_E2E_NVDA_CONTROLLER_H
#define LINDA_E2E_NVDA_CONTROLLER_H

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif

#include <windows.h>
#include <rpc.h>
#include <rpcdcep.h>
#include <rpcndr.h>
#include <stdint.h>
#include <string.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef enum {
	SYMBOL_LEVEL_NONE = 0,
	SYMBOL_LEVEL_SOME = 100,
	SYMBOL_LEVEL_MOST = 200,
	SYMBOL_LEVEL_ALL = 300,
	SYMBOL_LEVEL_CHAR = 1000,
	SYMBOL_LEVEL_UNCHANGED = -1,
} SYMBOL_LEVEL;

typedef enum {
	SPEECH_PRIORITY_NORMAL = 0,
	SPEECH_PRIORITY_NEXT = 1,
	SPEECH_PRIORITY_NOW = 2,
} SPEECH_PRIORITY;

typedef error_status_t(__stdcall *onSsmlMarkReachedFuncType)(const wchar_t *mark);

error_status_t __stdcall nvdaController_testIfRunning(void);
error_status_t __stdcall nvdaController_speakText(const wchar_t *text);
error_status_t __stdcall nvdaController_cancelSpeech(void);
error_status_t __stdcall nvdaController_brailleMessage(const wchar_t *message);
error_status_t __stdcall nvdaController_speakSsml(
	const wchar_t *ssml,
	const SYMBOL_LEVEL symbolLevel,
	const SPEECH_PRIORITY priority,
	const boolean asynchronous
);
error_status_t __stdcall nvdaController_setOnSsmlMarkReachedCallback(
	onSsmlMarkReachedFuncType callback
);
error_status_t __stdcall nvdaController_getProcessId(unsigned long *pid);
error_status_t __stdcall nvdaController_isSpeaking(boolean *isSpeaking);

/* Upstream MIDL interface opnums (nvdaHelper/interfaces/nvdaController/nvdaController.idl). */
#define NVDA_CTLR_OP_TEST_IF_RUNNING 0
#define NVDA_CTLR_OP_SPEAK_TEXT 1
#define NVDA_CTLR_OP_CANCEL_SPEECH 2
#define NVDA_CTLR_OP_BRAILLE_MESSAGE 3

#define NVDA_CTLR2_OP_GET_PROCESS_ID 0
#define NVDA_CTLR2_OP_SPEAK_SSML 1
#define NVDA_CTLR2_OP_ON_SSML_MARK_REACHED 2

#define NVDA_CTLR3_OP_IS_SPEAKING 0

/* NvdaController: {DFF50B99-F7FD-4ca7-A82C-DAEB3E025295} v1.0 */
static const GUID NVDA_CTLR_IF_UUID = {
	0xDFF50B99, 0xF7FD, 0x4CA7, {0xA8, 0x2C, 0xDA, 0xEB, 0x3E, 0x02, 0x52, 0x95}
};
/* NvdaController2: {3D168D45-CB58-4270-8257-4E0BE515D557} v1.0 */
static const GUID NVDA_CTLR2_IF_UUID = {
	0x3D168D45, 0xCB58, 0x4270, {0x82, 0x57, 0x4E, 0x0B, 0xE5, 0x15, 0xD5, 0x57}
};
/* NvdaController3: {019e4216-a9a1-7540-a217-e1a2d2793025} v1.0 */
static const GUID NVDA_CTLR3_IF_UUID = {
	0x019E4216, 0xA9A1, 0x7540, {0xA2, 0x17, 0xE1, 0xA2, 0xD2, 0x79, 0x30, 0x25}
};
/* DCE NDR 2.0 Transfer Syntax: {8A885D04-1CEB-11C9-9FE8-08002B104860} */
static const GUID NVDA_NDR_SYNTAX_UUID = {
	0x8A885D04, 0x1CEB, 0x11C9, {0x9F, 0xE8, 0x08, 0x00, 0x2B, 0x10, 0x48, 0x60}
};

/* Minimal DCE NDR conformant-varying UTF-16LE string and scalar helpers. */
static inline size_t ndr_align4(size_t n) { return (n + 3u) & ~3u; }

static inline size_t ndr_wstr_wire_size(const wchar_t *s) {
	size_t count = s ? (wcslen(s) + 1u) : 1u;
	return ndr_align4(12u + count * 2u);
}

static inline size_t ndr_write_u8(uint8_t *buf, size_t off, uint8_t val) {
	buf[off] = val;
	return off + 1u;
}

static inline size_t ndr_write_u32(uint8_t *buf, size_t off, uint32_t val) {
	size_t p = ndr_align4(off);
	if (p > off) {
		memset(buf + off, 0, p - off);
	}
	memcpy(buf + p, &val, 4u);
	return p + 4u;
}

static inline size_t ndr_write_wstr(uint8_t *buf, size_t off, const wchar_t *s) {
	const wchar_t *src = s ? s : L"";
	uint32_t count = (uint32_t)(wcslen(src) + 1u);
	size_t p = ndr_align4(off);
	if (p > off) {
		memset(buf + off, 0, p - off);
	}
	memcpy(buf + p, &count, 4u);
	uint32_t zero = 0u;
	memcpy(buf + p + 4u, &zero, 4u);
	memcpy(buf + p + 8u, &count, 4u);
	memcpy(buf + p + 12u, src, (size_t)count * 2u);
	size_t end = p + 12u + (size_t)count * 2u;
	size_t aligned = ndr_align4(end);
	if (aligned > end) {
		memset(buf + end, 0, aligned - end);
	}
	return aligned;
}

static inline int ndr_read_u8(const uint8_t *buf, size_t len, size_t *off, uint8_t *out) {
	if (*off + 1u > len) {
		return 0;
	}
	*out = buf[*off];
	*off += 1u;
	return 1;
}

static inline int ndr_read_u32(const uint8_t *buf, size_t len, size_t *off, uint32_t *out) {
	size_t p = ndr_align4(*off);
	if (p + 4u > len) {
		return 0;
	}
	memcpy(out, buf + p, 4u);
	*off = p + 4u;
	return 1;
}

static inline int ndr_read_wstr(
	const uint8_t *buf, size_t len, size_t *off, wchar_t *out, size_t out_cap
) {
	size_t p = ndr_align4(*off);
	if (p + 12u > len) {
		return 0;
	}
	uint32_t max_c = 0, offset = 0, act_c = 0;
	memcpy(&max_c, buf + p, 4u);
	memcpy(&offset, buf + p + 4u, 4u);
	memcpy(&act_c, buf + p + 8u, 4u);
	(void)max_c;
	(void)offset;
	size_t str_start = p + 12u;
	if (act_c == 0 || str_start + (size_t)act_c * 2u > len) {
		return 0;
	}
	if (out && out_cap > 0) {
		size_t copy_c = ((size_t)act_c < out_cap) ? (size_t)act_c : (out_cap - 1u);
		memcpy(out, buf + str_start, copy_c * 2u);
		out[copy_c] = L'\0';
		if (copy_c > 0) {
			out[out_cap - 1u] = L'\0';
		}
	}
	*off = ndr_align4(str_start + (size_t)act_c * 2u);
	return 1;
}

#ifdef __cplusplus
}
#endif

#endif  /* LINDA_E2E_NVDA_CONTROLLER_H */
