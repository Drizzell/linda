"""Browse mode in Firefox: NVDA reads a web page through its own virtual buffer, built by the engine's
renderer into NVDA's buffer storage, with every key pressed on the rig's display.

LINDA_VBUF_LIB=ROOT/engine/target/vbuf/libnvdaVbuf.so \
LINDA_VBUF_ENGINE=ROOT/engine/target/release/libbre_vbuf.so \
LINDA_RIG_WM=marco nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_browseMode.py

The two libraries are built with:

	nix develop . -c bash engine/vbuf/build.sh engine/target/vbuf/libnvdaVbuf.so
	cd engine && nix develop .. -c cargo build --release --offline -p linda-vbufengine
"""

import json
import os
import time
from collections.abc import Iterator
from pathlib import Path

import harness
import pytest
import webSession
from desktopSession import DesktopSession
from harness import Launch

#: Seconds from NVDA's start to the buffer being built and its say all spoken.
BUFFER_BOUND = 60.0
#: Seconds for anything a key starts to settle before the next key.
SETTLE = 1.0
#: Seconds a followed link has to bring its page.
PAGE_BOUND = 15.0
#: Seconds in which a button of leaving.html has gone out of use after it was pressed.
LEAVING_BOUND = 8.0
#: Whether the buffer gets the page's changes by itself; without the update thread a test re-renders it.
UPDATES_ARRIVE = (harness.ROOT / "source" / "linuxPlatform" / "vbufUpdates.py").is_file()
#: Seconds a busy page is left to change, and the share of one processor NVDA may use meanwhile; it
#: uses about a twelfth on realTicker.html.
BUSY_SECONDS = 5.0
BUSY_SHARE = 0.3
#: The transcript synthesizer's speech taking 10 ms a character, as a voice takes time.
TIMED_SPEECH = {"LINDA_TRANSCRIPT_MODE": "timed", "LINDA_TRANSCRIPT_MS_PER_CHAR": "10"}
#: The test hook's key, which does what the hook's command file says to the focused buffer.
HOOK_KEY = "Insert+control+shift+F9"
#: The hook's command file, beside the plugin.
HOOK_COMMAND = "browseHook.txt"

#: A global plugin for the test hooks, standing in for the update thread, which hands the buffer each
#: change and document event the engine saw. The command file holds one of:
#: rerender: render the document again and apply it as an update;
#: partial: mark the buffer as holding only the first part of its document;
#: events NAME...: hand the buffer those document events.
HOOK_PLUGIN = """
import os
import threading

import api
import globalPluginHandler
import queueHandler

COMMAND = os.path.join(os.path.dirname(__file__), "browseHook.txt")


def _rerender(buffer):
	from linuxPlatform import vbufEngine, vbufLib

	rendered = vbufEngine.render(buffer.busName, buffer.docPath, buffer.rootDocHandle)
	try:
		vbufLib.replaceSubtree(buffer.VBufHandle.value, buffer.rootDocHandle, buffer.rootID, rendered.stream)
	finally:
		rendered.stream.free()
	queueHandler.queueFunction(queueHandler.eventQueue, buffer.onEngineEvents, (), rendered.info)


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	def script_browseHook(self, gesture):
		buffer = api.getFocusObject().treeInterceptor
		if buffer is None or not buffer.VBufHandle:
			return
		with open(COMMAND) as f:
			command, *arguments = f.read().split()
		if command == "rerender":
			threading.Thread(target=_rerender, args=(buffer,), daemon=True).start()
		elif command == "partial":
			buffer.complete = False
		elif command == "events":
			buffer.onEngineEvents(tuple(arguments), {})

	__gestures = {"kb:NVDA+control+shift+f9": "browseHook"}
"""


@pytest.fixture
def desktop(tmp_path: Path) -> Iterator[DesktopSession]:
	with DesktopSession(tmp_path / "desktop") as session:
		yield session


def hooksDirectory(directory: Path) -> Path:
	"""A test hooks directory with the transcript synth and the hook plugin."""
	hooks = directory / "browseHooks"
	(hooks / "globalPlugins").mkdir(parents=True)
	(hooks / "synthDrivers").symlink_to(harness.HERE / "synthDrivers")
	(hooks / "globalPlugins" / "browseHook.py").write_text(HOOK_PLUGIN)
	return hooks


