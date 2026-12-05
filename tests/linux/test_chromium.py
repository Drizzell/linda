"""Browse mode in Chromium and in an Electron program.

In Chromium, the web session of test_browseUsable.py: NVDA is running when Chromium opens a page, and
the page is read at once, by line, word and character, by say all and by quick navigation; links are
followed and the way back remembers the place; a form is filled in focus mode; the page changes under
the reader; find; a large page; and NVDA's own exit. In an Electron program shaped like a chat
program, its window read as a web page in browse mode, as NVDA reads such a program's on Windows, and
its quick switcher, after which only the channel chosen is heard.

LINDA_RIG_WM=marco nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_chromium.py

Both are started plainly, without a switch that forces accessibility on, and the accessibility status
is switched off before NVDA starts, as a desktop has it before any screen reader runs: what lets them
join the accessibility bus is NVDA's switching it on, and it is off again once NVDA has exited.
"""

import http.server
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import chromiumSession
import desktopSession
import harness
import pytest
import webSession
from desktopSession import DesktopSession
from test_browseUsable import (
	EXIT_BOUND,
	FREEZE_MARKS,
	LARGE_FIRST_LINE_BOUND,
	LARGE_LAST_LINE,
	LARGE_NAME_BOUND,
	LARGE_TITLE,
	SAY_ALL_BOUND,
	SETTLE,
	STARTUP_BOUND,
	STEP_BOUND,
	TIMED_SPEECH,
	step,
	stopReading,
	text,
	transcript,
	typeEchoed,
	waitForRecord,
)

#: The address bar's name, which its focus announcement holds.
ADDRESS_BAR = "Address and search bar"
#: Seconds after Return by which the whole large page is in the buffer. Chromium exposes a large page
#: as it parses it, so most of it comes as a change after the first render, which the engine then
#: walks for some 15 s.
LARGE_COMPLETE_DELAY = 25.0
#: What NVDA logs when it switched the accessibility status on, and off again.
STATUS_ON = "Accessibility status: switched IsEnabled on"
STATUS_OFF = "Accessibility status: switched IsEnabled off again"
#: The Electron fixture's window, and a window of another program to switch to and from it.
CHAT_TITLE = "Chat fixture"
OTHER_WINDOW = "Fixture window"
#: The window of the Electron fixture's sign-in page.
SIGN_IN_TITLE = "Sign in fixture"
#: The window of the Electron fixture's quick switcher page, named after the channel shown.
SWITCHER_TITLE = "#general - Switcher fixture"


@dataclass
class Session:
	desktop: DesktopSession
	nvda: harness.Launch
	browser: webSession.FirefoxProcess
	directory: Path


@pytest.fixture(scope="class")
def chromium(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Session]:
	webSession.requireBrowseLibraries()
	directory = tmp_path_factory.mktemp("chromium")
	with DesktopSession(directory / "desktop") as desktop:
		chromiumSession.clearAccessibilityStatus()
		nvda = desktop.startNVDA(webSession.BROWSE_CONFIG, env=TIMED_SPEECH)
		nvda.waitForLog("NVDA initialized", STARTUP_BOUND)
		browser = chromiumSession.startChromium(desktop, "usable.html")
		yield Session(desktop, nvda, browser, directory)


@pytest.fixture(scope="class")
def electron(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Session]:
	webSession.requireBrowseLibraries()
	directory = tmp_path_factory.mktemp("electron")
	with DesktopSession(directory / "desktop") as desktop:
		chromiumSession.clearAccessibilityStatus()
		nvda = desktop.startNVDA(webSession.BROWSE_CONFIG, env=TIMED_SPEECH)
		nvda.waitForLog("NVDA initialized", STARTUP_BOUND)
		program = chromiumSession.startElectron(desktop, "electronChat", window=CHAT_TITLE)
		yield Session(desktop, nvda, program, directory)


@pytest.fixture(scope="class")
def signIn(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Session]:
	webSession.requireBrowseLibraries()
	directory = tmp_path_factory.mktemp("signIn")
	with DesktopSession(directory / "desktop") as desktop:
		chromiumSession.clearAccessibilityStatus()
		nvda = desktop.startNVDA(webSession.BROWSE_CONFIG, env=TIMED_SPEECH)
		nvda.waitForLog("NVDA initialized", STARTUP_BOUND)
		program = chromiumSession.startElectron(
			desktop,
			"electronChat",
			"signin.html",
			window=SIGN_IN_TITLE,
		)
		yield Session(desktop, nvda, program, directory)


@pytest.fixture(scope="class")
def switcher(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Session]:
	webSession.requireBrowseLibraries()
	directory = tmp_path_factory.mktemp("switcher")
	with DesktopSession(directory / "desktop") as desktop:
		chromiumSession.clearAccessibilityStatus()
		nvda = desktop.startNVDA(webSession.BROWSE_CONFIG, env=TIMED_SPEECH)
		nvda.waitForLog("NVDA initialized", STARTUP_BOUND)
		program = chromiumSession.startElectron(
			desktop,
			"electronChat",
			"quickSwitcher.html",
			window=SWITCHER_TITLE,
		)
		yield Session(desktop, nvda, program, directory)


