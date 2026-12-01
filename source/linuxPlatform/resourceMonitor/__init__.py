# A part of Linda (NVDA for Linux)
# Covered by the GNU General Public License, version 2 or later.
# See copying.txt for full license terms.
#
# Attribution:
# Linda's built-in Resource Monitor is a native Linux reimplementation inspired by and
# modeled after the Resource Monitor add-on for NVDA (https://github.com/kefaslungu/resourceMonitor),
# created and maintained by Alex Hall, Joseph Lee, Kefas Lungu, Beqa Gozalishvili, Tuukka Ojala,
# Ethin Probst, Kevin Derome, Wencong, Jonathan Rodriguez, and other NVDA contributors
# (released under the GNU General Public License).
# Its command layer (NVDA+Shift+E), shortcuts, settings layout, and reporting conventions
# originate from that add-on; the Linux telemetry backends (kernel /proc and /sys interfaces,
# DRM sysfs, and NetworkManager/iwd D-Bus) are implemented natively for Linda.

"""Linux Resource Monitor built directly into Linda.

Provides the Resource Monitor command layer (NVDA+Shift+E) and individual resource
reporting commands (overall summary, CPU with load averages and temperature, RAM and
swap, mounted filesystems, Wi-Fi status and live notifications, Linux OS and desktop
session info, monotonic uptime, and multi-vendor GPU/VRAM telemetry).

Origin and attribution:
	Inspired by and modeled after the Resource Monitor add-on for NVDA
	(https://github.com/kefaslungu/resourceMonitor), by Alex Hall, Joseph Lee, Kefas Lungu,
	Beqa Gozalishvili, Tuukka Ojala, Ethin Probst, Kevin Derome, Wencong, Jonathan Rodriguez,
	and other NVDA contributors (GPL). The telemetry collection in this package is implemented
	natively for Linux and distributed under Linda's license (GPL v2 or later; see copying.txt).

This module intentionally avoids importing wx so non-GUI callers and unit tests never
pull in GTK. The settings panel controls live in ``linuxPlatform.resourceMonitor.gui``.
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable

from logHandler import log

from .formatting import (
	DEFAULT_SIZE_UNIT,
	DEFAULT_TEMP_UNIT,
	formatPercent,
	formatSize,
	formatTemperature,
	formatUptime,
	getConfigValue,
	tr,
)
from .gpu import (
	BaseGpuProvider,
	DrmSysfsGpuProvider,
	GpuTelemetry,
	NvidiaGpuProvider,
	collectGpuTelemetry,
	defaultGpuProviders,
	formatGpuInfoReport,
	formatGpuMemoryReport,
	isSecureMode,
)
from .network import (
	WifiConnection,
	WifiSnapshot,
	decodeNmSecurity,
	decodeSsid,
	formatWifiStatus,
	notifyWifiEvent,
	queryKernelWifi,
	queryWifiStatus,
	rssiToPercent,
	startMonitor,
	stopMonitor,
)
from .system import (
	CpuSample,
	CpuSampler,
	CpuTimes,
	FilesystemUsage,
	MemoryInfo,
	MountEntry,
	formatCpuReport,
	formatMemoryReport,
	formatStorageReport,
	formatSummaryReport,
	getOsInfo,
	getUptimeReport,
	parseMountInfo,
	readCpuTemperature,
	readCpuTimes,
	readLoadAverage,
	readMemoryInfo,
	readOsRelease,
	readStorageUsage,
	readUptimeSeconds,
)

__all__ = [
	"DEFAULT_SIZE_UNIT",
	"DEFAULT_TEMP_UNIT",
	"LAYER_GESTURES",
	"BaseGpuProvider",
	"CpuSample",
	"CpuSampler",
	"CpuTimes",
	"DrmSysfsGpuProvider",
	"FilesystemUsage",
	"GpuTelemetry",
	"MemoryInfo",
	"MountEntry",
	"NvidiaGpuProvider",
	"ResourceMonitorLayerController",
	"WifiConnection",
	"WifiSnapshot",
	"activeLayerCommands",
	"activeLayerGestureIdentifiers",
	"collectGpuTelemetry",
	"controller",
	"decodeNmSecurity",
	"decodeSsid",
	"defaultGpuProviders",
	"enterLayer",
	"exitLayer",
	"formatCpuReport",
	"formatGpuInfoReport",
	"formatGpuMemoryReport",
	"formatMemoryReport",
	"formatPercent",
	"formatSize",
	"formatStorageReport",
	"formatSummaryReport",
	"formatTemperature",
	"formatUptime",
	"formatWifiStatus",
	"getCpuReport",
	"getGpuMemoryReport",
	"getGpuReport",
	"getMemoryReport",
	"getOsInfo",
	"getOsReport",
	"getStorageReport",
	"getSummaryReport",
	"getUptimeReport",
	"getUptimeReportSafe",
	"getWifiReport",
	"initialize",
	"isSecureMode",
	"notifyWifiEvent",
	"parseMountInfo",
	"queryKernelWifi",
	"queryWifiStatus",
	"readCpuTemperature",
	"readCpuTimes",
	"readLoadAverage",
	"readMemoryInfo",
	"readOsRelease",
	"readStorageUsage",
	"readUptimeSeconds",
	"reportOrCopy",
	"rssiToPercent",
	"terminate",
]

#: Layer key bindings active after pressing the layer entry command (NVDA+Shift+E).
LAYER_GESTURES: dict[str, str] = {
	"kb:space": "resourceMonitorSummary",
	"kb:c": "resourceMonitorCpu",
	"kb:m": "resourceMonitorMemory",
	"kb:d": "resourceMonitorStorage",
	"kb:w": "resourceMonitorWifi",
	"kb:o": "resourceMonitorSystem",
	"kb:u": "resourceMonitorUptime",
	"kb:g": "resourceMonitorGpu",
	"kb:shift+g": "resourceMonitorGpuMemory",
	"kb:escape": "resourceMonitorExitLayer",
}

_LAYER_ENTRY_SCRIPT = "resourceMonitorLayer"
_LAYER_EXIT_SCRIPT = "resourceMonitorExitLayer"

_cpuSampler = CpuSampler()
_gpuProviders: list[BaseGpuProvider] | None = None
_lastReports: dict[str, str] = {}
_initialized = False


def _getGpuProviders() -> list[BaseGpuProvider]:
	global _gpuProviders
	if _gpuProviders is None:
		_gpuProviders = defaultGpuProviders()
	return _gpuProviders


def getSummaryReport() -> str:
	"""Return overall RAM usage, average CPU load, and 1-minute load average."""
	memory = readMemoryInfo()
	cpu = _cpuSampler.sample()
	loadAvg = readLoadAverage()
	return formatSummaryReport(memory, cpu, loadAvg)


def getCpuReport() -> str:
	"""Return average CPU load, optional CPU temperature, load averages, and per-core usage."""
	sample = _cpuSampler.sample()
	loadAvg = readLoadAverage()
	temperature = readCpuTemperature()
	return formatCpuReport(sample, loadAvg=loadAvg, temperatureCelsius=temperature)


def getMemoryReport() -> str:
	"""Return Linux physical RAM and swap usage."""
	return formatMemoryReport(readMemoryInfo())


def getStorageReport() -> str:
	"""Return usage of mounted local, removable, and network Linux filesystems."""
	return formatStorageReport(readStorageUsage())


def getWifiReport() -> str:
	"""Return current Linux wireless network connection status."""
	return formatWifiStatus(queryWifiStatus())


def getOsReport() -> str:
	"""Return Linux distribution, CPU architecture, kernel release, and desktop session."""
	return getOsInfo()


def getUptimeReportSafe() -> str:
	"""Return monotonic Linux uptime or an error message if /proc/uptime cannot be read."""
	try:
		return getUptimeReport()
	except (OSError, ValueError, IndexError):
		# Translators: Reported when reading /proc/uptime fails.
		return tr("Failed to get the system's uptime.")


def getGpuReport() -> str:
	"""Return Linux GPU utilization and temperature across available providers."""
	try:
		items = collectGpuTelemetry(_getGpuProviders())
	except Exception:
		log.debug("Failed to collect GPU telemetry", exc_info=True)
		# Translators: Reported when collecting GPU usage or temperature fails unexpectedly.
		return tr("Failed to get GPU information.")
	return formatGpuInfoReport(items)


def getGpuMemoryReport() -> str:
	"""Return Linux GPU memory (VRAM) usage across available providers."""
	try:
		items = collectGpuTelemetry(_getGpuProviders())
	except Exception:
		log.debug("Failed to collect GPU memory telemetry", exc_info=True)
		# Translators: Reported when collecting GPU memory usage fails unexpectedly.
		return tr("Failed to get GPU memory information.")
	return formatGpuMemoryReport(items)


def _normalizedLayerMap() -> dict[str, str]:
	import inputCore

	return {
		inputCore.normalizeGestureIdentifier(identifier): scriptName
		for identifier, scriptName in LAYER_GESTURES.items()
	}


class _LayerCommands:
	"""Script provider yielded ahead of browse mode and app modules while the layer is active."""

	def __init__(self) -> None:
		self._gestureMap: dict[str, str] | None = None

	def _map(self) -> dict[str, str]:
		if self._gestureMap is None:
			self._gestureMap = _normalizedLayerMap()
		return self._gestureMap

	def scriptNameForGesture(self, gesture) -> str | None:
		gestureMap = self._map()
		for identifier in gesture.normalizedIdentifiers:
			scriptName = gestureMap.get(identifier)
			if scriptName is not None:
				return scriptName
		return None

	def getScript(self, gesture):
		import globalCommands

		scriptName = self.scriptNameForGesture(gesture)
		if scriptName is None:
			return None
		return getattr(globalCommands.commands, f"script_{scriptName}", None)


def _notifyKeyCapture() -> None:
	"""Wake linuxPlatform.inputHook's watcher when layer key capture changes."""
	with contextlib.suppress(ImportError):
		from linuxPlatform import inputHook

		inputHook.notifyCaptureChanged()


