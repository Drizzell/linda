# A part of NonVisual Desktop Access (NVDA)
# Copyright (C) 2015-2025 NV Access Limited, Christopher Toth, Tyler Spivey, Babbage B.V., David Sexton and others.
# This file is covered by the GNU General Public License.
# See the file COPYING for more details.

"""Local machine interface for NVDA Remote.

This module provides functionality for controlling the local NVDA instance
in response to commands received from remote connections.

The main class :class:`LocalMachine` implements all local control operations
that can be triggered by remote NVDA instances. It includes safety features like
muting and uses wxPython's CallAfter for thread synchronization.

.. note::

	This module is part of the NVDA Remote protocol implementation and should
	not be used directly outside of the remote connection infrastructure.
"""

import os  # noqa: I001
from typing import Any

import api
import braille
import braille.display
import braille.extensions
import inputCore
import nvwave
import speech
import tones
import wx
from speech.priorities import Spri
from speech.types import SpeechSequence
import ui
from logHandler import log

from . import cues, input


def setSpeechCancelledToFalse() -> None:
	"""Reset the speech cancellation flag to allow new speech.

	:note: Updates NVDA's internal speech state to ensure future speech will not be cancelled.
	    Required when receiving remote speech commands.
	:warning: This is a temporary workaround that modifies internal NVDA state.
	    May break in future NVDA versions if the speech subsystem changes.
	:seealso: :meth:`LocalMachine.speak`
	"""
	# workaround as beenCanceled is readonly as of NVDA#12395
	speech.speech._speechState.beenCanceled = False