@pytest.fixture(scope="class")
def composer(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Session]:
	webSession.requireBrowseLibraries()
	directory = tmp_path_factory.mktemp("composer")
	with DesktopSession(directory / "desktop") as desktop:
		chromiumSession.clearAccessibilityStatus()
		nvda = desktop.startNVDA(webSession.BROWSE_CONFIG, env=TIMED_SPEECH)
		nvda.waitForLog("NVDA initialized", STARTUP_BOUND)
		browser = chromiumSession.startChromium(desktop, "chromiumComposer.html")
		yield Session(desktop, nvda, browser, directory)


class TestChromium:
	"""Chromium on the usable page, from NVDA's start to its exit."""

	@pytest.fixture
	def session(self, chromium: Session) -> Session:
		return chromium

	@pytest.fixture(autouse=True)
	def recoverAfterAFailure(self, request: pytest.FixtureRequest, session: Session) -> Iterator[None]:
		failed = request.session.testsfailed
		yield
		if request.session.testsfailed > failed and session.nvda.process.poll() is None:
			session.desktop.press("Escape", "Escape", gap=SETTLE)

	def test_nvdaSwitchedAccessibilityOn(self, session: Session):
		assert STATUS_ON in session.nvda.text("nvda.log")
		assert chromiumSession.accessibilityStatus() is True

	def test_pageIsReadWhenItLoads(self, session: Session):
		session.desktop.expect(
			"heading level 1 Welcome",
			"This page tests browse mode.",
			since=0,
			timeout=STARTUP_BOUND,
		)
		first = waitForRecord(
			session,
			lambda spoken: spoken == "heading level 1 Welcome",
			since=0,
			timeout=0,
			what="the first line",
		)
		assert first["t"] - session.browser.shown <= SAY_ALL_BOUND, (
			f"say all began {first['t'] - session.browser.shown:.2f} s after the window appeared"
		)
		stopReading(session)

	def test_linesWordsAndCharacters(self, session: Session):
		step(session, "ctrl+Home", "heading level 1 Welcome")
		step(session, "Down", "This page tests browse mode.")
		step(session, "Down", "Read link the news…")
		step(session, "Up", "This page tests browse mode.")
		step(session, "Right", "h")
		step(session, "ctrl+Right", "page")

	def test_sayAllReadsThePageInOrder(self, session: Session):
		step(session, "ctrl+Home", "heading level 1 Welcome")
		step(
			session,
			"Insert+Down",
			"heading level 1 Welcome",
			"This page tests browse mode.",
			"Read link the news…",
			"heading level 2 News",
			"Nothing new today.",
			"form Your name…",
			"list…",
			"heading level 2 Contact",
			"Write to us.",
			timeout=STEP_BOUND * 4,
		)

	def test_headings(self, session: Session):
		step(session, "ctrl+Home", "heading level 1 Welcome")
		step(session, "h", "News heading level 2")
		step(session, "h", "Contact heading level 2")
		step(session, "h", "no next heading")
		step(session, "shift+h", "News heading level 2")

	def test_samePageLinkMovesTheReader(self, session: Session):
		step(session, "ctrl+Home", "heading level 1 Welcome")
		step(session, "k", "the news link")
		mark = session.desktop.mark()
		session.desktop.press("Insert+k")
		waitForRecord(
			session,
			lambda spoken: "usable" in spoken and "news" in spoken,
			since=mark,
			timeout=STEP_BOUND,
			what="link destination",
		)
		step(session, "Return", "heading level 2 News")

	def test_linkToAnotherPageAndBack(self, session: Session):
		step(session, "ctrl+Home", "heading level 1 Welcome")
		step(session, "k", "the news…")
		step(session, "k", "the second page link")
		step(
			session,
			"Return",
			"heading level 1 Second page",
			"You followed the link.",
			timeout=STEP_BOUND * 2,
		)
		# The buffer's place is remembered by the page's address, and say all starts there; Chromium does
		# not give the link the focus back, as Firefox does, so it is stopped before it reads on.
		mark = session.desktop.mark()
		session.desktop.press("alt+Left")
		session.desktop.expect(
			"Usable page",
			"visited link the second page…",
			since=mark,
			timeout=STEP_BOUND * 2,
		)
		stopReading(session)
		step(session, "Down", "heading level 2 News")

	def test_formInFocusMode(self, session: Session):
		step(session, "ctrl+Home", "heading level 1 Welcome")
		step(session, "e", "form Your name edit…")
		step(session, "Return", "Focus mode")
		typeEchoed(session, "Bob")
		step(session, "Escape", "Browse mode")
		step(session, "Insert+space", "Focus mode")
		step(session, "Insert+space", "Browse mode")
		step(session, "Tab", "Add item button")

	def test_pageChangesUnderTheReader(self, session: Session):
		session.desktop.press("Return")
		time.sleep(SETTLE)
		# Chromium gives the form the form role, so leaving it is said.
		step(session, "Down", "out of form list…")
		step(session, "Down", "bullet  Added Bob")

	def test_find(self, session: Session):
		step(session, "Insert+ctrl+f", "Type the text you wish to find…")
		session.desktop.typeText("Contact")
		step(session, "Return", "out of list heading level 2 Contact")
		step(session, "Down", "Write to us.")

	def test_largePage(self, session: Session):
		page = session.directory / "large.html"
		subprocess.run(
			[sys.executable, str(harness.HERE / "bench" / "makePage.py"), "large", str(page)],
			check=True,
			capture_output=True,
		)
		mark = session.desktop.mark()
		session.desktop.press("ctrl+l")
		waitForRecord(
			session,
			lambda spoken: ADDRESS_BAR in spoken,
			since=mark,
			timeout=STEP_BOUND,
			what="the address bar",
		)
		time.sleep(SETTLE)
		session.desktop.typeText(page.as_uri())
		time.sleep(SETTLE)
		mark = session.desktop.mark()
		session.desktop.press("Return", gap=0)
		returned = time.monotonic()
		name = waitForRecord(
			session,
			lambda spoken: spoken.startswith(LARGE_TITLE),
			since=mark,
			timeout=STEP_BOUND,
			what="the page's name",
		)
		assert name["t"] - returned <= LARGE_NAME_BOUND, (
			f"the page's name came {name['t'] - returned:.2f} s after Return"
		)
		firstLine = waitForRecord(
			session,
			lambda spoken: "Section 0" in spoken,
			since=mark,
			timeout=STEP_BOUND,
			what="the page's first line",
		)
		assert firstLine["t"] - returned <= LARGE_FIRST_LINE_BOUND, (
			f"the page's first line came {firstLine['t'] - returned:.2f} s after Return"
		)
		time.sleep(max(0.0, returned + LARGE_COMPLETE_DELAY - time.monotonic()))
		session.desktop.press("Control_L")
		mark = session.desktop.mark()
		session.desktop.press("ctrl+End", "Up")
		waitForRecord(
			session,
			lambda spoken: LARGE_LAST_LINE in spoken,
			since=mark,
			timeout=STEP_BOUND,
			what="the page's last line",
		)

	def test_exitIsClean(self, session: Session):
		step(session, "Insert+q", "Exit Linda…")
		session.desktop.press("Return")
		nvda = session.nvda
		nvda.waitForExit(EXIT_BOUND)
		assert nvda.process.returncode == 0, nvda.describe()
		nvda.assertClean(logNames=("nvda.log",))
		log = nvda.text("nvda.log")
		assert not [mark for mark in FREEZE_MARKS if mark in log], "the watchdog found NVDA frozen"
		if chromiumSession.launcherKeepsSettings():
			assert STATUS_OFF in log
		else:
			assert STATUS_OFF not in log, "NVDA wrote the desktop's setting where the launcher reports it"
		chromiumSession.waitForAccessibilityStatus(False)


