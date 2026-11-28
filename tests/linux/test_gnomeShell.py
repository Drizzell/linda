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
