"""Switching between focus mode and browse mode in Electron and Firefox:

- ARIA role="application" regions (as VS Code / Electron workbenches use) stay out of browse mode by
  default, and NVDA+Space forces a browse-mode buffer rooted at the application (keeping browse mode
  even when focus is on an interactive input) and toggles back to focus mode.
- Web role="dialog" inside an unbuffered role="application" stays out of browse mode until NVDA+Space,
  while a web role="dialog" on a normal page gets browse mode regardless of prior focus.
- Focus on descendants not individually rendered into VBuf (unselected/nested tree items, unselected
  listbox options, focusable children inside aria-label tabs/headings) stays inside the document's
  buffer so NVDA+Space still toggles between focus and browse mode.

Run under the rig:
	LINDA_RIG_WM=marco nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_modeSwitch.py
"""

import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import chromiumSession
import harness
import pytest
import webSession
from desktopSession import DesktopSession
from test_browseUsable import (
	EXIT_BOUND,
	SETTLE,
	STARTUP_BOUND,
	STEP_BOUND,
	TIMED_SPEECH,
	step,
	stopReading,
	typeEchoed,
)

FIXTURE = "modeSwitch.html"
TITLE = "Mode Switch Fixture"


@dataclass
class Session:
	desktop: DesktopSession
	nvda: harness.Launch
	browser: webSession.FirefoxProcess
	directory: Path


def _toggleBothWays(session: Session, firstMode: str, secondMode: str) -> None:
	step(session, "Insert+space", firstMode)
	time.sleep(SETTLE)
	step(session, "Insert+space", secondMode)
	time.sleep(SETTLE)


def _focusTarget(session: Session, shortcut: str, expected: str) -> None:
	step(session, shortcut, expected, timeout=STEP_BOUND * 2)
	time.sleep(SETTLE)


def _startElectronOnFixture(desktop: DesktopSession, directory: Path) -> webSession.FirefoxProcess:
	appDir = directory / "electronApp"
	appDir.mkdir()
	(appDir / "package.json").write_text('{"name":"mode-switch-fixture","main":"main.js"}')
	htmlPath = harness.HERE / "fixtures" / "web" / FIXTURE
	(appDir / "main.js").write_text(
		'const { app, BrowserWindow } = require("electron");\n'
		"app.whenReady().then(() => {\n"
		"  const win = new BrowserWindow({ width: 800, height: 600 });\n"
		f"  win.loadFile({str(htmlPath)!r});\n"
		"});\n",
	)
	profile = directory / "profile"
	profile.mkdir()
	return chromiumSession._start(
		desktop,
		[
			"electron",
			f"--user-data-dir={profile}",
			*chromiumSession.ELECTRON_SWITCHES,
			*chromiumSession._platformSwitches(),
			str(appDir),
		],
		window=TITLE,
		logName="electron.log",
	)


@pytest.fixture(scope="class")
def electronSession(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Session]:
	webSession.requireBrowseLibraries()
	directory = tmp_path_factory.mktemp("electronModeSwitch")
	with DesktopSession(directory / "desktop") as desktop:
		chromiumSession.clearAccessibilityStatus()
		nvda = desktop.startNVDA(webSession.BROWSE_CONFIG, env=TIMED_SPEECH)
		nvda.waitForLog("NVDA initialized", STARTUP_BOUND)
		program = _startElectronOnFixture(desktop, directory)
		desktop.expect("heading level 1 Top Heading", since=0, timeout=STARTUP_BOUND)
		session = Session(desktop, nvda, program, directory)
		stopReading(session)
		yield session


@pytest.fixture(scope="class")
def firefoxSession(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Session]:
	webSession.requireBrowseLibraries()
	directory = tmp_path_factory.mktemp("firefoxModeSwitch")
	with DesktopSession(directory / "desktop") as desktop:
		nvda = desktop.startNVDA(webSession.BROWSE_CONFIG, env=TIMED_SPEECH)
		nvda.waitForLog("NVDA initialized", STARTUP_BOUND)
		browser = webSession.startFirefox(desktop, FIXTURE)
		desktop.expect("heading level 1 Top Heading", since=0, timeout=STARTUP_BOUND)
		session = Session(desktop, nvda, browser, directory)
		stopReading(session)
		yield session


