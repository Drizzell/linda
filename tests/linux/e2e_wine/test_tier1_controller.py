"""Tier 1 E2E tests for Features F3, F4, and F5 (NVDA Controller Client v1-v3 & DLL discovery)."""

from __future__ import annotations

import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

import harness

from . import build_apps, wine_session

SESSION_CONFIG = harness.HERE / "fixtures" / "sessionConfig" / "nvda.ini"
TIMED_SPEECH = {"LINDA_TRANSCRIPT_MODE": "timed", "LINDA_TRANSCRIPT_MS_PER_CHAR": "10"}
STARTUP_BOUND = 60.0
CANCEL_BOUND = 0.2
SETTLE = 0.35
RC_RE = re.compile(r"^rc=(-?\d+)\s+hex=0x([0-9a-fA-F]+)(?:\s+(.*))?$")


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


def _transcript(launch: harness.Launch) -> list[dict[str, Any]]:
	path = launch.directory / "transcript.jsonl"
	return harness.transcriptRecords().readRecords(path) if path.exists() else []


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

	if wine_desktop._wine_apps:
		titles = [app.title for app in wine_desktop._wine_apps if app.hwnd != 0 and app.title]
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


def _copy_app_bundle(dst_dir: Path, exe: Path, dll: Path | None = None) -> Path:
	dst_dir.mkdir(parents=True, exist_ok=True)
	dst_exe = dst_dir / exe.name
	shutil.copy2(exe, dst_exe)
	if dll is not None:
		shutil.copy2(dll, dst_dir / dll.name)
	return dst_exe


