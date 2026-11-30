"""Tier 2 E2E tests (boundary, corner, error cases) for Features F3, F4, and F5."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path

import harness

from . import build_apps, wine_session

SESSION_CONFIG = harness.HERE / "fixtures" / "sessionConfig" / "nvda.ini"
TIMED_SPEECH = {"LINDA_TRANSCRIPT_MODE": "timed", "LINDA_TRANSCRIPT_MS_PER_CHAR": "10"}
STARTUP_BOUND = 60.0
FREEZE_RECORD = "Recovered from freeze"
SETTLE = 0.35
RC_RE = re.compile(r"^rc=(-?\d+)\s+hex=0x([0-9a-fA-F]+)(?:\s+(.*))?$")

V1_ONLY_DLL_C = r"""
#include "nvdaController.h"
#include <stdio.h>
#include <stdlib.h>

static RPC_CLIENT_INTERFACE g_v1_if = {
	sizeof(RPC_CLIENT_INTERFACE),
	{{0xDFF50B99, 0xF7FD, 0x4CA7, {0xA8, 0x2C, 0xDA, 0xEB, 0x3E, 0x02, 0x52, 0x95}}, {1, 0}},
	{{0x8A885D04, 0x1CEB, 0x11C9, {0x9F, 0xE8, 0x08, 0x00, 0x2B, 0x10, 0x48, 0x60}}, {2, 0}},
	NULL, 0, NULL, 0, NULL, 0,
};

static void resolve_ep(wchar_t *out, size_t cap) {
	DWORD len = GetEnvironmentVariableW(L"LINDA_NVDA_CTLR_ENDPOINT", out, (DWORD)cap);
	if (len > 0 && len < cap) return;
	DWORD sid = 0;
	ProcessIdToSessionId(GetCurrentProcessId(), &sid);
	wchar_t desk[128] = L"Default";
	HDESK hd = GetThreadDesktop(GetCurrentThreadId());
	if (hd) {
		DWORD needed = 0;
		GetUserObjectInformationW(hd, UOI_NAME, desk, sizeof(desk), &needed);
	}
	_snwprintf(out, cap - 1, L"NvdaCtlr.%lu.%ls", (unsigned long)sid, desk);
	out[cap - 1] = L'\0';
}

static RPC_STATUS norm_err(RPC_STATUS st) {
	if (st == RPC_S_SERVER_UNAVAILABLE || st == RPC_S_NO_ENDPOINT_FOUND ||
	    st == EPT_S_NOT_REGISTERED || st == ERROR_FILE_NOT_FOUND ||
	    st == RPC_S_INVALID_ENDPOINT_FORMAT) {
		return RPC_S_SERVER_UNAVAILABLE;
	}
	return st;
}

static error_status_t call_v1(unsigned int op, const uint8_t *buf, size_t len) {
	wchar_t ep[256];
	resolve_ep(ep, 256);
	RPC_WSTR sb = NULL;
	RPC_STATUS st = RpcStringBindingComposeW(NULL, (RPC_WSTR)L"ncalrpc", NULL, (RPC_WSTR)ep, NULL, &sb);
	if (st != RPC_S_OK) return (error_status_t)norm_err(st);
	RPC_BINDING_HANDLE hb = NULL;
	st = RpcBindingFromStringBindingW(sb, &hb);
	RpcStringFreeW(&sb);
	if (st != RPC_S_OK || !hb) return (error_status_t)norm_err(st);
	RPC_MESSAGE msg;
	memset(&msg, 0, sizeof(msg));
	msg.Handle = hb;
	msg.RpcInterfaceInformation = &g_v1_if;
	msg.ProcNum = op;
	msg.DataRepresentation = 0x00000010UL;
	msg.BufferLength = (unsigned int)len;
	st = I_RpcGetBuffer(&msg);
	if (st != RPC_S_OK) { RpcBindingFree(&hb); return (error_status_t)norm_err(st); }
	if (len > 0 && buf && msg.Buffer) memcpy(msg.Buffer, buf, len);
	st = I_RpcSendReceive(&msg);
	if (st != RPC_S_OK) { I_RpcFreeBuffer(&msg); RpcBindingFree(&hb); return (error_status_t)norm_err(st); }
	error_status_t ret = RPC_X_BAD_STUB_DATA;
	if (msg.Buffer && msg.BufferLength >= 4u) {
		uint32_t v = 0;
		size_t off = 0;
		if (ndr_read_u32((const uint8_t *)msg.Buffer, msg.BufferLength, &off, &v)) ret = (error_status_t)v;
	}
	I_RpcFreeBuffer(&msg);
	RpcBindingFree(&hb);
	return ret;
}

