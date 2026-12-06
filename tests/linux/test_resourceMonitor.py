"""Linux Resource Monitor: readers, formatting, command layer, Wi-Fi D-Bus signals, and settings panel.

LINDA_RIG_WM=marco nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_resourceMonitor.py
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import desktopSession
import harness
import pytest
from desktopSession import DesktopSession

SESSION_CONFIG = harness.HERE / "fixtures" / "sessionConfig" / "nvda.ini"
NM_STAND_IN = harness.HERE / "fixtures" / "networkManager.py"
STARTUP_BOUND = 60.0
STEP_BOUND = 5.0
SETTLE = 0.4
GTK = ("gtkFixture", "Fixture window")
AT_START = ("Fixture window", "Press me button Does nothing Alt plus P")


class NetworkManagerStandIn:
	"""Controls the stand-in org.freedesktop.NetworkManager service on the rig session bus."""

	def __init__(self, directory: Path) -> None:
		self._stderr = open(directory / "nm.stderr.txt", "w")  # noqa: SIM115
		self.process = subprocess.Popen(
			[sys.executable, str(NM_STAND_IN)],
			stdin=subprocess.PIPE,
			stdout=subprocess.PIPE,
			stderr=self._stderr,
			text=True,
		)
		assert self.process.stdout.readline().strip() == "ready", "stand-in NetworkManager did not start"

	def send(self, *args: str) -> None:
		self.process.stdin.write(" ".join(shlex.quote(arg) for arg in args) + "\n")
		self.process.stdin.flush()
		assert self.process.stdout.readline().strip() == "ok"

	def connect(self, ssid: str, strength: int = 84, rsnFlags: int = 0x100) -> None:
		self.send("connect", ssid, str(strength), hex(rsnFlags))

	def disconnect(self) -> None:
		self.send("disconnect")

	def setWirelessEnabled(self, enabled: bool) -> None:
		self.send("wireless", "1" if enabled else "0")

	def removeDevice(self) -> None:
		self.send("remove")

	def addDevice(self) -> None:
		self.send("add")

	def close(self) -> None:
		self.process.stdin.close()
		try:
			self.process.wait(3)
		except subprocess.TimeoutExpired:
			self.process.kill()
			self.process.wait()
		self.process.stdout.close()
		self._stderr.close()


@pytest.fixture
def desktop(tmp_path: Path) -> Iterator[DesktopSession]:
	with DesktopSession(tmp_path / "desktop") as session:
		yield session


@pytest.fixture
def networkManager(tmp_path: Path) -> Iterator[NetworkManagerStandIn]:
	service = NetworkManagerStandIn(tmp_path)
	yield service
	service.close()


def _step(desktop: DesktopSession, chord: str, *expected: str, timeout: float = STEP_BOUND) -> int:
	mark = desktop.mark()
	desktop.press(chord)
	desktop.expect(*expected, since=mark, timeout=timeout)
	time.sleep(SETTLE)
	return mark


def _stepSpoken(desktop: DesktopSession, chord: str, timeout: float = STEP_BOUND) -> str:
	mark = desktop.mark()
	desktop.press(chord)
	deadline = time.monotonic() + timeout
	while not desktop.spokenSince(mark):
		assert time.monotonic() < deadline, f"{chord} spoke nothing"
		time.sleep(0.05)
	time.sleep(SETTLE)
	return " ".join(desktop.spokenSince(mark))


def _configWithResourceMonitor(configDir: Path, extraLines: str = "") -> Path:
	configDir.mkdir(parents=True, exist_ok=True)
	text = SESSION_CONFIG.read_text(encoding="utf-8")
	if extraLines:
		text = text.rstrip() + "\n" + extraLines.strip() + "\n"
	(configDir / "nvda.ini").write_text(text, encoding="utf-8")
	return configDir


def test_importingResourceMonitorDoesNotPullInWx(tmp_path: Path):
	done = harness.runChild(
		tmp_path,
		"""
		import sys
		from linuxPlatform import resourceMonitor

		result = {
			"wxImported": "wx" in sys.modules,
			"hasOs": bool(resourceMonitor.getOsReport()),
			"hasMem": "RAM:" in resourceMonitor.getMemoryReport(),
			"hasUptime": bool(resourceMonitor.getUptimeReportSafe()),
		}
		""",
		prepare="bootstrap",
	)
	done.assertClean()
	assert done.value == {"wxImported": False, "hasOs": True, "hasMem": True, "hasUptime": True}


def test_formattingSizesTemperaturesAndUptime(tmp_path: Path):
	done = harness.runChild(
		tmp_path,
		"""
		from linuxPlatform.resourceMonitor import formatting

		result = {
			"alt0": formatting.formatSize(0, "alternative"),
			"alt1": formatting.formatSize(1, "alternative"),
			"altGb": formatting.formatSize(2 * 1024**3, "alternative"),
			"tradGb": formatting.formatSize(2 * 1024**3, "traditional"),
			"verboseMb": formatting.formatSize(1024**2, "verbose"),
			"verboseMbs": formatting.formatSize(2.5 * 1024**2, "verbose"),
			"iecGib": formatting.formatSize(4 * 1024**3, "iec"),
			"siGb": formatting.formatSize(2 * 1000**3, "si"),
			"tempC": formatting.formatTemperature(48.0, "celsius"),
			"tempF": formatting.formatTemperature(50.0, "fahrenheit"),
			"uptime0": formatting.formatUptime(0),
			"uptimeShort": formatting.formatUptime(125),
			"uptimeLong": formatting.formatUptime(2 * 86400 + 3600 + 61),
		}
		""",
		prepare="bootstrap",
	)
	done.assertClean()
	assert done.value == {
		"alt0": "0 bytes",
		"alt1": "1 byte",
		"altGb": "2.00 GB",
		"tradGb": "2.00G",
		"verboseMb": "1.00 megabyte",
		"verboseMbs": "2.50 megabytes",
		"iecGib": "4.00 GiB",
		"siGb": "2.00 GB",
		"tempC": "48 degrees Celsius",
		"tempF": "122 degrees Fahrenheit",
		"uptime0": "0 seconds",
		"uptimeShort": "2 minutes, 5 seconds",
		"uptimeLong": "2 days, 1 hour, 1 minute, 1 second",
	}


def test_linuxProcAndSysReadersWithSyntheticFiles(tmp_path: Path):
	"""Verify /proc/stat, /proc/loadavg, /proc/meminfo, /proc/self/mountinfo, /etc/os-release,
	/proc/uptime, hwmon CPU temp, DRM sysfs GPUs, nvidia-smi, and kernel Wi-Fi readers."""
	procDir = tmp_path / "proc"
	procDir.mkdir()
	statPath = procDir / "stat"
	statPath.write_text(
		"cpu  100 0 50 850 0 0 0 0 0 0\ncpu0 60 0 20 420 0 0 0 0 0 0\ncpu1 40 0 30 430 0 0 0 0 0 0\n",
		encoding="utf-8",
	)
	loadavgPath = procDir / "loadavg"
	loadavgPath.write_text("0.42 0.38 0.31 2/412 9876\n", encoding="utf-8")

	meminfoWithSwap = procDir / "meminfo_swap"
	meminfoWithSwap.write_text(
		"MemTotal:       16777216 kB\n"
		"MemFree:          524288 kB\n"
		"MemAvailable:   10485760 kB\n"
		"SwapTotal:       4194304 kB\n"
		"SwapFree:        3145728 kB\n",
		encoding="utf-8",
	)
	meminfoNoSwap = procDir / "meminfo_noswap"
	meminfoNoSwap.write_text(
		"MemTotal:        8388608 kB\n"
		"MemFree:         2097152 kB\n"
		"MemAvailable:    4194304 kB\n"
		"SwapTotal:             0 kB\n"
		"SwapFree:              0 kB\n",
		encoding="utf-8",
	)

	mountinfoPath = procDir / "mountinfo"
	mountinfoPath.write_text(
		"20 1 0:19 / /proc rw - proc proc rw\n"
		"21 1 0:20 / /sys rw - sysfs sysfs rw\n"
		"22 1 0:21 / /run rw - tmpfs tmpfs rw\n"
		"23 1 7:0 / /snap/core/1 ro - squashfs /dev/loop0 ro\n"
		"24 1 259:2 /@ / rw,relatime - btrfs /dev/nvme0n1p2 rw\n"
		"25 24 259:2 /@home /home rw,relatime - btrfs /dev/nvme0n1p2 rw\n"
		"26 24 259:1 / /boot rw,relatime - ext4 /dev/nvme0n1p1 rw\n"
		"27 24 8:17 / /run/media/alice/My\\040USB rw - vfat /dev/sdb1 rw\n"
		"28 24 0:42 / /mnt/nas rw - nfs4 10.0.0.5:/share rw\n"
		"29 24 0:43 / /mnt/offline rw - cifs //nas/backup rw\n"
		"30 24 259:2 /var/lib/docker /var/lib/docker rw - btrfs /dev/nvme0n1p2 rw\n",
		encoding="utf-8",
	)

	sysBlock = tmp_path / "sys_block"
	(sysBlock / "nvme0n1").mkdir(parents=True)
	(sysBlock / "nvme0n1" / "removable").write_text("0\n", encoding="utf-8")
	(sysBlock / "sdb").mkdir(parents=True)
	(sysBlock / "sdb" / "removable").write_text("1\n", encoding="utf-8")

	hwmonRoot = tmp_path / "hwmon"
	(hwmonRoot / "hwmon0").mkdir(parents=True)
	(hwmonRoot / "hwmon0" / "name").write_text("k10temp\n", encoding="utf-8")
	(hwmonRoot / "hwmon0" / "temp1_label").write_text("Tctl\n", encoding="utf-8")
	(hwmonRoot / "hwmon0" / "temp1_input").write_text("54000\n", encoding="utf-8")
	(hwmonRoot / "hwmon0" / "temp2_label").write_text("Tdie\n", encoding="utf-8")
	(hwmonRoot / "hwmon0" / "temp2_input").write_text("47500\n", encoding="utf-8")

	osReleasePath = tmp_path / "os-release"
	osReleasePath.write_text(
		'PRETTY_NAME="Fedora Linux 42 (Workstation Edition)"\nNAME="Fedora Linux"\nVERSION_ID=42\n',
		encoding="utf-8",
	)
	uptimePath = procDir / "uptime"
	uptimePath.write_text("90061.45 180000.00\n", encoding="utf-8")

	drmRoot = tmp_path / "drm"
	amdDev = drmRoot / "card0" / "device"
	(amdDev / "hwmon" / "hwmon1").mkdir(parents=True)
	amdDriver = tmp_path / "drivers" / "amdgpu"
	amdDriver.mkdir(parents=True)
	os.symlink(amdDriver, amdDev / "driver")
	(amdDev / "product_name").write_text("AMD Radeon RX 7800 XT\n", encoding="utf-8")
	(amdDev / "gpu_busy_percent").write_text("24\n", encoding="utf-8")
	(amdDev / "mem_info_vram_used").write_text(str(4 * 1024**3) + "\n", encoding="utf-8")
	(amdDev / "mem_info_vram_total").write_text(str(16 * 1024**3) + "\n", encoding="utf-8")
	(amdDev / "hwmon" / "hwmon1" / "temp1_label").write_text("edge\n", encoding="utf-8")
	(amdDev / "hwmon" / "hwmon1" / "temp1_input").write_text("51000\n", encoding="utf-8")
	# Virtual connector directory and empty DRM card should be ignored.
	(drmRoot / "card0-DP-1").mkdir(parents=True)
	(drmRoot / "card1" / "device").mkdir(parents=True)

	sysNet = tmp_path / "sys_net"
	(sysNet / "enp0s3").mkdir(parents=True)
	(sysNet / "wlan0" / "wireless").mkdir(parents=True)
	(sysNet / "wlan0" / "operstate").write_text("up\n", encoding="utf-8")
	procWireless = procDir / "wireless"
	procWireless.write_text(
		"Inter-| sta-|   Quality        |   Discarded packets\n"
		" face | tus | link level noise |  nwid  crypt   frag\n"
		" wlan0: 0000   56.  -54.  -256        0      0      0\n",
		encoding="utf-8",
	)

	done = harness.runChild(
		tmp_path,
		f"""
		import os
		import subprocess
		from types import SimpleNamespace
		from linuxPlatform.resourceMonitor import gpu, network, system

		statPath = {str(statPath)!r}
		now = [1.0]
		sampler = system.CpuSampler(statPath, clock=lambda: now[0], sleeper=lambda _dt: None)
		sampler.prime()
		with open(statPath, "w", encoding="utf-8") as f:
			f.write(
				"cpu  140 0 60 900 0 0 0 0 0 0\\n"
				"cpu0 90 0 20 440 0 0 0 0 0 0\\n"
				"cpu1 50 0 40 460 0 0 0 0 0 0\\n"
			)
		now[0] = 2.0
		cpuSample = sampler.sample()
		loadAvg = system.readLoadAverage({str(loadavgPath)!r})
		cpuTemp = system.readCpuTemperature(hwmonRoot={str(hwmonRoot)!r}, thermalRoot="/nonexistent")
		cpuReport = system.formatCpuReport(
			cpuSample,
			loadAvg=loadAvg,
			temperatureCelsius=cpuTemp,
			tempUnit="celsius",
		)

		memWithSwap = system.readMemoryInfo({str(meminfoWithSwap)!r})
		memNoSwap = system.readMemoryInfo({str(meminfoNoSwap)!r})

		def makeStat(blocks, free):
			return SimpleNamespace(
				f_frsize=4096,
				f_bsize=4096,
				f_blocks=blocks,
				f_bfree=free,
				f_bavail=free,
			)

		fakeStatvfs = {{
			"/": makeStat(26214400, 15728640),
			"/boot": makeStat(262144, 131072),
			"/run/media/alice/My USB": makeStat(8388608, 6291456),
			"/mnt/nas": makeStat(104857600, 52428800),
		}}
		def statvfsFn(mountPoint):
			if mountPoint not in fakeStatvfs:
				raise OSError("host unreachable")
			return fakeStatvfs[mountPoint]

		storage = system.readStorageUsage(
			mountInfoPath={str(mountinfoPath)!r},
			sysBlockRoot={str(sysBlock)!r},
			statvfsFn=statvfsFn,
		)
		storageReport = system.formatStorageReport(storage, sizeStyle="iec")

		fakeUname = SimpleNamespace(machine="x86_64", release="6.12.10-200.fc42.x86_64")
		osDesktop = system.getOsInfo(
			osReleasePaths=({str(osReleasePath)!r},),
			uname=fakeUname,
			env={{"XDG_CURRENT_DESKTOP": "ubuntu:GNOME", "XDG_SESSION_TYPE": "wayland"}},
		)
		osHeadless = system.getOsInfo(
			osReleasePaths=({str(osReleasePath)!r},),
			uname=fakeUname,
			env={{}},
		)
		uptimeReport = system.getUptimeReport({str(uptimePath)!r})

		def fakeNvidiaRun(cmd, **_kwargs):
			return subprocess.CompletedProcess(
				cmd, 0, stdout="NVIDIA GeForce RTX 4070, 35, 62, 3072, 12288\\n", stderr=""
			)

		amdProvider = gpu.DrmSysfsGpuProvider({str(drmRoot)!r})
		nvProvider = gpu.NvidiaGpuProvider(
			"/fake/nvidia-smi", runner=fakeNvidiaRun, secureCheck=lambda: False
		)
		nvSecure = gpu.NvidiaGpuProvider(
			"/fake/nvidia-smi", runner=fakeNvidiaRun, secureCheck=lambda: True
		)
		gpus = gpu.collectGpuTelemetry([amdProvider, nvProvider])
		gpuReportC = gpu.formatGpuInfoReport(gpus, tempUnit="celsius")
		gpuReportF = gpu.formatGpuInfoReport(gpus, tempUnit="fahrenheit")
		gpuMemReport = gpu.formatGpuMemoryReport(gpus, sizeStyle="alternative")
		gpuSecureCount = len(nvSecure.collect())

		def fakeIwRun(cmd, **_kwargs):
			return subprocess.CompletedProcess(
				cmd, 0, stdout="Connected to aa:bb:cc\\n\\tSSID: LinuxLab\\n\\tsignal: -60 dBm\\n", stderr=""
			)
		kernelWifi = network.queryKernelWifi(
			sysNetRoot={str(sysNet)!r},
			procWirelessPath={str(procWireless)!r},
			iwRunner=fakeIwRun,
		)

		result = {{
			"cpuReport": cpuReport,
			"memWithSwap": system.formatMemoryReport(memWithSwap, sizeStyle="alternative"),
			"memNoSwap": system.formatMemoryReport(memNoSwap, sizeStyle="iec"),
			"summary": system.formatSummaryReport(memWithSwap, cpuSample, loadAvg),
			"storageMounts": [(fs.mountPoint, fs.kind, fs.available) for fs in storage],
			"storageReport": storageReport,
			"osDesktop": osDesktop,
			"osHeadless": osHeadless,
			"uptimeReport": uptimeReport,
			"gpuReportC": gpuReportC,
			"gpuReportF": gpuReportF,
			"gpuMemReport": gpuMemReport,
			"gpuSecureCount": gpuSecureCount,
			"kernelWifi": network.formatWifiStatus(kernelWifi),
			"nmSecWpa3": network.decodeNmSecurity(1, 0, network.NM_802_11_AP_SEC_KEY_MGMT_SAE),
			"nmSecWpa2": network.decodeNmSecurity(1, 0, network.NM_802_11_AP_SEC_KEY_MGMT_PSK),
			"nmSecOpen": network.decodeNmSecurity(0, 0, 0),
			"ssidUtf8": network.decodeSsid(list("Café".encode("utf-8"))),
		}}
		""",
		prepare="bootstrap",
	)
	done.assertClean()
	v = done.value
	assert v["cpuReport"] == (
		"50% average CPU load, 47.5 degrees Celsius, load average 0.42, 0.38, 0.31. Core 1: 60%, Core 2: 40%."
	)
	assert v["memWithSwap"] == "RAM: 6.00 GB of 16.00 GB used (37.5%). Swap: 1.00 GB of 4.00 GB used (25%)."
	assert v["memNoSwap"] == "RAM: 4.00 GiB of 8.00 GiB used (50%). Swap: not configured."
	assert v["summary"] == "37.5% RAM used, CPU at 50%, load average 0.42."
	assert v["storageMounts"] == [
		["/", "local", True],
		["/boot", "local", True],
		["/run/media/alice/My USB", "removable", True],
		["/mnt/nas", "network", True],
		["/mnt/offline", "network", False],
	]
	assert "/ (btrfs): 40.00 GiB of 100.00 GiB used (40%)." in v["storageReport"]
	assert (
		"/run/media/alice/My USB (vfat, removable): 8.00 GiB of 32.00 GiB used (25%)." in v["storageReport"]
	)
	assert "/mnt/nas (nfs4, network): 200.00 GiB of 400.00 GiB used (50%)." in v["storageReport"]
	assert "/mnt/offline (cifs, network): not available." in v["storageReport"]
	assert v["osDesktop"] == (
		"Fedora Linux 42 (Workstation Edition) (x86_64), kernel 6.12.10-200.fc42.x86_64, GNOME on Wayland."
	)
	assert v["osHeadless"] == (
		"Fedora Linux 42 (Workstation Edition) (x86_64), kernel 6.12.10-200.fc42.x86_64."
	)
	assert v["uptimeReport"] == "1 day, 1 hour, 1 minute, 1 second"
	assert v["gpuReportC"] == (
		"GPU 1 (AMD Radeon RX 7800 XT): usage 24%, temp 51 degrees Celsius. "
		"GPU 2 (NVIDIA GeForce RTX 4070): usage 35%, temp 62 degrees Celsius."
	)
	assert "123.8 degrees Fahrenheit" in v["gpuReportF"]
	assert v["gpuMemReport"] == (
		"GPU 1 (AMD Radeon RX 7800 XT): 4.00 GB of 16.00 GB used (25%). "
		"GPU 2 (NVIDIA GeForce RTX 4070): 3.00 GB of 12.00 GB used (25%)."
	)
	assert v["gpuSecureCount"] == 0
	assert v["kernelWifi"] in (
		"Connected to LinuxLab, signal strength: 80%.",
		"Connected to wireless network, signal strength: 80%.",
	)
	assert v["nmSecWpa3"] == "WPA3-SAE"
	assert v["nmSecWpa2"] == "WPA2-PSK"
	assert v["nmSecOpen"] == "Open"
	assert v["ssidUtf8"] == "Café"


#: Storage with a network mount whose statvfs never returns, as a hard NFS mount away from its server,
#: read twice, then once more after it answers.
HUNG_MOUNT_CHILD = """
import threading
import time
from types import SimpleNamespace

