"""The layout sway gives linda-keyd's keyboard, read over sway's IPC: layout descriptions named again
through xkbcommon's registry, the group followed through sway's input events, the notice when that
keyboard's layout is not the user's keyboard's, and whether sway lists it and takes its events.

Most tests run the feed in a child against a stand-in for sway's IPC that lists what sway 1.12's
ipc_json_describe_input lists for devices libinput reads, which the rig cannot have. The tests marked
for sway run the feed against the rig's headless sway, with virtual keyboards of the test's own;
the one test for the X session runs those there. Run under the rig:

	nix develop . -c tests/linux/rig python3 -m pytest tests/linux/test_swayLayout.py
"""

import os
import re
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import harness
import pytest
import waylandKeyboard
from test_desktopLayout import standIn

#: Within which a change must reach onChange while the main thread is kept busy.
CHANGE_BOUND = 0.1
#: Switches each busy test makes.
SWITCHES = 5
DEBUG = 10
NOTICE = "The desktop gives linda-keyd's keyboard another layout than your keyboard."
US_NOTICE = "NVDA cannot find this desktop's keyboard layout, so it reads keys as US English."
LINDA = "19561:28260:Linda_virtual_keyboard"
#: The identifier sway gives every zwp_virtual_keyboard_v1, the only keyboards the rig's sway has.
RIG_KEYBOARD = "0:0:wlr_virtual_keyboard_v1"
#: sway's repeat for a keyboard its configuration says nothing of: 600 ms, then 25 a second.
SWAY_REPEAT = [True, 0.6, 0.04]
#: Every record the module may make.
ALLOWED_RECORDS = [
	re.compile(p)
	for p in (
		r"Keyboard layout from (sway|localed|environment): [\w-]+( [\w-]+)?",
		r"Keyboard layout: xkbcommon's registry has no layout sway calls .+, so localed's layout is taken",
		r"Keyboard layout: sway lists no keyboard with a layout, so localed's layout is taken",
		(
			r"Keyboard layout: sway lists none of the session's keyboards, as while a text console is in "
			r"front, so the layout it gave last is kept"
		),
		r"Keyboard layout from (sway|localed|environment) again: [\w-]+( [\w-]+)?",
		r"Keyboard layout: sway's IPC connection ended",
		r"Keyboard layout: sway did not list its inputs: \w+",
		r"Keyboard layout: \d+ sway sockets with a running sway, so none is taken",
		r"Keyboard layout: the registry [\w.]+ could not be read",
		r"Keyboard layout: the kernel's input devices could not be read: \w+",
	)
]

