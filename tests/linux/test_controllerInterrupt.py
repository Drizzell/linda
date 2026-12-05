"""Game controller speech interruption: protocol, tracking, fallback watcher, and Keyboard settings."""

import textwrap
from pathlib import Path

import harness


def runControllerChild(tmpPath: Path, code: str) -> dict:
	done = harness.runChild(tmpPath, textwrap.dedent(code))
	done.assertClean()
	return done.value


def test_controllerConfigDefaultsAndValidation(tmp_path: Path):
	code = """
	from configobj.validate import ValidateError
	import config
	from config.configSpec import confspec

	specMode = config.conf.getConfigValidation(["keyboard", "controllerSpeechInterrupt"])
	specDz = config.conf.getConfigValidation(["keyboard", "controllerDeadZone"])
	rawMode = confspec["keyboard"]["controllerSpeechInterrupt"]
	rawDz = confspec["keyboard"]["controllerDeadZone"]
	validator = config.conf.validator
	invalidMode = False
	try:
		validator.check(rawMode, "triggersOnly")
	except ValidateError:
		invalidMode = True
	lowDz = False
	try:
		validator.check(rawDz, 4)
	except ValidateError:
		lowDz = True
	highDz = False
	try:
		validator.check(rawDz, 91)
	except ValidateError:
		highDz = True
	result = {
		"mode": config.conf["keyboard"]["controllerSpeechInterrupt"],
		"deadZone": config.conf["keyboard"]["controllerDeadZone"],
		"modeSpec": [specMode.validationFuncName, specMode.args, specMode.default],
		"dzSpec": [specDz.validationFuncName, specDz.args, specDz.default],
		"validModes": [validator.check(rawMode, v) for v in ("off", "buttons", "buttonsAndSticks")],
		"validBounds": [validator.check(rawDz, 5), validator.check(rawDz, 90)],
		"rejected": [invalidMode, lowDz, highDz],
	}
	"""
	value = runControllerChild(tmp_path, code)
	assert value == {
		"mode": "off",
		"deadZone": 25,
		"modeSpec": ["option", ["off", "buttons", "buttonsAndSticks"], "off"],
		"dzSpec": ["integer", ["5", "90"], 25],
		"validModes": ["off", "buttons", "buttonsAndSticks"],
		"validBounds": [5, 90],
		"rejected": [True, True, True],
	}


