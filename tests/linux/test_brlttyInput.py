"""Unit tests for Linux braille text injection (sendChars) and BRLTTY braille keyboard input.

Run under the rig:
	nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_brlttyInput.py
"""

from pathlib import Path

import harness

PRELUDE = r"""
import types
import NVDAHelper  # noqa: F401
import languageHandler

languageHandler.setLanguage("en")
"""


def _run(tmp_path: Path, body: str):
	done = harness.runChild(tmp_path, PRELUDE + body, timeout=60)
	assert done.error is None, f"{done.error}\n{done.stderr[-4000:]}"
	return done.value


def test_sendCharsInjectsKeysWithModifiersCapsLockAndAltGr(tmp_path: Path):
	"""inputHook.sendChars maps ASCII, whitespace, CapsLock inversion, and AltGr via the key source."""
	value = _run(
		tmp_path,
		r"""
import api
import config
import eventHandler
import keyboardHandler
from braille.input.inputHandler import BrailleInputHandler
from linuxPlatform import inputHook

config.conf = config.ConfigManager()
events = []
capsOn = False

class FakeSource:
	canSend = True

	def __init__(self):
		self.injected = []

	def vkForChar(self, ch):
		table = {
			"a": (0, ord("A")),
			"A": (1, ord("A")),
			"!": (1, ord("1")),
			"€": (6, ord("E")),
			"£": (7, ord("3")),
		}
		if ch not in table:
			raise LookupError(ch)
		return table[ch]

	def keyState(self, vk):
		if vk == inputHook.VK_CAPITAL:
			return 1 if capsOn else 0
		return 0

	def inject(self, vk, scan, extended, isUp):
		self.injected.append((vk, extended, isUp))

source = FakeSource()
oldSource = inputHook._source
inputHook._source = source
try:
	# Plain ASCII + shifted + space + tab + newline + AltGr + Shift+AltGr.
	assert inputHook.sendChars("aA !\t\r\n€£") is True
	plainInjected = list(source.injected)
	source.injected.clear()

	# With CapsLock ON: 'a' needs Shift to come out lowercase, 'A' drops Shift, '!' keeps Shift.
	capsOn = True
	assert inputHook.sendChars("aA!") is True
	capsInjected = list(source.injected)
	source.injected.clear()

	# BrailleInputHandler.sendChars sends via inputHook and queues typedCharacter events.
	capsOn = False
	import globalVars
	fakeFocus = types.SimpleNamespace(name="entry")
	oldFocus = globalVars.focusObject
	globalVars.focusObject = fakeFocus
	origQueue = eventHandler.queueEvent
	eventHandler.queueEvent = lambda name, obj, **kw: events.append((name, obj, kw))
	try:
		handler = object.__new__(BrailleInputHandler)
		handler.sendChars("a ")
	finally:
		eventHandler.queueEvent = origQueue
		globalVars.focusObject = oldFocus
finally:
	inputHook._source = oldSource

result = (plainInjected, capsInjected, [(n, kw) for n, _o, kw in events])
""",
	)
	plainInjected, capsInjected, events = value
	lshift = 0xA0
	rmenu = 0xA5
	assert [tuple(x) for x in plainInjected] == [
		# 'a'
		(ord("A"), False, False),
		(ord("A"), False, True),
		# 'A'
		(lshift, False, False),
		(ord("A"), False, False),
		(ord("A"), False, True),
		(lshift, False, True),
		# ' '
		(0x20, False, False),
		(0x20, False, True),
		# '!'
		(lshift, False, False),
		(ord("1"), False, False),
		(ord("1"), False, True),
		(lshift, False, True),
		# '\t'
		(0x09, False, False),
		(0x09, False, True),
		# '\r\n' normalized to single Return
		(0x0D, False, False),
		(0x0D, False, True),
		# '€' (AltGr)
		(rmenu, True, False),
		(ord("E"), False, False),
		(ord("E"), False, True),
		(rmenu, True, True),
		# '£' (Shift + AltGr)
		(rmenu, True, False),
		(lshift, False, False),
		(ord("3"), False, False),
		(ord("3"), False, True),
		(lshift, False, True),
		(rmenu, True, True),
	]
	assert [tuple(x) for x in capsInjected] == [
		# 'a' with CapsLock -> Shift+A
		(lshift, False, False),
		(ord("A"), False, False),
		(ord("A"), False, True),
		(lshift, False, True),
		# 'A' with CapsLock -> plain A
		(ord("A"), False, False),
		(ord("A"), False, True),
		# '!' with CapsLock -> still Shift+1
		(lshift, False, False),
		(ord("1"), False, False),
		(ord("1"), False, True),
		(lshift, False, True),
	]
	assert [tuple(x) for x in events] == [
		("typedCharacter", {"ch": "a"}),
		("typedCharacter", {"ch": " "}),
	]