#: Before each child's code: the module, a recording onChange, and a stand-in for sway's IPC.
PRELUDE = r"""
import json, os, socket, struct, tempfile, threading, time
from logHandler import log
log.setLevel(log.DEBUG)
from linuxPlatform.keys import swayLayout

changes = []
HEADER = struct.Struct("=6sII")
EVENT_INPUT = 0x80000015


def onChange(snapshot):
	changes.append((time.monotonic(), threading.current_thread().name, snapshot))


def plain(snapshot):
	repeat = None if snapshot.repeat is None else list(snapshot.repeat)
	return [
		list(snapshot.names), snapshot.group, repeat, snapshot.locksGuess, snapshot.source,
		snapshot.inputMethod, snapshot.notice,
	]


def busy(seconds):
	end = time.monotonic() + seconds
	count = 0
	while time.monotonic() < end:
		count += 1


def feedThreads():
	return [t.name for t in threading.enumerate() if t.name == "lindaKeyboardLayout"]


def keyboard(identifier, names, active=0, libinput=True, sendEvents="enabled", delay=600, rate=25):
	# As sway 1.12's ipc_json_describe_input describes a keyboard.
	vendor, product, name = identifier.split(":", 2)
	entry = {
		"identifier": identifier, "name": name.replace("_", " "), "type": "keyboard",
		"repeat_delay": delay, "repeat_rate": rate, "xkb_layout_names": names,
	}
	if names:
		entry["xkb_active_layout_index"], entry["xkb_active_layout_name"] = active, names[active]
	if libinput:
		entry["libinput"] = {"send_events": sendEvents}
		entry["vendor"], entry["product"] = int(vendor), int(product)
	return entry


LINDA = "19561:28260:Linda_virtual_keyboard"
AT = "1:1:AT_Translated_Set_2_keyboard"
LOGITECH = "1133:49970:Logitech_USB_Keyboard"
THINKPAD = "6058:20564:ThinkPad_Extra_Buttons"
POWER = "0:1:Power_Button"
PROGRAM = "0:0:wlr_virtual_keyboard_v1"
POINTER = {"identifier": "2:7:SynPS/2_Synaptics_TouchPad", "name": "SynPS/2 Synaptics TouchPad", "type": "pointer"}
#: A full keyboard's KEY bitmap as a 64-bit kernel lists it.
FULL_KEYS = "1000000000007 ff9f207ac14057ff febeffdfffefffff fffffffffffffffe"


def kernelDevice(identifier, keys=FULL_KEYS, types="120013", sysfs="/devices/platform/i8042/serio0/input/input3", name=None):
	# As the kernel lists a device in /proc/bus/input/devices.
	vendor, product, swayName = identifier.split(":", 2)
	name = swayName.replace("_", " ") if name is None else name
	return (
		f"I: Bus=0003 Vendor={int(vendor):04x} Product={int(product):04x} Version=0111\n"
		f'N: Name="{name}"\nP: Phys=\nS: Sysfs={sysfs}\nU: Uniq=\nH: Handlers=kbd event3 \nB: PROP=0\n'
		f"B: EV={types}\nB: KEY={keys}\nB: MSC=10\n\n"
	)


def kernelDevices(*devices):
	path = os.path.join(tempfile.mkdtemp(prefix="devices", dir="/tmp"), "devices")
	with open(path, "wb") as file:
		file.write("".join(devices).encode())
	swayLayout.INPUT_DEVICES = path


POWER_DEVICE = kernelDevice(POWER, "10000000000000 0", "3", "/devices/LNXSYSTM:00/LNXPWRBN:00/input/input2")
kernelDevices(
	kernelDevice(AT),
	POWER_DEVICE,
	kernelDevice(LINDA, sysfs="/devices/virtual/input/input31"),
	kernelDevice("1133:49970:USB_Keyboard", sysfs="/devices/pci0000:00/0000:00:14.0/usb3/3-1/input/input5"),
)


def swayCommand(text):
	# What swaymsg sends.
	with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
		s.settimeout(5)
		s.connect(os.environ["SWAYSOCK"])
		data = text.encode()
		s.sendall(HEADER.pack(b"i3-ipc", len(data), 0) + data)
		reply = b""
		while len(reply) < HEADER.size:
			reply += s.recv(4096)
		_magic, size, _type = HEADER.unpack(reply[:HEADER.size])
		while len(reply) < HEADER.size + size:
			reply += s.recv(4096)
	results = json.loads(reply[HEADER.size:])
	assert all(r["success"] for r in results), results


class FakeSway:
	# sway's IPC as far as the feed uses it: SUBSCRIBE, GET_INPUTS and input events.

	def __init__(self, inputs):
		self.inputs = inputs
		self.listings = 0
		#: The kinds of message each connection sent, in order.
		self.orders = []
		self.subscribers = []
		self.lock = threading.Lock()
		self.directory = tempfile.mkdtemp(prefix="sway", dir="/tmp")
		self.path = os.path.join(self.directory, "sway-ipc.sock")
		self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
		self.server.bind(self.path)
		self.server.listen()
		threading.Thread(target=self._accept, name="fakeSway", daemon=True).start()

	def _accept(self):
		while True:
			try:
				client, _address = self.server.accept()
			except OSError:
				return
			threading.Thread(target=self._serve, args=(client,), name="fakeSway", daemon=True).start()

	def _exactly(self, client, size):
		data = b""
		while len(data) < size:
			chunk = client.recv(size - len(data))
			if not chunk:
				return None
			data += chunk
		return data

	def _serve(self, client):
		order = []
		with self.lock:
			self.orders.append(order)
		try:
			while True:
				header = self._exactly(client, HEADER.size)
				if header is None:
					return
				_magic, size, kind = HEADER.unpack(header)
				if size:
					self._exactly(client, size)
				order.append(kind)
				if kind == 2:
					with self.lock:
						self.subscribers.append(client)
					self.send(client, 2, {"success": True})
				elif kind == 100:
					with self.lock:
						self.listings += 1
						listing = json.loads(json.dumps(self.inputs))
					self.send(client, 100, listing)
		except OSError:
			pass

	def send(self, client, kind, value):
		data = json.dumps(value).encode()
		with self.lock:
			client.sendall(HEADER.pack(b"i3-ipc", len(data), kind) + data)

	def emit(self, change, entry):
		for client in list(self.subscribers):
			try:
				self.send(client, EVENT_INPUT, {"change": change, "input": entry})
			except OSError:
				# A feed that has stopped.
				self.subscribers.remove(client)

	def emitTogether(self, change, entries):
		# Events that reach the feed's socket before it reads the first of them.
		data = b""
		for entry in entries:
			event = json.dumps({"change": change, "input": entry}).encode()
			data += HEADER.pack(b"i3-ipc", len(event), EVENT_INPUT) + event
		with self.lock:
			for client in self.subscribers:
				client.sendall(data)

	def hangUp(self):
		for client in list(self.subscribers):
			client.shutdown(socket.SHUT_RDWR)

	def close(self):
		self.server.close()
		os.unlink(self.path)
		os.rmdir(self.directory)


def started(feed):
	snapshot = feed.start(onChange)
	feed.stop()
	return plain(snapshot)

"""


def snap(
	names: tuple[str, str, str, str, str],
	group: int = 0,
	repeat: list | None = SWAY_REPEAT,
	locks: int | None = None,
	source: str = "sway",
	inputMethod: bool = False,
	notice: str | None = None,
) -> list:
	return [list(names), group, repeat, locks, source, inputMethod, notice]


def names(layout: str, variant: str = "", model: str = "pc105") -> tuple[str, str, str, str, str]:
	return ("evdev", model, layout, variant, "")


def noSystemBus() -> dict[str, str | None]:
	return {
		"XKB_DEFAULT_LAYOUT": None,
		"XKB_DEFAULT_VARIANT": None,
		"XKB_DEFAULT_OPTIONS": None,
		"XKB_DEFAULT_MODEL": None,
		"XKB_DEFAULT_RULES": None,
		"SWAYSOCK": None,
	}


def moduleRecords(result) -> list[str]:
	return [
		e["message"]
		for e in result.events
		if e["kind"] == "log" and (e.get("codepath") or "").startswith("linuxPlatform.keys.swayLayout")
	]


def runFeed(tmp_path: Path, code: str, env: dict[str, str | None] | None = None, **clean) -> object:
	result = harness.runChild(
		tmp_path, PRELUDE + code, env={**noSystemBus(), **(env or {})}, recordLevel=DEBUG, timeout=120
	)
	result.assertClean(**clean)
	for message in moduleRecords(result):
		assert any(p.fullmatch(message) for p in ALLOWED_RECORDS), f"an unexpected record: {message!r}"
	return result


