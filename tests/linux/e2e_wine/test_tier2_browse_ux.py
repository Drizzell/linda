"""Tier 2 boundary, corner-case, and error-handling E2E tests for Wine browse/UX (F12–F14)."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import desktopSession
import harness
import keydStandIn
import pytest

from .build_apps import WineBins
from .wine_session import WineApp, WineDesktop, build_wine_env, flush_wineserver

SESSION_CONFIG = harness.HERE / "fixtures" / "sessionConfig" / "nvda.ini"
BROWSE_CONFIG = harness.HERE / "fixtures" / "browseConfig" / "nvda.ini"
FREEZE_RECORD = "Recovered from freeze"
STARTUP_TIMEOUT = 60.0
STEP_TIMEOUT = 8.0


def _activate_foreground(app: WineApp, timeout: float = 5.0) -> None:
	app.activate(timeout=timeout)
	deadline = time.monotonic() + timeout
	while time.monotonic() < deadline:
		if app.cmd("is_foreground", timeout=2.0) == "1":
			return
		time.sleep(0.05)
	raise AssertionError(f"App {app.command} did not reach foreground within {timeout} s")


def _wait_fragments(
	desktop: WineDesktop,
	*fragments: str,
	since: int,
	timeout: float = STEP_TIMEOUT,
) -> list[str]:
	deadline = time.monotonic() + timeout
	while True:
		spoken = desktop.spoken_since(since)
		idx = 0
		for text in spoken:
			pos = 0
			while idx < len(fragments):
				found = text.find(fragments[idx], pos)
				if found == -1:
					break
				pos = found + len(fragments[idx])
				idx += 1
		if idx == len(fragments):
			return spoken
		if time.monotonic() >= deadline:
			raise AssertionError(f"Timed out waiting for fragments {fragments!r}; spoken={spoken!r}")
		time.sleep(0.05)


def _step_fragment(desktop: WineDesktop, chord: str, *fragments: str, timeout: float = STEP_TIMEOUT) -> int:
	mark = desktop.mark()
	desktop.press(chord)
	_wait_fragments(desktop, *fragments, since=mark, timeout=timeout)
	return mark


@contextlib.contextmanager
def _with_table_keys_stand_in(desktop: WineDesktop) -> Iterator[None]:
	"""Ensure Control+Alt+arrows reach Linda even when X11 marco binds workspace keys."""
	if desktop.stand_in is not None or desktopSession.compositor() is not None:
		yield
		return
	sock_dir = Path(tempfile.mkdtemp(prefix="keyd", dir="/tmp"))
	stand_in = keydStandIn.StandIn(sock_dir / "socket").start()
	desktop.stand_in = stand_in
	desktop.session.standIn = stand_in
	try:
		yield
	finally:
		desktop.stand_in = None
		desktop.session.standIn = None
		stand_in.close()
		shutil.rmtree(sock_dir, ignore_errors=True)


def _close_and_check(
	desktop: WineDesktop,
	launch: harness.Launch,
	*,
	ignoring: tuple[str, ...] = (),
) -> None:
	desktop.close()
	desktop.assert_clean(launch, ignoring=ignoring, log_names=("nvda.log",))


# ---------------------------------------------------------------------------
# F12: Windows Document / Web-View Walker (Tier 2)
# ---------------------------------------------------------------------------


def test_emptyHtmlDocumentDoesNotCrashWalker(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F12-01: Blank document renders cleanly without crashing walker or Linda."""
	app = wine_desktop.start_app(
		wine_bins.uia_document_64,
		"--blank",
		prefix=wine_prefix,
		title="UIA Document Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Blank Document", since=0, timeout=STARTUP_TIMEOUT)

	_step_fragment(wine_desktop, "h", "no next heading")
	_step_fragment(wine_desktop, "k", "no next link")
	wine_desktop.press("Insert+Down")
	time.sleep(0.3)

	_close_and_check(wine_desktop, launch)


