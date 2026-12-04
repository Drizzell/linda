"""GNOME Shell 51 app module behaviour: Alt+Tab initial selection ordering (issue 64) and Super+V
message list notifications (issue 65).

Run under the rig:
	nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_gnomeShell.py
"""

from pathlib import Path

import harness

PRELUDE = r"""
import NVDAHelper  # noqa: F401
import languageHandler

languageHandler.setLanguage("en")
import api
import controlTypes
import speech
import ui
from appModules import gnome_shell
from linuxPlatform.atspi.client import Node


class FakeObj(gnome_shell.ShellObject):
	def _get_name(self):
		return self._name

	def _get_states(self):
		return set(self._states)


class FakePanel(gnome_shell.UnnamedPanel, FakeObj):
	pass


def makeObj(cls, role, name="", states=(), parent=None, node=None):
	obj = object.__new__(cls)
	obj._propertyCache = {}
	obj.role = role
	obj._name = name
	obj._states = set(states)
	obj.parent = parent
	obj.node = node
	obj.atspiName = name
	return obj


class FakeApp(gnome_shell.AppModule):
	def __init__(self):
		pass
"""


def _run(tmp_path: Path, body: str):
	done = harness.runChild(tmp_path, PRELUDE + body, timeout=60)
	assert done.error is None, f"{done.error}\n{done.stderr[-4000:]}"
	return done.value


def test_switcherAnnouncesFirstSelectionBeforePopupFocus(tmp_path: Path):
	"""When GNOME 51 marks the first Alt+Tab item SELECTED before the switcher popup gains focus,
	gainFocus on the popup announces that initial selection (both named app switcher items and
	unnamed window switcher icons whose label was renamed right before focus), while lock-screen
	calendar selections stay silent (issue 64)."""
	value = _run(
		tmp_path,
		r"""
spoken = []
canceled = []
speech.cancelSpeech = lambda: canceled.append(True)
ui.message = lambda text, **kw: spoken.append(text)
gnome_shell._isSwitcherModifierHeld = lambda: False

app = FakeApp()
otherFocus = makeObj(FakeObj, controlTypes.Role.EDITABLETEXT, "Search")
api.getFocusObject = lambda: otherFocus
nextHandler = lambda: None

# 1. App switcher: item selected BEFORE switcher popup gains focus.
popup = makeObj(FakePanel, controlTypes.Role.PANEL, "", states=())
item1 = makeObj(FakeObj, controlTypes.Role.BUTTON, "Files", states={controlTypes.State.SELECTED}, parent=popup)
app.event_stateChange(item1, nextHandler)
beforeFocus = list(spoken)
popup._states.add(controlTypes.State.FOCUSED)
popup.invalidateCache()
app.event_gainFocus(popup, nextHandler)
afterFirstFocus = list(spoken)

# Subsequent Tab while popup is already focused still speaks directly on stateChange.
item2 = makeObj(
	FakeObj, controlTypes.Role.BUTTON, "Google Chrome", states={controlTypes.State.SELECTED}, parent=popup
)
app.event_stateChange(item2, nextHandler)
afterSecondTab = list(spoken)

# 2. Window switcher: unnamed icon selected + title label renamed BEFORE popup gains focus.
winPopup = makeObj(FakePanel, controlTypes.Role.PANEL, "", states=())
winIcon = makeObj(FakeObj, controlTypes.Role.BUTTON, "", states={controlTypes.State.SELECTED}, parent=winPopup)
winLabel = makeObj(FakeObj, controlTypes.Role.STATICTEXT, "Terminal — bash", states=(), parent=winPopup)
app.event_stateChange(winIcon, nextHandler)
app.event_nameChange(winLabel, nextHandler)
beforeWinFocus = list(spoken)
winPopup._states.add(controlTypes.State.FOCUSED)
winPopup.invalidateCache()
app.event_gainFocus(winPopup, nextHandler)
afterWinFocus = list(spoken)

# 3. Lock screen calendar day button selected without any popup focus stays silent.
calBox = makeObj(FakePanel, controlTypes.Role.PANEL, "", states=())
dayBtn = makeObj(FakeObj, controlTypes.Role.BUTTON, "28", states={controlTypes.State.SELECTED}, parent=calBox)
app.event_stateChange(dayBtn, nextHandler)
afterCalendar = list(spoken)

result = {
	"beforeFocus": beforeFocus,
	"afterFirstFocus": afterFirstFocus,
	"afterSecondTab": afterSecondTab,
	"beforeWinFocus": beforeWinFocus,
	"afterWinFocus": afterWinFocus,
	"afterCalendar": afterCalendar,
}
""",
	)
	assert value == {
		"beforeFocus": [],
		"afterFirstFocus": ["Files"],
		"afterSecondTab": ["Files", "Google Chrome"],
		"beforeWinFocus": ["Files", "Google Chrome"],
		"afterWinFocus": ["Files", "Google Chrome", "Terminal — bash"],
		"afterCalendar": ["Files", "Google Chrome", "Terminal — bash"],
	}