def test_trackerFiltersDevicesButtonsHatsAndStickHysteresis(tmp_path: Path):
	code = """
	from linuxPlatform import controllerInterrupt as ci
	from linuxPlatform.keys import keydClient

	gamepadKeyMask = 1 << 0x130
	evKey = 1 << ci.EV_KEY
	keyboardMask = ((1 << 32) - 1) ^ 1
	devices = {
		"gamepadSeat0": ci.isControllerDescription(evKey, gamepadKeyMask, "seat0"),
		"gamepadNoSeat": ci.isControllerDescription(evKey, gamepadKeyMask, None),
		"gamepadSeat1": ci.isControllerDescription(evKey, gamepadKeyMask, "seat1"),
		"keyboardWithExtra": ci.isControllerDescription(evKey, keyboardMask | gamepadKeyMask, "seat0"),
		"imuWithoutButtons": ci.isControllerDescription(1 << ci.EV_ABS, gamepadKeyMask, "seat0"),
		"bitmask64": ci.parseSysfsBitmask("1 0000000000000000", wordBits=64),
		"keyAIsButton": ci.isControllerButton(30),
		"btnSouthIsButton": ci.isControllerButton(0x130),
	}
	deflections = {
		"bipolarCenter": ci.axisDeflectionPct(0, -32768, 32767, False),
		"bipolarFullNeg": ci.axisDeflectionPct(-32768, -32768, 32767, False),
		"bipolarHalfPos": ci.axisDeflectionPct(16384, -32768, 32767, False),
		"unipolarRest": ci.axisDeflectionPct(0, 0, 255, True),
		"unipolarHalf": ci.axisDeflectionPct(128, 0, 255, True),
		"unipolarFull": ci.axisDeflectionPct(255, 0, 255, True),
	}

	tracker = ci.ControllerTracker(axisRanges={ci.ABS_X: (-32768, 32767), ci.ABS_Z: (0, 255)})
	offMode = tracker.process([(ci.EV_KEY, 0x130, 1)], keydClient.CONTROLLER_OFF, 25)
	btnPress = tracker.process([(ci.EV_KEY, 0x130, 1)], keydClient.CONTROLLER_BUTTONS, 25)
	btnRepeat = tracker.process([(ci.EV_KEY, 0x130, 2)], keydClient.CONTROLLER_BUTTONS, 25)
	btnRelease = tracker.process([(ci.EV_KEY, 0x130, 0)], keydClient.CONTROLLER_BUTTONS, 25)

	hatLeft = tracker.process([(ci.EV_ABS, ci.ABS_HAT0X, -1)], keydClient.CONTROLLER_BUTTONS, 25)
	hatHold = tracker.process([(ci.EV_ABS, ci.ABS_HAT0X, -1)], keydClient.CONTROLLER_BUTTONS, 25)
	hatCenter = tracker.process([(ci.EV_ABS, ci.ABS_HAT0X, 0)], keydClient.CONTROLLER_BUTTONS, 25)
	hatRight = tracker.process([(ci.EV_ABS, ci.ABS_HAT0X, 1)], keydClient.CONTROLLER_BUTTONS, 25)
	hatSnapOpposite = tracker.process([(ci.EV_ABS, ci.ABS_HAT0X, -1)], keydClient.CONTROLLER_BUTTONS, 25)

	stickIgnoredInButtons = tracker.process(
		[(ci.EV_ABS, ci.ABS_X, 32767), (ci.EV_ABS, ci.ABS_Z, 255)],
		keydClient.CONTROLLER_BUTTONS,
		25,
	)
	tracker2 = ci.ControllerTracker(axisRanges={ci.ABS_X: (-32768, 32767), ci.ABS_Z: (0, 255)})
	drift = tracker2.process([(ci.EV_ABS, ci.ABS_X, 5000)], keydClient.CONTROLLER_BUTTONS_AND_STICKS, 25)
	cross = tracker2.process([(ci.EV_ABS, ci.ABS_X, 14000)], keydClient.CONTROLLER_BUTTONS_AND_STICKS, 25)
	stayAboveRelease = tracker2.process(
		[(ci.EV_ABS, ci.ABS_X, 7500)], keydClient.CONTROLLER_BUTTONS_AND_STICKS, 25
	)
	rePushWithoutReset = tracker2.process(
		[(ci.EV_ABS, ci.ABS_X, 20000)], keydClient.CONTROLLER_BUTTONS_AND_STICKS, 25
	)
	backInsideRelease = tracker2.process(
		[(ci.EV_ABS, ci.ABS_X, 2000)], keydClient.CONTROLLER_BUTTONS_AND_STICKS, 25
	)
	reCrossAfterReset = tracker2.process(
		[(ci.EV_ABS, ci.ABS_X, 14000)], keydClient.CONTROLLER_BUTTONS_AND_STICKS, 25
	)
	triggerCross = tracker2.process(
		[(ci.EV_ABS, ci.ABS_Z, 130)], keydClient.CONTROLLER_BUTTONS_AND_STICKS, 25
	)

	result = {
		"devices": devices,
		"deflections": deflections,
		"buttons": [offMode, btnPress, btnRepeat, btnRelease],
		"hats": [hatLeft, hatHold, hatCenter, hatRight, hatSnapOpposite],
		"sticks": [
			stickIgnoredInButtons,
			drift,
			cross,
			stayAboveRelease,
			rePushWithoutReset,
			backInsideRelease,
			reCrossAfterReset,
			triggerCross,
		],
	}
	"""
	value = runControllerChild(tmp_path, code)
	assert value["devices"] == {
		"gamepadSeat0": True,
		"gamepadNoSeat": True,
		"gamepadSeat1": False,
		"keyboardWithExtra": False,
		"imuWithoutButtons": False,
		"bitmask64": 1 << 64,
		"keyAIsButton": False,
		"btnSouthIsButton": True,
	}
	assert value["deflections"] == {
		"bipolarCenter": 0,
		"bipolarFullNeg": 100,
		"bipolarHalfPos": 50,
		"unipolarRest": 0,
		"unipolarHalf": 50,
		"unipolarFull": 100,
	}
	assert value["buttons"] == [False, True, False, False]
	assert value["hats"] == [True, False, False, True, True]
	assert value["sticks"] == [False, False, True, False, False, False, True, True]