def test_descriptionsNameTheirLayouts(tmp_path: Path):
	"""What sway reports is xkb_keymap_layout_get_name of the keymap it compiled, the name the symbols
	file gives its group; each must be found again in the registry, which is experiment E21's second
	half, run over every layout and variant the registry lists."""
	result = runFeed(
		tmp_path,
		r"""
from xkbcommon import xkb
from xkbcommon._ffi import ffi, lib

known = swayLayout.registry()
context = xkb.Context()
nowhere, elsewhere, compiled = [], [], 0
import xml.etree.ElementTree as ElementTree
entries = []
for directory in swayLayout._includePaths():
	main = os.path.join(directory, "rules", "evdev.xml")
	if os.path.isfile(main):
		for path in (main, os.path.join(directory, "rules", "evdev.extras.xml")):
			for layout in ElementTree.parse(path).getroot().iterfind("layoutList/layout"):
				name = layout.findtext("configItem/name")
				entries.append((name, ""))
				entries.extend((name, v.findtext("configItem/name")) for v in layout.iterfind("variantList/variant"))
		break
for layout, variant in entries:
	try:
		keymap = context.keymap_new_from_names(layout=layout, variant=variant)
	except xkb.XKBKeymapCreationFailure:
		continue
	compiled += 1
	# The binding decodes names as ASCII, which some are not.
	description = ffi.string(lib.xkb_keymap_layout_get_name(keymap._keymap, 0)).decode()
	found = known.get(description)
	if found is None:
		nowhere.append([layout, variant, description])
	elif found != (layout, variant):
		elsewhere.append([layout, variant])
result = {
	"named": {d: list(known.get(d) or ()) for d in (
		"Polish", "English (US)", "Polish (programmer Dvorak)", "German (no dead keys)", "Klingon",
	)},
	"entries": len(entries),
	"compiled": compiled,
	"nowhere": nowhere,
	"elsewhere": elsewhere,
}
""",
		ignoring=("stderr",),
	)
	value = result.value
	assert value["named"] == {
		"Polish": ["pl", ""],
		"English (US)": ["us", ""],
		"Polish (programmer Dvorak)": ["pl", "dvp"],
		"German (no dead keys)": ["de", "nodeadkeys"],
		"Klingon": [],
	}
	assert value["entries"] > 700 and value["compiled"] >= value["entries"] - 1
	assert value["nowhere"] == []
	# Sun's layouts in the extras call their first group English (US); two variants share a
	# description with another; Mara is listed under two layouts.
	odd = [e for e in value["elsewhere"] if not e[1].startswith("sun_type")]
	assert sorted(odd) == [["hr", "glagyz"], ["in", "mara"], ["ru", "ruintl_en"]], value["elsewhere"]


def test_userRulesDoNotHideTheSystems(tmp_path: Path):
	"""xkbcommon looks in $XDG_CONFIG_HOME/xkb before the system's root, and libxkbcommon's way to add
	a layout of one's own is an evdev.xml there that lists only that layout."""
	rules = tmp_path / "config" / "xkb" / "rules"
	rules.mkdir(parents=True)
	(rules / "evdev.xml").write_text(
		"""<?xml version="1.0" encoding="UTF-8"?>
<xkbConfigRegistry version="1.1">
  <layoutList>
    <layout>
      <configItem><name>mine</name><description>Mine</description></configItem>
      <variantList>
        <variant><configItem><name>other</name><description>Mine (other)</description></configItem></variant>
      </variantList>
    </layout>
  </layoutList>
</xkbConfigRegistry>
"""
	)
	(rules / "evdev.extras.xml").write_text("<xkbConfigRegistry")
	result = runFeed(
		tmp_path,
		r"""
known = swayLayout.registry()
result = {
	"paths": swayLayout._includePaths()[:1],
	"named": {d: list(known.get(d) or ()) for d in ("Mine", "Mine (other)", "Polish", "English (US)")},
}
sway = FakeSway([keyboard(LINDA, ["Polish", "Mine (other)"])])
result["feed"] = started(swayLayout.SwayLayoutFeed(sway.path))
sway.close()
""",
		env={"XDG_CONFIG_HOME": str(tmp_path / "config")},
	)
	assert result.value == {
		"paths": [str(tmp_path / "config" / "xkb")],
		"named": {
			"Mine": ["mine", ""],
			"Mine (other)": ["mine", "other"],
			"Polish": ["pl", ""],
			"English (US)": ["us", ""],
		},
		"feed": snap(names("pl,mine", ",other")),
	}
	assert "Keyboard layout: the registry evdev.extras.xml could not be read" in moduleRecords(result)


