"""Tier 1 happy-path E2E tests for Wine accessibility backend (Features F6–F11)."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import harness
import pytest
import test_ruff

from .build_apps import WineBins
from .wine_session import BrailleRecorder, WineApp, WineDesktop

SESSION_CONFIG = harness.HERE / "fixtures" / "sessionConfig" / "nvda.ini"
TIMED_SPEECH = {"LINDA_TRANSCRIPT_MODE": "timed", "LINDA_TRANSCRIPT_MS_PER_CHAR": "10"}
STARTUP_TIMEOUT = 60.0
STEP_TIMEOUT = 8.0
SETTLE = 0.4


def _activate_foreground(app: WineApp, timeout: float = 5.0) -> None:
	app.activate(timeout=timeout)
	deadline = time.monotonic() + timeout
	while time.monotonic() < deadline:
		if app.cmd("is_foreground", timeout=2.0) == "1":
			return
		time.sleep(0.05)
	raise AssertionError(f"App {app.command} did not reach foreground within {timeout} s")


def _step(desktop: WineDesktop, chord: str, *expected: str, timeout: float = STEP_TIMEOUT) -> int:
	mark = desktop.mark()
	desktop.press(chord)
	desktop.expect(*expected, since=mark, timeout=timeout)
	return mark


def _step_fragment(desktop: WineDesktop, chord: str, *fragments: str, timeout: float = STEP_TIMEOUT) -> int:
	mark = desktop.mark()
	desktop.press(chord)
	_wait_fragments(desktop, *fragments, since=mark, timeout=timeout)
	return mark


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


def _close_and_check(
	desktop: WineDesktop,
	launch: harness.Launch,
	*,
	ignoring: tuple[str, ...] = (),
) -> None:
	desktop.close()
	desktop.assert_clean(launch, ignoring=ignoring, log_names=("nvda.log",))


# ---------------------------------------------------------------------------
# F6: Cross-Bitness WinEvent Streaming
# ---------------------------------------------------------------------------


def test_winEventFocusAndForeground32And64(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F6-01: 32-bit and 64-bit Win32 apps emit foreground and focus WinEvents."""
	app32 = wine_desktop.start_app(
		wine_bins.win32_msaa_32,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	app64 = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app64)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)
	_step_fragment(wine_desktop, "Tab", "Enable sound", "not checked")

	mark = wine_desktop.mark()
	_activate_foreground(app32)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=mark)
	_step_fragment(wine_desktop, "Tab", "Enable sound", "not checked")

	_close_and_check(wine_desktop, launch)


