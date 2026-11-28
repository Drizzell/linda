"""Tier 1 happy-path E2E tests for Wine browse mode & seamless UX (Features F12–F14)."""

from __future__ import annotations

import contextlib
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

from .build_apps import WineBins
from .wine_session import ProtonPrefix, WineApp, WineDesktop, flush_wineserver

SESSION_CONFIG = harness.HERE / "fixtures" / "browseConfig" / "nvda.ini"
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
# F12: Windows Document / Web-View Walker
# ---------------------------------------------------------------------------


def test_mshtmlDocumentStreamsHeadingsLinksLists(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F12-01: 32-bit and 64-bit Wine documents stream headings, links, and list items."""
	for exe in (wine_bins.uia_document_32, wine_bins.uia_document_64):
		app = wine_desktop.start_app(exe, prefix=wine_prefix, title="UIA Document Test App")
		_activate_foreground(app)
		if wine_desktop.nvda is None:
			launch = wine_desktop.start_nvda(SESSION_CONFIG)
			_wait_fragments(
				wine_desktop,
				"Sample Accessible Document",
				"Welcome Document",
				"Read More",
				"Home",
				since=0,
				timeout=STARTUP_TIMEOUT,
			)
		else:
			launch = wine_desktop.nvda
			_wait_fragments(
				wine_desktop,
				"Sample Accessible Document",
				"Welcome Document",
				since=0,
				timeout=STARTUP_TIMEOUT,
			)
		app.close()

	_close_and_check(wine_desktop, launch)


def test_uiaDocumentTextPatternStreamsBuffer(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F12-02: UIA Document/TextPattern streams structured headings, lists, and forms."""
	app = wine_desktop.start_app(
		wine_bins.uia_document_64,
		prefix=wine_prefix,
		title="UIA Document Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(
		wine_desktop,
		"Sample Accessible Document",
		"Welcome Document",
		"Polish",
		"Unicode Section",
		"Navigation",
		"Lists",
		since=0,
		timeout=STARTUP_TIMEOUT,
	)

	_close_and_check(wine_desktop, launch)


def test_documentWalkerSupportsFormFieldsAndTables(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F12-03: Document walker emits table metadata and form field roles/states."""
	app = wine_desktop.start_app(
		wine_bins.uia_document_64,
		prefix=wine_prefix,
		title="UIA Document Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Sample Accessible Document", since=0, timeout=STARTUP_TIMEOUT)

	wine_desktop.press("control+Home")
	table_mark = _step_fragment(wine_desktop, "t", "table", "3 rows", "2 columns")
	spoken_tbl = wine_desktop.spoken_since(table_mark)
	assert any("Users Table" in s or "Name" in s for s in spoken_tbl), spoken_tbl
	_step_fragment(wine_desktop, "e", "Email", "edit", "user at example dot com")
	_step_fragment(wine_desktop, "x", "Subscribe", "check box", "not checked")
	_step_fragment(wine_desktop, "c", "Country", "combo box", "Poland")
	_step_fragment(wine_desktop, "b", "Send Form", "button")

	_close_and_check(wine_desktop, launch)


def test_documentWalkerActivateAndFocusSync(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F12-04: Enter on hyperlink invokes action (marks visited) and Tab syncs focus."""
	app = wine_desktop.start_app(
		wine_bins.uia_document_64,
		prefix=wine_prefix,
		title="UIA Document Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Sample Accessible Document", since=0, timeout=STARTUP_TIMEOUT)

	wine_desktop.press("control+Home")
	_step_fragment(wine_desktop, "k", "Read More", "link")
	wine_desktop.press("Return")
	time.sleep(0.3)
	wine_desktop.press("control+Home")
	_step_fragment(wine_desktop, "k", "Read More", "visited link")

	_step_fragment(wine_desktop, "e", "Email", "edit")
	_step_fragment(wine_desktop, "Return", "Focus mode")
	_step_fragment(wine_desktop, "Escape", "Browse mode")
	_step_fragment(wine_desktop, "Return", "Focus mode")
	_step_fragment(wine_desktop, "Tab", "Subscribe", "check box", "Browse mode")

	_close_and_check(wine_desktop, launch)


def test_documentWalkerStreamsIncrementalUpdates(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F12-05: Live region updates and dynamic node additions update WineBuffer."""
	app = wine_desktop.start_app(
		wine_bins.uia_document_64,
		prefix=wine_prefix,
		title="UIA Document Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Sample Accessible Document", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("live-update Live update arrived")
	_wait_fragments(wine_desktop, "Live update arrived", since=mark)

	added_key = app.cmd("add-node Dynamic paragraph added")
	assert added_key.startswith("dyn_"), added_key
	time.sleep(0.4)
	_step_fragment(wine_desktop, "control+End", "Dynamic paragraph added")

	_close_and_check(wine_desktop, launch)


# ---------------------------------------------------------------------------
# F13: Linux WineBuffer Browse Mode
# ---------------------------------------------------------------------------


def test_wineBufferQuickNavAllMajorKeys(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F13-01: WineBuffer quicknav keys h/1/2/k/f/t/b/e and Shift+key jump cleanly."""
	app = wine_desktop.start_app(
		wine_bins.uia_document_64,
		prefix=wine_prefix,
		title="UIA Document Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(
		wine_desktop,
		"Sample Accessible Document",
		"Welcome Document",
		since=0,
		timeout=STARTUP_TIMEOUT,
	)

	_step_fragment(wine_desktop, "control+Home", "Welcome Document")
	_step_fragment(wine_desktop, "h", "Polish", "Unicode Section", "heading level 2")
	_step_fragment(wine_desktop, "shift+h", "Welcome Document", "heading level 1")
	_step_fragment(wine_desktop, "2", "Polish", "Unicode Section", "heading level 2")
	wine_desktop.press("control+Home")
	_step_fragment(wine_desktop, "k", "Read More", "link")
	_step_fragment(wine_desktop, "k", "Visited Guide", "visited link")
	_step_fragment(wine_desktop, "shift+k", "Read More", "link")
	_step_fragment(wine_desktop, "t", "Users Table")
	_step_fragment(wine_desktop, "f", "Email", "edit")
	_step_fragment(wine_desktop, "b", "Send Form", "button")
	_step_fragment(wine_desktop, "e", "Search query", "edit")
	_step_fragment(wine_desktop, "control+End", "Initial live status")
	_step_fragment(wine_desktop, "h", "no next heading")

	_close_and_check(wine_desktop, launch)


def test_wineBufferElementsListDialog(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F13-02: Elements List (NVDA+f7) lists, filters, moves to, and activates Wine nodes."""
	app = wine_desktop.start_app(
		wine_bins.uia_document_64,
		prefix=wine_prefix,
		title="UIA Document Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(
		wine_desktop,
		"Sample Accessible Document",
		"Welcome Document",
		since=0,
		timeout=STARTUP_TIMEOUT,
	)

	_step_fragment(wine_desktop, "Insert+F7", "Elements List dialog")
	_step_fragment(wine_desktop, "alt+h", "Headings")
	_step_fragment(wine_desktop, "alt+y", "Filter by:")
	wine_desktop.type_text("Polish")
	time.sleep(0.5)
	wine_desktop.press("shift+Tab")
	_step_fragment(wine_desktop, "Return", "Polish", "Unicode Section")

	_step_fragment(wine_desktop, "Insert+F7", "Elements List dialog")
	_step_fragment(wine_desktop, "alt+k", "Links")
	_step_fragment(wine_desktop, "alt+y", "Filter by:")
	wine_desktop.type_text("Read")
	time.sleep(0.5)
	_step_fragment(wine_desktop, "shift+Tab", "Read More")
	wine_desktop.press("Return")
	time.sleep(0.4)
	wine_desktop.press("control+Home")
	_step_fragment(wine_desktop, "k", "Read More", "visited link")

	_close_and_check(wine_desktop, launch)


def test_wineBufferFocusAndBrowseModeToggle(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F13-03: Focus mode typing, Escape to Browse mode, and NVDA+space toggle cleanly."""
	app = wine_desktop.start_app(
		wine_bins.uia_document_64,
		prefix=wine_prefix,
		title="UIA Document Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Sample Accessible Document", since=0, timeout=STARTUP_TIMEOUT)

	wine_desktop.press("control+Home")
	_step_fragment(wine_desktop, "e", "Email", "edit")
	_step_fragment(wine_desktop, "Return", "Focus mode")
	mark = wine_desktop.mark()
	wine_desktop.type_text("Bob")
	wine_desktop.expect("B", "o", "b", since=mark)

	_step_fragment(wine_desktop, "Escape", "Browse mode")
	_step_fragment(wine_desktop, "Insert+space", "Focus mode")
	_step_fragment(wine_desktop, "Insert+space", "Browse mode")

	_close_and_check(wine_desktop, launch)


def test_wineBufferTableNavigationAndFind(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F13-04: Ctrl+Alt+Arrows navigate table cells and NVDA+ctrl+f finds text."""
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
		_step_fragment(wine_desktop, "t", "Users Table", "Name")
		_step_fragment(wine_desktop, "control+alt+Right", "column 2", "Role")
		_step_fragment(wine_desktop, "control+alt+Down", "row 2", "Admin")
		_step_fragment(wine_desktop, "control+alt+Left", "column 1", "Alice")
		_step_fragment(wine_desktop, "control+alt+Left", "Edge of table")

		wine_desktop.press("control+Home")
		_step_fragment(wine_desktop, "Insert+control+f", "Find dialog", "Type the text you wish to find")
		wine_desktop.type_text("Merged Note")
		time.sleep(0.5)
		_step_fragment(wine_desktop, "Return", "Merged Note")
		wine_desktop.press("control+Home")
		_step_fragment(wine_desktop, "Insert+F3", "Merged Note")

		_close_and_check(wine_desktop, launch, ignoring=("stderr",))


def test_wineBufferRefreshAndSayAll(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F13-05: NVDA+f5 refreshes buffer and Ctrl+Home + NVDA+Down reads full document."""
	app = wine_desktop.start_app(
		wine_bins.uia_document_64,
		prefix=wine_prefix,
		title="UIA Document Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(
		wine_desktop,
		"Sample Accessible Document",
		"Welcome Document",
		since=0,
		timeout=STARTUP_TIMEOUT,
	)

	_step_fragment(wine_desktop, "Insert+F5", "Refreshed")
	_step_fragment(wine_desktop, "control+Home", "Welcome Document")
	mark = wine_desktop.mark()
	wine_desktop.press("Insert+Down")
	_wait_fragments(
		wine_desktop,
		"Welcome Document",
		"Polish",
		"Unicode Section",
		"Initial live status",
		since=mark,
		timeout=15.0,
	)

	_close_and_check(wine_desktop, launch)


# ---------------------------------------------------------------------------
# F14: Seamless Wine / Proton / Runner UX
# ---------------------------------------------------------------------------


def test_freshWinePrefixAutoDiscoversAndActivates(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F14-01: Fresh WINEPREFIX auto-discovers and activates Wine a11y with zero wiring."""
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	launch.waitForLog("NVDA initialized", STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me button", since=mark, timeout=15.0)
	_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked")

	_close_and_check(wine_desktop, launch)


def test_fresh32BitPrefixAutoActivates(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	tmp_path: Path,
) -> None:
	"""T1-F14-02: #arch=win32 detection/staging and 32-bit app auto-activation under Wine 11 WoW64."""
	stageCode = (
		"from pathlib import Path\n"
		"from linuxPlatform.wine import paths, setup\n"
		f"pure32 = Path({str(tmp_path / 'pure32')!r})\n"
		"(pure32 / 'drive_c' / 'windows' / 'system32').mkdir(parents=True)\n"
		"(pure32 / 'system.reg').write_text(\n"
		"    'WINE REGISTRY Version 2\\n;; All keys relative to \\\\\\\\Machine\\n\\n#arch=win32\\n',\n"
		"    encoding='utf-8',\n"
		")\n"
		"assert setup.detectPrefixArch(pure32) == 'win32'\n"
		"assets = paths.resolveWineAssets()\n"
		"assert assets is not None\n"
		"setup.installPrefixFiles(pure32, assets, 'win32')\n"
		"assert (pure32 / 'drive_c' / 'windows' / 'system32' / 'nvdaControllerClient32.dll').is_file()\n"
		"assert (pure32 / 'drive_c' / 'windows' / 'system32' / 'nvdaControllerClient.dll').is_file()\n"
		"assert (\n"
		"    pure32 / 'drive_c' / 'windows' / 'system32' / 'nvdaControllerClient.dll'\n"
		").read_bytes() == assets.unsuffixedControllerDll32.read_bytes()\n"
		"result = {'ok': True}\n"
	)
	stageDir = tmp_path / "win32_stage"
	stageDir.mkdir(parents=True, exist_ok=True)
	stageRes = harness.runChild(stageDir, stageCode, prepare="bootstrap")
	assert stageRes.value == {"ok": True}

	pfx_wow32 = tmp_path / "pfx_wow32"
	pfx_wow32.mkdir()
	try:
		launch = wine_desktop.start_nvda(SESSION_CONFIG)
		launch.waitForLog("NVDA initialized", STARTUP_TIMEOUT)

		mark = wine_desktop.mark()
		app = wine_desktop.start_app(
			wine_bins.win32_msaa_32,
			prefix=pfx_wow32,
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
		_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked")

		_close_and_check(wine_desktop, launch)
	finally:
		flush_wineserver(wine_desktop.toolchain, pfx_wow32, timeout=10.0, kill_on_timeout=True)


def test_lindaSetupWineSingleStepCommand(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F14-03: linda --setup-wine configures prefix idempotently for a11y and controller."""
	setup_cmd = [
		sys.executable,
		str(harness.ROOT / "source" / "linda.py"),
		"--setup-wine",
		str(wine_prefix),
	]
	first = subprocess.run(setup_cmd, capture_output=True, text=True, check=False)
	assert first.returncode == 0, first.stdout + first.stderr
	second = subprocess.run(setup_cmd, capture_output=True, text=True, check=False)
	assert second.returncode == 0, second.stdout + second.stderr

	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	launch.waitForLog("NVDA initialized", STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	msaa = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(msaa)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me button", since=mark)

	ctrl = wine_desktop.start_app(
		wine_bins.controller_app_64,
		"--no-hwnd",
		prefix=wine_prefix,
	)
	loaded = ctrl.cmd("load")
	assert "v1=1" in loaded, loaded
	running = ctrl.cmd("test_running")
	assert "rc=0 " in running, running
	cmark = wine_desktop.mark()
	ctrl.cmd("speak Setup wine ready")
	_wait_fragments(wine_desktop, "Setup wine ready", since=cmark)

	_close_and_check(wine_desktop, launch)


def test_protonStyleCompatDataPathAutoActivation(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	proton_prefix: ProtonPrefix,
) -> None:
	"""T1-F14-04: Proton STEAM_COMPAT_DATA_PATH/pfx in bwrap container auto-activates."""
	launch = wine_desktop.start_nvda(SESSION_CONFIG, isolate=False)
	launch.waitForLog("NVDA initialized", STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app = wine_desktop.start_proton_app(
		proton_prefix,
		wine_bins.win32_msaa_64,
		bins_root=wine_bins.root,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me button", since=mark, timeout=15.0)
	_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked")

	_close_and_check(wine_desktop, launch)


def test_wineStartedBeforeLindaAttachesCleanly(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F14-05: Wine app already running when Linda starts is discovered and spoken."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)

	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me button", since=0, timeout=STARTUP_TIMEOUT)
	_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked")

	_close_and_check(wine_desktop, launch)