def test_kernelSourceControllerProtocolAndSpeechCancel(tmp_path: Path):
	sockDir = tmp_path / "sock"
	sockDir.mkdir()
	code = f"""
	import socket
	import struct
	import threading
	import time
	from types import SimpleNamespace

	import api
	import queueHandler
	import speech
	from linuxPlatform import controllerInterrupt as ci
	from linuxPlatform.keys import kernel, keydClient

	def runCase(sockPath: str, grants: int) -> dict:
		received = []
		helloHolder = []
		ready = threading.Event()
		connHolder = []
		listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
		listener.bind(sockPath)
		listener.listen(1)

		def serve() -> None:
			conn, _addr = listener.accept()
			connHolder.append(conn)
			helloHolder.append(conn.recv(256))
			conn.send(struct.pack("<BHIHHHH", keydClient.WELCOME, 1, grants, 100, 500, 2000, 1000))
			ready.set()
			while True:
				try:
					packet = conn.recv(256)
				except OSError:
					break
				if not packet:
					break
				if packet[0] == keydClient.SET_CONTROLLER:
					received.append(list(packet))

		thread = threading.Thread(target=serve, daemon=True)
		thread.start()

		cancelled = []
		sleepSentinel = object()
		focusObj = SimpleNamespace(SLEEP_FULL=sleepSentinel, sleepMode=None)
		origCancel = speech.cancelSpeech
		origGetFocus = api.getFocusObject
		speech.cancelSpeech = lambda: cancelled.append(len(cancelled) + 1)
		api.getFocusObject = lambda: focusObj
		try:
			sock, welcome = keydClient.connect(
				sockPath, 5.0, keydClient.FEATURE_WAIT | keydClient.FEATURE_CONTROLLER
			)
			source = kernel.KernelKeySource(sock, welcome)
			source.setControllerCallback(ci.onControllerInput)
			source.start(lambda _ev: True)
			ready.wait(5.0)
			source.setControllerInterrupt(keydClient.CONTROLLER_BUTTONS_AND_STICKS, 30)
			time.sleep(0.05)

			eventsBeforeSleep = 0
			if grants & keydClient.FEATURE_CONTROLLER:
				conn = connHolder[0]
				conn.send(bytes([keydClient.CONTROLLER_INPUT, keydClient.CONTROLLER_KIND_BUTTON]))
				time.sleep(0.05)
				queueHandler.flushQueue(queueHandler.eventQueue)
				eventsBeforeSleep = len(cancelled)

				focusObj.sleepMode = sleepSentinel
				time.sleep(0.06)
				conn.send(bytes([keydClient.CONTROLLER_INPUT, keydClient.CONTROLLER_KIND_AXIS]))
				time.sleep(0.05)
				queueHandler.flushQueue(queueHandler.eventQueue)
				eventsDuringSleep = len(cancelled)

				focusObj.sleepMode = None
				time.sleep(0.06)
				conn.send(bytes([keydClient.CONTROLLER_INPUT, keydClient.CONTROLLER_KIND_AXIS]))
				time.sleep(0.05)
				queueHandler.flushQueue(queueHandler.eventQueue)
				eventsAfterSleep = len(cancelled)
			else:
				eventsDuringSleep = 0
				eventsAfterSleep = 0

			watching = source.isWatchingControllers
			source.stop()
		finally:
			speech.cancelSpeech = origCancel
			api.getFocusObject = origGetFocus
			if connHolder:
				try:
					connHolder[0].close()
				except OSError:
					pass
			listener.close()
			thread.join(2.0)

		return {{
			"hello": list(helloHolder[0]) if helloHolder else [],
			"watching": watching,
			"setPackets": received,
			"counts": [eventsBeforeSleep, eventsDuringSleep, eventsAfterSleep],
		}}

	withFeature = runCase(
		{str(sockDir / "with.sock")!r},
		keydClient.FEATURE_WAIT | keydClient.FEATURE_CONTROLLER,
	)
	withoutFeature = runCase({str(sockDir / "without.sock")!r}, keydClient.FEATURE_WAIT)
	result = {{"withFeature": withFeature, "withoutFeature": withoutFeature}}
	"""
	value = runControllerChild(tmp_path, code)
	assert value["withFeature"]["watching"] is True
	assert value["withFeature"]["setPackets"] == [[0x08, 2, 30]]
	assert value["withFeature"]["counts"] == [1, 1, 2]
	assert value["withoutFeature"]["watching"] is False
	assert value["withoutFeature"]["setPackets"] == []