def test_switcherFallbackScanAndMessageListNotifications(tmp_path: Path):
	"""Alt+Tab popup that already has a selected item at focus time (without a prior stateChange)
	speaks it when Alt is held; Super+V notifications speak both as ShellNotification (Role.ALERT)
	and as focused unnamed message panels, while container panels holding a calendar or entry stay
	silent (issues 64 and 65)."""
	value = _run(
		tmp_path,
		r"""
spoken = []
speech.cancelSpeech = lambda: None
ui.message = lambda text, **kw: spoken.append(text)

childrenMap = {}
rolesMap = {}
namesMap = {}
statesMap = {}
objectsMap = {}


def makeNode(path, role, name="", states=(), children=()):
	n = Node(":1.9", path, None)
	rolesMap[n] = role
	namesMap[n] = name
	statesMap[n] = frozenset(states)
	childrenMap[n] = list(children)
	return n


class FakeClient:
	def role(self, n):
		return rolesMap[n]

	def name(self, n):
		return namesMap[n]

	def states(self, n):
		return statesMap[n]

	def attributes(self, n):
		return {}

	def relations(self, n):
		return []

	def interfaces(self, n):
		return frozenset()

	def parent(self, n):
		return None


fakeClient = FakeClient()
gnome_shell.atspiHandler.client = lambda: fakeClient
gnome_shell.childNodes = lambda n, limit=40: childrenMap.get(n, [])
gnome_shell.atspiHandler.getObject = lambda n: objectsMap.get(n)
import NVDAObjects.AtSpi as atspiObjects
atspiObjects._client = lambda: fakeClient
atspiObjects.childNodes = lambda n, states=None, limit=40: childrenMap.get(n, [])

app = FakeApp()
nextHandler = lambda: None

# 1. Switcher popup gaining focus with Alt held and item already selected (no prior stateChange).
selNode = makeNode("/sw/item", "push button", "Firefox", ("selected", "showing"))
swNode = makeNode("/sw", "panel", "", ("focused", "showing"), [selNode])
objectsMap[selNode] = makeObj(
	FakeObj, controlTypes.Role.BUTTON, "Firefox", states={controlTypes.State.SELECTED}, node=selNode
)
swPanel = makeObj(FakePanel, controlTypes.Role.PANEL, "", states={controlTypes.State.FOCUSED}, node=swNode)
gnome_shell._isSwitcherModifierHeld = lambda: True
app.event_gainFocus(swPanel, nextHandler)
afterSwitcher = list(spoken)

# 2. Super+V focused unnamed message panel (not Alt-held, no calendar/entry inside).
gnome_shell._isSwitcherModifierHeld = lambda: False
titleNode = makeNode("/msg/t", "label", "Text Editor")
bodyNode = makeNode("/msg/b", "label", "Test Body")
msgNode = makeNode("/msg", "panel", "", ("focusable", "focused", "showing"), [titleNode, bodyNode])
msgPanel = makeObj(
	FakePanel,
	controlTypes.Role.PANEL,
	"",
	states={controlTypes.State.FOCUSABLE, controlTypes.State.FOCUSED},
	node=msgNode,
)
app.event_gainFocus(msgPanel, nextHandler)
afterMessagePanel = list(spoken)

# 3. Date-menu container panel holding a calendar stays silent.
calNode = makeNode("/date/cal", "calendar", "")
hdrNode = makeNode("/date/hdr", "label", "Saturday November 28")
dateNode = makeNode("/date", "panel", "", ("focused", "showing"), [hdrNode, calNode])
datePanel = makeObj(FakePanel, controlTypes.Role.PANEL, "", states={controlTypes.State.FOCUSED}, node=dateNode)
app.event_gainFocus(datePanel, nextHandler)
afterDateContainer = list(spoken)

# 4. ShellNotification (Role.ALERT) gets name from notificationText and discards UNAVAILABLE.
nTitle = makeNode("/notif/t", "label", "Text Editor")
nBody = makeNode("/notif/b", "label", "Test Body")
# Deliberately omit "sensitive" state (as GNOME Shell does) so ShellObject must discard UNAVAILABLE.
alertNode = makeNode("/notif", "notification", "", ("focused", "showing"), [nTitle, nBody])
notif = object.__new__(gnome_shell.ShellNotification)
notif._propertyCache = {}
notif.node = alertNode
notifName = notif.name
notifUnavailable = controlTypes.State.UNAVAILABLE in notif.states

result = {
	"afterSwitcher": afterSwitcher,
	"afterMessagePanel": afterMessagePanel,
	"afterDateContainer": afterDateContainer,
	"notifName": notifName,
	"notifUnavailable": notifUnavailable,
}
""",
	)
	assert value == {
		"afterSwitcher": ["Firefox"],
		"afterMessagePanel": ["Firefox", "Text Editor Test Body"],
		"afterDateContainer": ["Firefox", "Text Editor Test Body"],
		"notifName": "Text Editor Test Body",
		"notifUnavailable": False,
	}


