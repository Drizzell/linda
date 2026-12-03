"""App module for GNOME Shell, which draws the desktop's own interfaces in a window of its own named
"Main stage": the Alt+Tab switcher, the overview, the run dialog, notifications, and its prompts for a
password, polkit's authentication dialog, the keyring's and the lock screen.

The stage is active whenever the shell has the keyboard and names nothing the user chose, so it is
neither said as it takes the focus nor as an ancestor of what has it. Neither is an unnamed panel the
shell gives the keyboard to, as its switcher's popup takes it.

The switcher never moves the keyboard among its items: the one Tab chose says it is selected, with an
empty name and the window or program it stands for in a label inside it. Speaking that text as each
item is selected gives what NVDA says for the Windows task switcher, and what Orca says for this one.
The window switcher's items are icons with nothing to say; the title of the one selected is put in a
label beneath them, which is spoken as it is renamed.

Only the shell's controls say whether they are sensitive. A panel or label that does not say so is not
unavailable: taken for it, a prompt's panels and the labels in them would be left out of the text NVDA
reads as the prompt opens, and the overview would be said to be unavailable.

A prompt tells how the check of a password went by renaming a label beside its field, "Sorry, that
didn't work. Please try again.", as MATE's unlock prompt does, and that label is spoken as it is renamed.

As the user types in the overview's search entry, the shell selects the first result of the search
while the entry keeps the keyboard, and gives the entry no relation to its results. That result is
reported as NVDA reports a selection the focus controls, as it does for the Windows search's
suggestions, and as Orca does here. When there is no result, the shell shows a status label in their
place, "Searching" and then "No results", renamed as each keystroke starts a search again; it is
spoken once it has stayed the same for a moment, so that a search that settles says how it ended.
"""

import collections
import time

import api
import appModuleHandler
import braille
import braille.regions.properties
import controlTypes
import core
import eventHandler
import speech
import ui
from linuxPlatform import inputHook
from linuxPlatform.atspi import handler as atspiHandler
from linuxPlatform.atspi.client import NodeGone
from NVDAObjects import NVDAObject
from NVDAObjects.AtSpi import DesktopNotification, _descendantText, childNodes

from .mate_screensaver_dialog import LABEL_ROLES, _hasPasswordFieldWithin

#: Roles of the switcher's items as the shell names them.
ITEM_ROLES = frozenset({controlTypes.Role.BUTTON, controlTypes.Role.LISTITEM})
#: Raw AT-SPI roles corresponding to ITEM_ROLES, used when scanning a newly focused switcher popup.
_ITEM_RAW_ROLES = frozenset({"push button", "list item"})
#: Raw AT-SPI roles of interactive/container subtrees whose enclosing unnamed panel is a dialog,
#: overview, calendar or switcher container rather than a single notification/message item.
_CONTAINER_WIDGET_ROLES = frozenset(
	{"calendar", "entry", "password text", "text", "page tab list", "menu", "menu bar"},
)
#: Raw AT-SPI roles whose names carry a focused message panel's readable text.
_MESSAGE_TEXT_ROLES = frozenset({"label", "static"})
#: Maximum descendants visited when inspecting an unnamed panel on focus.
_PANEL_SCAN_LIMIT = 120
#: Maximum depth walked when inspecting an unnamed panel on focus.
_PANEL_SCAN_DEPTH = 7
#: Virtual-key codes for Alt (generic, left, right), held while Alt+Tab's switcher is open.
_ALT_VKS = frozenset({0x12, 0xA4, 0xA5})
#: The roles of the shell's objects that say whether they are sensitive.
CONTROL_ROLES = frozenset(
	{
		controlTypes.Role.BUTTON,
		controlTypes.Role.TOGGLEBUTTON,
		controlTypes.Role.CHECKBOX,
		controlTypes.Role.RADIOBUTTON,
		controlTypes.Role.MENUITEM,
		controlTypes.Role.CHECKMENUITEM,
		controlTypes.Role.RADIOMENUITEM,
		controlTypes.Role.MENU,
		controlTypes.Role.EDITABLETEXT,
		controlTypes.Role.PASSWORDEDIT,
		controlTypes.Role.LINK,
		controlTypes.Role.LISTITEM,
		controlTypes.Role.COMBOBOX,
		controlTypes.Role.SLIDER,
		controlTypes.Role.SPINBUTTON,
		controlTypes.Role.TAB,
	},
)
#: Seconds after an item with nothing to say for itself is selected within which the label the shell
#: renames is the item's name: the window switcher's items are icons, and the title of the one selected
#: is put in a label beneath them as it is selected.
CHOICE_LABEL_SECONDS = 0.5
#: Levels above a switcher's item at which the popup holding it, which has the keyboard, is looked for.
POPUP_LEVELS = 8
#: Levels above a renamed label, and below that ancestor, at which a password field counts as beside it:
#: the field and the label are each in a panel of their own, side by side.
BESIDE_LEVELS = 2
#: Levels above the overview's search text at which the overview's controls hold both it and the
#: search's results: the text, its entry, the entry's bin, the controls.
SEARCH_CONTROLS_LEVELS = 3
#: Levels above a search result at which those controls are looked for: an icon in the grid of
#: applications lies nine below them.
SEARCH_RESULT_LEVELS = 12
#: Levels above a text field within which the stage, or a dialog holding the field, is found: a text
#: field in a dialog, such as the run dialog's, is no search, though labels beside it are renamed.
DIALOG_LEVELS = 16
#: Milliseconds the search's status label must keep its text before it is spoken: each keystroke
#: renames it "Searching" and then, once the search has nothing, "No results".
SEARCH_STATUS_SETTLE_MS = 300


