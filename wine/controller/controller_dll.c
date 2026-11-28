#include "controller_ipc.h"
#include "nvdaController.h"

static CRITICAL_SECTION g_cb_cs;
static volatile LONG g_cb_cs_state = 0;
static onSsmlMarkReachedFuncType g_mark_cb = NULL;

static void ensure_cb_cs(void) {
	if (InterlockedCompareExchange(&g_cb_cs_state, 1, 0) == 0) {
		InitializeCriticalSection(&g_cb_cs);
		InterlockedExchange(&g_cb_cs_state, 2);
	} else {
		while (InterlockedCompareExchange(&g_cb_cs_state, 2, 2) != 2) {
			Sleep(0);
		}
	}
}

static void invoke_registered_mark_cb(void *user_data, const wchar_t *mark) {
	(void)user_data;
	ensure_cb_cs();
	EnterCriticalSection(&g_cb_cs);
	onSsmlMarkReachedFuncType cb = g_mark_cb;
	LeaveCriticalSection(&g_cb_cs);
	if (cb) {
		(void)cb(mark);
	}
}

BOOL WINAPI DllMain(HINSTANCE hinst, DWORD reason, LPVOID reserved);

BOOL WINAPI DllMain(HINSTANCE hinst, DWORD reason, LPVOID reserved) {
	(void)hinst;
	if (reason == DLL_PROCESS_ATTACH) {
		ensure_cb_cs();
		linda_ctlr_ipc_init();
	} else if (reason == DLL_PROCESS_DETACH) {
		/* Never block or join threads under the OS loader lock in DllMain. */
		if (reserved == NULL) {
			if (linda_ctlr_ipc_detach_cleanup()) {
				if (InterlockedCompareExchange(&g_cb_cs_state, 2, 2) == 2) {
					DeleteCriticalSection(&g_cb_cs);
					InterlockedExchange(&g_cb_cs_state, 0);
				}
			}
		}
	}
	return TRUE;
}

error_status_t __stdcall nvdaController_testIfRunning(void) {
	return linda_ctlr_ipc_test_if_running();
}

error_status_t __stdcall nvdaController_speakText(const wchar_t *text) {
	return linda_ctlr_ipc_speak_text(text);
}

error_status_t __stdcall nvdaController_cancelSpeech(void) {
	return linda_ctlr_ipc_cancel_speech();
}

error_status_t __stdcall nvdaController_brailleMessage(const wchar_t *message) {
	return linda_ctlr_ipc_braille_message(message);
}

error_status_t __stdcall nvdaController_speakSsml(
	const wchar_t *ssml,
	const SYMBOL_LEVEL symbolLevel,
	const SPEECH_PRIORITY priority,
	const boolean asynchronous
) {
	return linda_ctlr_ipc_speak_ssml(
		ssml,
		(int32_t)symbolLevel,
		(int32_t)priority,
		asynchronous,
		invoke_registered_mark_cb,
		NULL
	);
}

error_status_t __stdcall nvdaController_setOnSsmlMarkReachedCallback(
	onSsmlMarkReachedFuncType callback
) {
	ensure_cb_cs();
	EnterCriticalSection(&g_cb_cs);
	g_mark_cb = callback;
	LeaveCriticalSection(&g_cb_cs);
	return ERROR_SUCCESS;
}

error_status_t __stdcall nvdaController_getProcessId(unsigned long *pid) {
	return linda_ctlr_ipc_get_process_id(pid);
}

error_status_t __stdcall nvdaController_isSpeaking(boolean *isSpeaking) {
	return linda_ctlr_ipc_is_speaking(isSpeaking);
}
