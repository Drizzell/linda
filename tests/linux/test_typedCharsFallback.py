"""Keyboard fallback echo when AT-SPI controls omit object:text-changed:insert (such as GNOME 51's
Alt+F2 run dialog and unhidden lock-screen password entry) and password role cache invalidation
(issue 67).

Run under the rig:
	nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_typedCharsFallback.py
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
import speech
from config.configFlags import TypingEcho
from linuxPlatform.atspi import handler as atspiHandler
from linuxPlatform.atspi import typedChars
from linuxPlatform.atspi.client import Node
"""


def _run(tmp_path: Path, body: str):
	done = harness.runChild(tmp_path, PRELUDE + body, timeout=60)
	assert done.error is None, f"{done.error}\n{done.stderr[-4000:]}"
	return done.value


def test_fallbackEchoSpeaksWhenTextChangedMissingAndNeverLeaksPasswords(tmp_path: Path):
	"""Verify keyboard fallback speaks for silent editable controls and TypingEcho.ALWAYS dialogs,
	skips controls that already echoed via text-changed, and NEVER echoes hidden password fields or
	terminals."""
	value = _run(
		tmp_path,
		r"""
events = []
eventHandler.executeEvent = lambda name, obj, **kw: events.append((name, obj.label, kw.get("ch")))
typedChars._interruptsForCharacters = lambda: False
typedChars._layoutUsesInputMethod = lambda: False
config.conf = {
	"keyboard": {
		"speakTypedCharacters": TypingEcho.EDIT_CONTROLS.value,
		"speakTypedWords": TypingEcho.OFF.value,
		"speechInterruptForCharacters": False,
	},
}

roles = {}


class FakeClient:
	def role(self, node):
		return roles[node]


atspiHandler.client = lambda: FakeClient()


def makeFocus(label, role, rawRole, states, isProtected=False):
	node = Node(":1.5", f"/{label}", None)
	roles[node] = rawRole
	return types.SimpleNamespace(
		label=label,
		role=role,
		atspiRole=rawRole,
		states=set(states),
		isProtected=isProtected,
		node=node,
	)


def makeKey(ch):
	return types.SimpleNamespace(text=ch, time=time.monotonic(), typing=True, reachedApplication=True)


# 1. Silent editable control (like GNOME 51 Alt+F2 StEntry) echoes under EDIT_CONTROLS.
entry = makeFocus("altf2", controlTypes.Role.EDITABLETEXT, "entry", {controlTypes.State.EDITABLE})
api.getFocusObject = lambda: entry
eventHandler.lastQueuedFocusObject = entry
api.isTypingProtected = lambda: False
typedChars._fallbackEcho(makeKey("a"))
afterAltF2 = list(events)

# 2. Hidden password field (role="password text" or isProtected=True) NEVER echoes, even under ALWAYS.
config.conf["keyboard"]["speakTypedCharacters"] = TypingEcho.ALWAYS.value
pw = makeFocus(
	"lockedpw",
	controlTypes.Role.EDITABLETEXT,
	"password text",
	{controlTypes.State.EDITABLE, controlTypes.State.PROTECTED},
	isProtected=True,
)
api.getFocusObject = lambda: pw
eventHandler.lastQueuedFocusObject = pw
api.isTypingProtected = lambda: True
typedChars._fallbackEcho(makeKey("s"))
# Even if stale cached states claimed not protected, fresh AT-SPI role=="password text" still blocks.
pwStale = makeFocus("stalepw", controlTypes.Role.EDITABLETEXT, "entry", {controlTypes.State.EDITABLE})
roles[pwStale.node] = "password text"
api.getFocusObject = lambda: pwStale
eventHandler.lastQueuedFocusObject = pwStale
api.isTypingProtected = lambda: False
typedChars._fallbackEcho(makeKey("x"))
afterPasswords = list(events)

# 3. Unhidden lock-screen password (role is now "entry", not protected) DOES echo.
unhidden = makeFocus("unhiddenpw", controlTypes.Role.EDITABLETEXT, "entry", {controlTypes.State.EDITABLE})
api.getFocusObject = lambda: unhidden
eventHandler.lastQueuedFocusObject = unhidden
api.isTypingProtected = lambda: False
typedChars._fallbackEcho(makeKey("u"))
afterUnhidden = list(events)

# 4. Terminal NEVER uses keyboard fallback even under TypingEcho.ALWAYS (sudo/ssh safety).
term = makeFocus("term", controlTypes.Role.TERMINAL, "terminal", set())
api.getFocusObject = lambda: term
eventHandler.lastQueuedFocusObject = term
typedChars._fallbackEcho(makeKey("p"))
afterTerminal = list(events)

# 5. Non-editable dialog: silent under EDIT_CONTROLS, echoed under ALWAYS.
panel = makeFocus("dlg", controlTypes.Role.PANEL, "panel", set())
api.getFocusObject = lambda: panel
eventHandler.lastQueuedFocusObject = panel
config.conf["keyboard"]["speakTypedCharacters"] = TypingEcho.EDIT_CONTROLS.value
typedChars._fallbackEcho(makeKey("n"))
afterNonEditableEditOnly = list(events)
config.conf["keyboard"]["speakTypedCharacters"] = TypingEcho.ALWAYS.value
typedChars._fallbackEcho(makeKey("y"))
afterNonEditableAlways = list(events)

# 6. Control already seen emitting text-changed:insert does NOT double-echo on fallback.
gtkEntry = makeFocus("gtk", controlTypes.Role.EDITABLETEXT, "text", {controlTypes.State.EDITABLE})
typedChars._textChangeNodes.add(gtkEntry.node.key)
api.getFocusObject = lambda: gtkEntry
eventHandler.lastQueuedFocusObject = gtkEntry
typedChars._fallbackEcho(makeKey("g"))
afterAlreadyTextChanged = list(events)

result = {
	"afterAltF2": afterAltF2,
	"afterPasswords": afterPasswords,
	"afterUnhidden": afterUnhidden,
	"afterTerminal": afterTerminal,
	"afterNonEditableEditOnly": afterNonEditableEditOnly,
	"afterNonEditableAlways": afterNonEditableAlways,
	"afterAlreadyTextChanged": afterAlreadyTextChanged,
}
""",
	)
	assert value["afterAltF2"] == [["typedCharacter", "altf2", "a"]]
	assert value["afterPasswords"] == [["typedCharacter", "altf2", "a"]]
	assert value["afterUnhidden"] == [
		["typedCharacter", "altf2", "a"],
		["typedCharacter", "unhiddenpw", "u"],
	]
	assert value["afterTerminal"] == value["afterUnhidden"]
	assert value["afterNonEditableEditOnly"] == value["afterUnhidden"]
	assert value["afterNonEditableAlways"] == [
		["typedCharacter", "altf2", "a"],
		["typedCharacter", "unhiddenpw", "u"],
		["typedCharacter", "dlg", "y"],
	]
	assert value["afterAlreadyTextChanged"] == value["afterNonEditableAlways"]


