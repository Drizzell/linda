"""Gamescope session key capture and uinput injection through linda-keyd (issue #5).

In Steam's gamescope session, XDG_CURRENT_DESKTOP=gamescope and DISPLAY is gamescope's Xwayland,
so displayServer.kind() stays "x11". Gamescope reads uinput devices via libinput (never exposing
'Linda virtual keyboard' as an Xwayland XInput device) and ignores XTEST input. Under gamescope,
RoutedKeySource therefore accepts linda-keyd without the Xwayland device check, sends Remote Access
and injected keys through linda-keyd's uinput keyboard (even when 0 physical keyboards are held, as
on a handheld), follows GAMESCOPE_KEYBOARD_LAYOUT, and drops virtual echoes on Xwayland without
suppressing unexpected keys such as Steam controller bindings.

Run under the rig:

	nix develop . -c tests/linux/rig python3 -m pytest -q tests/linux/test_gamescopeKeys.py
"""

from pathlib import Path

import harness
import pytest

pytestmark = pytest.mark.rigSession("x11")

GAMESCOPE_ENV = {
	"XDG_CURRENT_DESKTOP": "gamescope",
	"XDG_SESSION_TYPE": "x11",
	"GAMESCOPE_WAYLAND_DISPLAY": "gamescope-0",
	"WAYLAND_DISPLAY": None,
	"LINDA_SESSION_TYPE": None,
}

GAMESCOPE_CHILD = r"""
import os, sys, tempfile, time
sys.path.insert(0, str(harness.HERE))
from Xlib import display
from keydStandIn import NullSink, StandIn, code
from linuxPlatform import displayServer, testHooks
import linuxPlatform.keys as keys
from linuxPlatform.keys import gamescopeLayout, keydClient, x11

socketDir = tempfile.mkdtemp(prefix="keyd", dir="/tmp")
path = socketDir + "/socket"
sink = NullSink(layout="us")
features = (
	keydClient.FEATURE_TYPING
	| keydClient.FEATURE_WAIT
	| keydClient.FEATURE_LATE_PASS
	| keydClient.FEATURE_VIRTUAL_SEEN
)
keyboard = StandIn(path, sink=sink, features=features).start()
testHooks.keydSocketPath = lambda: path

delivered = []
said = []


def deliver(event):
	delivered.append(
		{
			"vk": event.vkCode,
			"up": event.isUp,
			"repeat": event.repeat,
			"captured": event.captured,
			"nvda": event.nvdaKeyGrab,
			"reached": event.reachedApplication,
			"injected": event.injected,
			"text": event.text,
		}
	)
	if event.isUp or not event.captured:
		return True
	return False


def wait(condition, timeout, what):
	deadline = time.monotonic() + timeout
	while not condition():
		assert time.monotonic() < deadline, what
		time.sleep(0.01)


source = keys.createSource("auto", said.append)
source.start(deliver, lambda: "off")
source.setConsumed(x11.EXTENDED_INSERT | x11.CAPS_LOCK, True)
wait(lambda: source.isKernel, 10, "gamescope did not accept linda-keyd without Xwayland virtual device")
# Wait past VIRTUAL_WAIT (0.5 s) to verify linda-keyd is NOT dropped for missing XInput device.
time.sleep(0.8)
stayedKernel = source.isKernel

# 1. Remote Access typeKey: Down goes out through linda-keyd's uinput keyboard (sink.passed),
#    and NVDA+T is kept by NVDA without reaching sink.passed.
beforeDelivered = len(delivered)
source.typeKey(0x28, True, False)  # VK_DOWN down
source.typeKey(0x28, True, True)   # VK_DOWN up
wait(
	lambda: any(e["vk"] == 0x28 and e["up"] for e in delivered[beforeDelivered:]),
	5,
	"Remote Access Down did not arrive",
)
time.sleep(0.15)
afterDownPassed = list(sink.passed())
downDelivered = [e for e in delivered[beforeDelivered:] if e["vk"] == 0x28]

# Remote Access chord Insert+T: kept by NVDA, never written to uinput.
beforeChord = len(delivered)
source.typeKey(0x2D, True, False)   # VK_INSERT down
source.typeKey(ord("T"), False, False)
source.typeKey(ord("T"), False, True)
source.typeKey(0x2D, True, True)
wait(
	lambda: any(e["vk"] == ord("T") and e["up"] for e in delivered[beforeChord:]),
	5,
	"Remote Access Insert+T did not arrive",
)
time.sleep(0.15)
afterChordPassed = list(sink.passed())

# 2. inject() goes through linda-keyd's TYPE_INJECT (uinput), not XTEST, and is not delivered back.
beforeInject = len(delivered)
source.inject(ord("A"), 0x1E, False, False)
source.inject(ord("A"), 0x1E, False, True)
wait(
	lambda: len(sink.passed()) >= len(afterChordPassed) + 2,
	5,
	"inject() did not go through linda-keyd uinput",
)
time.sleep(0.15)
afterInjectPassed = list(sink.passed())
injectDelivered = delivered[beforeInject:]

# 3. GAMESCOPE_KEYBOARD_LAYOUT is followed by KernelKeySource in gamescope mode.
xconn = display.Display()
root = xconn.screen().root
atom = xconn.intern_atom(gamescopeLayout.LAYOUT_PROPERTY)
utf8 = xconn.intern_atom("UTF8_STRING")
try:
	root.change_property(atom, utf8, 8, b"de")
	xconn.sync()
	wait(
		lambda: source._kernel._tables is not None and source._kernel._tables.names[2] == "de",
		5,
		"KernelKeySource did not follow GAMESCOPE_KEYBOARD_LAYOUT",
	)
	layoutAfter = source._kernel._tables.names[2]
finally:
	root.delete_property(atom)
	xconn.sync()
	xconn.close()

source.stop()
keyboard.close()

result = {
	"kind": displayServer.kind(),
	"isGamescope": displayServer.isGamescope(),
	"sourceType": type(source).__name__,
	"stayedKernel": stayedKernel,
	"granted": keyboard.granted,
	"afterDownPassed": afterDownPassed,
	"downDelivered": downDelivered,
	"afterChordPassed": afterChordPassed,
	"afterInjectPassed": afterInjectPassed,
	"injectDelivered": injectDelivered,
	"layoutAfter": layoutAfter,
	"said": said,
}
"""


