"""NVDA's own GUI, written against wxMSW, made to behave on wxGTK.

install() replaces what NVDA's dialogs do for MSAA. On Windows NVDA patches what its wx controls
tell MSAA: a wx.Accessible for its check lists and settings panels, and WinEvents it sends itself
when a check box or slider changes. wxGTK has no wx.Accessible, whose constructor raises
NotImplementedError there, and no WinEvents, so the settings dialog could not open and a check list
could not be toggled. GTK's own accessibility already covers what those repairs add on Windows: a
check list is a table whose cells carry their checked state, and GTK reports the state and value
changes it makes itself.

It names controls by their labels. Windows names a control after the static text before it; wxGTK
guesses the same by making a label the mnemonic widget of the next control made after it, which
picks the wrong control when that one is a slider, whose widget is a box around the scale, and
which lands on the box around a list or a multi-line field rather than the list or field itself.
Each label NVDA pairs with a control is made that control's label, and a label wx paired with a box
is moved to the control inside it. Mnemonics follow, so Alt with a label's letter reaches the
control as it does on Windows.

It gives a dialog the focus NVDA gave it while building it. NVDA puts the focus on a control before
the dialog is shown, which wxMSW keeps and GTK does not: GTK focuses the default button as it shows
the dialog. The focus is given again once the dialog is first active.

Enter in a dialog presses its default button from a choice, a check box, a radio button or a
slider, as Windows' dialog manager does; GTK opens the choice's list or toggles the box instead.

selectFirstMenuItemWhenShown makes a popup menu open on its first item. wx pops a menu up as GTK
does for the pointer, with nothing selected, so that the focus lands on the menu's unnamed window
and the first arrow key is spent selecting an item. A menu opened from the keyboard should open on
its first item, as Windows opens NVDA's menu and as GTK opens a context menu from the Menu key.
Escape in a submenu closes that submenu only, as on Windows; GTK closes every menu.

Each of NVDA's dialogs is made the active window as it is shown, as NVDA brings its dialogs to the
foreground on Windows. marco gives a new window the keyboard only when its user time is later than
that of the window that has it, and GTK stamps a window with the time of the last key NVDA's own
windows received. Once one of NVDA's dialogs had taken keys, every later one was stamped with that
time, older than the keys typed in the browser since, and was left behind it.

wxGTK draws its tree control itself and gives GTK only an empty panel, so the Input Gestures dialog
was silent: a tree's moves, expansions and collapses are passed from wx to NVDA's focus, which the
NVDA app module makes the tree's selected item. A popup menu NVDA opens from its dialogs opens on
its first item too, and the menu of a captured gesture's forms waits for the NVDA keys to be let go.

wx's own log goes to NVDA's log, where wxMSW's goes to the debugger rather than to the user;
wxGTK would print it on standard error.

On a Wayland display a program gets the keyboard only for a window as it maps, and only for input it
received itself, which a screen reader that takes its keys elsewhere never has. So there NVDA's menu
opens as a window of its own (menuWindow), a window of NVDA's that is shown and not active is brought
forward by being unmapped and mapped again, and a window that does not get the keyboard within a second
of mapping says how to reach it. Which of these runs follows the kind of display GDK opened, not the
session's kind; on an X display everything here does what it did before.
"""

import atexit
import ctypes
import gc
import importlib.util
import time
import weakref
from collections.abc import Callable

import controlTypes
import wx
import wx.adv
from gui import guiHelper, nvdaControls, settingsDialogs
from logHandler import log

#: Milliseconds between looks for a menu being shown, and how many looks it gets to appear.
_MENU_INTERVAL = 20
_MENU_ATTEMPTS = 25
#: Milliseconds between looks for the NVDA keys being released, and how many looks to take.
_RELEASE_INTERVAL = 20
_RELEASE_ATTEMPTS = 150
#: Seconds from a dialog becoming active to the focus NVDA chose for it, at most.
_FIRST_FOCUS_TIMEOUT = 1.0
#: Milliseconds a window of NVDA's has, on a Wayland display, to get the keyboard after it maps before
#: NVDA says how to reach it; also how long after a map the window is left to the activation that map
#: will bring rather than mapped again.
_ACTIVATION_WAIT = 1000

#: The kinds of display GDK may open, by the name of the display's GType.
_DISPLAY_KINDS = {"GdkX11Display": "x11", "GdkWaylandDisplay": "wayland"}

#: Accessible roles of the boxes wx puts around a control's GTK widget, which a label should skip.
_WRAPPER_ROLES = frozenset({"filler", "scroll pane", "panel"})
#: Accessible roles inside such a box that are not the control.
_NOT_THE_CONTROL_ROLES = frozenset({"scroll bar", "label", "separator"})

#: Controls from which Enter presses the dialog's default button, as on Windows.
_ENTER_PRESSES_DEFAULT = (wx.Choice, wx.CheckBox, wx.RadioButton, wx.Slider)


class _GList(ctypes.Structure):
	pass


_GList._fields_ = [
	("data", ctypes.c_void_p),
	("next", ctypes.POINTER(_GList)),
	("prev", ctypes.POINTER(_GList)),
]


