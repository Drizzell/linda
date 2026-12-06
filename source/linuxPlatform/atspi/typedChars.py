"""Typed characters, learnt from the text an application inserts into the focus.

On Windows NVDA's in-process hook tells it each character a key typed. Here the application's own
text-changed signal carries it: one character inserted into the focus just after a key that types
text is the typed character, and NVDA's typedCharacter event speaks it, as it speaks one on Windows.
Likewise what Backspace or Delete removed from the focus is what the focus's echoDeletion speaks.

The text of a password field never passes through here: the caller gives None for it, and Qt sends
the real characters even so. A character inserted into a protected field is NVDA's protected
character, whatever the field holds.
"""

import ctypes
import threading
import time
import unicodedata
from collections import deque
from collections.abc import Callable
from difflib import SequenceMatcher
from typing import Literal, NamedTuple

import inputCore
import textUtils
from speech.extensions import pre_speech, speechCanceled

from .textSource import toolkitOf, unitFor

#: Seconds after a key goes down within which an insert counts as what it typed.
TYPING_WINDOW = 0.5
#: Seconds after a key that reached the application goes down within which an insert of the very
#: character it types is still that key's, when nothing has spoken it yet. An application busy with
#: what the key before did, as one that refilters a long list on each key is, inserts it well after
#: TYPING_WINDOW, often after the next key, a Tab or a Backspace, has gone down.
LATE_TYPING_WINDOW = 3.0
#: Milliseconds to wait for AT-SPI object:text-changed:insert before falling back to keyboard echo
#: on non-protected, non-terminal controls that never emit text-changed (issue #67).
KEY_FALLBACK_MS = 80
#: Maximum node keys remembered as having emitted text-changed:insert.
_TEXT_CHANGE_NODES_LIMIT = 512
#: Windows' virtual-key code of Backspace.
VK_BACK = 0x08
VK_DELETE = 0x2E
#: Line and paragraph breaks, which NVDA on Windows does not speak as typed: Qt inserts U+2029 for
#: Enter.
NOT_ECHOED = frozenset({"\n", "\r", "\r\n", " ", " "})
#: What a character typed into a protected field is spoken as, as speech.PROTECTED_CHAR.
PROTECTED_CHARACTER = "*"
#: Characters a terminal program shows in place of what was typed, as at a password prompt.
MASKS = frozenset("*\u2022")
#: Seconds within which VTE's report of the text a change removed is paired with what replaced it.
REPLACED_SECONDS = 0.05
#: How far inside an editable focus a change to the text typed into it may come from: a web page's
#: rich text editor keeps its text in the paragraphs inside it, which report the change themselves.
INSIDE_FOCUS_DEPTH = 4

#: What Qt inserts for Enter in a multi-line field, whose text reads it as a line feed.
PARAGRAPH_SEPARATOR = " "
#: Embedded object placeholder (U+FFFC) representing a child object in web/rich-text AT-SPI Text.
EMBEDDED_OBJECT = "\ufffc"
#: UTF-16 units at most of a field whose text keepText keeps.
KEPT_LIMIT = 200_000
#: Of the last LAYOUT_SPAN characters compared with what NVDA's layout has their keys type, how many
#: must differ before NVDA says its layout is not the desktop's.
LAYOUT_SPAN = 8
LAYOUT_MISMATCHES = 5
#: Seconds a key passed on waits for its character at most. NVDA or the application, when busy, may
#: get to the insert well after TYPING_WINDOW, and it is still that key's.
LAYOUT_HOLD = 3.0
#: Keys passed on and not yet paired with what they inserted, at most: more than a person types within
#: LAYOUT_HOLD.
LAYOUT_PENDING_LIMIT = 64

