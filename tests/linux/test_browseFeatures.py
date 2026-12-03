"""What NVDA does on web pages beyond reading them: live regions and alerts spoken as they change,
tables read cell by cell, the elements list, and the language a page marks.

LINDA_RIG_WM=marco nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_browseFeatures.py

Each page gets its own NVDA and Firefox, NVDA first, as on a desktop where the screen reader is
already running. Within a page the tests are steps in order, each starting where the one before
left the page.
"""

import os
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import desktopSession
import harness
import pytest
import webSession
from desktopSession import DesktopSession

#: Seconds from starting NVDA to its being ready.
STARTUP_BOUND = 60.0
#: Seconds a step's speech has to come.
STEP_BOUND = 5.0
#: Seconds to wait after a step for anything more it starts.
SETTLE = 0.5
#: Seconds the page's own reading on load has to start.
LOAD_BOUND = 10.0
#: marco's keys for moving between workspaces are Control+Alt+arrows, which NVDA moves between table
#: cells with: a desktop where NVDA reads tables has them off, set where GSettings' keyfile backend
#: reads them.
WORKSPACE_KEYS_OFF = "[org/mate/marco/global-keybindings]\n" + "".join(
	f"switch-to-workspace-{direction}='disabled'\n" for direction in ("left", "right", "up", "down")
)


@dataclass
class Session:
	desktop: DesktopSession
	nvda: harness.Launch
	firefox: webSession.FirefoxProcess
	#: Whether marco leaves Control+Alt+arrows alone.
	workspaceKeysOff: bool = False


def _startWindowManagerWithoutWorkspaceKeys(desktop: DesktopSession) -> None:
	config = desktop.directory / "config"
	keyfile = config / "glib-2.0" / "settings" / "keyfile"
	keyfile.parent.mkdir(parents=True)
	keyfile.write_text(WORKSPACE_KEYS_OFF)
	with open(desktop.directory / "wm.log", "w") as log:
		# The session's close stops the window manager it holds.
		desktop._windowManager = subprocess.Popen(
			["marco", "--no-force-fullscreen"],
			stdout=log,
			stderr=subprocess.STDOUT,
			env=dict(os.environ, GSETTINGS_BACKEND="keyfile", XDG_CONFIG_HOME=str(config)),
		)
	deadline = time.monotonic() + desktopSession.WINDOW_MANAGER_TIMEOUT
	while not desktopSession.windowManagerIsRunning():
		assert desktop._windowManager.poll() is None, (desktop.directory / "wm.log").read_text()
		assert time.monotonic() < deadline, "marco did not set up its desktops"
		time.sleep(0.05)


def _openPage(
	tmp_path_factory: pytest.TempPathFactory,
	page: str,
	firstLine: str,
	*,
	workspaceKeysOff: bool = False,
	config: Path = webSession.BROWSE_CONFIG,
	env: dict[str, str] | None = None,
) -> Iterator[Session]:
	webSession.requireBrowseLibraries()
	directory = tmp_path_factory.mktemp(Path(page).stem)
	ownWindowManager = workspaceKeysOff and not desktopSession.windowManagerIsRunning()
	with DesktopSession(directory / "desktop", windowManager=not ownWindowManager) as desktop:
		if ownWindowManager:
			_startWindowManagerWithoutWorkspaceKeys(desktop)
		nvda = desktop.startNVDA(config, env=env)
		nvda.waitForLog("NVDA initialized", STARTUP_BOUND)
		mark = desktop.mark()
		firefox = webSession.startFirefox(desktop, page)
		desktop.expect(firstLine, since=mark, timeout=LOAD_BOUND)
		# Say all on load is cut short, so that what a step says is not queued behind it.
		desktop.press("Control_L")
		time.sleep(SETTLE)
		yield Session(desktop, nvda, firefox, ownWindowManager)


def step(session: Session, chord: str, *expected: str, timeout: float = STEP_BOUND) -> int:
	"""Press chord and wait for expected, in order; return the mark taken before the key."""
	desktop = session.desktop
	mark = desktop.mark()
	desktop.press(chord)
	desktop.expect(*expected, since=mark, timeout=timeout)
	time.sleep(SETTLE)
	return mark