def hook(desktop: DesktopSession, command: str, *expected: str) -> None:
	"""Have the hook plugin carry out command on the focused buffer."""
	(desktop.directory / "browseHooks" / "globalPlugins" / HOOK_COMMAND).write_text(command)
	step(desktop, HOOK_KEY, *expected)


def expect(desktop: DesktopSession, *texts: str, since: int, timeout: float = 5) -> None:
	"""desktop.expect, read again when it met a transcript line the synth was still writing."""
	for _ in range(50):
		try:
			return desktop.expect(*texts, since=since, timeout=timeout)
		except json.JSONDecodeError:
			time.sleep(0.01)
	return desktop.expect(*texts, since=since, timeout=timeout)


def step(desktop: DesktopSession, chord: str, *expected: str, timeout: float = 5) -> None:
	mark = desktop.mark()
	desktop.press(chord)
	expect(desktop, *expected, since=mark, timeout=timeout)
	time.sleep(SETTLE)


def browse(desktop: DesktopSession, tmp_path: Path, page: str, title: str, *sayAll: str) -> Launch:
	"""Firefox on page, then NVDA, which builds the page's buffer and reads it from the top: the page's
	title, then the records sayAll names, the last of them the page's last line."""
	webSession.requireBrowseLibraries()
	webSession.startFirefox(desktop, page)
	webSession.waitForDocument(title)
	nvda = desktop.startNVDA(
		webSession.BROWSE_CONFIG,
		env={"LINDA_TEST_HOOKS_DIR": str(hooksDirectory(desktop.directory))},
	)
	nvda.waitForLog("Buffer rendered", BUFFER_BOUND)
	expect(desktop, title, *sayAll, since=0, timeout=BUFFER_BOUND)
	time.sleep(SETTLE)
	return nvda


def quit(desktop: DesktopSession, nvda: Launch) -> None:
	step(desktop, "Insert+q", "Exit Linda…")
	desktop.press("Return")
	nvda.waitForExit(10)
	assert nvda.process.returncode == 0, nvda.describe()
	nvda.assertClean(logNames=("nvda.log",))


def test_loadSaysAllThenReadsByLineCharacterAndWord(desktop: DesktopSession, tmp_path: Path):
	nvda = browse(
		desktop,
		tmp_path,
		"basic.html",
		"Basic page",
		"heading level 1 Basic page",
		"The first paragraph has link a link to the contact section on this page.",
		"content info landmark heading level 2 Contact",
		"Write to us.",
	)
	step(desktop, "control+Home", "heading level 1 Basic page")
	step(desktop, "Down", "The first paragraph has link a link to the contact section on this page.")
	step(desktop, "Up", "heading level 1 Basic page")
	step(desktop, "h", "main landmark Text heading level 2")
	step(desktop, "Down", "An emoji  grinning face  sits in this sentence.")
	step(desktop, "Right", "n")
	step(desktop, "control+Right", "emoji")
	# The emoji is two UTF-16 code units in the buffer, and one word.
	step(desktop, "control+Right", "grinning face")
	step(desktop, "control+Right", "sits")
	step(desktop, "control+Left", "grinning face")
	quit(desktop, nvda)


