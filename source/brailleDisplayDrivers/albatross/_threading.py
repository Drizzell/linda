# A part of NonVisual Desktop Access (NVDA)
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.
# Copyright (C) 2023-2025 NV Access Limited, Burman's Computer and Education Ltd.

"""Threads for Tivomatic Caiku Albatross braille display driver.
Classes:
- L{ReadThread}; manages reconnection retries and works as a trigger
for read operations excluding initial connection establishment
- L{RepeatedTimer}; timer to check periodically if data needs to be sent
to display to keep connection. If display gets nothing within approximately
2 seconds, it falls back to "wait for connection" state.
"""

from collections.abc import Callable
from threading import (
	Event,
	Thread,
	Timer,
)

import serial
from linuxPlatform import NoLinuxImplementation
from logHandler import log
from serial.tools import list_ports


class ReadThread(Thread):
	"""Controls most of read operations and tries to reconnect when needed."""

	def __init__(
		self,
		readFunction: Callable[[], None],
		disableFunction: Callable[[], None],
		event: Event,
		dev: serial.Serial,
		*args,
		**kwargs,
	):
		"""Constructor.
		@param readFunction: Handles read operations and reconnection.
		@param disableFunction: Called on connection failure.
		@param event: Exit thread when set.
		@param dev: Port object.
		"""
		super().__init__(*args, **kwargs)
		self._readFunction = readFunction
		self._disableFunction = disableFunction
		self._event = event
		self._dev = dev

	def run(self):
		log.debug(f"{self.name} started")
		raise NoLinuxImplementation("brailleDisplayDrivers.albatross._threading.ReadThread.run")

	def _portPresent(self) -> bool:
		"""USB serial port disappears if cable is plugged out or device powered off.
		@return: C{True} if port is present, C{False} if not
		"""
		for p in list_ports.comports():
			if p.name == self._dev.name:
				return True
		return False


class RepeatedTimer:
	"""Repeating timer.
	Timer is used to check if data needs to be sent to display to keep
	connected.
	"""

	def __init__(
		self,
		interval: float,
		feedFunction: Callable[[], None],
	):
		"""Constructor.
		@param interval: Checking frequency
		@param feedFunction: feeds display with data if needed
		"""
		self._interval = interval
		self._timer = Timer(self._interval, self._run)
		self._feedFunction = feedFunction
		self.is_running = False
		self.start()

	def _run(self):
		self.is_running = False
		self.start()
		self._feedFunction()

	def start(self):
		if not self.is_running:
			self._timer = Timer(self._interval, self._run)
			self._timer.start()
			self.is_running = True

	def stop(self):
		self._timer.cancel()
		self.is_running = False