def _isStage(obj: NVDAObject) -> bool:
	return obj.role == controlTypes.Role.WINDOW and getattr(obj, "atspiParentRole", None) == "application"


class ShellObject(NVDAObject):
	def _get_states(self) -> set[controlTypes.State]:
		states = super().states
		if self.role not in CONTROL_ROLES:
			states.discard(controlTypes.State.UNAVAILABLE)
		return states


class Stage(ShellObject):
	isPresentableFocusAncestor = False


class UnnamedPanel(ShellObject):
	isPresentableFocusAncestor = False


class NamedByContent(ShellObject):
	def _get_name(self) -> str:
		return super().name or _descendantText(self.node)


class ShellNotification(ShellObject, DesktopNotification):
	"""A GNOME Shell notification, spoken on alert as a banner and named by its descendant labels
	when focused in the Super+V message list (issue #65)."""

	def _get_name(self) -> str:
		return super().name or self.notificationText


def _isSwitcherModifierHeld() -> bool:
	try:
		return any(inputHook.getKeyState(vk) & 0x8000 for vk in _ALT_VKS)
	except Exception:  # noqa: BLE001
		return False


def _isDescendantWithin(child: NVDAObject, ancestor: NVDAObject, levels: int = POPUP_LEVELS) -> bool:
	current = child
	for _level in range(levels):
		current = current.parent
		if current is None:
			return False
		if current == ancestor:
			return True
	return False


def _inCalendar(item: NVDAObject) -> bool:
	"""Whether item lies inside a calendar widget (such as the lock screen or date menu calendar)."""
	ancestor = item
	for _level in range(POPUP_LEVELS):
		ancestor = ancestor.parent
		if ancestor is None:
			return False
		if ancestor.role == controlTypes.Role.CALENDAR or getattr(ancestor, "atspiRole", None) == "calendar":
			return True
	return False


def _selectedItemWithin(panel: NVDAObject) -> NVDAObject | None:
	"""The first showing selected switcher item inside panel, skipping non-switcher container widgets."""
	node = getattr(panel, "node", None)
	if node is None:
		return None
	c = atspiHandler.client()
	queue = collections.deque([(node, 0)])
	visited = 0
	selectedNode = None
	try:
		while queue and visited < _PANEL_SCAN_LIMIT:
			current, depth = queue.popleft()
			visited += 1
			if current != node:
				rawRole = c.role(current)
				if rawRole in _CONTAINER_WIDGET_ROLES:
					return None
				if rawRole in _ITEM_RAW_ROLES:
					if selectedNode is None:
						states = c.states(current)
						if "selected" in states and "showing" in states:
							selectedNode = current
					# Switcher items never contain other switcher items; keep scan budget for siblings.
					continue
			if depth < _PANEL_SCAN_DEPTH:
				for child in childNodes(current, limit=_PANEL_SCAN_LIMIT):
					queue.append((child, depth + 1))
	except NodeGone:
		pass
	if selectedNode is None:
		return None
	return atspiHandler.getObject(selectedNode)