def test_quickNavigationAndRefresh(desktop: DesktopSession, tmp_path: Path):
	nvda = browse(desktop, tmp_path, "basic.html", "Basic page", "heading level 1 Basic page", "Write to us.")
	step(desktop, "control+Home", "heading level 1 Basic page")
	step(desktop, "p", "The first paragraph has link a link to the contact section on this page.")
	step(desktop, "p", "main landmark An emoji  grinning face  sits in this sentence.")
	step(desktop, "shift+p", "The first paragraph has link a link to the contact section on this page.")
	step(desktop, "shift+p", "no previous text paragraph")
	step(desktop, "control+Home", "heading level 1 Basic page")
	step(desktop, "h", "main landmark Text heading level 2")
	step(desktop, "shift+h", "Basic page heading level 1")
	step(desktop, "2", "main landmark Text heading level 2")
	step(desktop, "control+Home", "heading level 1 Basic page")
	step(desktop, "k", "a link to the contact section link")
	step(desktop, "k", "Pages navigation landmark list with 2 items The second page link")
	step(desktop, "shift+k", "a link to the contact section link")
	step(desktop, "u", "Pages navigation landmark list with 2 items The second page link")
	step(desktop, "v", "This page again visited link")
	step(desktop, "d", "main landmark…")
	step(desktop, "q", "block quote…")
	step(desktop, "s", "separator")
	step(desktop, "l", "list with 2 items bullet  First item")
	step(desktop, "i", "bullet  Second item")
	# The layout table before it is passed over.
	step(desktop, "t", "Prices table with 3 rows and 2 columns…")
	step(desktop, "e", "Your name edit has auto complete")
	step(desktop, "f", "clickable Subscribe check box not checked")
	step(desktop, "r", "Size grouping clickable Small radio button checked")
	step(desktop, "c", "Colour combo box collapsed Red")
	step(desktop, "shift+x", "clickable Subscribe check box not checked")
	step(desktop, "b", "Press me button")
	step(desktop, "g", "A small square graphic")
	step(desktop, "3", "Frame and application heading level 3")
	step(desktop, "m", "Inner frame frame Text inside the frame.")
	# An application's content is its own, as Gecko's buffer leaves it on Windows.
	step(desktop, "o", "Embedded application application")
	step(desktop, "h", "content info landmark Contact heading level 2")
	step(desktop, "h", "no next heading")
	step(desktop, "p", "Write to us.")
	step(desktop, "p", "no next text paragraph")
	step(desktop, "Insert+F5", "Refreshed")
	# While the rest of a page is still to come, a failed search says so, until the rest arrives.
	hook(desktop, "partial")
	desktop.press("control+End")
	time.sleep(SETTLE)
	step(desktop, "h", "Loading")
	hook(desktop, "events complete")
	step(desktop, "h", "no next heading")
	# A document Firefox replaced loses its buffer, and NVDA+Space makes a new one.
	hook(desktop, "events gone")
	step(desktop, "Insert+space", "Browse mode")
	step(desktop, "control+Home", "heading level 1 Basic page")
	quit(desktop, nvda)


def test_followingLinks(desktop: DesktopSession, tmp_path: Path):
	nvda = browse(desktop, tmp_path, "usable.html", "Usable page", "heading level 1 Welcome", "Write to us.")
	step(desktop, "control+Home", "heading level 1 Welcome")
	step(desktop, "k", "the news link")
	# Firefox moves its caret to the target, and the buffer follows.
	step(desktop, "Return", "heading level 2 News")
	step(desktop, "control+Home", "heading level 1 Welcome")
	# Firefox marks a link to a place on the page visited once it is followed.
	step(desktop, "k", "the news visited link")
	step(desktop, "k", "the second page link")
	mark = desktop.mark()
	step(
		desktop,
		"Return",
		"Second page",
		"heading level 1 Second page",
		"You followed the link.",
		timeout=PAGE_BOUND,
	)
	# The link going away with its page is not news.
	assert "unavailable" not in desktop.spokenSince(mark), desktop.spokenSince(mark)
	# Firefox gives the focus back to the link followed, and reading starts there.
	step(desktop, "alt+Left", "Usable page", "visited link the second page…", timeout=PAGE_BOUND)
	quit(desktop, nvda)


def test_statesLostAfterThePageWentAreNotNews(desktop: DesktopSession, tmp_path: Path):
	"""Firefox may tell that the link followed lost its states only once the page's buffer, which says
	nothing of that, is gone. Here each button goes out of use four seconds after it is pressed."""
	nvda = browse(
		desktop, tmp_path, "leaving.html", "Leaving page", "heading level 1 Leaving", "button Second"
	)
	step(desktop, "control+Home", "heading level 1 Leaving")
	step(desktop, "Tab", "First button")
	# On a page that stays, it is news.
	mark = desktop.mark()
	desktop.press("Return")
	expect(desktop, "unavailable", since=mark, timeout=LEAVING_BOUND)
	time.sleep(SETTLE)
	step(desktop, "Tab", "Second button")
	mark = desktop.mark()
	desktop.press("Return")
	hook(desktop, "events gone")
	time.sleep(LEAVING_BOUND)
	assert "unavailable" not in desktop.spokenSince(mark), desktop.spokenSince(mark)
	quit(desktop, nvda)