def test_switcherWindowActivateBatchQueuesGainFocusBeforeSelection(tmp_path: Path):
	"""When GNOME Shell activates Main stage, focuses the switcher popup, and selects the first
	item in the same pumpAll batch (issue #104), gainFocus is queued BEFORE stateChange/nameChange
	so event_foreground's cancelSpeech() does not silence the first Alt+Tab announcement."""
	value = _run(
		tmp_path,
		r"""
import types

import core
import eventHandler
from linuxPlatform.atspi import client as atspiClient
from linuxPlatform.atspi import handler
from linuxPlatform.atspi.client import ROOT_PATH

core.callLater = lambda *args, **kwargs: None
core.requestPump = lambda: None
DESKTOP = Node("org.a11y.atspi.Registry", ROOT_PATH, None)
shell = Node(":1.10", ROOT_PATH, None)
stage = Node(":1.10", "/stage", None)
popup = Node(":1.10", "/popup", None)
item = Node(":1.10", "/item", None)
label = Node(":1.10", "/label", None)

parents = {
	shell.key: DESKTOP,
	stage.key: shell,
	popup.key: stage,
	item.key: popup,
	label.key: popup,
}
roles = {
	shell.key: "application",
	stage.key: "window",
	popup.key: "panel",
	item.key: "push button",
	label.key: "label",
}
names = {
	shell.key: "gnome-shell",
	stage.key: "Main stage",
	popup.key: "",
	item.key: "Terminal",
	label.key: "Terminal — bash",
}
states = {
	stage.key: frozenset({"active", "showing"}),
	popup.key: frozenset({"focused", "showing"}),
	item.key: frozenset({"selected", "showing"}),
	label.key: frozenset({"showing"}),
}


class Client:
	def applications(self):
		return [shell]

	def desktop(self):
		return DESKTOP

	def parent(self, n):
		return parents.get(n.key)

	def role(self, n):
		return roles[n.key]

	def name(self, n):
		return names[n.key]

	def states(self, n):
		return states.get(n.key, frozenset())

	def toolkit(self, n):
		return "clutter"

	def isHung(self, busName):
		return False


atspiClient._client = Client()
handler._waylandRules = True
handler._setForeground(None)
handler._settleStartedAt = None
handler._applicationNames.clear()
handler._roles.clear()
handler._retries.clear()
handler._rescans.clear()
handler.liveRegions.handle = lambda event: False
handler._isWithheldWhileLocked = lambda node: False
handler._shouldAccept = lambda nvdaEvent, node: True
other = Node(":1.20", "/other", None)
eventHandler.lastQueuedFocusObject = types.SimpleNamespace(node=other)

queued = []
eventHandler.queueEvent = lambda name, obj: queued.append((name, obj.node.path))
handler.eventObject = lambda n: types.SimpleNamespace(
	node=n,
	role=None,
	name=names.get(n.key, ""),
	states=set(),
	value=None,
	description=None,
	keyboardShortcut=None,
	positionInfo={},
	atspiRole=roles.get(n.key, "panel"),
)

with handler._queueLock:
	handler._queue.clear()
	handler._queue.extend([
		("window:activate", stage, 0, 0, None),
		("object:state-changed:focused", popup, 1, 0, None),
		("object:state-changed:selected", item, 1, 0, None),
		("object:property-change:accessible-name", label, 0, 0, "Terminal — bash"),
	])
handler.pumpAll()
result = queued
""",
	)
	assert value == [
		["gainFocus", "/popup"],
		["stateChange", "/item"],
		["nameChange", "/label"],
	], value


