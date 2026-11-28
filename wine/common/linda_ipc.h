#ifndef LINDA_IPC_H
#define LINDA_IPC_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define LINDA_IPC_PROTOCOL_VERSION 1u
#define LINDA_IPC_MAX_FRAME_BYTES (16u * 1024u * 1024u)
#define LINDA_IPC_DEFAULT_TIMEOUT_MS 5000u

typedef enum {
	LINDA_IPC_OK = 0,
	LINDA_IPC_ERR_INVALID_ARG = -1,
	LINDA_IPC_ERR_NOT_FOUND = -2,
	LINDA_IPC_ERR_IO = -3,
	LINDA_IPC_ERR_PROTOCOL = -4,
	LINDA_IPC_ERR_AUTH_FAILED = -5,
	LINDA_IPC_ERR_TIMEOUT = -6,
	LINDA_IPC_ERR_DISCONNECTED = -7,
	LINDA_IPC_ERR_REMOTE = -8,
	LINDA_IPC_ERR_NOMEM = -9
} linda_ipc_err_t;

typedef struct {
	uint16_t port;
	uint32_t protocol_version;
	uint32_t pid;
	char token[129];
	char path_utf8[512];
} linda_ipc_endpoint_t;

typedef void (*linda_ipc_event_cb)(void *user_data, const char *method, const char *params_json);

/* Handles an inbound Linux->Wine request. Return true to send ok:true with *out_result_json
 * (allocated with malloc or NULL for "null"), or false to send ok:false with *out_error_code
 * and *out_error_message (allocated with malloc or NULL for default). */
typedef bool (*linda_ipc_request_cb)(
	void *user_data,
	uint64_t id,
	const char *method,
	const char *params_json,
	char **out_result_json,
	int32_t *out_error_code,
	char **out_error_message
);

typedef void (*linda_ipc_disconnect_cb)(void *user_data);

typedef struct {
	const char *prefix_id;
	const char *exe_name;
	uint32_t connect_timeout_ms;
	linda_ipc_event_cb on_event;
	linda_ipc_request_cb on_request;
	linda_ipc_disconnect_cb on_disconnect;
	void *user_data;
} linda_ipc_config_t;

typedef struct linda_ipc_client linda_ipc_client_t;

/* Discovers the Linda Wine bridge endpoint from LINDA_WINE_BRIDGE_INFO or $XDG_RUNTIME_DIR/linda/wine-bridge.json. */
linda_ipc_err_t linda_ipc_discover(linda_ipc_endpoint_t *out_ep);

/* Connects to endpoint on 127.0.0.1:<port> and completes the authenticated hello handshake. */
linda_ipc_err_t linda_ipc_connect(
	const linda_ipc_endpoint_t *ep,
	const linda_ipc_config_t *cfg,
	linda_ipc_client_t **out_client
);

uint64_t linda_ipc_session_id(const linda_ipc_client_t *client);
bool linda_ipc_is_connected(linda_ipc_client_t *client);

/* Sends a Wine->Linux RPC request and waits for the matching response frame.
 * Caller frees *out_result_json / *out_error_json via linda_ipc_free(). */
linda_ipc_err_t linda_ipc_call(
	linda_ipc_client_t *client,
	const char *method,
	const char *params_json,
	uint32_t timeout_ms,
	char **out_result_json,
	char **out_error_json
);

/* Sends a Wine->Linux async event notification (no id). */
linda_ipc_err_t linda_ipc_send_event(
	linda_ipc_client_t *client,
	const char *method,
	const char *params_json
);

/* Sends a response frame for a pulled Linux->Wine request. */
linda_ipc_err_t linda_ipc_send_response(
	linda_ipc_client_t *client,
	uint64_t id,
	bool ok,
	const char *result_json,
	int32_t error_code,
	const char *error_message
);

/* Pulls the next queued server->client event when on_event callback is NULL. */
linda_ipc_err_t linda_ipc_pull_event(
	linda_ipc_client_t *client,
	uint32_t timeout_ms,
	char **out_method,
	char **out_params_json
);

/* Pulls the next queued server->client request when on_request callback is NULL. */
linda_ipc_err_t linda_ipc_pull_request(
	linda_ipc_client_t *client,
	uint32_t timeout_ms,
	uint64_t *out_id,
	char **out_method,
	char **out_params_json
);

/* Closes the connection, wakes waiters, joins the reader thread, and frees client.
 * Must NOT be called synchronously from inside on_event or on_request callbacks
 * (signal another thread to close instead). */
void linda_ipc_close(linda_ipc_client_t *client);
void linda_ipc_free(void *ptr);

/* File-backed shared memory helper (POSIX path mapped via Wine Z:\ / wine_get_dos_file_name). */
typedef struct {
	void *view;
	size_t size;
	void *file_handle;
	void *map_handle;
} linda_shm_t;

linda_ipc_err_t linda_shm_open(const char *path_utf8, size_t min_size, bool writable, linda_shm_t *out_shm);
linda_ipc_err_t linda_shm_flush(linda_shm_t *shm, size_t offset, size_t len);
void linda_shm_close(linda_shm_t *shm);

#ifdef __cplusplus
}
#endif

#endif /* LINDA_IPC_H */