error_status_t __stdcall nvdaController_testIfRunning(void) {
	return call_v1(NVDA_CTLR_OP_TEST_IF_RUNNING, NULL, 0);
}

error_status_t __stdcall nvdaController_speakText(const wchar_t *text) {
	if (!text) return ERROR_INVALID_PARAMETER;
	size_t sz = ndr_wstr_wire_size(text);
	uint8_t *b = (uint8_t *)calloc(1, sz);
	size_t w = ndr_write_wstr(b, 0, text);
	error_status_t rc = call_v1(NVDA_CTLR_OP_SPEAK_TEXT, b, w);
	free(b);
	return rc;
}

error_status_t __stdcall nvdaController_cancelSpeech(void) {
	return call_v1(NVDA_CTLR_OP_CANCEL_SPEECH, NULL, 0);
}

error_status_t __stdcall nvdaController_brailleMessage(const wchar_t *msg) {
	if (!msg) return ERROR_INVALID_PARAMETER;
	size_t sz = ndr_wstr_wire_size(msg);
	uint8_t *b = (uint8_t *)calloc(1, sz);
	size_t w = ndr_write_wstr(b, 0, msg);
	error_status_t rc = call_v1(NVDA_CTLR_OP_BRAILLE_MESSAGE, b, w);
	free(b);
	return rc;
}
"""


def _parse_rc(reply: str) -> tuple[int, dict[str, str]]:
	match = RC_RE.match(reply.strip())
	assert match is not None, f"Unexpected controller reply: {reply!r}"
	rc = int(match.group(1))
	if rc == 0xFFFFFFFF:
		rc = -1
	extra: dict[str, str] = {}
	if match.group(3):
		for token in match.group(3).split():
			if "=" in token:
				key, val = token.split("=", 1)
				extra[key] = val
	return rc, extra


def _wait_for_linda_ready(
	wine_desktop: wine_session.WineDesktop,
	launch: harness.Launch,
	info_path: Path | None = None,
) -> None:
	target_info = info_path or (Path(os.environ["XDG_RUNTIME_DIR"]) / "linda" / "wine-bridge.json")
	deadline = time.monotonic() + STARTUP_BOUND
	while not target_info.is_file():
		assert launch.process.poll() is None, f"Linda exited early:\n{launch.describe()}"
		assert time.monotonic() < deadline, f"Timed out waiting for {target_info}\n{launch.describe()}"
		time.sleep(0.05)

	spoke_time = False
	while time.monotonic() < deadline and not spoke_time:
		mark = wine_desktop.mark()
		wine_desktop.press("Insert+F12", gap=0.1)
		inner_deadline = min(deadline, time.monotonic() + 2.0)
		while time.monotonic() < inner_deadline:
			assert launch.process.poll() is None, f"Linda exited early:\n{launch.describe()}"
			spoken = wine_desktop.spoken_since(mark)
			if any(
				"If typing stops reaching programs" not in item and any(ch.isdigit() for ch in item)
				for item in spoken
			):
				spoke_time = True
				break
			time.sleep(0.05)
	assert spoke_time, f"Linda did not become responsive within {STARTUP_BOUND}s\n{launch.describe()}"

	live_apps = [app for app in wine_desktop._wine_apps if app.process.poll() is None]
	if live_apps:
		titles = [app.title for app in live_apps if app.hwnd != 0 and app.title]
		while time.monotonic() < deadline:
			assert launch.process.poll() is None, f"Linda exited early:\n{launch.describe()}"
			nvda_log = launch.text("nvda.log")
			has_ncalrpc = "exe='linda_ncalrpc_host" in nvda_log
			has_bridge = not titles or "exe='linda_wine_bridge64.exe'" in nvda_log
			has_initial_focus = not titles or any(
				title in s for title in titles for s in wine_desktop.spoken_since(0)
			)
			if has_ncalrpc and has_bridge and has_initial_focus:
				return
			time.sleep(0.05)
		raise AssertionError(
			f"Wine bridge / ncalrpc_host did not register within {STARTUP_BOUND}s\n{launch.describe()}"
		)


def _wait_for_spoken_text(
	wine_desktop: wine_session.WineDesktop,
	needle: str,
	*,
	since: int,
	timeout: float = 5.0,
) -> list[str]:
	deadline = time.monotonic() + timeout
	while time.monotonic() < deadline:
		spoken = wine_desktop.spoken_since(since)
		if any(needle in item for item in spoken):
			return spoken
		time.sleep(0.05)
	raise AssertionError(f"Timed out waiting for {needle!r}; got {wine_desktop.spoken_since(since)}")


def _activate_foreground(app: wine_session.WineApp, timeout: float = 5.0) -> None:
	app.activate(timeout=timeout)
	deadline = time.monotonic() + timeout
	while time.monotonic() < deadline:
		if app.cmd("is_foreground", timeout=2.0) == "1":
			return
		time.sleep(0.05)
	raise AssertionError(f"App {app.command} did not reach foreground within {timeout} s")


def _copy_app_bundle(dst_dir: Path, exe: Path, dll: Path | None = None) -> Path:
	dst_dir.mkdir(parents=True, exist_ok=True)
	dst_exe = dst_dir / exe.name
	shutil.copy2(exe, dst_exe)
	if dll is not None:
		shutil.copy2(dll, dst_dir / dll.name)
	return dst_exe


def _write_sleep_full_app_module(app_mods_dir: Path, module_stem: str) -> None:
	app_mods_dir.mkdir(parents=True, exist_ok=True)
	(app_mods_dir / f"{module_stem}.py").write_text(
		'import appModuleHandler\n\n\nclass AppModule(appModuleHandler.AppModule):\n\tsleepMode = "full"\n',
		encoding="utf-8",
	)


# T2-F3-01
def test_controllerTestIfRunningWhenLindaStoppedReturns1722(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_prefix: Path,
) -> None:
	app32 = wine_desktop.start_app(
		wine_bins.controller_app_32,
		prefix=wine_prefix,
		wine_path=[wine_bins.dll_dir],
		title="Controller Test App",
	)
	app64 = wine_desktop.start_app(
		wine_bins.controller_app_64,
		prefix=wine_prefix,
		wine_path=[wine_bins.dll_dir],
		title="Controller Test App",
	)

	assert "v1=1" in app32.cmd("load")
	assert "v1=1" in app64.cmd("load")

	for app in (app32, app64):
		rc_run, _ = _parse_rc(app.cmd("test_running"))
		assert rc_run == 1722, f"Expected 1722 (RPC_S_SERVER_UNAVAILABLE), got {rc_run}"
		assert _parse_rc(app.cmd("speak No Linda"))[0] != 0
		assert _parse_rc(app.cmd("cancel"))[0] != 0
		assert _parse_rc(app.cmd("braille No Linda"))[0] != 0
		assert app.cmd("ping") == ""

	wine_desktop.close()


# T2-F3-02
def test_controllerEmptyNullAndHugeUtf16Strings(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_prefix: Path,
	braille_recorder: wine_session.BrailleRecorder,
) -> None:
	braille_recorder.cols = 80
	app64 = wine_desktop.start_app(
		wine_bins.controller_app_64,
		prefix=wine_prefix,
		wine_path=[wine_bins.dll_dir],
		title="Controller Test App",
	)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_for_linda_ready(wine_desktop, launch)

	app64.cmd("load")
	assert _parse_rc(app64.cmd("test_running"))[0] == 0

	# Empty & NULL calls must not crash Linda or the Wine app.
	assert _parse_rc(app64.cmd("speak_empty"))[0] == 0
	assert _parse_rc(app64.cmd("braille_empty"))[0] == 0
	assert _parse_rc(app64.cmd("speak_null"))[0] != 0
	assert _parse_rc(app64.cmd("braille_null"))[0] != 0
	assert app64.cmd("ping") == ""

	# Huge 16 KB utterance.
	mark_big = wine_desktop.mark()
	assert _parse_rc(app64.cmd("speak_big 16384"))[0] == 0
	_wait_for_spoken_text(wine_desktop, "ABCDEF", since=mark_big, timeout=5.0)

	# UTF-16 CJK, Polish, and emoji fidelity in speech & braille.
	for text, expected_speech in (
		("日本語テスト", "日本語テスト"),
		("Zażółć", "Zażółć"),
		("😀🚀", "grinning face  rocket"),
	):
		mark = wine_desktop.mark()
		bmark = braille_recorder.mark()
		assert _parse_rc(app64.cmd(f"speak {text}"))[0] == 0
		assert _parse_rc(app64.cmd(f"braille {text}"))[0] == 0
		_wait_for_spoken_text(wine_desktop, expected_speech, since=mark, timeout=5.0)
		braille_recorder.wait_for(text, since=bmark, timeout=5.0)

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T2-F3-03
def test_controllerSleepFullReturnsMinusOneVsSleepModeTrue(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_prefix: Path,
	braille_recorder: wine_session.BrailleRecorder,
	tmp_path: Path,
) -> None:
	app64 = wine_desktop.start_app(
		wine_bins.controller_app_64,
		prefix=wine_prefix,
		wine_path=[wine_bins.dll_dir],
		title="Controller Test App",
	)
	app64.activate()
	app64.cmd("load")

	# Phase A: sleepMode=True (NVDA+shift+s) allows Controller Client speech/braille/cancel.
	launch1 = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_for_linda_ready(wine_desktop, launch1)

	smark = wine_desktop.mark()
	wine_desktop.press("Insert+shift+s")
	wine_desktop.expect("Sleep mode on", since=smark, timeout=5.0)

	mark_a = wine_desktop.mark()
	bmark_a = braille_recorder.mark()
	assert _parse_rc(app64.cmd("speak Allowed in sleep true"))[0] == 0
	assert _parse_rc(app64.cmd("braille Braille in sleep true"))[0] == 0
	assert _parse_rc(app64.cmd("cancel"))[0] == 0
	wine_desktop.expect("Allowed in sleep true", since=mark_a, timeout=5.0)
	braille_recorder.wait_for("Braille in sleep true", since=bmark_a, timeout=5.0)

	smark_off = wine_desktop.mark()
	wine_desktop.press("Insert+shift+s")
	wine_desktop.expect("Sleep mode off", since=smark_off, timeout=5.0)

	exit_mark = wine_desktop.mark()
	wine_desktop.press("Insert+q")
	wine_desktop.expect("Exit Linda…", since=exit_mark, timeout=5.0)
	wine_desktop.press("Return")
	launch1.waitForExit(10.0)
	assert launch1.process.returncode == 0, launch1.describe()
	wine_desktop.assert_clean(launch1, log_names=("nvda.log",))
	app64.close()

	# Phase B: sleepMode="full" (SLEEP_FULL) blocks Controller Client with -1.
	app_mods = tmp_path / "appModules"
	_write_sleep_full_app_module(app_mods, "controller_app_64")
	launch2 = wine_desktop.start_nvda(SESSION_CONFIG, app_modules_dir=app_mods)
	_wait_for_linda_ready(wine_desktop, launch2)

	app64_b = wine_desktop.start_app(
		wine_bins.controller_app_64,
		prefix=wine_prefix,
		wine_path=[wine_bins.dll_dir],
		title="Controller Test App",
	)
	_activate_foreground(app64_b)
	app64_b.cmd("load")
	time.sleep(SETTLE)

	mark_b = wine_desktop.mark()
	bmark_b = braille_recorder.mark()
	assert _parse_rc(app64_b.cmd("speak Blocked by sleep full"))[0] == -1
	assert _parse_rc(app64_b.cmd("cancel"))[0] == -1
	assert _parse_rc(app64_b.cmd("braille Blocked braille full"))[0] == -1
	time.sleep(SETTLE)
	assert not any("Blocked by sleep full" in s for s in wine_desktop.spoken_since(mark_b))
	assert not any("Blocked braille full" in b for b in braille_recorder.texts_since(bmark_b))

	wine_desktop.close()
	assert launch2.process.returncode == 0, launch2.describe()
	wine_desktop.assert_clean(launch2, log_names=("nvda.log",))


# T2-F3-04
def test_controllerBrailleDisabledOrLiveRegionsOff(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_prefix: Path,
	braille_recorder: wine_session.BrailleRecorder,
	tmp_path: Path,
) -> None:
	base_cfg = SESSION_CONFIG.read_text(encoding="utf-8")
	custom_cfg = base_cfg.replace(
		"[braille]\n\tdisplay = noBraille",
		"[braille]\n\tdisplay = noBraille\n\treportLiveRegions = DISABLED",
	)
	cfg_path = tmp_path / "nvda_no_live_braille.ini"
	cfg_path.write_text(custom_cfg, encoding="utf-8")

	app64 = wine_desktop.start_app(
		wine_bins.controller_app_64,
		prefix=wine_prefix,
		wine_path=[wine_bins.dll_dir],
		title="Controller Test App",
	)
	launch = wine_desktop.start_nvda(cfg_path)
	_wait_for_linda_ready(wine_desktop, launch)

	app64.cmd("load")
	bmark = braille_recorder.mark()
	assert _parse_rc(app64.cmd("braille Suppressed live braille"))[0] == 0
	time.sleep(SETTLE)
	assert not any("Suppressed live braille" in txt for txt in braille_recorder.texts_since(bmark))

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T2-F3-05
def test_controllerRapidSpeakCancelBurst(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_prefix: Path,
) -> None:
	app32 = wine_desktop.start_app(
		wine_bins.controller_app_32,
		prefix=wine_prefix,
		wine_path=[wine_bins.dll_dir],
		title="Controller Test App",
	)
	app64 = wine_desktop.start_app(
		wine_bins.controller_app_64,
		prefix=wine_prefix,
		wine_path=[wine_bins.dll_dir],
		title="Controller Test App",
	)
	launch = wine_desktop.start_nvda(SESSION_CONFIG, env=TIMED_SPEECH)
	_wait_for_linda_ready(wine_desktop, launch)

	app32.cmd("load")
	app64.cmd("load")
	for idx in range(25):
		assert _parse_rc(app32.cmd(f"speak Burst 32 item {idx}"))[0] == 0
		assert _parse_rc(app32.cmd("cancel"))[0] == 0
		assert _parse_rc(app64.cmd(f"speak Burst 64 item {idx}"))[0] == 0
		assert _parse_rc(app64.cmd("cancel"))[0] == 0

	time.sleep(SETTLE)
	rc_spk, extra_spk = _parse_rc(app64.cmd("is_speaking"))
	assert rc_spk == 0 and extra_spk.get("speaking") == "0", extra_spk
	assert app32.cmd("ping") == "" and app64.cmd("ping") == ""

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	assert FREEZE_RECORD not in launch.text("nvda.log")
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T2-F4-01
def test_speakSsmlInvalidEnumsAndMalformedXmlReturn0x57(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_prefix: Path,
) -> None:
	app64 = wine_desktop.start_app(
		wine_bins.controller_app_64,
		prefix=wine_prefix,
		wine_path=[wine_bins.dll_dir],
		title="Controller Test App",
	)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_for_linda_ready(wine_desktop, launch)

	app64.cmd("load")
	assert _parse_rc(app64.cmd("test_running"))[0] == 0

	for cmd in (
		"speak_ssml 999 0 1 <speak>bad symbol</speak>",
		"speak_ssml 0 99 1 <speak>bad priority</speak>",
		"speak_ssml 0 0 1 <speak>unclosed",
		"speak_ssml_null 0 0 1",
	):
		rc, _ = _parse_rc(app64.cmd(cmd))
		assert rc == 0x57, f"Expected 0x57 (87) for {cmd!r}, got {rc}"

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T2-F4-02
def test_speakSsmlSleepFullReturnsAccessDenied0x5(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	app_mods = tmp_path / "appModules"
	_write_sleep_full_app_module(app_mods, "controller_app_64")

	launch = wine_desktop.start_nvda(SESSION_CONFIG, app_modules_dir=app_mods)
	_wait_for_linda_ready(wine_desktop, launch)

	app64 = wine_desktop.start_app(
		wine_bins.controller_app_64,
		prefix=wine_prefix,
		wine_path=[wine_bins.dll_dir],
		title="Controller Test App",
	)
	_activate_foreground(app64)
	app64.cmd("load")
	time.sleep(SETTLE)

	mark = wine_desktop.mark()
	rc, _ = _parse_rc(app64.cmd("speak_ssml -1 0 1 <speak>Blocked SSML text</speak>"))
	assert rc == 0x5, f"Expected 0x5 (ERROR_ACCESS_DENIED), got {rc}"
	time.sleep(SETTLE)
	assert not any("Blocked SSML text" in s for s in wine_desktop.spoken_since(mark))

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T2-F4-03
def test_speakSsmlSyncCancelledReturns0x4C7(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_prefix: Path,
) -> None:
	app64 = wine_desktop.start_app(
		wine_bins.controller_app_64,
		prefix=wine_prefix,
		wine_path=[wine_bins.dll_dir],
		title="Controller Test App",
	)
	launch = wine_desktop.start_nvda(SESSION_CONFIG, env=TIMED_SPEECH)
	_wait_for_linda_ready(wine_desktop, launch)

	app64.cmd("load")
	assert _parse_rc(app64.cmd("test_running"))[0] == 0

	long_body = "long utterance word " * 30
	mark = wine_desktop.mark()
	started = app64.cmd(f"speak_ssml_bg -1 0 0 <speak>{long_body}</speak>")
	assert started == "started", started
	_wait_for_spoken_text(wine_desktop, "long utterance", since=mark, timeout=5.0)

	assert _parse_rc(app64.cmd("cancel"))[0] == 0
	rc_wait, _ = _parse_rc(app64.cmd("wait_ssml"))
	assert rc_wait == 0x4C7, f"Expected 0x4C7 (1223 ERROR_CANCELLED), got {rc_wait}"

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T2-F4-04
def test_speakSsmlAsyncDoesNotInvokeMarkCallback(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_prefix: Path,
) -> None:
	app64 = wine_desktop.start_app(
		wine_bins.controller_app_64,
		prefix=wine_prefix,
		wine_path=[wine_bins.dll_dir],
		title="Controller Test App",
	)
	launch = wine_desktop.start_nvda(SESSION_CONFIG, env=TIMED_SPEECH)
	_wait_for_linda_ready(wine_desktop, launch)

	app64.cmd("load")
	assert _parse_rc(app64.cmd("set_mark_cb 1"))[0] == 0
	app64.cmd("clear_marks")

	mark = wine_desktop.mark()
	rc, _ = _parse_rc(app64.cmd("speak_ssml -1 0 1 <speak>Hi <mark name='x'/>there</speak>"))
	assert rc == 0
	_wait_for_spoken_text(wine_desktop, "there", since=mark, timeout=5.0)
	time.sleep(SETTLE)
	assert app64.cmd("get_marks") == "marks="

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T2-F4-05
def test_isSpeakingAndGetPidNullPointersReturn0x57(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_prefix: Path,
) -> None:
	app64 = wine_desktop.start_app(
		wine_bins.controller_app_64,
		prefix=wine_prefix,
		wine_path=[wine_bins.dll_dir],
		title="Controller Test App",
	)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_for_linda_ready(wine_desktop, launch)

	app64.cmd("load")
	assert _parse_rc(app64.cmd("test_running"))[0] == 0
	assert _parse_rc(app64.cmd("is_speaking_null"))[0] == 0x57
	assert _parse_rc(app64.cmd("get_pid_null"))[0] == 0x57

	assert _parse_rc(app64.cmd("set_mark_cb 1"))[0] == 0
	assert _parse_rc(app64.cmd("set_mark_cb 0"))[0] == 0
	app64.cmd("clear_marks")
	assert _parse_rc(app64.cmd("speak_ssml -1 0 0 <speak>One<mark name='cleared'/></speak>"))[0] == 0
	assert app64.cmd("get_marks") == "marks="

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T2-F5-01
def test_bundledV1OnlyAppDllWithRunningV3Server(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_toolchain: build_apps.Toolchain,
	wine_prefix: Path,
	braille_recorder: wine_session.BrailleRecorder,
	tmp_path: Path,
) -> None:
	assert wine_toolchain.mingw64 is not None
	v1_dir = tmp_path / "v1app"
	v1_dir.mkdir(parents=True)
	v1_c = v1_dir / "v1_only_dll.c"
	v1_def = v1_dir / "v1_only.def"
	v1_dll = v1_dir / "nvdaControllerClient64.dll"
	v1_c.write_text(V1_ONLY_DLL_C, encoding="utf-8")
	v1_def.write_text(
		"EXPORTS\n"
		"nvdaController_testIfRunning\n"
		"nvdaController_speakText\n"
		"nvdaController_cancelSpeech\n"
		"nvdaController_brailleMessage\n",
		encoding="utf-8",
	)
	proc = subprocess.run(
		[
			str(wine_toolchain.mingw64.gcc),
			"-O2",
			"-Wall",
			"-Wextra",
			"-shared",
			"-static",
			*wine_toolchain.mingw64.mcfgthread_flags,
			f"-I{build_apps.APPS_DIR}",
			"-s",
			"-o",
			str(v1_dll),
			str(v1_c),
			str(v1_def),
			"-lrpcrt4",
			"-lkernel32",
		],
		capture_output=True,
		text=True,
		timeout=60,
		check=False,
	)
	assert proc.returncode == 0, f"v1 DLL build failed:\n{proc.stdout}\n{proc.stderr}"

	exe64 = _copy_app_bundle(v1_dir, wine_bins.controller_app_64, dll=None)
	app64 = wine_desktop.start_app(exe64, prefix=wine_prefix, title="Controller Test App")
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_for_linda_ready(wine_desktop, launch)

	load_info = app64.cmd("load")
	assert load_info == "v1=1 v2=0 v3=0", f"Expected v1-only DLL, got {load_info!r}"
	assert _parse_rc(app64.cmd("test_running"))[0] == 0

	mark = wine_desktop.mark()
	bmark = braille_recorder.mark()
	assert _parse_rc(app64.cmd("speak V1 client hello"))[0] == 0
	assert _parse_rc(app64.cmd("braille V1 braille"))[0] == 0
	assert _parse_rc(app64.cmd("cancel"))[0] == 0
	wine_desktop.expect("V 1 client hello", since=mark, timeout=5.0)
	braille_recorder.wait_for("V1 braille", since=bmark, timeout=5.0)

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T2-F5-02
def test_ncalrpcNamespaceIsolationAcrossSeparateDisplays(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	xdg1 = tmp_path / "xdg_display_1"
	xdg2 = tmp_path / "xdg_display_2"
	xdg1.mkdir(mode=0o700)
	xdg2.mkdir(mode=0o700)
	info1 = xdg1 / "linda" / "wine-bridge.json"

	exe_live = _copy_app_bundle(tmp_path / "live", wine_bins.controller_app_64, wine_bins.controller_dll_64)
	exe_iso = _copy_app_bundle(tmp_path / "iso", wine_bins.controller_app_64, wine_bins.controller_dll_64)

	launch = wine_desktop.start_nvda(SESSION_CONFIG, env={"XDG_RUNTIME_DIR": str(xdg1)})
	_wait_for_linda_ready(wine_desktop, launch, info_path=info1)

	app_live = wine_desktop.start_app(
		exe_live,
		prefix=wine_prefix,
		env={"XDG_RUNTIME_DIR": str(xdg1)},
		title="Controller Test App",
	)
	app_iso = wine_desktop.start_app(
		exe_iso,
		prefix=wine_prefix,
		env={"XDG_RUNTIME_DIR": str(xdg2), "LINDA_NVDA_CTLR_ENDPOINT": "NvdaCtlr.99.IsolatedDesk"},
		title="Controller Test App",
	)

	app_live.cmd("load")
	app_iso.cmd("load")

	rc_live, _ = _parse_rc(app_live.cmd("test_running"))
	rc_iso, _ = _parse_rc(app_iso.cmd("test_running"))
	assert rc_live == 0, f"Live display endpoint failed: {rc_live}"
	assert rc_iso == 1722, f"Isolated display endpoint unexpectedly connected: {rc_iso}"
	assert not (xdg2 / "linda" / "wine-bridge.json").exists()

	mark = wine_desktop.mark()
	assert _parse_rc(app_live.cmd("speak Display one only"))[0] == 0
	wine_desktop.expect("Display one only", since=mark, timeout=5.0)

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T2-F5-03
def test_shimDllWorksWhenProcessCwdIsReadOnly(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_toolchain: build_apps.Toolchain,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	ro_dir = tmp_path / "ro_cwd"
	exe64 = _copy_app_bundle(ro_dir, wine_bins.controller_app_64, dll=None)
	os.chmod(ro_dir, 0o555)
	try:
		launch = wine_desktop.start_nvda(SESSION_CONFIG)
		_wait_for_linda_ready(wine_desktop, launch)

		stderr_path = wine_desktop.directory / "ro_cwd.stderr.txt"
		cmd = [
			"sh",
			"-c",
			f'cd {shlex.quote(str(ro_dir))} && exec "$@"',
			"_",
			str(wine_toolchain.wine),
			str(exe64),
		]
		app = wine_session.WineApp(
			cmd,
			env=wine_session.build_wine_env(wine_prefix),
			stderr_path=stderr_path,
			title="Controller Test App",
		)
		wine_desktop._wine_apps.append(app)
		app.wait_ready(timeout=20.0)
		app.wait_window(timeout=20.0)

		load_info = app.cmd("load")
		assert "v1=1" in load_info, load_info
		assert _parse_rc(app.cmd("test_running"))[0] == 0

		mark = wine_desktop.mark()
		assert _parse_rc(app.cmd("speak Read only cwd speech"))[0] == 0
		wine_desktop.expect("Read only cwd speech", since=mark, timeout=5.0)

		wine_desktop.close()
		assert launch.process.returncode == 0, launch.describe()
		wine_desktop.assert_clean(launch, log_names=("nvda.log",))
	finally:
		os.chmod(ro_dir, 0o755)


# T2-F5-04
def test_bundledDllCallsBeforeFirstWindowShown(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	exe64 = _copy_app_bundle(tmp_path / "nohwnd64", wine_bins.controller_app_64, wine_bins.controller_dll_64)
	app64 = wine_desktop.start_app(
		exe64,
		"--no-hwnd",
		prefix=wine_prefix,
		wait_win=False,
	)
	assert app64.hwnd == 0

	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_for_linda_ready(wine_desktop, launch)

	assert "v1=1" in app64.cmd("load")
	assert _parse_rc(app64.cmd("test_running"))[0] == 0

	mark = wine_desktop.mark()
	assert _parse_rc(app64.cmd("speak Headless before window"))[0] == 0
	wine_desktop.expect("Headless before window", since=mark, timeout=5.0)

	rc_pid, extra_pid = _parse_rc(app64.cmd("get_pid"))
	assert rc_pid == 0 and int(extra_pid.get("pid", "0")) == launch.process.pid

	created = app64.cmd("create_window")
	assert created.startswith("HWND=0x"), created

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T2-F5-05
def test_clientRecoversAfterBridgeProcessRestart(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	xdg_run = tmp_path / "xdg"
	xdg_run.mkdir(mode=0o700)
	info_path = xdg_run / "linda" / "wine-bridge.json"

	exe64 = _copy_app_bundle(tmp_path / "bundled64", wine_bins.controller_app_64, wine_bins.controller_dll_64)
	app64 = wine_desktop.start_app(
		exe64,
		prefix=wine_prefix,
		env={"XDG_RUNTIME_DIR": str(xdg_run)},
		title="Controller Test App",
	)
	app64.cmd("load")

	launch1 = wine_desktop.start_nvda(SESSION_CONFIG, env={"XDG_RUNTIME_DIR": str(xdg_run)})
	_wait_for_linda_ready(wine_desktop, launch1, info_path=info_path)

	assert _parse_rc(app64.cmd("test_running"))[0] == 0
	mark1 = wine_desktop.mark()
	assert _parse_rc(app64.cmd("speak Before bridge restart"))[0] == 0
	wine_desktop.expect("Before bridge restart", since=mark1, timeout=5.0)

	exit_mark = wine_desktop.mark()
	wine_desktop.press("Insert+q")
	wine_desktop.expect("Exit Linda…", since=exit_mark, timeout=5.0)
	wine_desktop.press("Return")
	launch1.waitForExit(10.0)
	assert launch1.process.returncode == 0, launch1.describe()
	wine_desktop.assert_clean(launch1, log_names=("nvda.log",))

	rc_down, _ = _parse_rc(app64.cmd("test_running"))
	assert rc_down == 1722

	launch2 = wine_desktop.start_nvda(SESSION_CONFIG, env={"XDG_RUNTIME_DIR": str(xdg_run)})
	_wait_for_linda_ready(wine_desktop, launch2, info_path=info_path)

	deadline = time.monotonic() + 10.0
	recovered = False
	while time.monotonic() < deadline:
		rc_up, _ = _parse_rc(app64.cmd("test_running"))
		if rc_up == 0:
			recovered = True
			break
		time.sleep(0.1)
	assert recovered, "Controller client did not recover from 1722 after Linda restart"

	mark2 = wine_desktop.mark()
	assert _parse_rc(app64.cmd("speak After bridge restart"))[0] == 0
	wine_desktop.expect("After bridge restart", since=mark2, timeout=5.0)

	wine_desktop.close()
	assert launch2.process.returncode == 0, launch2.describe()
	wine_desktop.assert_clean(launch2, log_names=("nvda.log",))
