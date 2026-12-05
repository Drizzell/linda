"""Interrupt NVDA speech when a Linux game controller button, D-pad, trigger, or stick is used.

When ``linda-keyd`` advertises ``FEATURE_CONTROLLER``, it watches game controllers non-exclusively
inside the helper (which is already running for session-in-front keyboard capture) and sends
``CONTROLLER_INPUT`` packets to NVDA. When ``linda-keyd`` is unavailable or does not support that
feature (for example on X11 setups without ``linda-keyd``), a lightweight non-exclusive Python
watcher polls ``/dev/input/event*`` controllers directly when configured. Neither path ever calls
``EVIOCGRAB`` or logs controller button/axis codes or values.
"""

from __future__ import annotations

import ctypes
import fcntl
import os
import select
import struct
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from logHandler import log

from linuxPlatform.keys import keydClient

if TYPE_CHECKING:
	from linuxPlatform.keys import KeySource

#: Map configuration option names to protocol constants.
MODES: dict[str, int] = {
	"off": keydClient.CONTROLLER_OFF,
	"buttons": keydClient.CONTROLLER_BUTTONS,
	"buttonsAndSticks": keydClient.CONTROLLER_BUTTONS_AND_STICKS,
}

EV_SYN = 0x00
EV_KEY = 0x01
EV_ABS = 0x03

ABS_X = 0x00
ABS_Y = 0x01
ABS_Z = 0x02
ABS_RX = 0x03
ABS_RY = 0x04
ABS_RZ = 0x05
ABS_GAS = 0x09
ABS_BRAKE = 0x0A
ABS_HAT0X = 0x10
ABS_HAT3Y = 0x17

CONTROLLER_AXES = frozenset((ABS_X, ABS_Y, ABS_Z, ABS_RX, ABS_RY, ABS_RZ, ABS_GAS, ABS_BRAKE))
UNIPOLAR_AXES = frozenset((ABS_Z, ABS_RZ, ABS_GAS, ABS_BRAKE))

#: Full-keyboard test bits (codes 1..=31) used by udev to avoid misclassifying keyboards as pads.
_KEYBOARD_KEY_MASK = ((1 << 32) - 1) ^ 1
#: Gamepad/joystick/D-pad detection ranges (BTN_JOYSTICK, BTN_GAMEPAD, BTN_DPAD_*).
_CONTROLLER_DETECT_MASK = (((1 << 16) - 1) << 0x120) | (((1 << 15) - 1) << 0x130) | (((1 << 4) - 1) << 0x220)
#: Width of unsigned long on this host, matching sysfs bitmap word sizing.
_WORD_BITS = ctypes.sizeof(ctypes.c_ulong) * 8

_INPUT_EVENT = struct.Struct("@llHHi")
_INPUT_ABSINFO = struct.Struct("6i")
_DEV_INPUT = "/dev/input"
_SYS_CLASS_INPUT = "/sys/class/input"
_UDEV_DATA = "/run/udev/data"
_RESCAN_INTERVAL_S = 5.0
_DEBOUNCE_S = 0.04

_interruptLock = threading.Lock()
_lastInterruptAt = 0.0
_syncLock = threading.Lock()
_lastSynced: tuple[int, int, bool] | None = None
#: Settings that failed to apply, and when they are tried again.
_failedSync: tuple[int, int, bool] | None = None
_retrySyncAt = 0.0
#: Seconds before settings that failed to apply are tried again: syncConfiguration is called every
#: inputHook.WATCH_INTERVAL.
_SYNC_RETRY_S = 5.0
_fallback: _FallbackWatcher | None = None


def _eviocgbit(ev: int, length: int) -> int:
	return (2 << 30) | (length << 16) | (ord("E") << 8) | (0x20 + ev)


def _eviocgabs(code: int) -> int:
	return (2 << 30) | (_INPUT_ABSINFO.size << 16) | (ord("E") << 8) | (0x40 + code)


def isControllerButton(code: int) -> bool:
	return (
		0x120 <= code <= 0x12F or 0x130 <= code <= 0x13E or 0x220 <= code <= 0x223 or 0x2C0 <= code <= 0x2E7
	)


def isControllerHat(code: int) -> bool:
	return ABS_HAT0X <= code <= ABS_HAT3Y


def isControllerAxis(code: int) -> bool:
	return code in CONTROLLER_AXES