def test_syncConfigurationManagesFallbackWatcherLifecycle(tmp_path: Path):
	code = """
	from types import SimpleNamespace

	import config
	from linuxPlatform import controllerInterrupt as ci

	logCalls = []

	class FakeWatcher:
		def __init__(self, mode: int, deadZone: int) -> None:
			self.mode = mode
			self.deadZone = deadZone
			logCalls.append(("init", mode, deadZone))

		def start(self) -> None:
			logCalls.append(("start", self.mode, self.deadZone))

		def configure(self, mode: int, deadZone: int) -> None:
			self.mode = mode
			self.deadZone = deadZone
			logCalls.append(("configure", mode, deadZone))

		def stop(self) -> None:
			logCalls.append(("stop", self.mode, self.deadZone))

	forwarded = []

	class FakeSource:
		def __init__(self) -> None:
			self.isWatchingControllers = False

		def setControllerInterrupt(self, mode: int, deadZone: int) -> None:
			forwarded.append((mode, deadZone))

	origWatcher = ci._FallbackWatcher
	ci._FallbackWatcher = FakeWatcher
	source = FakeSource()
	try:
		config.conf["keyboard"]["controllerSpeechInterrupt"] = "off"
		config.conf["keyboard"]["controllerDeadZone"] = 25
		ci.syncConfiguration(source)
		fallbackWhenOff = ci._fallback is not None

		config.conf["keyboard"]["controllerSpeechInterrupt"] = "buttons"
		config.conf["keyboard"]["controllerDeadZone"] = 35
		ci.syncConfiguration(source)
		fallbackWhenButtons = ci._fallback is not None

		config.conf["keyboard"]["controllerSpeechInterrupt"] = "buttonsAndSticks"
		config.conf["keyboard"]["controllerDeadZone"] = 45
		ci.syncConfiguration(source)

		source.isWatchingControllers = True
		ci.syncConfiguration(source)
		fallbackWhenHelperWatches = ci._fallback is not None

		source.isWatchingControllers = False
		ci.syncConfiguration(source)
		fallbackAfterHelperStops = ci._fallback is not None

		ci.stop()
		fallbackAfterStop = ci._fallback is not None
	finally:
		ci.stop()
		ci._FallbackWatcher = origWatcher

	result = {
		"calls": logCalls,
		"forwarded": forwarded,
		"states": [
			fallbackWhenOff,
			fallbackWhenButtons,
			fallbackWhenHelperWatches,
			fallbackAfterHelperStops,
			fallbackAfterStop,
		],
	}
	"""
	value = runControllerChild(tmp_path, code)
	assert value["states"] == [False, True, False, True, False]
	assert value["forwarded"] == [
		[0, 25],
		[1, 35],
		[2, 45],
		[2, 45],
		[2, 45],
	]
	assert value["calls"] == [
		["init", 1, 35],
		["start", 1, 35],
		["configure", 2, 45],
		["stop", 2, 45],
		["init", 2, 45],
		["start", 2, 45],
		["stop", 2, 45],
	]


