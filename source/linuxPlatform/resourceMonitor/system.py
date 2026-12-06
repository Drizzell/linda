# A part of Linda (NVDA for Linux)
# Covered by the GNU General Public License, version 2 or later (see copying.txt).
# Follows the design of the Resource Monitor add-on for NVDA
# (https://github.com/kefaslungu/resourceMonitor, GPL) by Alex Hall, Joseph Lee,
# Kefas Lungu, Beqa Gozalishvili, Tuukka Ojala, Ethin Probst, Kevin Derome, Wencong,
# Jonathan Rodriguez, and other NVDA contributors.

"""Linux system resource readers using /proc, /sys, /etc/os-release, and statvfs.

Reads native Linux kernel interfaces directly (no psutil or Windows APIs):
- CPU utilization, per-core load, load averages, and hwmon/thermal CPU temperature
- Physical RAM (using Linux MemAvailable semantics) and Swap
- Mounted local, removable, and network filesystems from /proc/self/mountinfo
- Linux distribution (/etc/os-release), kernel, architecture, and desktop session
- Monotonic system uptime from /proc/uptime
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from .formatting import formatPercent, formatSize, formatTemperature, formatUptime, tr

#: Virtual, pseudo, and container-plumbing filesystem types excluded from storage reports.
PSEUDO_FSTYPES: frozenset[str] = frozenset(
	{
		"autofs",
		"binfmt_misc",
		"bpf",
		"cgroup",
		"cgroup2",
		"configfs",
		"debugfs",
		"devpts",
		"devtmpfs",
		"efivarfs",
		"fuse.doc",
		"fuse.gvfsd-fuse",
		"fuse.lxcfs",
		"fuse.portal",
		"fuse.revokefs-fuse",
		"fusectl",
		"hugetlbfs",
		"mqueue",
		"nfsd",
		"nsfs",
		"overlay",
		"proc",
		"pstore",
		"ramfs",
		"rpc_pipefs",
		"securityfs",
		"selinuxfs",
		"squashfs",
		"sunrpc",
		"sysfs",
		"tmpfs",
		"tracefs",
	}
)

#: Network filesystem types reported as network mounts.
NETWORK_FSTYPES: frozenset[str] = frozenset(
	{
		"9p",
		"afs",
		"ceph",
		"cifs",
		"davfs",
		"fuse.curlftpfs",
		"fuse.rclone",
		"fuse.s3fs",
		"fuse.sshfs",
		"glusterfs",
		"lustre",
		"ncpfs",
		"nfs",
		"nfs4",
		"smb3",
		"smbfs",
		"sshfs",
		"virtiofs",
	}
)

#: Mountpoint prefixes representing system plumbing or container internals rather than user storage.
_IGNORED_MOUNT_PREFIXES: tuple[str, ...] = (
	"/dev/",
	"/proc/",
	"/run/docker/",
	"/snap/",
	"/sys/",
	"/var/lib/containerd",
	"/var/lib/containers",
	"/var/lib/docker",
	"/.vm",
)

_OCTAL_ESCAPE = re.compile(r"\\([0-7]{3})")
_NVME_OR_MMC_PART = re.compile(r"^((?:nvme\d+n\d+|mmcblk\d+))p\d+$")
_SIMPLE_DISK_PART = re.compile(r"^([a-z]+)\d+$")

#: Ordered hwmon driver preferences for CPU package temperature.
_CPU_HWMON_DRIVERS: tuple[tuple[str, tuple[str, ...]], ...] = (
	("k10temp", ("tdie", "tctl")),
	("zenpower", ("tdie", "tctl")),
	("coretemp", ("package id 0",)),
	("cpu_thermal", ()),
	("soc_thermal", ()),
	("thinkpad", ("cpu",)),
	("dell_smm", ("cpu",)),
	("acpitz", ()),
)
_CPU_THERMAL_ZONE_TYPES: tuple[str, ...] = (
	"x86_pkg_temp",
	"cpu-thermal",
	"soc-thermal",
	"TCPU",
)


@dataclass(frozen=True)
class CpuTimes:
	"""Cumulative jiffy counters from one line of /proc/stat."""

	total: int
	idle: int


@dataclass(frozen=True)
class CpuSample:
	"""Computed CPU utilization snapshot."""

	averagePercent: float
	perCorePercents: tuple[float, ...]


@dataclass(frozen=True)
class MemoryInfo:
	"""Linux physical RAM and swap figures in bytes."""

	ramTotal: int
	ramUsed: int
	ramAvailable: int
	swapTotal: int
	swapUsed: int

	@property
	def ramPercent(self) -> float:
		return (self.ramUsed / self.ramTotal * 100.0) if self.ramTotal > 0 else 0.0

	@property
	def swapPercent(self) -> float:
		return (self.swapUsed / self.swapTotal * 100.0) if self.swapTotal > 0 else 0.0


@dataclass(frozen=True)
class MountEntry:
	"""One parsed entry from /proc/self/mountinfo."""

	mountPoint: str
	fstype: str
	source: str
	options: str


@dataclass(frozen=True)
class FilesystemUsage:
	"""Usage statistics for one mounted Linux filesystem."""

	mountPoint: str
	fstype: str
	kind: str  # "local", "removable", or "network"
	totalBytes: int | None
	usedBytes: int | None
	percent: float | None
	available: bool = True


def _parseCpuLine(line: str) -> CpuTimes | None:
	parts = line.split()
	if len(parts) < 5:
		return None
	try:
		# Linux /proc/stat fields: user, nice, system, idle, iowait, irq, softirq, steal.
		# guest and guest_nice (fields 9 and 10) are already accounted in user and nice.
		values = [int(v) for v in parts[1:9]]
	except ValueError:
		return None
	idle = values[3] + (values[4] if len(values) > 4 else 0)
	return CpuTimes(total=sum(values), idle=idle)


def readCpuTimes(procStatPath: str = "/proc/stat") -> tuple[CpuTimes, dict[int, CpuTimes]]:
	"""Read aggregate and per-CPU cumulative counters from ``/proc/stat``."""
	aggregate: CpuTimes | None = None
	perCore: dict[int, CpuTimes] = {}
	with open(procStatPath, encoding="utf-8") as f:
		for line in f:
			if line.startswith("cpu "):
				aggregate = _parseCpuLine(line)
			elif line.startswith("cpu"):
				token = line.split(None, 1)[0]
				suffix = token[3:]
				if suffix.isdigit():
					parsed = _parseCpuLine(line)
					if parsed is not None:
						perCore[int(suffix)] = parsed
			elif aggregate is not None:
				break
	if aggregate is None:
		raise OSError(f"No aggregate cpu line in {procStatPath}")
	return aggregate, perCore


def computeBusyPercent(prev: CpuTimes, curr: CpuTimes) -> float:
	"""Compute busy percentage between two cumulative ``CpuTimes`` snapshots."""
	deltaTotal = curr.total - prev.total
	deltaIdle = curr.idle - prev.idle
	if deltaTotal <= 0:
		return 0.0
	busy = (deltaTotal - deltaIdle) / deltaTotal * 100.0
	return max(0.0, min(100.0, busy))


class CpuSampler:
	"""Stateful /proc/stat sampler so repeated commands compute true utilization deltas."""

	def __init__(
		self,
		procStatPath: str = "/proc/stat",
		clock: Callable[[], float] = time.monotonic,
		sleeper: Callable[[float], None] = time.sleep,
	) -> None:
		self._procStatPath = procStatPath
		self._clock = clock
		self._sleeper = sleeper
		self._lock = threading.Lock()
		self._prevTimes: tuple[CpuTimes, dict[int, CpuTimes]] | None = None
		self._prevTimestamp: float = 0.0
		self._lastSample: CpuSample | None = None

	def prime(self) -> None:
		"""Capture an initial baseline snapshot without blocking."""
		with self._lock:
			try:
				self._prevTimes = readCpuTimes(self._procStatPath)
				self._prevTimestamp = self._clock()
			except OSError:
				self._prevTimes = None

	def sample(self, minInterval: float = 0.05, coldInterval: float = 0.1) -> CpuSample:
		"""Return CPU utilization since the last baseline, sampling over ``coldInterval`` if unprimed."""
		with self._lock:
			now = self._clock()
			if self._prevTimes is None:
				first = readCpuTimes(self._procStatPath)
				self._sleeper(coldInterval)
				second = readCpuTimes(self._procStatPath)
				now = self._clock()
				sample = self._diff(first, second)
				self._prevTimes = second
				self._prevTimestamp = now
				self._lastSample = sample
				return sample
			if self._lastSample is not None and (now - self._prevTimestamp) < minInterval:
				return self._lastSample
			current = readCpuTimes(self._procStatPath)
			sample = self._diff(self._prevTimes, current)
			self._prevTimes = current
			self._prevTimestamp = now
			self._lastSample = sample
			return sample

	@staticmethod
	def _diff(
		prev: tuple[CpuTimes, dict[int, CpuTimes]],
		curr: tuple[CpuTimes, dict[int, CpuTimes]],
	) -> CpuSample:
		avg = computeBusyPercent(prev[0], curr[0])
		cores = tuple(
			computeBusyPercent(prev[1][idx], curr[1][idx]) for idx in sorted(curr[1]) if idx in prev[1]
		)
		return CpuSample(averagePercent=avg, perCorePercents=cores)


def readLoadAverage(path: str = "/proc/loadavg") -> tuple[str, str, str] | None:
	"""Read Linux 1-, 5-, and 15-minute load averages from ``/proc/loadavg``."""
	try:
		with open(path, encoding="utf-8") as f:
			fields = f.read().split()
	except OSError:
		return None
	if len(fields) < 3:
		return None
	return fields[0], fields[1], fields[2]


def _readTextFile(path: str) -> str | None:
	try:
		with open(path, encoding="utf-8", errors="replace") as f:
			return f.read().strip()
	except OSError:
		return None


def _parseMillidegrees(raw: str | None) -> float | None:
	if not raw:
		return None
	try:
		celsius = int(raw) / 1000.0
	except ValueError:
		return None
	return celsius if -40.0 <= celsius <= 150.0 else None


def _readHwmonTemp(hwmonDir: str, preferredLabels: tuple[str, ...]) -> float | None:
	try:
		entries = sorted(os.listdir(hwmonDir))
	except OSError:
		return None
	inputs = [name for name in entries if name.startswith("temp") and name.endswith("_input")]
	if not inputs:
		return None
	byLabel: dict[str, float] = {}
	fallback: float | None = None
	for inputName in inputs:
		temp = _parseMillidegrees(_readTextFile(os.path.join(hwmonDir, inputName)))
		if temp is None:
			continue
		if fallback is None:
			fallback = temp
		labelName = inputName.removesuffix("_input") + "_label"
		label = _readTextFile(os.path.join(hwmonDir, labelName))
		if label:
			byLabel[label.casefold()] = temp
	for wanted in preferredLabels:
		if wanted in byLabel:
			return byLabel[wanted]
	return fallback


def _readHwmonCpuTemp(hwmonRoot: str) -> float | None:
	if not os.path.isdir(hwmonRoot):
		return None
	try:
		hwmonDirs = sorted(os.listdir(hwmonRoot))
	except OSError:
		return None
	byDriver: dict[str, list[str]] = {}
	for entry in hwmonDirs:
		fullDir = os.path.join(hwmonRoot, entry)
		driverName = _readTextFile(os.path.join(fullDir, "name"))
		if driverName:
			byDriver.setdefault(driverName.casefold(), []).append(fullDir)
	for driver, labels in _CPU_HWMON_DRIVERS:
		for hwmonDir in byDriver.get(driver, ()):
			temp = _readHwmonTemp(hwmonDir, labels)
			if temp is not None:
				return temp
	return None


def _readThermalZoneCpuTemp(thermalRoot: str) -> float | None:
	if not os.path.isdir(thermalRoot):
		return None
	try:
		zones = sorted(os.listdir(thermalRoot))
	except OSError:
		return None
	zoneByType: dict[str, str] = {}
	for zone in zones:
		if not zone.startswith("thermal_zone"):
			continue
		zoneDir = os.path.join(thermalRoot, zone)
		zoneType = _readTextFile(os.path.join(zoneDir, "type"))
		if zoneType:
			zoneByType.setdefault(zoneType, zoneDir)
	for wanted in _CPU_THERMAL_ZONE_TYPES:
		zoneDir = zoneByType.get(wanted)
		if zoneDir is not None:
			temp = _parseMillidegrees(_readTextFile(os.path.join(zoneDir, "temp")))
			if temp is not None:
				return temp
	return None


def readCpuTemperature(
	hwmonRoot: str = "/sys/class/hwmon",
	thermalRoot: str = "/sys/class/thermal",
) -> float | None:
	"""Read CPU package temperature in degrees Celsius from Linux hwmon or thermal zones."""
	temp = _readHwmonCpuTemp(hwmonRoot)
	if temp is not None:
		return temp
	return _readThermalZoneCpuTemp(thermalRoot)


def formatCpuReport(
	sample: CpuSample,
	loadAvg: tuple[str, str, str] | None = None,
	temperatureCelsius: float | None = None,
	tempUnit: str | None = None,
) -> str:
	"""Format CPU utilization, optional temperature, load averages, and per-core load."""
	avgText = formatPercent(sample.averagePercent)
	if len(sample.perCorePercents) <= 1:
		# Translators: Average CPU load on a single-core system.
		headerParts = [tr("{avgLoad} CPU load").format(avgLoad=avgText)]
	else:
		# Translators: Average CPU load on a multi-core system.
		headerParts = [tr("{avgLoad} average CPU load").format(avgLoad=avgText)]
	if temperatureCelsius is not None:
		headerParts.append(formatTemperature(temperatureCelsius, tempUnit))
	if loadAvg is not None:
		# Translators: Linux 1-, 5-, and 15-minute load averages.
		headerParts.append(
			tr("load average {m1}, {m5}, {m15}").format(m1=loadAvg[0], m5=loadAvg[1], m15=loadAvg[2])
		)
	header = ", ".join(headerParts) + "."
	if len(sample.perCorePercents) <= 1:
		return header
	coreParts = [
		# Translators: Load of an individual logical CPU core (example: Core 1: 50%).
		tr("Core {coreNumber}: {corePercent}").format(
			coreNumber=index,
			corePercent=formatPercent(percent),
		)
		for index, percent in enumerate(sample.perCorePercents, start=1)
	]
	return f"{header} {', '.join(coreParts)}."


def readMemoryInfo(path: str = "/proc/meminfo") -> MemoryInfo:
	"""Parse ``/proc/meminfo`` using Linux ``MemAvailable`` semantics for used RAM and swap."""
	values: dict[str, int] = {}
	with open(path, encoding="utf-8") as f:
		for line in f:
			if ":" not in line:
				continue
			key, rest = line.split(":", 1)
			fields = rest.split()
			if not fields:
				continue
			try:
				amount = int(fields[0])
			except ValueError:
				continue
			unit = fields[1].casefold() if len(fields) > 1 else ""
			values[key] = amount * 1024 if unit == "kb" else amount
	memTotal = values.get("MemTotal", 0)
	if "MemAvailable" in values:
		memAvailable = min(memTotal, max(0, values["MemAvailable"]))
	else:
		reclaimable = (
			values.get("MemFree", 0)
			+ values.get("Buffers", 0)
			+ values.get("Cached", 0)
			+ values.get("SReclaimable", 0)
			- values.get("Shmem", 0)
		)
		memAvailable = min(memTotal, max(0, reclaimable))
	ramUsed = max(0, memTotal - memAvailable)
	swapTotal = values.get("SwapTotal", 0)
	swapFree = min(swapTotal, max(0, values.get("SwapFree", 0)))
	swapUsed = max(0, swapTotal - swapFree)
	return MemoryInfo(
		ramTotal=memTotal,
		ramUsed=ramUsed,
		ramAvailable=memAvailable,
		swapTotal=swapTotal,
		swapUsed=swapUsed,
	)


def formatMemoryReport(info: MemoryInfo, sizeStyle: str | None = None) -> str:
	"""Format Linux physical RAM and swap usage."""
	# Translators: Physical RAM usage (example: RAM: 6.40 GB of 16.00 GB used (40%).).
	ramPart = tr("RAM: {used} of {total} used ({percent}).").format(
		used=formatSize(info.ramUsed, sizeStyle),
		total=formatSize(info.ramTotal, sizeStyle),
		percent=formatPercent(info.ramPercent),
	)
	if info.swapTotal > 0:
		# Translators: Linux swap usage (example: Swap: 128.00 MB of 4.00 GB used (3.1%).).
		swapPart = tr("Swap: {used} of {total} used ({percent}).").format(
			used=formatSize(info.swapUsed, sizeStyle),
			total=formatSize(info.swapTotal, sizeStyle),
			percent=formatPercent(info.swapPercent),
		)
	else:
		# Translators: Reported when Linux has no swap space configured.
		swapPart = tr("Swap: not configured.")
	return f"{ramPart} {swapPart}"


def formatSummaryReport(
	memory: MemoryInfo,
	cpu: CpuSample,
	loadAvg: tuple[str, str, str] | None = None,
) -> str:
	"""Format the concise overall Linux resource summary."""
	ramText = formatPercent(memory.ramPercent)
	cpuText = formatPercent(cpu.averagePercent)
	if loadAvg is not None:
		# Translators: Overall summary of resource usage on Linux.
		return tr("{ramPercent} RAM used, CPU at {cpuPercent}, load average {load1}.").format(
			ramPercent=ramText,
			cpuPercent=cpuText,
			load1=loadAvg[0],
		)
	# Translators: Overall summary of resource usage when load average is unavailable.
	return tr("{ramPercent} RAM used, CPU at {cpuPercent}.").format(
		ramPercent=ramText,
		cpuPercent=cpuText,
	)


def _unescapeMountField(value: str) -> str:
	return _OCTAL_ESCAPE.sub(lambda match: chr(int(match.group(1), 8)), value)


def parseMountInfo(path: str = "/proc/self/mountinfo") -> list[MountEntry]:
	"""Parse ``/proc/self/mountinfo`` into ``MountEntry`` objects."""
	entries: list[MountEntry] = []
	with open(path, encoding="utf-8") as f:
		for rawLine in f:
			line = rawLine.rstrip("\n")
			if not line:
				continue
			fields = line.split(" ")
			try:
				sep = fields.index("-")
			except ValueError:
				continue
			if sep < 6 or len(fields) < sep + 4:
				continue
			entries.append(
				MountEntry(
					mountPoint=_unescapeMountField(fields[4]),
					fstype=fields[sep + 1],
					source=_unescapeMountField(fields[sep + 2]),
					options=fields[sep + 3],
				)
			)
	return entries


def _baseBlockDeviceName(source: str) -> str | None:
	if not source.startswith("/dev/"):
		return None
	resolved = os.path.realpath(source) if os.path.exists(source) else source
	name = os.path.basename(resolved)
	if not name:
		return None
	match = _NVME_OR_MMC_PART.match(name)
	if match:
		return match.group(1)
	match = _SIMPLE_DISK_PART.match(name)
	if match:
		return match.group(1)
	return name


def _isRemovableMount(source: str, mountPoint: str, sysBlockRoot: str = "/sys/class/block") -> bool:
	if mountPoint.startswith(("/media/", "/run/media/")):
		return True
	baseName = _baseBlockDeviceName(source)
	if baseName:
		removable = _readTextFile(os.path.join(sysBlockRoot, baseName, "removable"))
		if removable == "1":
			return True
	return False


def _isIgnoredMountPoint(mountPoint: str) -> bool:
	if mountPoint == "/":
		return False
	return any(
		mountPoint == prefix.rstrip("/") or mountPoint.startswith(prefix)
		for prefix in _IGNORED_MOUNT_PREFIXES
	)


def _shouldKeepMount(entry: MountEntry) -> bool:
	if _isIgnoredMountPoint(entry.mountPoint):
		return False
	if entry.source.startswith("/dev/loop"):
		return False
	if entry.fstype in NETWORK_FSTYPES:
		return True
	if entry.mountPoint == "/":
		return True
	if entry.fstype in PSEUDO_FSTYPES:
		return False
	return entry.source.startswith("/dev/") or entry.fstype == "zfs"


def _mountPriorityKey(entry: MountEntry) -> tuple[int, int, str]:
	return (0 if entry.mountPoint == "/" else 1, len(entry.mountPoint), entry.mountPoint)


def _selectMounts(entries: Sequence[MountEntry]) -> list[MountEntry]:
	localBySource: dict[str, MountEntry] = {}
	networkByKey: dict[tuple[str, str], MountEntry] = {}
	for entry in entries:
		if not _shouldKeepMount(entry):
			continue
		if entry.fstype in NETWORK_FSTYPES:
			networkByKey.setdefault((entry.source, entry.mountPoint), entry)
			continue
		if entry.mountPoint == "/" and not entry.source.startswith("/dev/"):
			key = f"root:{entry.mountPoint}"
		elif entry.source.startswith("/dev/"):
			key = os.path.realpath(entry.source) if os.path.exists(entry.source) else entry.source
		else:
			key = f"{entry.fstype}:{entry.source}"
		existing = localBySource.get(key)
		if existing is None or _mountPriorityKey(entry) < _mountPriorityKey(existing):
			localBySource[key] = entry
	selected = list(localBySource.values()) + list(networkByKey.values())
	return selected


#: Seconds a network filesystem is given to say how full it is, on NVDA's main thread, before it is
#: reported unavailable: a hard NFS mount away from its server, or a dead sshfs, never answers.
NETWORK_STAT_TIMEOUT = 1.0
#: Network mount points whose statvfs has not returned yet, which are not asked again until it has, so
#: that each report does not leave one more thread stuck in the kernel.
_networkStatsPending: set[str] = set()
_networkStatsLock = threading.Lock()


def _statNetworkMount(mountPoint: str, statvfsFn: Callable[[str], os.statvfs_result]) -> os.statvfs_result:
	"""statvfsFn(mountPoint) from a thread of its own, waited for at most NETWORK_STAT_TIMEOUT.

	:raise TimeoutError: If it has not returned by then, or a call before it has not returned yet.
	"""
	with _networkStatsLock:
		if mountPoint in _networkStatsPending:
			raise TimeoutError(f"{mountPoint} has not answered yet")
		_networkStatsPending.add(mountPoint)
	done = threading.Event()
	outcome: dict = {}

	def run() -> None:
		try:
			outcome["result"] = statvfsFn(mountPoint)
		except BaseException as error:  # noqa: BLE001
			outcome["error"] = error
		finally:
			with _networkStatsLock:
				_networkStatsPending.discard(mountPoint)
			done.set()

	threading.Thread(target=run, name=f"{__name__}.statNetworkMount", daemon=True).start()
	if not done.wait(NETWORK_STAT_TIMEOUT):
		raise TimeoutError(f"{mountPoint} did not answer within {NETWORK_STAT_TIMEOUT} s")
	if "error" in outcome:
		raise outcome["error"]
	return outcome["result"]


def readStorageUsage(
	mountInfoPath: str = "/proc/self/mountinfo",
	sysBlockRoot: str = "/sys/class/block",
	statvfsFn: Callable[[str], os.statvfs_result] = os.statvfs,
) -> list[FilesystemUsage]:
	"""Collect usage for mounted local, removable, and network Linux filesystems."""
	entries = parseMountInfo(mountInfoPath)
	selected = _selectMounts(entries)
	results: list[FilesystemUsage] = []
	for entry in selected:
		isNetwork = entry.fstype in NETWORK_FSTYPES
		try:
			if isNetwork:
				st = _statNetworkMount(entry.mountPoint, statvfsFn)
			else:
				st = statvfsFn(entry.mountPoint)
		# TimeoutError among them, as from a network filesystem that does not answer.
		except OSError:
			if isNetwork:
				results.append(
					FilesystemUsage(
						mountPoint=entry.mountPoint,
						fstype=entry.fstype,
						kind="network",
						totalBytes=None,
						usedBytes=None,
						percent=None,
						available=False,
					)
				)
			continue
		blockSize = st.f_frsize or st.f_bsize
		total = st.f_blocks * blockSize
		if total <= 0:
			continue
		used = max(0, (st.f_blocks - st.f_bfree) * blockSize)
		avail = max(0, st.f_bavail * blockSize)
		usable = used + avail
		percent = (used / usable * 100.0) if usable > 0 else (used / total * 100.0)
		if isNetwork:
			kind = "network"
		elif _isRemovableMount(entry.source, entry.mountPoint, sysBlockRoot):
			kind = "removable"
		else:
			kind = "local"
		results.append(
			FilesystemUsage(
				mountPoint=entry.mountPoint,
				fstype=entry.fstype,
				kind=kind,
				totalBytes=total,
				usedBytes=used,
				percent=min(100.0, max(0.0, percent)),
				available=True,
			)
		)
	kindOrder = {"local": 0, "removable": 1, "network": 2}
	results.sort(key=lambda item: (0 if item.mountPoint == "/" else 1, kindOrder[item.kind], item.mountPoint))
	return results


def formatStorageReport(filesystems: Sequence[FilesystemUsage], sizeStyle: str | None = None) -> str:
	"""Format Linux mounted filesystem usage for speech and clipboard."""
	if not filesystems:
		# Translators: Reported when no mounted storage filesystems could be inspected.
		return tr("No storage information available.")
	parts: list[str] = []
	for fs in filesystems:
		if fs.kind == "network":
			# Translators: Label describing a network filesystem type (example: nfs, network).
			descriptor = tr("{fstype}, network").format(fstype=fs.fstype)
		elif fs.kind == "removable":
			# Translators: Label describing a removable filesystem type (example: vfat, removable).
			descriptor = tr("{fstype}, removable").format(fstype=fs.fstype)
		else:
			descriptor = fs.fstype
		if not fs.available or fs.usedBytes is None or fs.totalBytes is None or fs.percent is None:
			# Translators: Reported when a mounted network filesystem is currently unreachable.
			parts.append(
				tr("{mountPoint} ({descriptor}): not available.").format(
					mountPoint=fs.mountPoint,
					descriptor=descriptor,
				)
			)
			continue
		# Translators: Shows mounted filesystem path, type, used and total space
		# (example: / (ext4): 40.00 GB of 100.00 GB used (42.1%).).
		parts.append(
			tr("{mountPoint} ({descriptor}): {used} of {total} used ({percent}).").format(
				mountPoint=fs.mountPoint,
				descriptor=descriptor,
				used=formatSize(fs.usedBytes, sizeStyle),
				total=formatSize(fs.totalBytes, sizeStyle),
				percent=formatPercent(fs.percent),
			)
		)
	return " ".join(parts)


def readOsRelease(paths: Sequence[str] = ("/etc/os-release", "/usr/lib/os-release")) -> dict[str, str]:
	"""Parse freedesktop ``os-release`` key-value pairs."""
	for path in paths:
		if not os.path.isfile(path):
			continue
		try:
			with open(path, encoding="utf-8", errors="replace") as f:
				lines = f.readlines()
		except OSError:
			continue
		data: dict[str, str] = {}
		for rawLine in lines:
			line = rawLine.strip()
			if not line or line.startswith("#") or "=" not in line:
				continue
			key, value = line.split("=", 1)
			key = key.strip()
			value = value.strip()
			if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
				quote = value[0]
				value = value[1:-1]
				if quote == '"':
					value = value.replace(r"\"", '"').replace(r"\\", "\\")
			data[key] = value
		return data
	return {}


def _formatDesktopSession(env: Mapping[str, str]) -> str | None:
	rawDesktop = env.get("XDG_CURRENT_DESKTOP", "").strip()
	desktop = ""
	if rawDesktop:
		tokens = [token.strip() for token in rawDesktop.split(":") if token.strip()]
		if tokens:
			desktop = tokens[-1].removeprefix("X-")
	rawSession = env.get("XDG_SESSION_TYPE", "").strip().casefold()
	sessionMap = {
		"wayland": "Wayland",
		"x11": "X11",
		"tty": "TTY",
	}
	displayServer = sessionMap.get(rawSession, "")
	if not displayServer:
		if env.get("WAYLAND_DISPLAY"):
			displayServer = "Wayland"
		elif env.get("DISPLAY"):
			displayServer = "X11"
	if desktop and displayServer:
		# Translators: Linux desktop environment and display server (example: GNOME on Wayland).
		return tr("{desktop} on {displayServer}").format(desktop=desktop, displayServer=displayServer)
	return desktop or displayServer or None


def getOsInfo(
	osReleasePaths: Sequence[str] = ("/etc/os-release", "/usr/lib/os-release"),
	uname: os.uname_result | None = None,
	env: Mapping[str, str] | None = None,
) -> str:
	"""Return Linux distribution, architecture, kernel release, and desktop session."""
	release = readOsRelease(osReleasePaths)
	distro = release.get("PRETTY_NAME")
	if not distro:
		name = release.get("NAME", "Linux")
		version = release.get("VERSION") or release.get("VERSION_ID") or ""
		distro = f"{name} {version}".strip()
	sysUname = uname if uname is not None else os.uname()
	session = _formatDesktopSession(env if env is not None else os.environ)
	if session:
		# Translators: Linux OS info including distro, architecture, kernel, and desktop session
		# (example: Ubuntu 24.04.2 LTS (x86_64), kernel 6.8.0-49-generic, GNOME on Wayland.).
		return tr("{distro} ({arch}), kernel {kernel}, {session}.").format(
			distro=distro,
			arch=sysUname.machine,
			kernel=sysUname.release,
			session=session,
		)
	# Translators: Linux OS info without a graphical desktop session
	# (example: Arch Linux (x86_64), kernel 6.12.9-arch1-1.).
	return tr("{distro} ({arch}), kernel {kernel}.").format(
		distro=distro,
		arch=sysUname.machine,
		kernel=sysUname.release,
	)


def readUptimeSeconds(path: str = "/proc/uptime") -> float:
	"""Read monotonic seconds since boot from ``/proc/uptime``."""
	with open(path, encoding="utf-8") as f:
		firstField = f.read().split()[0]
	return float(firstField)


def getUptimeReport(path: str = "/proc/uptime") -> str:
	"""Format Linux system uptime from ``/proc/uptime``."""
	return formatUptime(readUptimeSeconds(path))