#: The last text removed from an object, as (its node, offset, text, time.monotonic()).
_lastRemoved: tuple[object, int, str, float] | None = None
#: The focus's text as keepText read it and its changes since have changed it, as (its node, the text
#: in UTF-16 little-endian), which is how Qt counts offsets.
_kept: tuple[object, bytearray] | None = None
#: When the key went down whose character a terminal last echoed, so that it is echoed once whether
#: VTE's report or the terminal's own reading of its screen finds it first.
echoedKeyTime: float | None = None
#: The last key that went down typing text. Typing fast, Shift or an arrow goes down before NVDA gets
#: to the insert the key before it made, and that insert is still this key's character.
_lastTypingKey = None
#: The last key whose character was echoed, which a later insert is not.
_echoedKey = None
#: Timestamps of keys already echoed via AT-SPI or fallback, to prevent double-echo across bursts.
_echoedKeyTimes: deque[float] = deque(maxlen=64)
#: The last keys that went down typing text into the application, oldest first, for pairing each
#: insert with the key that typed it.
_typingKeys: deque = deque(maxlen=32)
#: Accessible node keys observed to emit object:text-changed:insert, so they need no keyboard fallback.
_textChangeNodes: set[tuple[str, str]] = set()
#: Whether an echo of typing is being spoken: a typed character, the word it ended or what a deletion
#: removed.
_echoing = False
#: Since speech was last cancelled, whether an echo of typing was given to speak, and whether anything
#: else was.
_echoSinceCancel = False
_otherSinceCancel = True
#: time.monotonic() until which inserts without a recent physical typing key are ignored because NVDA
#: itself sent the characters (such as from braille input) and already queued typedCharacter for them.
_syntheticUntil: float = 0.0


def noteSyntheticSend(seconds: float = TYPING_WINDOW) -> None:
	"""Note that NVDA itself is sending text to the focused application, so AT-SPI text-changed inserts
	during the next seconds do not echo a second time when no physical key was pressed recently."""
	global _syntheticUntil
	_syntheticUntil = max(_syntheticUntil, time.monotonic() + seconds)


def _isTerminalFocus() -> bool:
	"""Whether the current focus is a terminal, safe to call off the main thread.

	Must never invoke AutoPropertyObject getters (such as focus.role -> atspiRole): calling AT-SPI
	from a non-main thread raises NodeGone and poisons the focus object's property cache with
	atspiRole='invalid' / Role.UNKNOWN for the rest of the core cycle.
	"""
	import api
	from NVDAObjects.behaviors import Terminal

	focus = api.getFocusObject()
	if focus is None:
		return False
	if isinstance(focus, Terminal):
		return True
	return focus.__dict__.get("role") == _terminalRole()


def _noteTypingKey(pressed: bool) -> bool:
	"""Note a key going down that types text, on the key source's thread, where it is being delivered."""
	global _lastTypingKey
	if pressed:
		from linuxPlatform import inputHook

		event = inputHook.deliveringKey()
		if event is not None and event.typing and event.text >= " ":
			_lastTypingKey = event
			if event.reachedApplication:
				_typingKeys.append(event)
			if event.reachedApplication and event.text not in NOT_ECHOED and not _isTerminalFocus():
				_queueFallback(event)
	return True


def _queueFallback(key) -> None:
	import queueHandler

	queueHandler.queueFunction(queueHandler.eventQueue, _scheduleFallback, key)


def _scheduleFallback(key) -> None:
	if key is _echoedKey or key.time in _echoedKeyTimes:
		return
	import api
	import core

	focus = api.getFocusObject()
	if focus is None or getattr(focus, "role", None) == _terminalRole():
		return
	node = getattr(focus, "node", None)
	if node is not None and node.key in _textChangeNodes:
		return
	try:
		core.callLater(KEY_FALLBACK_MS, _fallbackEcho, key)
	except Exception:  # noqa: BLE001
		from logHandler import log

		log.debug("Could not schedule typed-character fallback timer")