def stepSaying(session: Session, chord: str, fragment: str, timeout: float = STEP_BOUND) -> int:
	"""Press chord and wait for something said that holds fragment; return the mark taken before the
	key. For keys whose speech starts with where the caret came from: "out of table"."""
	desktop = session.desktop
	mark = desktop.mark()
	desktop.press(chord)
	deadline = time.monotonic() + timeout
	while not any(fragment in text for text in desktop.spokenSince(mark)):
		assert time.monotonic() < deadline, (
			f"NVDA did not say {fragment!r} within {timeout} s; it spoke {desktop.spokenSince(mark)}"
		)
		time.sleep(0.05)
	time.sleep(SETTLE)
	return mark


def press(session: Session, button: str, *expected: str, timeout: float = STEP_BOUND) -> int:
	"""Move to the button named button by b, press it with Enter, and wait for expected."""
	desktop = session.desktop
	step(session, "Control_L+Home", "…")
	for _ in range(12):
		mark = desktop.mark()
		desktop.press("b")
		desktop.expect("…", since=mark)
		time.sleep(0.2)
		if any(text.startswith(f"{button} button") for text in desktop.spokenSince(mark)):
			break
	else:
		raise AssertionError(f"b never reached the button {button}")
	return step(session, "Return", *expected, timeout=timeout)


@pytest.fixture(scope="class")
def live(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Session]:
	yield from _openPage(tmp_path_factory, "featureLive.html", "heading level 1 Live regions")


class TestLiveRegions:
	def test_politeAddition(self, live: Session):
		press(live, "Add polite", "Polite message 1")
		mark = press(live, "Add polite", "Polite message 2")
		assert "Polite message 1" not in live.desktop.spokenSince(mark)

	def test_assertiveAddition(self, live: Session):
		press(live, "Add assertive", "Assertive message 1")

	def test_atomicRegionIsReadWhole(self, live: Session):
		"""Only the number changes, and the whole status is read."""
		press(live, "Count", "Results: 4 found")

	def test_alertIsSpokenWithItsRole(self, live: Session):
		press(live, "Show alert", "alert Name is required")

	def test_textPutIntoAnAlert(self, live: Session):
		"""An alert that was on the page empty from the start is spoken when text is put into it."""
		press(live, "Set error", "alert Password is too short")

	def test_alertUnhidden(self, live: Session):
		"""An alert that was on the page hidden from the start is spoken with its text as it is shown:
		Firefox gives it the role notification, with xml-roles alert, and says only that it is showing."""
		press(live, "Unhide alert", "alert Email is not valid")

	def test_textUnhiddenInAnAlert(self, live: Session):
		"""Text shown inside an alert is spoken, an alert being an assertive live region, though Firefox
		gives the text no container-live attribute."""
		press(live, "Unhide alert text", "alert Occupation is required")

	def test_outputElement(self, live: Session):
		press(live, "Set output", "5")

	def test_textChangeWhereOnlyTextIsRelevant(self, live: Session):
		press(live, "Change text", "New words")

	def test_nothingWhileBusy(self, live: Session):
		"""What is added while the region is busy is not read; what is added as it stops being busy
		is."""
		mark = press(live, "Busy update", "Done part 1")
		spoken = live.desktop.spokenSince(mark)
		assert "Busy part 1" not in spoken, spoken

	def test_logKeepsUpAndStopsWithControl(self, live: Session):
		"""A log that gets a line every half second is read line by line; Control silences the line
		being read, and the next line is read all the same."""
		desktop = live.desktop
		mark = press(live, "Start log", "Log line 1", "Log line 2", "Log line 3")
		desktop.press("Control_L")
		stopped = len(desktop.spokenSince(mark))
		desktop.expect("Log line …", since=mark + stopped, timeout=2.0)
		press(live, "Stop log")
		time.sleep(1.0)
		last = desktop.mark()
		time.sleep(1.5)
		assert not any(text.startswith("Log line") for text in desktop.spokenSince(last))

	def test_logWhileTypingInAField(self, live: Session):
		"""In focus mode in a field, as in a chat, the log's new lines are read and typing still
		echoes."""
		desktop = live.desktop
		press(live, "Start log", "Log line …")
		stepSaying(live, "e", "Message edit")
		step(live, "Return", "Focus mode")
		mark = desktop.mark()
		desktop.typeText("hi")
		desktop.expect("h", "i", since=mark)
		desktop.expect("Log line …", since=mark, timeout=2.0)
		step(live, "Escape", "Browse mode")
		press(live, "Stop log")

	def test_nothingWhileAnotherWindowIsInFront(self, live: Session):
		desktop = live.desktop
		press(live, "Start log", "Log line …")
		step(live, "Insert+n", "…")
		time.sleep(1.0)
		mark = desktop.mark()
		time.sleep(2.0)
		spoken = desktop.spokenSince(mark)
		desktop.press("Escape")
		time.sleep(1.0)
		press(live, "Stop log")
		assert not any(text.startswith("Log line") for text in spoken), spoken

	def test_nothingFromABackgroundTab(self, live: Session):
		desktop = live.desktop
		press(live, "Start log", "Log line …")
		desktop.press("ctrl+t")
		time.sleep(2.0)
		mark = desktop.mark()
		time.sleep(2.0)
		spoken = desktop.spokenSince(mark)
		desktop.press("ctrl+w")
		time.sleep(2.0)
		press(live, "Stop log")
		assert not any(text.startswith("Log line") for text in spoken), spoken