def test_gamescopeAcceptsKeydAndTypesViaUinput(tmp_path: Path):
	done = harness.runChild(tmp_path, GAMESCOPE_CHILD, env=GAMESCOPE_ENV, timeout=60)
	done.assertClean()
	v = done.value
	assert v["kind"] == "x11"
	assert v["isGamescope"] is True
	assert v["sourceType"] == "RoutedKeySource"
	assert v["stayedKernel"] is True
	# Down (evdev 108) passed to uinput press + release and delivered to NVDA as injected.
	assert v["afterDownPassed"] == [[108, True], [108, False]]
	assert len(v["downDelivered"]) == 2
	assert v["downDelivered"][0]["injected"] is True
	assert v["downDelivered"][0]["reached"] is True
	# Insert+T was kept by NVDA and never reached uinput.
	assert v["afterChordPassed"] == v["afterDownPassed"]
	# inject(A) went out on uinput (evdev 30) and was NOT echoed back to NVDA.
	assert v["afterInjectPassed"][len(v["afterChordPassed"]) :] == [[30, True], [30, False]]
	assert v["injectDelivered"] == []
	# GAMESCOPE_KEYBOARD_LAYOUT was followed.
	assert v["layoutAfter"] == "de"
	assert v["said"] == []


HANDHELD_NO_KEYBOARD_CHILD = r"""
import os, sys, tempfile, time
sys.path.insert(0, str(harness.HERE))
from keydStandIn import NullSink, StandIn
from linuxPlatform import testHooks
import linuxPlatform.keys as keys
from linuxPlatform.keys import keydClient

socketDir = tempfile.mkdtemp(prefix="keyd", dir="/tmp")
path = socketDir + "/socket"
sink = NullSink(layout="us")
features = (
	keydClient.FEATURE_TYPING
	| keydClient.FEATURE_WAIT
	| keydClient.FEATURE_LATE_PASS
	| keydClient.FEATURE_VIRTUAL_SEEN
)
keyboard = StandIn(path, sink=sink, features=features).start()


def captureWithoutPhysicalKeyboards():
	# Simulate a handheld with 0 physical keyboards: linda-keyd creates the virtual keyboard,
	# enters capturing mode, and sends VIRTUAL without sending any DEVICE_HELD.
	keyboard._startWaiting = False
	keyboard.capturing = True
	keyboard._sendClient(keydClient._VIRTUAL.pack(keydClient.VIRTUAL, keydClient.VIRTUAL_SEEN))


keyboard._capture = captureWithoutPhysicalKeyboards
testHooks.keydSocketPath = lambda: path

delivered = []
source = keys.createSource("auto", lambda _m: None)
source.start(lambda e: delivered.append((e.vkCode, e.isUp, e.injected)) or True, lambda: "off")

deadline = time.monotonic() + 10
while not (source._kernel is not None and source._kernel.isVirtualReady):
	assert time.monotonic() < deadline, "virtual keyboard never became ready"
	time.sleep(0.01)

isKernelBefore = source.isKernel
source.typeKey(0x28, True, False)  # VK_DOWN down
source.typeKey(0x28, True, True)   # VK_DOWN up

deadline = time.monotonic() + 5
while len(sink.passed()) < 2:
	assert time.monotonic() < deadline, f"typed key did not reach uinput: {sink.passed()}"
	time.sleep(0.01)

time.sleep(0.15)
source.stop()
keyboard.close()

result = {
	"isKernelBefore": isKernelBefore,
	"passed": sink.passed(),
	"delivered": delivered,
}
"""