def test_containsUsesLocalAncestorsWithoutDBusCalls(tmp_path: Path):
	"""AtSpiBuffer.__contains__ resolves loading buffers, unrendered descendants, application/dialog/
	combo-box boundaries, and nested buffer roots using only local caches without touching AT-SPI."""
	done = harness.runChild(
		tmp_path,
		r"""
import NVDAHelper  # noqa: F401
import languageHandler

languageHandler.setLanguage("en")
import api
import treeInterceptorHandler
from controlTypes import Role
from linuxPlatform.atspi.client import Node
from virtualBuffers.atspi import AtSpiBuffer


class StrictAtSpiLike:
	# Any dynamic property lookup simulating a D-Bus call must fail the test.
	@property
	def role(self):
		raise AssertionError("D-Bus role lookup inside __contains__")

	@property
	def parent(self):
		raise AssertionError("D-Bus parent lookup inside __contains__")

	@property
	def atspiRole(self):
		raise AssertionError("D-Bus atspiRole lookup inside __contains__")

	def __init__(self, path: str, cachedRole: Role, container=None, bus: str = ":1.42"):
		self.node = Node(bus, path, None)
		self._cachedRole = cachedRole
		if container is not None:
			self.container = container


def makeLoadingBuffer(root):
	buf = object.__new__(AtSpiBuffer)
	buf.rootNVDAObject = root
	buf.busName = root.node.busName
	buf.docPath = root.node.path
	buf.VBufHandle = None
	buf._gone = False
	return buf


doc = StrictAtSpiLike("/org/a11y/atspi/accessible/1", Role.DOCUMENT)
tree = StrictAtSpiLike("/org/a11y/atspi/accessible/2", Role.TREEVIEW, container=doc)
treeItem = StrictAtSpiLike("/org/a11y/atspi/accessible/3", Role.TREEVIEWITEM, container=tree)
app = StrictAtSpiLike("/org/a11y/atspi/accessible/4", Role.APPLICATION, container=doc)
appInput = StrictAtSpiLike("/org/a11y/atspi/accessible/5", Role.EDITABLETEXT, container=app)
appDlg = StrictAtSpiLike("/org/a11y/atspi/accessible/6", Role.DIALOG, container=app)
appDlgBtn = StrictAtSpiLike("/org/a11y/atspi/accessible/7", Role.BUTTON, container=appDlg)
iframe = StrictAtSpiLike("/org/a11y/atspi/accessible/8", Role.DOCUMENT, container=app)
iframeBtn = StrictAtSpiLike("/org/a11y/atspi/accessible/9", Role.BUTTON, container=iframe)
combo = StrictAtSpiLike("/org/a11y/atspi/accessible/10", Role.COMBOBOX, container=doc)
comboPopup = StrictAtSpiLike("/org/a11y/atspi/accessible/11", Role.POPUPMENU, container=combo)
comboItem = StrictAtSpiLike("/org/a11y/atspi/accessible/12", Role.MENUITEM, container=comboPopup)
comboEdit = StrictAtSpiLike("/org/a11y/atspi/accessible/13", Role.EDITABLETEXT, container=combo)
otherBus = StrictAtSpiLike("/org/a11y/atspi/accessible/14", Role.BUTTON, bus=":1.99")

docBuf = makeLoadingBuffer(doc)
appBuf = makeLoadingBuffer(app)
iframeBuf = makeLoadingBuffer(iframe)
appDlgBuf = makeLoadingBuffer(appDlg)

oldRunning = set(treeInterceptorHandler.runningTable)
try:
	treeInterceptorHandler.runningTable.clear()
	treeInterceptorHandler.runningTable.update({docBuf, appBuf, iframeBuf, appDlgBuf})
	result = {
		"docHasTreeItem": treeItem in docBuf,
		"docExcludesApp": app in docBuf,
		"docExcludesAppInput": appInput in docBuf,
		"docExcludesAppDlg": appDlg in docBuf,
		"docExcludesComboItem": comboItem in docBuf,
		"docIncludesComboEdit": comboEdit in docBuf,
		"docExcludesOtherBus": otherBus in docBuf,
		"appHasSelf": app in appBuf,
		"appHasInput": appInput in appBuf,
		"appExcludesDlg": appDlg in appBuf,
		"appExcludesDlgBtn": appDlgBtn in appBuf,
		"appExcludesIframeBtnWhenIframeBufAlive": iframeBtn in appBuf,
		"iframeHasBtn": iframeBtn in iframeBuf,
		"appDlgHasBtn": appDlgBtn in appDlgBuf,
	}
	# Without a separate iframeBuf, appBuf encompasses iframe descendants.
	treeInterceptorHandler.runningTable.remove(iframeBuf)
	result["appHasIframeBtnWithoutIframeBuf"] = iframeBtn in appBuf
finally:
	treeInterceptorHandler.runningTable.clear()
	treeInterceptorHandler.runningTable.update(oldRunning)
""",
		timeout=30,
	)
	assert done.error is None, f"{done.error}\n{done.stderr[-4000:]}"
	assert done.value == {
		"docHasTreeItem": True,
		"docExcludesApp": False,
		"docExcludesAppInput": False,
		"docExcludesAppDlg": False,
		"docExcludesComboItem": False,
		"docIncludesComboEdit": True,
		"docExcludesOtherBus": False,
		"appHasSelf": True,
		"appHasInput": True,
		"appExcludesDlg": False,
		"appExcludesDlgBtn": False,
		"appExcludesIframeBtnWhenIframeBufAlive": False,
		"iframeHasBtn": True,
		"appDlgHasBtn": True,
		"appHasIframeBtnWithoutIframeBuf": True,
	}