def _switcherLabelWithin(panel: NVDAObject) -> str:
	"""Title label inside a window-switcher popup outside its item buttons."""
	node = getattr(panel, "node", None)
	if node is None:
		return ""
	c = atspiHandler.client()
	queue = collections.deque([(node, 0)])
	visited = 0
	try:
		while queue and visited < _PANEL_SCAN_LIMIT:
			current, depth = queue.popleft()
			visited += 1
			if current != node:
				rawRole = c.role(current)
				if rawRole in _CONTAINER_WIDGET_ROLES or rawRole in _ITEM_RAW_ROLES:
					continue
				if rawRole in _MESSAGE_TEXT_ROLES and "showing" in c.states(current):
					name = c.name(current).strip()
					if name:
						return name
			if depth < _PANEL_SCAN_DEPTH:
				for child in childNodes(current, limit=_PANEL_SCAN_LIMIT):
					queue.append((child, depth + 1))
	except NodeGone:
		pass
	return ""


def _panelMessageText(panel: NVDAObject) -> str:
	"""Readable text of a focused unnamed panel such as a notification/message item in Super+V.

	Returns an empty string for container panels that hold a calendar, text entry, tab list, menu, or
	selected switcher item so the overview, run dialog, password prompts, date-menu wrapper and
	switcher popup stay silent (issue #65).
	"""
	node = getattr(panel, "node", None)
	if node is None:
		return ""
	c = atspiHandler.client()
	texts: list[str] = []
	seen: set[str] = set()
	stack = [(node, 0)]
	visited = 0
	try:
		while stack and visited < _PANEL_SCAN_LIMIT:
			current, depth = stack.pop()
			visited += 1
			if current != node:
				rawRole = c.role(current)
				if rawRole in _CONTAINER_WIDGET_ROLES:
					return ""
				if rawRole in _ITEM_RAW_ROLES and "selected" in c.states(current):
					return ""
				if rawRole in _MESSAGE_TEXT_ROLES:
					name = c.name(current).strip()
					if name and name not in seen:
						seen.add(name)
						texts.append(name)
			if depth < _PANEL_SCAN_DEPTH:
				for child in reversed(childNodes(current, limit=_PANEL_SCAN_LIMIT)):
					stack.append((child, depth + 1))
	except NodeGone:
		return ""
	return " ".join(texts)


def _inFocusedPopup(item: NVDAObject) -> bool:
	"""Whether item lies in a popup that has the keyboard, as the switcher's items lie in the switcher,
	which takes it as it shows. The calendar's day buttons, which the shell selects as it builds its
	calendar for the lock screen, do not."""
	ancestor = item
	for _level in range(POPUP_LEVELS):
		ancestor = ancestor.parent
		if ancestor is None:
			return False
		if controlTypes.State.FOCUSED in ancestor.states:
			return True
	return False


def _besidePasswordField(label: NVDAObject) -> bool:
	ancestor = label
	for _level in range(BESIDE_LEVELS):
		ancestor = ancestor.parent
		if ancestor is None:
			return False
		if _hasPasswordFieldWithin(ancestor, BESIDE_LEVELS):
			return True
	return False


def _searchControlsOf(focus: NVDAObject) -> NVDAObject | None:
	"""The controls that hold the text field focus and the results of what is typed into it, as the
	overview's controls hold its search entry and its results, or None if focus is no text field."""
	if focus.role != controlTypes.Role.EDITABLETEXT or _inDialog(focus):
		return None
	controls = focus
	for _level in range(SEARCH_CONTROLS_LEVELS):
		controls = controls.parent
		if controls is None:
			return None
	return controls