def test_sendCharsAtSpiFallbackAndSyntheticEchoSuppression(tmp_path: Path):
	"""Non-layout Unicode and canSend=False fall back to AT-SPI EditableText, and synthetic sends do not
	double-echo via typedChars.handleTextChange."""
	value = _run(
		tmp_path,
		r"""
import eventHandler
import globalVars
from linuxPlatform import inputHook
from linuxPlatform.atspi import handler as atspiHandler, typedChars
from linuxPlatform.atspi.client import Node

calls = []
caretPos = 2

class FakeClient:
	def __init__(self, selection=None):
		self.selection = selection

	def selections(self, node):
		return [self.selection] if self.selection else []

	def deleteText(self, node, start, end):
		global caretPos
		calls.append(("delete", start, end))
		caretPos = start
		return True

	def caretOffset(self, node):
		return caretPos

	def insertText(self, node, pos, text):
		calls.append(("insert", pos, text))
		return True

	def setCaretOffset(self, node, pos):
		global caretPos
		calls.append(("caret", pos))
		caretPos = pos
		return True

class NonUnicodeSource:
	canSend = True

	def __init__(self):
		self.injected = []

	def vkForChar(self, ch):
		if ch.isascii() and ch.isalpha():
			return (int(ch.isupper()), ord(ch.upper()))
		raise LookupError(ch)

	def inject(self, vk, scan, extended, isUp):
		self.injected.append((vk, extended, isUp))

class WaylandNoSendSource:
	canSend = False

node = Node(":1.50", "/entry", None)
focus = types.SimpleNamespace(
	node=node,
	atspiInterfaces=frozenset({"Accessible", "Text", "EditableText"}),
	isProtected=False,
	atspiRole="entry",
	role=None,
)
oldFocus = globalVars.focusObject
globalVars.focusObject = focus
eventHandler.lastQueuedFocusObject = focus

oldSource = inputHook._source
oldClient = atspiHandler.client
oldSaid = inputHook._saidCannotSend
oldLastKey = inputHook._lastKeyDown
queuedEchoes = []
oldQueueEcho = typedChars._queueEcho
typedChars._queueEcho = lambda interrupt, fn: queuedEchoes.append(interrupt)
try:
	# 1. Mixed string with non-layout character ("—") inserts atomically via AT-SPI EditableText
	#    rather than racing async XTEST against sync D-Bus.
	src = NonUnicodeSource()
	inputHook._source = src
	atspiHandler.client = lambda: FakeClient(selection=(1, 4))
	assert inputHook.sendChars("a—b") is True
	assert src.injected == []
	firstCalls = list(calls)
	calls.clear()

	# 2. Immediately following AT-SPI text-changed:insert without a physical key press does not echo.
	inputHook._lastKeyDown = None
	typedChars.handleTextChange(focus, "insert", 1, 1, "a")
	echoesAfterSynthetic = len(queuedEchoes)

	# 3. Wayland without linda-keyd (canSend=False) uses AT-SPI EditableText cleanly without warning.
	caretPos = 5
	inputHook._source = WaylandNoSendSource()
	inputHook._saidCannotSend = False
	atspiHandler.client = lambda: FakeClient()
	assert inputHook.sendChars("hello ") is True
	waylandCalls = list(calls)
	saidOnFallback = inputHook._saidCannotSend
finally:
	globalVars.focusObject = oldFocus
	inputHook._source = oldSource
	atspiHandler.client = oldClient
	inputHook._saidCannotSend = oldSaid
	inputHook._lastKeyDown = oldLastKey
	typedChars._queueEcho = oldQueueEcho

result = (firstCalls, echoesAfterSynthetic, waylandCalls, saidOnFallback)
""",
	)
	firstCalls, echoesAfterSynthetic, waylandCalls, saidOnFallback = value
	assert [tuple(x) for x in firstCalls] == [
		("delete", 1, 4),
		("insert", 1, "a—b"),
		("caret", 4),
	]
	assert echoesAfterSynthetic == 0
	assert [tuple(x) for x in waylandCalls] == [
		("insert", 5, "hello "),
		("caret", 11),
	]
	assert saidOnFallback is False
