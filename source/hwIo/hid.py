# A part of NonVisual Desktop Access (NVDA)
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.
# Copyright (C) 2015-2026 NV Access Limited, Babbage B.V., Linda contributors


"""Raw input/output for braille displays via HID.
Braille display drivers must be thread-safe to use this, as it utilises a background thread.
See L{braille.BrailleDisplayDriver.isThreadSafe}.
"""

from collections.abc import Callable
from typing import Any

from linuxPlatform import NoLinuxImplementation

from .base import IoBase
from .ioThread import IoThread


class HidPError(RuntimeError):
	pass


class HidReport:
	_reportSize: int
	_reportBuf: Any

	def __init__(self, device):
		self._dev = device


class HidInputReport(HidReport):
	def __init__(self, device, data):
		raise NoLinuxImplementation("hwIo.hid.HidInputReport")

	def getUsages(self, usagePage, linkCollection=0):
		raise NoLinuxImplementation("hwIo.hid.HidInputReport.getUsages")

	def getDataItems(self):
		raise NoLinuxImplementation("hwIo.hid.HidInputReport.getDataItems")


class HidOutputReport(HidReport):
	def __init__(self, device, reportID=0):
		raise NoLinuxImplementation("hwIo.hid.HidOutputReport")

	@property
	def data(self):
		return self._reportBuf.raw

	def setUsageValueArray(self, usagePage, linkCollection, usage, data):
		raise NoLinuxImplementation("hwIo.hid.HidOutputReport.setUsageValueArray")


class Hid(IoBase):
	"""Raw I/O for HID devices."""

	_featureSize: int = 0
	_isClosed: bool = True

	def __init__(
		self,
		path: str,
		onReceive: Callable[[bytes], None],
		exclusive: bool = True,
		onReadError: Callable[[int], bool] | None = None,
		ioThread: IoThread | None = None,
	):
		raise NoLinuxImplementation("hwIo.Hid")

	def getFeature(self, reportId: bytes) -> bytes:
		raise NoLinuxImplementation("hwIo.Hid.getFeature")

	def setFeature(self, report: bytes) -> None:
		raise NoLinuxImplementation("hwIo.Hid.setFeature")

	def setOutputReport(self, report: bytes) -> None:
		raise NoLinuxImplementation("hwIo.Hid.setOutputReport")

	def close(self):
		if self._isClosed:
			return
		super().close()
		self._isClosed = True