def _shouldFallbackEcho(focus) -> bool:
	"""Whether focus may use keyboard-level echo when no AT-SPI text-changed:insert arrived.

	Never returns True for terminals (whose password prompts have no protected state) or any
	protected/password field.
	"""
	import api
	import config
	from config.configFlags import TypingEcho
	from controlTypes import State
	from speech import speech as speechModule

	if focus is None or getattr(focus, "role", None) == _terminalRole():
		return False
	if (
		getattr(focus, "isProtected", False)
		or api.isTypingProtected()
		or State.PROTECTED in getattr(focus, "states", ())
		or getattr(focus, "atspiRole", None) == "password text"
	):
		return False
	node = getattr(focus, "node", None)
	if node is not None:
		if node.key in _textChangeNodes:
			return False
		from .client import NodeGone
		from .handler import client

		try:
			if client().role(node) == "password text":
				return False
		except NodeGone:
			return False
	if _layoutUsesInputMethod():
		return False
	charsMode = config.conf["keyboard"]["speakTypedCharacters"]
	wordsMode = config.conf["keyboard"]["speakTypedWords"]
	if TypingEcho.ALWAYS.value in (charsMode, wordsMode):
		return True
	return TypingEcho.EDIT_CONTROLS.value in (charsMode, wordsMode) and speechModule.isFocusEditable()


def _fallbackEcho(key) -> None:
	global _echoedKey
	if key is _echoedKey or key.time in _echoedKeyTimes:
		return
	if time.monotonic() - key.time > TYPING_WINDOW:
		return
	import api
	import eventHandler

	focus = api.getFocusObject()
	queued = eventHandler.lastQueuedFocusObject
	if focus is None or (queued is not None and queued is not focus):
		return
	if not _shouldFallbackEcho(focus):
		return
	_echoedKey = key
	_echoedKeyTimes.append(key.time)
	_echo(
		_interruptsForCharacters(),
		lambda: eventHandler.executeEvent("typedCharacter", focus, ch=key.text),
	)


def noteEchoedKey(key) -> None:
	"""Record that another path echoed the character typed by the key going down at key.time.

	The Wine hook echoes a typed character as the key goes down, before the fallback's wait for an
	AT-SPI insert: without this the fallback echoes the same character a second time.
	"""
	global _echoedKey
	_echoedKey = key
	_echoedKeyTimes.append(key.time)


inputCore.decide_handleRawKey.register(_noteTypingKey)


def _noteSpeech(**_kwargs) -> None:
	global _echoSinceCancel, _otherSinceCancel
	if _echoing:
		_echoSinceCancel = True
	else:
		_otherSinceCancel = True


def _noteCancel() -> None:
	global _echoSinceCancel, _otherSinceCancel
	_echoSinceCancel = _otherSinceCancel = False


pre_speech.register(_noteSpeech)
speechCanceled.register(_noteCancel)


def _echo(interrupt: bool, speak: Callable[[], None]) -> None:
	"""Speak an echo of typing, cutting the echoes before it when the key that typed it interrupts
	speech and nothing but echoes was given to speak since speech was last cancelled.

	On Windows a key's echo comes with the key, so the key's interrupt cuts the echo of the key before
	it and its own is spoken at once. Here the echo comes once the application has inserted the text,
	often after the next key has gone down: two echoes then come together, the second waits for the
	synth to finish the first, and the next key's interrupt throws it away unspoken. Cutting the first
	gives the second the synth at once, as the key that typed it did on Windows. Anything else, a
	command's speech, a message or say all, came after the keys whose echoes come late, and is not cut.
	"""
	global _echoing
	if interrupt and _echoSinceCancel and not _otherSinceCancel:
		import speech
		from speech import sayAll

		# Say all may have begun and not yet given anything to speak.
		if not (sayAll.SayAllHandler and sayAll.SayAllHandler.isRunning()):
			speech.cancelSpeech()
	_echoing = True
	try:
		speak()
	finally:
		_echoing = False


def _queueEcho(interrupt: bool, speak: Callable[[], None]) -> None:
	"""Have speak run on NVDA's event queue as an echo of typing, in one step, so that nothing queued
	by another thread comes between and is taken for the echo."""
	import queueHandler

	queueHandler.queueFunction(queueHandler.eventQueue, _echo, interrupt, speak)


