#include "controller_ipc.h"
#include "controller_ncalrpc_srv.h"
#include "linda_utf.h"
#include "linda_wine_sys.h"

#include <fcntl.h>
#include <io.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static HANDLE g_stop_event = NULL;
static SERVICE_STATUS_HANDLE g_svc_status_handle = NULL;
static SERVICE_STATUS g_svc_status;
static const wchar_t *g_svc_explicit_ep = NULL;

static void report_service_state(DWORD state, DWORD exit_code, DWORD wait_hint) {
	if (!g_svc_status_handle) {
		return;
	}
	g_svc_status.dwServiceType = SERVICE_WIN32_OWN_PROCESS;
	g_svc_status.dwCurrentState = state;
	g_svc_status.dwControlsAccepted =
		(state == SERVICE_START_PENDING) ? 0 : (SERVICE_ACCEPT_STOP | SERVICE_ACCEPT_SHUTDOWN);
	g_svc_status.dwWin32ExitCode = exit_code;
	g_svc_status.dwWaitHint = wait_hint;
	SetServiceStatus(g_svc_status_handle, &g_svc_status);
}

static void WINAPI ncalrpc_service_ctrl_handler(DWORD ctrl) {
	if (ctrl == SERVICE_CONTROL_STOP || ctrl == SERVICE_CONTROL_SHUTDOWN) {
		report_service_state(SERVICE_STOP_PENDING, 0, 2000);
		if (g_stop_event) {
			SetEvent(g_stop_event);
		}
	}
}

static void WINAPI ncalrpc_service_main(DWORD argc, LPWSTR *argv) {
	(void)argc;
	(void)argv;
	g_svc_status_handle = RegisterServiceCtrlHandlerW(L"LindaNcalrpcHost", ncalrpc_service_ctrl_handler);
	if (!g_svc_status_handle) {
		return;
	}
	memset(&g_svc_status, 0, sizeof(g_svc_status));
	g_stop_event = CreateEventW(NULL, TRUE, FALSE, NULL);
	if (!g_stop_event) {
		report_service_state(SERVICE_STOPPED, ERROR_OUTOFMEMORY, 0);
		return;
	}
	wchar_t ep[256] = L"";
	linda_ctlr_srv_err_t rc = linda_ctlr_srv_start(g_svc_explicit_ep, ep, 256);
	if (rc == LINDA_CTLR_SRV_ERR_ALREADY_RUNNING) {
		report_service_state(SERVICE_RUNNING, 0, 0);
		CloseHandle(g_stop_event);
		g_stop_event = NULL;
		report_service_state(SERVICE_STOPPED, 0, 0);
		return;
	}
	if (rc != LINDA_CTLR_SRV_OK) {
		CloseHandle(g_stop_event);
		g_stop_event = NULL;
		report_service_state(SERVICE_STOPPED, ERROR_SERVICE_SPECIFIC_ERROR, 0);
		return;
	}
	report_service_state(SERVICE_RUNNING, 0, 0);
	(void)linda_ctlr_ipc_test_if_running();
	WaitForSingleObject(g_stop_event, INFINITE);
	linda_ctlr_srv_stop(true);
	linda_ctlr_ipc_shutdown(true);
	CloseHandle(g_stop_event);
	g_stop_event = NULL;
	report_service_state(SERVICE_STOPPED, 0, 0);
}

static BOOL WINAPI console_ctrl_handler(DWORD ctrl_type) {
	(void)ctrl_type;
	if (g_stop_event) {
		SetEvent(g_stop_event);
	}
	return TRUE;
}

int wmain(int argc, wchar_t **argv);

int wmain(int argc, wchar_t **argv) {
	const wchar_t *explicit_ep = NULL;
	bool exit_on_stdin_eof = false;
	bool service_mode = false;
	bool system_mode = false;
	for (int i = 1; i < argc; ++i) {
		if (wcscmp(argv[i], L"--endpoint") == 0 && i + 1 < argc) {
			explicit_ep = argv[++i];
		} else if (wcscmp(argv[i], L"--stdin-eof") == 0) {
			exit_on_stdin_eof = true;
		} else if (wcscmp(argv[i], L"--service") == 0) {
			service_mode = true;
		} else if (wcscmp(argv[i], L"--system") == 0) {
			system_mode = true;
		}
	}

	if (service_mode) {
		FreeConsole();
		g_svc_explicit_ep = explicit_ep;
		static wchar_t svc_name[] = L"LindaNcalrpcHost";
		SERVICE_TABLE_ENTRYW table[] = {
			{svc_name, ncalrpc_service_main},
			{NULL, NULL},
		};
		if (StartServiceCtrlDispatcherW(table)) {
			return 0;
		}
		if (GetLastError() != ERROR_FAILED_SERVICE_CONTROLLER_CONNECT) {
			return 1;
		}
	}

	HANDLE sys_exit_event = NULL;
	if (system_mode) {
		FreeConsole();
		/* Mark as Wine system process so this host exits automatically when all non-system
		 * Windows processes in the prefix terminate (issue #107). */
		sys_exit_event = linda_wine_make_process_system();
	}

	_setmode(_fileno(stdout), _O_BINARY);
	setvbuf(stdout, NULL, _IONBF, 0);

	g_stop_event = CreateEventW(NULL, TRUE, FALSE, NULL);
	if (!g_stop_event) {
		if (sys_exit_event) {
			CloseHandle(sys_exit_event);
		}
		return 1;
	}
	SetConsoleCtrlHandler(console_ctrl_handler, TRUE);

	wchar_t ep[256] = L"";
	linda_ctlr_srv_err_t rc = linda_ctlr_srv_start(explicit_ep, ep, 256);
	if (rc == LINDA_CTLR_SRV_ERR_ALREADY_RUNNING) {
		printf("ALREADY_RUNNING\n");
		fflush(stdout);
		CloseHandle(g_stop_event);
		if (sys_exit_event) {
			CloseHandle(sys_exit_event);
		}
		return 0;
	}
	if (rc != LINDA_CTLR_SRV_OK) {
		fprintf(stderr, "linda_ncalrpc_host: start failed (%d)\n", (int)rc);
		CloseHandle(g_stop_event);
		if (sys_exit_event) {
			CloseHandle(sys_exit_event);
		}
		return 1;
	}

	char *ep_utf8 = NULL;
	if (!linda_utf16_to_utf8(ep, &ep_utf8, NULL) || !ep_utf8) {
		free(ep_utf8);
		ep_utf8 = _strdup("");
	}
	printf("READY endpoint=%s pid=%lu\n", ep_utf8, (unsigned long)GetCurrentProcessId());
	fflush(stdout);
	free(ep_utf8);

	/* Pre-register with Linda's Wine bridge server once the ncalrpc endpoint is listening. */
	(void)linda_ctlr_ipc_test_if_running();

	if (exit_on_stdin_eof) {
		char buf[64];
		while (fgets(buf, sizeof(buf), stdin) != NULL) {
			if (strncmp(buf, "quit", 4) == 0) {
				break;
			}
		}
	} else if (sys_exit_event != NULL) {
		HANDLE waits[2] = {g_stop_event, sys_exit_event};
		WaitForMultipleObjects(2, waits, FALSE, INFINITE);
	} else {
		WaitForSingleObject(g_stop_event, INFINITE);
	}

	linda_ctlr_srv_stop(true);
	linda_ctlr_ipc_shutdown(true);
	CloseHandle(g_stop_event);
	if (sys_exit_event) {
		CloseHandle(sys_exit_event);
	}
	return 0;
}