def _isLayerEntryGesture(gesture) -> bool:
	import globalCommands
	import scriptHandler

	commands = globalCommands.commands
	for cls, scriptName in scriptHandler.getGlobalMapScripts(gesture):
		if isinstance(commands, cls):
			return scriptName == _LAYER_ENTRY_SCRIPT
	script = commands.getScript(gesture)
	if script is None:
		return False
	return scriptHandler.getScriptName(script) == _LAYER_ENTRY_SCRIPT


class ResourceMonitorLayerController:
	"""State machine for the Resource Monitor command layer."""

	def __init__(self) -> None:
		self._lock = threading.RLock()
		self._isActive = False
		# 0 = inactive, 1 = single-report mode (press layer command again to lock), 2 = locked
		self._layerLevel = 0
		self._lastExecutedLayerScript: str | None = None
		self._expirationTimer: threading.Timer | None = None
		self._timerGeneration = 0
		self._layerCommands = _LayerCommands()

	@property
	def isActive(self) -> bool:
		with self._lock:
			return self._isActive

	@property
	def layerLevel(self) -> int:
		with self._lock:
			return self._layerLevel

	def activeLayerCommands(self) -> _LayerCommands | None:
		with self._lock:
			return self._layerCommands if self._isActive else None

	def _cancelTimerLocked(self) -> None:
		self._timerGeneration += 1
		if self._expirationTimer is not None:
			self._expirationTimer.cancel()
			self._expirationTimer = None

	def _scheduleExpirationLocked(self) -> None:
		self._cancelTimerLocked()
		timeoutMs = 500
		with contextlib.suppress(ImportError, KeyError, AttributeError, TypeError):
			import config

			if config.conf is not None:
				timeoutMs = int(config.conf["keyboard"]["multiPressTimeout"])
		# Add a small grace margin so a second press right at multiPressTimeout is still caught.
		delaySec = max(0.05, timeoutMs / 1000.0 + 0.05)
		generation = self._timerGeneration
		timer = threading.Timer(delaySec, self._onTimerExpired, args=(generation,))
		timer.daemon = True
		self._expirationTimer = timer
		timer.start()

	def _onTimerExpired(self, generation: int) -> None:
		with self._lock:
			changed = generation == self._timerGeneration and self._isActive and self._finishLocked()
		if changed:
			_notifyKeyCapture()

	def _finishLocked(self) -> bool:
		wasActive = self._isActive
		self._isActive = False
		self._layerLevel = 0
		self._lastExecutedLayerScript = None
		self._cancelTimerLocked()
		return wasActive

	def finishLayer(self) -> None:
		"""Deactivate the command layer without playing a tone."""
		with self._lock:
			changed = self._finishLocked()
		if changed:
			_notifyKeyCapture()

	def enterLayer(self) -> None:
		"""Enter (or escalate to locked) the Resource Monitor command layer."""
		import braille
		import tones

		with self._lock:
			if self._isActive and self._layerLevel == 2:
				return
			wasActive = self._isActive
			lockOnFirst = bool(getConfigValue("lockLayerOnFirstPress", True))
			self._isActive = True
			self._layerLevel = 2 if lockOnFirst else min(2, self._layerLevel + 1)
			self._lastExecutedLayerScript = None
			self._cancelTimerLocked()
			level = self._layerLevel
		if not wasActive:
			_notifyKeyCapture()
		tones.beep(100 * level, 10)
		if braille.handler:
			# Translators: Shown on a braille display when entering the Resource Monitor command layer.
			braille.handler.message(tr("Resource Monitor"))

	def exitLayer(self, *, playTone: bool = True) -> None:
		"""Exit the Resource Monitor command layer, optionally playing the exit tone."""
		self.finishLayer()
		if playTone:
			import tones

			tones.beep(120, 100)

	def decideExecuteGesture(self, gesture) -> bool:
		"""Handle layer lifetime transitions before NVDA resolves a gesture's script."""
		if gesture.isModifier:
			return True
		deactivated = False
		with self._lock:
			if not self._isActive:
				return True
			with contextlib.suppress(ImportError):
				from winAPI.sessionTracking import isLockScreenModeActive

				if isLockScreenModeActive():
					deactivated = self._finishLocked()
			if not deactivated:
				layerScript = self._layerCommands.scriptNameForGesture(gesture)
				if layerScript == _LAYER_EXIT_SCRIPT:
					return True
				if layerScript is not None:
					if self._layerLevel == 2:
						return True
					if (
						self._lastExecutedLayerScript is not None
						and self._lastExecutedLayerScript != layerScript
					):
						deactivated = self._finishLocked()
					else:
						self._lastExecutedLayerScript = layerScript
						self._scheduleExpirationLocked()
						return True
				elif _isLayerEntryGesture(gesture):
					return True
				else:
					deactivated = self._finishLocked()
		if deactivated:
			_notifyKeyCapture()
		return True