@pytest.fixture(scope="class")
def liveAsNotifications(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Session]:
	yield from _openPage(
		tmp_path_factory,
		"featureLive.html",
		"heading level 1 Live regions",
		env={"LINDA_ALERTS_AS_NOTIFICATIONS": "1"},
	)


class TestAlertsAsNotifications:
	"""Firefox 161 gives an element with the alert role the role notification, its xml-roles attribute
	still saying alert (fixtures/globalPlugins/alertsAsNotifications.py makes the rig's Firefox do so):
	it is spoken with its text all the same, not as a bare alert."""

	def test_alertAdded(self, liveAsNotifications: Session):
		press(liveAsNotifications, "Show alert", "alert Name is required")

	def test_textPutIntoAnAlert(self, liveAsNotifications: Session):
		press(liveAsNotifications, "Set error", "alert Password is too short")

	def test_alertUnhidden(self, liveAsNotifications: Session):
		press(liveAsNotifications, "Unhide alert", "alert Email is not valid")

	def test_textUnhiddenInAnAlert(self, liveAsNotifications: Session):
		press(liveAsNotifications, "Unhide alert text", "alert Occupation is required")


@pytest.fixture(scope="class")
def tables(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Session]:
	yield from _openPage(
		tmp_path_factory, "featureTables.html", "heading level 1 Tables", workspaceKeysOff=True
	)


def requireTableKeys(session: Session) -> None:
	if not session.workspaceKeysOff:
		pytest.xfail("marco was started with its workspace keys, Control+Alt+arrows, before the test")


