# A part of NonVisual Desktop Access (NVDA)
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.
# Copyright (C) 2008-2023 NV Access Limited, Babbage B.V, Bram Duvigneau

import threading
import time

import braille
import braille.display.driver
import braille.display.gesture
import config
import inputCore
import wx
from braille.constants import AUTO_DISPLAY_NAME, NO_BRAILLE_DISPLAY_NAME
from linuxPlatform import brlapiClient
from logHandler import log

try:
	import brlapi

	BRLAPI_CMD_KEYS = {
		code: name[8:].lower() for name, code in vars(brlapi).items() if name.startswith("KEY_CMD_")
	}
except ImportError:
	brlapi = None

KEY_CHECK_INTERVAL = 50


class BrailleDisplayDriver(braille.display.driver.BrailleDisplayDriver):
	"""brltty braille display driver."""

	name = "brltty"
	description = "brltty"
	isThreadSafe = True
	# A BrlAPI server comes and goes with BRLTTY, which on Linux is the only way to a display.
	supportsAutomaticDetection = True
	# Until it has connected, and when it could not, a driver has no link, and is still described in
	# the log as a display of no cells.
	_link: "brlapiClient.Link | None" = None

	@classmethod
	def registerAutomaticDetection(cls, driverRegistrar):
		driverRegistrar.addDeviceScanner(brlapiClient.scan, moveToStart=True)

	@classmethod
	def check(cls):
		if not bool(brlapi):
			return False
		return brlapiClient.isReachable()

	def __init__(self):
		super().__init__()
		self._lost = False
		self._closed = False
		self._keyCheckTimer = None
		# Held while the timer is made, so that a terminate on another thread cannot miss it.
		self._timerLock = threading.Lock()
		try:
			# Ask display metadata once on connect, where waiting for the answer is bounded.
			self._link = brlapiClient.connect(
				# BRLTTY simulates key presses for braille typing keys, so let BRLTTY handle them.
				lambda con: con.ignoreKeys(brlapi.rangeType_type, (brlapi.KEY_TYPE_SYM,)),
				onLost=self._connectionLost,
			)
		except Exception:
			if config.conf["braille"]["display"] == self.name:
				brlapiClient.watch()
			raise
		self._con = self._link.connection
		# Automatic detection makes the driver on its own thread, and wx starts timers on the main one.
		brlapiClient.onMainThread(self._startKeyCheckTimer)

	def _startKeyCheckTimer(self):
		with self._timerLock:
			# Without a wx application there is no main loop for the timer to run in.
			if self._closed or wx.GetApp() is None:
				return
			self._keyCheckTimer = wx.PyTimer(self._handleKeyPresses)
			self._keyCheckTimer.Start(KEY_CHECK_INTERVAL)

	def _connectionLost(self):
		"""Give up the connection once, from any thread, as handleDisplayUnavailable does but with a
		warning: BRLTTY restarting is no fault of NVDA's, and an error on every key check would fill
		the log."""
		if self._lost:
			return
		self._lost = True
		log.warning("Lost the connection to BRLTTY", exc_info=True)  # noqa: LOG014
		brlapiClient.onMainThread(self._replaceAfterLoss)

	def _replaceAfterLoss(self):
		if braille.handler is None or braille.handler.display is not self:
			return
		fallback = (
			AUTO_DISPLAY_NAME
			if config.conf["braille"]["display"] == AUTO_DISPLAY_NAME
			else NO_BRAILLE_DISPLAY_NAME
		)
		braille.handler.setDisplayByName(fallback, isFallback=True)
		brlapiClient.watch()

	def terminate(self):
		super().terminate()
		with self._timerLock:
			self._closed = True
		# Exceptions might be raised if initialisation failed. Just ignore them.
		try:
			self._keyCheckTimer.Stop()
			self._keyCheckTimer = None
		except:  # noqa: E722, S110
			pass
		try:
			# Give BRLTTY a chance to write the last piece of data to the display.
			time.sleep(0.05)
			self._link.close()
		except:  # noqa: E722, S110
			pass

	def _get_numCols(self) -> int:
		return self._link.displaySize[0] if self._link else 0

	def _get_numRows(self) -> int:
		return self._link.displaySize[1] if self._link else 0

	def display(self, cells: list[int]):
		cells = bytes(cells)
		if self._closed or self._lost:
			return
		# HACK: Temporarily work around a bug which causes brltty to freeze if data is written while there are key presses waiting.
		# Simply consume and act upon any waiting key presses.
		self._handleKeyPresses()
		self._link.write(cells)

	def _get_driverName(self):
		return self._link.driverName

	def _handleKeyPresses(self):
		while True:
			try:
				key = self._con.readKey(False)
			except:  # noqa: E722
				self._connectionLost()
				return
			if not key:
				break
			key = self._con.expandKeyCode(key)
			self._onKeyPress(key)

	def _onKeyPress(self, key):
		keyType = key["type"]
		command = key["command"]
		argument = key["argument"]
		if keyType == brlapi.KEY_TYPE_CMD:
			try:
				inputCore.manager.executeGesture(
					InputGesture(self.driverName, command, argument),
				)
			except inputCore.NoInputGestureAction:
				pass

	gestureMap = inputCore.GlobalGestureMap(
		{
			"globalCommands.GlobalCommands": {
				"braille_scrollBack": ("br(brltty):fwinlt",),
				"braille_scrollForward": ("br(brltty):fwinrt",),
				"braille_previousLine": ("br(brltty):lnup",),
				"braille_nextLine": ("br(brltty):lndn",),
				"braille_routeTo": ("br(brltty):route",),
				"toggleInputHelp": ("br(brltty):learn"),
				"showGui": ("br(brltty):prefmenu",),
				"revertConfiguration": ("br(brltty):prefload",),
				"saveConfiguration": ("br(brltty):prefsave",),
				"dateTime": ("br(brltty):time",),
				"review_currentLine": ("br(brltty):say_line",),
				"review_sayAll": ("br(brltty):say_below",),
			},
		},
	)


class InputGesture(braille.display.gesture.BrailleDisplayGesture):
	source = BrailleDisplayDriver.name

	def __init__(self, model, command, argument):
		super().__init__()
		self.model = model
		self.id = BRLAPI_CMD_KEYS[command]
		if command == brlapi.KEY_CMD_ROUTE:
			self.cellIndexes = [argument]