class _ModeSwitchSuite:
	"""Shared end-to-end mode-switching assertions run against both Electron and Firefox."""

	def test_iframeAndForcedBrowseModeInApplicationInput(self, session: Session):
		# An iframe inside role="application" gets its own buffer before the application has one.
		_focusTarget(session, "ctrl+shift+F1", "Send button")
		_toggleBothWays(session, "Focus mode", "Browse mode")

		# Focusing an input inside an unbuffered role="application" stays out of browse mode by default.
		mark = session.desktop.mark()
		session.desktop.press("ctrl+shift+F2")
		session.desktop.expect("Editor edit…", since=mark, timeout=STEP_BOUND * 2)
		time.sleep(SETTLE)
		assert not any("browse mode" in t.lower() for t in session.desktop.spokenSince(mark)), (
			session.desktop.spokenSince(mark)
		)

		# NVDA+Space forces a browse-mode buffer rooted at role="application" and stays in browse mode
		# even though focus is on an editable input.
		mark = session.desktop.mark()
		session.desktop.press("Insert+space")
		session.desktop.expect("Browse mode", since=mark, timeout=STEP_BOUND * 2)
		time.sleep(SETTLE * 2)
		spokenAfterForce = session.desktop.spokenSince(mark)
		assert not any("focus mode" in t.lower() for t in spokenAfterForce), spokenAfterForce
		stopReading(session)
		mark = session.desktop.mark()
		session.desktop.press("ctrl+Home")
		deadline = time.monotonic() + STEP_BOUND
		while not any("heading level 2 Workbench Heading" in t for t in session.desktop.spokenSince(mark)):
			assert time.monotonic() < deadline, session.desktop.spokenSince(mark)
			time.sleep(0.05)
		step(session, "Down", "Workbench text")
		step(session, "Up", "heading level 2 Workbench Heading")

		# Quick-nav to the edit field, enter focus mode via Return, type, exit via Escape, then toggle
		# with NVDA+Space both ways.
		step(session, "e", "Editor edit…")
		step(session, "Return", "Focus mode")
		time.sleep(SETTLE)
		typeEchoed(session, "hi")
		step(session, "Escape", "Browse mode")
		_toggleBothWays(session, "Focus mode", "Browse mode")

		# Returning to the iframe while both the application and iframe buffers are alive still toggles.
		mark = session.desktop.mark()
		session.desktop.press("ctrl+shift+F1")
		deadline = time.monotonic() + STEP_BOUND * 2
		while not any("Send" in t for t in session.desktop.spokenSince(mark)):
			assert time.monotonic() < deadline, session.desktop.spokenSince(mark)
			time.sleep(0.05)
		time.sleep(SETTLE)
		_toggleBothWays(session, "Focus mode", "Browse mode")

	def test_dialogInsideUnbufferedApplication(self, session: Session):
		# A dialog inside an unbuffered role="application" does not auto-create browse mode.
		mark = session.desktop.mark()
		session.desktop.press("ctrl+shift+F4")
		session.desktop.expect("App Dialog OK button", since=mark, timeout=STEP_BOUND * 2)
		time.sleep(SETTLE)
		assert not any("browse mode" in t.lower() for t in session.desktop.spokenSince(mark)), (
			session.desktop.spokenSince(mark)
		)

		# NVDA+Space creates a buffer rooted at the dialog and toggles cleanly.
		step(session, "Insert+space", "Browse mode", timeout=STEP_BOUND * 2)
		time.sleep(SETTLE * 2)
		stopReading(session)
		step(session, "ctrl+Home", "App dialog text")
		_toggleBothWays(session, "Focus mode", "Browse mode")

	def test_unrenderedControlsAndPageDialogToggleMode(self, session: Session):
		# Unselected treeitem (focus mode auto-enabled) -> toggles to browse and back.
		_focusTarget(session, "ctrl+shift+F5", "Focus mode")
		_toggleBothWays(session, "Browse mode", "Focus mode")

		# Nested treeitem inside role="group" (Chromium exposes group as panel).
		_focusTarget(session, "ctrl+shift+F6", "level 2 Nested…")
		_toggleBothWays(session, "Browse mode", "Focus mode")

		# Unselected listbox option.
		_focusTarget(session, "ctrl+shift+F7", "Random…")
		_toggleBothWays(session, "Browse mode", "Focus mode")

		# Focusable button inside a tab with aria-label (unrendered child of name_is_content).
		_focusTarget(session, "ctrl+shift+F8", "Close tab button")
		_toggleBothWays(session, "Browse mode", "Focus mode")

		# Focusable link inside a heading with aria-label.
		_focusTarget(session, "ctrl+shift+F9", "Inner link link")
		_toggleBothWays(session, "Browse mode", "Focus mode")

		# Dialog on the main page entered directly from an unrendered control still gets browse mode.
		_focusTarget(session, "ctrl+shift+F10", "Browse mode")
		stopReading(session)
		step(session, "ctrl+Home", "Page dialog text")
		_toggleBothWays(session, "Focus mode", "Browse mode")

	def test_exitIsClean(self, session: Session):
		step(session, "Insert+q", "Exit Linda…")
		session.desktop.press("Return")
		nvda = session.nvda
		nvda.waitForExit(EXIT_BOUND)
		assert nvda.process.returncode == 0, nvda.describe()
		nvda.assertClean(logNames=("nvda.log",))


class TestElectronModeSwitch(_ModeSwitchSuite):
	@pytest.fixture
	def session(self, electronSession: Session) -> Session:
		return electronSession


class TestFirefoxModeSwitch(_ModeSwitchSuite):
	@pytest.fixture
	def session(self, firefoxSession: Session) -> Session:
		return firefoxSession