def test_focusMode(desktop: DesktopSession, tmp_path: Path):
	nvda = browse(desktop, tmp_path, "usable.html", "Usable page", "heading level 1 Welcome", "Write to us.")
	step(desktop, "control+Home", "heading level 1 Welcome")
	step(desktop, "e", "Your name edit has auto complete")
	step(desktop, "Return", "Focus mode")
	mark = desktop.mark()
	desktop.typeText("Bob")
	expect(desktop, "B", "o", "b", since=mark)
	time.sleep(SETTLE)
	step(desktop, "Escape", "Browse mode")
	step(desktop, "Insert+space", "Focus mode")
	step(desktop, "Insert+space", "Browse mode")
	quit(desktop, nvda)


def test_find(desktop: DesktopSession, tmp_path: Path):
	nvda = browse(desktop, tmp_path, "usable.html", "Usable page", "heading level 1 Welcome", "Write to us.")
	step(desktop, "control+Home", "heading level 1 Welcome")
	step(desktop, "Insert+control+f", "Find dialog", "Type the text you wish to find…")
	mark = desktop.mark()
	desktop.typeText("Contact")
	expect(desktop, "C", "o", "n", "t", "a", "c", "t", since=mark)
	# Return pressed while the dialog still echoes the last letter can leave its modal loop running.
	time.sleep(SETTLE)
	mark = desktop.mark()
	desktop.press("Return")
	expect(desktop, "heading level 2 Contact", since=mark, timeout=PAGE_BOUND)
	time.sleep(SETTLE)
	step(desktop, "Down", "Write to us.")
	step(desktop, "control+Home", "heading level 1 Welcome")
	step(desktop, "Insert+F3", "heading level 2 Contact")
	# NVDA's exit dialog does not take the keyboard from Firefox once NVDA's find dialog has been
	# used, so NVDA is asked to exit as the session's end asks it. The find dialog also makes GTK
	# complain on standard error that it was made modal without a window.
	nvda.process.terminate()
	nvda.waitForExit(10)
	assert nvda.process.returncode == 0, nvda.describe()
	nvda.assertClean(ignoring={"stderr"}, logNames=("nvda.log",))


def startFirst(desktop: DesktopSession) -> Launch:
	"""NVDA, started before any Firefox, as on a desktop where it is the screen reader."""
	webSession.requireBrowseLibraries()
	nvda = desktop.startNVDA(webSession.BROWSE_CONFIG)
	nvda.waitForLog("NVDA initialized", BUFFER_BOUND)
	return nvda


def test_pageStillLoadingIsReadWhole(desktop: DesktopSession):
	# Firefox focuses the page while it holds only its first line; reading waits for the rest.
	nvda = startFirst(desktop)
	with webSession.servePages() as pages:
		webSession.startFirefox(desktop, pages.url("realSlow.html"))
		expect(
			desktop,
			"Slow page…",
			"link Skip to the content",
			"main landmark heading level 1 Arrived late",
			"The last paragraph of the slow page.",
			since=0,
			timeout=BUFFER_BOUND,
		)
		time.sleep(SETTLE)
		# What the page adds as it loads goes into the document's text, which is not typing.
		echoed = [text for text in desktop.spokenSince(0) if "\ufffc" in text]
		assert not echoed, f"the loading page was echoed as typed: {desktop.spokenSince(0)}"
		quit(desktop, nvda)


def test_fieldBuiltAgainWhenFocusedIsInFocusMode(desktop: DesktopSession):
	# The focus moves to a box the buffer does not hold until the update after it; Escape must still
	# reach browse mode rather than the page.
	nvda = startFirst(desktop)
	webSession.startFirefox(desktop, "realSearchBox.html")
	expect(desktop, "Search box page…", "The search box is built again…", since=0, timeout=BUFFER_BOUND)
	time.sleep(SETTLE)
	step(desktop, "control+Home", "banner landmark search landmark Search the site edit…")
	step(desktop, "Return", "Focus mode", "Search the site combo box…")
	step(desktop, "Escape", "Browse mode")
	step(desktop, "Down", "main landmark…")
	quit(desktop, nvda)


