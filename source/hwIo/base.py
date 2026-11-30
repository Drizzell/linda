# A part of NonVisual Desktop Access (NVDA)
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.
# Copyright (C) 2015-2026 NV Access Limited, Babbage B.V., Leonard de Ruijter, Selvas Healthcare,
# Linda contributors


"""Raw input/output for braille displays via serial and USB bulk.
See the L{Serial} and L{Bulk} classes.
Braille display drivers must be thread-safe to use this, as it utilises a background thread.
See L{braille.BrailleDisplayDriver.isThreadSafe}.
"""

from __future__ import annotations

import functools
import sys
import threading
from collections.abc import Callable
from typing import Any

import config
from linuxPlatform import NoLinuxImplementation
from logHandler import log

from .ioThread import IoThread


def _isDebug():
	return config.conf["debugLog"]["hwIo"]


def requiresBackgroundThread(func: Callable) -> Callable:
	"""Decorator that raises RuntimeError if the decorated function is called on the main thread.

	Use this on any hwIo function that blocks (e.g. sleeps or polls) and must not be called
	from NVDA's main thread, where it would freeze the UI.
	"""

	@functools.wraps(func)
	def wrapper(*args, **kwargs):
		if threading.main_thread() is threading.current_thread():
			raise RuntimeError(
				f"{func.__qualname__} must not be called on the main thread",
			)
		return func(*args, **kwargs)

	return wrapper


class IoBase:
	"""Base class for raw I/O.
	This watches for data of a specified size and calls a callback when it is received.
	"""

	_file: Any = None
	_writeFile: Any = None
	_onReceive: Callable[[bytes], None] | None = None
	_onReadError: Callable[[int], bool] | None = None

	def __init__(
		self,
		fileHandle: Any,
		onReceive: Callable[[bytes], None],
		writeFileHandle: Any = None,
		onReceiveSize: int = 1,
		onReadError: Callable[[int], bool] | None = None,
		ioThread: IoThread | None = None,
	):
		raise NoLinuxImplementation("hwIo.IoBase")

	def waitForRead(self, timeout: float) -> bool:
		raise NoLinuxImplementation("hwIo.IoBase.waitForRead")

	def write(self, data: bytes):
		raise NoLinuxImplementation("hwIo.IoBase.write")

	def close(self):
		self._onReceive = None
		self._onReadError = None

	def __del__(self):
		try:
			self.close()
		except AttributeError:
			if _isDebug():
				log.debugWarning("Couldn't delete object gracefully", exc_info=True)

	def _notifyReceive(self, data: bytes):
		"""Called when data is received."""
		if not isinstance(data, bytes):
			raise TypeError("Expected argument 'data' to be of type 'bytes'")
		if _isDebug():
			log.debug("Read: %r" % data)  # noqa: UP031
		try:
			if self._onReceive is not None:
				self._onReceive(data)
		except:  # noqa: E722
			log.error("", exc_info=True)  # noqa: G201


class Serial(IoBase):
	"""Raw I/O for serial devices."""

	def __init__(
		self,
		*args,
		onReceive: Callable[[bytes], None],
		onReadError: Callable[[int], bool] | None = None,
		ioThread: IoThread | None = None,
		**kwargs,
	):
		self._ser = None
		raise NoLinuxImplementation("hwIo.Serial")

	def read(self, size=1) -> bytes:
		raise NoLinuxImplementation("hwIo.Serial.read")

	def write(self, data: bytes):
		raise NoLinuxImplementation("hwIo.Serial.write")

	def close(self):
		if not getattr(self, "_ser", None):
			return
		super().close()
		self._ser.close()


class Bulk(IoBase):
	"""Raw I/O for bulk USB devices."""

	def __init__(
		self,
		path: str,
		epIn: int,
		epOut: int,
		onReceive: Callable[[bytes], None],
		onReceiveSize: int = 1,
		onReadError: Callable[[int], bool] | None = None,
		ioThread: IoThread | None = None,
	):
		raise NoLinuxImplementation("hwIo.Bulk")


def boolToByte(arg: bool) -> bytes:
	return arg.to_bytes(
		length=1,
		byteorder=sys.byteorder,  # for a single byte big/little endian does not matter.
		signed=False,  # Since this represents length, it makes no sense to send a negative value.
	)


def intToByte(arg: int) -> bytes:
	"""Convert an int (value < 256) to a single byte bytes object"""
	return arg.to_bytes(
		length=1,  # Will raise if value overflows, eg arg > 255
		byteorder=sys.byteorder,  # for a single byte big/little endian does not matter.
		signed=False,  # Since this represents length, it makes no sense to send a negative value.
	)


def getByte(arg: bytes, index: int) -> bytes:
	"""Return the single byte at index"""
	return arg[index : index + 1]