from linuxPlatform.resourceMonitor import system

system.NETWORK_STAT_TIMEOUT = 0.2
release = threading.Event()
calls = []


def statvfsFn(mountPoint):
	calls.append(mountPoint)
	if mountPoint == "/mnt/nas":
		release.wait(10)
	return SimpleNamespace(f_frsize=4096, f_bsize=4096, f_blocks=100, f_bfree=50, f_bavail=50)


def report():
	started = time.monotonic()
	usage = system.readStorageUsage(mountInfoPath=MOUNTINFO, sysBlockRoot="/nonexistent", statvfsFn=statvfsFn)
	return round(time.monotonic() - started, 1), {u.mountPoint: u.available for u in usage}


result = {"first": report(), "second": report()}
release.set()
time.sleep(0.2)
result["after"] = report()
result["nasCalls"] = calls.count("/mnt/nas")
"""


def test_aNetworkMountThatDoesNotAnswerHoldsNothingUp(tmp_path: Path):
	"""A network filesystem that never answers is reported unavailable within NETWORK_STAT_TIMEOUT, and
	not asked again while its first call is still stuck, rather than freezing NVDA's main thread."""
	mountinfo = tmp_path / "mountinfo"
	mountinfo.write_text(
		"23 1 8:2 / / rw - ext4 /dev/sda2 rw\n28 24 0:42 / /mnt/nas rw - nfs4 10.0.0.5:/share rw\n"
	)
	code = f"MOUNTINFO = {str(mountinfo)!r}\n" + HUNG_MOUNT_CHILD
	done = harness.runChild(tmp_path, code, prepare="config", timeout=60)
	done.assertClean()
	value = done.value
	assert value["first"] == [0.2, {"/": True, "/mnt/nas": False}], value
	assert value["second"] == [0.0, {"/": True, "/mnt/nas": False}], value
	assert value["after"][1] == {"/": True, "/mnt/nas": True}, value
	assert value["nasCalls"] == 2, value