def test_switcherSurvivesForegroundCancelAndWorksWithoutKeyd(tmp_path: Path):
	"""If stateChange/nameChange arrives while the popup already has FOCUSED in AT-SPI before
	NVDA switches focus to GNOME Shell, gainFocus re-announces the choice after event_foreground
	cancels speech; fallback scan also works without linda-keyd (_isSwitcherModifierHeld False),
	while calendar panels stay silent (issue #104)."""
	value = _run(
		tmp_path,
		r"""
import eventHandler

spoken = []
speech.cancelSpeech = lambda: spoken.clear()
ui.message = lambda text, **kw: spoken.append(text)
gnome_shell._isSwitcherModifierHeld = lambda: False
eventHandler.isPendingEvents = lambda *args, **kwargs: False

app = FakeApp()
desktopFocus = makeObj(FakeObj, controlTypes.Role.PANE, "Desktop")
api.getFocusObject = lambda: desktopFocus
nextHandler = lambda: None

# 1. App switcher: popup ALREADY focused in AT-SPI, stateChange arrives before gainFocus,
# then gainFocus runs event_foreground (cancelSpeech) before event_gainFocus.
popup = makeObj(FakePanel, controlTypes.Role.PANEL, "", states={controlTypes.State.FOCUSED})
popup.appModule = app
item = makeObj(FakeObj, controlTypes.Role.BUTTON, "Terminal", states={controlTypes.State.SELECTED}, parent=popup)
app.event_stateChange(item, nextHandler)
beforeFocus = list(spoken)
# Simulate doPreGainFocus -> event_foreground cancelling speech, then event_gainFocus running.
api.getFocusObject = lambda: popup
speech.cancelSpeech()
app.event_gainFocus(popup, nextHandler)
afterFocus = list(spoken)

# 2. Window switcher (unnamed icon + label) with the same pre-focus cancellation.
spoken.clear()
api.getFocusObject = lambda: desktopFocus
winPopup = makeObj(FakePanel, controlTypes.Role.PANEL, "", states={controlTypes.State.FOCUSED})
winPopup.appModule = app
winIcon = makeObj(FakeObj, controlTypes.Role.BUTTON, "", states={controlTypes.State.SELECTED}, parent=winPopup)
winLabel = makeObj(FakeObj, controlTypes.Role.STATICTEXT, "Terminal — bash", states=(), parent=winPopup)
app.event_stateChange(winIcon, nextHandler)
app.event_nameChange(winLabel, nextHandler)
beforeWinFocus = list(spoken)
api.getFocusObject = lambda: winPopup
speech.cancelSpeech()
app.event_gainFocus(winPopup, nextHandler)
afterWinFocus = list(spoken)

# 3. Fallback scan without linda-keyd (_isSwitcherModifierHeld False):
#    both named app switcher and unnamed window switcher with title label speak,
#    while a panel containing a calendar (even with a selected button) stays silent.
childrenMap = {}
rolesMap = {}
namesMap = {}
statesMap = {}
objectsMap = {}


def makeNode(path, role, name="", states=(), children=()):
	n = Node(":1.10", path, None)
	rolesMap[n] = role
	namesMap[n] = name
	statesMap[n] = frozenset(states)
	childrenMap[n] = list(children)
	return n


class FakeClient:
	def role(self, n):
		return rolesMap[n]

	def name(self, n):
		return namesMap[n]

	def states(self, n):
		return statesMap[n]


fakeClient = FakeClient()
gnome_shell.atspiHandler.client = lambda: fakeClient
gnome_shell.childNodes = lambda n, limit=120: childrenMap.get(n, [])
gnome_shell.atspiHandler.getObject = lambda n: objectsMap.get(n)

# 3a. Window switcher fallback without prior stateChange/nameChange and without Alt state.
spoken.clear()
iconNode = makeNode("/ws/icon", "push button", "", ("selected", "showing"))
titleNode = makeNode("/ws/label", "label", "Terminal — bash", ("showing",))
wsNode = makeNode("/ws", "panel", "", ("focused", "showing"), [iconNode, titleNode])
objectsMap[iconNode] = makeObj(FakeObj, controlTypes.Role.BUTTON, "", states={controlTypes.State.SELECTED}, node=iconNode)
wsPanel = makeObj(FakePanel, controlTypes.Role.PANEL, "", states={controlTypes.State.FOCUSED}, node=wsNode)
app.event_gainFocus(wsPanel, nextHandler)
windowSwitcherFallback = list(spoken)

# 3b. Panel holding a calendar AND a selected day button stays silent even without Alt check.
spoken.clear()
dayNode = makeNode("/cal/day", "push button", "1", ("selected", "showing"))
calNode = makeNode("/cal/widget", "calendar", "", ("showing",), [dayNode])
calPanelNode = makeNode("/cal", "panel", "", ("focused", "showing"), [calNode])
objectsMap[dayNode] = makeObj(FakeObj, controlTypes.Role.BUTTON, "1", states={controlTypes.State.SELECTED}, node=dayNode)
calPanel = makeObj(FakePanel, controlTypes.Role.PANEL, "", states={controlTypes.State.FOCUSED}, node=calPanelNode)
app.event_gainFocus(calPanel, nextHandler)
calendarFallback = list(spoken)

result = {
	"backgroundEvents": sorted(gnome_shell.AppModule.backgroundEvents),
	"beforeFocus": beforeFocus,
	"afterFocus": afterFocus,
	"beforeWinFocus": beforeWinFocus,
	"afterWinFocus": afterWinFocus,
	"windowSwitcherFallback": windowSwitcherFallback,
	"calendarFallback": calendarFallback,
}
""",
	)
	assert value == {
		"backgroundEvents": ["nameChange", "stateChange"],
		"beforeFocus": ["Terminal"],
		"afterFocus": ["Terminal"],
		"beforeWinFocus": ["Terminal — bash"],
		"afterWinFocus": ["Terminal — bash"],
		"windowSwitcherFallback": ["Terminal — bash"],
		"calendarFallback": [],
	}, value