class _Gtk:
	"""The few GTK and ATK calls wx gives no way to make, on the libraries wx has already loaded."""

	def __init__(self) -> None:
		gtk = ctypes.CDLL("libgtk-3.so.0")
		atk = ctypes.CDLL("libatk-1.0.so.0")
		gobject = ctypes.CDLL("libgobject-2.0.so.0")
		glib = ctypes.CDLL("libglib-2.0.so.0")
		pointer = ctypes.c_void_p
		self._functions = {}
		for library, name, result, arguments in (
			(gtk, "gtk_label_get_mnemonic_widget", pointer, (pointer,)),
			(gtk, "gtk_label_set_mnemonic_widget", None, (pointer, pointer)),
			(gtk, "gtk_label_get_type", ctypes.c_size_t, ()),
			(gtk, "gtk_container_get_type", ctypes.c_size_t, ()),
			(gtk, "gtk_container_get_children", ctypes.POINTER(_GList), (pointer,)),
			(gtk, "gtk_widget_get_accessible", pointer, (pointer,)),
			(atk, "atk_object_get_role", ctypes.c_int, (pointer,)),
			(atk, "atk_role_get_name", ctypes.c_char_p, (ctypes.c_int,)),
			(gtk, "gtk_window_get_focus", pointer, (pointer,)),
			(gtk, "gtk_widget_is_ancestor", ctypes.c_int, (pointer, pointer)),
			(atk, "atk_object_set_name", None, (pointer, ctypes.c_char_p)),
			(atk, "atk_object_add_relationship", ctypes.c_int, (pointer, ctypes.c_int, pointer)),
			(atk, "atk_relation_type_for_name", ctypes.c_int, (ctypes.c_char_p,)),
			(gobject, "g_type_check_instance_is_a", ctypes.c_int, (pointer, ctypes.c_size_t)),
			(glib, "g_list_free", None, (ctypes.POINTER(_GList),)),
			(gtk, "gtk_widget_hide", None, (pointer,)),
			(gtk, "gtk_widget_show", None, (pointer,)),
		):
			function = getattr(library, name)
			function.restype = result
			function.argtypes = arguments
			self._functions[name] = function
		self._labelType = self._functions["gtk_label_get_type"]()
		self._containerType = self._functions["gtk_container_get_type"]()
		self._labelledBy = self._functions["atk_relation_type_for_name"](b"labelled-by")
		self._labelFor = self._functions["atk_relation_type_for_name"](b"label-for")

	def isLabel(self, widget: int) -> bool:
		return bool(self._functions["g_type_check_instance_is_a"](widget, self._labelType))

	def role(self, widget: int) -> str:
		accessible = self._functions["gtk_widget_get_accessible"](widget)
		if not accessible:
			return ""
		role = self._functions["atk_object_get_role"](accessible)
		return (self._functions["atk_role_get_name"](role) or b"").decode()

	def children(self, widget: int) -> list[int]:
		if not self._functions["g_type_check_instance_is_a"](widget, self._containerType):
			return []
		head = self._functions["gtk_container_get_children"](widget)
		children = []
		node = head
		while node:
			children.append(node.contents.data)
			node = node.contents.next
		if head:
			self._functions["g_list_free"](head)
		return children

	def control(self, widget: int) -> int:
		"""The widget whose accessible is the control, inside the boxes wx may have put it in."""
		for _depth in range(4):
			if self.role(widget) not in _WRAPPER_ROLES:
				break
			inner = [
				child for child in self.children(widget) if self.role(child) not in _NOT_THE_CONTROL_ROLES
			]
			if not inner:
				break
			widget = inner[0]
		return widget

	def mnemonicWidget(self, label: int) -> int | None:
		return self._functions["gtk_label_get_mnemonic_widget"](label)

	def focus(self, window: int) -> int | None:
		"""The widget that has the focus in a top-level GTK window."""
		return self._functions["gtk_window_get_focus"](window)

	def contains(self, widget: int, descendant: int) -> bool:
		return descendant == widget or bool(self._functions["gtk_widget_is_ancestor"](descendant, widget))

	def setMnemonicWidget(self, label: int, widget: int) -> None:
		self._functions["gtk_label_set_mnemonic_widget"](label, widget)

	def setLabel(self, label: int, widget: int) -> None:
		"""Give widget's accessible label as its label, which GTK keeps, before any it would work out
		from the mnemonic labels wx sets and sets again."""
		labelAccessible = self._functions["gtk_widget_get_accessible"](label)
		accessible = self._functions["gtk_widget_get_accessible"](widget)
		if labelAccessible and accessible:
			self._functions["atk_object_add_relationship"](accessible, self._labelledBy, labelAccessible)
			self._functions["atk_object_add_relationship"](labelAccessible, self._labelFor, accessible)

	def setAccessibleName(self, widget: int, name: str) -> None:
		accessible = self._functions["gtk_widget_get_accessible"](widget)
		if accessible:
			self._functions["atk_object_set_name"](accessible, name.encode())

	def mapAgain(self, window: int) -> None:
		"""Unmap a shown top-level GTK window and map it again, which wx does not hear of: wx's own Hide
		would end a modal dialog's loop, and its Show would initialise the dialog again."""
		self._functions["gtk_widget_hide"](window)
		self._functions["gtk_widget_show"](window)


_gtk: _Gtk | None = None
_displayKind: str | None = None


def displayKind() -> str:
	"""x11, wayland or other, from the GType of the display GDK opened; none until wx has opened one.

	This, and not the session's kind, decides how NVDA's own windows are shown: GDK may open Wayland in a
	session classified as X, or X through Xwayland in a Wayland session when GDK_BACKEND says so.
	"""
	global _displayKind
	if _displayKind is not None:
		return _displayKind
	if wx.GetApp() is None:
		return "none"
	_gtkModule()
	from gi.repository import Gdk

	display = Gdk.Display.get_default()
	if display is None:
		return "none"
	_displayKind = _DISPLAY_KINDS.get(display.__gtype__.name, "other")
	return _displayKind


def isWaylandDisplay() -> bool:
	return displayKind() == "wayland"


def _gtkCalls() -> _Gtk:
	global _gtk
	if _gtk is None:
		_gtk = _Gtk()
	return _gtk


class _NoAccessible:
	"""Takes the place of a wx.Accessible subclass, which wxGTK cannot construct."""

	def __init__(self, window: wx.Window | None = None) -> None:
		self.Window = window


def _setNoAccessible(window: wx.Window, accessible: object) -> None:
	pass


def _announceCheckedItem() -> None:
	"""Have the focus, a check list's item, say its new state, as NVDA's own WinEvent makes it say on
	Windows. wx toggles the item in its own model, of which GTK tells no one."""
	import api
	import eventHandler

	eventHandler.queueEvent("stateChange", api.getFocusObject())


def _notifyCheckListBox(self, evt: wx.CommandEvent) -> None:
	evt.Skip()
	wx.CallAfter(_announceCheckedItem)


def _notifyCheckListCtrl(self, index: int) -> None:
	wx.CallAfter(_announceCheckedItem)


def _setSliderValue(self, i: int) -> None:
	wx.Slider.SetValue(self, i)
	evt = wx.CommandEvent(wx.wxEVT_COMMAND_SLIDER_UPDATED, self.GetId())
	evt.SetInt(i)
	self.ProcessEvent(evt)


def _isGone(window: wx.Window) -> bool:
	return not window or window.IsBeingDeleted()


def _widget(window: wx.Window) -> int:
	"""The address of a window's GTK widget; GetHandle gives its X window."""
	return int(window.GetGtkWidget())