class LocalMachine:
	"""Controls the local NVDA instance based on remote commands.

	This class implements the local side of remote control functionality,
	serving as the bridge between network commands and local NVDA operations.
	It ensures thread-safe execution and proper state management.

	:note: This class is instantiated by the remote session manager and should not
	    be created directly. All methods are called in response to remote messages.

	:seealso:
	    - :class:`session.FollowerSession` - Manages remote connections
	    - :mod:`transport` - Network transport layer
	"""

	_receivingBraille: bool
	"""Internal storage for :attr:`receivingBraille`."""

	@property
	def receivingBraille(self) -> bool:
		"""When True, braille output comes from remote"""
		return self._receivingBraille

	@receivingBraille.setter
	def receivingBraille(self, val: bool):
		self._receivingBraille = val
		# Let the braille handler know that whether it's enabled has changed.
		# This needs to be blocking,
		# otherwise there is a race condition between
		# our handling of `ui.message`,
		# and the braille handler clearing the message buffer.
		braille.handler._refreshEnabled(block=True)

	def __init__(self) -> None:
		"""Initialize the local machine controller.

		:note: The local machine starts unmuted with local braille enabled.
		"""
		self.isMuted: bool = False
		"""When True, most remote commands will be ignored"""

		self.receivingBraille = False

		self._cachedSizes: list[int] | None = None
		"""Cached braille display sizes from remote machines"""

		self._showingLocalUiMessage: bool = False
		"""Whether we're currently showing a `ui.message` while showing remote braille."""

		self._oldReceivingBraille: bool = False
		"""Cached value of `self.receivingBraille` for when we show a `ui.message`."""

		self._lastCells: list[int] = []
		"""Cached cells for display when we return from controling the local computer, or displaying a `ui.message`."""

		braille.extensions.decide_enabled.register(self.handleDecideEnabled)
		braille.extensions._pre_showBrailleMessage.register(self._handleShowBrailleMessage)
		braille.extensions._post_dismissBrailleMessage.register(self._handleDismissBrailleMessage)
		braille.extensions._decide_disabledIncludesMessages.register(
			self._handleDecideDisabledIncludesMessages,
		)

	def terminate(self) -> None:
		"""Clean up resources when the local machine controller is terminated.

		:note: Unregisters the braille display handler to prevent memory leaks and
		    ensure proper cleanup when the remote connection ends.
		"""
		braille.extensions.decide_enabled.unregister(self.handleDecideEnabled)
		braille.extensions._pre_showBrailleMessage.unregister(self._handleShowBrailleMessage)
		braille.extensions._post_dismissBrailleMessage.unregister(self._handleDismissBrailleMessage)
		braille.extensions._decide_disabledIncludesMessages.unregister(
			self._handleDecideDisabledIncludesMessages,
		)

	def playWave(self, fileName: str) -> None:
		"""Play a wave file on the local machine.

		:param fileName: Path to the wave file to play
		:note: Sound playback is ignored if the local machine is muted.
		       The file must exist on the local system.
		"""
		if self.isMuted:
			return
		if not os.path.exists(fileName):
			import ntpath

			import globalVars

			# The follower names a file of its own computer, from Windows a path no Linux computer has; NVDA's
			# own sounds, the ones it sends, are found by their name among this copy's.
			fileName = os.path.join(globalVars.appDir, "waves", ntpath.basename(fileName))
		if os.path.exists(fileName):
			nvwave.playWaveFile(fileName=fileName, asynchronous=True)

	def beep(self, hz: float, length: int, left: int = 50, right: int = 50) -> None:
		"""Play a beep sound on the local machine.

		:param hz: Frequency of the beep in Hertz
		:param length: Duration of the beep in milliseconds
		:param left: Left channel volume (0-100)
		:param right: Right channel volume (0-100)
		:note: Beeps are ignored if the local machine is muted.
		"""
		if self.isMuted:
			return
		tones.beep(hz, length, left, right)

	def cancelSpeech(self) -> None:
		"""Cancel any ongoing speech on the local machine.

		:note: Speech cancellation is ignored if the local machine is muted.
		    Uses wx.CallAfter to ensure thread-safe execution.
		"""
		if self.isMuted:
			return
		wx.CallAfter(speech._manager.cancel)

	def pauseSpeech(self, switch: bool) -> None:
		"""Pause or resume speech on the local machine.

		:param switch: True to pause speech, False to resume
		:note: Speech control is ignored if the local machine is muted.
		       Uses wx.CallAfter to ensure thread-safe execution.
		"""
		if self.isMuted:
			return
		wx.CallAfter(speech.pauseSpeech, switch)

	def speak(
		self,
		sequence: SpeechSequence,
		priority: Spri = Spri.NORMAL,
	) -> None:
		"""Process a speech sequence from a remote machine.

		Safely queues speech from remote NVDA instances into the local speech
		subsystem, handling priority and ensuring proper cancellation state.

		:param sequence: List of speech sequences (text and commands) to speak
		:param priority: Speech priority level
		:note: Speech is always queued asynchronously via wx.CallAfter to ensure
		       thread safety, as this may be called from network threads.
		"""
		if self.isMuted:
			return
		setSpeechCancelledToFalse()
		wx.CallAfter(speech._manager.speak, sequence, priority)

	def display(self, cells: list[int]) -> None:
		"""Update the local braille display with cells from remote.

		Safely writes braille cells from a remote machine to the local braille
		display, handling display size differences and padding.

		:param cells: List of braille cells as integers (0-255)
		:note: Only processes cells when:
		       - receivingBraille is True (display sharing is enabled)
		       - Local display is connected (displaySize > 0)
		       - Remote cells fit on local display

		       Cells are padded with zeros if remote data is shorter than local display.
		       Uses thread-safe _writeCells method for compatibility with all displays.
		"""
		if (
			self.receivingBraille
			and braille.handler.displaySize > 0
			and len(cells) <= braille.handler.displayDimensions.numCols
		):
			cells = cells + [0] * (braille.handler.displayDimensions.numCols - len(cells))
			# Cache these cells in case we need them later
			self._lastCells = cells
			wx.CallAfter(braille.handler._writeCells, cells)
		elif not self.receivingBraille and self._showingLocalUiMessage:
			# Cache this cell array for after the local ui.message is dismissed
			self._lastCells = cells

	def brailleInput(self, **kwargs: dict[str, Any]) -> None:
		"""Process braille input gestures from a remote machine.

		Executes braille input commands locally using NVDA's input gesture system.
		Handles both display routing and braille keyboard input.

		:param kwargs: Gesture parameters passed to BrailleInputGesture
		:note: Silently ignores gestures that have no associated action.
		"""
		try:
			inputCore.manager.executeGesture(input.BrailleInputGesture(**kwargs))
		except inputCore.NoInputGestureAction:
			pass

	def setBrailleDisplaySize(self, sizes: list[int]) -> None:
		"""Cache remote braille display sizes for size negotiation.

		:param sizes: List of display sizes (cells) from remote machines
		"""
		self._cachedSizes = sizes

	def _handleFilterDisplayDimensions(
		self,
		value: braille.display.DisplayDimensions,
	) -> braille.display.DisplayDimensions:
		"""Filter the local display dimensions based on remote display dimensions.

		Determines the optimal display dimensions when sharing braille output by
		finding the smallest positive width among local and remote displays.

		.. note::
			We can currently only support a single line of braille,
			as sending display dimensions would require changing the Remote Access protocol.

		:param value: Local display dimensions
		:return: The negotiated display dimensions to use.
		"""
		if not self._cachedSizes:
			# We cannot support multiline displays without breaking the Remote Access protocol,
			# so always force numRows to 1.
			return value._replace(numRows=1)
		# There is no point storing the number of rows if we are always going to set it to 1.
		sizes = self._cachedSizes + [value.numCols]
		try:
			return braille.display.DisplayDimensions(numRows=1, numCols=min(i for i in sizes if i > 0))
		except ValueError:
			return value._replace(numRows=1)

	def handleDecideEnabled(self) -> bool:
		"""Determine if the local braille display should be enabled.

		:return: False if receiving remote braille, True otherwise
		"""
		return not self.receivingBraille or self._showingLocalUiMessage

	def _handleDecideDisabledIncludesMessages(self) -> bool:
		"""Determine if the local display being disabled should exclude ui.message.

		:return: ``True`` if we should block UI messages; ``False`` if we should let them show.
		"""
		return not self.receivingBraille

	def _handleShowBrailleMessage(self) -> None:
		"""Prepare to display a local `ui.message`."""
		self._oldReceivingBraille, self.receivingBraille = self.receivingBraille, False
		self._showingLocalUiMessage = True

	def _handleDismissBrailleMessage(self) -> None:
		"""Handle returning from showing a local `ui.message`."""
		self._showingLocalUiMessage = False
		self.receivingBraille = self._oldReceivingBraille
		self.display(self._lastCells)

	def _dismissLocalBrailleMessage(self) -> None:
		"""Dismiss a local ``ui.message``, if one is being shown."""
		if not self._showingLocalUiMessage:
			return
		braille.handler._dismissMessage()

	def sendKey(
		self,
		vk_code: int | None = None,
		extended: bool | None = None,
		pressed: bool | None = None,
		scan_code: int | None = None,
	) -> None:
		"""Simulate a keyboard event on the local machine."""
		# The transport calls this directly on its reader thread (see transport.py), so a busy
		# main thread never holds keys down, and hopping back to the main thread here would put the
		# key behind a leader's leaving that came after it and release what it pressed. The scan code
		# tells the left Control Windows reports with AltGr from a real one.
		input.sendKey(vk_code, scan_code, extended, pressed)

	def setClipboardText(self, text: str) -> None:
		"""Set the local clipboard text from a remote machine.

		:param text: Text to copy to the clipboard
		"""
		cues.clipboardReceived()
		api.copyToClip(text=text)

	def sendSAS(self) -> None:
		"""Simulate a secure attention sequence (i.e. control+alt+delete)."""
		log.debug("Unable to simulate the SAS, which is Windows' own and has no counterpart on Linux.")
		# Translators: Message displayed when a remote computer tries to send control+alt+delete.
		ui.message(pgettext("remote", "Unable to trigger control+alt+delete"))

	@staticmethod
	def _canSendSAS() -> bool:
		log.debug("Unable to simulate the SAS, which is Windows' own and has no counterpart on Linux.")
		return False