def test_overviewSearchReportsTheSelectedResult(tmp_path: Path):
	"""As the user types in the overview's search entry, the shell selects the first result while the
	entry keeps the keyboard: that result is reported as a focused object, cutting off what was being
	said, and becomes the navigator object. A selected item outside the overview's controls, a result
	selected while focus is not a text field, and the deselection of the previous result stay
	silent."""
	value = _run(
		tmp_path,
		r"""
events = []
speech.cancelSpeech = lambda: events.append("cancel")
speech.speakObject = lambda obj, reason=None, **kw: events.append(("speak", obj.name, reason.name))
ui.message = lambda text, **kw: events.append(("message", text))
navigator = []
api.setNavigatorObject = lambda obj, isFocus=False: navigator.append((obj.name, isFocus)) or True
import braille


class FakeBraille:
	def message(self, text):
		events.append(("braille", text))


braille.handler = FakeBraille()

app = FakeApp()
nextHandler = lambda: None


def chain(top, roles):
	node = top
	for role in roles:
		node = makeObj(FakeObj, role, "", parent=node)
	return node


# The overview's controls hold the search entry's bin and the results view (overviewControls.js).
stage = makeObj(FakeObj, controlTypes.Role.WINDOW, "Main stage")
controls = makeObj(FakePanel, controlTypes.Role.PANEL, "", parent=stage)
entry = chain(controls, [controlTypes.Role.PANEL, controlTypes.Role.PANEL])
text = makeObj(FakeObj, controlTypes.Role.EDITABLETEXT, "", states={controlTypes.State.FOCUSED}, parent=entry)
text.appModule = app
api.getFocusObject = lambda: text
# A grid result lies nine levels below the controls: view, controller, scroll view, content, the
# provider's results, their bin, the grid, then the icon.
grid = chain(controls, [controlTypes.Role.PANEL] * 7)
first = makeObj(FakeObj, controlTypes.Role.BUTTON, "Files", states={controlTypes.State.SELECTED}, parent=grid)
app.event_stateChange(first, nextHandler)
afterFirst = list(events)

# The previous result loses its selection: nothing to say.
events.clear()
first._states.discard(controlTypes.State.SELECTED)
first.invalidateCache()
app.event_stateChange(first, nextHandler)
afterDeselect = list(events)

# A selected item elsewhere in the shell, outside the controls, while typing.
events.clear()
elsewhere = chain(stage, [controlTypes.Role.PANEL] * 3)
day = makeObj(FakeObj, controlTypes.Role.BUTTON, "28", states={controlTypes.State.SELECTED}, parent=elsewhere)
app.event_stateChange(day, nextHandler)
afterElsewhere = list(events)

# The same result selected while a password field has the focus.
events.clear()
text.role = controlTypes.Role.PASSWORDEDIT
second = makeObj(FakeObj, controlTypes.Role.BUTTON, "Settings", states={controlTypes.State.SELECTED}, parent=grid)
app.event_stateChange(second, nextHandler)
afterPassword = list(events)

result = {
	"afterFirst": afterFirst,
	"navigator": navigator,
	"afterDeselect": afterDeselect,
	"afterElsewhere": afterElsewhere,
	"afterPassword": afterPassword,
}
""",
	)
	assert value == {
		"afterFirst": ["cancel", ["speak", "Files", "FOCUS"], ["braille", "Files btn"]],
		"navigator": [["Files", True]],
		"afterDeselect": [],
		"afterElsewhere": [],
		"afterPassword": [],
	}, value