class TestTables:
	def test_tableSaysItsSize(self, tables: Session):
		stepSaying(tables, "Control_L+Home", "heading level 1 Tables")
		step(tables, "t", "Rooms table with 4 rows and 3 columns caption Rooms")

	def test_moveByCell(self, tables: Session):
		"""Each move says the cell and what changed: the row or column, with its header."""
		requireTableKeys(tables)
		stepSaying(tables, "Control_L+Home", "heading level 1 Tables")
		step(tables, "t", "Rooms table…")
		step(tables, "Down", "out of caption row 1 column 1 Room")
		step(tables, "Control_L+Alt_L+Right", "column 2 Monday")
		step(tables, "Control_L+Alt_L+Right", "column 3 Tuesday")
		step(tables, "Control_L+Alt_L+Down", "Kitchen row 2 Clean")
		step(tables, "Control_L+Alt_L+Down", "Hall row 3 Monday column 2 through 3 Paint all week")
		step(tables, "Control_L+Alt_L+Right", "Edge of table")
		step(tables, "Control_L+Alt_L+Left", "Room column 1 Hall")

	def test_tableInATable(self, tables: Session):
		requireTableKeys(tables)
		stepSaying(tables, "Control_L+Home", "heading level 1 Tables")
		step(tables, "t", "Rooms table…")
		step(tables, "Down", "out of caption row 1 column 1 Room")
		for _ in range(3):
			step(tables, "Control_L+Alt_L+Down", "…")
		step(tables, "Control_L+Alt_L+Right", "Monday column 2 Dig")
		step(tables, "Down", "Tuesday column 3 table with 2 rows and 2 columns caption Tools")
		step(tables, "Down", "out of caption row 1 column 1 Tool")
		step(tables, "Control_L+Alt_L+Down", "row 2 Spade")
		step(tables, "Control_L+Alt_L+Right", "Count column 2 2")

	def test_layoutTableIsNotATable(self, tables: Session):
		"""t passes over a table used for layout, and its cells are read as text."""
		requireTableKeys(tables)
		stepSaying(tables, "Control_L+Home", "heading level 1 Tables")
		step(tables, "t", "Rooms table…")
		stepSaying(tables, "t", "Tools table")
		stepSaying(tables, "t", "Scores table with 2 rows and 2 columns")
		stepSaying(tables, "Shift+t", "Tools table")
		stepSaying(tables, "Control_L+End", "After the tables.")
		for _ in range(6):
			mark = step(tables, "Up", "…")
			if "Layout below" in tables.desktop.spokenSince(mark):
				break
		else:
			raise AssertionError("Up never reached the layout table")
		step(tables, "Control_L+Alt_L+Right", "Not in a table cell")

	def test_ariaGrid(self, tables: Session):
		requireTableKeys(tables)
		stepSaying(tables, "Control_L+Home", "heading level 1 Tables")
		step(tables, "t", "Rooms table…")
		stepSaying(tables, "t", "Tools table")
		stepSaying(tables, "t", "Scores table with 2 rows and 2 columns")
		stepSaying(tables, "Down", "Player")
		stepSaying(tables, "Control_L+Alt_L+Down", "Ann")
		step(tables, "Control_L+Alt_L+Right", "Points column 2 7")


@pytest.fixture(scope="class")
def emptyRowTables(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Session]:
	yield from _openPage(
		tmp_path_factory,
		"featureEmptyRowTable.html",
		"heading level 1 Empty row table",
		workspaceKeysOff=True,
	)


class TestEmptyRowTables:
	def test_moveAcrossEmptyRowAndRowspan(self, emptyRowTables: Session):
		"""Table navigation skips an empty <tr></tr> row instead of reporting 'Edge of table' (issue #102),
		and moving forward by column into a cell spanned from an earlier row reaches that cell."""
		requireTableKeys(emptyRowTables)
		stepSaying(emptyRowTables, "Control_L+Home", "heading level 1 Empty row table")
		stepSaying(emptyRowTables, "t", "table with 4 rows and 3 columns")
		stepSaying(emptyRowTables, "Control_L+Alt_L+Down", "Alfreds Futterkiste")
		stepSaying(emptyRowTables, "Control_L+Alt_L+Down", "Centro comercial Moctezuma")
		step(emptyRowTables, "Control_L+Alt_L+Down", "Edge of table")
		stepSaying(emptyRowTables, "Control_L+Alt_L+Up", "Alfreds Futterkiste")
		stepSaying(emptyRowTables, "Control_L+Alt_L+Right", "Maria Anders")
		stepSaying(emptyRowTables, "Control_L+Alt_L+Down", "Francisco Chang")
		stepSaying(emptyRowTables, "Control_L+Alt_L+Up", "Maria Anders")
		# Second table: moving right from Beta (row 3 col 1) must reach Shared (row 2..3 col 2).
		stepSaying(emptyRowTables, "t", "table with 3 rows and 2 columns")
		stepSaying(emptyRowTables, "Control_L+Alt_L+Down", "Alpha")
		stepSaying(emptyRowTables, "Control_L+Alt_L+Down", "Beta")
		stepSaying(emptyRowTables, "Control_L+Alt_L+Right", "Shared")


def languagesOf(session: Session, mark: int, text: str) -> list[str | None]:
	"""The languages speech was switched to before text, in the speak records after mark that hold it."""
	found = []
	for record in session.nvda.spoken()[mark:]:
		language = None
		for item in record["data"]:
			if isinstance(item, dict) and "lang" in item:
				language = item["lang"]
			elif isinstance(item, str) and text in item:
				found.append(language)
	return found


def readLine(session: Session, chord: str, text: str) -> list[str | None]:
	mark = stepSaying(session, chord, text)
	return languagesOf(session, mark, text)


@pytest.fixture(scope="class")
def english(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Session]:
	yield from _openPage(tmp_path_factory, "featureLanguage.html", "heading level 1 Languages")


