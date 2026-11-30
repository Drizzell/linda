# A part of NonVisual Desktop Access (NVDA)
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.
# Copyright (C) 2018-2025 NV Access Limited, Babbage B.V., Takuya Nishimoto, hwf1324

"""Default visual highlighter backed by X11 shape overlays."""

from typing import TYPE_CHECKING, NamedTuple, override

import api
import wx
from autoSettingsUtils.autoSettings import SupportedSettingType
from autoSettingsUtils.driverSetting import BooleanDriverSetting
from colors import RGB
from gui.settingsDialogs import (
	AutoSettingsMixin,
	SettingsPanel,
	VisionProviderStateControl,
)
from linuxPlatform.visualHighlight import DashStyleDash, DashStyleSolid, XHighlighter
from locationHelper import RectLTRB
from logHandler import log
from vision import providerBase
from vision.constants import Context
from vision.util import getContextRect
from vision.visionHandlerExtensionPoints import EventExtensionPoints

if TYPE_CHECKING:
	from cursorManager import CursorManager
	from NVDAObjects import NVDAObject


class HighlightStyle(NamedTuple):
	"""Represents the style of a highlight for a particular context.

	:param color: The color to use for the style
	:param width: The width of the lines to be drawn, in pixels.
		A higher width reduces the inner dimensions of the rectangle.
		Therefore, if you need to increase the outer dimensions of the rectangle,
		you need to increase the margin as well.
	:param style: The style of the lines to be drawn;
		One of the DashStyle* constants.
	:param margin: The number of pixels between the highlight's rectangle
		and the rectangle of the object to be highlighted.
		A higher margin stretches the highlight's rectangle.
		This value may also be negative.
	"""

	color: RGB
	width: int
	style: int
	margin: int


BLUE = RGB(0x03, 0x36, 0xFF)
PINK = RGB(0xFF, 0x02, 0x66)
YELLOW = RGB(0xFF, 0xDE, 0x03)
DASH_BLUE = HighlightStyle(BLUE, 5, DashStyleDash, 5)
SOLID_PINK = HighlightStyle(PINK, 5, DashStyleSolid, 5)
SOLID_BLUE = HighlightStyle(BLUE, 5, DashStyleSolid, 5)
SOLID_YELLOW = HighlightStyle(YELLOW, 2, DashStyleSolid, 2)


_contextOptionLabelsWithAccelerators = {
	# Translators: shown for a highlighter setting that toggles
	# highlighting the system focus.
	Context.FOCUS: _("Highlight system fo&cus"),
	# Translators: shown for a highlighter setting that toggles
	# highlighting the browse mode cursor.
	Context.BROWSEMODE: _("Highlight browse &mode cursor"),
	# Translators: shown for a highlighter setting that toggles
	# highlighting the navigator object.
	Context.NAVIGATOR: _("Highlight navigator &object"),
}

_supportedContexts = (Context.FOCUS, Context.NAVIGATOR, Context.BROWSEMODE)


class NVDAHighlighterSettings(providerBase.VisionEnhancementProviderSettings):
	# Default settings for parameters
	highlightFocus = False
	highlightNavigator = False
	highlightBrowseMode = False

	@override
	@classmethod
	def getId(cls) -> str:
		return "NVDAHighlighter"

	@override
	@classmethod
	def getDisplayName(cls) -> str:
		# Translators: Description for NVDA's built-in screen highlighter.
		return _("Visual Highlight")

	@override
	def _get_supportedSettings(self) -> SupportedSettingType:
		return [
			BooleanDriverSetting(
				"highlight%s" % (context[0].upper() + context[1:]),
				_contextOptionLabelsWithAccelerators[context],
				defaultVal=True,
			)
			for context in _supportedContexts
		]


