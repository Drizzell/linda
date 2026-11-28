#ifndef LINDA_CONTROLLER_NCALRPC_SRV_H
#define LINDA_CONTROLLER_NCALRPC_SRV_H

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
#include <stdbool.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef enum {
	LINDA_CTLR_SRV_OK = 0,
	LINDA_CTLR_SRV_ERR_INVALID_ARG = -1,
	LINDA_CTLR_SRV_ERR_ALREADY_RUNNING = -2,
	LINDA_CTLR_SRV_ERR_RPC = -3,
	LINDA_CTLR_SRV_ERR_NOMEM = -4,
} linda_ctlr_srv_err_t;

/* Resolves endpoint from explicit_ep, LINDA_NVDA_CTLR_ENDPOINT, or NvdaCtlr.<session>.<desk>. */
bool linda_ctlr_srv_resolve_endpoint(const wchar_t *explicit_ep, wchar_t *out, size_t cap);

/* Starts the ncalrpc server (acquiring single-instance Local\LindaNcalrpcHost.<ep> mutex). */
linda_ctlr_srv_err_t linda_ctlr_srv_start(
	const wchar_t *explicit_ep,
	wchar_t *out_ep,
	size_t out_ep_cap
);

/* Unregisters interfaces, optionally stops RPC listening, and releases the instance mutex. */
void linda_ctlr_srv_stop(bool stop_listening);

#ifdef __cplusplus
}
#endif

#endif /* LINDA_CONTROLLER_NCALRPC_SRV_H */
