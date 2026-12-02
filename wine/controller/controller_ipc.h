#ifndef LINDA_CONTROLLER_IPC_H
#define LINDA_CONTROLLER_IPC_H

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
#include <stdbool.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef void (*linda_ctlr_mark_fn)(void *user_data, const wchar_t *mark);
typedef void (*linda_ctlr_state_fn)(void);

/* Initializes synchronization state. Safe to call multiple times or under loader lock. */
void linda_ctlr_ipc_init(void);

/* Registers an optional lock-free notification callback invoked when the IPC link to Linda
 * connects or disconnects (never perform blocking IPC work inside the callback). */
void linda_ctlr_ipc_set_state_callback(linda_ctlr_state_fn cb);

/* Returns true if an active, connected IPC session to Linda currently exists. */
bool linda_ctlr_ipc_is_connected(void);

/* Closes any cached IPC connection and cleans up synchronization primitives.
 * Do NOT call under loader lock during process termination (reserved != NULL)
 * or inside DllMain when an IPC reader thread may be active. */
void linda_ctlr_ipc_shutdown(bool cleanup_cs);

/* Loader-lock-safe DllMain(DLL_PROCESS_DETACH, reserved == NULL) cleanup.
 * Never joins threads or blocks on IPC teardown; returns true if no active
 * connection remained and synchronization primitives were cleaned up. */
bool linda_ctlr_ipc_detach_cleanup(void);

error_status_t linda_ctlr_ipc_test_if_running(void);
error_status_t linda_ctlr_ipc_speak_text(const wchar_t *text);
error_status_t linda_ctlr_ipc_cancel_speech(void);
error_status_t linda_ctlr_ipc_braille_message(const wchar_t *message);
error_status_t linda_ctlr_ipc_speak_ssml(
	const wchar_t *ssml,
	int32_t symbol_level,
	int32_t priority,
	boolean asynchronous,
	linda_ctlr_mark_fn mark_cb,
	void *mark_user_data
);
error_status_t linda_ctlr_ipc_get_process_id(unsigned long *pid);
error_status_t linda_ctlr_ipc_is_speaking(boolean *is_speaking);

#ifdef __cplusplus
}
#endif

#endif /* LINDA_CONTROLLER_IPC_H */