def _labelControl(label: wx.StaticText, control: wx.Window) -> None:
	# Kept, because wx pairs labels again whenever a control is moved in the tab order, as the driver
	# settings are, and the mnemonic has to be set again after it.
	label._lindaControl = weakref.ref(control)
	try:
		gtk = _gtkCalls()
		if gtk.isLabel(_widget(label)):
			inner = gtk.control(_widget(control))
			gtk.setLabel(_widget(label), inner)
			gtk.setMnemonicWidget(_widget(label), inner)
	except (OSError, AttributeError):
		log.debugWarning("Could not label a control through GTK", exc_info=True)


def _repairLabels(window: wx.Window) -> None:
	"""Set the mnemonic of each label NVDA paired with a control to that control again, label the
	control inside each box wx paired a label with, and name a read-only field that stands alone in a
	group box after the box, as Windows names it."""
	try:
		gtk = _gtkCalls()
		pending = list(window.GetChildren())
		while pending:
			child = pending.pop()
			pending.extend(child.GetChildren())
			if isinstance(child, wx.StaticText):
				label = _widget(child)
				if not gtk.isLabel(label):
					continue
				control = getattr(child, "_lindaControl", lambda: None)()
				if control is not None and not _isGone(control):
					gtk.setMnemonicWidget(label, gtk.control(_widget(control)))
					continue
				paired = gtk.mnemonicWidget(label)
				if paired:
					inner = gtk.control(paired)
					if inner != paired:
						# The box keeps the label wx gave it, so that a dialog's text still leaves the
						# label out as the label of the object after it.
						gtk.setLabel(label, inner)
			elif (
				isinstance(child, wx.TextCtrl)
				and child.HasFlag(wx.TE_READONLY)
				and isinstance(child.GetParent(), wx.StaticBox)
			):
				gtk.setAccessibleName(gtk.control(_widget(child)), child.GetParent().GetLabelText())
	except (OSError, AttributeError):
		log.debugWarning("Could not repair labels through GTK", exc_info=True)


def _associateElements(firstElement, secondElement) -> wx.BoxSizer:
	sizer = _upstreamAssociateElements(firstElement, secondElement)
	if isinstance(firstElement, wx.StaticText) and isinstance(secondElement, wx.Window):
		_labelControl(firstElement, secondElement)
	return sizer


def _buildSettingsPanel(self) -> None:
	_upstreamBuildSettingsPanel(self)
	_repairLabels(self)


def _repairingLabels(method):
	"""method, followed by _repairLabels on the panel it was called on."""

	def repairing(self, *args, **kwargs):
		if _isGone(self) or not getattr(self, "settingsSizer", True):
			return None
		result = method(self, *args, **kwargs)
		_repairLabels(self)
		# wx pairs the labels of a panel again as GTK first shows it, which happens after this returns.
		wx.CallAfter(lambda: None if _isGone(self) else _repairLabels(self))
		return result

	return repairing


#: The label of the default button of the dialog whose first focus is still to come, and the time
#: by which it is no longer awaited.
_awaitedFirstFocus: tuple[str, float] | None = None


def _awaitFirstFocus(dialog: wx.TopLevelWindow) -> None:
	global _awaitedFirstFocus
	if not isinstance(dialog, wx.Dialog):
		return
	button = dialog.GetDefaultItem() or dialog.FindWindow(dialog.GetAffirmativeId())
	if isinstance(button, wx.Button):
		_awaitedFirstFocus = (button.GetLabelText(), time.monotonic() + _FIRST_FOCUS_TIMEOUT)


def isPassingFocus(obj) -> bool:
	"""Whether obj is the default button of a dialog of NVDA's that GTK focused as it showed it, before
	the control NVDA chose takes the focus, so that the focus there should not be reported.

	Any other focused object ends the wait, as does the time it may take.
	"""
	global _awaitedFirstFocus
	if _awaitedFirstFocus is None:
		return False
	label, deadline = _awaitedFirstFocus
	if time.monotonic() >= deadline:
		_awaitedFirstFocus = None
		return False
	if obj.role == controlTypes.Role.BUTTON and obj.name == label:
		return True
	if controlTypes.State.FOCUSED in obj.states:
		_awaitedFirstFocus = None
	return False


def _focusAndItsParent() -> tuple[wx.Window | None, wx.Window | None]:
	# The active window first; a dialog just shown may not be active yet as NVDA reads it.
	topLevels = sorted(
		(window for window in wx.GetTopLevelWindows() if window.IsShown()),
		key=lambda window: not window.IsActive(),
	)
	focus = _focusedWindow(topLevels)
	return focus, focus.GetParent() if focus else None


def focusedListCtrl() -> wx.ListCtrl | None:
	"""The wx list control that has the focus, if one has it."""
	for window in _focusAndItsParent():
		if isinstance(window, wx.ListCtrl):
			return window
	return None


def focusedListRow(listCtrl: wx.ListCtrl) -> int:
	"""The index of listCtrl's focused item, or of its first selected one; -1 when it has neither."""
	index = listCtrl.GetFocusedItem()
	return index if index >= 0 else listCtrl.GetFirstSelected()


def focusedListItemText() -> str:
	"""The text of the focused item of the wx list control that has the focus, if one has it."""
	listCtrl = focusedListCtrl()
	if listCtrl is None:
		return ""
	index = focusedListRow(listCtrl)
	return listCtrl.GetItemText(index) if index >= 0 else ""


def revealFocusedListItem() -> bool:
	"""Scroll the wx list control that has the focus to its focused item when that is out of view, and
	say whether it was.

	wxGTK gives GTK an object for each row in view and for no other, so an item out of view cannot
	have the focus there. The settings dialog's categories, which hold more rows than they show, open
	scrolled a row past the first category, which they have selected.
	"""
	listCtrl = focusedListCtrl()
	if listCtrl is None:
		return False
	index = focusedListRow(listCtrl)
	top = listCtrl.GetTopItem()
	if index < 0 or top <= index < top + max(listCtrl.GetCountPerPage(), 1):
		return False
	listCtrl.EnsureVisible(index)
	return True


def focusedTree() -> wx.TreeCtrl | None:
	"""The wx tree control that has the focus, if one has it."""
	focus, _parent = _focusAndItsParent()
	return focus if isinstance(focus, wx.TreeCtrl) else None


