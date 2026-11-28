"""A page that is editable as a whole in Firefox, as the body of a message Thunderbird composes is:
the document itself has the focus and the caret, and holds a paragraph for each paragraph typed, each
an embedded object character in the document's own text. NVDA reads its paragraphs as one text, as it
reads an editable document on Windows, so that the arrows read the line and the character they come to.

LINDA_RIG_WM=marco nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_firefoxEditableDocument.py
"""

import time
from collections.abc import Iterator

import pytest
import webSession
from desktopSession import DesktopSession
from test_browseUsable import EXIT_BOUND, SETTLE, STARTUP_BOUND, TIMED_SPEECH, Session, step

#: What the document says of itself as it takes the focus, before its current line.
DOCUMENT = "Message body fixture document multi line editable"
#: The page's paragraphs, the second empty.
LINES = ("Hello Dan,", "blank", "The meeting moved to Friday.", "Thanks")
#: What stands in an object's text for each object inside it, which must never be spoken.
EMBEDDED_OBJECT = "\N{OBJECT REPLACEMENT CHARACTER}"


@pytest.fixture(scope="module")
def session(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Session]:
	webSession.requireBrowseLibraries()
	directory = tmp_path_factory.mktemp("editableDocument")
	with DesktopSession(directory / "desktop") as desktop:
		nvda = desktop.startNVDA(webSession.BROWSE_CONFIG, env=TIMED_SPEECH)
		nvda.waitForLog("NVDA initialized", STARTUP_BOUND)
		firefox = webSession.startFirefox(desktop, "messageBody.html")
		yield Session(desktop, nvda, firefox, directory)


def test_theDocumentTakesTheFocus(session: Session):
	# Firefox may still be building the page's objects as the document takes the focus, and the text
	# read then is what it has built.
	session.desktop.expect(f"{DOCUMENT}\N{HORIZONTAL ELLIPSIS}", since=0, timeout=STARTUP_BOUND)
	time.sleep(1 + SETTLE)
	# Once built, it says its name, its role and the line the caret is on, not the characters standing
	# for its paragraphs.
	step(session, "Insert+Tab", f"Message body fixture document focused multi line editable {LINES[0]}")


def test_upAndDownReadEachLine(session: Session):
	for line in LINES[1:]:
		step(session, "Down", line)
	for line in reversed(LINES[:-1]):
		step(session, "Up", line)


def test_leftAndRightReadEachCharacter(session: Session):
	step(session, "Right", "e")
	step(session, "Right", "l")
	step(session, "Left", "e")
	step(session, "Home", "H")


def test_noEmbeddedObjectCharacterIsSpoken(session: Session):
	assert not [text for text in session.desktop.spokenSince(0) if EMBEDDED_OBJECT in text]


def test_exitIsClean(session: Session):
	step(session, "Insert+q", "Exit Linda\N{HORIZONTAL ELLIPSIS}")
	session.desktop.press("Return")
	session.nvda.waitForExit(EXIT_BOUND)
	assert session.nvda.process.returncode == 0, session.nvda.describe()
	session.nvda.assertClean(logNames=("nvda.log",))
