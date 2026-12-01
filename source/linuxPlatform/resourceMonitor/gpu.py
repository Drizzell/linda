# A part of Linda (NVDA for Linux)
# Covered by the GNU General Public License, version 2 or later (see copying.txt).
# Inspired by and modeled after the Resource Monitor add-on for NVDA
# (https://github.com/kefaslungu/resourceMonitor) by Alex Hall, Joseph Lee, Kefas Lungu,
# Beqa Gozalishvili, Tuukka Ojala, Ethin Probst, Kevin Derome, Wencong, Jonathan Rodriguez,
# and other NVDA contributors (GPL).

"""Linux GPU telemetry providers (AMD/Intel/Nouveau DRM sysfs and NVIDIA nvidia-smi).

Native Linux DRM sysfs reads work across AMD (amdgpu), Intel (i915/xe), and Nouveau
without spawning external processes. Proprietary NVIDIA GPUs are queried via
``nvidia-smi`` outside secure mode.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from .formatting import formatPercent, formatSize, formatTemperature, tr

_DRM_CARD_RE = re.compile(r"^card(\d+)$")
_PREFERRED_GPU_TEMP_LABELS: tuple[str, ...] = ("edge", "junction", "gpu", "composite")
_DRIVER_DISPLAY_NAMES: dict[str, str] = {
	"amdgpu": "AMD",
	"i915": "Intel",
	"xe": "Intel",
	"nouveau": "NVIDIA",
}
_NVIDIA_SMI_FALLBACK_PATHS: tuple[str, ...] = (
	"/usr/bin/nvidia-smi",
	"/run/current-system/sw/bin/nvidia-smi",
	"/usr/local/bin/nvidia-smi",
)


@dataclass(frozen=True)
class GpuTelemetry:
	"""Normalized telemetry for a single GPU."""

	name: str | None = None
	utilization: float | None = None
	temperatureCelsius: float | None = None
	memoryUsedBytes: int | None = None
	memoryTotalBytes: int | None = None


def isSecureMode() -> bool:
	"""Whether Linda is running in secure mode or on a display manager greeter."""
	with contextlib.suppress(ImportError, AttributeError):
		import globalVars

		if getattr(globalVars.appArgs, "secure", False):
			return True
	with contextlib.suppress(ImportError, AttributeError):
		from utils.security import isRunningOnSecureDesktop

		if isRunningOnSecureDesktop():
			return True
	return False


def _readText(path: str) -> str | None:
	try:
		with open(path, encoding="utf-8", errors="replace") as f:
			return f.read().strip()
	except OSError:
		return None


def _parseInt(raw: str | None) -> int | None:
	if not raw:
		return None
	try:
		return int(raw)
	except ValueError:
		return None


def _parseFloat(raw: str | None) -> float | None:
	if not raw:
		return None
	cleaned = raw.strip()
	if not cleaned or cleaned.startswith("[") or cleaned.casefold() in ("n/a", "not supported"):
		return None
	try:
		return float(cleaned)
	except ValueError:
		return None


def _readDeviceHwmonTemp(deviceDir: str) -> float | None:
	hwmonRoot = os.path.join(deviceDir, "hwmon")
	if not os.path.isdir(hwmonRoot):
		return None
	try:
		hwmonEntries = sorted(os.listdir(hwmonRoot))
	except OSError:
		return None
	byLabel: dict[str, float] = {}
	fallback: float | None = None
	for entry in hwmonEntries:
		hwmonDir = os.path.join(hwmonRoot, entry)
		try:
			files = sorted(os.listdir(hwmonDir))
		except OSError:
			continue
		for name in files:
			if not (name.startswith("temp") and name.endswith("_input")):
				continue
			milli = _parseInt(_readText(os.path.join(hwmonDir, name)))
			if milli is None:
				continue
			celsius = milli / 1000.0
			if not (-40.0 <= celsius <= 150.0):
				continue
			if fallback is None:
				fallback = celsius
			label = _readText(os.path.join(hwmonDir, name.removesuffix("_input") + "_label"))
			if label:
				byLabel[label.casefold()] = celsius
	for wanted in _PREFERRED_GPU_TEMP_LABELS:
		if wanted in byLabel:
			return byLabel[wanted]
	return fallback


def _readDriverName(deviceDir: str) -> str | None:
	driverLink = os.path.join(deviceDir, "driver")
	if not os.path.exists(driverLink):
		return None
	return os.path.basename(os.path.realpath(driverLink))


class BaseGpuProvider:
	"""Base class for Linux GPU telemetry providers."""

	def collect(self) -> list[GpuTelemetry]:
		raise NotImplementedError


class DrmSysfsGpuProvider(BaseGpuProvider):
	"""Reads GPU usage, VRAM, and temperature directly from ``/sys/class/drm``."""

	def __init__(self, drmRoot: str = "/sys/class/drm", *, skipNvidia: bool = True) -> None:
		self._drmRoot = drmRoot
		self._skipNvidia = skipNvidia

	def collect(self) -> list[GpuTelemetry]:
		if not os.path.isdir(self._drmRoot):
			return []
		try:
			entries = os.listdir(self._drmRoot)
		except OSError:
			return []
		cards: list[tuple[int, str]] = []
		for entry in entries:
			match = _DRM_CARD_RE.match(entry)
			if match:
				cards.append((int(match.group(1)), entry))
		cards.sort(key=lambda item: item[0])
		items: list[GpuTelemetry] = []
		for _index, cardName in cards:
			telemetry = self._readCard(os.path.join(self._drmRoot, cardName, "device"))
			if telemetry is not None:
				items.append(telemetry)
		return items

	def _readCard(self, deviceDir: str) -> GpuTelemetry | None:
		if not os.path.isdir(deviceDir):
			return None
		driver = _readDriverName(deviceDir)
		if self._skipNvidia and driver == "nvidia":
			return None
		busyRaw = _parseFloat(_readText(os.path.join(deviceDir, "gpu_busy_percent")))
		utilization = max(0.0, min(100.0, busyRaw)) if busyRaw is not None else None
		temperature = _readDeviceHwmonTemp(deviceDir)
		vramUsed = _parseInt(_readText(os.path.join(deviceDir, "mem_info_vram_used")))
		vramTotal = _parseInt(_readText(os.path.join(deviceDir, "mem_info_vram_total")))
		if vramTotal is not None and vramTotal <= 0:
			vramUsed = None
			vramTotal = None
		if utilization is None and temperature is None and vramTotal is None:
			return None
		productName = _readText(os.path.join(deviceDir, "product_name"))
		name = productName or _DRIVER_DISPLAY_NAMES.get(driver or "")
		return GpuTelemetry(
			name=name,
			utilization=utilization,
			temperatureCelsius=temperature,
			memoryUsedBytes=vramUsed,
			memoryTotalBytes=vramTotal,
		)


class NvidiaGpuProvider(BaseGpuProvider):
	"""Queries proprietary NVIDIA GPUs through ``nvidia-smi`` outside secure mode."""

	def __init__(
		self,
		nvidiaSmiPath: str | None = None,
		*,
		runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
		secureCheck: Callable[[], bool] = isSecureMode,
	) -> None:
		self._nvidiaSmiPath = nvidiaSmiPath
		self._pathResolved = nvidiaSmiPath is not None
		self._runner = runner
		self._secureCheck = secureCheck

	def _findNvidiaSmi(self) -> str | None:
		found = shutil.which("nvidia-smi")
		if found and os.path.isfile(found):
			return found
		for candidate in _NVIDIA_SMI_FALLBACK_PATHS:
			if os.path.isfile(candidate):
				return candidate
		return None

	def collect(self) -> list[GpuTelemetry]:
		if self._secureCheck():
			return []
		if not self._pathResolved:
			self._nvidiaSmiPath = self._findNvidiaSmi()
			self._pathResolved = True
		if not self._nvidiaSmiPath:
			return []
		try:
			result = self._runner(
				[
					self._nvidiaSmiPath,
					"--query-gpu=name,utilization.gpu,temperature.gpu,memory.used,memory.total",
					"--format=csv,noheader,nounits",
				],
				capture_output=True,
				text=True,
				timeout=5,
				check=True,
			)
		except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
			return []
		items: list[GpuTelemetry] = []
		for rawLine in result.stdout.splitlines():
			parsed = self._parseLine(rawLine)
			if parsed is not None:
				items.append(parsed)
		return items

	@staticmethod
	def _parseLine(rawLine: str) -> GpuTelemetry | None:
		line = rawLine.strip()
		if not line:
			return None
		fields = [part.strip() for part in line.split(",")]
		if len(fields) < 5:
			return None
		name = fields[0] or "NVIDIA"
		utilization = _parseFloat(fields[1])
		temperature = _parseFloat(fields[2])
		memUsedMib = _parseFloat(fields[3])
		memTotalMib = _parseFloat(fields[4])
		memUsedBytes = int(memUsedMib * 1024 * 1024) if memUsedMib is not None else None
		memTotalBytes = (
			int(memTotalMib * 1024 * 1024) if memTotalMib is not None and memTotalMib > 0 else None
		)
		if utilization is None and temperature is None and memTotalBytes is None:
			return None
		return GpuTelemetry(
			name=name,
			utilization=utilization,
			temperatureCelsius=temperature,
			memoryUsedBytes=memUsedBytes,
			memoryTotalBytes=memTotalBytes,
		)


def defaultGpuProviders() -> list[BaseGpuProvider]:
	"""Return the default Linux GPU providers (native DRM sysfs + NVIDIA nvidia-smi)."""
	return [DrmSysfsGpuProvider(), NvidiaGpuProvider()]


def collectGpuTelemetry(providers: Sequence[BaseGpuProvider] | None = None) -> list[GpuTelemetry]:
	"""Collect telemetry from all available Linux GPU providers."""
	activeProviders = providers if providers is not None else defaultGpuProviders()
	items: list[GpuTelemetry] = []
	for provider in activeProviders:
		items.extend(provider.collect())
	return items


def _gpuLabel(index: int, name: str | None) -> str:
	if name:
		# Translators: Label identifying a numbered GPU with its vendor or model name.
		return tr("GPU {gpuNumber} ({gpuName})").format(gpuNumber=index, gpuName=name)
	# Translators: Label identifying a numbered GPU.
	return tr("GPU {gpuNumber}").format(gpuNumber=index)


def formatGpuInfoReport(items: Sequence[GpuTelemetry], tempUnit: str | None = None) -> str:
	"""Format GPU utilization and temperature information."""
	parts: list[str] = []
	for index, item in enumerate(items, start=1):
		metrics: list[str] = []
		if item.utilization is not None:
			# Translators: GPU utilization percentage (example: usage 25%).
			metrics.append(tr("usage {usage}").format(usage=formatPercent(item.utilization)))
		if item.temperatureCelsius is not None:
			tempText = formatTemperature(item.temperatureCelsius, tempUnit)
			# Translators: GPU temperature reading (example: temp 48 degrees Celsius).
			metrics.append(tr("temp {temperature}").format(temperature=tempText))
		if not metrics:
			continue
		parts.append(f"{_gpuLabel(index, item.name)}: {', '.join(metrics)}.")
	if not parts:
		# Translators: Reported when no GPU usage or temperature data is available.
		return tr("No GPU information available.")
	return " ".join(parts)


def formatGpuMemoryReport(items: Sequence[GpuTelemetry], sizeStyle: str | None = None) -> str:
	"""Format GPU memory (VRAM) usage information."""
	parts: list[str] = []
	for index, item in enumerate(items, start=1):
		if item.memoryUsedBytes is None or item.memoryTotalBytes is None or item.memoryTotalBytes <= 0:
			continue
		percent = max(0.0, min(100.0, item.memoryUsedBytes / item.memoryTotalBytes * 100.0))
		# Translators: GPU memory usage (example: GPU 1 (AMD): 2.00 GB of 8.00 GB used (25%).).
		parts.append(
			tr("{label}: {used} of {total} used ({percent}).").format(
				label=_gpuLabel(index, item.name),
				used=formatSize(item.memoryUsedBytes, sizeStyle),
				total=formatSize(item.memoryTotalBytes, sizeStyle),
				percent=formatPercent(percent),
			)
		)
	if not parts:
		# Translators: Reported when no GPU memory (VRAM) data is available.
		return tr("No GPU memory information available.")
	return " ".join(parts)
