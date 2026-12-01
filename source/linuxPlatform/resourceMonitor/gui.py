# A part of Linda (NVDA for Linux)
# Covered by the GNU General Public License, version 2 or later (see copying.txt).
# Inspired by and modeled after the Resource Monitor add-on for NVDA
# (https://github.com/kefaslungu/resourceMonitor) by Alex Hall, Joseph Lee, Kefas Lungu,
# Beqa Gozalishvili, Tuukka Ojala, Ethin Probst, Kevin Derome, Wencong, Jonathan Rodriguez,
# and other NVDA contributors (GPL).

"""Controls for the Resource Monitor settings panel in Linda."""

from __future__ import annotations

import config
import wx
from gui import guiHelper

from .formatting import DEFAULT_SIZE_UNIT, DEFAULT_TEMP_UNIT, tr

_TEMP_UNIT_VALUES: tuple[str, ...] = ("celsius", "fahrenheit")
_WIFI_NOTIFICATION_VALUES: tuple[str, ...] = ("off", "message", "sound", "both")
_MEMORY_SIZE_VALUES: tuple[str, ...] = ("traditional", "alternative", "verbose", "iec", "si")


class ResourceMonitorControls:
	"""Builds and saves the controls inside ``ResourceMonitorPanel``."""

	def __init__(self, panel: wx.Window, settingsSizer: wx.BoxSizer) -> None:
		sHelper = guiHelper.BoxSizerHelper(panel, sizer=settingsSizer)
		conf = config.conf["resourceMonitor"]

		# Translators: Label for the Resource Monitor layer locking mode combo box.
		layerModeLabel = tr("Lock Resource Monitor &layer when the layer command is pressed:")
		layerModeChoices = [
			# Translators: Pressing the layer command once locks the Resource Monitor command layer.
			tr("once"),
			# Translators: Pressing once reports one resource and exits; pressing repeatedly locks the layer.
			tr("repeatedly"),
		]
		self.layerModeChoice: wx.Choice = sHelper.addLabeledControl(
			layerModeLabel,
			wx.Choice,
			choices=layerModeChoices,
		)
		self.layerModeChoice.SetSelection(0 if conf["lockLayerOnFirstPress"] else 1)

		# Translators: Label for the temperature unit combo box in Resource Monitor settings.
		tempUnitLabel = tr("&Temperature unit:")
		tempUnitChoices = [
			# Translators: Celsius temperature unit option.
			tr("Celsius"),
			# Translators: Fahrenheit temperature unit option.
			tr("Fahrenheit"),
		]
		self.tempUnitChoice: wx.Choice = sHelper.addLabeledControl(
			tempUnitLabel,
			wx.Choice,
			choices=tempUnitChoices,
		)
		self.tempUnitChoice.SetSelection(self._indexOf(_TEMP_UNIT_VALUES, conf["temperatureUnit"], 0))

		# Translators: Label for the Wi-Fi connect/disconnect notification combo box.
		wifiNotifLabel = tr("&Wi-Fi connect/disconnect status notification:")
		wifiNotifChoices = [
			# Translators: Disable Wi-Fi connect/disconnect notifications.
			tr("Off"),
			# Translators: Speak a message on Wi-Fi connect/disconnect.
			tr("Message"),
			# Translators: Play a sound on Wi-Fi connect/disconnect.
			tr("Sound"),
			# Translators: Speak a message and play a sound on Wi-Fi connect/disconnect.
			tr("Message and sound"),
		]
		self.wifiNotifChoice: wx.Choice = sHelper.addLabeledControl(
			wifiNotifLabel,
			wx.Choice,
			choices=wifiNotifChoices,
		)
		self.wifiNotifChoice.SetSelection(
			self._indexOf(_WIFI_NOTIFICATION_VALUES, conf["wifiStatusNotification"], 3)
		)

		# Translators: Label for the memory and storage size notation combo box.
		sizeUnitLabel = tr("Memory and storage size &notation:")
		sizeUnitChoices = [
			# Translators: Traditional binary size notation (example: 1K, 1M, 1G).
			tr("Traditional (K, M, G)"),
			# Translators: Alternative binary size notation (example: 1 KB, 1 MB, 1 GB).
			tr("Alternative (KB, MB, GB)"),
			# Translators: Verbose binary size notation (example: 1 kilobyte, 1 megabyte).
			tr("Verbose (kilobytes, megabytes)"),
			# Translators: IEC binary size notation (example: 1 KiB, 1 MiB, 1 GiB).
			tr("IEC (KiB, MiB, GiB)"),
			# Translators: SI decimal size notation where 1 kB = 1000 bytes (example: 1 kB, 1 MB, 1 GB).
			tr("SI decimal (kB, MB, GB)"),
		]
		self.sizeUnitChoice: wx.Choice = sHelper.addLabeledControl(
			sizeUnitLabel,
			wx.Choice,
			choices=sizeUnitChoices,
		)
		self.sizeUnitChoice.SetSelection(self._indexOf(_MEMORY_SIZE_VALUES, conf["memorySizeUnit"], 1))

	@staticmethod
	def _indexOf(values: tuple[str, ...], current: str, default: int) -> int:
		try:
			return values.index(current)
		except ValueError:
			return default

	def save(self) -> None:
		conf = config.conf["resourceMonitor"]
		layerSel = self.layerModeChoice.GetSelection()
		conf["lockLayerOnFirstPress"] = layerSel in (0, wx.NOT_FOUND)

		tempSel = self.tempUnitChoice.GetSelection()
		conf["temperatureUnit"] = (
			_TEMP_UNIT_VALUES[tempSel] if 0 <= tempSel < len(_TEMP_UNIT_VALUES) else DEFAULT_TEMP_UNIT
		)

		wifiSel = self.wifiNotifChoice.GetSelection()
		conf["wifiStatusNotification"] = (
			_WIFI_NOTIFICATION_VALUES[wifiSel] if 0 <= wifiSel < len(_WIFI_NOTIFICATION_VALUES) else "both"
		)

		sizeSel = self.sizeUnitChoice.GetSelection()
		conf["memorySizeUnit"] = (
			_MEMORY_SIZE_VALUES[sizeSel] if 0 <= sizeSel < len(_MEMORY_SIZE_VALUES) else DEFAULT_SIZE_UNIT
		)
