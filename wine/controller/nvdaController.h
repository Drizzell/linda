#ifndef LINDA_NVDA_CONTROLLER_H
#define LINDA_NVDA_CONTROLLER_H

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
#include <rpcndr.h>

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

#ifdef __cplusplus
}
#endif

#endif /* LINDA_NVDA_CONTROLLER_H */