def test_handlerClearsCachedPasswordRoleOnToggleAndFocus(tmp_path: Path):
	"""Toggling a Show Password control (checked/pressed) or focusing the field invalidates cached
	'password text' entries in handler._roles so unhidden password fields do not stay masked."""
	value = _run(
		tmp_path,
		r"""
import core

core._hasShutdownBeenTriggered = False
core.requestPump = lambda immediate=False: None
atspiHandler._exiting = False
atspiHandler._roles.clear()

pwNode = Node(":1.7", "/pw", None)
toggleNode = Node(":1.7", "/toggle", None)
otherAppPw = Node(":1.8", "/pw", None)

atspiHandler._roles[pwNode.key] = "password text"
atspiHandler._roles[otherAppPw.key] = "password text"
atspiHandler._onEvent("object:state-changed:checked", toggleNode, 1, 0, None)
afterToggle = (pwNode.key in atspiHandler._roles, otherAppPw.key in atspiHandler._roles)

atspiHandler._roles[pwNode.key] = "password text"
atspiHandler._onEvent("object:state-changed:focused", pwNode, 1, 0, None)
afterFocus = pwNode.key in atspiHandler._roles

termNode = Node(":1.9", "/term", None)
atspiHandler._roles[termNode.key] = "terminal"
atspiHandler._onEvent("object:state-changed:focused", termNode, 1, 0, None)
terminalKept = termNode.key in atspiHandler._roles

result = {"afterToggle": afterToggle, "afterFocus": afterFocus, "terminalKept": terminalKept}
""",
	)
	assert value == {"afterToggle": [False, True], "afterFocus": False, "terminalKept": True}