def _onTreeEvent(evt: wx.TreeEvent) -> None:
	evt.Skip()
	tree = evt.GetEventObject()
	if not isinstance(tree, wx.TreeCtrl):
		return
	isStateChange = evt.GetEventType() in (wx.wxEVT_TREE_ITEM_EXPANDED, wx.wxEVT_TREE_ITEM_COLLAPSED)
	# After the tree has finished with the event, so that the item it reports is the new one.
	wx.CallAfter(_presentTreeChange, weakref.ref(tree), isStateChange)


def hasSelection(tree: wx.TreeCtrl) -> bool:
	"""Whether an item of tree is selected; wx's generic tree may report its hidden root instead of none."""
	selection = tree.GetSelection()
	return selection.IsOk() and not (tree.HasFlag(wx.TR_HIDE_ROOT) and selection == tree.GetRootItem())


def _selectedGesturesData(self):
	"""_GesturesTree.getSelectedItemData, which on GTK must not be asked about no selection.

	wxMSW raises AssertionError for the index of the item no selection gives, which upstream catches;
	wx's generic tree gives the empty index of its hidden root, on which upstream asserts, so that the key
	handler that asked raised and every key in the tree was lost until something was selected.
	"""
	if not hasSelection(self):
		return None
	return _upstreamSelectedGesturesData(self)


def _postInitInputGestures(self) -> None:
	_upstreamPostInitInputGestures(self)
	# A Windows tree view puts its focus on the first item when it has none selected; wx's generic tree
	# leaves it nowhere, which a screen reader cannot present.
	tree = self.tree
	if not hasSelection(tree):
		first, _cookie = tree.GetFirstChild(tree.GetRootItem())
		if first.IsOk():
			tree.SelectItem(first)


def _doRefreshAndPresent(self, *args, **kwargs) -> None:
	_upstreamDoRefresh(self, *args, **kwargs)
	# A gesture removed or added changes the tree under its selection, which wx does not report.
	wx.CallAfter(_presentTreeChange, weakref.ref(self), False)


def _addCapturedOnceKeysReleased(self, *args) -> None:
	# The gesture captured may have been an NVDA key chord, and the menu of its forms cannot open while
	# that key is held.
	whenNvdaKeysReleased(lambda: None if _isGone(self) else _upstreamAddCaptured(self, *args))


def _popupMenuOnFirstItem(self, menu, *args, **kwargs):
	# A dialog's own menu is a popup on every display, opened from a key the dialog received.
	wx.CallAfter(_selectFirstMenuItem, _MENU_ATTEMPTS)
	return _upstreamPopupMenu(self, menu, *args, **kwargs)


def _popUpTrayMenu(self, menu: wx.Menu) -> bool:
	"""wx.adv.TaskBarIcon.PopupMenu, which on a Wayland display shows the menu as a window of its own.

	The tray icon's popup hangs off a window that is never mapped, and an xdg_popup needs a mapped
	parent and the serial of input NVDA's windows received, so it could not open there.
	"""
	if not isWaylandDisplay():
		return _upstreamTrayPopupMenu(self, menu)
	from . import menuWindow

	return menuWindow.popUp(self, menu)


def _setTrayIcon(self, icon, tooltip: str = "") -> bool:
	"""wx.adv.TaskBarIcon.SetIcon, which on a Wayland display sets nothing.

	GTK's status icon lives in X's system tray alone. On a Wayland display it has no widget, and GTK
	complains on standard error at every start about being asked for that widget's scale.
	"""
	if isWaylandDisplay():
		return False
	return _upstreamTraySetIcon(self, icon, tooltip)


#: When each of NVDA's top-level GTK windows last mapped, by its address, while it has not been active
#: since and its activation is still waited for.
_awaitingActivation: dict[int, float] = {}


def _needsPresentingAgain(window: wx.Window) -> bool:
	return (
		isinstance(window, wx.TopLevelWindow)
		and not _isGone(window)
		and window.IsShown()
		and not window.IsActive()
	)


def presentAgain(window: wx.TopLevelWindow) -> None:
	"""Bring a shown window of NVDA's forward on a Wayland display, by mapping it again.

	A compositor activates an already mapped window only for a request made with input the program
	received itself; Mutter, KWin and sway give a window the keyboard as it maps. A window that has just
	mapped and not yet been active is left to the activation that map brings.
	"""
	widget = _widget(window)
	if widget in _awaitingActivation:
		return
	try:
		_gtkCalls().mapAgain(widget)
	except (OSError, AttributeError):
		log.debugWarning("Could not map a window again through GTK", exc_info=True)


def _raiseOrPresentAgain(self) -> None:
	if _isGone(self):
		return
	if isWaylandDisplay() and _needsPresentingAgain(self):
		presentAgain(self)
		return
	_upstreamRaise(self)


def _presentTreeChange(treeRef: weakref.ref, isStateChange: bool) -> None:
	"""Have NVDA's focus, when it is an item of the tree, present the tree's change.

	wxGTK draws its generic tree control itself and tells GTK nothing about its items, so NVDA hears of
	a move, an expansion or a collapse only from wx.
	"""
	import api

	tree = treeRef()
	if tree is None or _isGone(tree) or focusedTree() is not tree:
		return
	present = getattr(api.getFocusObject(), "presentWxTreeChange", None)
	if present is not None:
		present(tree, isStateChange)


def focusIsCheckList() -> bool:
	"""Whether one of NVDA's check lists has the focus."""
	return any(
		isinstance(window, (wx.CheckListBox, nvdaControls.AutoWidthColumnCheckListCtrl))
		for window in _focusAndItsParent()
	)


def _applyInitialDialogFocus(topLevel: wx.Window, window: wx.Window) -> None:
	if _isGone(window) or _isGone(topLevel):
		return
	if isinstance(topLevel, wx.Dialog):
		current = _focusedWindow([topLevel])
		defaultBtn = topLevel.GetDefaultItem() or topLevel.FindWindow(topLevel.GetAffirmativeId())
		if current is not None and current is not window and current is not defaultBtn:
			# Do not steal focus back if the user has already moved to another control.
			return
	_upstreamSetFocus(window)