def _interruptsForCharacters() -> bool:
	import config

	return bool(config.conf["keyboard"]["speechInterruptForCharacters"])


def claimEcho(keyTime: float | None) -> bool:
	"""Whether the character typed into a terminal by the key that went down at keyTime is still to be
	echoed, neither it nor a later one having been; it is not from now on."""
	global echoedKeyTime
	if keyTime is None or (echoedKeyTime is not None and echoedKeyTime >= keyTime):
		return False
	echoedKeyTime = keyTime
	return True


def _terminalRole():
	from controlTypes import Role

	return Role.TERMINAL


def _lastKeyDown():
	from linuxPlatform import inputHook

	lastKeyDown = getattr(inputHook, "lastKeyDown", None)
	return lastKeyDown() if lastKeyDown is not None else None


def isOneCharacter(text: str) -> bool:
	"""Whether text is one character as NVDA counts them, a grapheme cluster: an emoji, or a letter
	with its combining marks."""
	if len(text) == 1:
		return True
	if not text:
		return False
	import NVDAHelper

	length = textUtils.WideStringOffsetConverter(text).encodedStringLength
	start, end = ctypes.c_int(), ctypes.c_int()
	if not NVDAHelper.localLib.calculateCharacterOffsets(
		text,
		length,
		0,
		ctypes.byref(start),
		ctypes.byref(end),
	):
		return False
	return start.value == 0 and end.value == length


def _typedPart(text: str, key) -> str:
	"""What a key typed, out of an insert that also carries blanks before it. VTE inserts a space it had
	not yet counted as text together with the character typed after it, as " x", when a program has
	drawn a prompt ending in a space and moved the cursor away and back."""
	typed = key.text if key is not None else ""
	if not typed or typed.isspace() or len(text) <= len(typed):
		return text
	if not text.endswith(typed):
		# After a dead key the key's letter comes with an accent on it, as ť for t.
		if _isKeysCharacter(text[-1], typed) and text[:-1].isspace():
			return text[-1]
		return text
	return typed if text[: -len(typed)].isspace() else text


def _isKeysCharacter(text: str, typed: str) -> bool:
	"""Whether text is the character a key that types typed made: typed itself, or, after a dead key,
	typed with an accent on it, as a caron and t make ť. The key itself tells only its own letter."""
	if text == typed:
		return True
	if len(text) != 1 or len(typed) != 1:
		return False
	decomposed = unicodedata.normalize("NFD", text)
	return (
		len(decomposed) > 1
		and decomposed[0] == typed
		and all(unicodedata.combining(mark) for mark in decomposed[1:])
	)


def _noteTextChangeNode(objNode, focusNode, inside: bool) -> None:
	"""Note that typing into the focus is told by its inserts, so that the fallback leaves it alone."""
	if len(_textChangeNodes) > _TEXT_CHANGE_NODES_LIMIT:
		_textChangeNodes.clear()
	_textChangeNodes.add(objNode.key)
	if inside:
		_textChangeNodes.add(focusNode.key)


def _wasEchoed(key) -> bool:
	"""Whether the character key typed has been spoken, by the insert it made or by the fallback."""
	return key is _echoedKey or key.time in _echoedKeyTimes


def _keyTyping(text: str):
	"""The key that typed text into the application: the oldest of the last LATE_TYPING_WINDOW seconds'
	keys whose character it is and has not been spoken. Typing fast, or into an application that is
	busy, the insert a key made comes after the next key has gone down; and a Chromium editor's comes
	after the fallback has spoken the first character typed into it, which is not to be spoken again."""
	now = time.monotonic()
	for key in list(_typingKeys):
		if now - key.time <= LATE_TYPING_WINDOW and not _wasEchoed(key) and _typedPart(text, key) == key.text:
			return key
	return None