def test_clutterTextNegativeOffsetAndUnpoisonedFallback(tmp_path: Path):
	"""Mutter's ClutterText (GNOME Shell Alt+F2 StEntry) emits object:text-changed:insert with
	offset=-1 and empty anyData. handleTextChange reads the inserted character from AT-SPI Text,
	never reads protected fields, and never poisons _textChangeNodes on empty/unusable inserts."""
	value = _run(
		tmp_path,
		r"""
import queueHandler

queued = []
queueHandler.queueFunction = lambda q, fn, *a, **kw: queued.append((fn, a, kw))
events = []
eventHandler.executeEvent = lambda name, obj, **kw: events.append((name, obj.label, kw.get("ch")))
typedChars._interruptsForCharacters = lambda: False
typedChars._layoutUsesInputMethod = lambda: False
typedChars._textChangeNodes.clear()
config.conf = {
	"keyboard": {
		"speakTypedCharacters": TypingEcho.EDIT_CONTROLS.value,
		"speakTypedWords": TypingEcho.OFF.value,
		"speechInterruptForCharacters": False,
	},
}

buffers = {}
roles = {}


class FakeClient:
	def role(self, node):
		return roles[node]

	def caretOffset(self, node):
		# ClutterText leaves caret at -1 when typing at the end.
		return -1

	def characterCount(self, node):
		return len(buffers[node])

	def text(self, node, start=0, end=-1):
		buf = buffers[node]
		return buf[start:] if end == -1 else buf[start:end]


atspiHandler.client = lambda: FakeClient()


def flush():
	while queued:
		fn, a, kw = queued.pop(0)
		fn(*a, **kw)


def makeKey(ch):
	return types.SimpleNamespace(text=ch, time=time.monotonic(), typing=True, reachedApplication=True)


# 1. ClutterText Alt+F2 insert with offset=-1 and empty anyData="" reads from AT-SPI Text.
entryNode = Node(":1.10", "/clutter", None)
roles[entryNode] = "text"
buffers[entryNode] = "ls"
entry = types.SimpleNamespace(
	label="altf2",
	role=controlTypes.Role.EDITABLETEXT,
	atspiRole="text",
	atspiStates=frozenset({"editable", "focused"}),
	states={controlTypes.State.EDITABLE},
	isProtected=False,
	node=entryNode,
)
eventHandler.lastQueuedFocusObject = entry
api.getFocusObject = lambda: entry
keyS = makeKey("s")
typedChars._lastKeyDown = lambda: keyS
typedChars.handleTextChange(entry, "insert", -1, 1, "")
flush()
afterClutterInsert = list(events)

# 2. Empty insert whose Text read also fails must NOT poison _textChangeNodes, so fallback still runs.
silentNode = Node(":1.10", "/silent", None)
roles[silentNode] = "text"
buffers[silentNode] = ""
silent = types.SimpleNamespace(
	label="silent",
	role=controlTypes.Role.EDITABLETEXT,
	atspiRole="text",
	atspiStates=frozenset({"editable", "focused"}),
	states={controlTypes.State.EDITABLE},
	isProtected=False,
	node=silentNode,
)
eventHandler.lastQueuedFocusObject = silent
api.getFocusObject = lambda: silent
api.isTypingProtected = lambda: False
keyQ = makeKey("q")
typedChars._lastKeyDown = lambda: keyQ
typedChars.handleTextChange(silent, "insert", -1, 1, "")
flush()
poisoned = silentNode.key in typedChars._textChangeNodes
typedChars._fallbackEcho(keyQ)
afterFallback = list(events)

# 3. _noteTypingKey does not queue fallback at all when focus is a terminal, and never triggers
# AutoPropertyObject getters (e.g. focus.role -> atspiRole) from the key source's non-main thread.
termNode = Node(":1.11", "/term", None)
term = types.SimpleNamespace(label="term", role=controlTypes.Role.TERMINAL, node=termNode)
api.getFocusObject = lambda: term
from linuxPlatform import inputHook
keyT = makeKey("t")
inputHook.deliveringKey = lambda: keyT
queued.clear()
typedChars._noteTypingKey(True)
termQueued = len(queued)


class StrictFocus:
	roleCalls = 0

	@property
	def role(self):
		self.roleCalls += 1
		return controlTypes.Role.CHECKBOX


strictFocus = StrictFocus()
api.getFocusObject = lambda: strictFocus
keySpace = makeKey(" ")
inputHook.deliveringKey = lambda: keySpace
typedChars._noteTypingKey(True)
strictRoleCalls = strictFocus.roleCalls

result = {
	"afterClutterInsert": afterClutterInsert,
	"poisoned": poisoned,
	"afterFallback": afterFallback,
	"termQueued": termQueued,
	"strictRoleCalls": strictRoleCalls,
}
""",
	)
	assert value["afterClutterInsert"] == [["typedCharacter", "altf2", "s"]]
	assert value["poisoned"] is False
	assert value["afterFallback"] == [
		["typedCharacter", "altf2", "s"],
		["typedCharacter", "silent", "q"],
	]
	assert value["termQueued"] == 0
	assert value["strictRoleCalls"] == 0