def _setFocusOnceActive(self) -> None:
	_upstreamSetFocus(self)
	topLevel = wx.GetTopLevelParent(self)
	if topLevel is None or topLevel is self or topLevel.IsShown():
		if topLevel is self and isWaylandDisplay() and _needsPresentingAgain(self):
			# NVDA focuses a window of its own that waits behind another to bring it forward, as on Windows.
			# A control is not enough: the speech viewer focuses its check box as it loses the keyboard too.
			presentAgain(self)
		return
	target = weakref.ref(self)
	if getattr(topLevel, "_lindaFocusTarget", None) is None:

		def focusOnceActive(evt: wx.ActivateEvent) -> None:
			evt.Skip()
			if not evt.GetActive():
				return
			topLevel.Unbind(wx.EVT_ACTIVATE, handler=focusOnceActive)
			target = topLevel._lindaFocusTarget
			topLevel._lindaFocusTarget = None
			window = target() if target else None
			if window is None:
				return
			_awaitFirstFocus(topLevel)
			# After wx has given the focus to whatever it last saw focused, as it does on activation.
			wx.CallAfter(_applyInitialDialogFocus, topLevel, window)

		topLevel.Bind(wx.EVT_ACTIVATE, focusOnceActive)
	topLevel._lindaFocusTarget = target


def _initSettingsDialog(self, *args, **kwargs) -> None:
	postInit = type(self).postInit

	def postInitOnceActive(evt: wx.ActivateEvent) -> None:
		evt.Skip()
		if not evt.GetActive():
			return
		self.Unbind(wx.EVT_ACTIVATE, handler=postInitOnceActive)
		# wx pairs labels again as GTK first shows the dialog.
		_repairLabels(self)
		_awaitFirstFocus(self)
		# After wx has given the focus back to whatever it last saw focused, as it does on activation.
		wx.CallAfter(lambda: None if _isGone(self) else postInit(self))

	def postInitOnceShown() -> None:
		# Later calls, after Apply, focus a dialog already shown and need no deferring.
		del self.postInit
		self.Bind(wx.EVT_ACTIVATE, postInitOnceActive)

	self.postInit = postInitOnceShown
	_upstreamSettingsDialogInit(self, *args, **kwargs)
	# postInit chooses the focus, over any control focused while the dialog was being built.
	self._lindaFocusTarget = None
	_repairLabels(self)


def _newSettingsDialog(cls, *args, **kwargs):
	"""A new settings dialog, made after collecting garbage when one destroyed is still alive.

	A destroyed dialog lives on in reference cycles until the collector next runs, and while it lives
	upstream refuses to open another, so that a settings dialog opened soon after one was closed did
	not open at all.
	"""
	if any(
		isinstance(dialog, cls) and state is settingsDialogs.SettingsDialog.DialogState.DESTROYED
		for dialog, state in list(settingsDialogs.SettingsDialog._instances.items())
	):
		gc.collect()
	return _upstreamSettingsDialogNew(cls, *args, **kwargs)


def _ignoredOnceDestroyed(handler):
	"""A handler that does nothing for a dialog being destroyed.

	wxGTK's generic list control reports its focused item as it is torn down with its dialog, and
	the category change that then runs on the dead dialog raised, leaving the dialog alive through
	the traceback, so that it could not be opened again.
	"""

	def ignoring(self, evt) -> None:
		if not _isGone(self):
			handler(self, evt)

	return ignoring


def _focusedWindow(topLevels: list[wx.Window]) -> wx.Window | None:
	"""The window that has the focus, as GTK says when wx has lost track of it, as it does once a
	choice's list has been open: the window of the first of topLevels that holds GTK's focus."""
	focus = wx.Window.FindFocus()
	# After NVDA's menu wx may still name the hidden window it popped the menu up from, so that Enter
	# on the check box a dialog opened from the menu focuses toggled it instead of pressing OK.
	topLevel = wx.GetTopLevelParent(focus) if focus is not None else None
	if (
		topLevel is not None
		and topLevel.IsShown()
		and (not topLevels or any(topLevel is window for window in topLevels))
	):
		return focus
	try:
		gtk = _gtkCalls()
		for topLevel in topLevels:
			focused = gtk.focus(_widget(topLevel))
			if not focused:
				continue
			pending = list(topLevel.GetChildren())
			found = None
			while pending:
				child = pending.pop()
				if gtk.contains(_widget(child), focused):
					found = child
					pending = list(child.GetChildren())
			if found is not None:
				return found
	except (OSError, AttributeError):
		log.debugWarning("Could not find the focus through GTK", exc_info=True)
	return None


def _onlyNotebook(window: wx.Window) -> wx.Notebook | None:
	"""The one notebook shown in window, if it has exactly one."""
	notebooks = []
	pending = list(window.GetChildren())
	while pending:
		child = pending.pop()
		pending.extend(child.GetChildren())
		if isinstance(child, wx.Notebook) and child.IsShown():
			notebooks.append(child)
	return notebooks[0] if len(notebooks) == 1 else None


def _switchTabs(evt: wx.KeyEvent) -> bool:
	"""Move to the next or previous tab of the dialog's notebook on Control+Tab or Control+Shift+Tab, as
	wxMSW does from anywhere in a dialog: GTK moves the focus out of the control instead, so that the
	add-on store's tabs could not be reached from its list. The tab chosen takes the focus, so that it
	is read."""
	if evt.GetKeyCode() != wx.WXK_TAB or not evt.ControlDown() or evt.AltDown():
		return False
	source = evt.GetEventObject()
	dialog = wx.GetTopLevelParent(source) if isinstance(source, wx.Window) else None
	notebook = _onlyNotebook(dialog) if isinstance(dialog, wx.Dialog) else None
	if notebook is None or notebook.GetPageCount() < 2:
		return False
	notebook.AdvanceSelection(not evt.ShiftDown())
	notebook.SetFocus()
	return True


def _onCharHook(evt: wx.KeyEvent) -> None:
	if _switchTabs(evt):
		return
	if evt.GetKeyCode() in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER) and not evt.HasAnyModifiers():
		source = evt.GetEventObject()
		focus = _focusedWindow([wx.GetTopLevelParent(source)] if isinstance(source, wx.Window) else [])
		dialog = wx.GetTopLevelParent(focus) if focus else None
		if isinstance(focus, _ENTER_PRESSES_DEFAULT) and isinstance(dialog, wx.Dialog):
			button = dialog.GetDefaultItem() or dialog.FindWindow(dialog.GetAffirmativeId())
			if isinstance(button, wx.Button) and button.IsShown() and button.IsEnabled():
				click = wx.CommandEvent(wx.wxEVT_BUTTON, button.GetId())
				click.SetEventObject(button)
				button.GetEventHandler().ProcessEvent(click)
				return
	evt.Skip()