def _inDialog(obj: NVDAObject) -> bool:
	"""Whether obj lies in a dialog, or so deep that the stage above it was not found."""
	ancestor = obj
	for _level in range(DIALOG_LEVELS):
		ancestor = ancestor.parent
		if ancestor is None or _isStage(ancestor):
			return False
		if ancestor.role == controlTypes.Role.DIALOG:
			return True
	return True


def _isSearchResultOf(item: NVDAObject, focus: NVDAObject) -> bool:
	"""Whether item is a result of the search being typed into focus."""
	controls = _searchControlsOf(focus)
	return controls is not None and _isDescendantWithin(item, controls, SEARCH_RESULT_LEVELS)


def _isSearchStatusOf(label: NVDAObject, focus: NVDAObject) -> bool:
	"""Whether label is the status the search being typed into focus shows in place of its results: a
	label in the same controls that lies in no result, as each result's own labels do."""
	controls = _searchControlsOf(focus)
	if controls is None:
		return False
	ancestor = label
	for _level in range(SEARCH_RESULT_LEVELS):
		ancestor = ancestor.parent
		if ancestor is None or ancestor.role in ITEM_ROLES:
			return False
		if ancestor == controls:
			return True
	return False


def _reportSearchResult(result: NVDAObject) -> None:
	"""Report result as NVDAObject.event_selection reports a selection the focus controls."""
	speech.cancelSpeech()
	if api.setNavigatorObject(result, isFocus=True):
		result.reportFocus()
		braille.handler.message(
			braille.regions.properties.getPropertiesBraille(
				name=result.name,
				role=result.role,
				positionInfo=result.positionInfo,
			),
		)


def _focusIsInApp(appModule: appModuleHandler.AppModule) -> bool:
	focus = api.getFocusObject()
	if focus is None:
		return False
	try:
		return focus.appModule is appModule
	except Exception:  # noqa: BLE001
		return False


