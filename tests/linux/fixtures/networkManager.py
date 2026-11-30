"""A stand-in for NetworkManager on the rig's session bus for testing Linux Wi-Fi status and signals.

Run inside the rig only, where NVDA is pointed at the session bus via DBUS_SYSTEM_BUS_ADDRESS.
Prints "ready" once it owns org.freedesktop.NetworkManager. Each stdin line is a command:
- ``connect <ssid> <strength> <rsn_flags>``: activates wlan0 on an AP and emits StateChanged(100, prev, 0)
- ``disconnect``: disconnects wlan0 and emits StateChanged(30, prev, 0)
- ``wireless <0|1>``: toggles WirelessEnabled and emits PropertiesChanged
- ``remove``: removes wlan0 and emits DeviceRemoved
- ``add``: re-adds wlan0 and emits DeviceAdded
Prints "ok" after flushing each command.
"""

import shlex
import sys

from gi.repository import Gio, GLib

BUS_NAME = "org.freedesktop.NetworkManager"
MANAGER_PATH = "/org/freedesktop/NetworkManager"
MANAGER_IFACE = "org.freedesktop.NetworkManager"
DEVICE_PATH = "/org/freedesktop/NetworkManager/Devices/1"
DEVICE_IFACE = "org.freedesktop.NetworkManager.Device"
WIRELESS_IFACE = "org.freedesktop.NetworkManager.Device.Wireless"
AP_PATH = "/org/freedesktop/NetworkManager/AccessPoint/1"
AP_IFACE = "org.freedesktop.NetworkManager.AccessPoint"

INTROSPECTION = f"""
<node>
	<interface name="{MANAGER_IFACE}">
		<method name="GetDevices">
			<arg name="devices" type="ao" direction="out"/>
		</method>
		<property name="Devices" type="ao" access="read"/>
		<property name="WirelessEnabled" type="b" access="read"/>
		<signal name="DeviceAdded">
			<arg name="device_path" type="o"/>
		</signal>
		<signal name="DeviceRemoved">
			<arg name="device_path" type="o"/>
		</signal>
	</interface>
	<interface name="{DEVICE_IFACE}">
		<property name="DeviceType" type="u" access="read"/>
		<property name="Interface" type="s" access="read"/>
		<property name="State" type="u" access="read"/>
		<signal name="StateChanged">
			<arg name="new_state" type="u"/>
			<arg name="old_state" type="u"/>
			<arg name="reason" type="u"/>
		</signal>
	</interface>
	<interface name="{WIRELESS_IFACE}">
		<property name="ActiveAccessPoint" type="o" access="read"/>
	</interface>
	<interface name="{AP_IFACE}">
		<property name="Ssid" type="ay" access="read"/>
		<property name="Strength" type="y" access="read"/>
		<property name="Flags" type="u" access="read"/>
		<property name="WpaFlags" type="u" access="read"/>
		<property name="RsnFlags" type="u" access="read"/>
	</interface>
</node>
"""