def _disableRememberingFocus(self) -> bool:
	if isinstance(self, wx.TopLevelWindow):
		focus = wx.Window.FindFocus()
		if focus is not None and wx.GetTopLevelParent(focus) is self:
			self._lindaFocusBeforeDisable = weakref.ref(focus)
	return _upstreamDisable(self)


def _reenableStaticBoxes(window: wx.Window) -> None:
	"""Toggle enabled descendant wx.StaticBox containers off and on so wxGTK restores Tab traversal to
	their children.

	In wxGTK, disabling a container before its window is shown and later enabling it leaves any child
	wx.StaticBox out of the keyboard focus chain even though its controls report themselves enabled and
	sensitive (affecting every grouped setting on NVDA's Advanced settings panel, including Developer
	Scratchpad). Toggling the StaticBox itself calls wxStaticBox::DoEnable and restores traversal without
	changing any child control's own enabled state.
	"""
	for child in window.GetChildren():
		if not child.IsThisEnabled():
			continue
		if isinstance(child, wx.StaticBox):
			_upstreamEnable(child, False)
			_upstreamEnable(child, True)
		_reenableStaticBoxes(child)


def _enableRestoringFocus(self, enable: bool = True) -> bool:
	"""wx.Window.Enable, after which a top-level window gives the focus back to the control that had it
	when the window was disabled, and any re-enabled container restores Tab traversal into its static
	boxes.

	The profiles dialog disables itself while the dialog for a new profile is open. Windows gives the
	control that had the focus its focus back as the window is enabled and activated again; GTK takes the
	focus from a window as it is disabled and gives it to nothing again, so that the profiles dialog was
	left with no focus, in which even Escape did nothing.
	"""
	if not enable:
		return _disableRememberingFocus(self)
	result = _upstreamEnable(self, enable)
	if result and self.IsEnabled():
		_reenableStaticBoxes(self)
	remembered = getattr(self, "_lindaFocusBeforeDisable", None)
	if isinstance(self, wx.TopLevelWindow) and remembered is not None:
		self._lindaFocusBeforeDisable = None
		wx.CallAfter(_restoreFocus, weakref.ref(self), remembered)
	return result


def _restoreFocus(topLevelRef: weakref.ref, focusRef: weakref.ref) -> None:
	topLevel = topLevelRef()
	focus = focusRef()
	if topLevel is None or _isGone(topLevel) or not topLevel.IsShown() or not topLevel.IsEnabled():
		return
	try:
		if _gtkCalls().focus(_widget(topLevel)):
			return
	except (OSError, AttributeError):
		log.debugWarning("Could not find the focus through GTK", exc_info=True)
		return
	if focus is not None and not _isGone(focus) and focus.IsShownOnScreen() and focus.IsEnabled():
		_upstreamSetFocus(focus)


def _addPageOnce(self, page: wx.Window, text: str, *args, **kwargs) -> bool:
	"""wx.Notebook.AddPage, with an empty page of its own in place of a window that is already a page.

	The add-on store gives one window as the page of each of its tabs, which wxMSW allows. A GTK widget
	has one parent, and the notebook's other pages were left holding a widget taken from them, so that
	closing the store, in whatever way, crashed NVDA.
	"""
	if any(self.GetPage(index) is page for index in range(self.GetPageCount())):
		page = wx.Panel(self)
	return _upstreamAddPage(self, page, text, *args, **kwargs)


class _NvdaLogTarget(wx.Log):
	def DoLogTextAtLevel(self, level: int, msg: str) -> None:
		if level <= wx.LOG_Error:
			log.error(f"wx: {msg}")
		elif level == wx.LOG_Warning:
			log.warning(f"wx: {msg}")
		elif level <= wx.LOG_Info:
			log.info(f"wx: {msg}")
		else:
			log.debug(f"wx: {msg}")


_logTarget: _NvdaLogTarget | None = None


def _quietAutoSettingsAtExit() -> None:
	"""Let the driver settings that live until the interpreter is torn down go quietly.

	NVDAHighlighter keeps its settings in a class attribute and globalVars.settingsRing keeps the last
	synth, so AutoSettings.__del__ runs only as the interpreter takes config apart, when there is no
	extension point left to leave, and its AttributeError was printed on standard error.

	The class is changed rather than each live instance: finding those takes an isinstance check
	against an abstract base class for every object in the process, which slows the exit enough that
	the copy a restart starts finds this one still there and its SIGTERM ends it.
	"""
	from autoSettingsUtils.autoSettings import AutoSettings

	AutoSettings._unregisterConfigSaveAction = _leaveNothing


def _leaveNothing(self) -> None:
	pass


_upstreamSettingsDialogInit = settingsDialogs.SettingsDialog.__init__
_upstreamSettingsDialogNew = settingsDialogs.SettingsDialog.__new__
_upstreamBuildSettingsPanel = settingsDialogs.SettingsPanel._buildGui
_upstreamAssociateElements = guiHelper.associateElements
_upstreamSetFocus = wx.Window.SetFocus


_upstreamSelectedGesturesData = None
_upstreamPostInitInputGestures = None
_upstreamAddCaptured = None
_upstreamDoRefresh = None
_upstreamPopupMenu = wx.Window.PopupMenu
_upstreamTrayPopupMenu = wx.adv.TaskBarIcon.PopupMenu
_upstreamTraySetIcon = wx.adv.TaskBarIcon.SetIcon
_upstreamRaise = wx.Window.Raise
_upstreamAddPage = wx.Notebook.AddPage
_upstreamEnable = wx.Window.Enable
_upstreamDisable = wx.Window.Disable


