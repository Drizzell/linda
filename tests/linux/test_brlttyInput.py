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

	def textLength(self, node, text):
		# A GTK field's, which counts characters.
		return len(text)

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


def test_brlttyKeyConfigurationAndBrailleInputGestures(tmp_path: Path):
	"""brltty driver accepts PASSDOTS + Backspace/Enter, maps them to BrailleInputGesture, handles
	modifier flags, and leaves ordinary BRLTTY navigation commands unchanged."""
	value = _run(
		tmp_path,
		r"""
import brlapi
import braille.input
import braille.input.constants as brailleInputConstants
import config
import inputCore
from brailleDisplayDrivers import brltty as brlttyDriver

config.conf = config.ConfigManager()

class FakeConnection:
	def __init__(self):
		self.calls = []

	def ignoreKeys(self, rangeType, keys):
		self.calls.append(("ignore", rangeType, list(keys)))

	def acceptKeys(self, rangeType, keys):
		self.calls.append(("accept", rangeType, list(keys)))

con = FakeConnection()
brlttyDriver._configureKeys(con)

executed = []
emulated = []

class FakeManager:
	isInputHelpActive = False

	def executeGesture(self, gesture):
		executed.append((
			gesture.id,
			gesture.dots,
			gesture.space,
			list(gesture.identifiers),
			gesture.displayName,
			sorted(braille.input.handler.currentModifiers),
		))

	def emulateGesture(self, gesture):
		emulated.append(gesture.identifiers[0])

class FakeInputHandler:
	def __init__(self):
		self.bufferBraille = []
		self.currentModifiers = set()
		self.translatedCount = 0

	def translate(self):
		self.translatedCount += 1
		self.bufferBraille.clear()

driver = object.__new__(brlttyDriver.BrailleDisplayDriver)
driver._link = types.SimpleNamespace(driverName="cb")

oldManager = inputCore.manager
oldHandler = braille.input.handler
fakeHandler = FakeInputHandler()
inputCore.manager = FakeManager()
braille.input.handler = fakeHandler
try:
	# 1. Plain dots ("en" = dots 2-6).
	driver._onKeyPress(
		brlapi.expandKeyCode(
			brlapi.KEY_TYPE_CMD | brlapi.KEY_CMD_PASSDOTS | brlapi.DOT2 | brlapi.DOT6
		)
	)
	# 2. Space bar alone (PASSDOTS with argument 0).
	driver._onKeyPress(brlapi.expandKeyCode(brlapi.KEY_TYPE_CMD | brlapi.KEY_CMD_PASSDOTS))
	# 3. Chord with DOTC + dot1.
	driver._onKeyPress(
		brlapi.expandKeyCode(
			brlapi.KEY_TYPE_CMD | brlapi.KEY_CMD_PASSDOTS | brlapi.DOTC | brlapi.DOT1
		)
	)
	# 4. Backspace (Dot7) and Enter (Dot8) as KEY_TYPE_SYM with no modifiers.
	driver._onKeyPress(brlapi.expandKeyCode(brlapi.KEY_TYPE_SYM | brlapi.KEY_SYM_BACKSPACE))
	driver._onKeyPress(brlapi.expandKeyCode(brlapi.KEY_TYPE_SYM | brlapi.KEY_SYM_LINEFEED))
	# 5. Modified PASSDOTS (Control + dot1) flushes buffered braille, applies transient control, and cleans up.
	braille.input.handler.bufferBraille = [brlapi.DOT2 | brlapi.DOT6]
	driver._onKeyPress(
		brlapi.expandKeyCode(
			brlapi.KEY_TYPE_CMD
			| brlapi.KEY_CMD_PASSDOTS
			| brlapi.DOT1
			| (brlttyDriver._BRLAPI_FLAG_CONTROL << brlapi.KEY_FLAGS_SHIFT)
		)
	)
	modsAfterModified = sorted(braille.input.handler.currentModifiers)
	# 6. Modified Backspace (Control + Backspace) and Shift + Enter emulate keyboard chords.
	braille.input.handler.bufferBraille = [brlapi.DOT1]
	driver._onKeyPress(
		brlapi.expandKeyCode(
			brlapi.KEY_TYPE_SYM
			| brlapi.KEY_SYM_BACKSPACE
			| (brlttyDriver._BRLAPI_FLAG_CONTROL << brlapi.KEY_FLAGS_SHIFT)
		)
	)
	driver._onKeyPress(
		brlapi.expandKeyCode(
			brlapi.KEY_TYPE_SYM
			| brlapi.KEY_SYM_LINEFEED
			| (brlttyDriver._BRLAPI_FLAG_SHIFT << brlapi.KEY_FLAGS_SHIFT)
		)
	)
	# 7. Ordinary navigation command (FWINLT) keeps pure BrailleDisplayGesture behavior.
	driver._onKeyPress(brlapi.expandKeyCode(brlapi.KEY_TYPE_CMD | brlapi.KEY_CMD_FWINLT))
finally:
	inputCore.manager = oldManager
	braille.input.handler = oldHandler

result = (con.calls, executed, emulated, fakeHandler.translatedCount, modsAfterModified)
""",
	)
	conCalls, executed, emulated, translatedCount, modsAfterModified = value
	assert len(conCalls) == 3
	assert conCalls[0][0] == "ignore"
	assert conCalls[1][0] == "accept"
	assert conCalls[2][0] == "accept"
	# 1. Plain dots 2-6
	assert executed[0][0] == "passdots"
	assert executed[0][1] == (0x02 | 0x20)
	assert executed[0][2] is False
	assert "bk:dots" in executed[0][3]
	assert executed[0][4] == "dot 2 6"
	# 2. Space alone
	assert executed[1][1] == 0
	assert executed[1][2] is True
	assert "bk:dots" in executed[1][3]
	assert executed[1][4] == "space"
	# 3. Space + dot1 chord
	assert executed[2][1] == 0x01
	assert executed[2][2] is True
	assert "bk:dot1+space" in executed[2][3]
	assert "bk:dots+space" in executed[2][3]
	# 4. Backspace -> DOT7, Enter -> DOT8
	assert executed[3][0] == "backspace"
	assert executed[3][1] == 0x40
	assert "bk:dot7" in executed[3][3]
	assert executed[4][0] == "enter"
	assert executed[4][1] == 0x80
	assert "bk:dot8" in executed[4][3]
	# 5. Modified PASSDOTS had control active during executeGesture and cleaned up afterward.
	assert executed[5][1] == 0x01
	assert executed[5][5] == ["control"]
	assert modsAfterModified == []
	# 6. Modified Backspace and Enter emulated keyboard gestures and flushed pending buffer.
	assert translatedCount == 2
	assert len(emulated) == 2
	assert "backspace" in emulated[0] and "control" in emulated[0]
	assert "enter" in emulated[1] and "shift" in emulated[1]
	# 7. Ordinary FWINLT has no bk:* identifiers and dots=0, space=False.
	assert executed[6][0] == "fwinlt"
	assert executed[6][1] == 0
	assert executed[6][2] is False
	assert all(not ident.startswith("bk:") for ident in executed[6][3])
	assert "br(brltty):fwinlt" in executed[6][3]