def processorSeconds(pid: int) -> float:
	"""The processor time process pid has used so far, user and system."""
	fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
	return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")


def test_busyPageKeepsThePlaceAtAModestCost(desktop: DesktopSession):
	# A clock, a carousel and a feed change the top of the page thirteen times a second.
	nvda = startFirst(desktop)
	webSession.startFirefox(desktop, "realTicker.html")
	expect(desktop, "Ticker page…", "The last paragraph of the ticker page.", since=0, timeout=BUFFER_BOUND)
	time.sleep(SETTLE)
	step(desktop, "control+Home", "banner landmark Time now:…")
	step(desktop, "h", "main landmark Ticker page heading level 1")
	step(desktop, "Down", "The first paragraph stays where it is.")
	step(desktop, "Down", "The second paragraph stays where it is.")
	time.sleep(BUSY_SECONDS)
	step(desktop, "Up", "The first paragraph stays where it is.")
	before = processorSeconds(nvda.process.pid)
	time.sleep(BUSY_SECONDS)
	share = (processorSeconds(nvda.process.pid) - before) / BUSY_SECONDS
	assert share < BUSY_SHARE, f"NVDA used {share:.0%} of a processor on a page that keeps changing"
	quit(desktop, nvda)


def test_sayAllKeepsItsPlaceAsThePageChangesAboveIt(desktop: DesktopSession):
	# Headlines above the article grow and shrink while say all reads it, which moves every line
	# after them in the buffer; speech that takes time lets the page change between lines.
	webSession.requireBrowseLibraries()
	nvda = desktop.startNVDA(webSession.BROWSE_CONFIG, env=TIMED_SPEECH)
	nvda.waitForLog("NVDA initialized", BUFFER_BOUND)
	webSession.startFirefox(desktop, "realSayAll.html")
	paragraphs = [f"Paragraph {n} is read whole." for n in ("one", "two", "three", "four", "five", "six")]
	expect(desktop, "Say all page…", *paragraphs, since=0, timeout=BUFFER_BOUND)
	time.sleep(SETTLE)
	step(desktop, "Control_L")
	step(desktop, "control+Home", "banner landmark…")
	step(desktop, "h", "main landmark Say all page heading level 1")
	mark = desktop.mark()
	desktop.press("Insert+Down")
	expect(desktop, *paragraphs, since=mark, timeout=PAGE_BOUND)
	step(desktop, "Control_L")
	quit(desktop, nvda)


def test_dialogOverThePageIsReadInBrowseMode(desktop: DesktopSession):
	# As on Windows, a dialog on a page gets a buffer of its own, which keeps reading inside it.
	nvda = startFirst(desktop)
	webSession.startFirefox(desktop, "realDialog.html")
	expect(desktop, "Consent page…", "Reject all button", since=0, timeout=BUFFER_BOUND)
	time.sleep(SETTLE)
	step(desktop, "control+Home", "heading level 2 Before you continue")
	step(desktop, "Down", "We use cookies to keep the site working.")
	step(desktop, "control+End", "button Reject all button Accept all")
	step(desktop, "Tab", "Accept all button")
	# Answered, the dialog leaves the page, whose own buffer takes the focus.
	step(desktop, "Return", "main landmark Video site heading level 1…")
	step(desktop, "Down", "The videos would be here.")
	quit(desktop, nvda)