def _typedInTerminal(removed: str | None, inserted: str, key) -> str | None:
	"""What a key typed in a terminal, out of a change, or None. VTE reports everything from the first
	to the last difference on its screen as one change, so a typed letter comes with a spinner or a
	status line that changed with it; and a program's spinner changes one character at a time, which
	is not typing however soon after a key it comes."""
	typed = key.text if key is not None else ""
	if not typed.strip():
		# A space shows as nothing but itself.
		return typed if removed is None and inserted == typed else None
	if removed is None:
		inserted = _typedPart(inserted, key)
		return inserted if _isKeysCharacter(inserted, typed) or inserted in MASKS else None
	found = []
	for tag, i1, i2, j1, j2 in SequenceMatcher(None, removed, inserted, autojunk=False).get_opcodes():
		added = inserted[j1:j2].strip()
		if (
			tag != "equal"
			and not removed[i1:i2].strip()
			and (_isKeysCharacter(added, typed) or added in MASKS)
		):
			found.append(added)
	return found[0] if len(found) == 1 else None


def _keepsText(obj) -> bool:
	"""Whether obj's text is kept: a Qt multi-line field reports spaces for the text a deletion removed,
	where a line edit and every other toolkit report the text itself."""
	if unitFor(getattr(obj, "toolkit", None)) != "utf16":
		return False
	return "multi-line" in getattr(obj, "atspiStates", ()) and not obj.isProtected


def keepText(obj) -> None:
	"""Read and keep the text of obj, which has just become the focus, when its deletions do not say
	what they removed; forget whatever was kept before."""
	global _kept
	_kept = None
	if not _keepsText(obj):
		return
	from .client import NodeGone
	from .handler import client

	try:
		if client().characterCount(obj.node) > KEPT_LIMIT:
			return
		text = client().text(obj.node)
	except NodeGone:
		return
	_kept = (obj.node, bytearray(text.replace(PARAGRAPH_SEPARATOR, "\n").encode("utf-16-le")))


def _applyToKept(node, kind: str, offset: int, length: int, text: str | None) -> str | None:
	"""Apply a change to node's text to what is kept of it, and return what a deletion removed; None
	when nothing is kept of node, or a change does not fit what is, which is then forgotten."""
	global _kept
	if _kept is None or _kept[0] != node:
		return None
	data = _kept[1]
	start, end = offset * 2, (offset + length) * 2
	if kind == "delete":
		if offset < 0 or end > len(data):
			_kept = None
			return None
		removed = bytes(data[start:end]).decode("utf-16-le", errors="replace")
		del data[start:end]
		return removed
	inserted = (text or "").replace(PARAGRAPH_SEPARATOR, "\n").encode("utf-16-le")
	if text is None or offset < 0 or start > len(data) or len(inserted) != length * 2:
		_kept = None
		return None
	data[start:start] = inserted
	return None


def _isInsideFocus(node, focus) -> bool:
	"""Whether node is inside focus, an editable object, within INSIDE_FOCUS_DEPTH parents."""
	from controlTypes import Role

	if "editable" not in getattr(focus, "atspiStates", ()) and getattr(focus, "role", None) not in (
		Role.EDITABLETEXT,
		Role.PASSWORDEDIT,
	):
		return False
	from .client import NodeGone
	from .handler import client

	try:
		for _ in range(INSIDE_FOCUS_DEPTH):
			node = client().parent(node)
			if node is None:
				return False
			if node == focus.node:
				return True
	except NodeGone:
		pass
	return False


def _readInsertedText(node, offset: int, length: int) -> str:
	"""Read inserted text from node's AT-SPI Text interface when object:text-changed:insert
	arrived with empty anyData (e.g. Mutter's ClutterText emitting offset=-1 when typing at the
	end of GNOME Shell's Alt+F2 StEntry, causing atk-adaptor's get_text(-1, 0) to fail)."""
	from .client import NodeGone
	from .handler import client

	c = client()
	try:
		if offset >= 0:
			return c.text(node, offset, offset + length)
		caret = c.caretOffset(node)
		if caret >= length:
			return c.text(node, caret - length, caret)
		total = c.characterCount(node)
		if total >= length:
			return c.text(node, total - length, total)
	except NodeGone:
		pass
	return ""