def test_textWithheldForAnUnreadRoleIsNoStar(tmp_path: Path):
	"""An insert into a field whose text was withheld only because its role could not be read, as of a
	busy program still marked hung, is not echoed as the protected character: the field is not a
	password field. A password field's still is."""
	value = _run(
		tmp_path,
		r"""
import queueHandler

queued = []
queueHandler.queueFunction = lambda q, fn, *a, **kw: queued.append((fn, a, kw))
events = []
eventHandler.executeEvent = lambda name, obj, **kw: events.append((obj.label, kw.get("ch")))
typedChars._interruptsForCharacters = lambda: False
typedChars._layoutUsesInputMethod = lambda: False
config.conf = {
	"keyboard": {
		"speakTypedCharacters": TypingEcho.EDIT_CONTROLS.value,
		"speakTypedWords": TypingEcho.OFF.value,
		"speechInterruptForCharacters": False,
	},
}
result = {}
for label, protected in (("plain", False), ("password", True)):
	node = Node(":1.12", f"/{label}", None)
	field = types.SimpleNamespace(
		label=label,
		role=controlTypes.Role.PASSWORDEDIT if protected else controlTypes.Role.EDITABLETEXT,
		atspiRole="password text" if protected else "text",
		atspiStates=frozenset({"editable", "focused"}),
		states={controlTypes.State.EDITABLE},
		isProtected=protected,
		toolkit="gtk",
		node=node,
	)
	eventHandler.lastQueuedFocusObject = field
	api.getFocusObject = lambda field=field: field
	key = types.SimpleNamespace(text="s", time=time.monotonic(), typing=True, reachedApplication=True)
	typedChars._lastKeyDown = lambda key=key: key
	typedChars.handleTextChange(field, "insert", 0, 1, None)
	while queued:
		fn, a, kw = queued.pop(0)
		fn(*a, **kw)
	result[label] = [ch for name, ch in events if name == label]
""",
	)
	assert value == {"plain": [], "password": ["*"]}, value