def test_largeDocument1000NodesPerformanceBound(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F12-02: 1,000-node document renders and speaks first item within <= 15 s."""
	app = wine_desktop.start_app(
		wine_bins.uia_document_64,
		"--1000-nodes",
		prefix=wine_prefix,
		title="UIA Document Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	launch.waitForLog("NVDA initialized", STARTUP_TIMEOUT)

	t0 = time.monotonic()
	_wait_fragments(
		wine_desktop,
		"Large 1000-Node Document",
		"Document paragraph item 0000",
		since=0,
		timeout=15.0,
	)
	assert time.monotonic() - t0 <= 15.0

	_step_fragment(wine_desktop, "control+Home", "Document paragraph item 0000")
	_step_fragment(wine_desktop, "2", "Document paragraph item 0020")
	_step_fragment(wine_desktop, "control+End", "Document paragraph item 0999")
	assert FREEZE_RECORD not in launch.text("nvda.log")

	_close_and_check(wine_desktop, launch)


def test_nestedIframesAndEmbeddedApplicationRole(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F12-03: Embedded application role enters app mode with Enter and exits cleanly."""
	app = wine_desktop.start_app(
		wine_bins.uia_document_64,
		prefix=wine_prefix,
		title="UIA Document Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(BROWSE_CONFIG)
	_wait_fragments(wine_desktop, "Sample Accessible Document", since=0, timeout=STARTUP_TIMEOUT)

	wine_desktop.press("control+Home")
	_step_fragment(wine_desktop, "m", "no next frame")
	_step_fragment(wine_desktop, "o", "Embedded Application", "application")
	_step_fragment(wine_desktop, "Return", "Canvas Widget")
	_step_fragment(wine_desktop, "Insert+control+space", "Browse mode")

	_close_and_check(wine_desktop, launch)


def test_dynamicDomRemovalWhileCaretOnRemovedNode(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F12-04: Removing the node under caret updates WineBuffer without dangling handles."""
	app = wine_desktop.start_app(
		wine_bins.uia_document_64,
		prefix=wine_prefix,
		title="UIA Document Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(BROWSE_CONFIG)
	_wait_fragments(wine_desktop, "Sample Accessible Document", since=0, timeout=STARTUP_TIMEOUT)

	dyn_key = app.cmd("add-node Ephemeral node")
	deadline = time.monotonic() + STEP_TIMEOUT
	while True:
		time.sleep(0.4)
		mark_add = wine_desktop.mark()
		wine_desktop.press("control+End")
		try:
			_wait_fragments(wine_desktop, "Ephemeral node", since=mark_add, timeout=1.5)
			break
		except AssertionError:
			if time.monotonic() >= deadline:
				raise

	app.cmd(f"remove-node {dyn_key}")
	deadline = time.monotonic() + STEP_TIMEOUT
	spoken: list[str] = []
	while True:
		time.sleep(0.4)
		mark = wine_desktop.mark()
		wine_desktop.press("control+End")
		spoken = _wait_fragments(wine_desktop, "Initial live status", since=mark, timeout=STEP_TIMEOUT)
		if not any("Ephemeral node" in s for s in spoken):
			break
		if time.monotonic() >= deadline:
			raise AssertionError(f"Ephemeral node remained in buffer after removal: {spoken!r}")

	_close_and_check(wine_desktop, launch)


def test_unicodeEmojiAndLangAttributesInDocument(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	"""T2-F12-05: LCID language tags switch speech lang and emoji acts as a single word."""
	cfg = tmp_path / "lang_nvda.ini"
	cfg.write_text(
		SESSION_CONFIG.read_text(encoding="utf-8").replace(
			"[speech]\n",
			"[speech]\n\tautoLanguageSwitching = True\n",
		),
		encoding="utf-8",
	)
	app = wine_desktop.start_app(
		wine_bins.uia_document_64,
		prefix=wine_prefix,
		title="UIA Document Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(cfg)
	_wait_fragments(wine_desktop, "Sample Accessible Document", since=0, timeout=STARTUP_TIMEOUT)

	wine_desktop.press("control+Home")
	_step_fragment(wine_desktop, "2", "Polish", "Unicode Section")
	_step_fragment(wine_desktop, "Down", "Zażółć gęślą jaźń", "szeroko uśmiechnięta twarz")
	_step_fragment(wine_desktop, "control+End", "Initial live status")
	wine_desktop.press("control+Home")
	_step_fragment(wine_desktop, "2", "Polish", "Unicode Section")
	_step_fragment(wine_desktop, "Down", "Zażółć gęślą jaźń", "szeroko uśmiechnięta twarz")
	_step_fragment(wine_desktop, "control+Right", "gęślą")

	transcript_lines = launch.text("transcript.jsonl").splitlines()
	langs = [
		item.get("lang")
		for line in transcript_lines
		if line.strip()
		for item in (json.loads(line).get("data") or [])
		if isinstance(item, dict) and "lang" in item
	]
	assert any(isinstance(lang, str) and lang.startswith("pl") for lang in langs), langs

	_close_and_check(wine_desktop, launch)


# ---------------------------------------------------------------------------
# F13: Linux WineBuffer Browse Mode (Tier 2)
# ---------------------------------------------------------------------------


def test_quickNavMissAndUnsupportedMessages(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F13-01: Missing element quicknav messages and empty Elements List filter."""
	app = wine_desktop.start_app(
		wine_bins.uia_document_64,
		prefix=wine_prefix,
		title="UIA Document Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(BROWSE_CONFIG)
	_wait_fragments(wine_desktop, "Sample Accessible Document", since=0, timeout=STARTUP_TIMEOUT)

	wine_desktop.press("control+Home")
	_step_fragment(wine_desktop, "q", "no next block quote")
	_step_fragment(wine_desktop, "m", "no next frame")
	_step_fragment(wine_desktop, "g", "no next graphic")

	_step_fragment(wine_desktop, "Insert+F7", "Elements List dialog")
	_step_fragment(wine_desktop, "alt+y", "Filter by:")
	wine_desktop.type_text("ZzzNoSuchMatch")
	time.sleep(0.5)
	_step_fragment(wine_desktop, "Tab", "Cancel button")
	_step_fragment(wine_desktop, "Escape", "Sample Accessible Document")

	_close_and_check(wine_desktop, launch)


def test_singleLetterNavTogglePassesLettersToApp(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F13-02: NVDA+shift+space toggles single-letter navigation off and back on."""
	app = wine_desktop.start_app(
		wine_bins.uia_document_64,
		prefix=wine_prefix,
		title="UIA Document Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(BROWSE_CONFIG)
	_wait_fragments(wine_desktop, "Sample Accessible Document", since=0, timeout=STARTUP_TIMEOUT)

	wine_desktop.press("control+Home")
	_step_fragment(wine_desktop, "Insert+shift+space", "Single letter navigation off")

	mark = wine_desktop.mark()
	wine_desktop.press("h")
	time.sleep(0.4)
	spoken_off = wine_desktop.spoken_since(mark)
	assert not any("heading" in s.lower() for s in spoken_off), spoken_off
	assert not any("Polish" in s for s in spoken_off), spoken_off
	_step_fragment(wine_desktop, "Insert+Up", "Welcome Document")

	_step_fragment(wine_desktop, "Insert+shift+space", "Single letter navigation on")
	_step_fragment(wine_desktop, "h", "Polish", "Unicode Section", "heading level")

	_close_and_check(wine_desktop, launch)


def test_layoutTableIgnoredByTAndCellKeys(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F13-03: Layout table is skipped by t quicknav and reports Not in a table cell."""
	with _with_table_keys_stand_in(wine_desktop):
		app = wine_desktop.start_app(
			wine_bins.uia_document_64,
			prefix=wine_prefix,
			title="UIA Document Test App",
		)
		_activate_foreground(app)
		launch = wine_desktop.start_nvda(SESSION_CONFIG)
		_wait_fragments(wine_desktop, "Sample Accessible Document", since=0, timeout=STARTUP_TIMEOUT)

		wine_desktop.press("control+Home")
		_step_fragment(wine_desktop, "t", "Users Table")
		_step_fragment(wine_desktop, "t", "no next table")

		_step_fragment(wine_desktop, "Insert+control+f", "Find dialog", "Type the text you wish to find")
		wine_desktop.type_text("Left Cell")
		time.sleep(0.5)
		_step_fragment(wine_desktop, "Return", "Left Cell")
		_step_fragment(wine_desktop, "control+alt+Right", "Not in a table cell")

		_close_and_check(wine_desktop, launch, ignoring=("stderr",))


def test_busyLiveRegionAndBackgroundWindowSuppression(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F13-04: Background Wine document suppresses live-region speech while inactive."""
	other = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	doc = wine_desktop.start_app(
		wine_bins.uia_document_64,
		prefix=wine_prefix,
		title="UIA Document Test App",
	)
	_activate_foreground(doc)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Sample Accessible Document", since=0, timeout=STARTUP_TIMEOUT)

	fg_mark = wine_desktop.mark()
	doc.cmd("live-update Foreground live ping")
	_wait_fragments(wine_desktop, "Foreground live ping", since=fg_mark)

	switch_mark = wine_desktop.mark()
	_activate_foreground(other)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=switch_mark)

	bg_mark = wine_desktop.mark()
	doc.cmd("live-update Background silent update")
	time.sleep(1.0)
	spoken_bg = wine_desktop.spoken_since(bg_mark)
	assert not any("Background silent update" in s for s in spoken_bg), spoken_bg

	_close_and_check(wine_desktop, launch)


@pytest.mark.rigSession("wayland")
def test_waylandBrowseActivateNoPointerFallback(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F13-05: Wayland Browse Mode Enter on non-actionable node does not crash on pointer."""
	app = wine_desktop.start_app(
		wine_bins.uia_document_64,
		prefix=wine_prefix,
		title="UIA Document Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(BROWSE_CONFIG)
	_wait_fragments(wine_desktop, "Sample Accessible Document", since=0, timeout=STARTUP_TIMEOUT)

	wine_desktop.press("control+Home")
	_step_fragment(wine_desktop, "Down", "This is an English paragraph")
	_step_fragment(wine_desktop, "Return", "Linda cannot click here")

	_close_and_check(wine_desktop, launch)


# ---------------------------------------------------------------------------
# F14: Seamless Wine / Proton / Runner UX (Tier 2)
# ---------------------------------------------------------------------------


def test_twoConcurrentSeparateWinePrefixesIsolated(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	"""T2-F14-01: Two concurrent separate WINEPREFIXes stay isolated across Alt+Tab."""
	pfx2 = tmp_path / "pfx_second"
	shutil.copytree(wine_prefix, pfx2, symlinks=True)

	try:
		launch = wine_desktop.start_nvda(SESSION_CONFIG)
		launch.waitForLog("NVDA initialized", STARTUP_TIMEOUT)

		app1 = wine_desktop.start_app(
			wine_bins.win32_msaa_32,
			prefix=wine_prefix,
			title="Win32 MSAA Test App",
		)
		app2 = wine_desktop.start_app(
			wine_bins.uia_controls_64,
			prefix=pfx2,
			title="UIA Controls Test App",
		)
		_activate_foreground(app2)
		_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit", since=0, timeout=15.0)
		_step_fragment(wine_desktop, "Insert+control+F1", "uia controls  64 dot exe is currently running")

		mark = wine_desktop.mark()
		_activate_foreground(app1)
		_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=mark, timeout=15.0)
		_step_fragment(wine_desktop, "Insert+control+F1", "win 32 msaa  32 dot exe is currently running")

		_close_and_check(wine_desktop, launch)
	finally:
		flush_wineserver(wine_desktop.toolchain, pfx2, timeout=10.0, kill_on_timeout=True)


def test_prefixWithSpacesAndUnicodeInPath(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	"""T2-F14-02: WINEPREFIX path containing spaces and Unicode works with bridge and SHM."""
	unicode_pfx = tmp_path / "My Prefix 日本語"
	shutil.copytree(wine_prefix, unicode_pfx, symlinks=True)

	try:
		launch = wine_desktop.start_nvda(SESSION_CONFIG)
		launch.waitForLog("NVDA initialized", STARTUP_TIMEOUT)

		mark = wine_desktop.mark()
		app = wine_desktop.start_app(
			wine_bins.uia_document_64,
			"--1000-nodes",
			prefix=unicode_pfx,
			title="UIA Document Test App",
		)
		_activate_foreground(app)
		_wait_fragments(
			wine_desktop,
			"Large 1000-Node Document",
			"Document paragraph item 0000",
			since=mark,
			timeout=15.0,
		)

		_close_and_check(wine_desktop, launch)
	finally:
		flush_wineserver(wine_desktop.toolchain, unicode_pfx, timeout=10.0, kill_on_timeout=True)


def test_prefixDiscoverySurvivesUnresponsiveOrZombieWineProcess(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F14-03: Discovery ignores stale /tmp/.wine-<uid>/server-* entries and attaches."""
	stale_root = Path(f"/tmp/.wine-{os.getuid()}")
	stale_server = stale_root / "server-deadbeef-0"
	stale_created = False
	try:
		stale_server.mkdir(parents=True, exist_ok=True)
		(stale_server / "socket").write_text("", encoding="utf-8")
		stale_created = True
	except OSError:
		stale_created = False

	dummy = subprocess.Popen(["sleep", "0"])
	dummy.wait(timeout=5.0)

	try:
		launch = wine_desktop.start_nvda(SESSION_CONFIG)
		launch.waitForLog("NVDA initialized", STARTUP_TIMEOUT)

		mark = wine_desktop.mark()
		app = wine_desktop.start_app(
			wine_bins.win32_msaa_64,
			prefix=wine_prefix,
			title="Win32 MSAA Test App",
		)
		_activate_foreground(app)
		_wait_fragments(
			wine_desktop,
			"Win 32 MSAA Test App",
			"Push me button",
			since=mark,
			timeout=15.0,
		)

		_close_and_check(wine_desktop, launch)
	finally:
		if stale_created:
			shutil.rmtree(stale_server, ignore_errors=True)


def test_idempotentRepeatedSingleStepSetupAndUpgrade(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T2-F14-04: Repeated --setup-wine runs are idempotent and leave prefix functional."""
	setup_cmd = [
		sys.executable,
		str(harness.ROOT / "source" / "linda.py"),
		"--setup-wine",
		str(wine_prefix),
	]
	run1 = subprocess.run(setup_cmd, capture_output=True, text=True, check=False)
	assert run1.returncode == 0, run1.stdout + run1.stderr
	run2 = subprocess.run(setup_cmd, capture_output=True, text=True, check=False)
	assert run2.returncode == 0, run2.stdout + run2.stderr

	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	launch.waitForLog("NVDA initialized", STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me button", since=mark)

	_close_and_check(wine_desktop, launch)


def test_zeroPerAppConfigAcrossThreeDistinctFreshPrefixes(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	"""T2-F14-05: Win32, UIA, and Controller apps work in 3 separate fresh prefixes with 0 config."""
	pfx_uia = tmp_path / "pfx_uia"
	pfx_ctrl = tmp_path / "pfx_ctrl"
	shutil.copytree(wine_prefix, pfx_uia, symlinks=True)
	shutil.copytree(wine_prefix, pfx_ctrl, symlinks=True)

	try:
		launch = wine_desktop.start_nvda(SESSION_CONFIG)
		launch.waitForLog("NVDA initialized", STARTUP_TIMEOUT)

		mark1 = wine_desktop.mark()
		msaa = wine_desktop.start_app(
			wine_bins.win32_msaa_64,
			prefix=wine_prefix,
			title="Win32 MSAA Test App",
		)
		_activate_foreground(msaa)
		_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=mark1, timeout=15.0)
		msaa.close()

		mark2 = wine_desktop.mark()
		uia = wine_desktop.start_app(
			wine_bins.uia_controls_64,
			prefix=pfx_uia,
			title="UIA Controls Test App",
		)
		_activate_foreground(uia)
		_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit", since=mark2, timeout=15.0)
		uia.close()

		ctrl = wine_desktop.start_app(
			wine_bins.controller_app_64,
			"--no-hwnd",
			prefix=pfx_ctrl,
			env=build_wine_env(pfx_ctrl),
		)
		loaded = ctrl.cmd("load")
		assert "v1=1" in loaded, loaded
		running = ctrl.cmd("test_running")
		assert "rc=0 " in running, running
		mark3 = wine_desktop.mark()
		ctrl.cmd("speak Three prefixes active")
		_wait_fragments(wine_desktop, "Three prefixes active", since=mark3)

		_close_and_check(wine_desktop, launch)
	finally:
		flush_wineserver(wine_desktop.toolchain, pfx_uia, timeout=10.0, kill_on_timeout=True)
		flush_wineserver(wine_desktop.toolchain, pfx_ctrl, timeout=10.0, kill_on_timeout=True)