def handleTextChange(
	obj,
	kind: Literal["insert", "delete"],
	offset: int,
	length: int,
	text: str | None,
) -> None:
	"""Queue typedCharacter for a change to obj's text, when it is a character typed into the focus.

	:param obj: The NVDAObject whose text changed.
	:param kind: Whether text was inserted or deleted.
	:param offset: Where, in the toolkit's unit.
	:param length: How much, in the toolkit's unit.
	:param text: What was inserted, or None when it must not be read: a password field's.
	"""
	import eventHandler

	# The focus as queued, which a focus event earlier in the same pump has already changed.
	focus = eventHandler.lastQueuedFocusObject
	node = getattr(focus, "node", None)
	objNode = getattr(obj, "node", None)
	if node is None or objNode is None:
		return
	global _lastRemoved, _echoedKey
	key = _lastKeyDown()
	isRecent = key is not None and time.monotonic() - key.time <= TYPING_WINDOW
	inside = objNode != node
	# Whether what a deletion removed is known: a Qt multi-line field reports spaces for it.
	known = True
	if not inside and _keepsText(focus):
		kept = _applyToKept(node, kind, offset, length, text)
		if _kept is None or _kept[0] != node:
			# Read once the change is made, for those that follow.
			keepText(focus)
			known = False
		elif kind == "delete" and text is not None:
			text = kept
	if inside and not (isRecent and _isInsideFocus(objNode, focus)):
		return
	removed = None
	if _lastRemoved is not None:
		removedNode, removedOffset, removedText, removedAt = _lastRemoved
		if (
			removedNode == node
			and removedOffset == offset
			and time.monotonic() - removedAt <= REPLACED_SECONDS
		):
			removed = removedText
	_lastRemoved = None
	if kind == "delete":
		if text is not None:
			_lastRemoved = (node, offset, text, time.monotonic())
		if not isRecent or key.vkCode not in (VK_BACK, VK_DELETE):
			return
		if (
			key.vkCode == VK_BACK
			and not focus.isProtected
			and text is not None
			and not text.replace(EMBEDDED_OBJECT, "")
		):
			# Removing a child paragraph or embedded wrapper in a rich text editor emits only U+FFFC
			# on the container; leave claimEcho unclaimed so a child's real text deletion can echo.
			return
		if inside and not claimEcho(key.time):
			return
		if key.vkCode == VK_BACK:
			# Clears the character from the word NVDA builds for typed word echo; nothing is spoken.
			eventHandler.queueEvent("typedCharacter", focus, ch="\b")
		if known and getattr(focus, "echoesDeletion", False):
			deleted = None if focus.isProtected else text
			backspace = key.vkCode == VK_BACK
			# Backspace and Delete interrupt speech whatever the setting for characters.
			_queueEcho(True, lambda: focus.echoDeletion(backspace, deleted))
		return
	if kind != "insert":
		return
	if (
		text == ""
		and length > 0
		and not focus.isProtected
		and getattr(focus, "atspiRole", None) != "password text"
		and getattr(focus, "role", None) != _terminalRole()
	):
		text = _readInsertedText(objNode, offset, length)
	if _layoutCheck is not None and not inside:
		# A rich editor's paragraph and the run of text in it may both report one insert, which would
		# pair the second with the next key.
		_layoutCheck.compare(focus, text)
	# Without a key source there is nothing to tell typing from an application's own inserts by.
	afterTyping = False
	typingNow = isRecent and key is not None and key.typing and key.text >= " "
	if time.monotonic() < _syntheticUntil and not typingNow:
		return
	terminal = getattr(focus, "role", None) == _terminalRole()
	typedBy = None if text is None or focus.isProtected or terminal else _keyTyping(text)
	if typedBy is not None:
		key = typedBy
	elif key is not None and (not typingNow or (not terminal and _wasEchoed(key))):
		# The key going down now types this text when an input method or a dead key made its character
		# another; once it has been spoken, the insert is its second report.
		if typingNow and text is not None and not focus.isProtected:
			# Its insert, after the fallback spoke it: the focus reports its inserts after all.
			_noteTextChangeNode(objNode, node, inside)
		key = _lastTypingKey
		if key is None or _wasEchoed(key) or time.monotonic() - key.time > TYPING_WINDOW:
			return
		afterTyping = True
	if text is None and not focus.isProtected:
		# Withheld only because the field's role could not be read, as of a busy program still marked
		# hung: no character is known, and a star would say a password field it is not.
		return
	if focus.isProtected:
		toolkit = getattr(focus, "toolkit", None) or toolkitOf(node)
		# An emoji is two UTF-16 units.
		if length > (2 if unitFor(toolkit) == "utf16" else 1):
			return
		character = PROTECTED_CHARACTER
	elif getattr(focus, "role", None) == _terminalRole():
		character = _typedInTerminal(removed, text, key)
		if character is None or not isOneCharacter(character) or not claimEcho(key.time):
			return
	else:
		text = _typedPart(text, key)
		if text in NOT_ECHOED or not isOneCharacter(text) or (afterTyping and text != key.text):
			return
		character = text
	# An editor whose paragraph and the run of text in it both report one change echoes it once.
	if inside and not claimEcho(key.time):
		return
	if not focus.isProtected and text is not None:
		_noteTextChangeNode(objNode, node, inside)
	_echoedKey = key
	if key is not None:
		_echoedKeyTimes.append(key.time)
	_queueEcho(
		_interruptsForCharacters(),
		lambda: eventHandler.executeEvent("typedCharacter", focus, ch=character),
	)