#: iwd's PropertiesChanged on a station as it connects, roams and disconnects, with a stand-in bus; then
#: NetworkManager's answer for Wi-Fi it lists unmanaged, and for Wi-Fi it manages that is disconnected.
WIFI_CHILD = """
from types import SimpleNamespace

from linuxPlatform.resourceMonitor import network

STATION = "/net/connman/iwd/0/3"
NETWORK = "/net/connman/iwd/0/3/436166c3a94e6574_psk"
said = []
network._queueNotification = lambda text, connected: said.append(text)


class Bus:
	def call_sync(self, busName, path, interface, method, parameters, replyType, flags, timeout, cancel):
		asked = parameters.unpack()[0]
		if asked == network.IWD_STATION_INTERFACE:
			return SimpleNamespace(unpack=lambda: ({"State": "connected", "ConnectedNetwork": NETWORK},))
		return SimpleNamespace(unpack=lambda: ({"Name": "CafeNet"},))


monitor = network._WifiMonitor()
monitor._connection = Bus()
for changed in (
	{"State": "connecting", "ConnectedNetwork": NETWORK},
	{"State": "connected"},
	{"State": "roaming"},
	{"State": "connected"},
	{"State": "disconnected"},
):
	parameters = SimpleNamespace(unpack=lambda changed=changed: (network.IWD_STATION_INTERFACE, changed, []))
	monitor._onIwdStationChanged(None, None, STATION, None, None, parameters)
result = {"said": said}



class NetworkManager:
	def __init__(self, state):
		self.state = state

	def call_sync(self, busName, path, interface, method, parameters, replyType, flags, timeout, cancel):
		if method == "GetDevices":
			return SimpleNamespace(unpack=lambda: (["/org/freedesktop/NetworkManager/Devices/3"],))
		props = {"DeviceType": network.NM_DEVICE_TYPE_WIFI, "State": self.state, "Interface": "wlan0"}
		return SimpleNamespace(unpack=lambda: (props,))


result["unmanaged"] = network._queryNetworkManager(NetworkManager(network.NM_DEVICE_STATE_UNMANAGED))
managed = network._queryNetworkManager(NetworkManager(network.NM_DEVICE_STATE_DISCONNECTED))
result["managed"] = [managed.hasWirelessDevice, list(managed.connections), managed.backend]
"""