def toTop(session: Session) -> None:
	"""Control+Home on the Electron fixture, wherever the reader was."""
	mark = session.desktop.mark()
	session.desktop.press("ctrl+Home")
	waitForRecord(
		session,
		lambda spoken: spoken.endswith("bullet link general"),
		since=mark,
		timeout=STEP_BOUND,
		what="the top of the page",
	)
	time.sleep(SETTLE)


class TestElectron:
	"""An Electron program shaped like a chat program, from NVDA's start to its exit: its window is a
	web page in browse mode, as such a program's is in NVDA on Windows."""

	@pytest.fixture
	def session(self, electron: Session) -> Session:
		return electron

	@pytest.fixture(autouse=True)
	def recoverAfterAFailure(self, request: pytest.FixtureRequest, session: Session) -> Iterator[None]:
		failed = request.session.testsfailed
		yield
		if request.session.testsfailed > failed and session.nvda.process.poll() is None:
			session.desktop.press("Escape", "Escape", gap=SETTLE)

	def test_windowIsReadWhenItOpens(self, session: Session):
		# The window, then the page, read from its top.
		session.desktop.expect(
			"Chat fixture",
			"Chat fixture",
			"Channels navigation landmark list with 2 items bullet link general",
			since=0,
			timeout=STARTUP_BOUND,
		)
		stopReading(session)

	def test_linesAndQuickNavigation(self, session: Session):
		step(session, "ctrl+Home", "bullet link general")
		step(session, "Down", "bullet link random")
		step(session, "Down", "out of list main landmark heading level 1 general")
		step(session, "Down", "Messages list with 2 items 1. Ala: Hello everyone")
		step(
			session,
			"ctrl+Home",
			"out of list Channels navigation landmark list with 2 items bullet link general",
		)
		step(session, "h", "main landmark general heading level 1")
		step(session, "l", "Messages list with 2 items 1. Ala: Hello everyone")
		step(session, "i", "2. Bartek: Good morning")
		step(session, "i", "no next list item")
		step(session, "b", "New message button")
		step(session, "b", "Mute channel button")
		step(session, "shift+b", "New message button")

	def test_aButtonAddsAMessage(self, session: Session):
		toTop(session)
		step(session, "b", "main landmark New message button")
		session.desktop.press("Return")
		time.sleep(SETTLE)
		step(session, "shift+i", "Messages list with 3 items 3. Ala: Message 1")

	def test_sendingAMessageInFocusMode(self, session: Session):
		toTop(session)
		step(session, "e", "main landmark form Message general edit")
		step(session, "Return", "Focus mode")
		typeEchoed(session, "hi")
		session.desktop.press("Return")
		time.sleep(SETTLE)
		step(session, "Escape", "Browse mode")
		step(session, "shift+i", "Messages list with 4 items 4. You: hi")

	def test_tabMovesBetweenControls(self, session: Session):
		toTop(session)
		step(session, "l", "main landmark Messages list…")
		step(session, "Tab", "Message general edit blank", "Focus mode")
		step(session, "Tab", "New message button", "Browse mode")
		step(session, "shift+Tab", "Message general edit blank", "Focus mode")

	def test_switchingBackToTheWindow(self, session: Session):
		session.desktop.startApp(session.desktop.fixture("gtkFixture"), title=OTHER_WINDOW)
		desktopSession.activate(OTHER_WINDOW)
		time.sleep(SETTLE)
		mark = session.desktop.mark()
		desktopSession.activate(CHAT_TITLE)
		# The window, the page, and the field that had the focus, still in focus mode.
		session.desktop.expect(
			"Chat fixture",
			"Chat fixture document",
			"Message general edit blank",
			since=mark,
			timeout=STEP_BOUND,
		)
		time.sleep(SETTLE)
		step(session, "Escape", "Browse mode")

	def test_exitIsClean(self, session: Session):
		step(session, "Insert+q", "Exit Linda…")
		session.desktop.press("Return")
		nvda = session.nvda
		nvda.waitForExit(EXIT_BOUND)
		assert nvda.process.returncode == 0, nvda.describe()
		nvda.assertClean(logNames=("nvda.log",))
		chromiumSession.waitForAccessibilityStatus(False)


