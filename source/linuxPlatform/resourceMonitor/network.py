# A part of Linda (NVDA for Linux)
# Covered by the GNU General Public License, version 2 or later (see copying.txt).
# Follows the design of the Resource Monitor add-on for NVDA
# (https://github.com/kefaslungu/resourceMonitor, GPL) by Alex Hall, Joseph Lee,
# Kefas Lungu, Beqa Gozalishvili, Tuukka Ojala, Ethin Probst, Kevin Derome, Wencong,
# Jonathan Rodriguez, and other NVDA contributors.

"""Linux Wi-Fi status queries and live connect/disconnect monitoring.

Queries wireless connections in idiomatic Linux order:
1. NetworkManager on the system D-Bus (``org.freedesktop.NetworkManager``)
2. iwd on the system D-Bus (``net.connman.iwd``)
3. Kernel sysfs (``/sys/class/net/*/wireless``), ``/proc/net/wireless``, and optional ``iw``

Live connect, disconnect, and wireless radio enable/disable notifications subscribe to
NetworkManager (or iwd) signals on a background GLib thread and queue announcements to
NVDA's main event queue, mirroring ``linuxPlatform.power``.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from logHandler import log

from .formatting import getConfigValue, tr
from .gpu import isSecureMode

#: System D-Bus names and interfaces for NetworkManager and iwd.
NM_BUS_NAME = "org.freedesktop.NetworkManager"
NM_OBJECT_PATH = "/org/freedesktop/NetworkManager"
NM_INTERFACE = "org.freedesktop.NetworkManager"
NM_DEVICE_INTERFACE = "org.freedesktop.NetworkManager.Device"
NM_WIRELESS_INTERFACE = "org.freedesktop.NetworkManager.Device.Wireless"
NM_AP_INTERFACE = "org.freedesktop.NetworkManager.AccessPoint"

IWD_BUS_NAME = "net.connman.iwd"
IWD_STATION_INTERFACE = "net.connman.iwd.Station"
IWD_NETWORK_INTERFACE = "net.connman.iwd.Network"
IWD_DIAGNOSTIC_INTERFACE = "net.connman.iwd.StationDiagnostic"
IWD_DEVICE_INTERFACE = "net.connman.iwd.Device"

PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"
OBJECT_MANAGER_INTERFACE = "org.freedesktop.DBus.ObjectManager"

#: Milliseconds to wait for D-Bus calls.
BUS_TIMEOUT_MS = 1000
#: Seconds the main thread waits for the signal monitor thread to stop.
STOP_TIMEOUT = 2.0

#: NetworkManager constants.
NM_DEVICE_TYPE_WIFI = 2
NM_DEVICE_STATE_UNMANAGED = 10
NM_DEVICE_STATE_UNAVAILABLE = 20
NM_DEVICE_STATE_DISCONNECTED = 30
NM_DEVICE_STATE_ACTIVATED = 100
NM_DEVICE_STATE_DEACTIVATING = 110
NM_DEVICE_STATE_FAILED = 120

NM_802_11_AP_FLAGS_PRIVACY = 0x1
NM_802_11_AP_SEC_KEY_MGMT_PSK = 0x100
NM_802_11_AP_SEC_KEY_MGMT_802_1X = 0x200
NM_802_11_AP_SEC_KEY_MGMT_SAE = 0x400
NM_802_11_AP_SEC_KEY_MGMT_OWE = 0x800
NM_802_11_AP_SEC_KEY_MGMT_OWE_TM = 0x1000
NM_802_11_AP_SEC_KEY_MGMT_EAP_SUITE_B_192 = 0x2000

_IWD_SECURITY_NAMES: dict[str, str] = {
	"open": "Open",
	"wep": "WEP",
	"psk": "WPA/WPA2-PSK",
	"8021x": "WPA-Enterprise",
}

_IW_SSID_RE = re.compile(r"^\s*SSID:\s*(.+)$", re.MULTILINE)
_IW_SIGNAL_RE = re.compile(r"^\s*signal:\s*(-?\d+(?:\.\d+)?)\s*dBm", re.MULTILINE)

_queryBusLock = threading.Lock()
_queryBus = None
_monitor: _WifiMonitor | None = None


@dataclass(frozen=True)
class WifiConnection:
	"""One active wireless LAN connection."""

	interface: str
	ssid: str
	signalPercent: int | None = None
	security: str | None = None


@dataclass(frozen=True)
class WifiSnapshot:
	"""Current state of wireless interfaces on the system."""

	hasWirelessDevice: bool
	connections: tuple[WifiConnection, ...]
	backend: str


def decodeSsid(raw: bytes | bytearray | Sequence[int] | str | None) -> str:
	"""Decode an SSID from D-Bus byte array or bytes into UTF-8 text."""
	if raw is None:
		return ""
	if isinstance(raw, str):
		return raw
	if isinstance(raw, (bytes, bytearray)):
		return bytes(raw).decode("utf-8", errors="replace")
	return bytes(int(b) & 0xFF for b in raw).decode("utf-8", errors="replace")


def decodeNmSecurity(flags: int, wpaFlags: int, rsnFlags: int) -> str:
	"""Map NetworkManager access point security flags to a human-readable protocol name."""
	if rsnFlags & NM_802_11_AP_SEC_KEY_MGMT_SAE:
		return "WPA3-SAE"
	if rsnFlags & NM_802_11_AP_SEC_KEY_MGMT_EAP_SUITE_B_192:
		return "WPA3-Enterprise"
	if rsnFlags & (NM_802_11_AP_SEC_KEY_MGMT_OWE | NM_802_11_AP_SEC_KEY_MGMT_OWE_TM):
		return "OWE"
	if rsnFlags & NM_802_11_AP_SEC_KEY_MGMT_802_1X:
		return "WPA2-Enterprise"
	if rsnFlags & NM_802_11_AP_SEC_KEY_MGMT_PSK:
		return "WPA2-PSK"
	if wpaFlags & NM_802_11_AP_SEC_KEY_MGMT_802_1X:
		return "WPA-Enterprise"
	if wpaFlags & NM_802_11_AP_SEC_KEY_MGMT_PSK:
		return "WPA-PSK"
	if flags & NM_802_11_AP_FLAGS_PRIVACY:
		return "WEP"
	# Translators: Wireless network security type when no encryption is used.
	return tr("Open")


def rssiToPercent(rssiDbm: float) -> int:
	"""Convert RSSI in dBm (-100..-50 typical range) to a 0..100 signal percentage."""
	if rssiDbm <= -100.0:
		return 0
	if rssiDbm >= -50.0:
		return 100
	return round(2.0 * (rssiDbm + 100.0))


def _openSystemBus():
	from gi.repository import Gio, GLib

	try:
		address = Gio.dbus_address_get_for_bus_sync(Gio.BusType.SYSTEM, None)
		return Gio.DBusConnection.new_for_address_sync(
			address,
			Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
			None,
			None,
		)
	except GLib.Error as e:
		log.debug(f"No system bus for Wi-Fi status: {e}")
		return None


def _queryConnection():
	global _queryBus
	with _queryBusLock:
		if _queryBus is not None and not _queryBus.is_closed():
			return _queryBus
		_queryBus = _openSystemBus()
		return _queryBus


def _getAllProperties(connection, busName: str, path: str, interface: str) -> dict:
	from gi.repository import GLib

	reply = connection.call_sync(
		busName,
		path,
		PROPERTIES_INTERFACE,
		"GetAll",
		GLib.Variant("(s)", (interface,)),
		GLib.VariantType.new("(a{sv})"),
		0,
		BUS_TIMEOUT_MS,
		None,
	)
	return reply.unpack()[0]


def _queryNetworkManager(connection) -> WifiSnapshot | None:
	from gi.repository import GLib

	try:
		managerProps = _getAllProperties(connection, NM_BUS_NAME, NM_OBJECT_PATH, NM_INTERFACE)
	except GLib.Error as e:
		log.debug(f"NetworkManager unavailable on system bus: {e}")
		return None
	devicePaths = managerProps.get("Devices")
	if devicePaths is None:
		try:
			reply = connection.call_sync(
				NM_BUS_NAME,
				NM_OBJECT_PATH,
				NM_INTERFACE,
				"GetDevices",
				None,
				GLib.VariantType.new("(ao)"),
				0,
				BUS_TIMEOUT_MS,
				None,
			)
			devicePaths = reply.unpack()[0]
		except GLib.Error as e:
			log.debug(f"NetworkManager GetDevices failed: {e}")
			return None
	hasWifi = False
	connections: list[WifiConnection] = []
	for devicePath in devicePaths:
		try:
			devProps = _getAllProperties(connection, NM_BUS_NAME, devicePath, NM_DEVICE_INTERFACE)
		except GLib.Error:
			continue
		if (
			devProps.get("DeviceType") != NM_DEVICE_TYPE_WIFI
			or devProps.get("State") == NM_DEVICE_STATE_UNMANAGED
		):
			continue
		hasWifi = True
		if devProps.get("State") != NM_DEVICE_STATE_ACTIVATED:
			continue
		iface = str(devProps.get("Interface", ""))
		conn = _readNmActiveConnection(connection, devicePath, iface)
		if conn is not None:
			connections.append(conn)
	if not hasWifi:
		# NetworkManager can run beside Wi-Fi it does not manage, set up by ifupdown or by iwd alone, which
		# it lists as unmanaged and knows nothing of: iwd or the kernel says.
		return None
	return WifiSnapshot(hasWirelessDevice=hasWifi, connections=tuple(connections), backend="networkmanager")


def _readNmActiveConnection(connection, devicePath: str, iface: str) -> WifiConnection | None:
	from gi.repository import GLib

	try:
		wifiProps = _getAllProperties(connection, NM_BUS_NAME, devicePath, NM_WIRELESS_INTERFACE)
	except GLib.Error:
		return None
	apPath = wifiProps.get("ActiveAccessPoint")
	if not apPath or apPath == "/":
		return None
	try:
		apProps = _getAllProperties(connection, NM_BUS_NAME, apPath, NM_AP_INTERFACE)
	except GLib.Error:
		return None
	ssid = decodeSsid(apProps.get("Ssid"))
	rawStrength = apProps.get("Strength")
	strength = int(rawStrength) if rawStrength is not None else None
	security = decodeNmSecurity(
		int(apProps.get("Flags", 0)),
		int(apProps.get("WpaFlags", 0)),
		int(apProps.get("RsnFlags", 0)),
	)
	return WifiConnection(interface=iface, ssid=ssid, signalPercent=strength, security=security)


def _queryIwd(connection) -> WifiSnapshot | None:
	from gi.repository import GLib

	try:
		reply = connection.call_sync(
			IWD_BUS_NAME,
			"/",
			OBJECT_MANAGER_INTERFACE,
			"GetManagedObjects",
			None,
			GLib.VariantType.new("(a{oa{sa{sv}}})"),
			0,
			BUS_TIMEOUT_MS,
			None,
		)
	except GLib.Error as e:
		log.debug(f"iwd unavailable on system bus: {e}")
		return None
	objects = reply.unpack()[0]
	hasWifi = False
	connections: list[WifiConnection] = []
	for path, interfaces in objects.items():
		station = interfaces.get(IWD_STATION_INTERFACE)
		if station is None:
			continue
		hasWifi = True
		if station.get("State") != "connected":
			continue
		netPath = station.get("ConnectedNetwork")
		netProps = objects.get(netPath, {}).get(IWD_NETWORK_INTERFACE, {}) if netPath else {}
		ssid = str(netProps.get("Name", ""))
		rawSec = str(netProps.get("Type", "")).casefold()
		security = tr("Open") if rawSec == "open" else _IWD_SECURITY_NAMES.get(rawSec)
		iface = str(interfaces.get(IWD_DEVICE_INTERFACE, {}).get("Name", ""))
		signalPercent = _queryIwdSignal(connection, path)
		connections.append(
			WifiConnection(interface=iface, ssid=ssid, signalPercent=signalPercent, security=security)
		)
	return WifiSnapshot(hasWirelessDevice=hasWifi, connections=tuple(connections), backend="iwd")


def _queryIwdSignal(connection, stationPath: str) -> int | None:
	from gi.repository import GLib

	try:
		reply = connection.call_sync(
			IWD_BUS_NAME,
			stationPath,
			IWD_DIAGNOSTIC_INTERFACE,
			"GetDiagnostics",
			None,
			GLib.VariantType.new("(a{sv})"),
			0,
			BUS_TIMEOUT_MS,
			None,
		)
	except GLib.Error:
		return None
	diag = reply.unpack()[0]
	rssi = diag.get("RSSI")
	return rssiToPercent(float(rssi)) if rssi is not None else None


def _parseProcNetWireless(path: str = "/proc/net/wireless") -> dict[str, int]:
	qualities: dict[str, int] = {}
	try:
		with open(path, encoding="utf-8") as f:
			lines = f.readlines()
	except OSError:
		return qualities
	for line in lines[2:]:
		if ":" not in line:
			continue
		iface, rest = line.split(":", 1)
		fields = rest.split()
		if len(fields) < 2:
			continue
		try:
			linkQuality = float(fields[1].rstrip("."))
		except ValueError:
			continue
		# Linux wireless extensions typically scale link quality 0..70 (or 0..100 on some drivers).
		scale = 70.0 if linkQuality <= 70.0 else 100.0
		qualities[iface.strip()] = max(0, min(100, round(linkQuality / scale * 100.0)))
	return qualities


def _queryIwLink(
	iface: str,
	runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[str | None, int | None]:
	if isSecureMode():
		return None, None
	iwPath = shutil.which("iw")
	if not iwPath:
		return None, None
	try:
		result = runner(
			[iwPath, "dev", iface, "link"],
			capture_output=True,
			text=True,
			timeout=2,
			check=False,
		)
	except (OSError, subprocess.TimeoutExpired):
		return None, None
	if result.returncode != 0 or "Not connected." in result.stdout:
		return None, None
	ssidMatch = _IW_SSID_RE.search(result.stdout)
	signalMatch = _IW_SIGNAL_RE.search(result.stdout)
	ssid = ssidMatch.group(1).strip() if ssidMatch else None
	signalPercent = rssiToPercent(float(signalMatch.group(1))) if signalMatch else None
	return ssid, signalPercent


def _listWirelessIfaces(sysNetRoot: str) -> list[str]:
	if not os.path.isdir(sysNetRoot):
		return []
	try:
		ifaces = sorted(os.listdir(sysNetRoot))
	except OSError:
		return []
	return [
		iface
		for iface in ifaces
		if os.path.isdir(os.path.join(sysNetRoot, iface, "wireless"))
		or os.path.isdir(os.path.join(sysNetRoot, iface, "phy80211"))
	]


def _readKernelWifiConnection(
	sysNetRoot: str,
	iface: str,
	qualities: dict[str, int],
	iwRunner: Callable[..., subprocess.CompletedProcess[str]],
) -> WifiConnection | None:
	operPath = os.path.join(sysNetRoot, iface, "operstate")
	try:
		with open(operPath, encoding="utf-8") as f:
			operState = f.read().strip()
	except OSError:
		operState = ""
	if operState != "up" and iface not in qualities:
		return None
	ssid, iwSignal = _queryIwLink(iface, runner=iwRunner)
	signalPercent = iwSignal if iwSignal is not None else qualities.get(iface)
	if ssid is None and operState != "up":
		return None
	return WifiConnection(interface=iface, ssid=ssid or "", signalPercent=signalPercent, security=None)


def queryKernelWifi(
	sysNetRoot: str = "/sys/class/net",
	procWirelessPath: str = "/proc/net/wireless",
	iwRunner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> WifiSnapshot:
	"""Fallback Wi-Fi status check using kernel sysfs, ``/proc/net/wireless``, and optional ``iw``."""
	wirelessIfaces = _listWirelessIfaces(sysNetRoot)
	if not wirelessIfaces:
		return WifiSnapshot(hasWirelessDevice=False, connections=(), backend="sysfs")
	qualities = _parseProcNetWireless(procWirelessPath)
	connections = [
		conn
		for iface in wirelessIfaces
		if (conn := _readKernelWifiConnection(sysNetRoot, iface, qualities, iwRunner)) is not None
	]
	return WifiSnapshot(hasWirelessDevice=True, connections=tuple(connections), backend="sysfs")


def queryWifiStatus() -> WifiSnapshot:
	"""Query current Linux Wi-Fi status via NetworkManager, iwd, or kernel fallback."""
	connection = _queryConnection()
	if connection is not None:
		nm = _queryNetworkManager(connection)
		if nm is not None:
			return nm
		iwd = _queryIwd(connection)
		if iwd is not None:
			return iwd
	return queryKernelWifi()


def formatWifiStatus(snapshot: WifiSnapshot) -> str:
	"""Format a ``WifiSnapshot`` for speech and clipboard."""
	if not snapshot.hasWirelessDevice:
		# Translators: Reported when no wireless network interfaces are present.
		return tr("No wireless devices.")
	if not snapshot.connections:
		# Translators: Reported when wireless interfaces exist but none are connected.
		return tr("No wireless connections.")
	multiple = len(snapshot.connections) > 1
	parts: list[str] = []
	for conn in snapshot.connections:
		if conn.ssid:
			# Translators: Active Wi-Fi network connection with SSID.
			head = tr("Connected to {ssid}").format(ssid=conn.ssid)
		else:
			# Translators: Active Wi-Fi connection when the SSID is hidden or unavailable.
			head = tr("Connected to wireless network")
		details = [head]
		if conn.signalPercent is not None:
			# Translators: Wi-Fi signal strength percentage.
			details.append(tr("signal strength: {strength}%").format(strength=conn.signalPercent))
		if conn.security:
			# Translators: Wi-Fi security protocol (example: security: WPA2-PSK).
			details.append(tr("security: {security}").format(security=conn.security))
		entry = ", ".join(details) + "."
		if multiple and conn.interface:
			entry = f"{conn.interface}: {entry}"
		parts.append(entry)
	return " ".join(parts)


def _playWifiSound(connected: bool) -> None:
	import globalVars
	import nvwave

	waveName = "connected.wav" if connected else "disconnected.wav"
	wavePath = os.path.join(globalVars.appDir, "waves", waveName)
	if not os.path.isfile(wavePath):
		return
	try:
		nvwave.playWaveFile(wavePath)
	except Exception:
		log.debug("Failed to play Wi-Fi notification wave", exc_info=True)


def notifyWifiEvent(text: str, *, connected: bool) -> None:
	"""Deliver a Wi-Fi connect/disconnect/radio notification respecting user settings."""
	mode = str(getConfigValue("wifiStatusNotification", "both"))
	if mode == "off":
		return
	if mode in ("message", "both"):
		import ui

		ui.message(text)
	if mode in ("sound", "both"):
		_playWifiSound(connected)


def _queueNotification(text: str, *, connected: bool) -> None:
	import queueHandler

	queueHandler.queueFunction(queueHandler.eventQueue, notifyWifiEvent, text, connected=connected)


class _WifiMonitor:
	"""Listens for NetworkManager and iwd D-Bus signals on a dedicated GLib thread."""

	def __init__(self) -> None:
		from gi.repository import GLib

		self._context = GLib.MainContext.new()
		self._loop = GLib.MainLoop.new(self._context, False)
		self._connection = None
		self._subscriptions: list[int] = []
		self._wifiDevices: set[str] = set()
		self._connectedSsids: dict[str, str] = {}
		self._wirelessEnabled: bool | None = None
		self._iwdConnectedSsids: dict[str, str] = {}
		#: Each iwd station's state, by path, as its last PropertiesChanged gave it.
		self._iwdStates: dict[str, str] = {}
		self.thread = threading.Thread(target=self._run, name="lindaWifi", daemon=True)

	def _run(self) -> None:
		self._context.push_thread_default()
		try:
			if self._subscribe():
				self._loop.run()
		except Exception:
			log.exception("Wi-Fi monitor failed")
		finally:
			self._cleanup()
			self._context.pop_thread_default()

	def _cleanup(self) -> None:
		from gi.repository import GLib

		if self._connection is not None:
			for subId in self._subscriptions:
				self._connection.signal_unsubscribe(subId)
			self._subscriptions.clear()
			try:
				self._connection.close_sync(None)
			except GLib.Error:
				log.debug("Closing Wi-Fi monitor bus connection failed", exc_info=True)
			self._connection = None

	def _subscribe(self) -> bool:
		from gi.repository import Gio

		self._connection = _openSystemBus()
		if self._connection is None:
			return False
		self._seedNetworkManager()
		self._seedIwd()
		self._subscriptions.append(
			self._connection.signal_subscribe(
				NM_BUS_NAME,
				NM_DEVICE_INTERFACE,
				"StateChanged",
				None,
				None,
				Gio.DBusSignalFlags.NONE,
				self._onNmDeviceStateChanged,
			)
		)
		self._subscriptions.append(
			self._connection.signal_subscribe(
				NM_BUS_NAME,
				PROPERTIES_INTERFACE,
				"PropertiesChanged",
				NM_OBJECT_PATH,
				NM_INTERFACE,
				Gio.DBusSignalFlags.NONE,
				self._onNmPropertiesChanged,
			)
		)
		self._subscriptions.append(
			self._connection.signal_subscribe(
				NM_BUS_NAME,
				NM_INTERFACE,
				"DeviceAdded",
				NM_OBJECT_PATH,
				None,
				Gio.DBusSignalFlags.NONE,
				self._onNmDeviceAdded,
			)
		)
		self._subscriptions.append(
			self._connection.signal_subscribe(
				NM_BUS_NAME,
				NM_INTERFACE,
				"DeviceRemoved",
				NM_OBJECT_PATH,
				None,
				Gio.DBusSignalFlags.NONE,
				self._onNmDeviceRemoved,
			)
		)
		self._subscriptions.append(
			self._connection.signal_subscribe(
				IWD_BUS_NAME,
				PROPERTIES_INTERFACE,
				"PropertiesChanged",
				None,
				IWD_STATION_INTERFACE,
				Gio.DBusSignalFlags.NONE,
				self._onIwdStationChanged,
			)
		)
		return True

	def _seedNetworkManager(self) -> None:
		from gi.repository import GLib

		try:
			props = _getAllProperties(self._connection, NM_BUS_NAME, NM_OBJECT_PATH, NM_INTERFACE)
		except GLib.Error:
			return
		enabled = props.get("WirelessEnabled")
		if isinstance(enabled, bool):
			self._wirelessEnabled = enabled
		for devicePath in props.get("Devices", ()):
			self._inspectNmDevice(devicePath)

	def _inspectNmDevice(self, devicePath: str) -> bool:
		from gi.repository import GLib

		try:
			devProps = _getAllProperties(self._connection, NM_BUS_NAME, devicePath, NM_DEVICE_INTERFACE)
		except GLib.Error:
			return False
		if devProps.get("DeviceType") != NM_DEVICE_TYPE_WIFI:
			return False
		self._wifiDevices.add(devicePath)
		if devProps.get("State") == NM_DEVICE_STATE_ACTIVATED:
			conn = _readNmActiveConnection(self._connection, devicePath, str(devProps.get("Interface", "")))
			if conn is not None:
				self._connectedSsids[devicePath] = conn.ssid
		return True

	def _seedIwd(self) -> None:
		from gi.repository import GLib

		try:
			reply = self._connection.call_sync(
				IWD_BUS_NAME,
				"/",
				OBJECT_MANAGER_INTERFACE,
				"GetManagedObjects",
				None,
				GLib.VariantType.new("(a{oa{sa{sv}}})"),
				0,
				BUS_TIMEOUT_MS,
				None,
			)
		except GLib.Error:
			return
		objects = reply.unpack()[0]
		for path, interfaces in objects.items():
			station = interfaces.get(IWD_STATION_INTERFACE)
			if station is None or station.get("State") != "connected":
				continue
			netPath = station.get("ConnectedNetwork")
			netProps = objects.get(netPath, {}).get(IWD_NETWORK_INTERFACE, {}) if netPath else {}
			self._iwdConnectedSsids[path] = str(netProps.get("Name", ""))

	def _onNmPropertiesChanged(self, _conn, _sender, _path, _iface, _signal, parameters) -> None:
		_ifaceName, changed, _invalidated = parameters.unpack()
		if "WirelessEnabled" not in changed:
			return
		enabled = bool(changed["WirelessEnabled"])
		if self._wirelessEnabled is enabled:
			return
		self._wirelessEnabled = enabled
		if enabled:
			# Translators: Announced when a wireless network device is enabled.
			_queueNotification(tr("A wireless device has been enabled"), connected=True)
		else:
			# Translators: Announced when a wireless network device is disabled.
			_queueNotification(tr("A wireless device has been disabled"), connected=False)

	def _onNmDeviceAdded(self, _conn, _sender, _path, _iface, _signal, parameters) -> None:
		(devicePath,) = parameters.unpack()
		if self._inspectNmDevice(devicePath):
			_queueNotification(tr("A wireless device has been enabled"), connected=True)

	def _onNmDeviceRemoved(self, _conn, _sender, _path, _iface, _signal, parameters) -> None:
		(devicePath,) = parameters.unpack()
		if devicePath in self._wifiDevices:
			self._wifiDevices.discard(devicePath)
			self._connectedSsids.pop(devicePath, None)
			_queueNotification(tr("A wireless device has been disabled"), connected=False)

	def _onNmDeviceStateChanged(self, _conn, _sender, path, _iface, _signal, parameters) -> None:
		newState, oldState, _reason = parameters.unpack()
		if path not in self._wifiDevices and not self._inspectNmDevice(path):
			return
		if newState == NM_DEVICE_STATE_ACTIVATED and oldState != NM_DEVICE_STATE_ACTIVATED:
			conn = _readNmActiveConnection(self._connection, path, "")
			ssid = conn.ssid if conn is not None else ""
			self._connectedSsids[path] = ssid
			if ssid:
				# Translators: Announced when connecting to a Wi-Fi network.
				text = tr("Connected to {ssid}").format(ssid=ssid)
			else:
				# Translators: Announced when connecting to a Wi-Fi network without a visible SSID.
				text = tr("Connected to wireless network")
			_queueNotification(text, connected=True)
		elif newState in (NM_DEVICE_STATE_DISCONNECTED, NM_DEVICE_STATE_UNAVAILABLE, NM_DEVICE_STATE_FAILED):
			prevSsid = self._connectedSsids.pop(path, None)
			if prevSsid is not None or oldState in (NM_DEVICE_STATE_ACTIVATED, NM_DEVICE_STATE_DEACTIVATING):
				if prevSsid:
					# Translators: Announced when disconnecting from a Wi-Fi network.
					text = tr("Disconnected from {ssid}").format(ssid=prevSsid)
				else:
					# Translators: Announced when disconnecting from a Wi-Fi network.
					text = tr("Disconnected from wireless network")
				_queueNotification(text, connected=False)

	def _onIwdStationChanged(self, _conn, _sender, path, _iface, _signal, parameters) -> None:
		from gi.repository import GLib

		_ifaceName, changed, _invalidated = parameters.unpack()
		state = changed.get("State")
		previous = self._iwdStates.get(path)
		if state is not None:
			self._iwdStates[path] = state
		if state == "connected":
			# iwd sends ConnectedNetwork with "connecting", so "connected" comes with State alone.
			netPath = changed.get("ConnectedNetwork")
			if not netPath:
				try:
					stationProps = _getAllProperties(
						self._connection, IWD_BUS_NAME, path, IWD_STATION_INTERFACE
					)
					netPath = stationProps.get("ConnectedNetwork")
				except GLib.Error:
					netPath = None
			ssid = ""
			if netPath:
				try:
					netProps = _getAllProperties(
						self._connection,
						IWD_BUS_NAME,
						netPath,
						IWD_NETWORK_INTERFACE,
					)
					ssid = str(netProps.get("Name", ""))
				except GLib.Error:
					ssid = ""
			self._iwdConnectedSsids[path] = ssid
			if previous == "roaming":
				# Moved to another access point of the network it was connected to, and never left it.
				return
			text = (
				tr("Connected to {ssid}").format(ssid=ssid) if ssid else tr("Connected to wireless network")
			)
			_queueNotification(text, connected=True)
		elif state == "disconnected":
			prevSsid = self._iwdConnectedSsids.pop(path, None)
			if prevSsid is not None:
				text = (
					tr("Disconnected from {ssid}").format(ssid=prevSsid)
					if prevSsid
					else tr("Disconnected from wireless network")
				)
				_queueNotification(text, connected=False)

	def stop(self) -> None:
		if not self.thread.is_alive():
			return
		from gi.repository import GLib

		source = GLib.idle_source_new()
		source.set_callback(lambda *_args: self._loop.quit() or GLib.SOURCE_REMOVE)
		source.attach(self._context)
		self.thread.join(STOP_TIMEOUT)


def startMonitor() -> None:
	"""Start listening for Linux Wi-Fi connect/disconnect signals on the system D-Bus."""
	global _monitor
	if _monitor is not None:
		return
	_monitor = _WifiMonitor()
	_monitor.thread.start()


def stopMonitor() -> None:
	"""Stop the Wi-Fi monitor thread and close the cached query bus connection."""
	global _monitor, _queryBus
	monitor, _monitor = _monitor, None
	if monitor is not None:
		monitor.stop()
	with _queryBusLock:
		bus, _queryBus = _queryBus, None
	if bus is not None:
		from gi.repository import GLib

		try:
			bus.close_sync(None)
		except GLib.Error:
			log.debug("Closing Wi-Fi query bus connection failed", exc_info=True)