class NVDAHighlighterGuiPanel(
	AutoSettingsMixin,
	SettingsPanel,
):
	_enableCheckSizer: wx.BoxSizer
	_enabledCheckbox: wx.CheckBox

	helpId = "VisionSettingsFocusHighlight"

	def __init__(
		self,
		parent: wx.Window,
		providerControl: VisionProviderStateControl,
	) -> None:
		self._providerControl = providerControl
		initiallyEnabledInConfig = NVDAHighlighter.isEnabledInConfig()
		if not initiallyEnabledInConfig:
			settingsStorage: NVDAHighlighterSettings = self._getSettingsStorage()
			settingsToCheck = [
				settingsStorage.highlightBrowseMode,
				settingsStorage.highlightFocus,
				settingsStorage.highlightNavigator,
			]
			if any(settingsToCheck):
				log.debugWarning(
					"Highlighter disabled in config while some of its settings are enabled. "
					"This will be corrected",
				)
				settingsStorage.highlightBrowseMode = False
				settingsStorage.highlightFocus = False
				settingsStorage.highlightNavigator = False
		super().__init__(parent)

	@override
	def _buildGui(self) -> None:
		self.mainSizer = wx.BoxSizer(wx.VERTICAL)

		self._enabledCheckbox = wx.CheckBox(
			self,
			#  Translators: The label for a checkbox that enables / disables focus highlighting
			#  in the NVDA Highlighter vision settings panel.
			label=_("&Enable Highlighting"),
			style=wx.CHK_3STATE,
		)

		self.mainSizer.Add(self._enabledCheckbox)
		self.mainSizer.AddSpacer(size=self.scaleSize(10))
		# this options separator is done with text rather than a group box because a groupbox is too verbose,
		# but visually some separation is helpful, since the rest of the options are really sub-settings.
		self.optionsText = wx.StaticText(
			self,
			# Translators: The label for a group box containing the NVDA highlighter options.
			label=_("Options:"),
		)
		self.mainSizer.Add(self.optionsText)

		self.lastControl = self.optionsText
		self.settingsSizer = wx.BoxSizer(wx.VERTICAL)
		self.makeSettings(self.settingsSizer)
		self.mainSizer.Add(self.settingsSizer, border=self.scaleSize(15), flag=wx.LEFT | wx.EXPAND)
		self.mainSizer.Fit(self)
		self.SetSizer(self.mainSizer)

	@override
	def getSettings(self) -> NVDAHighlighterSettings:
		# AutoSettingsMixin uses the getSettings method (via getSettingsStorage) to get the instance which is
		# used to get / set attributes. The attributes must match the id's of the settings.
		# We want them set on our settings instance.
		return VisionEnhancementProvider.getSettings()

	@override
	def makeSettings(self, sizer: wx.BoxSizer) -> None:
		self.updateDriverSettings()
		# bind to all check box events
		self.Bind(wx.EVT_CHECKBOX, self._onCheckEvent)
		self._updateEnabledState()

	@override
	def onPanelActivated(self) -> None:
		self.lastControl = self.optionsText

	def _updateEnabledState(self) -> None:
		settingsStorage: NVDAHighlighterSettings = self._getSettingsStorage()
		settingsToTriggerActivation = [
			settingsStorage.highlightBrowseMode,
			settingsStorage.highlightFocus,
			settingsStorage.highlightNavigator,
		]
		isAnyEnabled = any(settingsToTriggerActivation)
		if all(settingsToTriggerActivation):
			self._enabledCheckbox.Set3StateValue(wx.CHK_CHECKED)
		elif isAnyEnabled:
			self._enabledCheckbox.Set3StateValue(wx.CHK_UNDETERMINED)
		else:
			self._enabledCheckbox.Set3StateValue(wx.CHK_UNCHECKED)

		if not self._ensureEnableState(isAnyEnabled) and isAnyEnabled:
			self._onEnableFailure()

	def _onEnableFailure(self) -> None:
		"""Initialization of Highlighter failed. Reset settings / GUI"""
		settingsStorage: NVDAHighlighterSettings = self._getSettingsStorage()
		settingsStorage.highlightBrowseMode = False
		settingsStorage.highlightFocus = False
		settingsStorage.highlightNavigator = False
		self.updateDriverSettings()
		self._updateEnabledState()

	def _ensureEnableState(self, shouldBeEnabled: bool) -> bool:
		currentlyEnabled = bool(self._providerControl.getProviderInstance())
		if shouldBeEnabled and not currentlyEnabled:
			return self._providerControl.startProvider()
		elif not shouldBeEnabled and currentlyEnabled:
			return self._providerControl.terminateProvider()
		return True

	def _onCheckEvent(self, evt: wx.CommandEvent) -> None:
		settingsStorage: NVDAHighlighterSettings = self._getSettingsStorage()
		if evt.GetEventObject() is self._enabledCheckbox:
			isEnableAllChecked = evt.IsChecked()
			settingsStorage.highlightBrowseMode = isEnableAllChecked
			settingsStorage.highlightFocus = isEnableAllChecked
			settingsStorage.highlightNavigator = isEnableAllChecked
			if not self._ensureEnableState(isEnableAllChecked) and isEnableAllChecked:
				self._onEnableFailure()
			self.updateDriverSettings()
		else:
			self._updateEnabledState()

		providerInst: NVDAHighlighter | None = self._providerControl.getProviderInstance()
		if providerInst:
			providerInst.refresh()