class _MockNetworkManager:
	def __init__(self, connection: Gio.DBusConnection) -> None:
		self.connection = connection
		self.state = {
			"hasDevice": True,
			"wirelessEnabled": True,
			"deviceState": 30,  # NM_DEVICE_STATE_DISCONNECTED
			"activeAp": "/",
			"ssid": b"",
			"strength": 0,
			"flags": 0,
			"wpaFlags": 0,
			"rsnFlags": 0,
		}

	def devices(self) -> list[str]:
		return [DEVICE_PATH] if self.state["hasDevice"] else []

	def handleMethod(self, _conn, _sender, _path, _iface, methodName, _params, invocation):
		if methodName == "GetDevices":
			invocation.return_value(GLib.Variant("(ao)", (self.devices(),)))

	def getProperty(self, _conn, _sender, path, iface, name):
		s = self.state
		propTable = {
			(MANAGER_PATH, MANAGER_IFACE, "Devices"): ("ao", self.devices()),
			(MANAGER_PATH, MANAGER_IFACE, "WirelessEnabled"): ("b", s["wirelessEnabled"]),
			(DEVICE_PATH, DEVICE_IFACE, "DeviceType"): ("u", 2),
			(DEVICE_PATH, DEVICE_IFACE, "Interface"): ("s", "wlan0"),
			(DEVICE_PATH, DEVICE_IFACE, "State"): ("u", s["deviceState"]),
			(DEVICE_PATH, WIRELESS_IFACE, "ActiveAccessPoint"): ("o", s["activeAp"]),
			(AP_PATH, AP_IFACE, "Ssid"): ("ay", s["ssid"]),
			(AP_PATH, AP_IFACE, "Strength"): ("y", s["strength"]),
			(AP_PATH, AP_IFACE, "Flags"): ("u", s["flags"]),
			(AP_PATH, AP_IFACE, "WpaFlags"): ("u", s["wpaFlags"]),
			(AP_PATH, AP_IFACE, "RsnFlags"): ("u", s["rsnFlags"]),
		}
		entry = propTable.get((path, iface, name))
		return GLib.Variant(entry[0], entry[1]) if entry is not None else None

	def runCommand(self, args: list[str]) -> None:
		cmd = args[0]
		handlers = {
			"connect": self._cmdConnect,
			"disconnect": self._cmdDisconnect,
			"wireless": self._cmdWireless,
			"remove": self._cmdRemove,
			"add": self._cmdAdd,
		}
		handler = handlers.get(cmd)
		if handler is not None:
			handler(args)
		self.connection.flush_sync(None)

	def _cmdConnect(self, args: list[str]) -> None:
		oldState = self.state["deviceState"]
		self.state["hasDevice"] = True
		self.state["ssid"] = args[1].encode("utf-8")
		self.state["strength"] = int(args[2])
		self.state["rsnFlags"] = int(args[3], 0)
		self.state["flags"] = 1 if self.state["rsnFlags"] else 0
		self.state["activeAp"] = AP_PATH
		self.state["deviceState"] = 100
		self.connection.emit_signal(
			None, DEVICE_PATH, DEVICE_IFACE, "StateChanged", GLib.Variant("(uuu)", (100, oldState, 0))
		)

	def _cmdDisconnect(self, _args: list[str]) -> None:
		oldState = self.state["deviceState"]
		self.state["activeAp"] = "/"
		self.state["deviceState"] = 30
		self.connection.emit_signal(
			None, DEVICE_PATH, DEVICE_IFACE, "StateChanged", GLib.Variant("(uuu)", (30, oldState, 0))
		)

	def _cmdWireless(self, args: list[str]) -> None:
		enabled = args[1] not in ("0", "false", "False")
		self.state["wirelessEnabled"] = enabled
		self.connection.emit_signal(
			None,
			MANAGER_PATH,
			"org.freedesktop.DBus.Properties",
			"PropertiesChanged",
			GLib.Variant("(sa{sv}as)", (MANAGER_IFACE, {"WirelessEnabled": GLib.Variant("b", enabled)}, [])),
		)

	def _cmdRemove(self, _args: list[str]) -> None:
		self.state["hasDevice"] = False
		self.state["activeAp"] = "/"
		self.state["deviceState"] = 20
		self.connection.emit_signal(
			None, MANAGER_PATH, MANAGER_IFACE, "DeviceRemoved", GLib.Variant("(o)", (DEVICE_PATH,))
		)

	def _cmdAdd(self, _args: list[str]) -> None:
		self.state["hasDevice"] = True
		self.state["deviceState"] = 30
		self.connection.emit_signal(
			None, MANAGER_PATH, MANAGER_IFACE, "DeviceAdded", GLib.Variant("(o)", (DEVICE_PATH,))
		)


def main() -> int:
	connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
	nodeInfo = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION)
	mock = _MockNetworkManager(connection)
	for path, iface, methodCb in (
		(MANAGER_PATH, MANAGER_IFACE, mock.handleMethod),
		(DEVICE_PATH, DEVICE_IFACE, None),
		(DEVICE_PATH, WIRELESS_IFACE, None),
		(AP_PATH, AP_IFACE, None),
	):
		connection.register_object(path, nodeInfo.lookup_interface(iface), methodCb, mock.getProperty, None)

	loop = GLib.MainLoop()

	def acquired(*_args):
		print("ready", flush=True)

	Gio.bus_own_name_on_connection(connection, BUS_NAME, Gio.BusNameOwnerFlags.NONE, acquired, None)

	def onLine(channel, _condition):
		line = channel.readline()
		if not line:
			loop.quit()
			return False
		args = shlex.split(line)
		if args:
			mock.runCommand(args)
		print("ok", flush=True)
		return True

	channel = GLib.IOChannel.unix_new(sys.stdin.fileno())
	GLib.io_add_watch(channel, GLib.PRIORITY_DEFAULT, GLib.IOCondition.IN | GLib.IOCondition.HUP, onLine)
	loop.run()
	return 0


if __name__ == "__main__":
	sys.exit(main())
