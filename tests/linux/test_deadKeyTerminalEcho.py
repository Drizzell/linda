"""Characters typed with a dead key into a terminal.

A dead key, as the caron of the Czech layout, types nothing by itself; the key after it types its
letter with the accent on it, as ť after t. The key tells only its own letter, and a terminal's
insert had to be that letter to be spoken, so ť and š typed that way never were. Typed first at a
prompt, VTE inserts the blanks the prompt ends in together with the character, as "\xa0 ť".

	nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_deadKeyTerminalEcho.py
"""

from pathlib import Path

import harness

PRELUDE = r"""
import time
import types
import NVDAHelper  # noqa: F401
import languageHandler

languageHandler.setLanguage("en")
import api
import config
import controlTypes
import eventHandler
from config.configFlags import TypingEcho
from linuxPlatform import inputHook
from linuxPlatform.atspi import handler as atspiHandler
from linuxPlatform.atspi import typedChars
from linuxPlatform.atspi.client import Node

spoken = []
eventHandler.executeEvent = lambda name, obj, **kw: spoken.append(kw.get("ch"))
typedChars._queueEcho = lambda interrupt, speak: speak()
typedChars._layoutCheck = None
typedChars._layoutUsesInputMethod = lambda: False
atspiHandler.client = lambda: types.SimpleNamespace(role=lambda node: "terminal")
config.conf = {
	"keyboard": {
		"speakTypedCharacters": TypingEcho.ALWAYS.value,
		"speakTypedWords": TypingEcho.OFF.value,
		"speechInterruptForCharacters": False,
	},
}
api.isTypingProtected = lambda: False
focus = types.SimpleNamespace(
	node=Node(":1.9", "/terminal", None),
	role=controlTypes.Role.TERMINAL,
	atspiRole="terminal",
	atspiStates=set(),
	states=set(),
	isProtected=False,
	toolkit="gtk",
	echoesDeletion=False,
)
api.getFocusObject = lambda: focus
eventHandler.lastQueuedFocusObject = focus
last = [None]
inputHook.lastKeyDown = lambda: last[0]


# A key that went down just now, typing text: the letter of its key, not the accent a dead key adds.
def press(text):
	key = types.SimpleNamespace(
		text=text, time=time.monotonic(), typing=bool(text), reachedApplication=True, vkCode=0x41
	)
	inputHook.deliveringKey = lambda: key
	typedChars._noteTypingKey(True)
	last[0] = key
	return key


def insert(text):
	typedChars.handleTextChange(focus, "insert", 0, len(text), text)


def replace(removed, inserted):
	typedChars.handleTextChange(focus, "delete", 0, len(removed), removed)
	typedChars.handleTextChange(focus, "insert", 0, len(inserted), inserted)
"""


def _run(tmp_path: Path, body: str) -> list:
	done = harness.runChild(tmp_path, PRELUDE + body, timeout=60)
	done.assertClean()
	return done.value


def test_accentedLetterOfTheKeyIsSpoken(tmp_path: Path):
	"""ť after t, Š after S, á after a: each is spoken as the character typed."""
	value = _run(
		tmp_path,
		r"""
for letter, typed in (("t", "ť"), ("S", "Š"), ("a", "á")):
	press(letter)
	insert(typed)
result = spoken
""",
	)
	assert value == ["ť", "Š", "á"]


def test_accentedLetterFirstAtAPrompt(tmp_path: Path):
	"""Typed first at a prompt, the insert carries the prompt's blanks before it: the character alone
	is spoken, as a plain letter there is."""
	value = _run(
		tmp_path,
		r"""
press("t")
insert("\xa0 ť")
press("t")
insert("\xa0 t")
result = spoken
""",
	)
	assert value == ["ť", "t"]


def test_accentedLetterInAChangedLine(tmp_path: Path):
	"""VTE reports a changed line as what it removed and what replaced it: the accented letter added to
	it is spoken."""
	value = _run(
		tmp_path,
		r"""
press("s")
replace("$ ab", "$ abš")
result = spoken
""",
	)
	assert value == ["š"]


def test_otherAccentedTextIsNotSpoken(tmp_path: Path):
	"""What the key did not type is not spoken: another letter with an accent, the key's letter in the
	other case, the accent and the letter both inserted, or the character after other text."""
	value = _run(
		tmp_path,
		r"""
for letter, typed in (("s", "ť"), ("t", "Ť"), ("š", "´š"), ("t", "x ť"), ("t", "ťt")):
	press(letter)
	insert(typed)
result = spoken
""",
	)
	assert value == []
