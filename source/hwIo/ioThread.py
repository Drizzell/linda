# A part of NonVisual Desktop Access (NVDA)
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.
# Copyright (C) 2016-2026 NV Access Limited, Joseph Lee, Babbage B.V., Davy Kager, Bram Duvigneau,
# Leonard de Ruijter, Linda contributors

"""The background I/O thread of hwIo.

Functions are queued weakly to run in order on this thread, and one-shot waitable timers fire on it
when due. The thread sleeps on a condition until work is queued or the earliest timer falls due.
"""

import itertools
import threading
import time
import typing
from inspect import ismethod

from extensionPoints.util import AnnotatableWeakref, BoundMethodWeakref
from linuxPlatform import NoLinuxImplementation
from logHandler import getFormattedStacksForAllThreads, log

ApcT = typing.Callable[[int], None]
ApcIdT = int
OverlappedStructAddressT = int
CompletionRoutineT = typing.Callable[[int, int, typing.Any], None]
ApcStoreT = dict[
	ApcIdT,
	tuple[
		ApcT | BoundMethodWeakref[ApcT] | AnnotatableWeakref[ApcT],
		ApcIdT,
	],
]


class WaitableTimer:
	"""A one-shot timer that runs a function on an IoThread.

	It is armed by IoThread.setWaitableTimer. Arming it again replaces what was pending.
	"""

	def __init__(self) -> None:
		self._thread: IoThread | None = None

	def cancel(self) -> bool:
		"""Drop the pending call, if any.

		A call the thread has already taken runs. A call that is due but still waiting for a busy
		thread is dropped.

		:return: True.
		"""
		thread = self._thread
		if thread is not None:
			thread._cancelTimer(self)
		return True

	def close(self) -> None:
		self.cancel()


class IoThread(threading.Thread):
	"""A thread used for background writes and raw I/O, e.g. for braille displays."""

	exit: bool = False
	# count's next() is a single C call that no other thread can interrupt.
	# Values are wrapped to 32 bits where taken.
	_apcParamCounter = itertools.count()
	#: Store of Python functions to be called on the I/O thread.
	_apcStore: ApcStoreT = {}  # noqa: RUF012

	def __init__(self) -> None:
		super().__init__(
			name=f"{self.__class__.__module__}.{self.__class__.__qualname__}",
			daemon=True,
		)
		self._wake = threading.Condition()
		#: Store keys of functions queued to run, in the order they were queued.
		self._queued: list[ApcIdT] = []
		#: For each armed timer, when it falls due on the monotonic clock and its store key.
		self._timers: dict[WaitableTimer, tuple[float, ApcIdT]] = {}

	@staticmethod
	def _internalApc(param: ApcIdT) -> None:
		threadinst = threading.current_thread()
		if not isinstance(threadinst, IoThread):
			log.error("Internal APC called from unknown thread")
			return

		(reference, actualParam) = IoThread._apcStore.pop(param, (None, 0))
		if reference is None:
			log.error(f"Internal APC called with param {param}, but no such apcId in store")
			return
		if isinstance(reference, (BoundMethodWeakref, AnnotatableWeakref)):
			function = reference()
			if not function:
				log.debugWarning(
					f"Not executing queued APC {param}:{reference.funcName} with param {actualParam} because reference died",
				)
				return
		else:
			function = reference

		try:
			function(actualParam)
		except Exception:
			log.error(  # noqa: G201
				f"Error in APC function {function!r} with apcId {param} queued to IoThread",
				exc_info=True,
			)

	def _registerToCallAsApc(
		self,
		func: ApcT,
		param: int = 0,
	) -> ApcIdT:
		"""Store a python function weakly to be called on this thread.

		:param func: The function to be called.
		:param param: The parameter passed when called.
		:returns: The internal param identifying the entry in the store.
		"""
		if not self.is_alive():
			raise RuntimeError("Thread is not running")

		internalParam = next(self._apcParamCounter) % 0x100000000
		reference = BoundMethodWeakref(func) if ismethod(func) else AnnotatableWeakref(func)
		reference.funcName = repr(func)

		self._apcStore[internalParam] = (reference, param)
		return internalParam

	def queueAsApc(
		self,
		func: ApcT,
		param: int = 0,
	) -> None:
		"""Queue func to run on this thread with param, holding func only weakly."""
		internalParam = self._registerToCallAsApc(func, param)
		with self._wake:
			self._queued.append(internalParam)
			self._wake.notify()

	def setWaitableTimer(
		self,
		handle: WaitableTimer,
		dueTime: int,
		func: ApcT,
		param: int = 0,
	) -> None:
		"""Run func with param on this thread once dueTime milliseconds have passed.

		:param handle: A WaitableTimer; arming it again replaces the call it had pending.
		"""
		if not isinstance(handle, WaitableTimer):
			raise TypeError(f"a Linux waitable timer is a WaitableTimer, not {handle!r}")
		internalParam = self._registerToCallAsApc(func, param)
		due = time.monotonic() + max(dueTime, 0) / 1000
		previous = handle._thread
		if previous is not None and previous is not self:
			previous._cancelTimer(handle)
		with self._wake:
			replaced = self._timers.get(handle)
			if replaced is not None:
				IoThread._apcStore.pop(replaced[1], None)
			self._timers[handle] = (due, internalParam)
			handle._thread = self
			self._wake.notify()

	def _cancelTimer(self, handle: WaitableTimer) -> None:
		with self._wake:
			pending = self._timers.pop(handle, None)
			if handle._thread is self:
				handle._thread = None
		if pending is not None:
			IoThread._apcStore.pop(pending[1], None)

	def queueAsCompletionRoutine(self, func: CompletionRoutineT, overlapped: typing.Any):
		raise NoLinuxImplementation("hwIo.ioThread.IoThread.queueAsCompletionRoutine")

	def stop(self, timeout: float | None = None) -> None:
		"""Stop the thread once it has run every function already queued; pending timers never fire."""
		if not self.is_alive():
			raise RuntimeError("Thread is not running")
		with self._wake:
			self.exit = True
			self._wake.notify()
		self.join(timeout)
		self.exit = False

	def _takeReady(self) -> list[ApcIdT] | None:
		"""Wait until something is ready, then take it all; None once the thread is to exit."""
		with self._wake:
			while True:
				ready = self._queued
				self._queued = []
				now = time.monotonic()
				due = sorted((when, key, timer) for timer, (when, key) in self._timers.items() if when <= now)
				for _when, key, timer in due:
					del self._timers[timer]
					timer._thread = None
					ready.append(key)
				if ready:
					return ready
				if self.exit:
					return None
				nextDue = min((when for when, _key in self._timers.values()), default=None)
				self._wake.wait(None if nextDue is None else nextDue - now)

	def run(self) -> None:
		try:
			while (ready := self._takeReady()) is not None:
				for internalParam in ready:
					IoThread._internalApc(internalParam)
		except Exception:
			log.critical("Exception in IoThread function", exc_info=True)
			stacks = getFormattedStacksForAllThreads()
			log.info(f"Listing stacks for Python threads after IoThread crash:\n{stacks}")
		finally:
			with self._wake:
				abandoned = self._queued + [key for _when, key in self._timers.values()]
				for timer in self._timers:
					timer._thread = None
				self._queued = []
				self._timers.clear()
			for internalParam in abandoned:
				IoThread._apcStore.pop(internalParam, None)