def test_perIdentifierConfigurationGivesTheNotice(tmp_path: Path):
	result = runFeed(
		tmp_path,
		r"""
cases = {
	# input 1:1:AT_Translated_Set_2_keyboard xkb_layout pl, and nothing for other keyboards.
	"perIdentifier": [keyboard(LINDA, ["English (US)"]), POINTER, keyboard(AT, ["Polish"]), keyboard(POWER, ["English (US)"])],
	# The same, with linda-keyd's keyboard named as well: the firmware's buttons stay on US.
	"bothNamed": [keyboard(LINDA, ["Polish"]), keyboard(AT, ["Polish"]), keyboard(POWER, ["English (US)"])],
	# input type:keyboard xkb_layout pl,us, then a switch to us.
	"byType": [
		keyboard(LINDA, ["Polish", "English (US)"], 1, delay=250, rate=40),
		keyboard(AT, ["Polish", "English (US)"], 1),
	],
	# Two keyboards of the user's with layouts of their own: one is linda-keyd's.
	"twoKeyboards": [keyboard(LINDA, ["English (US)"]), keyboard(AT, ["Polish"]), keyboard("1133:49970:USB_Keyboard", ["English (US)"])],
	# A program's virtual keyboard is not one linda-keyd holds.
	"programKeyboard": [keyboard(LINDA, ["English (US)"]), keyboard(PROGRAM, ["Polish"], libinput=False), keyboard(AT, ["English (US)"])],
	"variant": [keyboard(LINDA, ["Polish (programmer Dvorak)", "German (no dead keys)"]), keyboard(AT, ["Polish"])],
	"noRepeat": [keyboard(LINDA, ["Polish"], rate=0)],
	# A USB keyboard named alone: its Consumer Control node is a keyboard to sway and stays on US.
	"consumerControl": [keyboard(LINDA, ["English (US)"]), keyboard(LOGITECH, ["Polish"]), keyboard(LOGITECH + "_Consumer_Control", ["English (US)"])],
	# A ThinkPad's keyboard named alone: its Extra Buttons stay on US.
	"thinkPad": [keyboard(LINDA, ["English (US)"]), keyboard(AT, ["Polish"]), keyboard(THINKPAD, ["English (US)"]), keyboard(POWER, ["English (US)"])],
	# A keyboard the kernel's list does not have is taken as one the helper may hold.
	"notInKernelList": [keyboard(LINDA, ["English (US)"]), keyboard(AT, ["Polish"]), keyboard("1133:1:Elsewhere", ["English (US)"])],
}
kernelDevices(
	kernelDevice(AT),
	POWER_DEVICE,
	kernelDevice("1133:49970:USB_Keyboard", sysfs="/devices/pci0000:00/0000:00:14.0/usb3/3-2/3-2:1.0/input/input4"),
	kernelDevice(LOGITECH, sysfs="/devices/pci0000:00/0000:00:14.0/usb3/3-1/3-1:1.0/input/input5"),
	kernelDevice(LOGITECH + "_Consumer_Control", "1f 0 0 0 0 0 10000002", "13", "/devices/pci0000:00/0000:00:14.0/usb3/3-1/3-1:1.1/input/input6"),
	kernelDevice(THINKPAD, "18040000 0 10000000000000 0 1501b00002c05 0 e000000000000 0", "33", "/devices/platform/thinkpad_acpi/input/input7"),
)
result = {}
for name, inputs in cases.items():
	sway = FakeSway(inputs)
	result[name] = started(swayLayout.SwayLayoutFeed(sway.path))
	sway.close()
# Where the kernel's list cannot be read, the firmware's buttons alone are left out.
swayLayout.INPUT_DEVICES = "/proc/no-such-list"
sway = FakeSway(cases["consumerControl"])
result["noKernelList"] = started(swayLayout.SwayLayoutFeed(sway.path))
sway.close()
result["threads"] = feedThreads()
""",
	)
	assert result.value == {
		"perIdentifier": snap(names("us"), notice=NOTICE),
		"bothNamed": snap(names("pl")),
		"byType": snap(names("pl,us", ","), group=1, repeat=[True, 0.25, 0.025]),
		"twoKeyboards": snap(names("us")),
		"programKeyboard": snap(names("us")),
		"variant": snap(names("pl,de", "dvp,nodeadkeys"), notice=NOTICE),
		"noRepeat": snap(names("pl"), repeat=[False, 0.6, 0.04]),
		"consumerControl": snap(names("us"), notice=NOTICE),
		"thinkPad": snap(names("us"), notice=NOTICE),
		"notInKernelList": snap(names("us")),
		"noKernelList": snap(names("us")),
		"threads": [],
	}
	assert (
		"Keyboard layout: the kernel's input devices could not be read: FileNotFoundError"
		in moduleRecords(result)
	)


def test_keyboardsTheHelperMayHold(tmp_path: Path):
	"""The kernel's list read as the helper's assess reads a device, and each device named as sway
	names it."""
	result = runFeed(
		tmp_path,
		r"""
kernelDevices(
	kernelDevice(AT),
	POWER_DEVICE,
	kernelDevice(LINDA, sysfs="/devices/virtual/input/input31"),
	# Another remapper's keyboard, made through uinput.
	kernelDevice("4062:1:keyd_virtual_keyboard", sysfs="/devices/virtual/input/input40"),
	# A Bluetooth keyboard through uhid has a parent.
	kernelDevice("1133:45890:K380", sysfs="/devices/virtual/misc/uhid/0005:046D:B342.0001/input/input25"),
	# A keyboard with a touchpad.
	kernelDevice("1133:16420:Logitech_K400", types="17"),
	kernelDevice("1:2:Lid_Switch", "0", "21"),
	# What a 32-bit kernel lists.
	kernelDevice("1:3:Old_Keyboard", "7 ff9f207a c14057ff febeffdf ffefffff ffffffff fffffffe"),
	# sway strips the name and puts _ for spaces and every byte that is not printable ASCII.
	kernelDevice("2:4:x", name=" Klawiatura Ł\tdwa  "),
	# Two nodes of one identifier: either the helper may hold makes it held.
	kernelDevice("5:5:Twin", "10000002", "13"),
	kernelDevice("5:5:Twin"),
	"I: Bus=0003 Vendor=zz Product=0001\nN: Name=\"Broken\"\n\n",
)
kernel = swayLayout.kernelKeyboards()
held = {
	identifier: swayLayout.isHeldKeyboard(keyboard(identifier, ["Polish"]), kernel)
	for identifier in (AT, POWER, LINDA, "1133:49970:Not_In_The_List", "0:7:Not_In_The_List")
}
held["program"] = swayLayout.isHeldKeyboard(keyboard(PROGRAM, ["Polish"], libinput=False), kernel)
held["noList"] = swayLayout.isHeldKeyboard(keyboard("1:1:Anything", ["Polish"]), None)
result = {"kernel": kernel, "held": held}
""",
	)
	assert result.value == {
		"kernel": {
			"1:1:AT_Translated_Set_2_keyboard": True,
			"0:1:Power_Button": False,
			"19561:28260:Linda_virtual_keyboard": False,
			"4062:1:keyd_virtual_keyboard": False,
			"1133:45890:K380": True,
			"1133:16420:Logitech_K400": False,
			"1:2:Lid_Switch": False,
			"1:3:Old_Keyboard": True,
			"2:4:Klawiatura____dwa": True,
			"5:5:Twin": True,
		},
		"held": {
			"1:1:AT_Translated_Set_2_keyboard": True,
			"0:1:Power_Button": False,
			"19561:28260:Linda_virtual_keyboard": False,
			"1133:49970:Not_In_The_List": True,
			"0:7:Not_In_The_List": False,
			"program": False,
			"noList": True,
		},
	}