class AppModule(appModuleHandler.AppModule):
	#: Switcher selection and title label updates can arrive before Main stage activates or takes focus,
	#: for example after all windows have been hidden (issue #104).
	backgroundEvents = frozenset({"stateChange", "nameChange"})

	def chooseNVDAObjectOverlayClasses(self, obj, clsList):
		role = obj.role
		if _isStage(obj):
			clsList.insert(0, Stage)
		elif role == controlTypes.Role.PANEL and not obj.atspiName:
			clsList.insert(0, UnnamedPanel)
		elif role in ITEM_ROLES and not obj.atspiName:
			clsList.insert(0, NamedByContent)
		elif role == controlTypes.Role.ALERT:
			# The shell's notification is an unnamed object inside the stage, whose text is in its labels.
			clsList.insert(0, ShellNotification)
		else:
			clsList.insert(0, ShellObject)

	#: When an item with nothing to say for itself was last selected, whose name the label renamed next
	#: gives.
	_unnamedChoiceAt = 0.0
	#: An item selected just before its switcher popup gained focus (GNOME 51 Alt+Tab ordering, issue #64).
	_pendingChoice: tuple[float, NVDAObject] | None = None
	#: A label renamed right after an unnamed item was selected before popup focus arrived.
	_pendingLabel: tuple[float, str, NVDAObject] | None = None
	#: The timer that speaks the search's status label once its text has settled.
	_searchStatusTimer = None

	def _cancelSearchStatus(self) -> None:
		if self._searchStatusTimer is not None:
			self._searchStatusTimer.Stop()
			self._searchStatusTimer = None

	def _settleSearchStatus(self, label: NVDAObject) -> None:
		self._cancelSearchStatus()
		self._searchStatusTimer = core.callLater(SEARCH_STATUS_SETTLE_MS, self._speakSearchStatus, label)

	def _speakSearchStatus(self, label: NVDAObject) -> None:
		self._searchStatusTimer = None
		if not _focusIsInApp(self) or not _isSearchStatusOf(label, api.getFocusObject()):
			return
		label.invalidateCache()
		text = label.name
		if text and text.strip():
			speech.cancelSpeech()
			ui.message(text)

	def _announceChoice(
		self,
		choice: NVDAObject,
		popup: NVDAObject | None = None,
		*,
		keepPendingLabel: bool = False,
	) -> bool:
		name = choice.name
		if name:
			if not keepPendingLabel:
				self._pendingLabel = None
			_sayChoice(name)
			return True
		if self._pendingLabel is not None:
			at, text, labelObj = self._pendingLabel
			if not keepPendingLabel:
				self._pendingLabel = None
			if time.monotonic() - at < CHOICE_LABEL_SECONDS and (
				popup is None or _isDescendantWithin(labelObj, popup)
			):
				_sayChoice(text)
				return True
		if popup is not None:
			label = _switcherLabelWithin(popup)
			if label:
				_sayChoice(label)
				return True
		self._unnamedChoiceAt = time.monotonic()
		return False

	def _takePendingChoice(self, popup: NVDAObject) -> NVDAObject | None:
		pending = self._pendingChoice
		if pending is None:
			return None
		at, choice = pending
		if time.monotonic() - at >= CHOICE_LABEL_SECONDS:
			self._pendingChoice = None
			return None
		if controlTypes.State.SELECTED in choice.states and _isDescendantWithin(choice, popup):
			self._pendingChoice = None
			return choice
		return None

	def event_gainFocus(self, obj, nextHandler):
		if isinstance(obj, Stage):
			if _isSwitcherModifierHeld():
				choice = self._takePendingChoice(obj)
				if choice is not None:
					self._announceChoice(choice, popup=obj)
			return
		if isinstance(obj, UnnamedPanel):
			choice = self._takePendingChoice(obj)
			if choice is None and not eventHandler.isPendingEvents("stateChange"):
				choice = _selectedItemWithin(obj)
			if choice is not None:
				self._announceChoice(choice, popup=obj)
				return
			if _isSwitcherModifierHeld():
				return
			text = _panelMessageText(obj)
			if text:
				ui.message(text)
			return
		nextHandler()

	def event_stateChange(self, obj, nextHandler):
		if (
			obj.role in ITEM_ROLES
			and controlTypes.State.SELECTED in obj.states
			and obj is not api.getFocusObject()
			and not _inCalendar(obj)
		):
			if _focusIsInApp(self) and _isSearchResultOf(obj, api.getFocusObject()):
				self._cancelSearchStatus()
				_reportSearchResult(obj)
				return
			if _inFocusedPopup(obj):
				if _focusIsInApp(self):
					self._pendingChoice = None
					if self._announceChoice(obj):
						return
				else:
					# The switcher popup already carries FOCUSED in AT-SPI, but NVDA's focus/foreground
					# has not switched to GNOME Shell yet. Speak now in case gainFocus never follows,
					# while keeping _pendingChoice so gainFocus re-announces after event_foreground
					# cancels speech (issue #104).
					self._pendingChoice = (time.monotonic(), obj)
					if self._announceChoice(obj, keepPendingLabel=True):
						return
			else:
				self._pendingChoice = (time.monotonic(), obj)
		nextHandler()

	def event_nameChange(self, obj, nextHandler):
		if obj.role in LABEL_ROLES and _focusIsInApp(self) and _isSearchStatusOf(obj, api.getFocusObject()):
			self._settleSearchStatus(obj)
			return
		if obj.role in LABEL_ROLES and obj.name and obj.name.strip():
			now = time.monotonic()
			if self._pendingChoice is not None and now - self._pendingChoice[0] < CHOICE_LABEL_SECONDS:
				self._pendingLabel = (now, obj.name, obj)
			if now - self._unnamedChoiceAt < CHOICE_LABEL_SECONDS:
				self._unnamedChoiceAt = 0.0
				_sayChoice(obj.name)
				return
			if _besidePasswordField(obj):
				ui.message(obj.name)
				return
		nextHandler()


def _sayChoice(name: str) -> None:
	# A newer choice makes the one still being spoken worthless.
	speech.cancelSpeech()
	ui.message(name)