def test_iwdConnectionsAreNamedOnceAndUnmanagedWifiIsFound(tmp_path: Path):
	"""iwd's connection is named from its station, as "connected" comes without the network, and a roam
	says nothing; NetworkManager gives no answer for Wi-Fi it lists without managing it, so that iwd or
	the kernel is asked, and its own for Wi-Fi it manages."""
	done = harness.runChild(tmp_path, WIFI_CHILD, prepare="config", timeout=60)
	done.assertClean()
	assert done.value == {
		"said": ["Connected to CafeNet", "Disconnected from CafeNet"],
		"unmanaged": None,
		"managed": [True, [], "networkmanager"],
	}, done.value


def test_resourceMonitorLayerCommandsClipboardAndWifiNotifications(
	desktop: DesktopSession,
	networkManager: NetworkManagerStandIn,
	tmp_path: Path,
):
	"""End-to-end test of NVDA+Shift+E layer commands, clipboard copy, Escape/passthrough exit,
	and NetworkManager Wi-Fi status + live connect/disconnect notifications."""
	configDir = _configWithResourceMonitor(tmp_path / "config")
	app = desktop.startApp(desktop.fixture(GTK[0]), title=GTK[1])
	assert app.stdout.readline() == "ready\n"
	desktopSession.activate(GTK[1])
	nvda = desktop.startNVDA(
		configDir,
		env={"DBUS_SYSTEM_BUS_ADDRESS": os.environ["DBUS_SESSION_BUS_ADDRESS"]},
	)
	desktop.expect(*AT_START, since=0, timeout=STARTUP_BOUND)

	# Enter locked Resource Monitor command layer with Insert+Shift+E.
	desktop.press("Insert+shift+e")
	time.sleep(SETTLE)

	summaryText = _stepSpoken(desktop, "space")
	assert "RAM used" in summaryText and "CPU at" in summaryText, summaryText

	cpuText = _stepSpoken(desktop, "c")
	assert "CPU load" in cpuText and "load average" in cpuText, cpuText

	memText = _stepSpoken(desktop, "m")
	assert "RAM:" in memText and "Swap:" in memText, memText

	storageText = _stepSpoken(desktop, "d")
	assert "used (" in storageText or "No storage information available" in storageText, storageText

	uptimeText = _stepSpoken(desktop, "u")
	assert any(unit in uptimeText for unit in ("second", "minute", "hour", "day")), uptimeText

	# Wi-Fi initially disconnected on stand-in NetworkManager.
	wifiText = _stepSpoken(desktop, "w")
	assert "No wireless connections" in wifiText, wifiText

	# Connect via NetworkManager D-Bus -> live announcement without any keypress.
	mark = desktop.mark()
	networkManager.connect("CaféNet", strength=87, rsnFlags=0x400)
	desktop.expect("Connected to CaféNet", since=mark)
	time.sleep(SETTLE)

	# Layer is still active; pressing w now reports SSID, strength, and WPA3-SAE.
	wifiConnectedText = _stepSpoken(desktop, "w")
	assert "Connected to CaféNet" in wifiConnectedText, wifiConnectedText
	assert "signal strength: 87 percent" in wifiConnectedText, wifiConnectedText
	assert "security: WPA 3-SAE" in wifiConnectedText, wifiConnectedText

	# Disconnect and radio toggle signals announce cleanly.
	mark = desktop.mark()
	networkManager.disconnect()
	desktop.expect("Disconnected from CaféNet", since=mark)
	time.sleep(SETTLE)

	mark = desktop.mark()
	networkManager.setWirelessEnabled(False)
	desktop.expect("A wireless device has been disabled", since=mark)
	time.sleep(SETTLE)

	mark = desktop.mark()
	networkManager.setWirelessEnabled(True)
	desktop.expect("A wireless device has been enabled", since=mark)
	time.sleep(SETTLE)

	# OS report and double-press copy to clipboard.
	osText = _stepSpoken(desktop, "o")
	assert "kernel" in osText, osText
	# Double-press 'o' rapidly to copy OS report to clipboard.
	mark = desktop.mark()
	desktop.press("o", "o", gap=0.1)
	desktop.expect("Copied to clipboard:…", since=mark)
	copied = desktop.spokenSince(mark)[-1]
	assert "kernel" in copied, copied
	time.sleep(SETTLE)

	# GPU commands report cleanly (either telemetry or unavailable, never crashing).
	gpuText = _stepSpoken(desktop, "g")
	assert "GPU" in gpuText, gpuText
	gpuMemText = _stepSpoken(desktop, "shift+g")
	assert "GPU" in gpuMemText, gpuMemText

	# Escape exits the layer without leaking Escape to the app.
	desktop.press("Escape")
	time.sleep(SETTLE)
	# Now Tab moves focus inside the GTK fixture instead of being consumed by the layer.
	_step(desktop, "Tab", "Enable sound check box not checked Alt plus E")

	# Re-enter layer and verify an unmapped key exits the layer AND passes through to the GTK app.
	desktop.press("Insert+shift+e")
	time.sleep(SETTLE)
	_step(desktop, "shift+Tab", "Press me button Does nothing Alt plus P")

	desktop.close()
	assert nvda.process.returncode == 0, nvda.describe()
	nvda.assertClean(logNames=("nvda.log",))


