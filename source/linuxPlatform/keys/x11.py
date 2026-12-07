"""Keys from the X server, read on a thread of their own through a connection of their own.

Every key press and release comes from XInput 2 events selected on the root window: the slave
keyboard's own events, which carry key repeat and the XKB state the key was pressed in, and raw
events, which no client can hide. A raw event whose slave event does not follow is delivered on its
own, since an application that selects slave events on its window stops them reaching the root.

The NVDA keys, the numpad review keys and the keys of browse mode are taken with synchronous passive
grabs on the window that has the keyboard focus, moved as the focus moves; everything else reaches
the application too, and is marked as having done so. The X server holds the whole keyboard on a
grabbed press until this source answers it, and goes on holding it on every key that comes while the
grab lasts, which is until the grabbed key is released: a key NVDA takes is kept, and the next one
held in its turn, so that a chord with the NVDA key held is NVDA's alone; a key NVDA passes, as the
Windows hook lets through what its callback does not block, is replayed to the application as it
was typed, which ends the grab. A key is never typed again in its place: the X server drops a press
from one device of a key another device holds down, which is every key a person still holds.

NVDA's answer comes from the decider, a thread that hands every key to NVDA in order; the X thread
only reads events and answers them, and answers a held press NVDA has not answered within
CAPTURE_TIMEOUT by itself, so that a slow NVDA costs the user a delay and never a key: a key of
browse mode is replayed, a key under the NVDA key kept for NVDA, as the NVDA key's own presses are.
Should this whole process stop, no thread is left to answer, and
the keyboard would stay held: a guard, a process of its own that this one feeds a heartbeat, then
lets the keyboard go and closes this source's connection to the X server; the source connects again
once it runs again.

Beside the kernel source, the keys of linda-keyd's virtual keyboard are decided already: the kernel
source gave each press to NVDA, and the helper put out only what NVDA passed. Such a press, its
repeats and its release follow the X server's state here and go no further; one a grab of this
source catches is replayed to the application at once, never held for NVDA.
"""

import itertools
import json
import os
import queue
import select
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import NamedTuple

from logHandler import log
from xkbcommon import xkb
from Xlib import X, display, error
from Xlib.ext import res, xinput, xtest
from Xlib.protocol import rq

from . import ALTGR_CONTROL_SCAN, CAPTURE_MODES, CaptureMode, GestureKey, KeyEvent, keyMap

XKB_EXTENSION = "XKEYBOARD"
#: XkbUseCoreKbd: the keyboard the core protocol uses, the master keyboard.
XKB_CORE_KEYBOARD = 0x100
#: XIAnyKeycode and XIAnyModifier: wildcards for XI2 passive key grabs and ungrabs.
XI_ANY_KEYCODE = 0
XI_ANY_MODIFIER = 1 << 31
#: Every state of the eight core modifiers, which a chord's grab of every key is made with, one grab
#: each, rather than with XIAnyModifier. Xorg 21.1 crashes when a client that holds an XI2 grab of any
#: key with any modifier on a window lets go of, or grabs again, one key with given modifiers there:
#: DeletePassiveGrabFromList gives CreateGrab the grab's core event mask for its XI2 one, which ended
#: the whole session as Pluma's Find dialog opened (issue 145). A grab of any key with given modifiers
#: is only narrowed there.
CHORD_MODIFIERS = list(range(256))

#: XIGrabModifierInfo in XIPassiveGrabDevice's reply (8 bytes per refused modifier).
_GrabModifierInfo = rq.Struct(
	rq.Card32("modifiers"),
	rq.Card8("status"),
	rq.Pad(3),
)


class _XIPassiveGrabDevice(rq.ReplyRequest):
	"""XIPassiveGrabDevice with its full XIGrabModifierInfo reply list, so deferred pipelined grabs
	can see every modifier the X server refused.

	XI2 passive grabs (rather than core XGrabKey) are used because Xorg clears the XKB group bits
	(0x6000) in the frozen core event's state when a core passive grab activates, causing
	ReplayKeyboard to deliver secondary-layout keystrokes as group 0 (the first layout) to apps.
	"""

	_request = xinput.XIPassiveGrabDevice._request
	_reply = rq.Struct(
		rq.ReplyCode(),
		rq.Pad(1),
		rq.Card16("sequence_number"),
		rq.ReplyLength(),
		rq.LengthOf("modifiers", 2),
		rq.Pad(22),
		rq.List("modifiers", _GrabModifierInfo),
	)


class _XIAllowEvents(rq.Request):
	"""XI 2.2 XIAllowEvents, to keep (SyncDevice) or replay (ReplayDevice) a grabbed press."""

	_request = rq.Struct(
		rq.Card8("opcode"),
		rq.Opcode(53),
		rq.RequestLength(),
		rq.Card32("time"),
		rq.Card16("deviceid"),
		rq.Card8("event_mode"),
		rq.Pad(1),
		rq.Card32("touchid"),
		rq.Window("grab_window"),
	)


class _XkbUseExtension(rq.ReplyRequest):
	"""The request the X server must have from a client before any other of the XKB extension."""

	_request = rq.Struct(
		rq.Card8("opcode"),
		rq.Opcode(0),
		rq.RequestLength(),
		rq.Card16("wantedMajor"),
		rq.Card16("wantedMinor"),
	)
	_reply = rq.Struct(
		rq.ReplyCode(),
		rq.Bool("supported"),
		rq.Card16("sequence_number"),
		rq.ReplyLength(),
		rq.Card16("serverMajor"),
		rq.Card16("serverMinor"),
		rq.Pad(20),
	)


class _XkbSelectEvents(rq.Request):
	"""Ask the X server for XKB's events, here every detail of the kinds named."""

	_request = rq.Struct(
		rq.Card8("opcode"),
		rq.Opcode(1),
		rq.RequestLength(),
		rq.Card16("deviceSpec"),
		rq.Card16("affectWhich"),
		rq.Card16("clear"),
		rq.Card16("selectAll"),
		rq.Card16("affectMap"),
		rq.Card16("map"),
	)


class _XkbGetControls(rq.ReplyRequest):
	"""A keyboard's XKB controls: the repeat, AccessX's sticky, slow and bounce keys and their timeout,
	mouse keys, and which of them are on."""

	_request = rq.Struct(
		rq.Card8("opcode"),
		rq.Opcode(6),
		rq.RequestLength(),
		rq.Card16("deviceSpec"),
		rq.Pad(2),
	)
	_reply = rq.Struct(
		rq.ReplyCode(),
		rq.Card8("deviceID"),
		rq.Card16("sequence_number"),
		rq.ReplyLength(),
		rq.Card8("mouseKeysDfltBtn"),
		rq.Card8("numGroups"),
		rq.Card8("groupsWrap"),
		rq.Card8("internalMods"),
		rq.Card8("ignoreLockMods"),
		rq.Card8("internalRealMods"),
		rq.Card8("ignoreLockRealMods"),
		rq.Pad(1),
		rq.Card16("internalVirtualMods"),
		rq.Card16("ignoreLockVirtualMods"),
		rq.Card16("repeatDelay"),
		rq.Card16("repeatInterval"),
		rq.Card16("slowKeysDelay"),
		rq.Card16("debounceDelay"),
		rq.Card16("mouseKeysDelay"),
		rq.Card16("mouseKeysInterval"),
		rq.Card16("mouseKeysTimeToMax"),
		rq.Card16("mouseKeysMaxSpeed"),
		rq.Int16("mouseKeysCurve"),
		rq.Card16("accessXOptions"),
		rq.Card16("accessXTimeout"),
		rq.Card16("accessXTimeoutOptionsMask"),
		rq.Card16("accessXTimeoutOptionsValues"),
		rq.Pad(2),
		rq.Card32("accessXTimeoutMask"),
		rq.Card32("accessXTimeoutValues"),
		rq.Card32("enabledControls"),
		rq.FixedBinary("perKeyRepeat", 32),
	)


class _XkbSetControls(rq.Request):
	"""Set a keyboard's XKB controls, those changeControls names and the on or off of those
	affectEnabledControls names."""

	_request = rq.Struct(
		rq.Card8("opcode"),
		rq.Opcode(7),
		rq.RequestLength(),
		rq.Card16("deviceSpec"),
		rq.Card8("affectInternalRealMods"),
		rq.Card8("internalRealMods"),
		rq.Card8("affectIgnoreLockRealMods"),
		rq.Card8("ignoreLockRealMods"),
		rq.Card16("affectInternalVirtualMods"),
		rq.Card16("internalVirtualMods"),
		rq.Card16("affectIgnoreLockVirtualMods"),
		rq.Card16("ignoreLockVirtualMods"),
		rq.Card8("mouseKeysDfltBtn"),
		rq.Card8("groupsWrap"),
		rq.Card16("accessXOptions"),
		rq.Pad(2),
		rq.Card32("affectEnabledControls"),
		rq.Card32("enabledControls"),
		rq.Card32("changeControls"),
		rq.Card16("repeatDelay"),
		rq.Card16("repeatInterval"),
		rq.Card16("slowKeysDelay"),
		rq.Card16("debounceDelay"),
		rq.Card16("mouseKeysDelay"),
		rq.Card16("mouseKeysInterval"),
		rq.Card16("mouseKeysTimeToMax"),
		rq.Card16("mouseKeysMaxSpeed"),
		rq.Int16("mouseKeysCurve"),
		rq.Card16("accessXTimeout"),
		rq.Card32("accessXTimeoutMask"),
		rq.Card32("accessXTimeoutValues"),
		rq.Card16("accessXTimeoutOptionsMask"),
		rq.Card16("accessXTimeoutOptionsValues"),
		rq.FixedBinary("perKeyRepeat", 32),
	)


#: XKB's ControlsNotify.
XKB_CONTROLS_NOTIFY = 3
#: XkbAllBooleanCtrlsMask: the controls that are on or off, from the repeat to the group lock's.
XKB_BOOLEAN_CONTROLS = 0x1FFF
#: The controls' values copied to the virtual keyboard: the repeat's, slow keys', bounce keys',
#: sticky keys', mouse keys', AccessX's keys, timeout and feedback, the bell's, the per-key repeat, and
#: which are on; not the modifiers and groups, which are the layout's.
XKB_COPIED_CONTROLS = 0x1FF | 1 << 30 | 1 << 31
#: The fields of _XkbGetControls's reply that _XkbSetControls takes by the same name.
CONTROL_FIELDS = (
	"mouseKeysDfltBtn",
	"accessXOptions",
	"repeatDelay",
	"repeatInterval",
	"slowKeysDelay",
	"debounceDelay",
	"mouseKeysDelay",
	"mouseKeysInterval",
	"mouseKeysTimeToMax",
	"mouseKeysMaxSpeed",
	"mouseKeysCurve",
	"accessXTimeout",
	"accessXTimeoutMask",
	"accessXTimeoutValues",
	"accessXTimeoutOptionsMask",
	"accessXTimeoutOptionsValues",
	"perKeyRepeat",
)


def _controls(reply) -> tuple:
	return (*(getattr(reply, name) for name in CONTROL_FIELDS), reply.enabledControls & XKB_BOOLEAN_CONTROLS)


class _XkbPerClientFlags(rq.ReplyRequest):
	"""Set how the X server reports keys to this connection alone."""

	_request = rq.Struct(
		rq.Card8("opcode"),
		rq.Opcode(21),
		rq.RequestLength(),
		rq.Card16("deviceSpec"),
		rq.Pad(2),
		rq.Card32("change"),
		rq.Card32("value"),
		rq.Card32("ctrlsToChange"),
		rq.Card32("autoCtrls"),
		rq.Card32("autoCtrlValues"),
	)
	_reply = rq.Struct(
		rq.ReplyCode(),
		rq.Card8("deviceID"),
		rq.Card16("sequence_number"),
		rq.ReplyLength(),
		rq.Card32("supported"),
		rq.Card32("value"),
		rq.Card32("autoCtrls"),
		rq.Card32("autoCtrlValues"),
		rq.Pad(8),
	)


#: XkbPCF_DetectableAutoRepeatMask: a key repeating sends presses alone, with no release between.
XKB_DETECTABLE_AUTO_REPEAT = 1


class _XkbLatchLockState(rq.Request):
	"""Set the locked modifiers without a key, so that no grab and no application sees one."""

	_request = rq.Struct(
		rq.Card8("opcode"),
		rq.Opcode(5),
		rq.RequestLength(),
		rq.Card16("deviceSpec"),
		rq.Card8("affectModLocks"),
		rq.Card8("modLocks"),
		rq.Bool("lockGroup"),
		rq.Card8("groupLock"),
		rq.Card8("affectModLatches"),
		rq.Card8("modLatches"),
		rq.Pad(1),
		rq.Bool("latchGroup"),
		rq.Int16("groupLatch"),
	)


class _XkbGetState(rq.ReplyRequest):
	"""The keyboard's modifiers as the X server has them now, rather than as the last event had them."""

	_request = rq.Struct(
		rq.Card8("opcode"),
		rq.Opcode(4),
		rq.RequestLength(),
		rq.Card16("deviceSpec"),
		rq.Pad(2),
	)
	_reply = rq.Struct(
		rq.ReplyCode(),
		rq.Card8("deviceID"),
		rq.Card16("sequence_number"),
		rq.ReplyLength(),
		rq.Card8("mods"),
		rq.Card8("baseMods"),
		rq.Card8("latchedMods"),
		rq.Card8("lockedMods"),
		rq.Pad(20),
	)


#: Modifiers that make a key a command rather than typing: Control, Alt and Super, as X maps them.
COMMAND_MODS = X.ControlMask | X.Mod1Mask | X.Mod4Mask
#: Num Lock's modifier, as X maps it.
NUM_LOCK_MASK = X.Mod2Mask
#: Modifiers a numpad review grab is made with every combination of: Shift, which NVDA's review
#: commands use, and the locks and AltGr, which would otherwise make the grab miss.
NUMPAD_GRAB_MODS = (X.ShiftMask, X.LockMask, X.Mod3Mask, X.Mod5Mask)
#: Those numpad Insert is grabbed with every combination of as an NVDA key: the NVDA key's chords are
#: begun with Control, Alt or Super held as often as with the NVDA key. Num Lock is left out, with
#: which the key types 0.
NUMPAD_INSERT_GRAB_MODS = (*NUMPAD_GRAB_MODS, X.ControlMask, X.Mod1Mask, X.Mod4Mask)
#: evdev codes of the numpad review keys: 1 to 9, plus, divide and multiply.
NUMPAD_REVIEW_KEYS = (71, 72, 73, 75, 76, 77, 79, 80, 81, 78, 98, 55)
INSERT_KEY = 110
NUMPAD_INSERT_KEY = 82
CAPS_LOCK_KEY = 58
#: Key codes of the keys that can be the NVDA key.
NVDA_MODIFIER_KEYCODES = frozenset(evdev + 8 for evdev in (INSERT_KEY, NUMPAD_INSERT_KEY, CAPS_LOCK_KEY))
#: config.configFlags.NVDAKey, which this must not import: config imports far too much for a thread
#: started this early to wait on.
CAPS_LOCK, NUMPAD_INSERT, EXTENDED_INSERT = 1, 2, 4
#: Seconds a raw event waits for its slave event before it is delivered on its own.
RAW_WAIT = 0.02
#: Seconds a key injected here is waited for, to drop its echo.
ECHO_WAIT = 2.0
#: XI 2.2, or master raw events vanish while a client holds a grab.
XI_VERSION = (2, 2)
RULES_NAMES_PROPERTY = "_XKB_RULES_NAMES"
#: What a keymap is built from when the root window does not say.
DEFAULT_RULES_NAMES = ("evdev", "pc105", "us", "", "")
#: Virtual-key codes of keys that are kept while a grab of this source holds the keyboard, whatever
#: NVDA says: the modifiers, which change nothing but the state the next key comes in, so that a chord
#: goes on being NVDA's, and the locks, whose state the X server changed as they went down.
KEPT_UNDER_GRAB = frozenset(
	keyMap.VK[name]
	for name in (
		"SHIFT",
		"CONTROL",
		"MENU",
		"LSHIFT",
		"RSHIFT",
		"LCONTROL",
		"RCONTROL",
		"LMENU",
		"RMENU",
		"LWIN",
		"RWIN",
		"CAPITAL",
		"NUMLOCK",
		"SCROLL",
	)
)
#: Virtual-key codes of the modifiers a key is typed with.
MODIFIER_VKS = KEPT_UNDER_GRAB - {keyMap.VK[name] for name in ("CAPITAL", "NUMLOCK", "SCROLL")}
#: Virtual-key code of each lock key: the modifier it locks, as X maps it.
LOCK_MASKS = {keyMap.VK["CAPITAL"]: X.LockMask, keyMap.VK["NUMLOCK"]: NUM_LOCK_MASK}
#: The generic modifier each left or right one also holds down, for keyState.
GENERIC_FOR = {
	keyMap.VK["LSHIFT"]: keyMap.VK["SHIFT"],
	keyMap.VK["RSHIFT"]: keyMap.VK["SHIFT"],
	keyMap.VK["LCONTROL"]: keyMap.VK["CONTROL"],
	keyMap.VK["RCONTROL"]: keyMap.VK["CONTROL"],
	keyMap.VK["LMENU"]: keyMap.VK["MENU"],
	keyMap.VK["RMENU"]: keyMap.VK["MENU"],
}