def test_gamescopeHandheldWithZeroKeyboardsStillTypesViaUinput(tmp_path: Path):
	done = harness.runChild(tmp_path, HANDHELD_NO_KEYBOARD_CHILD, env=GAMESCOPE_ENV, timeout=60)
	done.assertClean()
	v = done.value
	# No physical keyboards held, yet Remote Access Down went through linda-keyd's uinput!
	assert v["isKernelBefore"] is False
	assert v["passed"] == [[108, True], [108, False]]
	assert v["delivered"] == [[0x28, False, True], [0x28, True, True]]


ECHO_DEDUP_CHILD = r"""
import time
from linuxPlatform.keys import x11

source = x11.X11KeySource()
source._xtestDevices = {99}
# Expected key from gamescope's xwayland-keyboard (device 7, non-XTEST).
source.expectVirtualEcho(116)
now = time.monotonic()
pressExpected = source._isDecided(116, False, False, 7, now, now)
repeatExpected = source._isDecided(116, False, True, 7, now + 0.05, now + 0.05)
releaseExpected = source._isDecided(116, True, False, 7, now + 0.1, now + 0.1)
# An unexpected key on the same xwayland-keyboard (e.g. Steam controller shortcut) is NOT dropped.
unexpectedPress = source._isDecided(116, False, False, 7, now + 0.2, now + 0.2)
unexpectedRelease = source._isDecided(116, True, False, 7, now + 0.25, now + 0.25)
# An XTEST event is never matched by expectVirtualEcho.
source.expectVirtualEcho(38)
xtestPress = source._isDecided(38, False, False, 99, now + 0.3, now + 0.3)

result = {
	"pressExpected": pressExpected,
	"repeatExpected": repeatExpected,
	"releaseExpected": releaseExpected,
	"unexpectedPress": unexpectedPress,
	"unexpectedRelease": unexpectedRelease,
	"xtestPress": xtestPress,
}
"""


def test_virtualEchoSwallowsExpectedGamescopeKeysOnly(tmp_path: Path):
	done = harness.runChild(tmp_path, ECHO_DEDUP_CHILD, timeout=30)
	done.assertClean()
	assert done.value == {
		"pressExpected": True,
		"repeatExpected": True,
		"releaseExpected": True,
		"unexpectedPress": False,
		"unexpectedRelease": False,
		"xtestPress": False,
	}
