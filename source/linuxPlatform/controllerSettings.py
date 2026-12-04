"""Keyboard settings controls for game controller speech interruption on Linux."""

import config
import wx
from gui import nvdaControls

#: Configuration keys for ``config.conf["keyboard"]["controllerSpeechInterrupt"]`` in choice order.
OPTIONS = ("off", "buttons", "buttonsAndSticks")


def _labels() -> list[str]:
	return [
		# Translators: A choice in the Keyboard settings panel for disabling game controller speech interrupt.
		_("Off"),
		# Translators: A choice in the Keyboard settings panel for interrupting speech on buttons and D-pad.
		_("Buttons and D-pad"),
		# Translators: A choice in the Keyboard settings panel for interrupting speech on buttons, D-pad, and sticks.
		_("Buttons, D-pad, and analog sticks"),
	]


class ControllerInterruptControls:
	"""Controls in KeyboardSettingsPanel for game controller speech interruption."""

	def __init__(self, panel: wx.Window, sHelper) -> None:
		self.choice: wx.Choice = sHelper.addLabeledControl(
			# Translators: Label for choosing whether game controller input interrupts speech.
			_("Speech interrupt for &game controllers:"),
			wx.Choice,
			choices=_labels(),
		)
		current = config.conf["keyboard"]["controllerSpeechInterrupt"]
		self.choice.SetSelection(OPTIONS.index(current) if current in OPTIONS else 0)

		self.deadZoneSpin = sHelper.addLabeledControl(
			# Translators: Label for the stick/trigger dead zone percentage for game controller speech interrupt.
			_("Game controller stick dead &zone (%):"),
			nvdaControls.SelectOnFocusSpinCtrl,
			min=5,
			max=90,
			initial=int(config.conf["keyboard"]["controllerDeadZone"]),
		)
		self.choice.Bind(wx.EVT_CHOICE, self._onChoice)
		self._updateDeadZoneEnabled()

	def _onChoice(self, evt: wx.CommandEvent) -> None:
		evt.Skip()
		self._updateDeadZoneEnabled()

	def _updateDeadZoneEnabled(self) -> None:
		selection = self.choice.GetSelection()
		mode = OPTIONS[selection] if 0 <= selection < len(OPTIONS) else "off"
		self.deadZoneSpin.Enable(mode == "buttonsAndSticks")

	def save(self) -> None:
		selection = self.choice.GetSelection()
		config.conf["keyboard"]["controllerSpeechInterrupt"] = (
			OPTIONS[selection] if 0 <= selection < len(OPTIONS) else "off"
		)
		config.conf["keyboard"]["controllerDeadZone"] = self.deadZoneSpin.GetValue()