#: Seconds an event's X server time may lie behind now and be taken for this machine's monotonic clock.
EVENT_TIME_SPAN = 60.0
#: Seconds the X server holds the keyboard on a grabbed press for NVDA's answer before this source
#: answers it without NVDA.
CAPTURE_TIMEOUT = 0.1
#: Seconds a press taken for one the X server will hold waits for it to be held; it is not when
#: another program had the keyboard grabbed as the key went down, or when a key before it was replayed.
CAPTURE_EXPIRY = 0.25
#: What a grab was made for, which says what becomes of a press under it that NVDA does not answer in
#: time: an NVDA key's, kept for NVDA, or browse mode's, replayed to the application.
NVDA_GRAB, CAPTURE_GRAB = "nvda", "capture"
#: Seconds the X server holds the keyboard on a key of a document whose window has just got the focus
#: back, for NVDA's focus to reach the document, before the key is decided without it.
DOCUMENT_WAIT = 0.5
#: Seconds a document's keys stay grabbed on a window the focus came back to without NVDA's focus
#: saying that it is in the document again.
DOCUMENT_GRACE = 1.5
#: Each captured combination is grabbed once with each of these, so that the locks do not make the
#: grab miss. AnyModifier would cover them too, but the window manager's own grabs refuse it.
LOCK_COMBINATIONS = (0, X.LockMask, NUM_LOCK_MASK, X.LockMask | NUM_LOCK_MASK)
#: evdev code: the modifier combinations it is captured with in browse mode, besides the character
#: keys. These are browse mode's own keys: cursorManager's, browseMode's, and its quick navigation.
BROWSE_KEYS: dict[int, tuple[str, ...]] = {
	# Up and down arrows: line, paragraph, selection and, with Alt, sentence.
	103: ("", "control", "shift", "shift+control", "alt"),
	108: ("", "control", "shift", "shift+control", "alt"),
	# Left and right arrows.
	105: ("", "control", "shift", "shift+control"),
	106: ("", "control", "shift", "shift+control"),
	# Page up and down.
	104: ("", "shift"),
	109: ("", "shift"),
	# Home and End.
	102: ("", "control", "shift", "shift+control"),
	107: ("", "control", "shift", "shift+control"),
	# Enter and numpad Enter, to activate or to pass through.
	28: ("", "control", "shift", "shift+control", "alt"),
	96: ("", "control", "shift", "shift+control", "alt"),
	1: ("",),
	15: ("", "shift"),
	# The applications key, and Shift+F10.
	127: ("", "shift"),
	68: ("shift",),
}
#: Virtual-key codes captured with Control in browse mode: select all and copy.
BROWSE_CONTROL_LETTERS = ("A", "C")
#: Modifier combinations every key that types a character is captured with in browse mode, each at
#: the level of the key's layout of the same index.
CHARACTER_COMBINATIONS = ("", "shift", "altgr", "shift+altgr")
#: The characters list mode leaves to the application: GTK's tree view expands and collapses rows with
#: "+", "-", "*" and "/", and its file chooser opens the field for a location typed on "/", "~" and ".".
LIST_APPLICATION_CHARACTERS = frozenset("+-*/~.")
SPACE_KEY = 57
#: Modifier names of NVDA's gestures, as X maps them.
GESTURE_MASKS = {"shift": X.ShiftMask, "control": X.ControlMask, "alt": X.Mod1Mask, "windows": X.Mod4Mask}
#: evdev code: modifier combinations captured in focus mode, where Escape goes back to browse mode.
FOCUS_KEYS: dict[int, tuple[str, ...]] = {1: ("",)}

#: Seconds between attempts to hold the keyboard, as for input help, while another program holds it.
HOLD_RETRY = 0.1
#: Seconds between heartbeats to the guard while it guards.
HEARTBEAT_INTERVAL = 0.5
#: Seconds of silence after which the guard frees the keyboard.
GUARD_SILENCE = 2.0
#: Attempts, a second apart, to connect again after the X server closed the connection.
RECONNECT_ATTEMPTS = 10
#: The guard. It shares nothing with NVDA's interpreter, so that it runs whatever NVDA's threads do.
#: Its standard input carries the heartbeat, "STATE RESOURCE MASTERS WINDOW...": STATE 1 while the
#: keyboard can be held and 0 while it cannot, RESOURCE one of the source's connection, MASTERS the
#: comma-separated XI2 master keyboard IDs, each WINDOW one that keys are grabbed on. After
#: GUARD_SILENCE without one while the keyboard can be held, it frees the keyboard and closes that
#: connection; it ends when its input does.
#:
#: Closing the connection alone would free the keyboard but lose every key held up behind the
#: captured press: the X server ends a closing client's active grab before its passive ones, and
#: each held-up press then activates a passive grab of the client that is going and goes with it.
#: So the guard first writes to the source's own connection, whose socket it was handed, the
#: requests the source would have made: release every XI2 passive key grab on the root and on the
#: windows, replay the held press on each master keyboard to the application, and let go of the
#: keyboard. The source's next request would then be numbered wrongly, which is one more reason to
#: close the connection after them. They end with a change of a property of the root's, which the
#: guard waits to see before it closes that connection from its own: the X server reads the two
#: connections in no set order, and closed first, the source's connection took the held press with
#: it, the presses behind it reaching the application without it.
GUARD_PROGRAM = r"""
import json, os, select, struct, sys, time
socket, root = int(sys.argv[1]), int(sys.argv[2])
sys.path[:0] = json.loads(sys.argv[3])
silence = float(sys.argv[4])
xiOpcode = int(sys.argv[5])
from Xlib import X, Xatom, display, error
from Xlib.xobject.resource import Resource


def free(windows, masters):
	# XIPassiveUngrabDevice (opcode 55), XIAllowEvents (opcode 53, ReplayDevice=2), XIUngrabDevice
	# (opcode 52), and core UngrabKeyboard (opcode 32, for input help), in the byte order the
	# source's connection uses: this machine's.
	requests = b"".join(
		struct.pack("=BBHIIHHBxxxI", xiOpcode, 55, 6, grabWindow, 0, master, 1, 1, 1 << 31)
		for grabWindow in {root, *windows} - {0}
		for master in masters
		if master
	)
	for master in masters:
		if master:
			requests += struct.pack("=BBHIHBxII", xiOpcode, 53, 5, X.CurrentTime, master, 2, 0, 0)
			requests += struct.pack("=BBHIHxx", xiOpcode, 52, 3, X.CurrentTime, master)
	requests += struct.pack("=BxHI", 32, 2, X.CurrentTime)
	# ChangeProperty of nothing, as a mark that the X server has done the rest.
	requests += struct.pack("=BBHIIIBxxxI", 18, X.PropModeReplace, 6, root, done, Xatom.STRING, 8, 0)
	try:
		os.write(socket, requests)
	except OSError:
		pass


def drain():
	# Every event the X server has sent read, of which only the mark counts: whether it came.
	marked = False
	while connection.pending_events():
		event = connection.next_event()
		marked = marked or (event.type == X.PropertyNotify and event.atom == done)
	return marked


def awaitDone(deadline):
	while not drain():
		left = deadline - time.monotonic()
		if left <= 0:
			return
		select.select([connection.fileno()], [], [], left)


connection = display.Display()
done = connection.intern_atom("_LINDA_KEY_GUARD")
# Selected from the start, so that the mark needs no round trip as the keyboard is freed; every other
# change of a root property is read and let go of as it comes, so that none waits in the socket or in
# the X server, the guard running for as long as NVDA does.
connection.screen().root.change_attributes(event_mask=X.PropertyChangeMask)
connection.sync()
guarding, resource, masters, windows, heard, pending = False, 0, [], [], time.monotonic(), b""
while True:
	timeout = max(0.0, heard + silence - time.monotonic()) if guarding and resource else None
	readable, _w, _x = select.select([0, connection.fileno()], [], [], timeout)
	if connection.fileno() in readable:
		drain()
	if 0 in readable:
		chunk = os.read(0, 4096)
		if not chunk:
			# NVDA has gone, or let the connection go; this guard's copy of the socket is the last.
			if guarding:
				free(windows, masters)
			break
		*lines, pending = (pending + chunk).split(b"\n")
		for line in lines:
			state, number, masterText, *grabWindows = line.split() + [b"0", b"0"]
			guarding = state == b"1"
			resource = int(number)
			masters = [int(m) for m in masterText.split(b",") if m]
			windows = [int(w) for w in grabWindows]
			heard = time.monotonic()
	elif guarding and resource and time.monotonic() >= heard + silence:
		free(windows, masters)
		try:
			awaitDone(time.monotonic() + 1)
			Resource(connection.display, resource).kill_client()
			connection.sync()
		except error.XError:
			pass
		resource = 0
"""


def captureSet(
	translator: keyMap.Translator, mode: CaptureMode, gestureKeys: frozenset[GestureKey]
) -> dict[int, set[int]]:
	"""Key code: the modifier masks, without the locks, it is captured with in mode, browse, focus or
	list, in the layout translator has: the mode's own keys, and gestureKeys, those bound in it.

	List mode takes the keys that type characters alone, as a Windows list view searches by them: not
	Space, which selects there, nor any key with Control or Alt, which are the application's shortcuts,
	nor those that type LIST_APPLICATION_CHARACTERS, which GTK's lists act on themselves.
	"""
	masks = {"": 0, "shift": X.ShiftMask, "control": X.ControlMask, "alt": X.Mod1Mask}
	levelThree = translator.levelThreeMask()
	if levelThree:
		masks["altgr"] = levelThree

	def combinations(names: tuple[str, ...]) -> set[int]:
		found = set()
		for name in names:
			parts = name.split("+") if name else [""]
			if all(part in masks for part in parts):
				found.add(sum(masks[part] for part in parts))
		return found

	wanted: dict[int, set[int]] = {}
	if mode == "list":
		keys: dict[int, tuple[str, ...]] = dict.fromkeys(keyMap.LAYOUT, CHARACTER_COMBINATIONS)
	else:
		keys = dict(FOCUS_KEYS) if mode == "focus" else dict(BROWSE_KEYS)
	if mode == "browse":
		for evdev in (*keyMap.LAYOUT, SPACE_KEY):
			keys[evdev] = tuple(dict.fromkeys(keys.get(evdev, ()) + CHARACTER_COMBINATIONS))
	for evdev, names in keys.items():
		wanted.setdefault(evdev + 8, set()).update(combinations(names))
	if mode == "list":
		for evdev in keyMap.LAYOUT:
			for level, name in enumerate(CHARACTER_COMBINATIONS):
				if translator.levelText(evdev + 8, level) in LIST_APPLICATION_CHARACTERS:
					wanted[evdev + 8] -= combinations((name,))
	if mode == "browse":
		for letter in BROWSE_CONTROL_LETTERS:
			keycode = translator.keycodeFor(ord(letter), False)
			if keycode is not None:
				wanted.setdefault(keycode, set()).add(X.ControlMask)
	_addGestures(translator, gestureKeys, wanted)
	return wanted


def boundSet(translator: keyMap.Translator, gestureKeys: frozenset[GestureKey]) -> dict[int, set[int]]:
	"""Key code: the modifier masks, without the locks, of the keys bound to NVDA's scripts in every
	program, as a global plugin binds F12, in the layout translator has. They are NVDA's wherever the
	focus is, a document or not, apart from the NVDA keys and the numpad review keys, which are grabbed
	whatever the modifiers and stay theirs."""
	wanted: dict[int, set[int]] = {}
	_addGestures(translator, gestureKeys, wanted)
	for evdev in (INSERT_KEY, NUMPAD_INSERT_KEY, CAPS_LOCK_KEY, *NUMPAD_REVIEW_KEYS):
		wanted.pop(evdev + 8, None)
	return wanted


def _addGestures(
	translator: keyMap.Translator, gestureKeys: frozenset[GestureKey], wanted: dict[int, set[int]]
) -> None:
	for names, vk, extended in gestureKeys:
		keycode = translator.keycodeFor(vk, extended)
		if keycode is not None and names <= GESTURE_MASKS.keys():
			wanted.setdefault(keycode, set()).add(sum(GESTURE_MASKS[name] for name in names))


def _logError(message: str) -> None:
	"""log.exception, for a thread that must outlive it: logging an error reads NVDA's configuration,
	for whether to play the error sound, and raises while a reset of the configuration leaves none."""
	try:
		log.exception(message)
	except Exception:  # noqa: BLE001, S110
		pass


class CaptureState(NamedTuple):
	"""Where this source captures a document's keys, for the kernel source to send each of its keys
	where these grabs would: replaced whole on the X thread as it changes, read from any thread. It is
	as of the last events of the X server's that the X thread has read, a millisecond or so behind the
	X server while the interpreter is free."""

	#: The window the keys are grabbed on, 0 while none is.
	window: int
	#: The process of that window, as the grabs were made.
	windowProcess: int | None
	#: Whether that window has the keyboard focus, so that the grabs take the keys typed.
	focused: bool
	#: The mode in force, and the document's mode as the focus left the window, while it is away.
	mode: CaptureMode
	dormant: CaptureMode | None
	#: Until when the keys are those of a document whose window the focus came back to before NVDA's
	#: focus did, a key of which is held for NVDA's focus up to DOCUMENT_WAIT; None while they are not.
	documentUntil: float | None
	#: The process NVDA last said the document is of, when it said.
	processID: int | None
	#: The top-level window that window is inside, when it is another, 0 otherwise: the focus reaching
	#: it from outside is the document's coming back, and its keys are grabbed there while it has it.
	top: int = 0
	#: The process of the X client that made that window, as the X server has it, when it can say: for
	#: a program in a PID namespace of its own, as Flatpak runs one, the process NVDA has for the
	#: document, where windowProcess is the program's own number for itself.
	clientProcess: int | None = None


NO_CAPTURE = CaptureState(0, None, False, "off", None, None, None)
#: How the decider gives NVDA a key: as it is; as AltGr while the keyboard is held, after a left
#: Control; or not at all, as AltGr while it is not, which is nothing to NVDA but the level the next key
#: comes in.
PLAIN, ALTGR, SILENT = "plain", "altGr", "silent"


def altGrControl(event: KeyEvent) -> KeyEvent:
	"""Held for input help or for another computer, AltGr is what Windows' hook reports for it: a left
	Control of its own scan code, then right Alt, so that it types on a Windows computer that the keys
	are sent to."""
	return replace(
		event,
		vkCode=keyMap.VK["LCONTROL"],
		scanCode=ALTGR_CONTROL_SCAN,
		extended=False,
		text="",
		reachedApplication=False,
	)