def install() -> None:
	"""Make the changes, once gui has imported the modules they are made to."""
	global _upstreamSelectedGesturesData, _upstreamPostInitInputGestures, _upstreamAddCaptured
	global _upstreamDoRefresh
	from gui import inputGestures

	_upstreamSelectedGesturesData = inputGestures._GesturesTree.getSelectedItemData
	_upstreamDoRefresh = inputGestures._GesturesTree.doRefresh
	inputGestures._GesturesTree.doRefresh = _doRefreshAndPresent
	_upstreamPostInitInputGestures = inputGestures.InputGesturesDialog.postInit
	_upstreamAddCaptured = inputGestures.InputGesturesDialog._addCaptured
	inputGestures._GesturesTree.getSelectedItemData = _selectedGesturesData
	inputGestures.InputGesturesDialog.postInit = _postInitInputGestures
	inputGestures.InputGesturesDialog._addCaptured = _addCapturedOnceKeysReleased
	wx.Window.PopupMenu = _popupMenuOnFirstItem
	wx.adv.TaskBarIcon.PopupMenu = _popUpTrayMenu
	wx.adv.TaskBarIcon.SetIcon = _setTrayIcon
	wx.Window.Raise = _raiseOrPresentAgain
	wx.Notebook.AddPage = _addPageOnce
	wx.Window.Enable = _enableRestoringFocus
	wx.Window.Disable = _disableRememberingFocus
	wx.Window.SetAccessible = _setNoAccessible
	wx.Window.SetFocus = _setFocusOnceActive
	nvdaControls.ListCtrlAccessible = _NoAccessible
	settingsDialogs.SettingsPanelAccessible = _NoAccessible
	nvdaControls.CustomCheckListBox.notifyIAccessible = _notifyCheckListBox
	nvdaControls.AutoWidthColumnCheckListCtrl.notifyIAccessible = _notifyCheckListCtrl
	nvdaControls.EnhancedInputSlider.SetValue = _setSliderValue
	settingsDialogs.SettingsDialog.__init__ = _initSettingsDialog
	settingsDialogs.SettingsDialog.__new__ = staticmethod(_newSettingsDialog)
	settingsDialogs.SettingsPanel._buildGui = _buildSettingsPanel
	for cls, name in (
		(settingsDialogs.SettingsPanel, "onPanelActivated"),
		(settingsDialogs.AutoSettingsMixin, "updateDriverSettings"),
		(settingsDialogs.AutoSettingsMixin, "refreshGui"),
	):
		setattr(cls, name, _repairingLabels(getattr(cls, name)))
	guiHelper.associateElements = _associateElements
	for cls in (settingsDialogs.MultiCategorySettingsDialog, settingsDialogs.NVDASettingsDialog):
		cls.onCategoryChange = _ignoredOnceDestroyed(cls.onCategoryChange)
	categories = settingsDialogs.NVDASettingsDialog.categoryClasses
	if settingsDialogs.MathSettingsPanel in categories and importlib.util.find_spec("libmathcat_py") is None:
		# A Python without MathCAT's library, which nix/mathcat.nix builds, cannot make its panel: choosing the
		# category raised and left the previous panel's controls in the tab order.
		categories.remove(settingsDialogs.MathSettingsPanel)
	atexit.register(_quietAutoSettingsAtExit)


def _presentDialogOnMap(window, *args) -> bool:
	Gtk = _gtkModule()
	from gi.repository import Gdk, GLib

	# The hook sees every widget mapped, as map is a signal of every widget.
	if isinstance(window, Gtk.Window) and window.get_window_type() == Gtk.WindowType.TOPLEVEL:
		_leaveOutOfModalGrab(window)
		kind = displayKind()
		if kind == "wayland":
			_awaitActivation(window)
		elif kind == "x11" and window.get_type_hint() == Gdk.WindowTypeHint.DIALOG:
			GLib.idle_add(_presentNow, window)
	return True


_capsulePointer = ctypes.PYFUNCTYPE(ctypes.c_void_p, ctypes.py_object, ctypes.c_char_p)(
	("PyCapsule_GetPointer", ctypes.pythonapi),
)


def _address(gObject) -> int:
	"""The address of the C object a PyGObject wrapper holds, as wx gives its widgets'."""
	return _capsulePointer(gObject.__gpointer__, None) or 0


def _awaitActivation(window) -> None:
	"""Note when window mapped, and say how to reach it if it does not get the keyboard within a second.

	Whether it got it is GTK's own word, the active state NVDA's windows give AT-SPI. A window shown
	without being activated, as the speech viewer is, is not waited for.
	"""
	from gi.repository import Gdk, GLib

	if not window.get_focus_on_map() or window.get_type_hint() not in (
		Gdk.WindowTypeHint.DIALOG,
		Gdk.WindowTypeHint.NORMAL,
	):
		return
	address = _address(window)
	mapped = _awaitingActivation[address] = time.monotonic()
	activated = [False]

	def noteActive(*_args) -> None:
		if window.is_active():
			activated[0] = True
			_awaitingActivation.pop(address, None)

	handler = window.connect("notify::is-active", noteActive)
	noteActive()

	def check() -> bool:
		# A window destroyed within the second has already lost its handlers, and GLib warns of the disconnect.
		if window.handler_is_connected(handler):
			window.disconnect(handler)
		if _awaitingActivation.get(address) == mapped:
			del _awaitingActivation[address]
		if not activated[0] and window.get_mapped():
			_sayNotActivated()
		return False

	GLib.timeout_add(_ACTIVATION_WAIT, check)


def _sayNotActivated() -> None:
	import queueHandler
	import ui

	log.info("A window of NVDA's mapped and did not get the keyboard")
	queueHandler.queueFunction(
		queueHandler.eventQueue,
		ui.message,
		# Translators: Said on Linux when one of NVDA's windows has opened but the compositor has not given
		# it the keyboard, so that keys still go to the window that had them.
		_("NVDA's window opened but did not get the keyboard. Press Alt+Tab to reach it."),
	)


def _leaveOutOfModalGrab(window) -> None:
	"""Let a window that is not modal take keys while a modal dialog it is not part of is open.

	A modal dialog holds GTK's grab, which sends every key of every window in its window group to the
	dialog. wxMSW disables only the windows open as a modal dialog is shown, so that the Exit dialog
	NVDA+q opens over the add-on store's warning, or over the welcome dialog, takes the keys as it does on
	Windows. Here its keys went to the dialog under it, which changed that dialog's controls and pressed
	its OK, and NVDA could not be exited or restarted from it. A window group of its own is outside that
	grab.
	"""
	Gtk = _gtkModule()
	grab = Gtk.grab_get_current()
	if window.get_modal() or grab is None or grab.get_toplevel() is window:
		return
	Gtk.WindowGroup().add_window(window)