def test_unfocusedWebDialogDoesNotStealFocusOnLoadOrReload(desktop: DesktopSession, tmp_path: Path):
	"""Firefox fires window:activate on an in-page ARIA <div role='dialog'> even when focus never
	enters it (GitHub #119); focus must stay in the outer document on initial load and after reload."""
	page = tmp_path / "unfocusedDialog.html"
	page.write_text(
		"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>Unfocused dialog page</title></head>
<body>
<p>This webpage contains a dialog</p>
<div role="dialog">
	<h2>Inside dialog heading</h2>
	<ul><li>First</li><li>Second</li></ul>
</div>
</body>
</html>
""",
		encoding="utf-8",
	)
	nvda = startFirst(desktop)
	webSession.startFirefox(desktop, str(page))
	expect(desktop, "Unfocused dialog page", "This webpage contains a dialog", since=0, timeout=BUFFER_BOUND)
	time.sleep(SETTLE)
	assert not any("Inside dialog heading" in text for text in desktop.spokenSince(0)), desktop.spokenSince(0)
	for _ in range(2):
		mark = desktop.mark()
		desktop.press("ctrl+r")
		expect(
			desktop,
			"Unfocused dialog page",
			"This webpage contains a dialog",
			since=mark,
			timeout=BUFFER_BOUND,
		)
		time.sleep(SETTLE)
		spoken = desktop.spokenSince(mark)
		assert not any("Inside dialog heading" in text for text in spoken), spoken
	quit(desktop, nvda)


def test_pageThatChanges(desktop: DesktopSession, tmp_path: Path):
	nvda = browse(
		desktop,
		tmp_path,
		"dynamic.html",
		"Dynamic page",
		"heading level 1 Dynamic page",
		"Tail paragraph.",
	)
	step(desktop, "control+Home", "heading level 1 Dynamic page")
	step(desktop, "b", "Add paragraph button")
	desktop.press("Return")
	time.sleep(SETTLE)
	if not UPDATES_ARRIVE:
		hook(desktop, "rerender", "button Add paragraph")
	step(desktop, "Down", "Added paragraph 1 with link a new link dot")
	quit(desktop, nvda)


#: Makes every render fail as the engine fails on a document it cannot reach.
FAILING_ENGINE_PLUGIN = """
import globalPluginHandler
from linuxPlatform import vbufEngine


def _render(busName, docPath, docHandle, **kwargs):
	raise RuntimeError(f"the engine could not render {busName} {docPath}: refused by the test")


vbufEngine.render = _render


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	pass
"""


def test_spanWithTitleDoesNotHideItsChildLink(desktop: DesktopSession, tmp_path: Path):
	"""An inline span with a title attribute renders its child link and text rather than replacing
	them with its title, and Tabbing onto the link keeps browse mode working (issue 72)."""
	nvda = browse(
		desktop,
		tmp_path,
		"spanTitleLink.html",
		"Span title with link",
		"heading level 1 Span title with link test",
		"After.",
	)
	step(desktop, "control+Home", "heading level 1 Span title with link test")
	step(desktop, "Down", "link Info")
	step(desktop, "Down", "Plain text")
	step(desktop, "Down", "empty title")
	step(desktop, "control+Home", "heading level 1 Span title with link test")
	step(desktop, "Tab", "Info link link title")
	# Browse mode stays on the link and keeps moving by line.
	step(desktop, "Down", "Plain text")
	quit(desktop, nvda)


def test_aDocumentTheEngineCannotRenderIsReadWithoutBrowseMode(desktop: DesktopSession, tmp_path: Path):
	webSession.requireBrowseLibraries()
	hooks = hooksDirectory(desktop.directory)
	(hooks / "globalPlugins" / "failingEngine.py").write_text(FAILING_ENGINE_PLUGIN)
	webSession.startFirefox(desktop, "basic.html")
	webSession.waitForDocument("Basic page")
	nvda = desktop.startNVDA(webSession.BROWSE_CONFIG, env={"LINDA_TEST_HOOKS_DIR": str(hooks)})
	expect(desktop, "No browse mode for this document", since=0, timeout=BUFFER_BOUND)
	time.sleep(SETTLE)
	# Focus mode reads the document's own objects, and browse mode is not offered again.
	step(desktop, "Tab", "a link to the contact section link")
	mark = desktop.mark()
	desktop.press("Insert+space")
	time.sleep(SETTLE)
	step(desktop, "Tab", "The second page link")
	assert not [text for text in desktop.spokenSince(mark) if "browse mode" in text.lower()]
	assert desktop.nvda.spokenTexts().count("No browse mode for this document") == 1
	quit(desktop, nvda)
	log = (nvda.directory / "nvda.log").read_text()
	assert log.count("The engine could not render the document") == 1, log
	assert "Traceback" not in log