@dataclass
class _Ticket:
	"""A press under a grab of this source, which the X server holds the keyboard on until it is
	answered."""

	keycode: int
	#: time.monotonic() when the source learnt of the press.
	arrival: float
	#: NVDA_GRAB or CAPTURE_GRAB: what the grab it comes under was made for.
	kind: str = CAPTURE_GRAB
	#: The key whose press made that grab active, this one's own when it did.
	grab: int = 0
	#: The modifiers it was pressed with, as X maps them.
	effective: int = 0
	#: The XI2 master keyboard device ID holding the keyboard for this press.
	device: int = 0
	#: True to replay the key to the application, False to keep it; None until NVDA says.
	verdict: bool | None = None
	#: Whether the X server's held press has come.
	frozen: bool = False
	#: Whether it has been answered, by its verdict or without one.
	answered: bool = False
	#: Whether it was replayed to the application.
	replayed: bool = False
	#: Whether it came while NVDA's focus had not yet reached the document its window holds.
	documentPending: bool = False
	#: Set once the X server's held press has come, or once it is known that none will.
	settled: threading.Event = field(default_factory=threading.Event)


class X11KeySource:
	"""A KeySource reading the X display named by DISPLAY."""

	def __init__(
		self,
		virtualKeyboard: str | None = None,
		decided: Callable[[float | None], bool] | None = None,
		onVirtualKeyboard: Callable[[], None] | None = None,
	) -> None:
		"""
		:param virtualKeyboard: The name of linda-keyd's virtual keyboard among the X server's devices.
		:param decided: Whether a press of that keyboard at the moment given, when the X server's time
			for it can be told, now otherwise, is one the helper's client has decided, called on the X
			thread for each; a device of that name is only ever ignored for it.
		:param onVirtualKeyboard: Called on the X thread whenever virtualKeyboardState changes.
		"""
		self._virtualName = virtualKeyboard
		self._decided = decided
		self._onVirtualKeyboard = onVirtualKeyboard
		#: Device IDs of the devices named as the virtual keyboard is, whatever their state.
		self._virtualDevices: set[int] = set()
		#: Replaced whole on the X thread, read from any: see virtualKeyboardState.
		self._virtualState: tuple[bool, bool] = (False, False)
		#: (device ID, key code) of each press decided already whose release has not come.
		self._decidedDown: set[tuple[int, int]] = set()
		#: (device ID, key code) of each key down on a device other than the virtual keyboard, as its
		#: events came, and their key codes, replaced whole: see keysDownElsewhere.
		self._elsewhere: set[tuple[int, int]] = set()
		self._elsewhereKeys: frozenset[int] = frozenset()
		self._lock = threading.Lock()
		self._commands: deque[Callable[[], None]] = deque()
		self._wakeRead, self._wakeWrite = os.pipe()
		#: Held to write to the wake pipe and to close it, so that no write goes to a number closed.
		self._wakeLock = threading.Lock()
		self._wakeOpen = True
		self._stopping = False
		self._thread: threading.Thread | None = None
		self._decider: threading.Thread | None = None
		#: (event, ticket, key code, modifiers, how) for the decider, in the order the keys came, how being
		#: PLAIN, ALTGR or SILENT; None ends it.
		self._decisions: queue.SimpleQueue[tuple[KeyEvent, _Ticket | None, int, int, str] | None] = (
			queue.SimpleQueue()
		)
		self._deliver: Callable[[KeyEvent], bool] | None = None
		self._display: display.Display | None = None
		self._rulesNames: tuple[str, ...] | None = None
		self._context = xkb.Context()
		self._translator: keyMap.Translator | None = None
		#: Virtual-key codes held down, with the generic modifiers among them.
		self._down: set[int] = set()
		#: Key codes held down, as their events came.
		self._keycodesDown: set[int] = set()
		#: Key codes held down on a keyboard, not by XTEST, which keys are sent through.
		self._keyboardDown: set[int] = set()
		#: Key codes held down by XTEST.
		self._xtestDown: set[int] = set()
		#: (key code, isUp, echo, modifiers) of keys to send once the keyboard has let go of the first
		#: one's key; modifiers are the key codes of those the keyboard held as a press was put off.
		self._unsent: deque[tuple[int, bool, bool, tuple[int, ...]]] = deque()
		#: Key code: the modifiers pressed here for it, as the keyboard had let go of them by the time
		#: it was sent, to be released after it.
		self._modifiersFor: dict[int, list[int]] = {}
		#: Key codes typeKey holds down.
		self._typedDown: set[int] = set()
		#: Whether Num Lock was on before typeKey changed it for a numpad key; None while it has not.
		self._numLockBefore: bool | None = None
		#: Virtual-key code of each lock key held down: whether its lock was on as it went down.
		self._locksHeld: dict[int, bool] = {}
		self._xtestDevices: set[int] = set()
		#: (key code, isUp) of injected keys whose echo has not come yet, with when each was sent.
		self._echoes: deque[tuple[float, int, bool]] = deque()
		#: (sent, key code) of keys passed or injected by the kernel source when the helper's virtual
		#: keyboard does not appear as a separate XInput device (as on gamescope's Xwayland).
		self._virtualEchoes: deque[tuple[float, int]] = deque()
		#: Raw events waiting for their slave event: (arrival, key code, isUp, source device).
		self._raw: deque[tuple[float, int, bool, int]] = deque()
		#: (key code, isUp) delivered from a raw event, whose late slave event must not come twice.
		self._rawDelivered: deque[tuple[float, int, bool, int]] = deque()
		#: (key code, isUp) of slave events that came before their raw event.
		self._slaveSeen: deque[tuple[float, int, bool, int]] = deque()
		self._rulesAtom: int | None = None
		self._pidAtom: int | None = None
		#: Whether the X server can name the process of the client that made a window.
		self._hasRes = False
		self._wmStateAtom: int | None = None
		self._activeWindowAtom: int | None = None
		self._xiOpcode: int | None = None
		#: XI2 master keyboard device IDs passive grabs are placed on.
		self._masterKeyboards: tuple[int, ...] = ()
		self._xkbOpcode: int | None = None
		#: XKB's first event number, while XKB is used.
		self._xkbEvent: int | None = None
		#: Key code: grab modifiers, for every key grabbed now; None means any modifiers.
		self._grabbed: dict[int, list[int] | None] = {}
		#: (modifier names, virtual-key code, extended) of the keys bound to NVDA's scripts in every
		#: program, and their key codes: the modifier masks they are captured with, without the locks, in
		#: the layout there is, replaced whole on the X thread and read by the decider.
		self._boundKeys: frozenset[GestureKey] = frozenset()
		self._boundSet: dict[int, set[int]] = {}
		#: Key code: the masks, the lock combinations among them, those keys are grabbed with now, on the
		#: window the NVDA keys are, which follows the focus: captured in every window, a document's or not.
		self._boundGrabbed: dict[int, set[int]] = {}
		#: The window the NVDA keys, the numpad review keys and the bound keys are grabbed on.
		self._keysWindow = None
		#: The key whose press makes or made a grab of this source active, which lasts until it is
		#: released or a press under it is replayed, as the keyboard's own events tell it, and so ahead
		#: of the X server while it holds the keyboard; None while there is none.
		self._grabKey: int | None = None
		#: What that grab was made for: NVDA_GRAB or CAPTURE_GRAB.
		self._grabKind = CAPTURE_GRAB
		#: (master device ID, key code) whose press made a grab of this source active, as the X server's
		#: own events under the grab tell it; None while there is none.
		self._serverGrab: tuple[int, int] | None = None
		#: The window another program's grab took the focus from, as the X server said; None while no
		#: other program is known to hold the keyboard. No grab of this source can take a key then.
		self._otherGrab: int | None = None
		#: The NVDA key held through a key NVDA passed, for whose hold every key is grabbed on the window
		#: the NVDA keys are; None while none is.
		self._chordKey: int | None = None
		#: The master keyboard this source holds by a grab of its own that took the place of an NVDA key's
		#: passive grab as a press under it was kept for NVDA, and the key codes that hold is for: the NVDA
		#: key's and those kept under it. None while there is no such hold.
		self._keptHold: int | None = None
		self._keptKeys: set[int] = set()
		self._held = False
		#: When to try again to hold the keyboard that another program held as it was asked for; None
		#: while there is no need.
		self._holdRetry: float | None = None
		#: What was last asked for, to be set up again on a new connection.
		self._consumedWanted: tuple[int, bool] | None = None
		self._holdWanted = False
		self._captureMode: CaptureMode = "off"
		#: The mode NVDA is in at the moment of a key, asked by the decider; None when it cannot say.
		self._modeNow: Callable[[], CaptureMode | None] | None = None
		#: (modifier names, virtual-key code, extended) of the gestures bound in browse mode and in
		#: focus mode beyond the fixed lists, as NVDA's gesture maps have them. List mode has none.
		self._gestureKeys: dict[str, frozenset[GestureKey]] = {"browse": frozenset(), "focus": frozenset()}
		#: Mode: its capture set, made once for each keyboard layout and set of gestures.
		self._modeSets: dict[str, dict[int, set[int]]] = {}
		#: Key code: the modifier masks it is captured with now, the lock combinations among them.
		self._captured: dict[int, set[int]] = {}
		#: The window the captured keys are grabbed on: the one with the keyboard focus.
		self._captureWindow = None
		#: Whether that window has the focus; the keys stay grabbed there while it has not, taking none.
		self._captureFocused = False
		#: The mode of the document in that window as the focus left it; None while it has the focus.
		self._dormantMode: CaptureMode | None = None
		#: The top-level window the capture window is inside, the one the window manager gives the focus
		#: to, while it is another window: GTK's programs, Firefox among them, keep the focus on a window
		#: of their own inside it, and move it there only after the window manager has given it to the
		#: top-level window, a tenth of a second later in the guests. None otherwise.
		self._captureTop = None
		#: Key code: the masks the captured keys are grabbed with on that top-level window, which the
		#: guard is told of with the other windows grabbed on. They are
		#: grabbed there while the focus is outside it, where they take nothing, so as to take the first
		#: key as the focus comes back to it, and while it has the focus itself, having come from outside;
		#: never while a window inside it has the focus, where a grab on its parent would move the focus
		#: for each key.
		self._topGrabbed: dict[int, set[int]] = {}
		#: Whether the focus is on that top-level window itself, having come there from outside it; and whether
		#: the captured keys are to be grabbed there now, which an NVDA key's chord letting go of every
		#: key on that window does not change.
		self._captureOnTop = False
		self._topWanted = False
		#: Until when the keys grabbed now are those of a document NVDA's focus has not reached again;
		#: None while they are not.
		self._documentPending: float | None = None
		self._loggedCapture: CaptureMode = "off"
		#: The process of the capture window, and the one NVDA last said the document is of.
		self._captureWindowProcess: int | None = None
		self._captureClientProcess: int | None = None
		self._captureProcess: int | None = None
		self._captureState = NO_CAPTURE
		#: Presses under a grab not yet answered, in the order they came.
		self._tickets: deque[_Ticket] = deque()
		#: Key code: what the decider told NVDA of the press of each key down, (vk, scan, extended,
		#: whether a left Control went before it as before AltGr, whether it was told at all), which its
		#: repeats and release are, whatever has changed since: NVDA counts the keys held by these.
		self._told: dict[int, tuple[int, int, bool, bool, bool]] = {}
		#: Key code: the virtual-key code each key down went down as, for keyState.
		self._downAs: dict[int, int] = {}
		self._guard: subprocess.Popen | None = None
		#: The guard's standard input, written without blocking.
		self._guardInput: int | None = None
		#: The resource of this connection the guard would close it by.
		self._guardResource = 0
		#: (time, text) of the last heartbeat sent.
		self._lastBeat: tuple[float, str] = (0.0, "")

	def start(
		self,
		deliver: Callable[[KeyEvent], bool],
		modeNow: Callable[[], CaptureMode | None] | None = None,
	) -> None:
		self._deliver = deliver
		self._modeNow = modeNow
		self._connect()
		self._startGuard()
		self._decider = threading.Thread(target=self._decide, name="X11KeySource decider", daemon=True)
		self._decider.start()
		self._thread = threading.Thread(target=self._run, name="X11KeySource", daemon=True)
		self._thread.start()

	def stop(self) -> None:
		self._stopping = True
		self._wake()
		self._decisions.put(None)
		threads = [thread for thread in (self._thread, self._decider) if thread is not None]
		for thread in threads:
			thread.join(2)
		self._thread = self._decider = None
		self._stopGuard()
		if any(thread.is_alive() for thread in threads):
			# The X thread still waits on the pipe: closed, its numbers could be given to another file the
			# thread would then read. It is left to the process's end.
			return
		with self._wakeLock:
			self._wakeOpen = False
			os.close(self._wakeRead)
			os.close(self._wakeWrite)

	def setConsumed(self, nvdaModifierKeys: int, numpadReview: bool) -> None:
		self._post(lambda: self._applyGrabs(nvdaModifierKeys, numpadReview))

	def setCapture(self, mode: CaptureMode, processID: int | None = None) -> None:
		self._post(lambda: self._setCapture(mode, processID))

	def setCaptureGestures(self, browse: frozenset[GestureKey], focus: frozenset[GestureKey]) -> None:
		self._post(lambda: self._setGestures(browse, focus))

	def setBoundKeys(self, keys: frozenset[GestureKey]) -> None:
		"""Capture these in every program, a document or not: the keys bound to NVDA's scripts wherever
		the focus is, as a global plugin binds F12. Each press of one waits for NVDA's answer, as a
		document's key does, and reaches the program only if NVDA passes it."""
		self._post(lambda: self._setBound(keys))

	def holdKeyboard(self, hold: bool) -> None:
		self._post(lambda: self._hold(hold))

	def awaitCommands(self, timeout: float) -> bool:
		"""Wait until the X thread has done what was asked of it before now, up to timeout seconds;
		whether it has."""
		done = threading.Event()
		self._post(done.set)
		return done.wait(timeout)

	def setCapsLock(self, on: bool) -> None:
		self._post(lambda: self._setCapsLock(on))

	def inject(self, vkCode: int, scanCode: int, extended: bool, isUp: bool) -> None:
		with self._lock:
			keycode = self._translator.keycodeFor(vkCode, extended, scanCode) if self._translator else None
			if keycode is None:
				log.debugWarning("No key on this keyboard sends the virtual key asked for")
				return
		self._post(lambda: self._fake(keycode, isUp))

	def typeKey(self, vkCode: int, extended: bool, isUp: bool, scanCode: int | None = None) -> None:
		self._post(lambda: self._typeKey(vkCode, extended, isUp, scanCode))

	def releaseTypedKeys(self) -> None:
		self._post(self._releaseTypedKeys)

	def keyState(self, vkCode: int) -> int:
		with self._lock:
			state = 0x8000 if vkCode in self._down else 0
			if vkCode in self._locksHeld:
				# A lock key locks as it goes down, and unlocks as it comes up when it was locked: the state
				# it leaves is the one to report while it is held, as Windows toggles as the key goes down.
				return state | int(not self._locksHeld[vkCode])
			led = {keyMap.VK["CAPITAL"]: "Caps Lock", keyMap.VK["NUMLOCK"]: "Num Lock"}.get(vkCode)
			if vkCode == keyMap.VK["SCROLL"]:
				led = "Scroll Lock"
			if led and self._translator is not None:
				try:
					if self._translator.state.led_name_is_active(led):
						state |= 1
				except xkb.XKBError:
					pass
			return state

	def charForVk(self, vkCode: int) -> int:
		with self._lock:
			return self._translator.mapVirtualKeyToChar(vkCode) if self._translator else 0

	def vkForChar(self, ch: str) -> tuple[int, int]:
		with self._lock:
			if self._translator is None:
				raise LookupError(ch)
			return self._translator.vkKeyScan(ch)

	def keyName(self, scanCode: int, extended: bool) -> str:
		with self._lock:
			return self._translator.keyName(scanCode, extended) if self._translator else ""

	def _post(self, command: Callable[[], None]) -> None:
		self._commands.append(command)
		self._wake()

	def _wake(self) -> None:
		with self._wakeLock:
			if not self._wakeOpen:
				return
			try:
				os.write(self._wakeWrite, b"\0")
			except OSError:
				pass

	def _connect(self) -> None:
		self._display = display.Display()
		try:
			if not self._display.has_extension("XInputExtension"):
				raise RuntimeError("the X server has no XInput extension")
			self._xiOpcode = self._display.display.get_extension_major(xinput.extname)
			version = xinput.XIQueryVersion(
				display=self._display.display,
				opcode=self._xiOpcode,
				major_version=XI_VERSION[0],
				minor_version=XI_VERSION[1],
			)
			if (version.major_version, version.minor_version) < XI_VERSION:
				raise RuntimeError(
					f"the X server has XInput {version.major_version}.{version.minor_version}, not 2.2",
				)
			root = self._display.screen().root
			# Slave key events are selected per slave keyboard in _findXtestDevices (not AllDevices),
			# so that master XI_KeyPress/XI_KeyRelease events arrive exclusively from this source's
			# own XI2 passive grabs.
			root.xinput_select_events(
				[
					(xinput.AllDevices, xinput.HierarchyChangedMask),
					(xinput.AllMasterDevices, xinput.RawKeyPressMask | xinput.RawKeyReleaseMask),
				],
			)
			# The root has focus events only when the focus leaves or reaches the root itself, or none.
			root.change_attributes(event_mask=X.PropertyChangeMask | X.FocusChangeMask)
			self._rulesAtom = self._display.intern_atom(RULES_NAMES_PROPERTY)
			self._activeWindowAtom = self._display.intern_atom("_NET_ACTIVE_WINDOW")
			self._pidAtom = self._display.intern_atom("_NET_WM_PID")
			# 1.2 is the first to name a client's process.
			self._hasRes = self._display.has_extension(res.extname) and self._resVersion() >= (1, 2)
			self._wmStateAtom = self._display.intern_atom("WM_STATE")
			# Any resource of the connection names it to the X server; the guard needs one.
			self._guardResource = root.create_pixmap(1, 1, self._display.screen().root_depth).id
			self._findXtestDevices()
			self._xkbOpcode = None
			# python-xlib has no module for XKB, so has_extension never knows of it.
			xkbInfo = self._display.query_extension(XKB_EXTENSION)
			if xkbInfo is not None:
				opcode = xkbInfo.major_opcode
				if _XkbUseExtension(
					display=self._display.display, opcode=opcode, wantedMajor=1, wantedMinor=0
				).supported:
					self._xkbOpcode = opcode
				# A repeat under a grab then comes as the one press the X server holds the keyboard on, not
				# as a release it never held followed by that press.
				_XkbPerClientFlags(
					display=self._display.display,
					opcode=opcode,
					deviceSpec=XKB_CORE_KEYBOARD,
					change=XKB_DETECTABLE_AUTO_REPEAT,
					value=XKB_DETECTABLE_AUTO_REPEAT,
					ctrlsToChange=0,
					autoCtrls=0,
					autoCtrlValues=0,
				)
				if self._xkbOpcode is not None:
					self._xkbEvent = xkbInfo.first_event
					# The desktop's repeat and AccessX settings, to give the virtual keyboard as they change.
					_XkbSelectEvents(
						display=self._display.display,
						opcode=opcode,
						deviceSpec=XKB_CORE_KEYBOARD,
						affectWhich=1 << XKB_CONTROLS_NOTIFY,
						clear=0,
						selectAll=1 << XKB_CONTROLS_NOTIFY,
						affectMap=0,
						map=0,
					)
			self._loadKeymap()
			self._copyControls()
			self._display.sync()
		except Exception:
			self._display.close()
			self._display = None
			raise

	def _reconnect(self) -> bool:
		"""Connect again after the X server closed the connection, and take back every key taken."""
		self._captureState = NO_CAPTURE
		self._stopGuard()
		try:
			self._display.close()
		except (OSError, error.ConnectionClosedError):
			pass
		self._display = None
		self._xiOpcode = None
		self._masterKeyboards = ()
		self._grabbed = {}
		self._boundGrabbed = {}
		self._keysWindow = None
		self._captured = {}
		self._captureWindow = None
		self._captureFocused = False
		self._dormantMode = None
		self._captureTop = None
		self._topGrabbed = {}
		self._captureOnTop = False
		self._topWanted = False
		self._grabKey = None
		self._serverGrab = None
		self._otherGrab = None
		self._chordKey = None
		self._keptHold = None
		self._keptKeys = set()
		self._documentPending = None
		self._held = False
		self._holdRetry = None
		self._unsent.clear()
		self._elsewhere.clear()
		self._elsewhereKeys = frozenset()
		self._modifiersFor.clear()
		for ticket in self._tickets:
			ticket.answered = True
			ticket.settled.set()
		self._tickets.clear()
		raw, self._raw = self._raw, deque()
		for attempt in range(RECONNECT_ATTEMPTS):
			if self._stopping:
				return False
			try:
				self._connect()
				break
			except Exception:
				if attempt == RECONNECT_ATTEMPTS - 1:
					log.warning(
						"NVDA cannot connect to the X display again, and reads no more keys", exc_info=True
					)
					return False
				time.sleep(1)
		self._catchUp(raw)
		self._startGuard()
		if self._consumedWanted is not None:
			self._applyGrabs(*self._consumedWanted)
		if self._holdWanted:
			self._hold(True)
		self._applyCapture(self._captureMode)
		self._lastBeat = (0.0, "")
		log.info("Keys are read from the X display again")
		return True

	def _catchUp(self, raw: deque[tuple[float, int, bool, int]]) -> None:
		"""Tell NVDA what the keyboard did while there was no connection, before any grab is made again:
		the raw events that were waiting for their slave events, then the release of each key held as
		the connection went that the X server has up now, whose own release went with that connection.
		Without it NVDA would take the key for held from then on, an NVDA key making every key a command.
		"""
		for arrival, keycode, isUp, sourceid in raw:
			self._process(keycode, isUp, False, None, None, sourceid, arrival)
		pressed = self._display.query_keymap()
		now = time.monotonic()
		for keycode in sorted(self._keycodesDown | self._keyboardDown | self._xtestDown):
			if not pressed[keycode // 8] & 1 << keycode % 8:
				self._process(keycode, True, False, None, None, None, now)
				self._xtestDown.discard(keycode)

	def _run(self) -> None:
		try:
			while not self._stopping:
				try:
					self._serve()
				except (error.ConnectionClosedError, OSError):
					if self._stopping:
						break
					# The guard closes it when this process stopped answering while it held the keyboard.
					log.warning("The X server closed the key source's connection; connecting again")
					if not self._reconnect():
						break
		except Exception:
			log.exception("Keys stopped being read from the X display")
		finally:
			self._captureState = NO_CAPTURE
			if self._display is not None:
				try:
					# Keys another computer held would stay down on the display after NVDA.
					self._releaseTypedKeys(atExit=True)
					self._display.flush()
				except (OSError, error.ConnectionClosedError):
					pass
				try:
					self._display.close()
				except (OSError, error.ConnectionClosedError):
					log.debugWarning("Closing the key source's X connection", exc_info=True)

	def _serve(self) -> None:
		d = self._display
		while not self._stopping:
			while self._commands:
				self._commands.popleft()()
			while d.pending_events():
				self._handle(d.next_event())
			now = time.monotonic()
			self._flushRaw(now)
			deadlines = [self._answer(now), self._beat(now), self._documentExpiry(now), self._retryHold(now)]
			self._publishCapture()
			if self._raw:
				deadlines.append(self._raw[0][0] + RAW_WAIT)
			due = min((t for t in deadlines if t is not None), default=None)
			readable, _w, _x = select.select(
				[d.fileno(), self._wakeRead],
				[],
				[],
				None if due is None else max(0, due - time.monotonic()),
			)
			if self._wakeRead in readable:
				os.read(self._wakeRead, 4096)

	def _decide(self) -> None:
		while True:
			item = self._decisions.get()
			if item is None:
				return
			try:
				self._decideKey(*item)
			# Every key after this one reaches NVDA only through this thread, which must go on whatever
			# one key raised. A press left unanswered is answered by the X thread in CAPTURE_TIMEOUT.
			except Exception:  # noqa: BLE001
				_logError("Deciding a key")

	def _decideKey(
		self, event: KeyEvent, ticket: _Ticket | None, keycode: int, modifiers: int, how: str
	) -> None:
		if event.repeat:
			told = self._told.get(keycode)
			if told is None:
				told = (event.vkCode, event.scanCode, event.extended, how == ALTGR, how != SILENT)
			vk, scan, extended, control, main = told
			if not main:
				if ticket is not None:
					# Its press went to the application alone, and so does each repeat of it.
					ticket.verdict = True
					self._wake()
				return
			event = replace(event, vkCode=vk, scanCode=scan, extended=extended)
			if control:
				self._call(altGrControl(event))
			if ticket is not None:
				# Held by a grab as its press was: NVDA's to decide again, as on Windows.
				self._decidePress(event, ticket, keycode, modifiers)
			else:
				self._call(event)
			return
		if event.isUp:
			told = self._told.pop(keycode, None)
			if told is None:
				# A key down before this source read the keyboard, or one whose press it never saw.
				told = (event.vkCode, event.scanCode, event.extended, how == ALTGR, how != SILENT)
			vk, scan, extended, control, main = told
			event = replace(event, vkCode=vk, scanCode=scan, extended=extended)
			if control:
				self._call(altGrControl(event))
			if main:
				self._call(event)
			return
		if how == SILENT:
			self._told[keycode] = (event.vkCode, event.scanCode, event.extended, False, False)
			return
		if how == ALTGR:
			self._call(altGrControl(event))
		told = self._decidePress(event, ticket, keycode, modifiers)
		self._told[keycode] = (
			event.vkCode,
			event.scanCode,
			event.extended,
			how == ALTGR,
			told,
		)

	def _call(self, event: KeyEvent) -> bool:
		try:
			return self._deliver(event)
		except Exception:  # noqa: BLE001
			_logError("Delivering a key")
			return True

	def _decidePress(self, event: KeyEvent, ticket: _Ticket | None, keycode: int, modifiers: int) -> bool:
		"""Give NVDA a press, and the X server NVDA's verdict on it; whether NVDA was told of it."""
		kept = False
		if ticket is not None:
			# Taken for held from the grabs as they were; whether the server held it decides.
			ticket.settled.wait(CAPTURE_EXPIRY)
			if not ticket.frozen:
				# The application had it as it was typed, as it has every key not grabbed.
				event = replace(event, captured=False, reachedApplication=True, nvdaKeyGrab=False)
				ticket = None
			elif ticket.answered:
				if ticket.replayed:
					# The application has had the key, as NVDA did not answer in time; NVDA acting on it
					# as well would act twice.
					return False
				# Kept for NVDA without its answer, as the NVDA key's chords are: NVDA's still.
				ticket = None
			elif event.vkCode in KEPT_UNDER_GRAB:
				kept = True
			elif ticket.kind == CAPTURE_GRAB and not self._capturedNow(
				keycode,
				modifiers,
				# Answered in time, before the X thread replays it by itself.
				ticket.arrival + DOCUMENT_WAIT - CAPTURE_TIMEOUT / 2 if ticket.documentPending else None,
			):
				# Grabbed for either mode, and not one NVDA's mode takes at this moment.
				ticket.verdict = True
				self._wake()
				event = replace(event, captured=False, reachedApplication=True)
				ticket = None
		passed = self._call(event)
		if ticket is not None:
			# The Windows hook passes a key its callback does not block, whatever else is held.
			ticket.verdict = passed is not False and not kept
			self._wake()
		return True

	def _findXtestDevices(self) -> None:
		"""Find the XTEST devices, master/slave keyboards and the virtual keyboard, after any change of
		the devices: one added comes in its own event before any of its keys, and the X server numbers
		devices anew as they come and go."""
		devices = self._display.xinput_query_device(xinput.AllDevices).devices
		oldMasters = self._masterKeyboards
		masters = tuple(sorted(device.deviceid for device in devices if device.use == xinput.MasterKeyboard))
		self._masterKeyboards = masters
		root = self._display.screen().root
		for device in devices:
			if device.use in (xinput.SlaveKeyboard, xinput.FloatingSlave):
				xinput.XISelectEvents(
					display=self._display.display,
					opcode=self._xiOpcode,
					window=root,
					masks=[(device.deviceid, xinput.KeyPressMask | xinput.KeyReleaseMask)],
					onerror=error.CatchError(),
				)
		self._display.flush()
		self._xtestDevices = {device.deviceid for device in devices if "XTEST" in str(device.name)}
		# Floating or disabled, its keys may still come here, and are the helper's all the same.
		virtual = [
			device
			for device in devices
			if self._virtualName is not None and str(device.name) == self._virtualName
		]
		self._virtualDevices = {device.deviceid for device in virtual}
		# A device gone puts out no release more; its number may be the next device's.
		present = {device.deviceid for device in devices}
		self._decidedDown = {key for key in self._decidedDown if key[0] in present}
		elsewhere = {key for key in self._elsewhere if key[0] in present - self._virtualDevices}
		if elsewhere != self._elsewhere:
			self._elsewhere = elsewhere
			self._elsewhereKeys = frozenset(keycode for _device, keycode in elsewhere)
		state = (
			bool(virtual),
			any(device.use == xinput.SlaveKeyboard and device.enabled for device in virtual),
		)
		if state != self._virtualState:
			self._virtualState = state
			if self._onVirtualKeyboard is not None:
				try:
					self._onVirtualKeyboard()
				except Exception:  # noqa: BLE001
					_logError("Reporting the virtual keyboard's state")
		self._copyControls()
		if oldMasters and masters != oldMasters:
			# A master keyboard came or went: renew passive grabs on the current master keyboards.
			if self._consumedWanted is not None:
				self._applyGrabs(*self._consumedWanted)
			if self._captureMode != "off":
				self._applyCapture(self._captureMode)

	def _copyControls(self) -> None:
		"""Give linda-keyd's virtual keyboard the core keyboard's repeat and AccessX settings.

		The X server keeps them for each keyboard, and a desktop sets them on the core keyboard, and so
		on the keyboards there are at that moment: a keyboard that comes later, as the virtual one does,
		has the X server's own, a repeat after 660 ms at 25 a second and no sticky, slow or bounce keys,
		and every key the helper passes on comes from it. Set only where they differ, as setting them
		can tell of a change in turn.
		"""
		d = self._display
		if self._xkbOpcode is None or not self._virtualDevices or d is None:
			return
		try:
			core = _XkbGetControls(display=d.display, opcode=self._xkbOpcode, deviceSpec=XKB_CORE_KEYBOARD)
		except error.XError:
			return
		wanted = _controls(core)
		for device in sorted(self._virtualDevices):
			try:
				have = _XkbGetControls(display=d.display, opcode=self._xkbOpcode, deviceSpec=device)
			except error.XError:
				# Gone, or not a keyboard the X server has XKB for.
				continue
			if _controls(have) == wanted:
				continue
			_XkbSetControls(
				display=d.display,
				opcode=self._xkbOpcode,
				deviceSpec=device,
				affectInternalRealMods=0,
				internalRealMods=0,
				affectIgnoreLockRealMods=0,
				ignoreLockRealMods=0,
				affectInternalVirtualMods=0,
				internalVirtualMods=0,
				affectIgnoreLockVirtualMods=0,
				ignoreLockVirtualMods=0,
				groupsWrap=have.groupsWrap,
				affectEnabledControls=XKB_BOOLEAN_CONTROLS,
				enabledControls=core.enabledControls & XKB_BOOLEAN_CONTROLS,
				changeControls=XKB_COPIED_CONTROLS,
				onerror=error.CatchError(),
				**{name: getattr(core, name) for name in CONTROL_FIELDS},
			)
			log.debug("The virtual keyboard was given the core keyboard's repeat and AccessX settings")
		d.flush()

	@property
	def captureState(self) -> CaptureState:
		"""Where the keys of a document are captured, as of the X thread's last look."""
		return self._captureState

	def _publishCapture(self) -> None:
		window = self._captureWindow
		top = self._captureTop
		state = CaptureState(
			window.id if window is not None else 0,
			self._captureWindowProcess if window is not None else None,
			self._captureFocused,
			self._captureMode,
			self._dormantMode,
			self._documentPending,
			self._captureProcess,
			top.id if window is not None and top is not None else 0,
			self._captureClientProcess if window is not None else None,
		)
		if state != self._captureState:
			self._captureState = state

	def expectEcho(self, keycode: int, isUp: bool) -> None:
		"""Take the next event of keycode from XTEST for one another source sends, and deliver it to no
		one; from any thread, before the key is sent."""
		with self._lock:
			self._echoes.append((time.monotonic(), keycode, isUp))

	def expectVirtualEcho(self, keycode: int) -> None:
		"""Take the next press of keycode from a non-XTEST keyboard as already decided by the kernel
		source, along with its repeats and release; from any thread, before the key goes out."""
		with self._lock:
			self._virtualEchoes.append((time.monotonic(), keycode))

	@property
	def keysDownElsewhere(self) -> frozenset[int]:
		"""Key codes down on the X server's keyboards other than linda-keyd's virtual keyboard: those the
		helper leaves alone, a keyboard that is also a pointer or a remapper's, and keys other programs
		send through XTEST. The X server has their modifiers in force for a key the helper passes on,
		which the kernel source never reads. As of the X thread's last event, from any thread."""
		return self._elsewhereKeys

	def _noteElsewhere(self, keycode: int, isUp: bool, sourceid: int | None) -> None:
		if sourceid is None:
			# A release made up as the connection came back, its device unknown.
			held = {key for key in self._elsewhere if key[1] != keycode} if isUp else self._elsewhere
		elif sourceid in self._virtualDevices:
			return
		elif isUp:
			held = self._elsewhere - {(sourceid, keycode)}
		else:
			held = self._elsewhere | {(sourceid, keycode)}
		if held != self._elsewhere:
			self._elsewhere = held
			self._elsewhereKeys = frozenset(code for _device, code in held)

	@property
	def virtualKeyboardState(self) -> tuple[bool, bool]:
		"""(whether the X server has a device named as linda-keyd's virtual keyboard, whether one is an
		enabled keyboard attached to a master keyboard, whose keys reach the applications), as of the
		X server's last word on its devices."""
		return self._virtualState

	def _isVirtualEcho(self, keycode: int, now: float) -> bool:
		with self._lock:
			while self._virtualEchoes and now - self._virtualEchoes[0][0] > ECHO_WAIT:
				self._virtualEchoes.popleft()
			for index, (_sent, echoKeycode) in enumerate(self._virtualEchoes):
				if echoKeycode == keycode:
					del self._virtualEchoes[index]
					return True
		return False

	def _isDecided(
		self,
		keycode: int,
		isUp: bool,
		repeat: bool,
		sourceid: int | None,
		when: float | None = None,
		now: float | None = None,
	) -> bool:
		"""Whether a key is one linda-keyd's client has decided already: a press of the virtual keyboard
		while that client is served, and the repeats and release of such a press whenever they come,
		as the helper releases what its virtual keyboard holds after it has let go."""
		if sourceid is None:
			# A release made up as the connection came back, its device unknown.
			key = next((key for key in self._decidedDown if key[1] == keycode), None) if isUp else None
		else:
			key = (sourceid, keycode)
		if isUp or repeat:
			if key not in self._decidedDown:
				return False
			if isUp:
				self._decidedDown.discard(key)
			return True
		# By when the press happened, not when this thread read it: a press passed just before the kernel
		# source went, read late by a busy thread, was NVDA's from the kernel already.
		if sourceid in self._virtualDevices and self._decided is not None and self._decided(when):
			self._decidedDown.add(key)
			return True
		if (
			sourceid is not None
			and sourceid not in self._xtestDevices
			and self._isVirtualEcho(keycode, time.monotonic() if now is None else now)
		):
			self._decidedDown.add(key)
			return True
		self._decidedDown.discard(key)
		return False

	def _readRulesNames(self) -> tuple[str, ...]:
		d = self._display
		prop = d.screen().root.get_full_property(self._rulesAtom, X.AnyPropertyType)
		if prop is None or not prop.value:
			return DEFAULT_RULES_NAMES
		value = prop.value.decode("utf-8", "replace") if isinstance(prop.value, bytes) else str(prop.value)
		names = (value.split("\0") + [""] * 5)[:5]
		return tuple(names)

	def _loadKeymap(self) -> None:
		names = self._readRulesNames()
		if names == self._rulesNames:
			return
		rules, model, layout, variant, options = names
		try:
			keymap = self._context.keymap_new_from_names(
				rules=rules or None,
				model=model or None,
				layout=layout or None,
				variant=variant or None,
				options=options or None,
			)
		except xkb.XKBError:
			# A layout this xkbcommon's data lacks, as a custom one the X server has: keys go on being
			# read in the one before, or in the default, and are not read in this one until it changes.
			named = f"{layout or 'us'} {variant}".rstrip()
			log.warning(f"Keyboard layout {named} cannot be read; keeping the one before")
			self._rulesNames = names
			if self._translator is not None:
				return
			keymap = self._context.keymap_new_from_names(rules="evdev", model="pc105", layout="us")
		with self._lock:
			self._translator = keyMap.Translator(keymap, keymap.state_new())
			self._rulesNames = names
		self._modeSets = {}
		log.debug(f"Keyboard layout {layout or 'us'} {variant}".rstrip())
		if self._boundKeys:
			# Which key codes they are is the layout's.
			self._makeBoundSet()
		if self._captureMode != "off":
			# Which keys type characters, and which modifier AltGr is, are the layout's.
			self._applyCapture(self._captureMode)

	def _handle(self, event) -> None:
		if self._xkbEvent is not None and event.type == self._xkbEvent:
			if getattr(event, "detail", None) == XKB_CONTROLS_NOTIFY:
				self._copyControls()
			return
		evtype = getattr(event, "evtype", None)
		if evtype in (xinput.KeyPress, xinput.KeyRelease):
			data = event.data
			if data.deviceid not in self._masterKeyboards:
				self._onSlave(data, evtype == xinput.KeyRelease)
			elif evtype == xinput.KeyPress:
				self._onHeld(data)
			else:
				self._onHeldRelease(data)
		elif evtype in (xinput.RawKeyPress, xinput.RawKeyRelease):
			data = event.data
			if isinstance(data, (bytes, bytearray)):
				_deviceid, _time, keycode, sourceid = struct.unpack_from("=HIIH", data, 0)
			else:
				keycode, sourceid = data.detail, data.sourceid
			isUp = evtype == xinput.RawKeyRelease
			for index, (_when, slaveKeycode, slaveIsUp, slaveSource) in enumerate(self._slaveSeen):
				if (slaveKeycode, slaveIsUp, slaveSource) == (keycode, isUp, sourceid):
					del self._slaveSeen[index]
					return
			pressWaiting = any((raw[1], raw[2]) == (keycode, False) for raw in self._raw)
			if isUp and keycode not in self._keycodesDown and not pressWaiting:
				# A release of a key that is up, which only a raw event reports: xdotool releases a modifier
				# twice. Delivered once its slave event had been waited for, it could come between that
				# modifier pressed again and the key pressed with it, and NVDA would have the key alone.
				return
			self._raw.append((time.monotonic(), keycode, isUp, sourceid))
		elif evtype == xinput.HierarchyChanged:
			self._findXtestDevices()
		elif event.type in (X.FocusOut, X.FocusIn, X.DestroyNotify):
			if event.type != X.DestroyNotify and event.mode in (X.NotifyNormal, X.NotifyUngrab):
				# The X server says so only while no grab holds the keyboard: one of this source's has ended
				# without the release of its key, as when its window was unmapped or destroyed under it,
				# and that release, should it come under another grab, holds the keyboard like any other.
				self._serverGrab = self._otherGrab = None
				self._keptHold = None
				self._keptKeys = set()
			elif event.type != X.DestroyNotify and event.mode == X.NotifyGrab and not self._held:
				# A grab takes the focus to its window: one of this source's own to the window it already
				# has, any other away from it, as an open menu's or a password prompt's does.
				if event.type == X.FocusOut:
					self._otherGrab = event.window.id
				elif event.window.id == self._otherGrab:
					self._otherGrab = None
			# The keys are captured on the window with the focus, which this one may no longer be; a
			# grab moves the focus only for as long as it lasts.
			moved = event.type == X.DestroyNotify or event.mode in (X.NotifyNormal, X.NotifyWhileGrabbed)
			window = self._captureWindow
			top = self._captureTop
			if moved and window is not None and event.window.id == window.id:
				if event.type == X.DestroyNotify:
					self._dropCapture()
				elif event.detail not in (X.NotifyInferior, X.NotifyPointer, X.NotifyPointerRoot):
					self._focusCapture(event.type == X.FocusIn)
			elif (
				moved
				and top is not None
				and event.type != X.DestroyNotify
				and event.window.id == top.id
				and event.detail not in (X.NotifyPointer, X.NotifyPointerRoot)
			):
				self._topFocus(event.type == X.FocusIn, event.detail)
			if moved:
				self._followFocus()
		elif event.type == X.MappingNotify:
			self._display.refresh_keyboard_mapping(event)
			self._loadKeymap()
		elif event.type == X.PropertyNotify:
			if event.atom == self._rulesAtom:
				self._loadKeymap()
			elif event.atom == self._activeWindowAtom:
				self._followFocus()

	def _onSlave(self, data, isUp: bool) -> None:
		now = time.monotonic()
		keycode = data.detail
		repeat = bool(data.flags & xinput.KeyRepeat)
		if not repeat:
			# Matched by device too: a key sent here may be held on the keyboard at the same time.
			for index, (_arrival, rawKeycode, rawIsUp, rawSource) in enumerate(self._raw):
				if (rawKeycode, rawIsUp, rawSource) == (keycode, isUp, data.sourceid):
					del self._raw[index]
					break
			else:
				for index, (_when, rawKeycode, rawIsUp, rawSource) in enumerate(self._rawDelivered):
					if (rawKeycode, rawIsUp, rawSource) == (keycode, isUp, data.sourceid):
						del self._rawDelivered[index]
						return
				# The server sends the raw event first, but nothing promises it.
				self._slaveSeen.append((now, keycode, isUp, data.sourceid))
		self._process(
			keycode,
			isUp,
			repeat,
			data.mods,
			data.groups,
			data.sourceid,
			now,
			when=self._eventTime(data.time, now),
		)

	@staticmethod
	def _eventTime(serverTime: int, now: float) -> float | None:
		"""When an event happened, by time.monotonic(), from the X server's time for it: its monotonic
		clock in milliseconds, wrapping at 32 bits; None when the two clocks do not agree, as with an X
		server on another machine."""
		behind = ((int(now * 1000) & 0xFFFFFFFF) - serverTime) & 0xFFFFFFFF
		if behind > 0xFFFFFFFF - 1000:
			# A millisecond or so ahead, as a coarser clock reads.
			return now
		return now - behind / 1000 if behind < EVENT_TIME_SPAN * 1000 else None

	def _onHeld(self, data) -> None:
		"""A master XI2 key press, which comes only through a passive grab of this source, and holds
		the master keyboard until it is answered."""
		keycode = data.detail
		device = data.deviceid
		if self._held:
			# Input help's grab of the whole keyboard holds nothing.
			return
		self._otherGrab = None
		if self._serverGrab is None:
			self._serverGrab = (device, keycode)
		for ticket in self._tickets:
			if ticket.keycode == keycode and not ticket.frozen:
				ticket.device = device
				ticket.frozen = True
				ticket.settled.set()
				return
		now = time.monotonic()
		effective = data.mods.effective_mods & 0xFF
		if (
			self._grabKey is None
			and not self._captureFocused
			and not self._grabMatches(keycode, effective)
			and not self._boundMatches(keycode, effective)
		):
			# A grab of a document's keys that took a key with the focus not in the document: with the
			# focus on the root window or PointerRoot, a grab on the window under the pointer takes keys
			# too. The key goes back to the X server, to go where it would have gone, and comes to NVDA
			# from its own event as any key not grabbed does, whichever of the two came first.
			ticket = _Ticket(
				keycode,
				now,
				grab=keycode,
				effective=effective,
				device=device,
				verdict=True,
				frozen=True,
			)
			ticket.settled.set()
			self._tickets.append(ticket)
			return
		# Its slave event has not come, and may never: deliver it from its raw event.
		ticket = self._ticket(keycode, effective, now)
		ticket.device = device
		ticket.frozen = True
		ticket.settled.set()
		for index, (arrival, rawKeycode, rawIsUp, sourceid) in enumerate(self._raw):
			if (rawKeycode, rawIsUp) == (keycode, False):
				del self._raw[index]
				self._rawDelivered.append((now, keycode, False, sourceid))
				self._process(
					keycode,
					False,
					bool(data.flags & xinput.KeyRepeat),
					data.mods,
					data.groups,
					sourceid,
					arrival,
					ticket,
				)
				return
		# Delivered already without being taken for held, or never seen at all: the application gets
		# it, which is where a key goes that NVDA was not asked about.
		ticket.verdict = True

	def _onHeldRelease(self, data) -> None:
		"""A master XI2 key release, which comes only through a passive grab of this source: that of
		the key whose press made the grab active ends it, and any other holds the master keyboard until
		it is answered, which it is at once, as a release has nothing for NVDA to decide."""
		if self._held:
			return
		if self._keptHold == data.deviceid:
			self._onKeptRelease(data)
			return
		if (data.deviceid, data.detail) == self._serverGrab:
			self._serverGrab = None
			return
		self._xiAllow(data.deviceid, xinput.SyncDevice)
		self._display.flush()

	def _onKeptRelease(self, data) -> None:
		"""A release under the hold kept for an NVDA key's chord: the hold lasts until every key it is for
		is up, in whatever order they went up, and lets go of the keyboard as the last of them does."""
		if (data.deviceid, data.detail) == self._serverGrab:
			self._serverGrab = None
		pressed = self._display.query_keymap()
		self._keptKeys = {code for code in self._keptKeys if pressed[code // 8] & (1 << (code % 8))}
		if self._keptKeys:
			self._xiAllow(data.deviceid, xinput.SyncDevice)
			self._display.flush()
			return
		self._keptHold = None
		xinput.XIUngrabDevice(
			display=self._display.display,
			opcode=self._xiOpcode,
			time=X.CurrentTime,
			deviceid=data.deviceid,
			onerror=error.CatchError(),
		)
		self._display.flush()

	def _keepUntilReleased(self, held: _Ticket) -> None:
		"""Before a press kept for NVDA under an NVDA key's grab is answered, make that grab one of this
		source's own: the X server ends a passive grab as the key that made it active goes up, and the
		release of a key kept under it, let go of after the NVDA key, would reach the application alone,
		as a release of a press it never had, which a video player acts on as Space goes up. A grab of the
		same client takes the passive one's place, held as it was, and goes on until _onKeptRelease lets
		go of it."""
		if self._keptHold is not None:
			if held.device == self._keptHold:
				self._keptKeys.add(held.keycode)
			return
		if held.kind != NVDA_GRAB or held.grab == held.keycode or held.grab not in NVDA_MODIFIER_KEYCODES:
			return
		window = self._keysWindow if self._keysWindow is not None else self._display.screen().root
		try:
			reply = xinput.XIGrabDevice(
				display=self._display.display,
				opcode=self._xiOpcode,
				grab_window=window,
				time=X.CurrentTime,
				cursor=X.NONE,
				deviceid=held.device,
				grab_mode=xinput.GrabModeSync,
				paired_device_mode=xinput.GrabModeAsync,
				owner_events=False,
				mask=xinput.KeyPressMask | xinput.KeyReleaseMask,
			)
		except error.XError:
			return
		if reply.status != X.GrabSuccess:
			return
		self._keptHold = held.device
		self._keptKeys = {held.grab, held.keycode}

	def _ticket(self, keycode: int, effective: int, arrival: float) -> _Ticket:
		"""A ticket for a press the X server is to hold, under the grab it comes under or one it makes
		active."""
		if self._grabKey is None:
			kind = NVDA_GRAB if self._grabMatches(keycode, effective) else CAPTURE_GRAB
			self._grabKey, self._grabKind = keycode, kind
		elif self._grabMatches(keycode, effective):
			kind = NVDA_GRAB
		else:
			kind = self._grabKind
		ticket = _Ticket(
			keycode,
			arrival,
			kind=kind,
			grab=self._grabKey,
			effective=effective,
			documentPending=kind == CAPTURE_GRAB
			and self._documentPending is not None
			and not self._isBound(keycode, effective),
		)
		self._tickets.append(ticket)
		return ticket

	def _flushRaw(self, now: float) -> None:
		while self._rawDelivered and now - self._rawDelivered[0][0] > 1:
			self._rawDelivered.popleft()
		while self._slaveSeen and now - self._slaveSeen[0][0] > 1:
			self._slaveSeen.popleft()
		while self._raw and now - self._raw[0][0] >= RAW_WAIT:
			arrival, keycode, isUp, sourceid = self._raw.popleft()
			self._rawDelivered.append((now, keycode, isUp, sourceid))
			self._process(keycode, isUp, False, None, None, sourceid, arrival)

	def _isEcho(self, keycode: int, isUp: bool, now: float) -> bool:
		with self._lock:
			while self._echoes and now - self._echoes[0][0] > ECHO_WAIT:
				self._echoes.popleft()
			for index, (_sent, echoKeycode, echoIsUp) in enumerate(self._echoes):
				if (echoKeycode, echoIsUp) == (keycode, isUp):
					del self._echoes[index]
					return True
		return False

	def _process(
		self, keycode, isUp, repeat, mods, groups, sourceid, arrival, ticket=None, when=None
	) -> None:
		with self._lock:
			translator = self._translator
			state = translator.state
			if mods is not None:
				state.update_mask(
					mods.base_mods,
					mods.latched_mods,
					mods.locked_mods,
					groups.base_group,
					groups.latched_group,
					groups.locked_group,
				)
				effective = mods.effective_mods
			else:
				effective = state.serialize_mods(xkb.StateComponent.XKB_STATE_MODS_EFFECTIVE)
			vk, scan, extended = translator.translate(keycode)
			levelShift = translator.isLevelShift(keycode)
			text = "" if isUp else state.key_get_string(keycode)
			dead = not isUp and translator.typesDeadKey(keycode)
			level = translator.level(keycode)
			lockedBefore = state.serialize_mods(xkb.StateComponent.XKB_STATE_MODS_LOCKED)
			capsLockWasOn = bool(lockedBefore & X.LockMask)
			if not repeat:
				# What the server's state is after this key, for keyState until the next event says.
				state.update_key(
					keycode, xkb.KeyDirection.XKB_KEY_UP if isUp else xkb.KeyDirection.XKB_KEY_DOWN
				)
				devices = self._xtestDown if sourceid in self._xtestDevices else self._keyboardDown
				if isUp:
					self._keycodesDown.discard(keycode)
					devices.discard(keycode)
					downAs = self._downAs.pop(keycode, vk)
					self._locksHeld.pop(downAs, None)
				else:
					self._keycodesDown.add(keycode)
					devices.add(keycode)
					downAs = self._downAs[keycode] = vk
					if vk in LOCK_MASKS:
						self._locksHeld[vk] = bool(lockedBefore & LOCK_MASKS[vk])
				generic = GENERIC_FOR.get(downAs)
				if isUp:
					self._down.discard(downAs)
					# Shift, Control or Alt as a whole is down while either side still is.
					if generic is not None and not any(
						GENERIC_FOR.get(code) == generic for code in self._down
					):
						self._down.discard(generic)
				else:
					self._down.add(downAs)
					if generic is not None:
						self._down.add(generic)
		decided = self._isDecided(keycode, isUp, repeat, sourceid, when, arrival)
		if not repeat and not decided:
			self._noteElsewhere(keycode, isUp, sourceid)
		underGrab = self._grabKey is not None
		if (
			ticket is None
			and not self._held
			and not isUp
			# The X server holds nothing for a grab of this source while another program's is active:
			# waited for, the press would reach NVDA CAPTURE_EXPIRY late, and every key after it.
			and self._otherGrab is None
			and (
				underGrab
				or self._grabMatches(keycode, effective)
				or self._captureMatches(keycode, effective)
				or self._boundMatches(keycode, effective)
			)
		):
			ticket = self._ticket(keycode, effective, arrival)
		try:
			if decided:
				if ticket is not None:
					# The X server holds it for a grab of this source; NVDA had it from the kernel and passed it.
					ticket.verdict = True
				return
			# The keyboard's own events are never the echo of a key sent here, even when the same key was
			# sent just now; a release taken for one would leave NVDA thinking it still down.
			echo = sourceid in self._xtestDevices and self._isEcho(keycode, isUp, arrival)
			if echo:
				if ticket is not None:
					# NVDA sent it to the application, where it goes at once.
					ticket.verdict = True
				return
			how = PLAIN if not levelShift else ALTGR if self._held else SILENT
			if how == SILENT and ticket is not None:
				# AltGr changes only the level the next key comes in, and is kept under a grab with the
				# other modifiers.
				ticket.verdict = False
				ticket = None
			if ticket is not None and text and len(text) == 1 and text.isprintable() and level >= 2:
				# AltGr is not a modifier to NVDA, so the key would be taken for its letter alone, and
				# run that letter's quick navigation; as the character it types, it is trapped.
				vk, scan, extended = keyMap.VK["PACKET"], ord(text), False
			event = KeyEvent(
				vkCode=vk,
				scanCode=scan,
				extended=extended,
				injected=sourceid in self._xtestDevices,
				isUp=isUp,
				repeat=repeat,
				reachedApplication=not self._held and (not underGrab if isUp else ticket is None),
				text=text,
				# A dead key types its accent into the next character, and is masked in the log as it is.
				typing=(bool(text) and text.isprintable() or dead) and not effective & COMMAND_MODS,
				time=arrival,
				captured=ticket is not None,
				capsLockWasOn=capsLockWasOn,
				nvdaKeyGrab=ticket is not None and ticket.kind == NVDA_GRAB,
			)
			self._decisions.put((event, ticket, keycode, effective, how))
		finally:
			if isUp and keycode == self._grabKey:
				# The X server ends a grab as the key that made it active is released.
				self._grabKey = None
			if isUp and keycode == self._chordKey and keycode not in self._keycodesDown:
				self._releaseChord()
			if isUp and sourceid not in self._xtestDevices and self._unsent and self._unsent[0][0] == keycode:
				self._sendUnsent()

	def _answer(self, now: float) -> float | None:
		"""Answer the press the keyboard is held on once NVDA has, or once it is overdue.

		:return: When to look again, or None when no press waits.
		"""
		while self._tickets:
			while (
				self._tickets
				and not self._tickets[0].frozen
				and now - self._tickets[0].arrival >= CAPTURE_EXPIRY
			):
				expired = self._tickets.popleft()
				expired.answered = True
				expired.settled.set()
			held = next((ticket for ticket in self._tickets if ticket.frozen), None)
			if held is None:
				return self._tickets[0].arrival + CAPTURE_EXPIRY if self._tickets else None
			limit = held.arrival + (DOCUMENT_WAIT if held.documentPending else CAPTURE_TIMEOUT)
			if held.verdict is None and now < limit:
				return limit
			# Presses before the held one were never held, as the server holds them in order.
			while (ticket := self._tickets.popleft()) is not held:
				ticket.answered = True
				ticket.settled.set()
			verdict = held.verdict
			if verdict is None:
				verdict = held.kind != NVDA_GRAB
				# Which key it was is the user's typing, which stays out of the log.
				log.debug(f"A key was answered without NVDA: {'replayed' if verdict else 'kept'}")
			# Whether it is replayed is set before it is answered, as the decider reads them in that order:
			# one that saw it answered but not yet replayed would take it for kept, and NVDA would act on a
			# key the application has too.
			held.replayed = verdict
			held.answered = True
			if verdict:
				self._grabChord(held)
				self._xiAllow(held.device, xinput.ReplayDevice)
				# A replay ends the grab it is under, a hold kept for a chord as much as a passive grab.
				self._keptHold = None
				self._keptKeys = set()
				self._replayed(held)
			else:
				self._keepUntilReleased(held)
				# The grab goes on, and the server holds the keyboard again on the next key under it.
				self._xiAllow(held.device, xinput.SyncDevice)
			self._display.flush()
		return None

	def _xiAllow(self, deviceid: int, eventMode: int) -> None:
		_XIAllowEvents(
			display=self._display.display,
			opcode=self._xiOpcode,
			time=X.CurrentTime,
			deviceid=deviceid,
			event_mode=eventMode,
			touchid=0,
			grab_window=0,
			onerror=error.CatchError(),
		)

	def _xiPassiveGrab(self, window, keycode: int, modifiers: list[int]) -> list[_XIPassiveGrabDevice]:
		"""Queue pipelined XI2 passive grabs for keycode with modifiers on every master keyboard."""
		return [
			_XIPassiveGrabDevice(
				display=self._display.display,
				opcode=self._xiOpcode,
				time=X.CurrentTime,
				grab_window=window,
				cursor=X.NONE,
				detail=keycode,
				deviceid=master,
				grab_type=xinput.GrabtypeKeycode,
				grab_mode=xinput.GrabModeSync,
				paired_device_mode=xinput.GrabModeAsync,
				owner_events=False,
				mask=xinput.KeyPressMask | xinput.KeyReleaseMask,
				modifiers=modifiers,
				defer=True,
			)
			for master in self._masterKeyboards
		]

	@staticmethod
	def _xiGrabFailed(requests: list[_XIPassiveGrabDevice]) -> set[int] | None:
		"""Collect replies from _xiPassiveGrab: the modifiers refused on any master keyboard, or None
		if the window or device failed outright."""
		failed: set[int] = set()
		ok = bool(requests)
		for request in requests:
			try:
				request.reply()
			except error.XError:
				ok = False
				continue
			failed.update(info.modifiers for info in request.modifiers)
		return failed if ok else None

	def _xiPassiveUngrab(self, window, keycode: int, modifiers: list[int]) -> None:
		gone = error.CatchError()
		for master in self._masterKeyboards:
			xinput.XIPassiveUngrabDevice(
				display=self._display.display,
				opcode=self._xiOpcode,
				grab_window=window,
				detail=keycode,
				deviceid=master,
				grab_type=xinput.GrabtypeKeycode,
				modifiers=modifiers,
				onerror=gone,
			)

	def _grabChord(self, held: _Ticket) -> None:
		"""Before a press NVDA passed with an NVDA key held is replayed, which ends the NVDA key's grab,
		grab every key on that grab's window for as long as the NVDA key is held, so that the next key
		with it is held for NVDA in its turn, as on Windows, where the NVDA key goes on modifying keys
		through one the hook passed. The replayed press itself goes past it, as a grab on the window a
		replay comes from."""
		if (
			held.kind != NVDA_GRAB
			or held.grab == held.keycode
			or held.grab not in NVDA_MODIFIER_KEYCODES
			or held.grab not in self._keycodesDown
		):
			return
		self._holdChord(held.grab)

	def _holdChord(self, nvdaKey: int) -> None:
		"""Grab every key on the window the NVDA keys are grabbed on for as long as nvdaKey is held."""
		window = self._keysWindow
		if self._chordKey is not None or window is None:
			return
		requests = self._xiPassiveGrab(window, XI_ANY_KEYCODE, CHORD_MODIFIERS)
		self._display.flush()
		failed = self._xiGrabFailed(requests)
		if failed is None:
			log.debugWarning("The focused window went, so NVDA's chord ends here")
			return
		if failed:
			# Keys with those modifiers go on reaching the application while the NVDA key is held; the
			# rest are NVDA's, and all are let go of together as it is released.
			log.debugWarning(
				f"Another program holds every key with {len(failed)} modifier states on the focused window"
			)
		self._chordKey = nvdaKey

	def _releaseChord(self) -> None:
		"""Let go of every key grabbed for an NVDA key's chord, and grab again what was grabbed before."""
		self._chordKey = None
		window = self._keysWindow
		if window is None:
			return
		# The one request per master lets go of every XI2 passive key grab of this source on the window.
		self._xiPassiveUngrab(window, XI_ANY_KEYCODE, [XI_ANY_MODIFIER])
		self._grabbed = {}
		self._boundGrabbed = {}
		self._grabKeys(window)
		self._topGrabsLost(window)
		if self._captureWindow is not None and self._captureWindow.id == window.id:
			self._applyCapture(self._captureMode)

	def _replayed(self, held: _Ticket) -> None:
		"""Follow the end of the grab a replayed press was under: the presses that came behind it, taken
		for ones the grab would hold, are held only when they make a grab active again themselves."""
		self._serverGrab = None
		if self._grabKey != held.grab:
			# The keyboard's own events have already gone past that grab's end.
			return
		self._grabKey = None
		while self._tickets and not self._tickets[0].frozen:
			ticket = self._tickets[0]
			if (
				self._grabMatches(ticket.keycode, ticket.effective)
				or self._captureMatches(ticket.keycode, ticket.effective)
				or self._boundMatches(ticket.keycode, ticket.effective)
			):
				self._grabKey = ticket.keycode
				self._grabKind = (
					NVDA_GRAB if self._grabMatches(ticket.keycode, ticket.effective) else CAPTURE_GRAB
				)
				return
			self._tickets.popleft()
			ticket.settled.set()

	def _beat(self, now: float) -> float | None:
		"""Tell the guard the source is alive, and whether the keyboard can be held.

		:return: When the next heartbeat is due, or None while none is.
		"""
		if self._guardInput is None:
			return None
		# Every grab of this source holds the keyboard on its key, the NVDA keys' among them.
		guarding = bool(self._grabbed) or bool(self._captured) or bool(self._boundGrabbed) or self._held
		masters = ",".join(str(master) for master in self._masterKeyboards) or "0"
		windows = " ".join(
			str(window.id if window is not None else 0)
			for window in (self._keysWindow, self._captureWindow, self._captureTop)
		)
		beat = f"{int(guarding)} {self._guardResource} {masters} {windows}\n"
		lastTime, lastBeat = self._lastBeat
		if beat != lastBeat or (guarding and now - lastTime >= HEARTBEAT_INTERVAL):
			try:
				os.write(self._guardInput, beat.encode())
			except BlockingIOError:
				pass
			except OSError:
				log.warning(
					"The guard that frees the keyboard should NVDA stop answering has gone", exc_info=True
				)
				self._guardInput = None
				return None
			self._lastBeat = lastTime, lastBeat = (now, beat)
		return lastTime + HEARTBEAT_INTERVAL if guarding else None

	def _startGuard(self) -> None:
		"""Start a guard for the connection there is now; it holds that connection's socket, so one is
		started afresh for each connection."""
		socket = self._display.fileno()
		try:
			self._guard = subprocess.Popen(
				[
					sys.executable,
					"-I",
					"-c",
					GUARD_PROGRAM,
					str(socket),
					str(self._display.screen().root.id),
					json.dumps([path for path in sys.path if path]),
					str(GUARD_SILENCE),
					str(self._xiOpcode),
				],
				stdin=subprocess.PIPE,
				stdout=subprocess.DEVNULL,
				pass_fds=(socket,),
				# Out of reach of the terminal NVDA may run in: Control+Z there stops NVDA's whole process
				# group, and a guard stopped with it would leave the keyboard held on the next grabbed key.
				start_new_session=True,
			)
		except OSError:
			log.warning("No guard frees the keyboard should NVDA stop answering", exc_info=True)
			self._guard = None
			return
		self._guardInput = self._guard.stdin.fileno()
		os.set_blocking(self._guardInput, False)

	def _stopGuard(self) -> None:
		guard, self._guard = self._guard, None
		self._guardInput = None
		if guard is None:
			return
		try:
			guard.stdin.close()
		except OSError:
			pass
		try:
			guard.wait(1)
		except subprocess.TimeoutExpired:
			guard.kill()
			guard.wait()

	def _grabMatches(self, keycode: int, effective: int) -> bool:
		if self._chordKey is not None:
			return True
		if keycode not in self._grabbed:
			return False
		modifiers = self._grabbed[keycode]
		if modifiers is None:
			return True
		return effective in modifiers

	def _captureMatches(self, keycode: int, effective: int) -> bool:
		if not self._captureFocused:
			return False
		masks = (self._topGrabbed if self._captureOnTop else self._captured).get(keycode)
		return masks is not None and effective & 0xFF in masks

	def _boundMatches(self, keycode: int, effective: int) -> bool:
		masks = self._boundGrabbed.get(keycode)
		return masks is not None and effective & 0xFF in masks

	def _isBound(self, keycode: int, modifiers: int) -> bool:
		"""Whether the key with these modifiers is bound to NVDA's scripts in every program."""
		masks = self._boundSet.get(keycode)
		return masks is not None and modifiers & 0xFF & ~(X.LockMask | NUM_LOCK_MASK) in masks

	def _applyGrabs(self, nvdaModifierKeys: int, numpadReview: bool) -> None:
		self._consumedWanted = (nvdaModifierKeys, numpadReview)
		self._modeSets = {}
		self._ungrabKeys()
		self._grabKeys(self._focusWindow() or self._display.screen().root)

	def _keysWanted(self) -> list[tuple[int, list[int] | None, str]]:
		"""(key code, the modifiers it is grabbed with or None for any, a name for the user) for each
		NVDA key and numpad review key asked for."""
		if self._consumedWanted is None:
			return []
		nvdaModifierKeys, numpadReview = self._consumedWanted

		def combinations(masks: tuple[int, ...]) -> list[int]:
			return sorted(
				{
					sum(combination)
					for count in range(len(masks) + 1)
					for combination in itertools.combinations(masks, count)
				},
			)

		numpadMods = combinations(NUMPAD_GRAB_MODS)
		wanted: list[tuple[int, list[int] | None, str]] = []
		if nvdaModifierKeys & EXTENDED_INSERT:
			wanted.append((INSERT_KEY + 8, None, "Insert key"))
		if nvdaModifierKeys & CAPS_LOCK:
			wanted.append((CAPS_LOCK_KEY + 8, None, "Caps Lock key"))
		if nvdaModifierKeys & NUMPAD_INSERT:
			wanted.append((NUMPAD_INSERT_KEY + 8, combinations(NUMPAD_INSERT_GRAB_MODS), "numpad Insert key"))
		if numpadReview:
			wanted.extend((evdev + 8, numpadMods, "numpad review keys") for evdev in NUMPAD_REVIEW_KEYS)
		return wanted

	def _ungrabKeys(
		self,
		window=None,
		grabbed: dict[int, list[int] | None] | None = None,
		bound: dict[int, set[int]] | None = None,
	) -> None:
		""":param window: The window the keys were grabbed on, with grabbed and bound what was grabbed
		there, when they are no longer this source's NVDA key grabs; by default those."""
		if grabbed is None:
			window, self._keysWindow = self._keysWindow, None
			grabbed, self._grabbed = self._grabbed, {}
			bound, self._boundGrabbed = self._boundGrabbed, {}
		if window is None:
			return
		# The window may have gone, and its grabs with it.
		gone = error.CatchError(error.BadWindow)
		for keycode, modifiers in grabbed.items():
			self._xiPassiveUngrab(window, keycode, modifiers or [XI_ANY_MODIFIER])
		for keycode, masks in (bound or {}).items():
			self._xiPassiveUngrab(window, keycode, sorted(masks))
		if self._chordKey is not None:
			# A chord does not follow the focus to another window.
			self._chordKey = None
			self._xiPassiveUngrab(window, XI_ANY_KEYCODE, [XI_ANY_MODIFIER])
			self._topGrabsLost(window)
			if self._captureWindow is not None and self._captureWindow.id == window.id:
				self._dropCapture()
		if window.id != self._display.screen().root.id and not any(
			kept is not None and window.id == kept.id for kept in (self._captureWindow, self._captureTop)
		):
			window.change_attributes(event_mask=X.NoEventMask, onerror=gone)

	def _grabKeys(self, window) -> None:
		"""Grab the NVDA keys and the numpad review keys on window: the one with the focus, so that no
		application sees its window lose the focus while one is held, as one grabbed on the root
		would; the root when no window may be grabbed on."""
		self._keysWindow = window
		pending = []
		for keycode, modifiers, label in self._keysWanted():
			mods = modifiers or [XI_ANY_MODIFIER]
			requests = self._xiPassiveGrab(window, keycode, mods)
			# Until they are made, a chord typed in the window as the focus reaches it reaches the
			# application as well: each key's go out as soon as they are built, the NVDA keys' first, and
			# the replies are waited for once.
			self._display.flush()
			pending.append((keycode, modifiers, mods, label, requests))
		refused = []
		for keycode, modifiers, mods, label, requests in pending:
			failed = self._xiGrabFailed(requests)
			if failed is None or failed:
				if label not in refused:
					refused.append(label)
				if failed is not None:
					succeeded = [mod for mod in mods if mod not in failed]
					if succeeded:
						self._xiPassiveUngrab(window, keycode, succeeded)
			else:
				self._grabbed[keycode] = modifiers
		for label in refused:
			log.warning(
				f"NVDA could not take the {label}, which another program holds; "
				"is another screen reader running?",
			)
		self._grabBound(window)

	def _grabBound(self, window) -> None:
		"""Grab the keys bound in every program on window, where the NVDA keys are: as those, they follow
		the focus to each window, a document's or not, and are never left behind on one it has left."""
		pending: list[tuple[int, list[int], list[_XIPassiveGrabDevice]]] = []
		for keycode, bases in self._boundSet.items():
			mods = sorted({base | lock for base in bases for lock in LOCK_COMBINATIONS})
			if mods:
				pending.append((keycode, mods, self._xiPassiveGrab(window, keycode, mods)))
		if not pending:
			return
		self._display.flush()
		refused = 0
		for keycode, mods, requests in pending:
			failed = self._xiGrabFailed(requests)
			if failed is None:
				refused += len(mods)
			else:
				refused += len(failed)
				succeeded = set(mods) - failed
				if succeeded:
					self._boundGrabbed[keycode] = succeeded
		if refused:
			# Asked again on every window the focus reaches, where another program's grab of a key it
			# makes a shortcut of its own refuses NVDA's: the record is not worth a warning each time.
			log.debugWarning(f"{refused} combinations of keys bound to scripts are held by another program")

	def _setBound(self, keys: frozenset[GestureKey]) -> None:
		if keys == self._boundKeys:
			return
		self._boundKeys = keys
		self._makeBoundSet()
		if self._captureWindow is not None and self._captureFocused and self._captureMode != "off":
			# A key no longer bound is the document's again.
			self._applyCapture(self._captureMode)

	def _makeBoundSet(self) -> None:
		"""Work out the bound keys' key codes in the layout there is, and grab them again where the NVDA
		keys are."""
		self._boundSet = boundSet(self._translator, self._boundKeys) if self._translator is not None else {}
		self._modeSets = {}
		window = self._keysWindow
		if window is None:
			return
		bound, self._boundGrabbed = self._boundGrabbed, {}
		for keycode, masks in bound.items():
			self._xiPassiveUngrab(window, keycode, sorted(masks))
		self._yieldToBound()
		self._grabBound(window)

	def _yieldToBound(self) -> None:
		"""Let go of a document's grabs of keys now bound in every program, which its grabs leave out
		from then on. Made on the window the bound keys are grabbed on, or on one the focus comes back
		to, a grab of the same key would be taken over by theirs, and let go of with the document's."""
		kept: list[dict[int, set[int]]] = []
		for window, grabbed in ((self._captureWindow, self._captured), (self._captureTop, self._topGrabbed)):
			left: dict[int, set[int]] = {}
			for keycode, masks in grabbed.items():
				removed = []
				for mask in masks:
					if not self._isBound(keycode, mask):
						left.setdefault(keycode, set()).add(mask)
					else:
						removed.append(mask)
				if removed and window is not None:
					self._xiPassiveUngrab(window, keycode, sorted(removed))
			kept.append(left)
		self._captured, self._topGrabbed = kept

	def _followFocus(self) -> None:
		"""Move the NVDA keys' grabs to the window that has the focus now, if it is another."""
		if self._consumedWanted is None:
			return
		window = self._focusWindow() or self._display.screen().root
		if self._keysWindow is not None and window.id == self._keysWindow.id:
			return
		old, oldGrabbed, oldBound = self._keysWindow, self._grabbed, self._boundGrabbed
		self._grabbed = {}
		self._boundGrabbed = {}
		# Whatever grab took the focus from the old window, a press on the new one is waited for again.
		self._otherGrab = None
		# Taken on the new window before they are let go of on the old, which may hold the new one.
		self._grabKeys(window)
		self._ungrabKeys(old, oldGrabbed, oldBound)

	def _captureSet(self, mode: CaptureMode, keep: bool = True) -> dict[int, set[int]]:
		"""Key code: the modifier masks, without the locks, it is captured with in mode.

		:param keep: Whether what is worked out is kept for the next ask, as the X thread, which owns the
			cache, keeps it; the decider works it out from copies and keeps nothing, or it could put in a
			set the X thread had just made stale.
		"""
		if mode == "off" or self._translator is None:
			return {}
		kept = self._modeSets.get(mode)
		if kept is not None:
			return kept
		wanted = captureSet(self._translator, mode, self._gestureKeys.get(mode, frozenset()))
		# Copied in one step each, as the X thread changes them as the focus moves.
		for keycode in tuple(self._grabbed):
			# The NVDA keys' own grabs, on the same window, would be taken over.
			wanted.pop(keycode, None)
		for keycode, bases in dict(self._boundSet).items():
			# And so would the bound keys', which take them in a document too.
			if keycode in wanted:
				wanted[keycode] -= bases
				if not wanted[keycode]:
					del wanted[keycode]
		if keep:
			self._modeSets[mode] = wanted
		return wanted

	def _grabSet(self) -> dict[int, set[int]]:
		"""What is grabbed while the focus is in a document in either mode, or on an item of a list: the
		keys of every mode, as which mode is in force is asked at the moment of each key, for the mode
		can change between a key and the next sooner than a grab could follow."""
		grabbed: dict[int, set[int]] = {}
		for mode in CAPTURE_MODES:
			for keycode, masks in self._captureSet(mode).items():
				grabbed.setdefault(keycode, set()).update(masks)
		return grabbed

	def _askMode(self) -> CaptureMode | None:
		if self._modeNow is None:
			return None
		try:
			return self._modeNow()
		# Whatever NVDA's focus raises, the key stays NVDA's to decide, as it was captured for.
		except Exception:  # noqa: BLE001
			log.debugWarning("Asking NVDA's mode for a captured key", exc_info=True)
			return None

	def _capturedNow(self, keycode: int, modifiers: int, waitUntil: float | None = None) -> bool:
		"""Whether NVDA, in the mode it is in at this moment, takes this press.

		:param waitUntil: Until when to wait for NVDA's focus to reach a document, for a key typed in a
			window that held one, before NVDA's focus has followed the window.
		"""
		if self._isBound(keycode, modifiers):
			# NVDA's in every mode, and outside a document.
			return True
		mode = self._askMode()
		while mode == "off" and waitUntil is not None and time.monotonic() < waitUntil:
			time.sleep(0.01)
			mode = self._askMode()
		if mode is None:
			return True
		# On the decider's thread, whose answer is not kept for the X thread's.
		masks = self._captureSet(mode, keep=False).get(keycode)
		return masks is not None and modifiers & 0xFF & ~(X.LockMask | NUM_LOCK_MASK) in masks

	def _setGestures(self, browse: frozenset[GestureKey], focus: frozenset[GestureKey]) -> None:
		wanted = {"browse": browse, "focus": focus}
		if wanted == self._gestureKeys:
			return
		self._gestureKeys = wanted
		self._modeSets = {}
		if self._captureMode != "off":
			self._applyCapture(self._captureMode)

	def _setCapture(self, mode: CaptureMode, processID: int | None = None) -> None:
		# Asked again and again while the focus is in a document: the grabs follow the focus, which
		# may have gone to another window since they were made. Both modes' keys are grabbed in either,
		# so a change between them changes no grab.
		self._documentPending = None
		window = self._captureWindow
		# NVDA's focus follows the keyboard's to another window only once that window's application has
		# said so: until then its mode is still the document's, which is no reason to take the keys of
		# another application. A document in another window of the same one is, and so is one of
		# another application once NVDA's focus is in it.
		if mode != "off":
			# Off says nothing of the document whose keys stay grabbed while the focus is away.
			self._captureProcess = processID
		if (
			window is not None
			and not self._captureFocused
			and (mode == "off" or self._modeIsStillAway(window, processID))
		):
			self._captureMode = mode
			self._logCapture("off")
			return
		if (mode == "off") != (self._captureMode == "off") or (
			mode != "off" and (window is None or not self._captureFocused)
		):
			self._applyCapture(mode)
		else:
			self._captureMode = mode
			self._logCapture(mode if window is not None else "off")

	def _focusCapture(self, focused: bool) -> None:
		"""Follow the focus leaving or reaching the window a document's keys are grabbed on.

		They stay grabbed while the focus is elsewhere, where they take no key, so as to be there the
		moment it comes back: NVDA's focus follows only once the application has told it, and a key
		typed before then, as the first after Alt+Tab, would reach the document. Each such key is held
		until NVDA's focus is in the document again, or for DOCUMENT_WAIT, and decided by its mode then.
		"""
		self._captureFocused = focused
		if not focused:
			if self._captureMode != "off":
				self._dormantMode = self._captureMode
			return
		if self._captureMode == "off" and self._dormantMode is not None:
			self._captureMode = self._dormantMode
			self._documentPending = time.monotonic() + DOCUMENT_GRACE
		self._dormantMode = None

	def _topFocus(self, focusIn: bool, detail: int) -> None:
		"""Follow the focus reaching or leaving the top-level window the capture window is inside.

		The window manager gives the focus to the top-level window, and the program moves it to its own
		window inside a moment later; a key typed in between reaches the program, as no grab of the
		capture window takes it. The focus coming to the top-level window from outside it is the
		document's coming back, as the program has the focus nowhere else in it then; coming there from
		a window inside it, it has left the document for something else in the same window.
		"""
		wasOnTop = self._captureOnTop
		self._captureOnTop = False
		if focusIn and detail in (X.NotifyNonlinear, X.NotifyAncestor):
			self._wantTop(True)
			self._captureOnTop = True
			self._focusCapture(True)
			return
		if focusIn or detail == X.NotifyInferior:
			# Inside the top-level window, where the capture window's own grabs and focus are what count.
			self._wantTop(False)
			if wasOnTop and not self._focusIsInCapture():
				self._focusCapture(False)
			return
		self._wantTop(True)
		if wasOnTop:
			self._focusCapture(False)

	def _focusIsInCapture(self) -> bool:
		"""Whether the keyboard focus is on the capture window or a window inside it."""
		window = self._captureWindow
		if window is None:
			return False
		root = self._display.screen().root
		try:
			focus = self._display.get_input_focus().focus
			for _level in range(16):
				if isinstance(focus, int) or focus.id == root.id:
					return False
				if focus.id == window.id:
					return True
				focus = focus.query_tree().parent
		except error.BadWindow:
			return False
		return False

	def _topLevel(self, window):
		"""The top-level window window is inside, the window manager's client window, which has
		WM_STATE; None when that is window itself or cannot be told."""
		root = self._display.screen().root
		current = window
		try:
			for _level in range(16):
				if current.get_full_property(self._wmStateAtom, X.AnyPropertyType) is not None:
					break
				parent = current.query_tree().parent
				if isinstance(parent, int) or parent.id == root.id:
					break
				current = parent
			else:
				return None
		except error.BadWindow:
			return None
		return None if current.id == window.id else current

	def _wantTop(self, wanted: bool) -> None:
		self._topWanted = wanted
		if wanted:
			self._grabTop()
		else:
			self._ungrabTop()

	def _topGrabsLost(self, window) -> None:
		"""Follow every grab of this source on window having been let go of at once, as a chord's end
		does: on the top-level window, they are made again while they are wanted."""
		top = self._captureTop
		if top is None or window.id != top.id:
			return
		self._topGrabbed = {}
		if self._topWanted:
			self._grabTop()

	def _grabTop(self) -> None:
		top = self._captureTop
		if top is None or self._topGrabbed or not self._captured:
			return
		pending: list[tuple[int, list[int], list[_XIPassiveGrabDevice]]] = []
		for keycode, masks in self._captured.items():
			mods = sorted(masks)
			if mods:
				pending.append((keycode, mods, self._xiPassiveGrab(top, keycode, mods)))
		self._display.flush()
		# Another program's grab of the same key there, or the window gone, leaves that key ungrabbed, and
		# a press of it is not one the X server will hold.
		grabbed: dict[int, set[int]] = {}
		for keycode, mods, requests in pending:
			failed = self._xiGrabFailed(requests)
			if failed is not None:
				succeeded = set(mods) - failed
				if succeeded:
					grabbed[keycode] = succeeded
		self._topGrabbed = grabbed

	def _ungrabTop(self) -> None:
		top, grabbed, self._topGrabbed = self._captureTop, self._topGrabbed, {}
		if top is None or not grabbed:
			return
		for keycode, masks in grabbed.items():
			self._xiPassiveUngrab(top, keycode, sorted(masks))
		self._display.flush()

	def _modeIsStillAway(self, window, processID: int | None) -> bool:
		"""Whether NVDA's mode may still be that of the document on window, which has lost the keyboard
		focus to a window of another application.

		:param processID: The process of the document NVDA's mode comes from, when known.
		"""
		away = self._windowPid(window)
		if processID and away and processID != away and processID != self._clientPid(window):
			# NVDA's focus has reached another application's document; its window is where the keys go.
			return False
		return self._otherProcess(window, self._focusWindow())

	def _otherProcess(self, window, other) -> bool:
		"""Whether other is a window of another process than window: by the processes the windows say they
		are of, or by those of the X clients that made them. Two programs Flatpak runs both say they are
		process 2 or so, their numbers in PID namespaces of their own; one program's windows are all of
		one X client, as a rule, and a test can make windows of other programs as one client."""
		said, saidOther = self._windowPid(window), self._windowPid(other)
		client, clientOther = self._clientPid(window), self._clientPid(other)
		return said != saidOther or (client is not None and clientOther is not None and client != clientOther)

	def _windowPid(self, window) -> int | None:
		"""The process a window belongs to, by its own _NET_WM_PID or its nearest parent's."""
		root = self._display.screen().root
		try:
			for _level in range(4):
				if window is None:
					return None
				pid = window.get_full_property(self._pidAtom, X.AnyPropertyType)
				if pid is not None and len(pid.value):
					return int(pid.value[0])
				parent = window.query_tree().parent
				if isinstance(parent, int) or parent.id == root.id:
					return None
				window = parent
		except error.BadWindow:
			return None
		return None

	def _resVersion(self) -> tuple[int, int]:
		try:
			reply = self._display.res_query_version(res.RES_MAJOR_VERSION, res.RES_MINOR_VERSION)
		except error.XError:
			return (0, 0)
		return (reply.server_major, reply.server_minor)

	def _clientPid(self, window) -> int | None:
		"""The process of the X client that made window, as the X server has it from the client's
		connection, as this machine numbers it; None where the server cannot say, as for a client over
		the network or a server without the X-Resource extension.

		_NET_WM_PID is what the client says of itself: its process ID in its own PID namespace, which for
		a program Flatpak runs, as Discord, is 5 or so, no process of this machine's, nor the one NVDA
		has for its document.
		"""
		if window is None or not self._hasRes:
			return None
		try:
			reply = self._display.res_query_client_ids(
				[{"client": window.id, "mask": res.LocalClientPIDMask}]
			)
		except error.XError:
			return None
		for clientId in reply.ids:
			if clientId.spec.mask == res.LocalClientPIDMask and len(clientId.value):
				return int(clientId.value[0])
		return None

	def _documentExpiry(self, now: float) -> float | None:
		"""Let go of the keys of a document kept grabbed on a window the focus came back to, once NVDA's
		focus has not reached the document in DOCUMENT_GRACE: the focus is not in it.

		:return: When to look again, or None while no such keys are grabbed.
		"""
		if self._documentPending is None:
			return None
		if now < self._documentPending:
			return self._documentPending
		self._documentPending = None
		self._dropCapture()
		self._captureMode = "off"
		self._logCapture("off")
		return None

	def _dropCapture(self) -> None:
		"""Ungrab the captured keys, leaving the mode as it is."""
		self._wantTop(False)
		top, self._captureTop = self._captureTop, None
		self._captureOnTop = False
		if top is not None and (self._keysWindow is None or top.id != self._keysWindow.id):
			top.change_attributes(event_mask=X.NoEventMask, onerror=error.CatchError(error.BadWindow))
		window, self._captureWindow = self._captureWindow, None
		if window is not None:
			# The window may have gone, and its grabs with it.
			gone = error.CatchError(error.BadWindow)
			for keycode, masks in self._captured.items():
				self._xiPassiveUngrab(window, keycode, sorted(masks))
			if self._keysWindow is None or window.id != self._keysWindow.id:
				window.change_attributes(event_mask=X.NoEventMask, onerror=gone)
		self._captured = {}
		self._captureFocused = False
		self._dormantMode = None

	def _applyCapture(self, mode: CaptureMode) -> None:
		self._captureMode = mode
		d = self._display
		self._dropCapture()
		wanted = self._grabSet() if mode != "off" else {}
		window = self._focusWindow() if wanted else None
		if window is None:
			d.sync()
			self._logCapture("off")
			return
		pending: list[tuple[int, list[int], list[_XIPassiveGrabDevice]]] = []
		for keycode, bases in wanted.items():
			mods = sorted({base | lock for base in bases for lock in LOCK_COMBINATIONS})
			if mods:
				pending.append((keycode, mods, self._xiPassiveGrab(window, keycode, mods)))
		self._captureWindow = window
		self._captureWindowProcess = self._windowPid(window)
		self._captureClientProcess = self._clientPid(window)
		self._captureFocused = True
		self._captureTop = self._topLevel(window)
		if self._captureTop is not None:
			# As _focusWindow has the focus window's, so that the NVDA keys' grabs coming and going leave
			# each window's events as they were.
			self._captureTop.change_attributes(
				event_mask=X.FocusChangeMask | X.StructureNotifyMask,
				onerror=error.CatchError(error.BadWindow),
			)
		# The window has the focus, which the NVDA keys follow too, the more surely for a second look.
		d.flush()
		refused = 0
		for keycode, mods, requests in pending:
			failed = self._xiGrabFailed(requests)
			if failed is None:
				refused += len(mods)
			else:
				refused += len(failed)
				succeeded = set(mods) - failed
				if succeeded:
					self._captured[keycode] = succeeded
		self._followFocus()
		if refused:
			log.debugWarning(f"{refused} key combinations for {mode} mode are held by another program")
		self._logCapture(mode)

	def _logCapture(self, mode: CaptureMode) -> None:
		# Grabs are made again on every change of window, and tried again and again while there is
		# no window to make them on; only a change of what is captured is worth a record.
		if mode != self._loggedCapture:
			self._loggedCapture = mode
			log.debug(f"Keys captured for {mode} mode")

	def _focusWindow(self):
		"""The window to grab captured keys and the NVDA keys on, watched for the focus leaving it; None
		when there is none to grab them on.

		A grab on the window that has the keyboard focus still has the X server send that window a
		focus-out and a focus-in of the grab's as it activates and ends. GTK ignores them on the small
		window of its own inside a top-level window, which has the focus as a rule, but counts them on
		the top-level window itself: a key the grabs on a document's top-level window take, in the moment
		after the window manager gives it the focus, makes Firefox and the page see a blur and a focus.
		One on any other window, the root included, takes the focus from the application for as long as
		the key is held, and Firefox then reports its window inactive and active again for every key. A window
		of NVDA's own is never grabbed on: it has the focus only until NVDA's focus follows, and a grab
		there while it opens left wxGTK's modal dialogs crashing as they closed.
		"""
		d = self._display
		root = d.screen().root
		focus = d.get_input_focus().focus
		if isinstance(focus, int) or focus.id == root.id:
			return None
		gone = error.CatchError(error.BadWindow)
		window = focus
		try:
			for _level in range(4):
				pid = window.get_full_property(self._pidAtom, X.AnyPropertyType)
				if pid is not None and len(pid.value) and pid.value[0] == os.getpid():
					return None
				if pid is not None:
					break
				parent = window.query_tree().parent
				if isinstance(parent, int) or parent.id == root.id:
					break
				window = parent
		except error.BadWindow:
			return None
		focus.change_attributes(event_mask=X.FocusChangeMask | X.StructureNotifyMask, onerror=gone)
		d.sync()
		return None if gone.get_error() else focus

	def _hold(self, hold: bool) -> None:
		self._holdWanted = hold
		d = self._display
		if hold:
			root = d.screen().root
			held = bool(self._masterKeyboards)
			grabbed: list[int] = []
			for master in self._masterKeyboards:
				try:
					reply = xinput.XIGrabDevice(
						display=d.display,
						opcode=self._xiOpcode,
						grab_window=root,
						time=X.CurrentTime,
						cursor=X.NONE,
						deviceid=master,
						grab_mode=xinput.GrabModeAsync,
						paired_device_mode=xinput.GrabModeAsync,
						owner_events=False,
						mask=xinput.KeyPressMask | xinput.KeyReleaseMask,
					)
				except error.XError:
					held = False
					break
				if reply.status != X.GrabSuccess:
					held = False
					break
				grabbed.append(master)
			self._held = held
			if not self._held:
				for master in grabbed:
					xinput.XIUngrabDevice(
						display=d.display,
						opcode=self._xiOpcode,
						time=X.CurrentTime,
						deviceid=master,
						onerror=error.CatchError(),
					)
				if self._holdRetry is None:
					log.warning(
						"Another program holds the keyboard, so keys still reach applications during input help "
						"until it lets go"
					)
				# A menu or a password prompt lets go as it closes, and input help would otherwise go on
				# describing keys that act on the program as well.
				self._holdRetry = time.monotonic() + HOLD_RETRY
			else:
				self._holdRetry = None
				# It takes the place of any grab of this source that was active.
				self._grabKey = self._serverGrab = None
				self._keptHold = None
				self._keptKeys = set()
		else:
			# An NVDA key held as the hold ends went down under it, where no grab of its own became
			# active: the keys after it in the same hold are made NVDA's as those after a key NVDA passed
			# are, or they would reach the application as well, as after turning input help off.
			nvdaKey = next(
				(
					code
					for code in sorted(self._keyboardDown)
					if code in NVDA_MODIFIER_KEYCODES and code in self._grabbed
				),
				None,
			)
			if nvdaKey is not None:
				self._holdChord(nvdaKey)
			for master in self._masterKeyboards:
				xinput.XIUngrabDevice(
					display=d.display,
					opcode=self._xiOpcode,
					time=X.CurrentTime,
					deviceid=master,
					onerror=error.CatchError(),
				)
			d.sync()
			self._held = False
			self._holdRetry = None
			self._grabKey = self._serverGrab = None
			self._keptHold = None
			self._keptKeys = set()

	def _retryHold(self, now: float) -> float | None:
		""":return: When to try again to hold the keyboard, or None while there is no need."""
		if self._holdRetry is not None and now >= self._holdRetry:
			self._hold(True)
		return self._holdRetry

	def _fake(
		self, keycode: int, isUp: bool, echo: bool = True, modifiers: tuple[int, ...] | None = None
	) -> None:
		"""Send a key through XTEST, or as soon as it can reach the application.

		The X server drops a press of a key that another device holds down, as the keyboard does the key
		of a script that sends on the gesture it ran for; such a press, and everything sent after it,
		waits for the keyboard to let the key go. A release of a key only the keyboard holds is dropped
		here, as the server would drop it. Sent while a grab of this source holds the keyboard, the key
		comes to that grab, which replays it to the application as one sent here.

		:param echo: Whether the key's own event is dropped rather than delivered to NVDA.
		:param modifiers: Key codes of the modifiers a press put off was typed with, of which those
			the keyboard no longer holds are pressed here for it.
		"""
		if self._unsent or (not isUp and keycode in self._keyboardDown):
			if modifiers is None:
				# As NVDA sends a key back, it leaves out the modifiers the keyboard holds; a person lets
				# go of Shift before Tab as often as not, and Shift+Tab would come as Tab.
				modifiers = () if isUp else self._modifiersHeld()
			self._unsent.append((keycode, isUp, echo, modifiers))
			return
		if isUp and keycode in self._keyboardDown and keycode not in self._xtestDown:
			return
		pressed = [] if isUp else [code for code in modifiers or () if code not in self._keycodesDown]
		for code in pressed:
			self._send(code, False, True)
		if pressed:
			self._modifiersFor[keycode] = pressed
		self._send(keycode, isUp, echo)
		if isUp:
			for code in reversed(self._modifiersFor.pop(keycode, ())):
				self._send(code, True, True)
		self._display.flush()

	def _send(self, keycode: int, isUp: bool, echo: bool) -> None:
		if echo:
			with self._lock:
				self._echoes.append((time.monotonic(), keycode, isUp))
		xtest.fake_input(self._display, X.KeyRelease if isUp else X.KeyPress, keycode)

	def _modifiersHeld(self) -> tuple[int, ...]:
		with self._lock:
			translator = self._translator
			if translator is None:
				return ()
			return tuple(
				code for code in sorted(self._keyboardDown) if translator.translate(code)[0] in MODIFIER_VKS
			)

	def _typeKey(self, vkCode: int, extended: bool, isUp: bool, scanCode: int | None = None) -> None:
		"""Press or release a key as a keyboard of the X server's would, so that the grabs take it and
		NVDA has it as it has any key, as Windows' hook has a key another program sends."""
		with self._lock:
			translator = self._translator
			keycode = translator.keycodeFor(vkCode, extended, scanCode) if translator else None
		if keycode is None:
			log.debugWarning("No key on this keyboard sends the virtual key asked for")
			return
		if isUp:
			if keycode not in self._typedDown:
				return
			self._typedDown.discard(keycode)
			self._fake(keycode, True, echo=False)
			if self._numLockBefore is not None and not any(
				code - 8 in keyMap.NUMPAD for code in self._typedDown
			):
				self._setLock(NUM_LOCK_MASK, self._numLockBefore)
				self._numLockBefore = None
			return
		numpad = keyMap.NUMPAD.get(keycode - 8)
		if numpad is not None and not extended and vkCode in numpad[1:] and self._xkbOpcode is not None:
			# The key has one code with Num Lock on and another with it off, and the X server picks by the
			# lock; it is put back once no such key is held. Asked of the server, as the last event's state
			# is behind a lock changed here.
			wanted = vkCode == numpad[1]
			if self._numLockBefore is None:
				state = _XkbGetState(
					display=self._display.display, opcode=self._xkbOpcode, deviceSpec=XKB_CORE_KEYBOARD
				)
				numLockOn = bool(state.lockedMods & NUM_LOCK_MASK)
				if numLockOn != wanted:
					self._numLockBefore = numLockOn
			if self._numLockBefore is not None:
				self._setLock(NUM_LOCK_MASK, wanted)
		self._typedDown.add(keycode)
		self._fake(keycode, False, echo=False)

	def _releaseTypedKeys(self, atExit: bool = False) -> None:
		"""Let go of every key typed here that is still down.

		:param atExit: As NVDA stops, when what waits for the keyboard to let a key go is never sent:
			the releases go at once, of every key XTEST holds, rather than behind it for ever.
		"""
		if atExit:
			self._unsent.clear()
			for keycode in sorted(self._typedDown | self._xtestDown):
				self._send(keycode, True, echo=False)
			self._typedDown.clear()
			self._xtestDown.clear()
			self._modifiersFor.clear()
		for keycode in list(self._typedDown):
			self._fake(keycode, True, echo=False)
		self._typedDown.clear()
		if self._numLockBefore is not None:
			self._setLock(NUM_LOCK_MASK, self._numLockBefore)
			self._numLockBefore = None

	def _sendUnsent(self) -> None:
		"""Send what waited for the keyboard to let a key go, up to the next key it still holds."""
		unsent, self._unsent = self._unsent, deque()
		while unsent:
			self._fake(*unsent.popleft())
			if self._unsent:
				self._unsent.extend(unsent)
				return

	def _setCapsLock(self, on: bool) -> None:
		self._setLock(X.LockMask, on)

	def _setLock(self, mask: int, on: bool) -> None:
		if self._xkbOpcode is None:
			log.debugWarning("The X server has no XKB extension to set a lock with")
			return
		_XkbLatchLockState(
			display=self._display.display,
			opcode=self._xkbOpcode,
			deviceSpec=XKB_CORE_KEYBOARD,
			affectModLocks=mask,
			modLocks=mask if on else 0,
			lockGroup=False,
			groupLock=0,
			affectModLatches=0,
			modLatches=0,
			latchGroup=False,
			groupLatch=0,
		)
		self._display.flush()