def test_syncConfigurationTriesAgainAfterAFailure(tmp_path: Path):
	"""Settings whose fallback watcher could not be made, or whose thread could not start, are tried again
	once controllerInterrupt._SYNC_RETRY_S has passed, and not before; a watcher whose start failed is stopped."""
	code = """
	import errno
	from types import SimpleNamespace

	import config
	from linuxPlatform import controllerInterrupt as ci

	clock = [1000.0]
	ci.time = SimpleNamespace(monotonic=lambda: clock[0])
	failures = ["init", "start"]
	calls = []

	class FakeWatcher:
		def __init__(self, mode: int, deadZone: int) -> None:
			calls.append("init")
			if failures[:1] == ["init"]:
				failures.pop(0)
				raise OSError(errno.EMFILE, "Too many open files")

		def start(self) -> None:
			calls.append("start")
			if failures[:1] == ["start"]:
				failures.pop(0)
				raise RuntimeError("can't start new thread")

		def configure(self, mode: int, deadZone: int) -> None:
			calls.append("configure")

		def stop(self) -> None:
			calls.append("stop")

	origWatcher = ci._FallbackWatcher
	ci._FallbackWatcher = FakeWatcher
	states = []
	try:
		config.conf["keyboard"]["controllerSpeechInterrupt"] = "buttons"
		config.conf["keyboard"]["controllerDeadZone"] = 25
		for advance in (0.0, 1.0, ci._SYNC_RETRY_S, ci._SYNC_RETRY_S, 1.0):
			clock[0] += advance
			ci.syncConfiguration(None)
			states.append(ci._fallback is not None)
	finally:
		ci.stop()
		ci._FallbackWatcher = origWatcher
	result = {"calls": calls, "states": states}
	"""
	value = runControllerChild(tmp_path, code)
	assert value == {
		"calls": ["init", "init", "start", "stop", "init", "start", "stop"],
		"states": [False, False, False, True, True],
	}, value


def test_fallbackWatcherClosesWhatItReadsOnlyOnceItEnds(tmp_path: Path):
	"""A watcher stopped while its thread is busy for longer than stop() waits leaves the devices and the
	wake pipe open for the thread, which closes them as it ends, rather than its numbers being given to
	other files under it."""
	code = """
	import os
	import threading

	from linuxPlatform import controllerInterrupt as ci
	from linuxPlatform.keys import keydClient

	def isOpen(fd):
		try:
			os.fstat(fd)
		except OSError:
			return False
		return True

	rfd, wfd = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
	entered = threading.Event()
	release = threading.Event()

	def slowRescan():
		entered.set()
		release.wait(10)

	watcher = ci._FallbackWatcher(keydClient.CONTROLLER_BUTTONS_AND_STICKS, 25)
	watcher._rescan = slowRescan
	watcher._devices["event99"] = ci._OpenController(fd=rfd, tracker=ci.ControllerTracker())
	wakeRead, wakeWrite = watcher._wakeRead, watcher._wakeWrite
	watcher.start()
	thread = watcher._thread
	entered.wait(5)
	watcher.stop()
	result = {"whileBusy": [isOpen(rfd), isOpen(wakeRead), isOpen(wakeWrite), thread.is_alive()]}
	release.set()
	thread.join(5)
	result["once ended"] = [isOpen(rfd), isOpen(wakeRead), thread.is_alive()]
	os.close(wfd)
	"""
	value = runControllerChild(tmp_path, code)
	assert value == {"whileBusy": [True, True, False, True], "once ended": [False, False, False]}, value