def test_modelAndOptionsAreTheEnvironments(tmp_path: Path):
	result = runFeed(
		tmp_path,
		r"""
sway = FakeSway([keyboard(LINDA, ["Polish"])])
result = started(swayLayout.SwayLayoutFeed(sway.path))
""",
		env={"XKB_DEFAULT_MODEL": "pc104", "XKB_DEFAULT_OPTIONS": "caps:none", "XKB_DEFAULT_LAYOUT": "de"},
	)
	assert result.value == snap(("evdev", "pc104", "pl", "", "caps:none"))


def test_firstKeyboardUntilTheVirtualOneIsListed(tmp_path: Path):
	result = runFeed(
		tmp_path,
		r"""
result = {}
sway = FakeSway([keyboard(POWER, ["English (US)"]), keyboard(AT, ["Polish"])])
feed = swayLayout.SwayLayoutFeed(sway.path)
result["first"] = plain(feed.start(onChange))
virtual = keyboard(LINDA, ["English (US)"])
sway.inputs = [virtual] + sway.inputs
sway.emit("added", virtual)
time.sleep(0.3)
sway.inputs = sway.inputs[1:]
sway.emit("removed", virtual)
time.sleep(0.3)
feed.stop()
result["changes"] = [[name, plain(s)] for _t, name, s in changes]
sway.close()
sway = FakeSway([keyboard(PROGRAM, ["German (no dead keys)"], libinput=False)])
result["onlyAProgram"] = started(swayLayout.SwayLayoutFeed(sway.path))
sway.close()
sway = FakeSway([keyboard(PROGRAM, [], libinput=False), POINTER])
result["noLayout"] = started(swayLayout.SwayLayoutFeed(sway.path))
sway.close()
""",
		env={"XKB_DEFAULT_LAYOUT": "cz"},
	)
	value = result.value
	assert value["first"] == snap(names("pl"))
	assert value["changes"] == [
		["lindaKeyboardLayout", snap(names("us"), notice=NOTICE)],
		["lindaKeyboardLayout", snap(names("pl"))],
	]
	assert value["onlyAProgram"] == snap(names("de", "nodeadkeys"))
	# With no system bus in the rig, localed's layout is the environment's.
	assert value["noLayout"] == snap(names("cz"), repeat=None, source="environment")
	assert (
		"Keyboard layout: sway lists no keyboard with a layout, so localed's layout is taken"
		in moduleRecords(result)
	)


def test_layoutKeptWhileTheSessionIsAway(tmp_path: Path):
	"""As a text console comes in front, wlroots suspends libinput and sway reports every device of
	libinput's removed, while a program's virtual keyboard stays; back in front, wlroots adds them again
	only at the first input event, which linda-keyd decides before sway sees it. So the layout sway gave
	last stands through the gap, and its keyboards listed again are followed as before."""
	result = runFeed(
		tmp_path,
		r"""
virtual = keyboard(LINDA, ["Polish"])
at = keyboard(AT, ["Polish"])
program = keyboard(PROGRAM, ["German (no dead keys)"], libinput=False)
sway = FakeSway([virtual, at])
feed = swayLayout.SwayLayoutFeed(sway.path)
result = {"first": plain(feed.start(onChange))}
sway.inputs = [at]
sway.emit("removed", virtual)
sway.inputs = []
sway.emit("removed", at)
time.sleep(0.3)
sway.inputs = [program]
sway.emit("added", program)
time.sleep(0.3)
result["away"] = [plain(s) for _t, _name, s in changes]
sway.inputs = [at, program]
sway.emit("added", at)
sway.inputs = [virtual, at, program]
sway.emit("added", virtual)
time.sleep(0.3)
result["back"] = [plain(s) for _t, _name, s in changes]
virtual = keyboard(LINDA, ["Polish", "English (US)"], 1)
sway.inputs = [virtual, keyboard(AT, ["Polish", "English (US)"], 1), program]
sway.emit("xkb_keymap", virtual)
time.sleep(0.3)
feed.stop()
result["changes"] = [[name, plain(s)] for _t, name, s in changes]
sway.close()
""",
		env={"XKB_DEFAULT_LAYOUT": "cz"},
	)
	value = result.value
	assert value["first"] == snap(names("pl"))
	assert value["away"] == []
	assert value["back"] == []
	assert value["changes"] == [["lindaKeyboardLayout", snap(names("pl,us", ","), group=1)]]
	records = moduleRecords(result)
	kept = [r for r in records if "the layout it gave last is kept" in r]
	assert len(kept) == 1, records
	assert records.index(kept[0]) < records.index("Keyboard layout from sway again: pl"), records
	assert not [r for r in records if "localed's layout is taken" in r], records