def test_winEventNameValueStateChange(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F6-02: Focused controls speak STATECHANGE, VALUECHANGE, and NAMECHANGE."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	_step_fragment(wine_desktop, "Tab", "Enable sound", "not checked")
	_step_fragment(wine_desktop, "space", "checked")

	mark = wine_desktop.mark()
	app.cmd("focus trackbar")
	_wait_fragments(wine_desktop, "Volume", "50", since=mark)
	_step_fragment(wine_desktop, "Right", "51")

	mark = wine_desktop.mark()
	app.cmd("focus ia2")
	_wait_fragments(wine_desktop, "Custom IA 2 Widget", since=mark)
	mark = wine_desktop.mark()
	app.cmd("ia2-mode cjk")
	_wait_fragments(wine_desktop, "中文控件 日本語", since=mark)

	_close_and_check(wine_desktop, launch)


def test_winEventMenuStartEndAndPopupNavigation(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F6-03: F10 menu bar, popup items, submenu switch, and Escape restore focus."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	_step_fragment(wine_desktop, "F10", "File")
	_step_fragment(wine_desktop, "Down", "Open")
	_step_fragment(wine_desktop, "Down", "Exit")
	_step_fragment(wine_desktop, "Right", "Edit", "Alert")
	_step_fragment(wine_desktop, "Down", "Modal Dialog")
	wine_desktop.press("Escape")
	_step_fragment(wine_desktop, "Escape", "Push me")

	_close_and_check(wine_desktop, launch)


def test_winEventAlertAndDialogPopup(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F6-04: EVENT_SYSTEM_ALERT and modal dialog open speak cleanly once."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("alert System Alert Message")
	_wait_fragments(wine_desktop, "System Alert Message", since=mark)

	mark = wine_desktop.mark()
	app.cmd("modal")
	spoken = _wait_fragments(wine_desktop, "Win 32 Modal Settings", "Modal input", since=mark)
	assert sum("Win 32 Modal Settings" in s for s in spoken) == 1, spoken
	_step_fragment(wine_desktop, "Escape", "Push me")

	_close_and_check(wine_desktop, launch)


def test_winEventCaretMoveAndSelectionEvents(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	braille_recorder: BrailleRecorder,
) -> None:
	"""T1-F6-05: Edit caret movement and selection drive speech and braille updates."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	bmark = braille_recorder.mark()
	app.cmd("focus edit")
	_wait_fragments(wine_desktop, "Name:", "Alice", since=mark)
	braille_recorder.wait_for("Alice", since=bmark)

	_step(wine_desktop, "Home", "A")
	_step(wine_desktop, "Right", "l")
	_step_fragment(wine_desktop, "shift+Right", "l", "selected")

	_close_and_check(wine_desktop, launch)


# ---------------------------------------------------------------------------
# F7: MSAA / IAccessible & IAccessible2
# ---------------------------------------------------------------------------


def test_msaaStandardProperties32And64(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F7-01: Custom IAccessible properties are spoken in both 32-bit and 64-bit."""
	for exe in (wine_bins.win32_msaa_32, wine_bins.win32_msaa_64):
		app = wine_desktop.start_app(exe, prefix=wine_prefix, title="Win32 MSAA Test App")
		_activate_foreground(app)
		if wine_desktop.nvda is None:
			launch = wine_desktop.start_nvda(SESSION_CONFIG)
			_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)
		else:
			launch = wine_desktop.nvda

		mark = wine_desktop.mark()
		app.cmd("focus ia2")
		_wait_fragments(wine_desktop, "Custom IA 2 Widget", since=mark)
		_step_fragment(
			wine_desktop,
			"Insert+Tab",
			"Custom IA 2 Widget",
			"Hello IA 2 widget",
			"IA 2 custom accessible widget",
			"Alt plus I",
		)
		app.close()

	_close_and_check(wine_desktop, launch)


def test_msaaDefaultActionViaReviewActivate(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F7-02: NVDA+KP_Enter invokes accDoDefaultAction on Custom IA2 Widget."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus ia2")
	_wait_fragments(wine_desktop, "Custom IA 2 Widget", since=mark)
	_step_fragment(wine_desktop, "Insert+KP_Begin", "Custom IA 2 Widget")
	_step_fragment(wine_desktop, "Insert+KP_Enter", "activate")

	mark = wine_desktop.mark()
	app.cmd("focus button")
	_wait_fragments(wine_desktop, "Push me", since=mark)
	mark = wine_desktop.mark()
	app.cmd("focus ia2")
	_wait_fragments(wine_desktop, "Activated IA 2 Widget", since=mark)

	_close_and_check(wine_desktop, launch)


@pytest.mark.rigSession("x11")
def test_msaaHitTestAndObjectFromPoint(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F7-03: Mouse hit-test reports control under cursor via AccessibleObjectFromPoint."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	assert app.window_id is not None
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	# Enable sound checkbox sits at client (124..254, 12..38); offset slightly for X11 decorations.
	subprocess.run(
		["xdotool", "mousemove", "--window", app.window_id, "180", "55"],
		check=True,
	)
	_step_fragment(wine_desktop, "Insert+KP_Multiply", "Enable sound", "check box")

	_close_and_check(wine_desktop, launch)


def test_msaaHierarchyParentChildSiblings(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F7-04: Object navigation traverses parent, child, next, previous, and boundary edges."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	_step_fragment(wine_desktop, "Insert+KP_Begin", "Push me")
	_step_fragment(wine_desktop, "Insert+KP_Right", "Enable sound")
	_step_fragment(wine_desktop, "Insert+KP_Left", "Push me")
	_step_fragment(wine_desktop, "Insert+KP_Left", "No previous")
	_step_fragment(wine_desktop, "Insert+KP_Up", "Win 32 MSAA Test App")
	_step_fragment(wine_desktop, "Insert+KP_Down", "Push me")

	_close_and_check(wine_desktop, launch)


def test_ia2ServiceQueryAndRelations32And64(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F7-05: IServiceProvider -> IAccessible2 role, labelledBy, and IAccessibleText work 32/64."""
	for exe in (wine_bins.win32_msaa_32, wine_bins.win32_msaa_64):
		app = wine_desktop.start_app(exe, prefix=wine_prefix, title="Win32 MSAA Test App")
		_activate_foreground(app)
		if wine_desktop.nvda is None:
			launch = wine_desktop.start_nvda(SESSION_CONFIG)
			_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)
		else:
			launch = wine_desktop.nvda

		mark = wine_desktop.mark()
		app.cmd("focus ia2")
		_wait_fragments(wine_desktop, "Custom IA 2 Widget", since=mark)
		_step_fragment(wine_desktop, "Insert+Up", "Hello IA 2 widget")
		app.close()

	_close_and_check(wine_desktop, launch)


# ---------------------------------------------------------------------------
# F8: Win32 Control & oleacc Enrichment
# ---------------------------------------------------------------------------


def test_win32ButtonCheckBoxRadioGroup32And64(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F8-01: Button, CheckBox, GroupBox, and RadioButtons announce accurate roles/states."""
	for exe in (wine_bins.win32_msaa_32, wine_bins.win32_msaa_64):
		app = wine_desktop.start_app(exe, prefix=wine_prefix, title="Win32 MSAA Test App")
		_activate_foreground(app)
		if wine_desktop.nvda is None:
			launch = wine_desktop.start_nvda(SESSION_CONFIG)
			_wait_fragments(
				wine_desktop, "Win 32 MSAA Test App", "Push me button", since=0, timeout=STARTUP_TIMEOUT
			)
		else:
			launch = wine_desktop.nvda

		_step_fragment(wine_desktop, "Tab", "Enable sound check box not checked")
		_step_fragment(wine_desktop, "space", "checked")
		_step_fragment(wine_desktop, "Tab", "Size grouping", "Small radio button checked 1 of 3")
		_step_fragment(wine_desktop, "Down", "Medium radio button checked 2 of 3")
		_step_fragment(wine_desktop, "Down", "Large radio button checked 3 of 3")
		app.close()

	_close_and_check(wine_desktop, launch)


def test_win32ComboBoxAndListBox(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F8-02: ComboBox and ListBox announce items, selection, and expand/collapse states."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus combobox")
	_wait_fragments(wine_desktop, "combo box", "Red", since=mark)
	_step_fragment(wine_desktop, "Down", "Green")
	_step_fragment(wine_desktop, "alt+Down", "expanded")
	_step_fragment(wine_desktop, "Down", "Blue")
	wine_desktop.press("Return")

	mark = wine_desktop.mark()
	app.cmd("focus listbox")
	_wait_fragments(wine_desktop, "Apples", "1 of 3", since=mark)
	_step_fragment(wine_desktop, "Down", "Pears", "2 of 3")
	_step_fragment(wine_desktop, "Down", "Plums", "3 of 3")

	_close_and_check(wine_desktop, launch)


def test_win32TabControlAndTreeView(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F8-03: SysTabControl32 and SysTreeView32 announce tabs, levels, and expand/collapse."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus tab")
	_wait_fragments(wine_desktop, "General tab selected 1 of 2", since=mark)
	_step_fragment(wine_desktop, "Right", "Advanced tab selected 2 of 2")

	mark = wine_desktop.mark()
	app.cmd("focus treeview")
	_wait_fragments(wine_desktop, "level 2", "File A 1", since=mark)
	_step_fragment(wine_desktop, "Down", "File A 2")
	_step_fragment(wine_desktop, "Down", "Folder B", "collapsed")
	_step_fragment(wine_desktop, "Right", "expanded")
	_step_fragment(wine_desktop, "Down", "File B 1")
	_step_fragment(wine_desktop, "Left", "Folder B")

	_close_and_check(wine_desktop, launch)


def test_win32SliderSpinAndStatusBar(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F8-04: Trackbar slider, UpDown spin button, and StatusBar report values."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus trackbar")
	_wait_fragments(wine_desktop, "Volume", "slider", "50", since=mark)
	_step_fragment(wine_desktop, "Right", "51")

	mark = wine_desktop.mark()
	app.cmd("focus updown")
	_wait_fragments(wine_desktop, "10", since=mark)
	_step_fragment(wine_desktop, "Up", "11")

	_step_fragment(wine_desktop, "Insert+End", "Ready")

	_close_and_check(wine_desktop, launch)


def test_win32StaticLabelsAndListViewColumns(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F8-05: Preceding Static label associates with Edit and ListView reports columns."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus edit")
	_wait_fragments(wine_desktop, "Name:", "edit", "Alt plus N", "Alice", since=mark)

	mark = wine_desktop.mark()
	app.cmd("focus listview")
	_wait_fragments(wine_desktop, "Alpha", "1", since=mark)
	_step_fragment(wine_desktop, "Down", "Beta", "2")

	_close_and_check(wine_desktop, launch)


# ---------------------------------------------------------------------------
# F9: UI Automation (UIA) Support
# ---------------------------------------------------------------------------


def test_uiaFocusAndInvokeTogglePatterns32And64(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F9-01: UIA Invoke and Toggle patterns work cleanly in 32-bit and 64-bit apps."""
	for exe in (wine_bins.uia_controls_32, wine_bins.uia_controls_64):
		app = wine_desktop.start_app(exe, prefix=wine_prefix, title="UIA Controls Test App")
		_activate_foreground(app)
		if wine_desktop.nvda is None:
			launch = wine_desktop.start_nvda(SESSION_CONFIG)
			_wait_fragments(
				wine_desktop, "UIA Controls Test App", "Submit button", since=0, timeout=STARTUP_TIMEOUT
			)
		else:
			launch = wine_desktop.nvda

		wine_desktop.press("space")
		_step_fragment(wine_desktop, "Tab", "Accept terms check box not checked")
		_step_fragment(wine_desktop, "space", "checked")
		app.close()

	_close_and_check(wine_desktop, launch)


def test_uiaValueRangeValueAndExpandCollapse(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F9-02: UIA RangeValue, Value, and ExpandCollapse patterns report updates."""
	app = wine_desktop.start_app(
		wine_bins.uia_controls_64,
		prefix=wine_prefix,
		title="UIA Controls Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus slider")
	_wait_fragments(wine_desktop, "Volume", "slider", "50", since=mark)
	mark = wine_desktop.mark()
	app.cmd("range slider 65")
	_wait_fragments(wine_desktop, "65", since=mark)

	mark = wine_desktop.mark()
	app.cmd("focus edit")
	_wait_fragments(wine_desktop, "Username", "alice", since=mark)
	app.cmd("set-value edit bob")
	mark = wine_desktop.mark()
	app.cmd("focus btn")
	_wait_fragments(wine_desktop, "Submit", since=mark)
	mark = wine_desktop.mark()
	app.cmd("focus edit")
	_wait_fragments(wine_desktop, "Username", "bob", since=mark)

	mark = wine_desktop.mark()
	app.cmd("focus combo")
	_wait_fragments(wine_desktop, "Theme", "combo box", "collapsed", since=mark)
	mark = wine_desktop.mark()
	app.cmd("expand combo")
	_wait_fragments(wine_desktop, "expanded", since=mark)
	mark = wine_desktop.mark()
	app.cmd("collapse combo")
	_wait_fragments(wine_desktop, "collapsed", since=mark)

	_close_and_check(wine_desktop, launch)


def test_uiaSelectionAndGridTablePatterns(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F9-03: UIA Selection/SelectionItem and Grid/Table/TableItem patterns report cells."""
	app = wine_desktop.start_app(
		wine_bins.uia_controls_64,
		prefix=wine_prefix,
		title="UIA Controls Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus list_apple")
	_wait_fragments(wine_desktop, "Apple", since=mark)
	mark = wine_desktop.mark()
	app.cmd("focus list_banana")
	_wait_fragments(wine_desktop, "Banana", since=mark)
	mark = wine_desktop.mark()
	app.cmd("select list_banana")
	_wait_fragments(wine_desktop, "selected", since=mark)

	mark = wine_desktop.mark()
	app.cmd("focus cell_0_0")
	spoken_c0 = _wait_fragments(wine_desktop, "CPU", since=mark)
	assert any("Metric" in s for s in spoken_c0), spoken_c0
	mark = wine_desktop.mark()
	app.cmd("focus cell_0_1")
	spoken_c1 = _wait_fragments(wine_desktop, "95", since=mark)
	assert any("Score" in s for s in spoken_c1), spoken_c1

	_close_and_check(wine_desktop, launch)


def test_uiaNotificationAndPropertyEvents(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F9-04: UIA NotificationEvent and PropertyChanged events are spoken."""
	app = wine_desktop.start_app(
		wine_bins.uia_controls_64,
		prefix=wine_prefix,
		title="UIA Controls Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("notify polite Disk check complete")
	deadline = time.monotonic() + STEP_TIMEOUT
	while True:
		spoken_notify = wine_desktop.spoken_since(mark)
		if any("Disk check complete" in s or "Status" in s for s in spoken_notify):
			break
		assert time.monotonic() < deadline, (
			f"Timed out waiting for UIA notification/live region; spoken={spoken_notify!r}"
		)
		time.sleep(0.05)

	mark = wine_desktop.mark()
	app.cmd("focus chk")
	_wait_fragments(wine_desktop, "Accept terms", "not checked", since=mark)
	mark = wine_desktop.mark()
	app.cmd("toggle chk")
	_wait_fragments(wine_desktop, "checked", since=mark)

	mark = wine_desktop.mark()
	app.cmd("focus combo")
	_wait_fragments(wine_desktop, "Theme", "combo box", "Light", since=mark)
	mark = wine_desktop.mark()
	app.cmd("set-value combo Dark")
	_wait_fragments(wine_desktop, "Dark", since=mark)

	_close_and_check(wine_desktop, launch)


def test_uiaControlViewTreeWalkerNavigation(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F9-05: Object navigation walks UIA ControlView hierarchy cleanly."""
	app = wine_desktop.start_app(
		wine_bins.uia_controls_64,
		prefix=wine_prefix,
		title="UIA Controls Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit", since=0, timeout=STARTUP_TIMEOUT)

	_step_fragment(wine_desktop, "Insert+KP_Begin", "Submit")
	_step_fragment(wine_desktop, "Insert+KP_Right", "Accept terms")
	_step_fragment(wine_desktop, "Insert+KP_Right", "Username")
	_step_fragment(wine_desktop, "Insert+KP_Up", "UIA Controls")
	_step_fragment(wine_desktop, "Insert+KP_Down", "Submit")

	_close_and_check(wine_desktop, launch)


# ---------------------------------------------------------------------------
# F10: Text Navigation & Editing
# ---------------------------------------------------------------------------


def test_editControlCaretCharWordLineHomeEnd(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F10-01: Win32 Edit char/word/line/Home/End navigation works in 32-bit and 64-bit."""
	for exe in (wine_bins.win32_msaa_32, wine_bins.win32_msaa_64):
		app = wine_desktop.start_app(exe, prefix=wine_prefix, title="Win32 MSAA Test App")
		_activate_foreground(app)
		if wine_desktop.nvda is None:
			launch = wine_desktop.start_nvda(SESSION_CONFIG)
			_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)
		else:
			launch = wine_desktop.nvda

		mark = wine_desktop.mark()
		app.cmd("focus multiline")
		_wait_fragments(wine_desktop, "edit", "Line one", since=mark)
		_step(wine_desktop, "control+Home", "Line one")
		_step(wine_desktop, "Right", "i")
		_step(wine_desktop, "control+Right", "one")
		_step(wine_desktop, "Down", "Line two")
		_step(wine_desktop, "Home", "L")
		app.close()

	_close_and_check(wine_desktop, launch)


def test_editTypingEchoAndBackspaceDelete(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F10-02: Typing echo, BackSpace spelling, and Delete work in Win32 Edit."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus edit")
	_wait_fragments(wine_desktop, "Name:", "Alice", since=mark)
	wine_desktop.press("Home", "shift+End", "BackSpace")

	mark = wine_desktop.mark()
	wine_desktop.type_text("Bob ")
	wine_desktop.expect("B", "o", "b", "space", since=mark)

	_step(wine_desktop, "BackSpace", "space")
	_step(wine_desktop, "Home", "B")
	_step(wine_desktop, "Delete", "o")

	_close_and_check(wine_desktop, launch)


def test_richEditTextAndFormattingReporting(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F10-03: RichEdit reads text and NVDA+f announces bold and italic formatting."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus richedit")
	_wait_fragments(wine_desktop, "Bold Normal Italic", since=mark)
	wine_desktop.press("control+Home")
	_step_fragment(wine_desktop, "Insert+f", "bold")
	_step(wine_desktop, "control+Right", "Normal")
	_step(wine_desktop, "control+Right", "Italic")
	_step_fragment(wine_desktop, "Insert+f", "italic")

	_close_and_check(wine_desktop, launch)


def test_textSelectionAndReportCurrentSelection(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	braille_recorder: BrailleRecorder,
) -> None:
	"""T1-F10-04: Shift selection and NVDA+shift+Up speak, braille, and spell selection."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus edit")
	_wait_fragments(wine_desktop, "Name:", "Alice", since=mark)
	wine_desktop.press("Home")
	_step_fragment(wine_desktop, "shift+Right", "A", "selected")
	_step_fragment(wine_desktop, "control+shift+Right", "lice", "selected")

	bmark = braille_recorder.mark()
	_step_fragment(wine_desktop, "Insert+shift+Up", "Alice")
	braille_recorder.wait_for("Alice", since=bmark)

	mark = wine_desktop.mark()
	wine_desktop.press("Insert+shift+Up", "Insert+shift+Up", gap=0.08)
	_wait_fragments(wine_desktop, "A", "l", "i", "c", "e", since=mark)

	_close_and_check(wine_desktop, launch)


def test_uiaTextPatternNavigation(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F10-05: UIA TextPattern editor navigates characters, words, and line."""
	app = wine_desktop.start_app(
		wine_bins.uia_controls_64,
		prefix=wine_prefix,
		title="UIA Controls Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit", since=0, timeout=STARTUP_TIMEOUT)

	mark = wine_desktop.mark()
	app.cmd("focus edit")
	_wait_fragments(wine_desktop, "Username", "alice", since=mark)
	app.cmd("set-value edit Hello brave world")
	_step_fragment(wine_desktop, "shift+KP_Home", "Hello brave world")
	_step_fragment(wine_desktop, "KP_Down", "H")
	_step_fragment(wine_desktop, "KP_Next", "e")
	for _ in range(4):
		wine_desktop.press("KP_Next", gap=0.05)
	_step_fragment(wine_desktop, "KP_Right", "brave")
	_step_fragment(wine_desktop, "Insert+Up", "Hello brave world")

	_close_and_check(wine_desktop, launch)


# ---------------------------------------------------------------------------
# F11: NVDAObjects.Wine, Arbitrator & AppModules
# ---------------------------------------------------------------------------


def test_wineFocusSuppressesEmptyAtSpiFrame(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F11-01: Bridged Wine window suppresses duplicate empty AT-SPI frame speech."""
	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	spoken = _wait_fragments(
		wine_desktop, "Win 32 MSAA Test App", "Push me button", since=0, timeout=STARTUP_TIMEOUT
	)
	assert sum("Win 32 MSAA Test App" in s for s in spoken) == 1, spoken
	assert not any("unknown" in s.lower() or "frame" in s.lower() for s in spoken), spoken

	_close_and_check(wine_desktop, launch)


def test_appModuleReportsExeNameAndArch32And64(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F11-02: NVDA+control+F1 reports Windows .exe name, never wine-preloader."""
	app32 = wine_desktop.start_app(
		wine_bins.win32_msaa_32,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	app64 = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app32)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	mark32 = _step_fragment(wine_desktop, "Insert+control+F1", "win 32 msaa  32 dot exe is currently running")
	spoken32 = wine_desktop.spoken_since(mark32)
	assert not any("preloader" in s.lower() or "wineserver" in s.lower() for s in spoken32), spoken32

	mark = wine_desktop.mark()
	_activate_foreground(app64)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=mark)
	mark64 = _step_fragment(wine_desktop, "Insert+control+F1", "win 32 msaa  64 dot exe is currently running")
	spoken64 = wine_desktop.spoken_since(mark64)
	assert not any("preloader" in s.lower() or "wineserver" in s.lower() for s in spoken64), spoken64

	_close_and_check(wine_desktop, launch)


def test_customAppModuleLoadsForWineExe(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
	tmp_path: Path,
) -> None:
	"""T1-F11-03: Custom AppModule matching Windows .exe name loads and executes scripts."""
	app_mods = tmp_path / "custom_app_modules"
	app_mods.mkdir()
	(app_mods / "win32_msaa_64.py").write_text(
		"""\
import appModuleHandler
import ui


class AppModule(appModuleHandler.AppModule):
\tdef script_announceCustom(self, gesture):
\t\tui.message("Custom Wine AppModule active")

\t__gestures = {"kb:NVDA+shift+k": "announceCustom"}
""",
		encoding="utf-8",
	)

	app = wine_desktop.start_app(
		wine_bins.win32_msaa_64,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	_activate_foreground(app)
	launch = wine_desktop.start_nvda(SESSION_CONFIG, app_modules_dir=app_mods)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=0, timeout=STARTUP_TIMEOUT)

	_step_fragment(
		wine_desktop,
		"Insert+control+F1",
		"win 32 msaa  64 module is loaded",
		"win 32 msaa  64 dot exe is currently running",
	)
	_step(wine_desktop, "Insert+shift+k", "Custom Wine App Module active")

	_close_and_check(wine_desktop, launch)


@pytest.mark.rigSession("x11")
def test_altTabBetweenTwoWineWindowsUpdatesFocus(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F11-04 (X11): Alt+Tab between two Wine windows updates arbitrator focus and title."""
	app_msaa = wine_desktop.start_app(
		wine_bins.win32_msaa_32,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	app_uia = wine_desktop.start_app(
		wine_bins.uia_controls_64,
		prefix=wine_prefix,
		title="UIA Controls Test App",
	)
	_activate_foreground(app_uia)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit", since=0, timeout=STARTUP_TIMEOUT)

	_step(wine_desktop, "Insert+t", "UIA Controls Test App")
	_step_fragment(wine_desktop, "alt+Tab", "Win 32 MSAA Test App", "Push me")
	_step(wine_desktop, "Insert+t", "Win 32 MSAA Test App")
	assert app_msaa.cmd("is_foreground") == "1"

	_step_fragment(wine_desktop, "alt+Tab", "UIA Controls Test App", "Submit")
	_step(wine_desktop, "Insert+t", "UIA Controls Test App")
	assert app_uia.cmd("is_foreground") == "1"

	_close_and_check(wine_desktop, launch)


@pytest.mark.rigSession("sway")
def test_compositorWindowSwitchBetweenTwoWineWindowsUpdatesFocus(
	wine_desktop: WineDesktop,
	wine_bins: WineBins,
	wine_prefix: Path,
) -> None:
	"""T1-F11-04 (Sway): Compositor window switching between two Wine windows updates focus and title."""
	app_msaa = wine_desktop.start_app(
		wine_bins.win32_msaa_32,
		prefix=wine_prefix,
		title="Win32 MSAA Test App",
	)
	app_uia = wine_desktop.start_app(
		wine_bins.uia_controls_64,
		prefix=wine_prefix,
		title="UIA Controls Test App",
	)
	_activate_foreground(app_uia)
	launch = wine_desktop.start_nvda(SESSION_CONFIG)
	_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit", since=0, timeout=STARTUP_TIMEOUT)

	_step(wine_desktop, "Insert+t", "UIA Controls Test App")
	last_title_at = time.monotonic()
	mark = wine_desktop.mark()
	_activate_foreground(app_msaa)
	_wait_fragments(wine_desktop, "Win 32 MSAA Test App", "Push me", since=mark)
	# Avoid NVDA's 500 ms multiPressTimeout treating consecutive Insert+t presses as a spell-title double-press.
	if (rem := 0.6 - (time.monotonic() - last_title_at)) > 0:
		time.sleep(rem)
	_step(wine_desktop, "Insert+t", "Win 32 MSAA Test App")
	last_title_at = time.monotonic()
	assert app_msaa.cmd("is_foreground") == "1"

	mark = wine_desktop.mark()
	_activate_foreground(app_uia)
	_wait_fragments(wine_desktop, "UIA Controls Test App", "Submit", since=mark)
	if (rem := 0.6 - (time.monotonic() - last_title_at)) > 0:
		time.sleep(rem)
	_step(wine_desktop, "Insert+t", "UIA Controls Test App")
	assert app_uia.cmd("is_foreground") == "1"

	_close_and_check(wine_desktop, launch)


def test_checkUpstreamEditsAndRuffClean() -> None:
	"""T1-F11-05: tools/check-upstream-edits and ruff lint/format checks pass cleanly."""
	upstream_check = subprocess.run(
		[sys.executable, str(harness.ROOT / "tools" / "check-upstream-edits")],
		cwd=harness.ROOT,
		capture_output=True,
		text=True,
		check=False,
	)
	assert upstream_check.returncode == 0, upstream_check.stdout + upstream_check.stderr

	test_ruff.test_ourPythonPassesRuff()
	test_ruff.test_upstreamEditsAddNoRuffFindings()
	test_ruff.test_upstreamEditsKeepFormatting()