def test_resourceMonitorSettingsPanelSavesAndApplies(desktop: DesktopSession, tmp_path: Path):
	"""Resource Monitor settings panel exposes layer mode, temperature unit, Wi-Fi notification,
	and size notation, saves them to nvda.ini, and applies IEC notation immediately."""
	configDir = _configWithResourceMonitor(tmp_path / "config")
	app = desktop.startApp(desktop.fixture(GTK[0]), title=GTK[1])
	assert app.stdout.readline() == "ready\n"
	desktopSession.activate(GTK[1])
	nvda = desktop.startNVDA(configDir)
	desktop.expect(*AT_START, since=0, timeout=STARTUP_BOUND)

	_step(desktop, "Insert+n", "Preferences sub Menu P 1 of 9")
	_step(desktop, "Return", "Settings... S 1 of 4")
	_step(
		desktop,
		"Return",
		"Linda Settings: General (normal configuration) dialog",
		"Categories: list",
		"General 1 of 19",
	)
	for index, category in enumerate(
		(
			"Speech",
			"Braille",
			"Audio",
			"Sound Themes",
			"Privacy and Security",
			"Vision",
			"Keyboard",
			"Mouse",
			"Review Cursor",
			"Object Presentation",
			"Browse Mode",
			"Document Formatting",
			"Document Navigation",
			"Remote Access",
			"Resource Monitor",
		),
		start=2,
	):
		_step(desktop, "Down", f"{category} {index} of 19")

	# Change all 4 settings from defaults.
	_step(
		desktop,
		"Tab",
		"Lock Resource Monitor layer when the layer command is pressed: combo box once collapsed Alt plus L",
	)
	_step(desktop, "Down", "repeatedly")
	_step(desktop, "Tab", "Temperature unit: combo box Celsius collapsed Alt plus T")
	_step(desktop, "Down", "Fahrenheit")
	_step(
		desktop,
		"Tab",
		"Wi-Fi connect slash disconnect status notification: "
		"combo box Message and sound collapsed Alt plus W",
	)
	_step(desktop, "Up", "Sound")
	_step(
		desktop,
		"Tab",
		"Memory and storage size notation: combo box Alternative (KB, MB, GB) collapsed Alt plus N",
	)
	_step(desktop, "Down", "Verbose (kilobytes, megabytes)")
	_step(desktop, "Down", "IEC (Ki B, Mi B, Gi B)")
	_step(desktop, "Return", *AT_START)

	# Verify report-once mode + IEC notation takes effect immediately.
	desktop.press("Insert+shift+e")
	time.sleep(SETTLE)
	memText = _stepSpoken(desktop, "m")
	assert "Gi B" in memText or "Mi B" in memText, memText
	# Wait past multiPressTimeout so report-once layer expires automatically.
	time.sleep(0.8)
	# Pressing Tab now goes straight to the GTK app.
	_step(desktop, "Tab", "Enable sound check box not checked Alt plus E")

	# Pressing the layer entry command twice in report-once mode locks the layer.
	desktop.press("Insert+shift+e")
	time.sleep(0.15)
	desktop.press("Insert+shift+e")
	time.sleep(SETTLE)
	uptimeText = _stepSpoken(desktop, "u")
	assert any(unit in uptimeText for unit in ("second", "minute", "hour", "day")), uptimeText
	# Layer stays locked for a second distinct command.
	osText = _stepSpoken(desktop, "o")
	assert "kernel" in osText, osText
	desktop.press("Escape")
	time.sleep(SETTLE)

	# Save configuration and verify nvda.ini contents.
	_step(desktop, "Insert+control+c", "Configuration saved")
	saved = (nvda.directory / "config" / "nvda.ini").read_text(encoding="utf-8")
	assert "[resourceMonitor]" in saved, saved
	assert "lockLayerOnFirstPress = False" in saved, saved
	assert "temperatureUnit = fahrenheit" in saved, saved
	assert "wifiStatusNotification = sound" in saved, saved
	assert "memorySizeUnit = iec" in saved, saved

	desktop.close()
	assert nvda.process.returncode == 0, nvda.describe()
	nvda.assertClean(logNames=("nvda.log",))