class NVDAHighlighter(XHighlighter, providerBase.VisionEnhancementProvider):
	_ContextStyles = {  # noqa: RUF012
		Context.FOCUS: DASH_BLUE,
		Context.NAVIGATOR: SOLID_PINK,
		Context.FOCUS_NAVIGATOR: SOLID_BLUE,
		Context.BROWSEMODE: SOLID_YELLOW,
	}
	_refreshInterval = 100
	_settings = NVDAHighlighterSettings()
	enabledContexts: tuple[Context, ...]  # type info for autoprop: :meth:~._get_enabledContexts

	@override
	@classmethod
	def getSettings(cls) -> NVDAHighlighterSettings:
		return cls._settings

	@override
	@classmethod
	def getSettingsPanelClass(cls) -> type[NVDAHighlighterGuiPanel]:
		"""Returns the class to be used in order to construct a settings panel for NVDAHighlighter provider."""
		return NVDAHighlighterGuiPanel

	@override
	def registerEventExtensionPoints(
		self,
		extensionPoints: EventExtensionPoints,
	) -> None:
		extensionPoints.post_focusChange.register(self.handleFocusChange)
		extensionPoints.post_reviewMove.register(self.handleReviewMove)
		extensionPoints.post_browseModeMove.register(self.handleBrowseModeMove)
		extensionPoints.post_mathNavigation.register(self.handleMathNavigation)

	def _getDrawRects(self) -> dict[Context, RectLTRB]:
		"""Calculate the rectangles that should be drawn based on the highlighter's state.
		Handles merging Focus and Navigator if they overlap.
		"""
		contextRects: dict[Context, RectLTRB] = {}
		for context in self.enabledContexts:
			rect = self.contextToRectMap.get(context)
			if not rect:
				continue
			elif context == Context.NAVIGATOR and contextRects.get(Context.FOCUS) == rect:
				# When the focus overlaps the navigator object, show a different highlight style.
				contextRects.pop(Context.FOCUS)
				contextRects.pop(Context.NAVIGATOR, None)
				context = Context.FOCUS_NAVIGATOR
			contextRects[context] = rect
		return contextRects

	def updateContextRect(
		self,
		context: Context,
		rect: RectLTRB | None = None,
		obj: "NVDAObject | None" = None,
	) -> None:
		"""Updates the position rectangle of the highlight for the specified context.
		If rect is specified, the method directly writes the rectangle to the contextToRectMap.
		Otherwise, it will call L{getContextRect}
		"""
		if context not in self.enabledContexts:
			return
		if rect is None:
			try:
				rect = getContextRect(context, obj=obj)
			except (LookupError, ValueError, RuntimeError, TypeError):
				rect = None
		self.contextToRectMap[context] = rect

	def handleFocusChange(self, obj: "NVDAObject") -> None:
		self.updateContextRect(context=Context.FOCUS, obj=obj)
		if not api.isObjectInActiveTreeInterceptor(obj):
			self.contextToRectMap.pop(Context.BROWSEMODE, None)
		else:
			self.handleBrowseModeMove()

	def handleReviewMove(self, context: Context) -> None:
		self.updateContextRect(context=Context.NAVIGATOR)

	def handleBrowseModeMove(self, obj: "CursorManager | None" = None) -> None:
		self.updateContextRect(context=Context.BROWSEMODE)

	def handleMathNavigation(self, rect: RectLTRB | None) -> None:
		"""Update the browse mode highlight for math navigation.

		:param rect: The current math navigation rectangle, or ``None`` if no rectangle is available.
		"""
		if rect is None:
			self.contextToRectMap.pop(Context.BROWSEMODE, None)
			self.updateContextRect(context=Context.BROWSEMODE)
			return
		self.updateContextRect(context=Context.BROWSEMODE, rect=rect)

	def _get_enabledContexts(self) -> tuple[Context, ...]:
		"""Gets the contexts for which the highlighter is enabled."""
		return tuple(
			context
			for context in _supportedContexts
			if getattr(self.getSettings(), "highlight%s" % (context[0].upper() + context[1:]))
		)


VisionEnhancementProvider = NVDAHighlighter