class TestElectronSignIn:
	"""A sign-in screen that a single-page program builds and focuses a while after its page has
	loaded, as Discord's is. The field's focus event comes before the buffer has the field; the
	buffer recognizes it as its own immediately and places the caret once the update arrives."""

	@pytest.fixture
	def session(self, signIn: Session) -> Session:
		return signIn

	@pytest.fixture(autouse=True)
	def recoverAfterAFailure(self, request: pytest.FixtureRequest, session: Session) -> Iterator[None]:
		failed = request.session.testsfailed
		yield
		if request.session.testsfailed > failed and session.nvda.process.poll() is None:
			session.desktop.press("Escape", "Escape", gap=SETTLE)

	def test_theFocusedFieldIsInFocusMode(self, session: Session):
		session.desktop.expect("Focus mode", since=0, timeout=STARTUP_BOUND)
		session.desktop.expect("Email edit…", since=0, timeout=STARTUP_BOUND)
		time.sleep(SETTLE)

	def test_browseModeReadsTheScreen(self, session: Session):
		step(session, "Escape", "Browse mode")
		step(session, "ctrl+Home", "main landmark heading level 1 Welcome back")
		step(session, "e", "form Email edit…")
		step(session, "e", "Password edit…")
		step(session, "b", "Log in button")
		step(session, "shift+e", "Password edit…")
		step(session, "Return", "Focus mode")
		step(session, "Escape", "Browse mode")

	def test_exitIsClean(self, session: Session):
		step(session, "Insert+q", "Exit Linda…")
		session.desktop.press("Return")
		nvda = session.nvda
		nvda.waitForExit(EXIT_BOUND)
		assert nvda.process.returncode == 0, nvda.describe()
		nvda.assertClean(logNames=("nvda.log",))


def heardInFull(records: list[dict]) -> list[str]:
	"""The text of each speak record that the synth was not told to stop before the next one."""
	heard = []
	for index, record in enumerate(records):
		if record["kind"] != "speak":
			continue
		following = next((r for r in records[index + 1 :] if r["kind"] in ("speak", "cancel")), None)
		if following is None or following["kind"] == "speak":
			heard.append(text(record))
	return heard