class _PassedKey(NamedTuple):
	#: What the key types in NVDA's layout.
	text: str
	#: time.monotonic() when the key went down.
	time: float
	#: Whether it came after a key that typed nothing, as a dead key or the compose key does, and may be
	#: part of a character that key began.
	composing: bool
	#: How many keys that type nothing had gone down before it.
	textlessBefore: int


class LayoutCheck:
	"""Whether the desktop types what NVDA's layout says the keys it passes on type, in a Wayland
	session, where that layout is only NVDA's reading of the desktop's settings and a compositor that
	types in another tells nobody. The characters applications insert just after such keys say so.

	Each key passed on that types text is paired with the next single character inserted into an
	editable focus, in memory, and only how many matched and how many differed is kept. Nothing is
	compared in a protected field, whose characters are bullets, in a terminal, where a key's effect on
	the screen is the program's to choose, or while an input method makes the characters.
	"""

	def __init__(self, inputMethod: Callable[[], bool] | None = None) -> None:
		"""
		:param inputMethod: Whether an input method makes the characters now; by default, the layout
			the key source follows says.
		"""
		from linuxPlatform.keys import x11

		#: The modifiers and locks, which type nothing and begin no character.
		self._modifiers = x11.KEPT_UNDER_GRAB
		self._inputMethod = inputMethod if inputMethod is not None else _layoutUsesInputMethod
		# Held only to add or take a key, as keys are noted on the key source's thread.
		self._lock = threading.Lock()
		self._pending: deque[_PassedKey] = deque(maxlen=LAYOUT_PENDING_LIMIT)
		self._composing = False
		self._textless = 0
		#: Of the last comparisons, whether each differed.
		self._recent: deque[bool] = deque(maxlen=LAYOUT_SPAN)
		self.matches = 0
		self.mismatches = 0
		self._said = False

	def noteKey(self, pressed: bool) -> bool:
		"""Note a key going down, on the key source's thread, where it is being delivered."""
		if not pressed:
			return True
		from linuxPlatform import inputHook

		event = inputHook.deliveringKey()
		if event is None or event.isUp:
			return True
		if event.typing and event.text >= " ":
			if event.reachedApplication:
				with self._lock:
					self._forget(time.monotonic())
					self._pending.append(_PassedKey(event.text, event.time, self._composing, self._textless))
		elif event.vkCode not in self._modifiers:
			# A dead key or the compose key, or one that moves or edits: what the next keys insert may be
			# a character they make together.
			with self._lock:
				self._composing = True
				self._textless += 1
		return True

	def compare(self, focus, text: str | None) -> None:
		"""Pair what was just inserted into focus with the oldest key still waiting for its character.

		:param text: What was inserted, or None when it must not be read.
		"""
		now = time.monotonic()
		with self._lock:
			self._forget(now)
			if not self._pending:
				return
		if self._inputMethod():
			with self._lock:
				self._pending.clear()
				self._composing = False
			return
		if (
			"editable" not in getattr(focus, "atspiStates", ())
			or getattr(focus, "role", None) == _terminalRole()
		):
			return
		comparable = text is not None and not focus.isProtected and isOneCharacter(text)
		with self._lock:
			pending = self._pending
			if not pending:
				return
			if not comparable:
				pending.popleft()
				return
			differed = self._pair(pending, text, now)
		if differed is None:
			return
		self._recent.append(differed)
		if differed:
			self.mismatches += 1
			if not self._said and sum(self._recent) >= LAYOUT_MISMATCHES:
				self._say()
		else:
			self.matches += 1

	def _forget(self, now: float) -> None:
		"""Forget the keys that have waited too long for their characters, which are what was typed."""
		pending = self._pending
		while pending and now - pending[0].time > LAYOUT_HOLD:
			pending.popleft()

	def _pair(self, pending: deque[_PassedKey], text: str, now: float) -> bool | None:
		"""Whether text differs from what its key types, taking that key and any before it from pending;
		None when it is not known which key that was."""
		for index, key in enumerate(pending):
			if key.text == text:
				# The keys before it inserted nothing here, or what they inserted came before them.
				for _ in range(index + 1):
					pending.popleft()
				self._endComposing(key)
				return False
		for index, key in enumerate(pending):
			if key.composing:
				# Most likely the character a dead key or the compose key made with it.
				for _ in range(index + 1):
					pending.popleft()
				self._endComposing(key)
				return None
		if now - pending[0].time > TYPING_WINDOW:
			# The oldest key's character may yet come, late, and this may be that of a key given up on.
			pending.popleft()
			return None
		pending.popleft()
		return True

	def _endComposing(self, key: _PassedKey) -> None:
		"""Mark the keys from now on as beginning no character, now that key's character has come, unless
		a key that types nothing went down after key and may begin one."""
		if key.composing and key.textlessBefore == self._textless:
			self._composing = False

	def _say(self) -> None:
		import queueHandler
		import ui
		from logHandler import log

		self._said = True
		log.info(
			f"Keyboard layout: {sum(self._recent)} of the last {len(self._recent)} characters typed differed "
			f"from NVDA's layout; {self.matches} matched it and {self.mismatches} differed since NVDA started",
		)
		queueHandler.queueFunction(
			queueHandler.eventQueue,
			ui.message,
			# Translators: Said on Linux in a Wayland session when the characters programs insert as keys are
			# typed are not those NVDA's reading of the desktop's keyboard layout says the keys type.
			_("NVDA's idea of the keyboard layout differs from the desktop's"),
		)


def _layoutUsesInputMethod() -> bool:
	"""Whether the layout the key source follows says an input method makes the characters; False for a
	source that follows none."""
	from linuxPlatform import inputHook

	return bool(getattr(getattr(inputHook._source, "layout", None), "inputMethod", False))


def _startLayoutCheck() -> LayoutCheck | None:
	"""The layout check, in a Wayland session only: in an X session NVDA's layout is the X server's own."""
	from linuxPlatform import displayServer

	if not displayServer.isWayland():
		return None
	check = LayoutCheck()
	inputCore.decide_handleRawKey.register(check.noteKey)
	return check


_layoutCheck = _startLayoutCheck()


def layoutMatches() -> int:
	"""How many characters typed have matched what NVDA's layout says their keys type: each one a sign
	that keys NVDA passes on reach the desktop. Always 0 in an X session."""
	return _layoutCheck.matches if _layoutCheck is not None else 0