def test_inputGesturesListsResourceMonitorCommands(tmp_path: Path):
	"""Input Gestures exposes the Resource Monitor category with all bindable commands,
	the default NVDA+Shift+E layer entry gesture, and hides the internal exit-layer script."""
	done = harness.runChild(
		tmp_path,
		"""
		import config
		import languageHandler
		from NVDAState import WritePaths

		WritePaths.configDir = {configDir!r}
		config.initConfigPath()
		config.initialize()
		languageHandler.setLanguage("en")
		import NVDAHelper  # noqa: F401
		import api
		import braille
		import globalCommands
		import globalVars
		import inputCore
		import vision
		from linuxPlatform.desktop import Desktop

		braille.handler = type("B", (), {{"display": None}})()
		vision.handler = type("V", (), {{"getActiveProviderInstances": lambda self: []}})()
		inputCore.initialize()
		desktopObj = Desktop()
		globalVars.desktopObject = desktopObj
		globalVars.focusObject = desktopObj
		globalVars.focusAncestors = []
		mappings = inputCore.manager.getAllGestureMappings(obj=desktopObj, ancestors=[])
		rm = mappings.get("Resource Monitor", {{}})
		result = {{
			"scripts": sorted(info.scriptName for info in rm.values()),
			"layerGestures": [
				info.gestures for info in rm.values() if info.scriptName == "resourceMonitorLayer"
			],
		}}
		inputCore.terminate()
		""".format(configDir=str(tmp_path / "cfg")),
		prepare="appDir",
	)
	done.assertClean()
	assert done.value["scripts"] == [
		"resourceMonitorCpu",
		"resourceMonitorGpu",
		"resourceMonitorGpuMemory",
		"resourceMonitorLayer",
		"resourceMonitorMemory",
		"resourceMonitorStorage",
		"resourceMonitorSummary",
		"resourceMonitorSystem",
		"resourceMonitorUptime",
		"resourceMonitorWifi",
	]
	assert done.value["layerGestures"] == [["kb:e+nvda+shift"]]