class TestElectronQuickSwitcher:
	"""A chat program's quick switcher, as Discord's: a dialog in the page that Control+K opens and
	Enter takes away, with the focus in it, before the channel chosen focuses its message box. The
	focus is on the page itself for that moment, and what the page read on taking the focus back, the
	place left before the switcher opened, is cut short once the focus moves on."""

	@pytest.fixture
	def session(self, switcher: Session) -> Session:
		return switcher

	@pytest.fixture(autouse=True)
	def recoverAfterAFailure(self, request: pytest.FixtureRequest, session: Session) -> Iterator[None]:
		failed = request.session.testsfailed
		yield
		if request.session.testsfailed > failed and session.nvda.process.poll() is None:
			session.desktop.press("Escape", "Escape", gap=SETTLE)

	def test_theMessageBoxIsInFocusMode(self, session: Session):
		session.desktop.expect(
			"Message  number general edit multi line…", "Focus mode", since=0, timeout=STARTUP_BOUND
		)
		time.sleep(SETTLE)

	def test_onlyTheChannelChosenIsSpoken(self, session: Session):
		step(session, "Escape", "Browse mode")
		# The reader on a message of the channel left.
		mark = session.desktop.mark()
		session.desktop.press("shift+i")
		waitForRecord(
			session,
			lambda spoken: spoken.endswith("2. Bartek: Good morning"),
			since=mark,
			timeout=STEP_BOUND,
			what="the message",
		)
		time.sleep(SETTLE)
		step(session, "ctrl+k", "Quick switcher dialog", "general 1 of 3")
		mark = session.desktop.mark()
		session.desktop.typeText("ran")
		session.desktop.expect("random 1 of 1", since=mark, timeout=STEP_BOUND)
		time.sleep(SETTLE)
		before = len(transcript(session.nvda))
		mark = step(session, "Return", "Message  number random edit multi line…")
		time.sleep(SETTLE)
		heard = heardInFull(transcript(session.nvda)[before:])
		assert not [spoken for spoken in heard if "Good morning" in spoken], (
			f"the place left was heard after Enter: {heard}"
		)
		assert session.desktop.spokenSince(mark)[-1].startswith("Message  number random"), heard

	def test_exitIsClean(self, session: Session):
		step(session, "Insert+q", "Exit Linda…")
		session.desktop.press("Return")
		nvda = session.nvda
		nvda.waitForExit(EXIT_BOUND)
		assert nvda.process.returncode == 0, nvda.describe()
		nvda.assertClean(logNames=("nvda.log",))


class TestChromiumComposer:
	"""A message written in a rich text editor, an editable element rather than a field, as chat
	programs have, which the channel focuses as it opens; Enter sends it."""

	@pytest.fixture
	def session(self, composer: Session) -> Session:
		return composer

	@pytest.fixture(autouse=True)
	def recoverAfterAFailure(self, request: pytest.FixtureRequest, session: Session) -> Iterator[None]:
		failed = request.session.testsfailed
		yield
		if request.session.testsfailed > failed and session.nvda.process.poll() is None:
			session.desktop.press("Escape", "Escape", gap=SETTLE)

	def test_theEditorIsInFocusModeWhenTheChannelOpens(self, session: Session):
		session.desktop.expect(
			"Message  number general edit multi line…", "Focus mode", since=0, timeout=STARTUP_BOUND
		)
		time.sleep(SETTLE)

	def test_typingIsEchoedAndReadBack(self, session: Session):
		typeEchoed(session, "hello")
		step(session, "Left", "o")
		step(session, "Insert+Up", "hello")

	def test_shiftEnterStartsAParagraph(self, session: Session):
		session.desktop.press("End", "shift+Return")
		time.sleep(SETTLE)
		typeEchoed(session, "yo")
		step(session, "Up", "hello")
		step(session, "Down", "yo")
		step(session, "End", "blank")
		step(session, "shift+Home", "yo selected")
		step(session, "ctrl+Home", "hello")

	def test_anEmojiIsReadByItsName(self, session: Session):
		session.desktop.press("ctrl+End", "space", "ctrl+i", "space")
		time.sleep(SETTLE)
		typeEchoed(session, "ok")
		step(session, "Insert+Up", "yo smiling face ok")
		step(session, "ctrl+Left", "ok")
		step(session, "Left", "space")
		step(session, "Left", "smiling face")

	def test_enterSendsTheMessage(self, session: Session):
		session.desktop.press("ctrl+End", "Return")
		time.sleep(SETTLE)
		step(session, "Escape", "Browse mode")
		step(session, "shift+i", "Messages list with 2 items 2. You: hello yo ok")
		step(session, "e", "form Message  number general edit multi line…")
		step(session, "Return", "Focus mode")

	def test_exitIsClean(self, session: Session):
		step(session, "Insert+q", "Exit Linda…")
		session.desktop.press("Return")
		nvda = session.nvda
		nvda.waitForExit(EXIT_BOUND)
		assert nvda.process.returncode == 0, nvda.describe()
		nvda.assertClean(logNames=("nvda.log",))