# T1-F3-01
def test_controllerTestIfRunningReturnsZero32And64(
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
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_for_linda_ready(wine_desktop, launch)

	assert "v1=1" in app32.cmd("load")
	assert "v1=1" in app64.cmd("load")
	rc32, _ = _parse_rc(app32.cmd("test_running"))
	rc64, _ = _parse_rc(app64.cmd("test_running"))
	assert rc32 == 0, f"32-bit testIfRunning returned {rc32}"
	assert rc64 == 0, f"64-bit testIfRunning returned {rc64}"

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T1-F3-02
def test_controllerSpeakText32And64(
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
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_for_linda_ready(wine_desktop, launch)

	app32.cmd("load")
	app64.cmd("load")
	mark = wine_desktop.mark()
	rc32, _ = _parse_rc(app32.cmd("speak Hello from 32"))
	assert rc32 == 0
	rc64, _ = _parse_rc(app64.cmd("speak Hello from 64"))
	assert rc64 == 0
	wine_desktop.expect("Hello from 32", "Hello from 64", since=mark, timeout=5.0)

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T1-F3-03
def test_controllerCancelSpeechInterruptsActiveUtterance(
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
	time.sleep(SETTLE)
	before = len(_transcript(launch))
	mark = wine_desktop.mark()
	rc_spk, _ = _parse_rc(app64.cmd("speak_big 500"))
	assert rc_spk == 0

	deadline = time.monotonic() + 5.0
	while not wine_desktop.spoken_since(mark):
		assert time.monotonic() < deadline, "speak_big 500 produced no speech"
		time.sleep(0.01)

	pressed = time.monotonic()
	rc_cancel, _ = _parse_rc(app64.cmd("cancel"))
	assert rc_cancel == 0
	time.sleep(SETTLE)

	records = _transcript(launch)[before:]
	cancels = [i for i, rec in enumerate(records) if rec["kind"] == "cancel" and rec["t"] >= pressed]
	assert cancels, f"cancelSpeech did not record cancel in transcript: {records}"
	assert records[cancels[0]]["t"] - pressed <= CANCEL_BOUND, records
	assert not [rec for rec in records[cancels[0] :] if rec["kind"] == "speak"], records

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T1-F3-04
def test_controllerBrailleMessage32And64(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_prefix: Path,
	braille_recorder: wine_session.BrailleRecorder,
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
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_for_linda_ready(wine_desktop, launch)

	app32.cmd("load")
	app64.cmd("load")

	bmark32 = braille_recorder.mark()
	rc32, _ = _parse_rc(app32.cmd("braille HP 32"))
	assert rc32 == 0
	braille_recorder.wait_for("HP 32", since=bmark32, timeout=5.0)

	bmark64 = braille_recorder.mark()
	rc64, _ = _parse_rc(app64.cmd("braille HP 85"))
	assert rc64 == 0
	braille_recorder.wait_for("HP 85", since=bmark64, timeout=5.0)

	recs = braille_recorder.since(bmark64)
	matching = [r for r in recs if "HP 85" in str(r.get("rawText", ""))]
	assert matching and any(c != 0 for c in matching[-1].get("cells", []))

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T1-F3-05
def test_controllerSequentialSpeechQueuingPreservesOrder(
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
	mark = wine_desktop.mark()
	for word in ("First", "Second", "Third"):
		rc, _ = _parse_rc(app64.cmd(f"speak {word}"))
		assert rc == 0

	wine_desktop.expect("First", "Second", "Third", since=mark, timeout=5.0)
	spoken = wine_desktop.spoken_since(mark)
	assert spoken.index("First") < spoken.index("Second") < spoken.index("Third"), spoken

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T1-F4-01
def test_controllerSpeakSsmlAsyncAndPriorities(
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
	time.sleep(SETTLE)
	before = len(_transcript(launch))
	mark = wine_desktop.mark()

	# NORMAL (0), async (1)
	rc_norm, _ = _parse_rc(
		app64.cmd(
			"speak_ssml -1 0 1 <speak>Background phrase one two three "
			'<break time="100ms"/>four five six</speak>'
		)
	)
	assert rc_norm == 0
	# NOW (2), async (1) interrupts low-priority speech
	rc_now, _ = _parse_rc(
		app64.cmd('speak_ssml -1 2 1 <speak><prosody pitch="high">Urgent</prosody></speak>')
	)
	assert rc_now == 0
	# NEXT (1), async (1)
	rc_next, _ = _parse_rc(app64.cmd("speak_ssml -1 1 1 <speak>Queued next</speak>"))
	assert rc_next == 0

	_wait_for_spoken_text(wine_desktop, "Urgent", since=mark, timeout=5.0)
	_wait_for_spoken_text(wine_desktop, "Queued next", since=mark, timeout=5.0)
	records = _transcript(launch)[before:]
	assert any(rec["kind"] == "speak" for rec in records), records

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T1-F4-02
def test_controllerSpeakSsmlSyncWithMarks(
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
	rc_cb, _ = _parse_rc(app64.cmd("set_mark_cb 1"))
	assert rc_cb == 0
	app64.cmd("clear_marks")

	rc_ssml, _ = _parse_rc(
		app64.cmd("speak_ssml -1 0 0 <speak>One<mark name='m1'/>Two<mark name='m2'/></speak>")
	)
	assert rc_ssml == 0
	marks_reply = app64.cmd("get_marks")
	assert marks_reply == "marks=m1,m2", f"Unexpected marks reply: {marks_reply!r}"

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T1-F4-03
def test_controllerSpeakSsmlSymbolLevels(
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

	mark_all = wine_desktop.mark()
	rc_all, _ = _parse_rc(app64.cmd("speak_ssml 300 0 1 <speak>a+b/c</speak>"))
	assert rc_all == 0
	spoken_all = _wait_for_spoken_text(wine_desktop, "plus", since=mark_all, timeout=5.0)
	assert any("slash" in s for s in spoken_all), spoken_all

	mark_none = wine_desktop.mark()
	rc_none, _ = _parse_rc(app64.cmd("speak_ssml 0 0 1 <speak>a+b/c</speak>"))
	assert rc_none == 0
	deadline = time.monotonic() + 5.0
	while not wine_desktop.spoken_since(mark_none):
		assert time.monotonic() < deadline
		time.sleep(0.05)
	time.sleep(SETTLE)
	spoken_none = wine_desktop.spoken_since(mark_none)
	assert all("plus" not in s and "slash" not in s for s in spoken_none), spoken_none

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T1-F4-04
def test_controllerIsSpeakingReflectsLiveSynthState(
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
	idle_deadline = time.monotonic() + 3.0
	while True:
		rc_before, extra_before = _parse_rc(app64.cmd("is_speaking"))
		assert rc_before == 0
		if extra_before.get("speaking") == "0":
			break
		assert time.monotonic() < idle_deadline, f"Startup speech still active: {extra_before}"
		time.sleep(0.05)

	rc_spk, _ = _parse_rc(app64.cmd("speak_big 250"))
	assert rc_spk == 0

	saw_speaking = False
	deadline = time.monotonic() + 4.0
	while time.monotonic() < deadline:
		rc_during, extra_during = _parse_rc(app64.cmd("is_speaking"))
		assert rc_during == 0
		if extra_during.get("speaking") == "1":
			saw_speaking = True
			break
		time.sleep(0.05)
	assert saw_speaking, "isSpeaking never returned True during 2.5s timed utterance"

	done_deadline = time.monotonic() + 8.0
	saw_idle = False
	while time.monotonic() < done_deadline:
		rc_after, extra_after = _parse_rc(app64.cmd("is_speaking"))
		assert rc_after == 0
		if extra_after.get("speaking") == "0":
			saw_idle = True
			break
		time.sleep(0.1)
	assert saw_idle, "isSpeaking remained True after timed utterance completed"

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T1-F4-05
def test_controllerGetProcessIdMatchesLindaPid(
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
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_for_linda_ready(wine_desktop, launch)

	app32.cmd("load")
	app64.cmd("load")
	rc32, extra32 = _parse_rc(app32.cmd("get_pid"))
	rc64, extra64 = _parse_rc(app64.cmd("get_pid"))
	assert rc32 == 0 and int(extra32.get("pid", "0")) == launch.process.pid
	assert rc64 == 0 and int(extra64.get("pid", "0")) == launch.process.pid

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T1-F5-01
def test_bundledOfficialDllViaNcalrpc32And64(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	exe32 = _copy_app_bundle(tmp_path / "bundled32", wine_bins.controller_app_32, wine_bins.controller_dll_32)
	exe64 = _copy_app_bundle(tmp_path / "bundled64", wine_bins.controller_app_64, wine_bins.controller_dll_64)

	app32 = wine_desktop.start_app(exe32, prefix=wine_prefix, title="Controller Test App")
	app64 = wine_desktop.start_app(exe64, prefix=wine_prefix, title="Controller Test App")
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_for_linda_ready(wine_desktop, launch)

	assert "v1=1" in app32.cmd("load")
	assert "v1=1" in app64.cmd("load")

	rc32, _ = _parse_rc(app32.cmd("test_running"))
	rc64, _ = _parse_rc(app64.cmd("test_running"))
	assert rc32 == 0 and rc64 == 0

	mark = wine_desktop.mark()
	assert _parse_rc(app32.cmd("speak Bundled 32"))[0] == 0
	assert _parse_rc(app64.cmd("speak Bundled 64"))[0] == 0
	wine_desktop.expect("Bundled 32", "Bundled 64", since=mark, timeout=5.0)

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T1-F5-02
def test_unbundledAppUsesShimDllFromPrefixOrWinepath32(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_prefix: Path,
	braille_recorder: wine_session.BrailleRecorder,
	tmp_path: Path,
) -> None:
	exe32 = _copy_app_bundle(tmp_path / "unbundled32", wine_bins.controller_app_32, dll=None)

	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_for_linda_ready(wine_desktop, launch)

	app32 = wine_desktop.start_app(exe32, prefix=wine_prefix, title="Controller Test App")
	load_info = app32.cmd("load")
	assert "v1=1" in load_info, load_info

	assert _parse_rc(app32.cmd("test_running"))[0] == 0
	mark = wine_desktop.mark()
	bmark = braille_recorder.mark()
	assert _parse_rc(app32.cmd("speak Shim 32 speak"))[0] == 0
	assert _parse_rc(app32.cmd("braille Shim 32 braille"))[0] == 0
	wine_desktop.expect("Shim 32 speak", since=mark, timeout=5.0)
	braille_recorder.wait_for("Shim 32 braille", since=bmark, timeout=5.0)

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T1-F5-03
def test_unbundledAppUsesShimDllFromPrefixOrWinepath64(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_prefix: Path,
	braille_recorder: wine_session.BrailleRecorder,
	tmp_path: Path,
) -> None:
	exe64 = _copy_app_bundle(tmp_path / "unbundled64", wine_bins.controller_app_64, dll=None)

	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_for_linda_ready(wine_desktop, launch)

	app64 = wine_desktop.start_app(exe64, prefix=wine_prefix, title="Controller Test App")
	load_info = app64.cmd("load")
	assert "v1=1" in load_info, load_info

	assert _parse_rc(app64.cmd("test_running"))[0] == 0
	mark = wine_desktop.mark()
	bmark = braille_recorder.mark()
	assert _parse_rc(app64.cmd("speak Shim 64 speak"))[0] == 0
	assert _parse_rc(app64.cmd("braille Shim 64 braille"))[0] == 0
	wine_desktop.expect("Shim 64 speak", since=mark, timeout=5.0)
	braille_recorder.wait_for("Shim 64 braille", since=bmark, timeout=5.0)

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T1-F5-04
def test_controllerV1ThroughV3OverNcalrpc(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	exe64 = _copy_app_bundle(
		tmp_path / "linked64", wine_bins.controller_linked_64, wine_bins.controller_dll_64
	)
	app64 = wine_desktop.start_app(exe64, prefix=wine_prefix, title="Controller Linked App")

	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_for_linda_ready(wine_desktop, launch)

	assert _parse_rc(app64.cmd("test_running"))[0] == 0
	mark = wine_desktop.mark()
	assert _parse_rc(app64.cmd("speak Linked v1 speech"))[0] == 0
	wine_desktop.expect("Linked v 1 speech", since=mark, timeout=5.0)

	assert _parse_rc(app64.cmd("speak_ssml -1 0 1 <speak>Linked v2 ssml</speak>"))[0] == 0
	wine_desktop.expect("Linked v 2 ssml", since=mark, timeout=5.0)

	rc_pid, extra_pid = _parse_rc(app64.cmd("get_pid"))
	assert rc_pid == 0 and int(extra_pid.get("pid", "0")) == launch.process.pid

	rc_spk, extra_spk = _parse_rc(app64.cmd("is_speaking"))
	assert rc_spk == 0 and extra_spk.get("speaking") in ("0", "1")

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))


# T1-F5-05
def test_twoAppsConcurrentNcalrpcClients(
	wine_desktop: wine_session.WineDesktop,
	wine_bins: build_apps.WineBins,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	exe32 = _copy_app_bundle(tmp_path / "bundled32", wine_bins.controller_app_32, wine_bins.controller_dll_32)
	exe64 = _copy_app_bundle(tmp_path / "unbundled64", wine_bins.controller_app_64, dll=None)

	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_for_linda_ready(wine_desktop, launch)

	app32 = wine_desktop.start_app(exe32, prefix=wine_prefix, title="Controller Test App")
	app64 = wine_desktop.start_app(exe64, prefix=wine_prefix, title="Controller Test App")
	assert "v1=1" in app32.cmd("load")
	assert "v1=1" in app64.cmd("load")

	assert _parse_rc(app32.cmd("test_running"))[0] == 0
	assert _parse_rc(app64.cmd("test_running"))[0] == 0

	mark = wine_desktop.mark()
	assert _parse_rc(app32.cmd("speak Concurrent 32 client"))[0] == 0
	assert _parse_rc(app64.cmd("speak Concurrent 64 client"))[0] == 0
	_wait_for_spoken_text(wine_desktop, "Concurrent 32 client", since=mark, timeout=5.0)
	_wait_for_spoken_text(wine_desktop, "Concurrent 64 client", since=mark, timeout=5.0)

	wine_desktop.close()
	assert launch.process.returncode == 0, launch.describe()
	wine_desktop.assert_clean(launch, log_names=("nvda.log",))
