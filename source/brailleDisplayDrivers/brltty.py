# A part of NonVisual Desktop Access (NVDA)
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.
# Copyright (C) 2008-2023 NV Access Limited, Babbage B.V, Bram Duvigneau

import threading
import time

import braille
import braille.display.driver
import braille.display.gesture
import braille.input
import braille.input.constants
import braille.input.gesture
import config
import inputCore
import keyboardHandler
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
# BRLAPI_KEY_FLG_* bits in expandKeyCode(key)["flags"] (already shifted right by KEY_FLAGS_SHIFT).
_BRLAPI_FLAG_SHIFT = 0x01
_BRLAPI_FLAG_UPPER = 0x02
_BRLAPI_FLAG_CONTROL = 0x04
_BRLAPI_FLAG_META = 0x08
_BRLAPI_FLAG_ALTGR = 0x10
_BRLAPI_FLAG_GUI = 0x20
_BRLAPI_DOT_MASK = 0xFF


def _configureKeys(con) -> None:
	# Let BRLTTY keep simulated navigation/function keys (arrows, Tab, Escape, etc.), while taking
	# braille dot patterns (PASSDOTS) plus Backspace and Enter so NVDA's braille input handler can
	# translate contracted and uncontracted braille using the configured input table.
	con.ignoreKeys(brlapi.rangeType_type, (brlapi.KEY_TYPE_SYM,))
	con.acceptKeys(brlapi.rangeType_command, (brlapi.KEY_TYPE_CMD | brlapi.KEY_CMD_PASSDOTS,))
	con.acceptKeys(
		brlapi.rangeType_code,
		(
			brlapi.KEY_TYPE_SYM | brlapi.KEY_SYM_BACKSPACE,
			brlapi.KEY_TYPE_SYM | brlapi.KEY_SYM_LINEFEED,
		),
	)


def _modifiersFromFlags(flags: int) -> list[str]:
	modifiers: list[str] = []
	if flags & _BRLAPI_FLAG_CONTROL:
		modifiers.append("control")
	if flags & _BRLAPI_FLAG_META:
		modifiers.append("alt")
	if flags & _BRLAPI_FLAG_ALTGR:
		modifiers.append("rightAlt")
	if flags & _BRLAPI_FLAG_GUI:
		modifiers.append("leftWindows")
	if flags & (_BRLAPI_FLAG_SHIFT | _BRLAPI_FLAG_UPPER):
		modifiers.append("shift")
	return modifiers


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
				_configureKeys,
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
		flags = key.get("flags", 0)
		if keyType == brlapi.KEY_TYPE_CMD:
			if command == brlapi.KEY_CMD_PASSDOTS:
				self._handlePassDots(argument, flags)
				return
			if command not in BRLAPI_CMD_KEYS:
				return
			try:
				inputCore.manager.executeGesture(
					InputGesture(self.driverName, command, argument),
				)
			except inputCore.NoInputGestureAction:
				pass
		elif keyType == brlapi.KEY_TYPE_SYM:
			sym = command | argument
			if sym == brlapi.KEY_SYM_BACKSPACE:
				self._handleBrailleControlKey(braille.input.constants.DOT7, "backspace", flags)
			elif sym == brlapi.KEY_SYM_LINEFEED:
				self._handleBrailleControlKey(braille.input.constants.DOT8, "enter", flags)

	def _handlePassDots(self, argument: int, flags: int) -> None:
		dots = argument & _BRLAPI_DOT_MASK
		space = bool(argument & brlapi.DOTC) or dots == 0
		modifiers = _modifiersFromFlags(flags)
		if modifiers and dots == 0 and space:
			if (
				braille.input.handler is not None
				and braille.input.handler.bufferBraille
				and not inputCore.manager.isInputHelpActive
			):
				braille.input.handler.translate()
			inputCore.manager.emulateGesture(
				keyboardHandler.KeyboardInputGesture.fromName("+".join([*modifiers, "space"])),
			)
			return
		addedModifiers: list[str] = []
		if modifiers and braille.input.handler is not None:
			if braille.input.handler.bufferBraille and not inputCore.manager.isInputHelpActive:
				braille.input.handler.translate()
			addedModifiers = [m for m in modifiers if m not in braille.input.handler.currentModifiers]
			braille.input.handler.currentModifiers.update(addedModifiers)
		try:
			inputCore.manager.executeGesture(
				InputGesture(
					self.driverName,
					brlapi.KEY_CMD_PASSDOTS,
					argument,
					dots=dots,
					space=space,
				),
			)
		except inputCore.NoInputGestureAction:
			pass
		finally:
			if addedModifiers and braille.input.handler is not None:
				braille.input.handler.currentModifiers.difference_update(addedModifiers)

	def _handleBrailleControlKey(self, dots: int, keyName: str, flags: int) -> None:
		modifiers = _modifiersFromFlags(flags)
		if modifiers:
			if (
				braille.input.handler is not None
				and braille.input.handler.bufferBraille
				and not inputCore.manager.isInputHelpActive
			):
				braille.input.handler.translate()
			inputCore.manager.emulateGesture(
				keyboardHandler.KeyboardInputGesture.fromName("+".join([*modifiers, keyName])),
			)
			return
		try:
			inputCore.manager.executeGesture(
				InputGesture(self.driverName, None, 0, dots=dots, gestureId=keyName),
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


class InputGesture(
	braille.display.gesture.BrailleDisplayGesture,
	braille.input.gesture.BrailleInputGesture,
):
	source = BrailleDisplayDriver.name

	def __init__(
		self,
		model,
		command,
		argument,
		dots: int = 0,
		space: bool = False,
		gestureId: str | None = None,
	):
		super().__init__()
		self.model = model
		self.id = gestureId if gestureId is not None else BRLAPI_CMD_KEYS[command]
		if command == brlapi.KEY_CMD_ROUTE:
			self.cellIndexes = [argument]
		self.dots = dots
		self.space = space