#: Wait before switching to chunk 2 of a streamed search page so NVDA renders and speaks chunk 1 first.
CHUNKED_PAUSE_SECONDS = 1.5
#: HTML chunks modeled on search results streamed while the document is still loading (busy).
_CHUNKED_SEARCH_CHUNKS = (
	(
		"<!doctype html><html><head><meta charset=utf-8><title>Chunked search</title></head><body>"
		'<div id="wrap"><div id="hdr">'
		'<a id="skip" href="#main">Skip to main content</a>'
		'<a href="#help">Accessibility help</a>'
		"</div>"
		f"<!-- {'x' * 65536} -->"
		"<script>document.body.offsetHeight;</script>"
	),
	(
		'<main id="main">'
		'<h2 id="ai" tabindex="-1">AI Overview</h2>'
		"<p>Result one.</p>"
		"<h2>More results</h2>"
		"<p>Result two.</p>"
		"</main></div>"
		"<script>"
		'document.getElementById("skip").addEventListener("click", (event) => {'
		"event.preventDefault();"
		'document.getElementById("ai").focus();'
		"});"
		"</script></body></html>"
	),
)


class _ChunkedSearchHandler(http.server.BaseHTTPRequestHandler):
	protocol_version = "HTTP/1.1"

	def do_GET(self) -> None:
		self.send_response(200)
		self.send_header("Content-Type", "text/html; charset=utf-8")
		self.send_header("Transfer-Encoding", "chunked")
		self.end_headers()
		for index, part in enumerate(_CHUNKED_SEARCH_CHUNKS):
			if index:
				time.sleep(CHUNKED_PAUSE_SECONDS)
			data = part.encode("utf-8")
			self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
			self.wfile.flush()
		self.wfile.write(b"0\r\n\r\n")

	def log_message(self, format: str, *args: object) -> None:
		pass


class TestChromiumChunkedLoad:
	"""A page streamed in chunks while busy, like search results arriving after the header bar: once
	Document:LoadComplete fires, the buffer has the late main region so activating the skip link keeps
	browse mode there instead of bouncing back to the top."""

	def test_chunkedPageLoadUpdatesBufferAndKeepsBrowseMode(self, tmp_path_factory: pytest.TempPathFactory):
		webSession.requireBrowseLibraries()
		directory = tmp_path_factory.mktemp("chunked")
		server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ChunkedSearchHandler)
		server.daemon_threads = True
		threading.Thread(target=server.serve_forever, daemon=True).start()
		url = f"http://127.0.0.1:{server.server_address[1]}/search"
		try:
			with DesktopSession(directory / "desktop") as desktop:
				chromiumSession.clearAccessibilityStatus()
				nvda = desktop.startNVDA(webSession.BROWSE_CONFIG, env=TIMED_SPEECH)
				nvda.waitForLog("NVDA initialized", STARTUP_BOUND)
				browser = chromiumSession.startChromium(desktop, "usable.html")
				session = Session(desktop, nvda, browser, directory)
				desktop.expect("heading level 1 Welcome", since=0, timeout=STARTUP_BOUND)
				desktop.press("Control_L")
				time.sleep(SETTLE)
				mark = desktop.mark()
				desktop.press("ctrl+l")
				waitForRecord(
					session,
					lambda spoken: ADDRESS_BAR in spoken,
					since=mark,
					timeout=STEP_BOUND,
					what="the address bar",
				)
				time.sleep(SETTLE)
				desktop.typeText(url)
				time.sleep(SETTLE)
				mark = desktop.mark()
				desktop.press("Return")
				desktop.expect("link Skip to main content…", since=mark, timeout=STEP_BOUND * 2)
				deadline = time.monotonic() + STEP_BOUND * 2
				while not any(
					"Update for " in line and "'loadComplete'" in line and url in line
					for line in nvda.text("nvda.log").splitlines()
				):
					assert time.monotonic() < deadline, nvda.describe()
					time.sleep(0.05)
				renderedLines = [
					line
					for line in nvda.text("nvda.log").splitlines()
					if "Buffer rendered by the engine" in line and url in line
				]
				assert renderedLines and "'busy': True" in renderedLines[0], renderedLines
				desktop.press("Control_L")
				time.sleep(SETTLE)
				step(session, "ctrl+Home", "link Skip to main content…")
				step(session, "Return", "main landmark AI Overview heading level 2")
				step(session, "Down", "Result one.")
				step(session, "h", "More results heading level 2")
				step(session, "Insert+q", "Exit Linda…")
				desktop.press("Return")
				nvda.waitForExit(EXIT_BOUND)
				assert nvda.process.returncode == 0, nvda.describe()
				nvda.assertClean(logNames=("nvda.log",))
		finally:
			server.shutdown()
			server.server_close()


