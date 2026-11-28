#ifndef LINDA_E2E_WINE_APPS_COMMON_H
#define LINDA_E2E_WINE_APPS_COMMON_H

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
#include <fcntl.h>
#include <io.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

#ifdef __cplusplus
#include <string>
#include <vector>
#endif

#define E2E_WM_APP_CMD (WM_APP + 100)
#define E2E_WM_APP_DEFERRED (WM_APP + 101)

#ifdef __cplusplus
namespace e2e {

inline void init_stdio() {
	_setmode(_fileno(stdout), _O_BINARY);
	_setmode(_fileno(stdin), _O_BINARY);
	setvbuf(stdout, nullptr, _IONBF, 0);
}

inline void emit_ready(HWND hwnd) {
	printf(
		"READY HWND=0x%llx PID=%lu\n",
		static_cast<unsigned long long>(reinterpret_cast<uintptr_t>(hwnd)),
		static_cast<unsigned long>(GetCurrentProcessId())
	);
	fflush(stdout);
}

inline std::wstring utf8_to_wide(const std::string &src) {
	if (src.empty()) {
		return {};
	}
	int len = MultiByteToWideChar(CP_UTF8, 0, src.data(), static_cast<int>(src.size()), nullptr, 0);
	if (len <= 0) {
		return {};
	}
	std::wstring out(static_cast<size_t>(len), L'\0');
	MultiByteToWideChar(CP_UTF8, 0, src.data(), static_cast<int>(src.size()), out.data(), len);
	return out;
}

inline std::string wide_to_utf8(const std::wstring &src) {
	if (src.empty()) {
		return {};
	}
	int len = WideCharToMultiByte(
		CP_UTF8, 0, src.data(), static_cast<int>(src.size()), nullptr, 0, nullptr, nullptr
	);
	if (len <= 0) {
		return {};
	}
	std::string out(static_cast<size_t>(len), '\0');
	WideCharToMultiByte(
		CP_UTF8, 0, src.data(), static_cast<int>(src.size()), out.data(), len, nullptr, nullptr
	);
	return out;
}

inline void split_command(const std::string &line, std::string &cmd, std::string &arg) {
	size_t start = 0;
	while (start < line.size() && (line[start] == ' ' || line[start] == '\t')) {
		++start;
	}
	size_t sp = line.find_first_of(" \t", start);
	if (sp == std::string::npos) {
		cmd = line.substr(start);
		arg.clear();
		return;
	}
	cmd = line.substr(start, sp - start);
	size_t arg_start = sp + 1;
	while (arg_start < line.size() && (line[arg_start] == ' ' || line[arg_start] == '\t')) {
		++arg_start;
	}
	arg = (arg_start < line.size()) ? line.substr(arg_start) : std::string();
}

struct CmdRequest {
	std::string line;
	HANDLE done_event;
	std::string reply;
	bool should_quit;
};

class StdinHarness {
public:
	explicit StdinHarness(HWND hwnd) : m_hwnd(hwnd), m_thread(nullptr), m_quitting(0) {
		InitializeCriticalSection(&m_reply_cs);
	}

	~StdinHarness() {
		bool joined = true;
		if (m_thread != nullptr) {
			DWORD wait_ms = InterlockedCompareExchange(&m_quitting, 0, 0) ? 2000 : 50;
			if (WaitForSingleObject(m_thread, wait_ms) != WAIT_OBJECT_0) {
				joined = false;
			}
			CloseHandle(m_thread);
			m_thread = nullptr;
		}
		if (joined) {
			DeleteCriticalSection(&m_reply_cs);
		}
	}

	void start() {
		m_thread = CreateThread(nullptr, 0, thread_proc, this, 0, nullptr);
	}

	void write_reply(const std::string &line) {
		EnterCriticalSection(&m_reply_cs);
		fwrite(line.data(), 1, line.size(), stdout);
		fputc('\n', stdout);
		fflush(stdout);
		LeaveCriticalSection(&m_reply_cs);
	}

	static bool handle_wm_cmd(LPARAM lParam, const std::string &(*handler)(const std::string &, bool &quit_flag, void *ctx), void *ctx) {
		auto *req = reinterpret_cast<CmdRequest *>(lParam);
		if (req == nullptr) {
			return false;
		}
		bool quit_flag = false;
		req->reply = handler(req->line, quit_flag, ctx);
		req->should_quit = quit_flag;
		SetEvent(req->done_event);
		if (quit_flag) {
			PostQuitMessage(0);
		}
		return true;
	}

private:
	static bool read_stdin_line(std::string &out) {
		out.clear();
		bool got_any = false;
		for (;;) {
			int ch = fgetc(stdin);
			if (ch == EOF) {
				return got_any;
			}
			got_any = true;
			if (ch == '\n') {
				break;
			}
			if (ch != '\r') {
				out.push_back(static_cast<char>(ch));
			}
		}
		return true;
	}

	bool dispatch_line(const std::string &line, DWORD timeout_ms, bool exit_on_timeout) {
		auto *req = new CmdRequest();
		req->line = line;
		req->done_event = CreateEventW(nullptr, TRUE, FALSE, nullptr);
		req->should_quit = false;

		if (!PostMessageW(m_hwnd, E2E_WM_APP_CMD, 0, reinterpret_cast<LPARAM>(req))) {
			CloseHandle(req->done_event);
			delete req;
			if (exit_on_timeout) {
				ExitProcess(0);
			}
			write_reply("ERR post_message_failed");
			return false;
		}

		DWORD wait_rc = WaitForSingleObject(req->done_event, timeout_ms);
		if (wait_rc != WAIT_OBJECT_0) {
			if (exit_on_timeout) {
				write_reply("OK");
				ExitProcess(0);
			}
			write_reply("ERR timeout");
			return false;
		}

		std::string reply = req->reply;
		bool quit = req->should_quit;
		CloseHandle(req->done_event);
		delete req;

		if (!reply.empty()) {
			write_reply(reply);
		}
		return quit;
	}

	static DWORD WINAPI thread_proc(LPVOID param) {
		auto *self = static_cast<StdinHarness *>(param);
		std::string line;
		while (read_stdin_line(line)) {
			std::string cmd;
			std::string arg;
			split_command(line, cmd, arg);
			if (cmd == "quit") {
				InterlockedExchange(&self->m_quitting, 1);
				self->dispatch_line("quit", 500, true);
				return 0;
			}
			if (self->dispatch_line(line, 30000, false)) {
				InterlockedExchange(&self->m_quitting, 1);
				return 0;
			}
		}
		// EOF on stdin: request clean exit, force-exiting if GUI thread is hung.
		InterlockedExchange(&self->m_quitting, 1);
		auto *req = new CmdRequest();
		req->line = "quit";
		req->done_event = CreateEventW(nullptr, TRUE, FALSE, nullptr);
		req->should_quit = true;
		if (!PostMessageW(self->m_hwnd, E2E_WM_APP_CMD, 0, reinterpret_cast<LPARAM>(req))) {
			CloseHandle(req->done_event);
			delete req;
			ExitProcess(0);
		}
		if (WaitForSingleObject(req->done_event, 500) != WAIT_OBJECT_0) {
			ExitProcess(0);
		}
		CloseHandle(req->done_event);
		delete req;
		return 0;
	}

	HWND m_hwnd;
	HANDLE m_thread;
	LONG m_quitting;
	CRITICAL_SECTION m_reply_cs;
};

}  // namespace e2e
#endif  // __cplusplus

#endif  // LINDA_E2E_WINE_APPS_COMMON_H