def test_fallbackWatcherThreadReadsPipeAndCancelsSpeech(tmp_path: Path):
	code = """
	import os
	import struct
	import time

	import api
	import queueHandler
	import speech
	from linuxPlatform import controllerInterrupt as ci
	from linuxPlatform.keys import keydClient

	rfd, wfd = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
	cancelled = []
	origCancel = speech.cancelSpeech
	origGetFocus = api.getFocusObject
	speech.cancelSpeech = lambda: cancelled.append(1)
	api.getFocusObject = lambda: None
	watcher = ci._FallbackWatcher(keydClient.CONTROLLER_BUTTONS_AND_STICKS, 25)
	watcher._rescan = lambda: None
	watcher._devices["event99"] = ci._OpenController(
		fd=rfd,
		tracker=ci.ControllerTracker(axisRanges={ci.ABS_X: (-32768, 32767)}),
	)
	try:
		watcher.start()
		os.write(wfd, struct.pack("@llHHi", 0, 0, ci.EV_KEY, 0x130, 1))
		deadline = time.monotonic() + 2.0
		while not cancelled and time.monotonic() < deadline:
			queueHandler.flushQueue(queueHandler.eventQueue)
			time.sleep(0.01)
		time.sleep(0.06)
		os.write(wfd, struct.pack("@llHHi", 0, 0, ci.EV_ABS, ci.ABS_X, 20000))
		deadline = time.monotonic() + 2.0
		while len(cancelled) < 2 and time.monotonic() < deadline:
			queueHandler.flushQueue(queueHandler.eventQueue)
			time.sleep(0.01)
		result = {"count": len(cancelled)}
	finally:
		watcher.stop()
		os.close(wfd)
		speech.cancelSpeech = origCancel
		api.getFocusObject = origGetFocus
	"""
	value = runControllerChild(tmp_path, code)
	assert value["count"] == 2


def test_controllerSettingsControlsUiAndSave(tmp_path: Path):
	code = """
	import wx

	import config
	from gui import guiHelper
	from linuxPlatform import controllerSettings

	app = wx.App(False)
	frame = wx.Frame(None)
	try:
		panel = wx.Panel(frame)
		sHelper = guiHelper.BoxSizerHelper(panel, orientation=wx.VERTICAL)
		ctrl = controllerSettings.ControllerInterruptControls(panel, sHelper)
		initial = {
			"choice": ctrl.choice.GetSelection(),
			"spinValue": ctrl.deadZoneSpin.GetValue(),
			"spinEnabled": ctrl.deadZoneSpin.IsEnabled(),
		}

		ctrl.choice.SetSelection(1)
		ctrl._onChoice(wx.CommandEvent(wx.EVT_CHOICE.typeId))
		buttonsEnabled = ctrl.deadZoneSpin.IsEnabled()

		ctrl.choice.SetSelection(2)
		ctrl._onChoice(wx.CommandEvent(wx.EVT_CHOICE.typeId))
		sticksEnabled = ctrl.deadZoneSpin.IsEnabled()
		ctrl.deadZoneSpin.SetValue(40)
		ctrl.save()

		saved = {
			"mode": config.conf["keyboard"]["controllerSpeechInterrupt"],
			"deadZone": config.conf["keyboard"]["controllerDeadZone"],
		}

		panel2 = wx.Panel(frame)
		sHelper2 = guiHelper.BoxSizerHelper(panel2, orientation=wx.VERTICAL)
		ctrl2 = controllerSettings.ControllerInterruptControls(panel2, sHelper2)
		reloaded = {
			"choice": ctrl2.choice.GetSelection(),
			"spinValue": ctrl2.deadZoneSpin.GetValue(),
			"spinEnabled": ctrl2.deadZoneSpin.IsEnabled(),
		}
	finally:
		frame.Destroy()
		app.Destroy()

	result = {
		"initial": initial,
		"buttonsEnabled": buttonsEnabled,
		"sticksEnabled": sticksEnabled,
		"saved": saved,
		"reloaded": reloaded,
	}
	"""
	value = runControllerChild(tmp_path, code)
	assert value["initial"] == {"choice": 0, "spinValue": 25, "spinEnabled": False}
	assert value["buttonsEnabled"] is False
	assert value["sticksEnabled"] is True
	assert value["saved"] == {"mode": "buttonsAndSticks", "deadZone": 40}
	assert value["reloaded"] == {"choice": 2, "spinValue": 40, "spinEnabled": True}