class TestChromiumStartedFirst:
	"""Chromium started while the accessibility status was off, before NVDA, as a program is between one
	screen reader quitting and the next starting: it stays off the accessibility bus, and NVDA says that
	it must be restarted."""

	def test_nvdaSaysItMustBeRestarted(self, tmp_path_factory: pytest.TempPathFactory):
		webSession.requireBrowseLibraries()
		directory = tmp_path_factory.mktemp("startedFirst")
		with DesktopSession(directory / "desktop") as desktop:
			chromiumSession.clearAccessibilityStatus()
			browser = chromiumSession.startUnseenChromium(desktop, "usable.html")
			nvda = desktop.startNVDA(webSession.BROWSE_CONFIG, env=TIMED_SPEECH)
			nvda.waitForLog("NVDA initialized", STARTUP_BOUND)
			desktop.expect(
				"chromium was started before accessibility was on and cannot be read until it is restarted",
				since=0,
				timeout=STEP_BOUND * 2,
			)
			assert webSession._application(browser) is None, "Chromium joined the accessibility bus after all"
			mark = desktop.mark()
			desktop.press("Insert+q")
			desktop.expect("Exit Linda…", since=mark, timeout=STEP_BOUND)
			time.sleep(SETTLE)
			desktop.press("Return")
			nvda.waitForExit(EXIT_BOUND)
			assert nvda.process.returncode == 0, nvda.describe()
			nvda.assertClean(logNames=("nvda.log",))


_SPA_TABS_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>Channel tabs</title></head>
<body>
<h1>Creator channel</h1>
<nav>
	<button id="btn-home" onclick="showTab('home')">Home tab</button>
	<button id="btn-live" onclick="showTab('live')">Live tab</button>
	<button id="btn-async" onclick="loadAsync()">Async panel</button>
</nav>
<div id="tab-box">
	<div class="tab-home">
		<h2>Home tab heading</h2>
		<p>Home tab paragraph.</p>
	</div>
	<div class="tab-live" style="display:none">
		<h2>Live tab heading</h2>
		<p>Live tab paragraph.</p>
	</div>
