# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2025 NV Access Limited, Derek Riemer, Cyrille Bougot
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Crash stats helpers."""

import json
import os
import time
from dataclasses import asdict, dataclass

import globalVars
import NVDAState
from logHandler import log


@dataclass(frozen=True)
class CrashStats:
	fileName: str = "nvda_crash_stats.txt"
	timeout: int = 120
	maxCount: int = 3

	@property
	def crashStatsPath(self) -> str | None:
		if globalVars.appArgs.logFileName is None:
			return None
		return os.path.join(os.path.dirname(globalVars.appArgs.logFileName), self.fileName)


CRASH_STATS = CrashStats()


@dataclass
class CrashEvent:
	timestamp: float
	version: str
	installType: str

	def json(self) -> str:
		return json.dumps(asdict(self), separators=(",", ":"))

	@staticmethod
	def from_line(line: str) -> "CrashEvent | None":
		if not line:
			return None
		try:
			data = json.loads(line)
		except json.JSONDecodeError:
			return None
		if not isinstance(data, dict):
			return None
		try:
			timestamp = float(data["timestamp"])
			version = data["version"]
			installType = data["installType"]
		except (KeyError, TypeError, ValueError):
			return None
		if not isinstance(version, str) or not version:
			return None
		if not isinstance(installType, str) or not installType:
			return None
		return CrashEvent(timestamp=timestamp, version=version, installType=installType)


def _getCurrentCrashFingerprint() -> tuple[str, str]:
	try:
		import buildVersion

		version = buildVersion.version
	except Exception:  # noqa: BLE001
		log.debugWarning("Failed to determine NVDA version for crash stats", exc_info=True)
		version = "unknown"

	installType = "unknown"
	try:
		import config
	except Exception:  # noqa: BLE001
		log.debugWarning("Failed to import config for crash stats", exc_info=True)
	else:
		try:
			if config.isInstalledCopy():
				installType = "installed"
			else:
				installType = "portable"
		except Exception:  # noqa: BLE001
			log.debugWarning("Failed to determine install type for crash stats", exc_info=True)

	return version, installType


def _buildCrashEvent(timestamp: float, version: str, installType: str) -> CrashEvent:
	return CrashEvent(timestamp=float(timestamp), version=version, installType=installType)


def _writeCrashStats(path: str, events: list[CrashEvent]) -> None:
	if not NVDAState.shouldWriteToDisk():
		log.debugWarning("Not writing crash stats, as shouldWriteToDisk returned False.")
		return
	try:
		with open(path, "w", encoding="utf-8") as f:
			f.writelines(f"{event.json()}\n" for event in events)
	except OSError:
		log.debugWarning("Failed to update crash stats file", exc_info=True)


def loadRecentCrashTimestamps(now: float) -> list[float]:
	path = CRASH_STATS.crashStatsPath
	if path is None or not os.path.exists(path):
		return []
	try:
		with open(path, "r", encoding="utf-8") as f:
			lines = f.readlines()
	except FileNotFoundError:
		return []
	except OSError:
		log.debugWarning("Failed to read crash stats file", exc_info=True)
		return []

	recentCrashes: list[float] = []
	eventsToRetain: list[CrashEvent] = []
	needsRewrite = False
	currentVersion, currentInstallType = _getCurrentCrashFingerprint()
	for line in lines:
		event = CrashEvent.from_line(line.strip())
		if event is None:
			needsRewrite = True
			continue
		timestamp = event.timestamp
		if now - timestamp <= CRASH_STATS.timeout:
			eventsToRetain.append(event)
			if event.version == currentVersion and event.installType == currentInstallType:
				recentCrashes.append(timestamp)
		else:
			needsRewrite = True

	if needsRewrite:
		_writeCrashStats(path, eventsToRetain)

	return recentCrashes


def _recordCrashTimestamp() -> None:
	if not NVDAState.shouldWriteToDisk():
		log.debugWarning("Not recording crash timestamp, as shouldWriteToDisk returned False.")
		return
	path = CRASH_STATS.crashStatsPath
	if path is None:
		log.debugWarning(
			"Not recording crash timestamp, as crashStatsPath is None (logFileName is probably None).",
		)
		return
	version, installType = _getCurrentCrashFingerprint()
	try:
		with open(path, "a", encoding="utf-8") as f:
			event = _buildCrashEvent(time.time(), version, installType)
			f.write(f"{event.json()}\n")
	except OSError:
		log.debugWarning("Failed to append crash stats", exc_info=True)