def test_layerPrecedenceOverBrowseModeAndSecureModeBlocksCopy(tmp_path: Path):
	"""Active Resource Monitor layer beats browse mode quick-nav keys and blocks clipboard copy
	in secure mode."""
	done = harness.runChild(
		tmp_path,
		"""
		import config
		import languageHandler
		from NVDAState import WritePaths

		WritePaths.configDir = {configDir!r}
		config.initConfigPath()
		config.initialize()
		languageHandler.setLanguage("en")
		import NVDAHelper  # noqa: F401
		import api
		import baseObject
		import braille
		import globalCommands
		import globalVars
		import inputCore
		import scriptHandler
		import tones
		import ui
		import vision
		from linuxPlatform import resourceMonitor
		from linuxPlatform.desktop import Desktop

		braille.handler = type("B", (), {{"display": None, "message": lambda self, text: None}})()
		vision.handler = type("V", (), {{"getActiveProviderInstances": lambda self: []}})()
		tones.beep = lambda *_a, **_kw: None
		inputCore.initialize()

		class FakeTreeInterceptor(baseObject.ScriptableObject):
			isReady = True
			passThrough = False

			@scriptHandler.script(gesture="kb:c")
			def script_fakeCombo(self, gesture):
				pass

		class FakeFocus(Desktop):
			treeInterceptor = FakeTreeInterceptor()

		focus = FakeFocus()
		globalVars.desktopObject = focus
		globalVars.focusObject = focus
		globalVars.focusAncestors = []

		class FakeGesture(inputCore.InputGesture):
			isModifier = False
			def __init__(self, ident):
				self._ident = ident
			def _get_identifiers(self):
				return [self._ident]

		cGesture = FakeGesture("kb:c")
		before = scriptHandler.getScriptName(scriptHandler.findScript(cGesture))

		resourceMonitor.enterLayer()
		during = scriptHandler.getScriptName(scriptHandler.findScript(cGesture))

		# Unrelated key exits the layer before resolving its script.
		xGesture = FakeGesture("kb:x")
		resourceMonitor.controller.decideExecuteGesture(xGesture)
		activeAfterUnrelated = resourceMonitor.controller.isActive
		after = scriptHandler.getScriptName(scriptHandler.findScript(cGesture))

		# Double-press in secure mode must never copy to clipboard.
		spoken = []
		copied = []
		ui.message = lambda text: spoken.append(text)
		api.copyToClip = lambda text, notify=False: copied.append(text) or True
		scriptHandler.getLastScriptRepeatCount = lambda: 1
		globalVars.appArgs.secure = True
		resourceMonitor.reportOrCopy("system", lambda: "secret-os-info")

		result = {{
			"before": before,
			"during": during,
			"activeAfterUnrelated": activeAfterUnrelated,
			"after": after,
			"copied": copied,
			"spoken": spoken,
		}}
		inputCore.terminate()
		""".format(configDir=str(tmp_path / "cfg")),
		prepare="appDir",
	)
	done.assertClean()
	assert done.value["before"] == "fakeCombo"
	assert done.value["during"] == "resourceMonitorCpu"
	assert done.value["activeAfterUnrelated"] is False
	assert done.value["after"] == "fakeCombo"
	assert done.value["copied"] == []
	assert done.value["spoken"] == ["Action unavailable in secure context"]


def _gtkEntryState() -> tuple[str, int]:
	"""Return (text, caretOffset) of the GTK fixture's editable Name entry via AT-SPI."""
	Atspi = desktopSession._atspi()
	desktop = Atspi.get_desktop(0)

	def findEntry(node):
		if node.get_role_name() == "text" and node.get_state_set().contains(Atspi.StateType.EDITABLE):
			return node
		for index in range(node.get_child_count()):
			child = node.get_child_at_index(index)
			if child is not None and (found := findEntry(child)) is not None:
				return found
		return None

	for appIndex in range(desktop.get_child_count()):
		app = desktop.get_child_at_index(appIndex)
		for index in range(app.get_child_count() if app else 0):
			window = app.get_child_at_index(index)
			if window is not None and window.get_name() == GTK[1]:
				entry = findEntry(window)
				assert entry is not None, "the GTK fixture has no editable text field"
				return Atspi.Text.get_text(entry, 0, -1), Atspi.Text.get_caret_offset(entry)
	raise AssertionError("GTK fixture window not found on AT-SPI desktop")


def _waitForEntryText(expected: str, timeout: float = STEP_BOUND) -> None:
	deadline = time.monotonic() + timeout
	while (state := _gtkEntryState())[0] != expected:
		assert time.monotonic() < deadline, f"expected entry text {expected!r}, got {state!r}"
		time.sleep(0.05)