def isControllerUnipolarAxis(code: int, minimum: int) -> bool:
	return minimum >= 0 and code in UNIPOLAR_AXES


def axisDeflectionPct(value: int, minimum: int, maximum: int, unipolar: bool) -> int:
	"""Return deflection percentage ``[0, 100]`` for a controller analog axis value."""
	if maximum <= minimum:
		return 0
	clamped = min(max(value, minimum), maximum)
	if unipolar:
		return min(100, ((clamped - minimum) * 100) // (maximum - minimum))
	center = (minimum + maximum) // 2
	half = max(1, (maximum - minimum) // 2)
	return min(100, (abs(clamped - center) * 100) // half)


def parseSysfsBitmask(text: str, wordBits: int = _WORD_BITS) -> int:
	mask = 0
	for index, word in enumerate(reversed(text.strip().split())):
		if word:
			mask |= int(word, 16) << (index * wordBits)
	return mask


def isControllerDescription(evMask: int, keyMask: int, seat: str | None = None) -> bool:
	"""Match seat0 game controllers while excluding keyboards, mice, and buttonless IMU nodes."""
	if seat is not None and seat != "seat0":
		return False
	if not (evMask & (1 << EV_KEY)):
		return False
	if (keyMask & _KEYBOARD_KEY_MASK) == _KEYBOARD_KEY_MASK:
		return False
	return bool(keyMask & _CONTROLLER_DETECT_MASK)


def _sysfsSeat(eventDir: Path) -> str | None:
	try:
		majorStr, minorStr = (eventDir / "dev").read_text().strip().split(":", 1)
		data = Path(f"{_UDEV_DATA}/c{int(majorStr)}:{int(minorStr)}").read_text()
	except OSError:
		return None
	for line in data.splitlines():
		if line.startswith("E:ID_SEAT="):
			return line.removeprefix("E:ID_SEAT=")
	return None


@dataclass
class ControllerTracker:
	"""Edge-triggered button, hat, and hysteresis-gated stick/trigger state for one controller."""

	axisRanges: dict[int, tuple[int, int]] = field(default_factory=dict)
	hats: dict[int, int] = field(default_factory=dict)
	axesActive: set[int] = field(default_factory=set)

	def process(self, events: list[tuple[int, int, int]], mode: int, deadZone: int) -> bool:
		"""Feed ``(type, code, value)`` events and return True if speech should be interrupted."""
		dz = max(5, min(95, deadZone))
		releaseDz = min((dz * 3) // 4, max(0, dz - 5))
		triggered = False
		for kind, code, value in events:
			if kind == EV_KEY and isControllerButton(code):
				if value == 1 and mode != keydClient.CONTROLLER_OFF:
					triggered = True
			elif kind == EV_ABS and isControllerHat(code):
				sig = 1 if value > 0 else (-1 if value < 0 else 0)
				oldSig = self.hats.get(code, 0)
				self.hats[code] = sig
				if sig != 0 and sig != oldSig and mode != keydClient.CONTROLLER_OFF:
					triggered = True
			elif kind == EV_ABS and isControllerAxis(code) and code in self.axisRanges:
				lo, hi = self.axisRanges[code]
				pct = axisDeflectionPct(value, lo, hi, isControllerUnipolarAxis(code, lo))
				if pct > dz:
					if code not in self.axesActive:
						self.axesActive.add(code)
						if mode == keydClient.CONTROLLER_BUTTONS_AND_STICKS:
							triggered = True
				elif pct <= releaseDz:
					self.axesActive.discard(code)
		return triggered


@dataclass
class _OpenController:
	fd: int
	tracker: ControllerTracker


class _FallbackWatcher:
	"""Read-only non-exclusive ``/dev/input/event*`` fallback when ``linda-keyd`` is absent."""

	def __init__(self, mode: int, deadZone: int) -> None:
		self._mode = mode
		self._deadZone = deadZone
		self._lock = threading.Lock()
		self._stopping = False
		self._wakeRead, self._wakeWrite = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
		self._devices: dict[str, _OpenController] = {}
		self._openFailed: set[str] = set()
		self._thread: threading.Thread | None = None

	def start(self) -> None:
		thread = threading.Thread(target=self._run, name="controllerFallbackWatch", daemon=True)
		thread.start()
		# Only once it runs, so that stop() after a start that failed has no thread to wait for.
		self._thread = thread

	def configure(self, mode: int, deadZone: int) -> None:
		with self._lock:
			self._mode = mode
			self._deadZone = deadZone
		self._wake()

	def stop(self) -> None:
		"""Stop the thread, which closes the devices and the wake pipe's read end as it ends: closed here
		while it is still in a read, their numbers could be given to another file it would then read."""
		with self._lock:
			if self._stopping:
				return
			self._stopping = True
		self._wake()
		thread, self._thread = self._thread, None
		if thread is None:
			self._closeOwn()
		else:
			thread.join(1.0)
		# Only this side writes to it, and the thread wakes at its closing as it does at a write.
		try:
			os.close(self._wakeWrite)
		except OSError:
			pass

	def _wake(self) -> None:
		try:
			os.write(self._wakeWrite, b"x")
		except OSError:
			pass

	def _closeOwn(self) -> None:
		"""Close what the thread reads: the devices and the wake pipe's read end."""
		for dev in self._devices.values():
			try:
				os.close(dev.fd)
			except OSError:
				pass
		self._devices.clear()
		try:
			os.close(self._wakeRead)
		except OSError:
			pass

	def _openDevice(self, nodeName: str) -> _OpenController | None:
		path = f"{_DEV_INPUT}/{nodeName}"
		fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
		try:
			absBuf = bytearray(8)
			fcntl.ioctl(fd, _eviocgbit(EV_ABS, len(absBuf)), absBuf, True)
			absMask = int.from_bytes(absBuf, "little")
			axisRanges: dict[int, tuple[int, int]] = {}
			for code in CONTROLLER_AXES:
				if absMask & (1 << code):
					info = bytearray(_INPUT_ABSINFO.size)
					fcntl.ioctl(fd, _eviocgabs(code), info, True)
					_val, lo, hi, *_rest = _INPUT_ABSINFO.unpack(info)
					axisRanges[code] = (lo, hi)
		except Exception:
			os.close(fd)
			raise
		return _OpenController(fd=fd, tracker=ControllerTracker(axisRanges=axisRanges))

	def _rescan(self) -> None:
		present: set[str] = set()
		try:
			entries = sorted(os.listdir(_DEV_INPUT))
		except OSError:
			return
		for name in entries:
			if not name.startswith("event"):
				continue
			eventDir = Path(_SYS_CLASS_INPUT) / name
			try:
				capsDir = eventDir / "device" / "capabilities"
				evMask = parseSysfsBitmask((capsDir / "ev").read_text())
				keyMask = parseSysfsBitmask((capsDir / "key").read_text())
			except OSError:
				continue
			if not isControllerDescription(evMask, keyMask, _sysfsSeat(eventDir)):
				continue
			present.add(name)
			if name in self._devices:
				continue
			try:
				dev = self._openDevice(name)
			except OSError as e:
				if name not in self._openFailed:
					self._openFailed.add(name)
					log.debug(f"Cannot watch game controller {name} directly: {e}")
				continue
			if dev is not None:
				self._openFailed.discard(name)
				self._devices[name] = dev
		for gone in [n for n in self._devices if n not in present]:
			dev = self._devices.pop(gone)
			try:
				os.close(dev.fd)
			except OSError:
				pass
		self._openFailed.intersection_update(present)

	def _readDevice(self, name: str, dev: _OpenController, mode: int, deadZone: int) -> bool:
		events: list[tuple[int, int, int]] = []
		evSize = _INPUT_EVENT.size
		alive = True
		for _ in range(16):
			try:
				chunk = os.read(dev.fd, evSize * 64)
			except BlockingIOError:
				break
			except OSError:
				alive = False
				break
			if not chunk:
				alive = False
				break
			usable = (len(chunk) // evSize) * evSize
			for offset in range(0, usable, evSize):
				_sec, _usec, kind, code, value = _INPUT_EVENT.unpack_from(chunk, offset)
				events.append((kind, code, value))
		if events and dev.tracker.process(events, mode, deadZone):
			onControllerInput()
		return alive

	def _run(self) -> None:
		try:
			self._watch()
		finally:
			self._closeOwn()

	def _watch(self) -> None:
		nextScan = 0.0
		while True:
			with self._lock:
				if self._stopping:
					break
				mode, deadZone = self._mode, self._deadZone
			now = time.monotonic()
			if now >= nextScan:
				self._rescan()
				nextScan = now + _RESCAN_INTERVAL_S
			poller = select.poll()
			poller.register(self._wakeRead, select.POLLIN)
			byFd: dict[int, str] = {}
			for name, dev in self._devices.items():
				byFd[dev.fd] = name
				poller.register(dev.fd, select.POLLIN)
			timeoutMs = max(1, int((nextScan - time.monotonic()) * 1000))
			try:
				ready = poller.poll(timeoutMs)
			except OSError:
				continue
			for fd, mask in ready:
				if fd == self._wakeRead:
					try:
						while os.read(self._wakeRead, 256):
							pass
					except BlockingIOError:
						pass
					continue
				name = byFd.get(fd)
				if name is None or name not in self._devices:
					continue
				dev = self._devices[name]
				alive = True
				if mask & select.POLLIN:
					alive = self._readDevice(name, dev, mode, deadZone)
				if not alive or (mask & (select.POLLERR | select.POLLHUP | select.POLLNVAL)):
					self._devices.pop(name, None)
					try:
						os.close(dev.fd)
					except OSError:
						pass


def _cancelSpeechOnMainThread() -> None:
	import api
	import speech

	focus = api.getFocusObject()
	if focus is not None and getattr(focus, "sleepMode", False) is getattr(focus, "SLEEP_FULL", object()):
		return
	speech.cancelSpeech()


def onControllerInput() -> None:
	"""Queue speech cancellation on NVDA's main thread after game controller input."""
	import queueHandler

	global _lastInterruptAt
	now = time.monotonic()
	with _interruptLock:
		if now - _lastInterruptAt < _DEBOUNCE_S:
			return
		_lastInterruptAt = now
	queueHandler.queueFunction(queueHandler.eventQueue, _cancelSpeechOnMainThread, _immediate=True)


def _configuredSettings() -> tuple[int, int]:
	import config

	try:
		kbd = config.conf["keyboard"]
		modeName = kbd["controllerSpeechInterrupt"]
		deadZone = int(kbd["controllerDeadZone"])
	except Exception:  # noqa: BLE001
		return keydClient.CONTROLLER_OFF, 25
	return MODES.get(modeName, keydClient.CONTROLLER_OFF), max(5, min(90, deadZone))


def syncConfiguration(source: KeySource | None) -> None:
	"""Sync controller speech-interruption settings to ``linda-keyd`` and the fallback watcher."""
	global _lastSynced, _failedSync, _retrySyncAt
	mode, deadZone = _configuredSettings()
	sourceWatching = bool(source is not None and getattr(source, "isWatchingControllers", False))
	state = (mode, deadZone, sourceWatching)
	with _syncLock:
		if state == _lastSynced:
			return
		now = time.monotonic()
		if state == _failedSync and now < _retrySyncAt:
			return
		# Kept once it is applied, so that settings that failed to apply, as when no descriptor was free
		# for the fallback watcher, are tried again rather than taken for applied.
		_lastSynced = None
		try:
			_applySettings(source, mode, deadZone, sourceWatching)
		except (OSError, RuntimeError):
			if state != _failedSync:
				log.warning("Cannot apply the game controller settings; trying again", exc_info=True)
			_failedSync = state
			_retrySyncAt = now + _SYNC_RETRY_S
			return
		_lastSynced = state
		_failedSync = None


def _applySettings(source: KeySource | None, mode: int, deadZone: int, sourceWatching: bool) -> None:
	global _fallback
	if source is not None and (setCtrl := getattr(source, "setControllerInterrupt", None)) is not None:
		setCtrl(mode, deadZone)
	wantFallback = mode != keydClient.CONTROLLER_OFF and not sourceWatching
	if wantFallback:
		if _fallback is None:
			watcher = _FallbackWatcher(mode, deadZone)
			try:
				watcher.start()
			except BaseException:
				watcher.stop()
				raise
			_fallback = watcher
		else:
			_fallback.configure(mode, deadZone)
	elif _fallback is not None:
		_fallback.stop()
		_fallback = None


def stop() -> None:
	"""Stop the fallback controller watcher when key input shuts down."""
	global _fallback, _lastSynced, _failedSync
	with _syncLock:
		_lastSynced = _failedSync = None
		if _fallback is not None:
			_fallback.stop()
			_fallback = None