def test_groupChangesReachOnChangeWhileTheMainThreadIsBusy(tmp_path: Path):
	result = runFeed(
		tmp_path,
		rf"""
virtual = keyboard(LINDA, ["Polish", "English (US)"])
other = keyboard(AT, ["Polish", "English (US)"])
sway = FakeSway([virtual, other])
feed = swayLayout.SwayLayoutFeed(sway.path)
first = plain(feed.start(onChange))
asked = []
for turn in range({SWITCHES}):
	virtual = keyboard(LINDA, ["Polish", "English (US)"], 1 - turn % 2)
	sway.inputs = [virtual, other]
	asked.append(time.monotonic())
	sway.emit("xkb_layout", virtual)
	busy(0.3)
listings = sway.listings
# Another keyboard's group, and a change of the virtual one's send-events mode, change nothing.
sway.emit("xkb_layout", keyboard(AT, ["Polish", "English (US)"], 1))
sway.emit("libinput_config", virtual)
time.sleep(0.3)
afterConfig = sway.listings
sway.emitTogether("added", [keyboard(AT, ["Polish", "English (US)"])] * 3)
time.sleep(0.3)
feed.stop()
sway.emit("xkb_layout", keyboard(LINDA, ["Polish", "English (US)"], 0))
time.sleep(0.3)
result = {{
	"first": first,
	"changes": [[t, name, plain(s)] for t, name, s in changes],
	"asked": asked,
	"listings": [listings, afterConfig, sway.listings],
	"order": sway.orders[0][:2],
	"threads": feedThreads(),
}}
""",
	)
	value = result.value
	assert value["first"] == snap(names("pl,us", ","))
	expected = [snap(names("pl,us", ","), group=1 - turn % 2) for turn in range(SWITCHES)]
	assert [c[1:] for c in value["changes"]] == [["lindaKeyboardLayout", s] for s in expected]
	delays = [c[0] - t for c, t in zip(value["changes"], value["asked"])]
	print("seconds from each change to onChange:", " ".join(f"{d:.4f}" for d in delays))
	assert max(delays) < CHANGE_BOUND, delays
	# A group's event is applied as it came; only the libinput_config event asked for a listing, and
	# three events that came while one listing was asked for are answered by that one.
	assert value["listings"] == [1, 2, 3]
	# Subscribed before the first listing, so that no change between the two is missed.
	assert value["order"] == [2, 100]
	assert value["threads"] == []


def test_unknownDescriptionTakesLocaled(tmp_path: Path):
	code = r"""
result = {}
for name, inputs in {
	"unknown": [keyboard(LINDA, ["Klingon"])],
	"oneOfTwo": [keyboard(LINDA, ["Polish", "Klingon"], 1)],
}.items():
	sway = FakeSway(inputs)
	result[name] = started(swayLayout.SwayLayoutFeed(sway.path))
	sway.close()
sway = FakeSway([keyboard(LINDA, ["Klingon"]), keyboard(AT, ["Polish"])])
result["withNotice"] = started(swayLayout.SwayLayoutFeed(sway.path))
sway.close()
"""
	systemBus = {"DBUS_SYSTEM_BUS_ADDRESS": os.environ["DBUS_SESSION_BUS_ADDRESS"]}
	with standIn("localed", "de,us", "pc104", "nodeadkeys,", ""):
		result = runFeed(tmp_path, code, env=systemBus)
	localed = ("evdev", "pc104", "de,us", "nodeadkeys,", "")
	assert result.value == {
		"unknown": snap(localed, source="localed"),
		"oneOfTwo": snap(localed, group=1, source="localed"),
		"withNotice": snap(localed, source="localed", notice=NOTICE),
	}
	records = moduleRecords(result)
	assert (
		"Keyboard layout: xkbcommon's registry has no layout sway calls Klingon, so localed's layout is taken"
		in records
	)
	noBus = runFeed(tmp_path, code)
	assert noBus.value["unknown"] == snap(names("us"), source="environment", notice=US_NOTICE)


def test_virtualKeyboardState(tmp_path: Path):
	result = runFeed(
		tmp_path,
		r"""
result = {}
for name, inputs in {
	"enabled": [keyboard(AT, ["Polish"]), keyboard(LINDA, ["Polish"])],
	"disabled": [keyboard(LINDA, ["Polish"], sendEvents="disabled")],
	"missing": [keyboard(AT, ["Polish"]), POINTER],
	"noLibinput": [keyboard(LINDA, ["Polish"], libinput=False)],
	"unknownMode": [keyboard(LINDA, ["Polish"], sendEvents="unknown")],
}.items():
	sway = FakeSway(inputs)
	state = swayLayout.virtualKeyboard(sway.path)
	result[name] = None if state is None else [state.listed, state.eventsEnabled]
	sway.close()
result["noSocket"] = swayLayout.virtualKeyboard("/tmp/no-sway-here.sock")
result["noSway"] = swayLayout.virtualKeyboard()
sway = FakeSway([keyboard(LINDA, ["Polish"])])
# A session that does not export SWAYSOCK, as create finds sway in it.
runtime = os.environ["XDG_RUNTIME_DIR"] = tempfile.mkdtemp(prefix="run", dir="/tmp")
os.symlink(sway.path, os.path.join(runtime, f"sway-ipc.{os.getuid()}.{os.getpid()}.sock"))
result["fromDesktop"] = [swayLayout.virtualKeyboard(currentDesktop=d) for d in ("sway", "GNOME")]
result["fromDesktop"][0] = list(result["fromDesktop"][0])
os.unlink(os.path.join(runtime, f"sway-ipc.{os.getuid()}.{os.getpid()}.sock"))
os.rmdir(runtime)
os.environ["SWAYSOCK"] = sway.path
result["fromSwaysock"] = list(swayLayout.virtualKeyboard())
sway.close()
""",
	)
	assert result.value == {
		"enabled": [True, True],
		"disabled": [True, False],
		"missing": [False, None],
		"noLibinput": [True, None],
		"unknownMode": [True, None],
		"noSocket": None,
		"noSway": None,
		"fromDesktop": [[True, True], None],
		"fromSwaysock": [True, True],
	}
	assert "Keyboard layout: sway did not list its inputs: FileNotFoundError" in moduleRecords(result)