def test_layerKeyCaptureTracksActiveState(tmp_path: Path):
	"""inputHook binds Resource Monitor layer keys only while the layer is active and wakes the
	watcher immediately on enter, exit, unmapped-key passthrough, and report-once expiration."""
	done = harness.runChild(
		tmp_path,
		"""
		import config
		import languageHandler
		from NVDAState import WritePaths

		WritePaths.configDir = {configDir!r}
		config.initConfigPath()
		config.initialize()
		languageHandler.setLanguage("en")
		import NVDAHelper  # noqa: F401
		import braille
		import inputCore
		import tones
		import vision
		from linuxPlatform import inputHook, resourceMonitor

		braille.handler = type("B", (), {{"display": None, "message": lambda self, text: None}})()
		vision.handler = type("V", (), {{"getActiveProviderInstances": lambda self: []}})()
		tones.beep = lambda *_a, **_kw: None
		inputCore.initialize()

		class FakeGesture(inputCore.InputGesture):
			isModifier = False
			def __init__(self, ident):
				self._ident = ident
			def _get_identifiers(self):
				return [self._ident]

		inputHook._findLayerBound()
		inactiveIds = resourceMonitor.activeLayerGestureIdentifiers()
		inactiveBound = len(inputHook._layerBound[1])

		# Entering the layer wakes inputHook and populates all 10 layer GestureKeys.
		inputHook._changed.clear()
		resourceMonitor.enterLayer()
		wokeOnEnter = inputHook._changed.is_set()
		activeIds = resourceMonitor.activeLayerGestureIdentifiers()
		inputHook._findLayerBound()
		activeBound = sorted((sorted(mods), vk, ext) for mods, vk, ext in inputHook._layerBound[1])

		# Exiting via exitLayer wakes inputHook and clears the layer GestureKeys.
		inputHook._changed.clear()
		resourceMonitor.controller.exitLayer(playTone=False)
		wokeOnExit = inputHook._changed.is_set()
		inputHook._findLayerBound()
		afterExitBound = len(inputHook._layerBound[1])

		# Unmapped key deactivation wakes inputHook and clears the layer GestureKeys.
		resourceMonitor.enterLayer()
		inputHook._findLayerBound()
		inputHook._changed.clear()
		resourceMonitor.controller.decideExecuteGesture(FakeGesture("kb:x"))
		wokeOnUnmapped = inputHook._changed.is_set()
		inputHook._findLayerBound()
		afterUnmappedBound = len(inputHook._layerBound[1])

		# Report-once expiration timer wakes inputHook and clears the layer GestureKeys.
		config.conf["resourceMonitor"]["lockLayerOnFirstPress"] = False
		config.conf["keyboard"]["multiPressTimeout"] = 100
		resourceMonitor.enterLayer()
		inputHook._findLayerBound()
		activeReportOnce = len(inputHook._layerBound[1])
		resourceMonitor.controller.decideExecuteGesture(FakeGesture("kb:c"))
		inputHook._changed.clear()
		wokeOnExpire = inputHook._changed.wait(1.0)
		inputHook._findLayerBound()
		afterExpireBound = len(inputHook._layerBound[1])

		result = {{
			"inactiveIds": list(inactiveIds),
			"inactiveBound": inactiveBound,
			"wokeOnEnter": wokeOnEnter,
			"activeIdCount": len(activeIds),
			"activeBound": activeBound,
			"wokeOnExit": wokeOnExit,
			"afterExitBound": afterExitBound,
			"wokeOnUnmapped": wokeOnUnmapped,
			"afterUnmappedBound": afterUnmappedBound,
			"activeReportOnce": activeReportOnce,
			"wokeOnExpire": wokeOnExpire,
			"afterExpireBound": afterExpireBound,
		}}
		inputCore.terminate()
		""".format(configDir=str(tmp_path / "cfg")),
		prepare="appDir",
	)
	done.assertClean()
	v = done.value
	assert v["inactiveIds"] == []
	assert v["inactiveBound"] == 0
	assert v["wokeOnEnter"] is True
	assert v["activeIdCount"] == 10
	assert len(v["activeBound"]) == 10
	# Space, Escape, 'c', 'o', 'g', and Shift+G are all present.
	assert [[], 0x20, False] in v["activeBound"]
	assert [[], 0x1B, False] in v["activeBound"]
	assert [[], ord("C"), False] in v["activeBound"]
	assert [[], ord("O"), False] in v["activeBound"]
	assert [[], ord("G"), False] in v["activeBound"]
	assert [["shift"], ord("G"), False] in v["activeBound"]
	assert v["wokeOnExit"] is True
	assert v["afterExitBound"] == 0
	assert v["wokeOnUnmapped"] is True
	assert v["afterUnmappedBound"] == 0
	assert v["activeReportOnce"] == 10
	assert v["wokeOnExpire"] is True
	assert v["afterExpireBound"] == 0


def test_layerKeysDoNotLeakIntoEditableTextField(desktop: DesktopSession, tmp_path: Path):
	"""Active Resource Monitor layer keys are captured by Linda instead of typing into the focused
	editable field, and normal typing resumes once the layer exits."""
	configDir = _configWithResourceMonitor(tmp_path / "config")
	app = desktop.startApp(desktop.fixture(GTK[0]), title=GTK[1])
	assert app.stdout.readline() == "ready\n"
	desktopSession.activate(GTK[1])
	nvda = desktop.startNVDA(configDir)
	desktop.expect(*AT_START, since=0, timeout=STARTUP_BOUND)

	# Focus the GTK fixture's editable Name entry ("Alice") and place the caret at the end.
	mark = desktop.mark()
	desktop.press("Tab", "Tab", "Tab", "Tab")
	desktop.expect("Name: edit\N{HORIZONTAL ELLIPSIS}", since=mark)
	desktop.press("End")
	time.sleep(SETTLE)
	assert _gtkEntryState() == ("Alice", 5)

	# Enter locked Resource Monitor layer and invoke layer commands while focused in the text field.
	desktop.press("Insert+shift+e")
	time.sleep(SETTLE)

	summaryText = _stepSpoken(desktop, "space")
	assert "RAM used" in summaryText and "CPU at" in summaryText, summaryText
	assert _gtkEntryState() == ("Alice", 5)

	cpuText = _stepSpoken(desktop, "c")
	assert "CPU load" in cpuText, cpuText
	assert _gtkEntryState() == ("Alice", 5)

	memText = _stepSpoken(desktop, "m")
	assert "RAM:" in memText, memText
	assert _gtkEntryState() == ("Alice", 5)

	osText = _stepSpoken(desktop, "o")
	assert "kernel" in osText, osText
	assert _gtkEntryState() == ("Alice", 5)

	gpuMemText = _stepSpoken(desktop, "shift+g")
	assert "GPU" in gpuMemText, gpuMemText
	assert _gtkEntryState() == ("Alice", 5)

	# Escape exits the layer without altering the text field; normal typing then reaches it again.
	desktop.press("Escape")
	time.sleep(SETTLE)
	assert _gtkEntryState() == ("Alice", 5)
	desktop.press("o")
	_waitForEntryText("Aliceo")

	# Re-enter layer; an unmapped key passes through AND releases the layer grabs so 'c' types again.
	desktop.press("Insert+shift+e")
	time.sleep(SETTLE)
	desktop.press("q")
	_waitForEntryText("Aliceoq")
	time.sleep(SETTLE)
	desktop.press("c")
	_waitForEntryText("Aliceoqc")

	desktop.close()
	assert nvda.process.returncode == 0, nvda.describe()
	nvda.assertClean(logNames=("nvda.log",))