controller = ResourceMonitorLayerController()


def activeLayerCommands() -> _LayerCommands | None:
	"""Return the active layer script provider, or ``None`` when the layer is inactive."""
	return controller.activeLayerCommands()


def activeLayerGestureIdentifiers() -> tuple[str, ...]:
	"""Return gesture identifiers active in the command layer, or ``()`` when inactive."""
	return tuple(LAYER_GESTURES) if controller.isActive else ()


def enterLayer() -> None:
	"""Enter the Resource Monitor command layer."""
	controller.enterLayer()


def exitLayer() -> None:
	"""Exit the Resource Monitor command layer with exit tone."""
	controller.exitLayer(playTone=True)


def reportOrCopy(scriptKey: str, producer: Callable[[], str]) -> None:
	"""Announce a resource report on first press, or copy it to the clipboard on repeat press."""
	import api
	import scriptHandler
	import ui

	if scriptHandler.getLastScriptRepeatCount() == 0:
		info = producer()
		_lastReports[scriptKey] = info
		ui.message(info)
		return
	if isSecureMode():
		from gui import blockAction

		ui.message(blockAction.Context.SECURE_MODE.translatedMessage)
		return
	info = _lastReports.get(scriptKey)
	if info is None:
		info = producer()
		_lastReports[scriptKey] = info
	api.copyToClip(info, notify=True)
	if controller.layerLevel == 1:
		controller.finishLayer()


def _onSessionLockStateChanged(isNowLocked: bool) -> None:
	if isNowLocked:
		controller.finishLayer()


def initialize() -> None:
	"""Initialize Linux Resource Monitor: prime CPU baseline, hook layer decider, start Wi-Fi monitor."""
	global _initialized
	if _initialized:
		return
	import inputCore
	from utils import security

	_cpuSampler.prime()
	inputCore.decide_executeGesture.register(controller.decideExecuteGesture)
	security.post_sessionLockStateChanged.register(_onSessionLockStateChanged)
	startMonitor()
	_initialized = True


def terminate() -> None:
	"""Stop Linux Resource Monitor cleanly."""
	global _initialized, _gpuProviders
	if not _initialized:
		return
	import inputCore
	from utils import security

	_initialized = False
	stopMonitor()
	inputCore.decide_executeGesture.unregister(controller.decideExecuteGesture)
	security.post_sessionLockStateChanged.unregister(_onSessionLockStateChanged)
	controller.finishLayer()
	_lastReports.clear()
	_gpuProviders = None