class TestLanguage:
	"""With automatic language switching on, as it is by default, speech switches to the language a
	page marks for each passage."""

	def test_polishParagraphOnAnEnglishPage(self, english: Session):
		stepSaying(english, "Control_L+Home", "Languages")
		assert readLine(english, "Down", "This paragraph is in English.") == ["en"]
		assert readLine(english, "Down", "Ten akapit jest po polsku.") == ["pl"]
		assert readLine(english, "Down", "Back in English") == ["en"]


@pytest.fixture(scope="class")
def polish(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Session]:
	yield from _openPage(tmp_path_factory, "featureLanguagePolish.html", "heading level 1 …")


class TestLanguagePolishPage:
	def test_englishQuotationOnAPolishPage(self, polish: Session):
		stepSaying(polish, "Control_L+Home", "Języki")
		assert readLine(polish, "Down", "Ten akapit jest po polsku.") == ["pl"]
		assert readLine(polish, "Down", "To be or not to be.") == ["en"]
		assert readLine(polish, "Down", "Koniec strony.") == ["pl"]


@pytest.fixture(scope="class")
def languageSwitchingOff(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Session]:
	directory = tmp_path_factory.mktemp("languageSwitchingOff")
	config = directory / "nvda.ini"
	config.write_text(
		webSession.BROWSE_CONFIG.read_text().replace(
			"\tsynth = transcript\n",
			"\tsynth = transcript\n\tautoLanguageSwitching = False\n",
		),
	)
	yield from _openPage(
		tmp_path_factory,
		"featureLanguage.html",
		"heading level 1 Languages",
		config=config,
	)


class TestLanguageSwitchingOff:
	def test_noSwitchWhenTheSettingIsOff(self, languageSwitchingOff: Session):
		stepSaying(languageSwitchingOff, "Control_L+Home", "Languages")
		readLine(languageSwitchingOff, "Down", "This paragraph is in English.")
		assert readLine(languageSwitchingOff, "Down", "Ten akapit jest po polsku.") != ["pl"]


@pytest.fixture(scope="class")
def semantics(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Session]:
	yield from _openPage(tmp_path_factory, "featureSemantics.html", "heading level 1 Semantics")