def test_createOnlyInASwaySession(tmp_path: Path):
	result = runFeed(
		tmp_path,
		r"""
import shutil
from linuxPlatform.keys import desktopLayout

# Short enough for a socket's path, and with no sway's socket in it yet.
runtime = os.environ["XDG_RUNTIME_DIR"] = tempfile.mkdtemp(prefix="run", dir="/tmp")

def kind(desktop):
	return type(swayLayout.create(desktop)).__name__

result = {"noSway": {d: kind(d) for d in ("GNOME", "KDE", "sway", "", None)}}
sway = FakeSway([keyboard(LINDA, ["Polish"])])
os.environ["SWAYSOCK"] = sway.path
result["swaysock"] = {d: kind(d) for d in ("GNOME", "sway", None)}
result["desktopLayout"] = started(desktopLayout.create("sway"))
os.environ["SWAYSOCK"] = "/tmp/no-sway-here.sock"
result["swaysockGone"] = kind("sway")
del os.environ["SWAYSOCK"]
# Where sway puts its socket for a session that does not export SWAYSOCK.
os.symlink(sway.path, os.path.join(runtime, f"sway-ipc.{os.getuid()}.{os.getpid()}.sock"))
result["found"] = [kind("sway"), kind("GNOME"), started(swayLayout.create("sway"))]
os.symlink(sway.path, os.path.join(runtime, f"sway-ipc.{os.getuid()}.1.sock"))
result["two"] = kind("sway")
os.unlink(os.path.join(runtime, f"sway-ipc.{os.getuid()}.{os.getpid()}.sock"))
result["otherAlive"] = kind("sway")
os.symlink(sway.path, os.path.join(runtime, f"sway-ipc.{os.getuid()}.999999999.sock"))
result["deadOneIgnored"] = kind("sway")
sway.close()
shutil.rmtree(runtime)
""",
	)
	value = result.value
	assert value["noSway"] == dict.fromkeys(("GNOME", "KDE", "sway", "", "null"), "NoneType")
	assert value["swaysock"] == dict.fromkeys(("GNOME", "sway", "null"), "SwayLayoutFeed")
	assert value["desktopLayout"] == snap(names("pl"))
	assert value["swaysockGone"] == "NoneType"
	assert value["found"] == ["SwayLayoutFeed", "NoneType", snap(names("pl"))]
	assert value["two"] == "NoneType"
	# Process 1 is the sandbox's own, alive, so its socket alone is left.
	assert value["otherAlive"] == "SwayLayoutFeed"
	assert value["deadOneIgnored"] == "SwayLayoutFeed"
	assert "Keyboard layout: 2 sway sockets with a running sway, so none is taken" in moduleRecords(result)


def test_feedEnds(tmp_path: Path):
	result = runFeed(
		tmp_path,
		r"""
result = {}
sway = FakeSway([keyboard(LINDA, ["Polish", "English (US)"])])
feed = swayLayout.SwayLayoutFeed(sway.path)
feed.start(onChange)
sway.hangUp()
time.sleep(0.3)
result["afterHangUp"] = feedThreads()
feed.stop()
sway.close()
sway = FakeSway([keyboard(LINDA, ["Polish", "English (US)"])])
feed = swayLayout.SwayLayoutFeed(sway.path)
feed.start(onChange)
feed.stop()
sway.emit("xkb_layout", keyboard(LINDA, ["Polish", "English (US)"], 1))
time.sleep(0.3)
result["afterStop"] = feedThreads()
result["changes"] = len(changes)
try:
	feed.start(onChange)
except RuntimeError as e:
	result["again"] = str(e)
sway.close()
# A feed that never started stops quietly, as desktopLayout's fallback asks of one.
swayLayout.SwayLayoutFeed(sway.path).stop()
try:
	swayLayout.SwayLayoutFeed(sway.path).start(onChange)
except OSError as e:
	result["noSway"] = type(e).__name__
""",
	)
	assert result.value == {
		"afterHangUp": [],
		"afterStop": [],
		"changes": 0,
		"again": "the layout feed has started already",
		"noSway": "FileNotFoundError",
	}
	assert "Keyboard layout: sway's IPC connection ended" in moduleRecords(result)


@contextmanager
def rigKeyboard(layout: str, variant: str = "") -> Iterator[None]:
	"""A virtual keyboard of the test's own in the rig's sway, with this keymap; sway lists it first,
	before the injector's."""
	from pywayland.protocol.wayland import WlSeat
	from xkbcommon import xkb

	protocol = waylandKeyboard.loadProtocol(
		os.environ["LINDA_VIRTUAL_KEYBOARD_PROTOCOL"], "virtual_keyboard_unstable_v1"
	)
	display, registry, found = waylandKeyboard.connectWayland()
	try:
		manager = protocol.ZwpVirtualKeyboardManagerV1
		seatName, seatVersion = found["wl_seat"]
		seat = registry.bind(seatName, WlSeat, min(seatVersion, 7))
		keyboard = registry.bind(found[manager.name][0], manager, 1).create_virtual_keyboard(seat)
		text = xkb.Context().keymap_new_from_names(layout=layout, variant=variant).get_as_string()
		fd = waylandKeyboard._keymapFile(text)
		keyboard.keymap(waylandKeyboard.WL_KEYMAP_FORMAT_XKB_V1, fd, len(text.encode()) + 1)
		os.close(fd)
		display.roundtrip()
		yield
		keyboard.destroy()
		display.roundtrip()
	finally:
		display.disconnect()