def _presentNow(window) -> bool:
	import gi

	gi.require_version("GdkX11", "3.0")
	from gi.repository import GdkX11

	gdkWindow = window.get_window()
	if gdkWindow is not None and window.get_visible() and isinstance(gdkWindow, GdkX11.X11Window):
		window.present_with_time(GdkX11.x11_get_server_time(gdkWindow))
	return False


def initialize(app: wx.App) -> None:
	"""Make the changes that need the application, once it exists."""
	global _logTarget, _keptGtk
	from gi.repository import GObject

	app.Bind(wx.EVT_CHAR_HOOK, _onCharHook)
	_compareDisplayWithSession()
	GObject.add_emission_hook(_gtkModule().Window, "map", _presentDialogOnMap)
	if isWaylandDisplay():
		from gi.repository import GLib

		# gi.require_version lists the typelib directories each time it is asked, which the hook did at
		# every map: on the GNOME guest, whose store is shared with the host, 0.1 to 0.3 s inside each map
		# of one of NVDA's windows, and nearly all of the 0.4 s a dialog brought forward again took to map.
		_keptGtk = _gtkModule()
		GLib.idle_add(_loadIconTheme, priority=GLib.PRIORITY_LOW)
	# Tree events travel up to the application unless a handler keeps them, which none of NVDA's does.
	for binder in (wx.EVT_TREE_SEL_CHANGED, wx.EVT_TREE_ITEM_EXPANDED, wx.EVT_TREE_ITEM_COLLAPSED):
		app.Bind(binder, _onTreeEvent)
	# wx.App sets its own target as it starts.
	_logTarget = _NvdaLogTarget()
	wx.Log.SetActiveTarget(_logTarget)


#: An icon every title bar GTK draws itself has, looked up to load the icon theme.
_TITLE_BAR_ICON = "window-close-symbolic"


def _loadIconTheme() -> bool:
	"""Load GTK's icon theme while NVDA waits for nothing, rather than as its first window maps.

	Where the compositor draws no title bars, as Mutter does not, GTK draws one on each of NVDA's windows,
	and the first to need its close button reads every icon theme on the system: on the GNOME guest that
	held NVDA's menu 0.6 s before it mapped. GNOME then gave the keyboard to the menu more than a second
	after NVDA+n.
	"""
	_gtkModule().IconTheme.get_default().has_icon(_TITLE_BAR_ICON)
	return False


def _compareDisplayWithSession() -> None:
	"""Log once when GDK opened another kind of display than the session's, after which NVDA's windows
	follow GDK's and its keys and features the session's."""
	from . import displayServer

	session = displayServer.kind()
	display = displayKind()
	if session in ("x11", "wayland") and display != session:
		log.warning(
			f"GDK opened a display of kind {display} in a session of kind {session}; NVDA's own windows "
			f"are shown for the display. The session is {displayServer.reason()}",
		)


def whenNvdaKeysReleased(callback: Callable[[], None], attemptsLeft: int = _RELEASE_ATTEMPTS) -> None:
	"""Call callback once no NVDA modifier key is held, or once waiting has taken too long.

	While an NVDA key is held, X keeps the keyboard grabbed for NVDA's key capture, and a menu, which
	needs a grab of its own, fails to open: NVDA+n would open nothing for a person who is still
	holding Insert as the command runs.
	"""
	import keyboardHandler

	held = any(
		keyboardHandler.isNVDAModifierKey(vkCode, extended)
		for vkCode, extended in list(keyboardHandler.currentModifiers)
	)
	if held and attemptsLeft > 1:
		wx.CallLater(_RELEASE_INTERVAL, whenNvdaKeysReleased, callback, attemptsLeft - 1)
		return
	callback()


def selectFirstMenuItemWhenShown() -> None:
	"""Select the first item of the popup menu about to be shown, once GTK has mapped it, and make
	Escape in its submenus close only them.

	Called just before a blocking PopupMenu; wx runs the calls queued here inside that menu's loop. On a
	Wayland display NVDA's menu is the menu window, which opens on its first item itself.
	"""
	if isWaylandDisplay():
		return
	wx.CallAfter(_selectFirstMenuItem, _MENU_ATTEMPTS)


#: Gtk, once it is kept: on a Wayland display only, so that nothing changes on an X one.
_keptGtk = None


def _gtkModule():
	if _keptGtk is not None:
		return _keptGtk
	# Imported only once wx is running GTK: importing it initialises GTK, which gui must not do as it
	# is imported, before wx.App exists.
	import gi

	gi.require_version("Gtk", "3.0")
	from gi.repository import Gtk

	return Gtk


def _popupMenus(*, shown: bool) -> list:
	Gtk = _gtkModule()
	return [
		window.get_child()
		for window in Gtk.Window.list_toplevels()
		if window.get_window_type() == Gtk.WindowType.POPUP
		and isinstance(window.get_child(), Gtk.Menu)
		and (window.get_mapped() or not shown)
	]


def _shownPopupMenus() -> list:
	return _popupMenus(shown=True)


#: The submenus whose Escape this module already handles. Holding them keeps their Python wrappers,
#: so that a submenu is found to be one of them however often it is looked up.
_submenusWithEscape: list = []


def _closeOnlyThisSubmenu(menu, event) -> bool:
	Gtk = _gtkModule()
	from gi.repository import Gdk

	# A submenu left with Left or Escape still gets the keys, with nothing selected in it; Escape then
	# closes the whole menu, as it does from the top of a menu on Windows.
	if event.keyval != Gdk.KEY_Escape or menu.get_selected_item() is None:
		return False
	menu.emit("move-current", Gtk.MenuDirectionType.PARENT)
	return True


def _handleEscapeInSubmenus() -> None:
	Gtk = _gtkModule()
	for menu in _popupMenus(shown=False):
		if any(menu is known for known in _submenusWithEscape) or not isinstance(
			menu.get_attach_widget(),
			Gtk.MenuItem,
		):
			continue
		_submenusWithEscape.append(menu)
		menu.connect("key-press-event", _closeOnlyThisSubmenu)


def _selectFirstMenuItem(attemptsLeft: int) -> None:
	menus = _shownPopupMenus()
	if menus:
		_handleEscapeInSubmenus()
		menu = menus[0]
		if menu.get_selected_item() is None:
			menu.select_first(True)
	elif attemptsLeft > 1:
		wx.CallLater(_MENU_INTERVAL, _selectFirstMenuItem, attemptsLeft - 1)