class TestSemantics:
	"""What NVDA on Windows says of a page's elements by default."""

	def test_readByLine(self, semantics: Session):
		stepSaying(semantics, "Control_L+Home", "Semantics")
		for line in (
			"Clickable: clickable Click me",
			"block quote A quoted line.",
			"out of block quote figure graphic A dot",
			"caption Figure caption",
			"out of caption out of figure Some highlighted marked words out of highlighted here.",
			"Edits: deleted old text inserted new text done.",
			"Pages navigation landmark link current page Page one link Page two",
			"button Save Saves the draft",
			# Gecko gives a label the click action, on Windows too.
			(
				"clickable Email edit required invalid entry has auto complete you at example dot com "
				"Enter a full address"
			),
			"Enter a full address",
			"button collapsed Menu toggle button pressed Bold button sub Menu Options",
			"table with 2 rows and 2 columns row 1 column 1 sorted ascending Name",
		):
			step(semantics, "Down", line)

	def test_quickNavigation(self, semantics: Session):
		stepSaying(semantics, "Control_L+Home", "Semantics")
		step(semantics, "4", "An ARIA heading heading level 4")
		stepSaying(semantics, "b", "Details button button has details")

	def test_focusMode(self, semantics: Session):
		"""On focus an invalid field says its error message, an empty one its placeholder, and a
		fieldset is a grouping."""
		stepSaying(semantics, "Control_L+Home", "Semantics")
		step(semantics, "e", "Email…")
		step(
			semantics,
			"Return",
			"Focus mode",
			(
				"Email edit required invalid entry has auto complete Enter a full address "
				"you at example dot com blank"
			),
		)
		step(semantics, "Escape", "Browse mode")
		for _ in range(3):
			step(semantics, "Tab", "…")
		stepSaying(semantics, "Tab", "Size grouping")
		step(semantics, "Escape", "Browse mode")

	def test_toggleButtons(self, semantics: Session):
		"""Enter on a button that opens something or stays pressed says what changed, and only that."""
		stepSaying(semantics, "Control_L+Home", "Semantics")
		step(semantics, "b", "Save button Saves the draft")
		step(semantics, "b", "Menu button collapsed")
		step(semantics, "Return", "expanded")
		step(semantics, "Return", "collapsed")
		step(semantics, "b", "Bold toggle button pressed")
		step(semantics, "Return", "not pressed")
		mark = step(semantics, "Return", "pressed")
		assert semantics.desktop.spokenSince(mark) == ["pressed"], semantics.desktop.spokenSince(mark)

	def test_radioButtons(self, semantics: Session):
		"""Enter checks a radio button and says so once; in focus mode the arrows say each button's
		place in its group, and the label holding it is not said before it."""
		desktop = semantics.desktop
		stepSaying(semantics, "Control_L+Home", "Semantics")
		step(semantics, "r", "Size grouping clickable Small radio button not checked")
		mark = step(semantics, "Return", "checked")
		time.sleep(SETTLE)
		assert desktop.spokenSince(mark) == ["checked"], desktop.spokenSince(mark)
		step(semantics, "Insert+space", "Focus mode")
		mark = step(semantics, "Down", "Large radio button checked 2 of 2")
		assert desktop.spokenSince(mark) == ["Large radio button checked 2 of 2"], desktop.spokenSince(mark)
		step(semantics, "Tab", "Details button button")
		step(semantics, "Insert+space", "Browse mode")

	def test_sliderValueText(self, semantics: Session):
		"""Focusing a slider with aria-valuetext speaks its valuetext rather than its raw numeric value,
		and updates speak the new valuetext (issue 50)."""
		stepSaying(semantics, "Control_L+Home", "Semantics")
		step(semantics, "b", "Save button Saves the draft")
		step(semantics, "4", "An ARIA heading heading level 4")
		step(semantics, "Tab", "Details button button has details")
		step(
			semantics,
			"Tab",
			"Seek slider slider 1 hour, 7 minutes of 1 hour, 23 minutes",
			"Focus mode",
		)
		step(semantics, "Right", "1 hour, 7 minutes 5 seconds of 1 hour, 23 minutes")
		step(semantics, "Escape", "Browse mode")


class TestFindInPage:
	"""Firefox's own find bar: the page is not read while the search is typed, and closing the find bar
	reads the line with the match, where browse mode then goes on."""

	def test_findAndClose(self, semantics: Session):
		desktop = semantics.desktop
		stepSaying(semantics, "Control_L+Home", "Semantics")
		stepSaying(semantics, "ctrl+f", "edit")
		mark = desktop.mark()
		desktop.typeText("Large")
		desktop.expect("e", since=mark)
		time.sleep(1.0)
		spoken = desktop.spokenSince(mark)
		assert not any("radio button" in text for text in spoken), spoken
		stepSaying(semantics, "Escape", "radio button not checked Large")
		stepSaying(semantics, "Down", "An ARIA heading")


class TestElementsList:
	"""NVDA+F7 lists the page's links, headings, form fields, buttons and landmarks in NVDA's own
	dialog, which moves to or activates the one chosen."""

	def test_moveToAHeading(self, semantics: Session):
		stepSaying(semantics, "Control_L+Home", "Semantics")
		step(semantics, "Insert+F7", "Elements List dialog", "tree view", "level 1 Page one 1 of 2")
		step(semantics, "Down", "Page two 2 of 2 level 1")
		stepSaying(semantics, "alt+h", "Headings radio button")
		stepSaying(semantics, "Tab", "Semantics expanded 1 of 1 level 1")
		step(semantics, "Down", "level 2 An ARIA heading 1 of 1")
		stepSaying(semantics, "alt+m", "An ARIA heading heading level 4")

	def test_filterAndActivate(self, semantics: Session):
		desktop = semantics.desktop
		stepSaying(semantics, "Control_L+Home", "Semantics")
		stepSaying(semantics, "Insert+F7", "Elements List dialog")
		stepSaying(semantics, "alt+k", "Links radio button")
		step(semantics, "alt+y", "Filter by: edit Alt plus Y blank")
		desktop.typeText("two")
		time.sleep(SETTLE)
		stepSaying(semantics, "Shift+Tab", "Page two 1 of 1 level 1")
		stepSaying(semantics, "Return", "Page two link")
