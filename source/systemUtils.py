# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2020-2026 NV Access Limited, Łukasz Golonka, Luke Davis, Leonard de Ruijter
# This file may be used under the terms of the GNU General Public License, version 2 or later.
# For more details see: https://www.gnu.org/licenses/gpl-2.0.html

"""System related functions."""

import functools
import threading
from collections.abc import Callable
from typing import Generic, TypeVar

from linuxPlatform import session as _linuxSession
from linuxPlatform import threads as _linuxThreads
from linuxPlatform import xdg as _linuxXdg
from logHandler import log
from NVDAState import WritePaths


@functools.lru_cache(maxsize=1)
def hasSyswow64Dir() -> bool:
	"""Returns `True` if the current system has separate system32 directories for 32-bit processes."""
	return False


def openUserConfigurationDirectory():
	"""Opens directory containing config files for the current user."""
	return _linuxXdg.openWithDefaultApplication(WritePaths.configDir)


def openDefaultConfigurationDirectory():
	"""Opens the directory which would be used to store configuration by default."""
	import config

	path = config.getUserDefaultConfigPath()
	if not path:
		raise ValueError("no user default config path")
	config.initConfigPath(path)
	return _linuxXdg.openWithDefaultApplication(path)


def hasUiAccess() -> bool:
	"""Return whether the process has UI Access privileges."""
	return True


def _isSystemClockSecondsVisible() -> bool:
	return False


_execAndPumpResT = TypeVar("_execAndPumpResT", default=None)


class ExecAndPump(threading.Thread, Generic[_execAndPumpResT]):
	"""Executes the given function with given args and kwargs in a background thread,
	while blocking and pumping in the current thread.
	"""

	def __init__(self, func: Callable[..., _execAndPumpResT], *args, **kwargs) -> None:
		self.func = func
		self.args = args
		self.kwargs = kwargs
		self.funcRes: _execAndPumpResT | None = None
		fname = repr(func)
		super().__init__(
			name=f"{self.__class__.__module__}.{self.__class__.__qualname__}({fname})",
		)
		self.threadExc: Exception | None = None
		self.start()
		_linuxThreads.joinWhileYieldingToWx(self)
		if self.threadExc:
			raise self.threadExc

	def run(self):
		try:
			self.funcRes = self.func(*self.args, **self.kwargs)
		except Exception as e:  # noqa: BLE001
			self.threadExc = e
			log.debugWarning("task had errors", exc_info=True)


def preventSystemIdle(preventDisplayTurningOff: bool | None = None, persistent: bool = False) -> None:
	"""
	Prevent the system from locking the screen or going to sleep.
	:param preventDisplayTurningOff: Ignored on Linux.
	:param persistent: If `True`, the state will be maintained until :func:`resetThreadExecutionState` is called.
	"""
	return _linuxSession.preventIdle(persistent)


def resetThreadExecutionState() -> None:
	"""Reset the thread execution state to the default."""
	return _linuxSession.allowIdle()