</div>
<script>
function showTab(which) {
	document.querySelector('.tab-home').style.display = which === 'home' ? 'block' : 'none';
	document.querySelector('.tab-live').style.display = which === 'live' ? 'block' : 'none';
}
function loadAsync() {
	setTimeout(() => {
		const box = document.getElementById('tab-box');
		box.innerHTML = '';
		const wrap = document.createElement('div');
		wrap.className = 'async-panel';
		wrap.innerHTML = '<h2>Async panel heading</h2><p>Async panel paragraph.</p>';
		box.appendChild(wrap);
	}, 250);
}
</script>
</body>
</html>
"""


def _largeSpaTabsHtml() -> str:
	# Over 2,500 accessible objects (above FULL_RELOAD_OBJECTS) so SPA tab switching exercises the
	# incremental Collection.GetMatches reconcile path rather than full-document reload.
	cards = "".join(f"<article><h3>Clip {i}</h3><p>Summary {i}.</p></article>" for i in range(650))
	return (
		"<!doctype html><html><head><meta charset='utf-8'><title>Large channel</title></head><body>"
		"<h1>Large channel</h1>"
		"<button id='btn-videos' onclick=\"history.pushState({}, '', '/large/videos'); "
		"document.title = 'Videos channel'; "
		"document.querySelector('.feed-home').style.display = 'none'; "
		"document.querySelector('.feed-videos').style.display = 'block';\">Videos tab</button>"
		"<div id='feed-box'>"
		"<div class='feed-home'><h2>Home feed heading</h2><p>Home feed paragraph.</p>"
		f"{cards}"
		"</div>"
		"<div class='feed-videos' style='display:none'>"
		"<h2>Videos feed heading</h2><p>Videos feed paragraph.</p>"
		"</div>"
		"</div>"
		"</body></html>"
	)


class _SpaTabsHandler(http.server.BaseHTTPRequestHandler):
	def do_GET(self) -> None:
		body = _largeSpaTabsHtml() if self.path.startswith("/large") else _SPA_TABS_HTML
		data = body.encode("utf-8")
		self.send_response(200)
		self.send_header("Content-Type", "text/html; charset=utf-8")
		self.send_header("Content-Length", str(len(data)))
		self.end_headers()
		self.wfile.write(data)

	def log_message(self, format: str, *args: object) -> None:
		pass


def _waitForReconcileUpdate(nvda: harness.Launch, url: str, previousCount: int, timeout: float = 10.0) -> int:
	"""Wait until nvda.log records a newer reconcile-triggered update for url."""
	deadline = time.monotonic() + timeout
	while True:
		lines = [
			line
			for line in nvda.text("nvda.log").splitlines()
			if "Update for " in line and "'reconcile" in line and url in line
		]
		if len(lines) > previousCount:
			return len(lines)
		assert time.monotonic() < deadline, nvda.describe()
		time.sleep(0.05)


class TestChromiumSpaTabSwitch:
	"""Chromium drops AT-SPI ChildrenChanged signals when a plain wrapper div without an id or ARIA
	role is toggled with display:none/display:block or replaced via appendChild (GitHub #110).
	The engine's Chromium reconciler detects those silent DOM mutations without needing Linda+F5."""

	def test_silentWrapperDivTabSwitchAndLargeSpaRouteUpdateAutomatically(
		self, tmp_path_factory: pytest.TempPathFactory
	):
		webSession.requireBrowseLibraries()
		directory = tmp_path_factory.mktemp("spaTabs")
		server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SpaTabsHandler)
		server.daemon_threads = True
		threading.Thread(target=server.serve_forever, daemon=True).start()
		baseUrl = f"http://127.0.0.1:{server.server_address[1]}"
		smallUrl = f"{baseUrl}/tabs"
		largeUrl = f"{baseUrl}/large"
		try:
			with DesktopSession(directory / "desktop") as desktop:
				chromiumSession.clearAccessibilityStatus()
				nvda = desktop.startNVDA(webSession.BROWSE_CONFIG, env=TIMED_SPEECH)
				nvda.waitForLog("NVDA initialized", STARTUP_BOUND)
				browser = chromiumSession.startChromium(desktop, "usable.html")
				session = Session(desktop, nvda, browser, directory)
				desktop.expect("heading level 1 Welcome", since=0, timeout=STARTUP_BOUND)
				desktop.press("Control_L")
				time.sleep(SETTLE)

				def navigateTo(url: str, heading: str) -> None:
					mark = desktop.mark()
					desktop.press("ctrl+l")
					waitForRecord(
						session,
						lambda spoken: ADDRESS_BAR in spoken,
						since=mark,
						timeout=STEP_BOUND,
						what="the address bar",
					)
					time.sleep(SETTLE)
					desktop.typeText(url)
					time.sleep(SETTLE)
					mark = desktop.mark()
					desktop.press("Return")
					desktop.expect(heading, since=mark, timeout=STEP_BOUND * 2)
					desktop.press("Control_L")
					time.sleep(SETTLE)

				navigateTo(smallUrl, "heading level 1 Creator channel")

				# 1. Confirm initial Home tab is in the buffer.
				step(session, "ctrl+Home", "heading level 1 Creator channel")
				step(session, "2", "Home tab heading heading level 2")
				step(session, "Down", "Home tab paragraph.")

				# 2. Switch to Live tab (class-based wrapper div toggled via display:none/block;
				#    Chromium emits zero ChildrenChanged signals for the swapped subtree).
				reconcileCount = 0
				step(session, "ctrl+Home", "heading level 1 Creator channel")
				step(session, "b", "navigation landmark Home tab button")
				step(session, "b", "Live tab button")
				desktop.press("Return")
				reconcileCount = _waitForReconcileUpdate(nvda, smallUrl, reconcileCount)
				step(session, "2", "Live tab heading heading level 2")
				step(session, "Down", "Live tab paragraph.")

				# 3. Trigger async innerHTML clear + delayed appendChild(<div>...</div>) without id.
				step(session, "ctrl+Home", "heading level 1 Creator channel")
				step(session, "b", "navigation landmark Home tab button")
				step(session, "b", "Live tab button")
				step(session, "b", "Async panel button")
				desktop.press("Return")
				reconcileCount = _waitForReconcileUpdate(nvda, smallUrl, reconcileCount)
				step(session, "2", "Async panel heading heading level 2")
				step(session, "Down", "Async panel paragraph.")

				# 4. Navigate to a >2,500-node channel page and switch tabs with pushState + title +
				#    class-based wrapper div toggle (above FULL_RELOAD_OBJECTS).
				navigateTo(largeUrl, "heading level 1 Large channel")
				# Wait for the progressive full render of the large page to finish before switching tabs.
				deadline = time.monotonic() + STEP_BOUND * 3
				while not any(
					(
						"Buffer rendered by the engine" in line
						and "'complete': True" in line
						and largeUrl in line
					)
					or ("Update for " in line and "'complete'" in line and largeUrl in line)
					for line in nvda.text("nvda.log").splitlines()
				):
					assert time.monotonic() < deadline, nvda.describe()
					time.sleep(0.05)
				desktop.press("Control_L")
				time.sleep(SETTLE)

				step(session, "ctrl+Home", "heading level 1 Large channel")
				step(session, "2", "Home feed heading heading level 2")
				step(session, "ctrl+Home", "heading level 1 Large channel")
				step(session, "b", "Videos tab button")
				desktop.press("Return")
				_waitForReconcileUpdate(nvda, f"{baseUrl}/large", 0)
				step(session, "2", "Videos feed heading heading level 2")
				step(session, "Down", "Videos feed paragraph.")

				step(session, "Insert+q", "Exit Linda…")
				desktop.press("Return")
				nvda.waitForExit(EXIT_BOUND)
				assert nvda.process.returncode == 0, nvda.describe()
				nvda.assertClean(logNames=("nvda.log",))
		finally:
			server.shutdown()
			server.server_close()
