# A part of Linda (NVDA for Linux)
# Covered by the GNU General Public License, version 2 or later (see copying.txt).
#
# Window text collection follows the Virtual Review add-on for NVDA
# (https://github.com/ragb/virtualReview, GPL) by Rui Batista, Rui Fontes and contributors.

"""Review a snapshot of the foreground window's accessible text."""

import api
import globalVars
import textInfos
import ui
import wx
from controlTypes import Role, State
from gui import guiHelper
from NVDAObjects import NVDAObject, NVDAObjectTextInfo
from utils.security import isRunningOnSecureDesktop
from winAPI.sessionTracking import isLockScreenModeActive

from linuxPlatform.wine import arbitrator as wineArbitrator

_dialog: wx.Dialog | None = None


#: How deep a title bar's controls may sit below it: GTK 4 puts its window buttons four levels down.
_TITLE_BAR_DEPTH = 5


def _isTitleBar(obj: NVDAObject, title: str, depth: int = 0) -> bool:
	"""Whether obj holds nothing but the window's title and buttons, as the title bar GTK draws in the
	window itself does under Wayland, where the X display's window manager would draw it outside."""
	if obj.role in (Role.BUTTON, Role.SEPARATOR):
		return depth > 0
	children = [child for child in obj.children if child is not None]
	if not children:
		return obj.name in ("", title) and obj.basicText.strip() in ("", title)
	if obj.name or depth >= _TITLE_BAR_DEPTH:
		return False
	return all(_isTitleBar(child, title, depth + 1) for child in children)


def _hasTitle(obj: NVDAObject, title: str, depth: int = 0) -> bool:
	if obj.name == title:
		return True
	return depth < _TITLE_BAR_DEPTH and any(
		_hasTitle(child, title, depth + 1) for child in obj.children if child is not None
	)


def _isInWindowTitleBar(obj: NVDAObject, title: str) -> bool:
	"""Whether obj is the title bar drawn in the window holding nothing but title; an object that
	cannot be probed is not one, so one dead object cannot take the whole window's text with it."""
	try:
		return _isTitleBar(obj, title) and _hasTitle(obj, title)
	except LookupError:
		return False


def _windowText(foreground: NVDAObject) -> str:
	lines = []
	title = foreground.name
	pending = [foreground]
	while pending:
		obj = pending.pop()
		try:
			if obj.role == Role.PASSWORDEDIT or State.PROTECTED in obj.states:
				continue
			presentation = obj.presentationType
			if presentation == obj.presType_unavailable:
				continue

			if text := _fullText(obj):
				lines.append(text)
				# The text range already covers this control or document.
				continue

			if (
				obj is not foreground
				and presentation == obj.presType_content
				and (text := obj.basicText.strip())
			):
				lines.append(text)
			children = [child for child in reversed(obj.children) if child is not None]
			if obj is foreground and title:
				children = [child for child in children if not _isInWindowTitleBar(child, title)]
			pending.extend(children)
		except LookupError:
			# A control can disappear while the window's tree is being read.
			continue
	return "\n".join(lines)


def _fullText(obj: NVDAObject) -> str:
	interceptor = obj.treeInterceptor
	sources = []
	if interceptor and interceptor.isReady and interceptor.rootNVDAObject == obj:
		sources.append(interceptor)
	if not issubclass(obj.TextInfo, NVDAObjectTextInfo):
		sources.append(obj)
	for source in sources:
		try:
			info = source.makeTextInfo(textInfos.POSITION_ALL)
			# A browse buffer includes descendants. Walk the objects if it contains a protected control.
			if source is interceptor and any(
				isinstance(item, textInfos.FieldCommand)
				and item.command == "controlStart"
				and (
					item.field.get("role") == Role.PASSWORDEDIT
					or State.PROTECTED in item.field.get("states", ())
				)
				for item in info.getTextWithFields()
			):
				return ""
			text = info.clipboardText
		except (LookupError, NotImplementedError, RuntimeError):
			return ""
		text = text.replace("\r\n", "\n").replace("\0", " ").rstrip()
		if text:
			return text
	return ""


def toggle() -> None:
	global _dialog
	if _dialog:
		_dialog.Close()
		return
	if globalVars.appArgs.secure or isRunningOnSecureDesktop() or isLockScreenModeActive():
		return

	foreground = api.getForegroundObject()
	text = _windowText(foreground) if foreground and foreground != api.getDesktopObject() else ""
	if not text:
		# Translators: Reported when Virtual Review could not collect any text.
		ui.message(_("No text to display"))
		return

	# Translators: The fallback name of a window with no title in Virtual Review.
	name = foreground.name or _("No title")
	# Translators: Title of the Virtual Review dialog. {windowName} is the title of the window being reviewed.
	title = _("Virtual review: {windowName}").format(windowName=name)
	dialog = wx.Dialog(None, title=title, style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)

	def onClose(evt: wx.CloseEvent) -> None:
		global _dialog
		wasActive = dialog.IsActive()
		_dialog = None
		dialog.Destroy()
		if wasActive:
			wineArbitrator.onOwnGuiPopupClosed()

	dialog.Bind(wx.EVT_CLOSE, onClose)
	dialog.Bind(wx.EVT_BUTTON, lambda evt: dialog.Close(), id=wx.ID_CANCEL)
	dialog.SetEscapeId(wx.ID_CANCEL)
	sizer = wx.BoxSizer(wx.VERTICAL)
	field = guiHelper.LabeledControlHelper(
		dialog,
		# Translators: Label for the read-only text field in the Virtual Review dialog.
		_("Window text"),
		wx.TextCtrl,
		value=text,
		size=dialog.FromDIP((500, 300)),
		style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_DONTWRAP,
	)
	fieldItem = field.sizer.GetItem(field.control)
	fieldItem.SetProportion(1)
	fieldItem.SetFlag(wx.EXPAND)
	sizer.Add(field.sizer, proportion=1, flag=wx.ALL | wx.EXPAND, border=guiHelper.BORDER_FOR_DIALOGS)
	# Translators: Label for the button that closes the Virtual Review dialog.
	close = wx.Button(dialog, wx.ID_CANCEL, _("Close"))
	sizer.Add(close, flag=wx.ALIGN_RIGHT | wx.ALL, border=guiHelper.BORDER_FOR_DIALOGS)
	dialog.SetSizerAndFit(sizer)
	field.control.SetInsertionPoint(0)
	field.control.SetFocus()
	if dialog.Show():
		_dialog = dialog