def test_overviewSearchSpeaksItsSettledStatus(tmp_path: Path):
	"""With no result, the overview shows a status label in place of the results, renamed "Searching"
	and then "No results" as each keystroke searches again: the text it settles on is spoken once the
	renaming stops, a result cancels it, and a label renamed beside a text field in a dialog, as the
	run dialog's is, is left to the rest of the module."""
	value = _run(
		tmp_path,
		r"""
import core

events = []
speech.cancelSpeech = lambda: events.append("cancel")
speech.speakObject = lambda obj, reason=None, **kw: events.append(("speak", obj.name))
ui.message = lambda text, **kw: events.append(("message", text))
api.setNavigatorObject = lambda obj, isFocus=False: True
import braille


class FakeBraille:
	def message(self, text):
		pass


braille.handler = FakeBraille()


class Timer:
	def __init__(self, delay, callback, *args):
		self.delay, self.callback, self.args, self.stopped = delay, callback, args, False

	def Stop(self):
		self.stopped = True


timers = []


def callLater(delay, callback, *args, **kwargs):
	timer = Timer(delay, callback, *args)
	timers.append(timer)
	return timer


core.callLater = callLater


def fire():
	for timer in list(timers):
		timers.remove(timer)
		if not timer.stopped:
			timer.callback(*timer.args)


app = FakeApp()
nextHandler = lambda: None


def chain(top, roles):
	node = top
	for role in roles:
		node = makeObj(FakeObj, role, "", parent=node)
	return node


stage = makeObj(FakeObj, controlTypes.Role.WINDOW, "Main stage")
controls = makeObj(FakePanel, controlTypes.Role.PANEL, "", parent=stage)
entry = chain(controls, [controlTypes.Role.PANEL, controlTypes.Role.PANEL])
text = makeObj(FakeObj, controlTypes.Role.EDITABLETEXT, "", states={controlTypes.State.FOCUSED}, parent=entry)
text.appModule = app
api.getFocusObject = lambda: text
# The results view, under the search controller, holds the status box with its label.
statusBox = chain(controls, [controlTypes.Role.PANEL] * 3)
status = makeObj(FakeObj, controlTypes.Role.LABEL, "Searching", parent=statusBox)

# A keystroke: "Searching", then "No results" before the settling time is up.
app.event_nameChange(status, nextHandler)
status._name = "No results"
app.event_nameChange(status, nextHandler)
beforeSettle = list(events)
fire()
afterSettle = list(events)

# Renamed again, then a result is selected before it settles: only the result is spoken.
events.clear()
status._name = "Searching"
app.event_nameChange(status, nextHandler)
grid = chain(controls, [controlTypes.Role.PANEL] * 7)
first = makeObj(FakeObj, controlTypes.Role.BUTTON, "Files", states={controlTypes.State.SELECTED}, parent=grid)
app.event_stateChange(first, nextHandler)
fire()
afterResult = list(events)

# A label inside a result is renamed, as its description is highlighted: not a status.
events.clear()
inResult = makeObj(FakeObj, controlTypes.Role.LABEL, "Folder", parent=first)
app.event_nameChange(inResult, nextHandler)
fire()
afterResultLabel = list(events)

# The run dialog: its text field, its content and the dialog's layout lie in a dialog.
events.clear()
dialog = makeObj(FakeObj, controlTypes.Role.DIALOG, "", parent=stage)
layout = chain(dialog, [controlTypes.Role.PANEL, controlTypes.Role.PANEL])
runText = makeObj(FakeObj, controlTypes.Role.EDITABLETEXT, "", parent=chain(layout, [controlTypes.Role.PANEL]))
runText.appModule = app
api.getFocusObject = lambda: runText
description = makeObj(FakeObj, controlTypes.Role.LABEL, "Press ESC to close", parent=layout)
app.event_nameChange(description, nextHandler)
fire()
afterDialog = list(events)

result = {
	"beforeSettle": beforeSettle,
	"afterSettle": afterSettle,
	"afterResult": afterResult,
	"afterResultLabel": afterResultLabel,
	"afterDialog": afterDialog,
}
""",
	)
	assert value == {
		"beforeSettle": [],
		"afterSettle": ["cancel", ["message", "No results"]],
		"afterResult": ["cancel", ["speak", "Files"]],
		"afterResultLabel": [],
		"afterDialog": [],
	}, value