RIG_FEED = rf"""
feed = swayLayout.SwayLayoutFeed(os.environ["SWAYSOCK"], identifier={RIG_KEYBOARD!r})
"""


@pytest.mark.rigSession("sway")
@pytest.mark.parametrize(
	("layout", "variant", "expected"),
	[
		("pl,us", "", names("pl,us", ",")),
		("pl,de", "dvp,nodeadkeys", names("pl,de", "dvp,nodeadkeys")),
		("us", "", names("us")),
	],
)
def test_swayNamesItsLayouts(tmp_path: Path, layout: str, variant: str, expected: tuple):
	with rigKeyboard(layout, variant):
		result = runFeed(
			tmp_path,
			RIG_FEED
			+ r"""
result = started(feed)
""",
			env={"SWAYSOCK": os.environ["SWAYSOCK"]},
		)
	assert result.value == snap(expected)


@pytest.mark.rigSession("sway")
def test_swaySwitchReachesOnChangeWhileTheMainThreadIsBusy(tmp_path: Path):
	with rigKeyboard("pl,us"):
		result = runFeed(
			tmp_path,
			RIG_FEED
			+ rf"""
import subprocess
first = plain(feed.start(onChange))
asked = []
for turn in range({SWITCHES}):
	asked.append(time.monotonic())
	swayCommand(f"input {RIG_KEYBOARD} xkb_switch_layout {{1 - turn % 2}}")
	busy(0.3)
# And through swaymsg itself, timed from before its process starts.
for index in (0, 1):
	asked.append(time.monotonic())
	process = subprocess.Popen(["swaymsg", "input", {RIG_KEYBOARD!r}, "xkb_switch_layout", str(index)], stdout=subprocess.DEVNULL)
	busy(0.3)
	assert process.wait(5) == 0
feed.stop()
result = {{
	"first": first,
	"changes": [[t, name, plain(s)] for t, name, s in changes],
	"asked": asked,
	"threads": feedThreads(),
}}
""",
			env={"SWAYSOCK": os.environ["SWAYSOCK"]},
		)
	value = result.value
	assert value["first"] == snap(names("pl,us", ","))
	groups = [1 - turn % 2 for turn in range(SWITCHES)] + [0, 1]
	assert [c[1:] for c in value["changes"]] == [
		["lindaKeyboardLayout", snap(names("pl,us", ","), group=g)] for g in groups
	]
	delays = [c[0] - t for c, t in zip(value["changes"], value["asked"])]
	print("seconds from each change to onChange:", " ".join(f"{d:.4f}" for d in delays))
	assert max(delays) < CHANGE_BOUND, delays
	assert value["threads"] == []


@pytest.mark.rigSession("sway")
@pytest.mark.parametrize(("layout", "notice"), [("us", NOTICE), ("pl", None)])
def test_swayNoticeWhenTheVirtualKeyboardIsNotTheUsers(tmp_path: Path, layout: str, notice: str | None):
	"""Every keyboard in the rig's sway is a program's, of one identifier, and sway gives each the
	keymap its program uploads; so the injector's pl keyboard stands for the one linda-keyd holds, and
	the test's keyboard for linda-keyd's, on the keymap a configuration would have given it."""
	with rigKeyboard(layout):
		result = runFeed(
			tmp_path,
			rf"""
feed = swayLayout.SwayLayoutFeed(os.environ["SWAYSOCK"], identifier={RIG_KEYBOARD!r}, isHeld=lambda entry, kernel: True)
result = started(feed)
""",
			env={"SWAYSOCK": os.environ["SWAYSOCK"]},
		)
	assert result.value == snap(names(layout), notice=notice)


@pytest.mark.rigSession("sway")
def test_swayListsTheVirtualKeyboard(tmp_path: Path):
	result = runFeed(
		tmp_path,
		rf"""
result = [list(swayLayout.virtualKeyboard()), list(swayLayout.virtualKeyboard(identifier={RIG_KEYBOARD!r}))]
""",
		env={"SWAYSOCK": os.environ["SWAYSOCK"]},
	)
	# A program's virtual keyboard is no device of libinput's, so sway says nothing of its events.
	assert result.value == [[False, None], [True, None]]


@pytest.mark.rigSession("x11")
@pytest.mark.usefixtures("nestedRig")
def test_underSway(tmp_path: Path) -> None:
	env = {
		name: value
		for name, value in os.environ.items()
		if not name.startswith(("LINDA_RIG_SESSION", "LINDA_RIG_WM", "LINDA_RIG_XWAYLAND"))
	}
	env.update(LINDA_RIG_COMPOSITOR="sway")
	ran = subprocess.run(
		[
			str(harness.HERE / "rig"),
			"--bind",
			str(tmp_path),
			sys.executable,
			"-m",
			"pytest",
			"-q",
			"-p",
			"no:cacheprovider",
			f"--basetemp={tmp_path / 'pt'}",
			"-m",
			"rigSession",
			__file__,
		],
		env=env,
		capture_output=True,
		text=True,
		timeout=300,
		check=False,
	)
	assert ran.returncode == 0, ran.stdout[-6000:] + ran.stderr[-3000:]
	assert " passed" in ran.stdout and " failed" not in ran.stdout, ran.stdout[-3000:]
